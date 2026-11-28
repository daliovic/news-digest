"""The reader's feedback summary for ranking the next digest (architecture 3.4, step 2).

Ported from the old `feedback.py`: muted topics come from prefs; "more like" and "less like" are the `up` and
`down` events of the last `days` days, newest first, at most `limit` of each. Undone events are left out. When
one item has both an `up` and a `down` that are not undone, only the newest counts. `done` events do not change
the ranking. Each line reads `[area] headline (source)`, with empty parts left out, as in the old summary.
"""

import datetime as dt
import sqlite3
from collections.abc import Callable

from news_digest.pipeline.context import FeedbackSummary
from news_digest.store.prefs import get_pref

DAYS = 60
LIMIT = 20


def feedback_summary(
    conn: sqlite3.Connection,
    *,
    days: int = DAYS,
    limit: int = LIMIT,
    now: dt.datetime | None = None,
) -> FeedbackSummary:
    since = (now or dt.datetime.now(dt.UTC)) - dt.timedelta(days=days)
    rows = conn.execute(
        "SELECT id, run_id, item_key, kind, area, headline, source, created_at FROM feedback "
        "WHERE kind IN ('up', 'down') AND undone_at IS NULL"
    ).fetchall()
    newest: dict[tuple[str, str], tuple[dt.datetime, int, str, str]] = {}
    for row in rows:
        when = _parse_time(row["created_at"])
        if when is None or when < since:
            continue
        key = (row["run_id"], row["item_key"])
        candidate = (when, row["id"], row["kind"], _line(row["area"], row["headline"], row["source"]))
        if key not in newest or candidate[:2] > newest[key][:2]:
            newest[key] = candidate
    ordered = sorted(newest.values(), key=lambda c: c[:2], reverse=True)
    return FeedbackSummary(
        muted_topics=_muted_topics(conn),
        more_like=_unique(c[3] for c in ordered if c[2] == "up")[:limit],
        less_like=_unique(c[3] for c in ordered if c[2] == "down")[:limit],
    )


def feedback_step(conn: sqlite3.Connection, *, now: Callable[[], dt.datetime] | None = None):
    """The `feedback()` step of `DigestSteps`."""

    def feedback() -> FeedbackSummary:
        return feedback_summary(conn, now=now() if now else None)

    return feedback


def _muted_topics(conn: sqlite3.Connection) -> tuple[str, ...]:
    value = get_pref(conn, "muted_topics", [])
    if not isinstance(value, list):
        return ()
    return _unique(v.strip() for v in value if isinstance(v, str) and v.strip())


def _line(area: str | None, headline: str | None, source: str | None) -> str:
    parts = []
    if area:
        parts.append(f"[{area}]")
    parts.append(headline or "(no headline)")
    if source:
        parts.append(f"({source})")
    return " ".join(parts)


def _parse_time(value: str | None) -> dt.datetime | None:
    try:
        when = dt.datetime.fromisoformat(value or "")
    except ValueError:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=dt.UTC)


def _unique(values) -> tuple[str, ...]:
    seen, out = set(), []
    for v in values:
        if v.lower() not in seen:
            seen.add(v.lower())
            out.append(v)
    return tuple(out)
