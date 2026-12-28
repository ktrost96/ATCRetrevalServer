"""Turn iRacing `results/lap_chart_data` rows into the site's lap-chart record.

A pure transform — no I/O. The output is what ATCWeb stores in
`session_lap_charts`, so this must stay in step with ATCWeb's
`src/lib/lapCharts/parse.ts` (which reads the manually exported file) and with
the checks in `public.save_session_lap_chart`.

Times are iRacing's ten-thousandths of a second; -1 means "no time".
"""
from __future__ import annotations

from typing import Any, NamedTuple

from curate import _int, _qualifying_simsession, _race_simsessions, _simsession_order

# The lap flags the site keeps: invalid 1, pitted 2, off track 4, black flag 8,
# contact 32, car contact 64, lost control 128, discontinuity 256, tow 2048.
_PITTED = 2
_KNOWN_FLAGS = 1 | _PITTED | 4 | 8 | 32 | 64 | 128 | 256 | 2048

_MIN_LAP_TIME = 10_000
_MAX_LAP_TIME = 36_000_000
_MAX_LAPS = 300
_MAX_DRIVERS = 80


class LapChartError(ValueError):
    """The lap data can't be stored as a chart; the caller skips the session."""


class Session(NamedTuple):
    """One session of a round, as the site keys it, plus iRacing's number for it."""

    session: str  # practice | qualifying | race
    race_number: int  # 1..n for races, 0 otherwise
    simsession_number: int

    @property
    def key(self) -> tuple[str, int]:
        return self.session, self.race_number

    @property
    def label(self) -> str:
        return f"race {self.race_number}" if self.session == "race" else self.session


def list_sessions(doc: dict) -> list[Session]:
    """The round's chartable sessions, from its `results/get` document.

    Races and qualifying are picked by the same helpers as the curated results,
    so "race 2" here is always race 2 on the site.
    """
    found: list[tuple[str, int, dict]] = []
    practices = [
        s
        for s in doc.get("session_results") or []
        if isinstance(s, dict)
        and "practice" in str(s.get("simsession_type_name") or "").lower()
    ]
    if practices:
        found.append(("practice", 0, min(practices, key=_simsession_order)))
    qualifying = _qualifying_simsession(doc)
    if qualifying is not None:
        found.append(("qualifying", 0, qualifying))
    for number, race in enumerate(_race_simsessions(doc), start=1):
        found.append(("race", number, race))

    return [
        Session(session, race_number, number)
        for session, race_number, simsession in found
        if (number := _int(simsession.get("simsession_number"))) is not None
    ]


def _count_pit_stops(flags: list[int]) -> int:
    """Laps flagged pitted whose previous lap was not."""
    stops, before = 0, False
    for flag in flags:
        pitted = bool(flag & _PITTED)
        stops += pitted and not before
        before = pitted
    return stops


def _build_driver(cust_id: int, laps: dict[int, dict]) -> dict | None:
    """One driver's laps up to the first missing one, or None with no usable start."""
    first = laps.get(0) or laps.get(1)
    if first is None:
        return None

    def crossing(row: dict) -> int:
        value = _int(row.get("session_time"))
        return -1 if value is None else value

    start = crossing(first)
    if 0 not in laps:
        # No grid row: work back from the end of lap 1.
        lap_time = _int(first.get("lap_time")) or -1
        if 0 < lap_time <= start:
            start -= lap_time

    car_number = first.get("car_number")
    lap_times: list[int] = []
    crossings = [max(0, start)]
    flags: list[int] = []
    lap = 1
    while (row := laps.get(lap)) is not None and crossing(row) >= crossings[-1]:
        lap_time = _int(row.get("lap_time"))
        in_range = lap_time is not None and _MIN_LAP_TIME <= lap_time <= _MAX_LAP_TIME
        lap_times.append(lap_time if in_range else -1)
        crossings.append(crossing(row))
        flags.append((_int(row.get("flags")) or 0) & _KNOWN_FLAGS)
        if not isinstance(car_number, str):
            car_number = row.get("car_number")
        lap += 1

    return {
        "cust_id": cust_id,
        "car_number": car_number if isinstance(car_number, str) else None,
        "lap_times": lap_times,
        "crossings": crossings,
        "flags": flags,
    }


def build_lap_chart(rows: Any) -> tuple[list[dict], list[dict]]:
    """Build (drivers, summaries) from lap rows. Raises LapChartError if unusable."""
    if not isinstance(rows, list) or not rows:
        raise LapChartError("iRacing has no lap data")

    by_driver: dict[int, dict[int, dict]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        cust_id, lap = _int(row.get("cust_id")), _int(row.get("lap_number"))
        if cust_id is None or cust_id <= 0 or lap is None or lap < 0:
            continue
        by_driver.setdefault(cust_id, {}).setdefault(lap, row)

    def grid_order(driver: dict) -> tuple[float, int]:
        grid_row = by_driver[driver["cust_id"]].get(0)
        position = _int(grid_row.get("lap_position")) if grid_row else None
        return (float("inf") if position is None else position, driver["cust_id"])

    drivers = [
        driver
        for cust_id, laps in by_driver.items()
        # iRacing's own export leaves out anyone who never completed a lap.
        if (driver := _build_driver(cust_id, laps)) is not None and driver["lap_times"]
    ]
    drivers.sort(key=grid_order)

    lap_count = max((len(d["lap_times"]) for d in drivers), default=0)
    if lap_count < 1:
        raise LapChartError("no completed laps")
    if lap_count > _MAX_LAPS:
        raise LapChartError(f"too many laps ({lap_count}, max {_MAX_LAPS})")
    if len(drivers) > _MAX_DRIVERS:
        raise LapChartError(f"too many drivers ({len(drivers)}, max {_MAX_DRIVERS})")

    summaries = [
        {
            "cust_id": d["cust_id"],
            "pit_stops": _count_pit_stops(d["flags"]),
            "laps": len(d["lap_times"]),
        }
        for d in drivers
    ]
    return drivers, summaries
