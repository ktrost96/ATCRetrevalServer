"""Supabase (PostgREST) client for pushing curated iRacing data to the site DB.

The ATC website's database is a Supabase Postgres exposed via PostgREST at
`<url>/rest/v1/<table>`. This local server is a trusted backend: it authenticates
with the **service-role key**, which bypasses Row-Level Security, so it can write
race rows without needing a policy of its own. The public website reads the
curated tables (and the cust_id-free `race_results` view) with the anon key.

The service-role key is a secret — it lives only in the git-ignored config.json
and is never logged.

**Writes are upserts and there is no DELETE anywhere in this module.** That is
load-bearing, not just caution: `penalties` carries an `ON DELETE CASCADE` FK to
`curated_race_results`, so deleting a driver's result row would silently destroy
that driver's steward penalty history.
"""
from __future__ import annotations

from typing import Any, Iterator

import requests

CURATED_ROUNDS = "curated_rounds"
CURATED_RACE_RESULTS = "curated_race_results"
CURATED_QUALIFYING = "curated_qualifying"
LAP_CHARTS_VIEW = "session_lap_charts_shown"
ADD_LAP_CHART_RPC = "add_session_lap_chart"


class SupabaseError(RuntimeError):
    """Raised when a Supabase REST call fails."""


class SupabaseClient:
    def __init__(self, url: str, api_key: str) -> None:
        self._base = url.rstrip("/") + "/rest/v1"
        self._session = requests.Session()
        self._session.headers.update(
            {
                "apikey": api_key,
                "Authorization": f"Bearer {api_key}",
            }
        )

    # -- reads --------------------------------------------------------------
    def select(
        self,
        table: str,
        columns: str,
        filters: dict[str, str] | None = None,
        order: str | None = None,
        page_size: int = 1000,
    ) -> Iterator[dict[str, Any]]:
        """Yield every row of `table`, paging through PostgREST.

        `filters` are raw PostgREST predicates, e.g. {"status": "eq.provisional"}.
        """
        offset = 0
        while True:
            params: dict[str, Any] = {
                "select": columns,
                "order": order or columns.split(",")[0] + ".asc",
                "limit": page_size,
                "offset": offset,
            }
            params.update(filters or {})
            resp = self._session.get(f"{self._base}/{table}", params=params, timeout=60)
            if resp.status_code != 200:
                raise SupabaseError(
                    f"GET {table}({columns}) -> HTTP {resp.status_code}: {resp.text[:300]}"
                )
            rows = resp.json()
            yield from rows
            if len(rows) < page_size:
                return
            offset += page_size

    def get_curated_subsession_ids(self) -> set[int]:
        """Subsession IDs already present in curated_rounds."""
        return {
            value
            for row in self.select(CURATED_ROUNDS, "subsession_id")
            if isinstance(value := row.get("subsession_id"), int)
        }

    def get_subsession_ids_with_results(self) -> set[int]:
        """Subsession IDs that have at least one curated_race_results row.

        A round whose header landed but whose driver rows didn't (a write that
        failed partway) is in curated_rounds yet absent here — the sync uses
        that gap to find and repair half-written rounds. Ordered on the full
        natural key so offset paging is stable.
        """
        return {
            value
            for row in self.select(
                CURATED_RACE_RESULTS,
                "subsession_id",
                order="subsession_id.asc,race_number.asc,cust_id.asc",
            )
            if isinstance(value := row.get("subsession_id"), int)
        }

    def get_provisional_subsession_ids(self, since: str) -> set[int]:
        """Provisional races that started on/after `since` (ISO-8601 UTC).

        These are the races whose baseline is still worth re-pulling: nobody has
        finalized them yet, and they're recent enough that iRacing may still
        correct the result. Finalized races are never re-fetched.
        """
        rows = self.select(
            CURATED_ROUNDS,
            "subsession_id",
            filters={"status": "eq.provisional", "start_time": f"gte.{since}"},
        )
        return {
            value for row in rows if isinstance(value := row.get("subsession_id"), int)
        }

    # -- writes -------------------------------------------------------------
    def _upsert(self, table: str, rows: list[dict[str, Any]], on_conflict: str) -> int:
        """POST rows with merge-duplicates. Returns the number of rows sent.

        Columns absent from the payload keep their DB default on insert and are
        left untouched on conflict — that is exactly how `status`,
        `penalty_points` and `adjusted_position` survive a re-sync.
        """
        if not rows:
            return 0
        resp = self._session.post(
            f"{self._base}/{table}",
            params={"on_conflict": on_conflict},
            headers={
                "Content-Type": "application/json",
                "Prefer": "resolution=merge-duplicates,return=minimal",
            },
            json=rows,
            timeout=90,
        )
        if resp.status_code not in (200, 201, 204):
            raise SupabaseError(
                f"Upsert {table} ({len(rows)} row(s)) -> "
                f"HTTP {resp.status_code}: {resp.text[:300]}"
            )
        return len(rows)

    def upsert_curated_rounds(self, rows: list[dict[str, Any]]) -> int:
        """Upsert round header rows. Must run BEFORE their driver rows (FK)."""
        return self._upsert(CURATED_ROUNDS, rows, "subsession_id")

    def upsert_curated_race_results(self, rows: list[dict[str, Any]]) -> int:
        """Upsert per-driver-per-race rows. Their parent round must already exist."""
        return self._upsert(
            CURATED_RACE_RESULTS, rows, "subsession_id,race_number,cust_id"
        )

    def upsert_curated_qualifying(self, rows: list[dict[str, Any]]) -> int:
        """Upsert per-driver qualifying rows. Round-level, so no race_number.

        Feeds the Class Pole bonus (rulebook 18.3 §2.26.2), which cannot be
        derived from starting_position: a sprint round reverse-grids its feature,
        and grid penalties decouple grid from qualifying even in endurance rounds.
        """
        return self._upsert(CURATED_QUALIFYING, rows, "subsession_id,cust_id")

    # -- lap charts ---------------------------------------------------------
    def get_lap_chart_keys(self) -> set[tuple[int, str, int]]:
        """(subsession_id, session, race_number) of every chart on the site."""
        return {
            (row["subsession_id"], row["session"], row["race_number"])
            for row in self.select(
                LAP_CHARTS_VIEW,
                "subsession_id,session,race_number",
                order="subsession_id.asc,session.asc,race_number.asc",
            )
        }

    def get_lap_chart_drivers(
        self, subsession_id: int, session: str, race_number: int
    ) -> list[dict[str, Any]]:
        """One stored chart's driver records (hidden drivers have a stand-in cust_id)."""
        rows = self.select(
            LAP_CHARTS_VIEW,
            "drivers",
            filters={
                "subsession_id": f"eq.{subsession_id}",
                "session": f"eq.{session}",
                "race_number": f"eq.{race_number}",
            },
            order="subsession_id.asc",
        )
        return next((row["drivers"] for row in rows), [])

    def add_lap_chart(
        self,
        subsession_id: int,
        session: str,
        race_number: int,
        drivers: list[dict[str, Any]],
        summaries: list[dict[str, Any]],
    ) -> bool:
        """Store a chart unless the session already has one. True if it was stored.

        The database function runs the site's own upload checks and never
        replaces an existing chart, so a manual upload always wins.
        """
        resp = self._session.post(
            f"{self._base}/rpc/{ADD_LAP_CHART_RPC}",
            json={
                "p_subsession_id": subsession_id,
                "p_session": session,
                "p_race_number": race_number,
                "p_drivers": drivers,
                "p_summaries": summaries,
            },
            timeout=90,
        )
        if resp.status_code != 200:
            raise SupabaseError(
                f"Lap chart {subsession_id} {session} {race_number} -> "
                f"HTTP {resp.status_code}: {resp.text[:300]}"
            )
        return resp.json() is True
