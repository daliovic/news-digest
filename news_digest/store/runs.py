"""Run folders under <data_dir>/runs/<run_id>/ and the `runs` table (spec 4.1 and 4.3)."""

import datetime as dt
import re
import sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo

RUN_ID = re.compile(r"^\d{4}-\d\d-\d\d-\d{4}$")
RUN_STATUSES = ("running", "ok", "failed", "cancelled")
DIGEST_VERSION = 3  # the `version` of digest.json


def is_current(digest: object) -> bool:
    """A digest.json of this app version (DIGEST_VERSION). Older ones (the classic flow before 0.2, and an
    imported archive) are listed in the archive but not shown, read out on the radio or used as history."""
    return isinstance(digest, dict) and digest.get("version") == DIGEST_VERSION


def new_run_id(now: dt.datetime, timezone: str) -> str:
    """`YYYY-MM-DD-HHMM` in the configured time zone. `now` must be aware."""
    return now.astimezone(ZoneInfo(timezone)).strftime("%Y-%m-%d-%H%M")


def run_dir(data_dir: Path, run_id: str) -> Path:
    if not RUN_ID.match(run_id):
        raise ValueError(f"not a run id: {run_id!r}")
    return data_dir / "runs" / run_id


def create_run_dir(data_dir: Path, run_id: str) -> Path:
    """Make runs/ and runs/<run_id>/ with mode 700 (run folders hold the model inputs and outputs).
    Raises FileExistsError when the run folder already exists."""
    folder = run_dir(data_dir, run_id)
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.mkdir(mode=0o700)
    return folder


def start_run(
    conn: sqlite3.Connection, run_id: str, created_at: str, method: str, model: str, window_hours: int
) -> None:
    conn.execute(
        "INSERT INTO runs (id, created_at, status, method, model, window_hours) VALUES (?, ?, 'running', ?, ?, ?)",
        (run_id, created_at, method, model, window_hours),
    )


def finish_run(
    conn: sqlite3.Connection,
    run_id: str,
    status: str,
    *,
    items: int | None = None,
    feed_errors: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cost_usd: float | None = None,
    error: str | None = None,
    web_searches: int | None = None,
) -> None:
    if status not in RUN_STATUSES or status == "running":
        raise ValueError(f"not a final run status: {status!r}")
    conn.execute(
        "UPDATE runs SET status = ?, items = ?, feed_errors = ?, input_tokens = ?, output_tokens = ?, cost_usd = ?, "
        "error = ?, web_searches = ? WHERE id = ?",
        (status, items, feed_errors, input_tokens, output_tokens, cost_usd, error, web_searches, run_id),
    )
