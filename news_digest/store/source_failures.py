"""Sources that fail run after run, in the `source_failures` table (spec 4.3 and 6, Settings > Sources).

The digest pipeline calls `record()` once per run, after a fetch that was not cancelled, with the outcome of
each source it read (`pipeline.collect.source_outcomes`). A source with an error gets one more failed run in a
row; a source read without an error loses its row. Sources that were not read (muted, Reddit skipped) keep
their row as it is. Settings > Sources shows each row's streak in its source list, and counts the sources with at
least FAILING_RUNS failed runs in a row.
"""

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass

# Failed runs in a row before Settings flags a source. A constant, not a config key: one or two failures are
# often a short outage, and three daily runs in a row is a clear sign that the feed is broken or moved.
FAILING_RUNS = 3


@dataclass(frozen=True)
class Failing:
    source: str
    streak: int
    last_error: str
    last_run: str


def record(conn: sqlite3.Connection, run_id: str, outcomes: Mapping[str, str | None]) -> None:
    """Count one run: `outcomes` maps each source read in it to its error, or None when it had none."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        for source, error in outcomes.items():
            if error is None:
                conn.execute("DELETE FROM source_failures WHERE source = ?", (source,))
            else:
                conn.execute(
                    "INSERT INTO source_failures (source, streak, last_error, last_run) VALUES (?, 1, ?, ?) "
                    "ON CONFLICT (source) DO UPDATE SET streak = streak + 1, last_error = excluded.last_error, "
                    "last_run = excluded.last_run",
                    (source, error, run_id),
                )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def failing(conn: sqlite3.Connection, min_runs: int = FAILING_RUNS) -> list[Failing]:
    """Sources with at least `min_runs` failed runs in a row, the longest streak first."""
    rows = conn.execute(
        "SELECT source, streak, last_error, last_run FROM source_failures WHERE streak >= ? "
        "ORDER BY streak DESC, source",
        (min_runs,),
    ).fetchall()
    return [Failing(r[0], r[1], r[2], r[3]) for r in rows]
