"""Curate one iRacing `results/get` document into the site's display schema.

A pure transform — no I/O. Both writers (the nightly sync and the one-shot
backfill) push documents through here so they produce identical rows.

One iRacing document becomes three things:

    curated_rounds         one header row     (key: subsession_id)
    curated_race_results   one row per driver per race
                                              (key: subsession_id + race_number + cust_id)
    curated_qualifying     one row per driver (key: subsession_id + cust_id)

ROUNDS VS RACES — the distinction this module got wrong until 2026-07-26. One
subsession is one ROUND. An ATC sprint round runs TWO races inside a single
subsession, so `session_results[]` holds two entries named "Race" and both must
be curated, numbered 1 and 2. The old code returned on the first match, which
silently dropped race 2 of every sprint round; nothing errored, because the
upstream unique constraint was `(subsession_id, cust_id)` and PostgREST's
merge-duplicates would have quietly overwritten race 1 with race 2.

Contract details that are easy to get wrong — the authority is
`supabase/migrations/0004_curated_races.sql` in the ATCWeb repo:

* **Positions are 0-based in iRacing, 1-based here.** The winner finishes `0`
  upstream and must be stored as `1`. A `starting_position` of `-1` means "no
  qualifying" and becomes null.
* **`interval` passes through verbatim**, including `-1` (a lap or more down).
  It is ten-thousandths of a second behind the class leader, and the web app
  re-sorts on it, so it is never normalized here.
* **`average_lap` is load-bearing, and IS normalized.** Because `interval` is
  -1 for everyone a lap down, average_lap is the only time basis those drivers
  have; the web app ranks them on `average_lap * laps_complete`. iRacing uses
  -1 (and sometimes 0) for "no valid lap", which would make that product
  negative, so non-positive lap times become null here.
* **`format` is detected, not configured.** Two or more Race simsessions means
  a sprint round, exactly one means endurance. The admin page can override it.
* **`status`, `penalty_points` and `adjusted_position` are never emitted.** They
  are owned by the web app's admin page and all three have DB defaults, so
  leaving them out of the payload is what makes a re-run refresh the baseline
  without clobbering a steward's work. Adding them here would silently undo
  penalties on the next sync.
* **Every row in a batch must carry the same keys** — PostgREST rejects an array
  whose objects differ in shape. Nullable fields are emitted as `None`, never
  dropped, which is why each builder returns one fixed dict literal.

Anything that can't be curated raises `SkipRace`. The curated schema declares
several columns NOT NULL, and a single bad row fails the whole batch insert, so
a suspect subsession is skipped in full (never half-written) and logged.
"""
from __future__ import annotations

from typing import Any

# The only simsession that matters. A subsession without one isn't a race.
_RACE_SIMSESSION = "race"

# Matched as a substring: iRacing uses "Lone Qualifying" for the solo format ATC
# runs and "Open Qualifying" for the shared-track one.
_QUALIFYING_SIMSESSION = "qualif"

# Columns the curated schema declares NOT NULL.
_REQUIRED_RACE = ("subsession_id", "start_time", "track_name")
_REQUIRED_RESULT = ("subsession_id", "cust_id", "display_name", "finish_position")
_REQUIRED_QUALIFYING = ("subsession_id", "cust_id", "display_name", "qual_position")


class SkipRace(Exception):
    """This subsession can't be curated — the caller should skip it and log why.

    `permanent` marks the verdict as settled for good: a completed subsession
    that has no Race simsession will never grow one, so the caller can remember
    it and stop re-fetching it. Everything else (a missing NOT NULL field, a
    malformed payload) might be an upstream hiccup and is retried next run.
    """

    def __init__(self, reason: str, permanent: bool = False) -> None:
        super().__init__(reason)
        self.permanent = permanent


# -- small coercions --------------------------------------------------------
def _int(value: Any) -> int | None:
    """An int, or None. `bool` is excluded — it is an int subclass in Python."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _text(value: Any) -> str | None:
    """A non-blank trimmed string, or None."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _lap_time(value: Any) -> int | None:
    """A lap time in ten-thousandths, or None.

    iRacing reports -1 (and occasionally 0) for "no valid lap". Those must not
    survive: the web app ranks lapped drivers on `average_lap * laps_complete`,
    and a negative factor there would sort a driver ahead of the leader.
    """
    number = _int(value)
    return number if number is not None and number > 0 else None


def _one_based(value: Any) -> int | None:
    """iRacing position -> curated position. 0-based upstream; -1 means unset."""
    number = _int(value)
    if number is None or number < 0:
        return None
    return number + 1


def _track_name(doc: dict) -> str | None:
    track = doc.get("track")
    nested = track.get("track_name") if isinstance(track, dict) else None
    return _text(nested) or _text(doc.get("track_name"))


def _strength_of_field(doc: dict) -> int | None:
    """Event SoF, falling back to the first car class. -1 means "not rated"."""
    sof = _int(doc.get("event_strength_of_field"))
    if sof is None or sof < 0:
        classes = doc.get("car_classes") or []
        first = classes[0] if classes and isinstance(classes[0], dict) else {}
        sof = _int(first.get("strength_of_field"))
    return sof if sof is not None and sof >= 0 else None


def _simsession_order(simsession: dict) -> int:
    """Sort key putting simsessions in running order."""
    number = _int(simsession.get("simsession_number"))
    return number if number is not None else 0


def _qualifying_simsession(doc: dict) -> dict | None:
    """The qualifying entry of session_results[], or None.

    iRacing names this "Lone Qualifying" for the solo format ATC uses (§4.13) and
    "Open Qualifying" for the shared-track one, so the match is on the substring
    rather than an exact name.

    Optional, unlike the race: a hosted session may have no qualifying at all,
    which simply means no Class Pole is awarded for that round.
    """
    for simsession in doc.get("session_results") or []:
        if not isinstance(simsession, dict):
            continue
        name = simsession.get("simsession_type_name")
        if isinstance(name, str) and _QUALIFYING_SIMSESSION in name.strip().lower():
            return simsession
    return None


def _race_simsessions(doc: dict) -> list[dict]:
    """EVERY 'Race' entry of session_results[], in running order.

    Practice/Qualify are ignored. Returns a list because a sprint round holds
    two races in one subsession — see the module docstring for what returning
    only the first used to cost.

    Sorted by `simsession_number` so race 1 really is the first race run.
    Python's sort is stable, so entries without a number keep document order.
    Confirmed against subsession 85673183: HEAT 1 is -3 and FEATURE is 0, and
    ascending order matches their weather_result.simulated_start_time (14:00 then
    18:00). Note that older seasons ran THREE race simsessions in one subsession,
    so nothing here assumes a maximum of two.
    """
    races = [
        simsession
        for simsession in doc.get("session_results") or []
        if isinstance(simsession, dict)
        and isinstance(name := simsession.get("simsession_type_name"), str)
        and name.strip().lower() == _RACE_SIMSESSION
    ]
    races.sort(key=_simsession_order)
    return races


# -- the transform ----------------------------------------------------------
def curate_round(doc: dict) -> dict:
    """Build the `curated_rounds` header row. Raises SkipRace if unusable."""
    race_count = len(_race_simsessions(doc))
    row = {
        "subsession_id": _int(doc.get("subsession_id")),
        "start_time": _text(doc.get("start_time")),
        "track_name": _track_name(doc),
        "series_name": _text(doc.get("series_name")),
        "season_label": _text(doc.get("league_season_name")),
        # Detected, never configured. Null only if there are no races at all,
        # which curate() has already rejected by the time we get here — but a
        # null must reach the DB as null rather than defaulting to 'endurance',
        # because upstream a null format BLOCKS scoring instead of scoring wrong.
        "format": ("sprint" if race_count > 1 else "endurance") if race_count else None,
        "strength_of_field": _strength_of_field(doc),
        "num_drivers": _int(doc.get("num_drivers")),
        # season_id / round_number: omitted — the web app owns season linkage,
        #            via relink_rounds_to_seasons(). This server never creates
        #            or matches season rows; doing so would duplicate the
        #            hand-created ATC15-18 rows, which carry no iRacing id.
        # status:    omitted — DB default 'provisional' on insert, untouched on
        #            update, so a re-sync can't demote a stewarded round.
    }
    missing = [column for column in _REQUIRED_RACE if row[column] is None]
    if missing:
        raise SkipRace(f"missing required round field(s): {', '.join(missing)}")
    return row


def curate_results(doc: dict) -> list[dict]:
    """Build the `curated_race_results` rows for every race in the round.

    One row per driver per race: an endurance round yields race_number 1 only,
    a sprint round yields 1 and 2. Raises SkipRace if unusable.
    """
    simsessions = _race_simsessions(doc)
    if not simsessions:
        raise SkipRace("no 'Race' simsession (practice/qualify only)", permanent=True)

    subsession_id = _int(doc.get("subsession_id"))
    rows: list[dict] = []

    for race_number, simsession in enumerate(simsessions, start=1):
        # Per race, not per round: the same driver legitimately appears in both
        # races of a sprint round, and only a repeat *within* one race is a
        # duplicate key.
        seen: set[int] = set()

        for entry in simsession.get("results") or []:
            if not isinstance(entry, dict):
                continue
            cust_id = _int(entry.get("cust_id"))
            # One row per driver per race is a unique constraint upstream, and a
            # duplicate key inside a single batch makes Postgres reject the whole
            # statement ("cannot affect row a second time"), so drop repeats here.
            if cust_id is not None and cust_id in seen:
                continue

            row = {
                "subsession_id": subsession_id,
                "race_number": race_number,
                "cust_id": cust_id,
                "display_name": _text(entry.get("display_name")),
                "car_name": _text(entry.get("car_name")),
                "car_class_name": _text(entry.get("car_class_name")),
                "finish_position": _one_based(entry.get("finish_position")),
                "starting_position": _one_based(entry.get("starting_position")),
                "laps_complete": _int(entry.get("laps_complete")),
                # iRacing spells this "laps_lead", not "laps_led".
                "laps_led": _int(entry.get("laps_lead")),
                "interval_ten_thousandths": _int(entry.get("interval")),
                "average_lap_ten_thousandths": _lap_time(entry.get("average_lap")),
                "best_lap_ten_thousandths": _lap_time(entry.get("best_lap_time")),
                "incidents": _int(entry.get("incidents")),
                "reason_out": _text(entry.get("reason_out")),
                # penalty_points / adjusted_position: omitted — web-app owned.
            }
            missing = [column for column in _REQUIRED_RESULT if row[column] is None]
            if missing:
                raise SkipRace(
                    f"driver entry missing required field(s): {', '.join(missing)}"
                )

            seen.add(row["cust_id"])
            rows.append(row)

    if not rows:
        raise SkipRace("'Race' simsession has no driver results", permanent=True)
    return rows


def curate_qualifying(doc: dict) -> list[dict]:
    """Build the `curated_qualifying` rows — one per driver, per ROUND.

    Round-level, not per race: §4.13 runs one qualifying session per round, which
    is why Class Pole is the one rulebook award not doubled for endurance.

    Returns [] when the subsession had no qualifying session. That is not an
    error — it just means no Class Pole is awarded for the round.
    """
    simsession = _qualifying_simsession(doc)
    if simsession is None:
        return []

    subsession_id = _int(doc.get("subsession_id"))
    rows: list[dict] = []
    seen: set[int] = set()

    for entry in simsession.get("results") or []:
        if not isinstance(entry, dict):
            continue
        cust_id = _int(entry.get("cust_id"))
        if cust_id is not None and cust_id in seen:
            continue

        row = {
            "subsession_id": subsession_id,
            "cust_id": cust_id,
            "display_name": _text(entry.get("display_name")),
            "car_class_name": _text(entry.get("car_class_name")),
            # 0-based upstream, same as a race result.
            "qual_position": _one_based(entry.get("finish_position")),
            # A driver who set no valid lap is still classified in the session
            # (iRacing orders them last with best_qual_lap_time -1); they keep
            # their row and a null time.
            "best_lap_ten_thousandths": _lap_time(
                entry.get("best_qual_lap_time") or entry.get("best_lap_time")
            ),
        }
        missing = [column for column in _REQUIRED_QUALIFYING if row[column] is None]
        if missing:
            raise SkipRace(
                f"qualifying entry missing required field(s): {', '.join(missing)}"
            )

        seen.add(row["cust_id"])
        rows.append(row)

    return rows


def curate(doc: Any) -> tuple[dict, list[dict], list[dict]]:
    """Curate a full results document into (round_row, driver_rows, qual_rows).

    Raises SkipRace if the subsession isn't a race or is missing a NOT NULL
    field. Callers write the round row *before* its driver and qualifying rows —
    both tables have an FK to curated_rounds.
    """
    if not isinstance(doc, dict):
        raise SkipRace("results document is not a JSON object")
    # Reject non-races first: it's the more accurate reason to report when a
    # practice-only subsession also happens to have a usable header.
    results = curate_results(doc)
    return curate_round(doc), results, curate_qualifying(doc)
