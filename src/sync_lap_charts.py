"""Upload iRacing lap charts for rounds that don't have them yet.

For each round, newest first, this finds the sessions (practice, qualifying, each
race) with no lap chart on the site, pulls their laps from iRacing and stores them.
Rounds always come from the site's own curated_rounds, never from the iRacing
history, so a chart can't exist without its round. It only ever ADDS charts: an existing one, such as a
manual upload, is never replaced.

The nightly job (sync_races.py) runs this as its second stage, for just the races it
has added. Run it directly to fill in the races already on the site, or to test:

    python src/sync_lap_charts.py --dry-run           # newest 2 rounds, write NOTHING
    python src/sync_lap_charts.py --dry-run --round 12345
    python src/sync_lap_charts.py --limit 2           # upload for 2 rounds, then stop
    python src/sync_lap_charts.py                     # every round still missing charts

A dry run also rebuilds sessions that already have a chart and compares the two,
which shows whether the API gives the same chart as a manual upload.

Manually imported rounds have made-up negative IDs that iRacing doesn't know, so
they are left out. Rounds with nothing left to do are remembered in
state/lap_charts_done.json so another full run skips them; naming a round with
--round checks it anyway. A round where iRacing had no usable laps for some
session is tried again until it is a week old.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone

import requests

from fetch_race_ids import build_client
from iracing_client import IRacingError, load_config
from lap_charts import LapChartError, build_lap_chart, list_sessions
from supabase_client import CURATED_ROUNDS, SupabaseClient, SupabaseError
from sync_races import (
    STATE_DIR,
    append_log,
    build_supabase,
    load_lap_chart_queue,
    now_utc,
    save_lap_chart_queue,
)

DONE_FILE = STATE_DIR / "lap_charts_done.json"
_DEFAULT_DRY_RUN_ROUNDS = 2

# How long to keep retrying a round whose laps iRacing didn't have yet.
_RETRY_DAYS = 7


def load_done() -> set[int]:
    """Rounds with nothing left to upload. Missing/corrupt file = empty."""
    try:
        return set(json.loads(DONE_FILE.read_text(encoding="utf-8"))["subsession_ids"])
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def save_done(done: set[int]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    DONE_FILE.write_text(
        json.dumps({"updated": now_utc(), "subsession_ids": sorted(done)}, indent=2),
        encoding="utf-8",
    )


def compare(built: list[dict], stored: list[dict]) -> str:
    """Say how a rebuilt chart differs from the stored one.

    Matched on laps rather than cust_id, because the site's view swaps a hidden
    driver's cust_id for a stand-in.
    """

    def laps(driver: dict) -> tuple:
        return (
            driver["car_number"],
            tuple(driver["lap_times"]),
            tuple(driver["crossings"]),
            tuple(driver["flags"]),
        )

    ours, theirs = [laps(d) for d in built], [laps(d) for d in stored]
    if ours == theirs:
        return f"IDENTICAL to the chart on the site ({len(ours)} drivers)"
    same = len(set(ours) & set(theirs))
    if same == len(ours) == len(theirs):
        return f"same laps as the chart on the site, drivers in a different order ({same})"
    return (
        f"DIFFERENT from the chart on the site: {same} driver(s) identical, "
        f"{len(ours)} from iRacing, {len(theirs)} stored"
    )


def sync_round(
    iracing, supabase: SupabaseClient, subsession_id: int, charted: set, dry_run: bool
) -> tuple[int, bool, list[str]]:
    """Handle one round. Returns (charts added, whether any session had no usable
    laps, report lines)."""
    doc = iracing.get_subsession_result(subsession_id)
    added, skipped = 0, False
    lines: list[str] = []
    for session in list_sessions(doc):
        exists = (subsession_id, *session.key) in charted
        if exists and not dry_run:
            continue
        prefix = f"  {subsession_id} {session.label}: "
        try:
            drivers, summaries = build_lap_chart(
                iracing.get_lap_chart_data(subsession_id, session.simsession_number)
            )
        except LapChartError as exc:
            skipped = True
            lines.append(f"{prefix}skipped, {exc}")
            continue
        size = (
            f"{len(drivers)} drivers, {max(s['laps'] for s in summaries)} laps, "
            f"{sum(s['pit_stops'] for s in summaries)} pit stops"
        )
        if exists:
            stored = supabase.get_lap_chart_drivers(subsession_id, *session.key)
            lines.append(f"{prefix}{compare(drivers, stored)}")
        elif dry_run:
            lines.append(f"{prefix}would upload ({size})")
        elif supabase.add_lap_chart(subsession_id, *session.key, drivers, summaries):
            added += 1
            lines.append(f"{prefix}uploaded ({size})")
        else:
            lines.append(f"{prefix}already has a chart, left alone")
    return added, skipped, lines


def _older_than(start_time: str, days: int) -> bool:
    started = datetime.fromisoformat(start_time)
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return started < datetime.now(timezone.utc) - timedelta(days=days)


def sync_charts(
    iracing,
    supabase: SupabaseClient,
    *,
    dry_run: bool = False,
    limit: int | None = None,
    rounds: set[int] | None = None,
) -> int:
    """Add missing lap charts, newest round first. Returns 1 if any round failed.

    `rounds` names the rounds to check, finished or not; otherwise every
    unfinished round on the site is checked. A finished round leaves the nightly
    job's queue.
    """
    started = {
        row["subsession_id"]: row["start_time"]
        for row in supabase.select(
            CURATED_ROUNDS,
            "subsession_id,start_time",
            filters={"subsession_id": "gt.0"},
            order="start_time.desc,subsession_id.desc",
        )
    }
    charted = supabase.get_lap_chart_keys()
    done = load_done()

    if rounds:
        targets = [sid for sid in started if sid in rounds]
        absent = rounds - set(started)
        for sid in sorted(absent):
            print(f"  WARNING: {sid} is not an iRacing round on the site; no lap charts for it.")
        if absent and not dry_run:
            save_lap_chart_queue(load_lap_chart_queue() - absent)
    else:
        targets = [sid for sid in started if sid not in done]
    targets = targets[:limit]

    title = f"Lap charts {'DRY RUN' if dry_run else 'run'}: {now_utc()}"
    print(
        f"{title}\n  iRacing rounds on the site: {len(started)}. "
        f"Charts on the site: {len(charted)}. Rounds to check: {len(targets)}."
    )

    added, failed = 0, 0
    report: list[str] = []
    for sid in targets:
        try:
            count, skipped, lines = sync_round(iracing, supabase, sid, charted, dry_run)
        except (IRacingError, SupabaseError, requests.RequestException) as exc:
            # One bad round must not block the rest; it stays un-done and is retried.
            failed += 1
            lines = [f"  {sid}: FAILED, {exc}"]
        else:
            added += count
            if not dry_run and (not skipped or _older_than(started[sid], _RETRY_DAYS)):
                done.add(sid)
                save_done(done)
                save_lap_chart_queue(load_lap_chart_queue() - {sid})
        report += lines
        print("\n".join(lines))

    if dry_run:
        print("DRY RUN: no lap charts were written.")
    else:
        summary = f"  Rounds checked: {len(targets)}. Charts uploaded: {added}. Rounds failed: {failed}."
        append_log("\n".join([title, *report, summary]))
        print(summary)
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Upload missing iRacing lap charts.")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be uploaded; write nothing.")
    parser.add_argument("--limit", type=int, metavar="N", help="Handle at most N rounds, newest first.")
    parser.add_argument("--round", type=int, nargs="+", metavar="SUBSESSION_ID", help="Only these rounds.")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")

    config = load_config()
    limit = args.limit or (_DEFAULT_DRY_RUN_ROUNDS if args.dry_run and not args.round else None)
    return sync_charts(
        build_client(config),
        build_supabase(config),
        dry_run=args.dry_run,
        limit=limit,
        rounds=set(args.round) if args.round else None,
    )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (IRacingError, SupabaseError, requests.RequestException) as exc:
        append_log(f"Lap charts run FAILED: {now_utc()} — {exc}")
        print(f"Error: {exc}")
        raise SystemExit(1)
