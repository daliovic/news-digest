"""Feedback events in the `feedback` table (spec 4.3): the More / Less / Done buttons and Undo.

One row per event. An event is active until it is undone (`undone_at` set); rows are never deleted, so the
digest step (`pipeline/feedback.py`) and the settings list both read the same history.

Toggle rules (as in the old app): pressing a kind that is active for the item undoes it; pressing `up` while
`down` is active (or the other way round) undoes the opposite and adds the new one; `done` is independent of
`up` and `down`.
"""

import datetime as dt
import sqlite3
from dataclasses import dataclass

KINDS = ("up", "down", "done")
OPPOSITE = {"up": "down", "down": "up"}


@dataclass(frozen=True)
class Event:
    id: int
    run_id: str
    item_key: str
    kind: str
    area: str | None
    headline: str | None
    source: str | None
    created_at: str


def _now(now: dt.datetime | None) -> str:
    return (now or dt.datetime.now(dt.UTC)).isoformat(timespec="seconds")


def toggle(
    conn: sqlite3.Connection,
    run_id: str,
    item_key: str,
    kind: str,
    *,
    area: str | None = None,
    headline: str | None = None,
    source: str | None = None,
    now: dt.datetime | None = None,
) -> list[str]:
    """Press one feedback button. Returns the kinds active for the item afterwards, in KINDS order."""
    if kind not in KINDS:
        raise ValueError(f"unknown feedback kind: {kind}")
    stamp = _now(now)
    conn.execute("BEGIN IMMEDIATE")
    try:
        active = _active(conn, run_id, item_key)
        if kind in active:
            _undo_kinds(conn, run_id, item_key, (kind,), stamp)
        else:
            if kind in OPPOSITE:
                _undo_kinds(conn, run_id, item_key, (OPPOSITE[kind],), stamp)
            conn.execute(
                "INSERT INTO feedback (run_id, item_key, kind, area, headline, source, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, item_key, kind, area, headline, source, stamp),
            )
        state = _active(conn, run_id, item_key)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return [k for k in KINDS if k in state]


def undo(conn: sqlite3.Connection, event_id: int, *, now: dt.datetime | None = None) -> Event | None:
    """Undo one active event. Returns it, or None when there is no such active event."""
    row = conn.execute("SELECT * FROM feedback WHERE id = ? AND undone_at IS NULL", (event_id,)).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE feedback SET undone_at = ? WHERE id = ? AND undone_at IS NULL", (_now(now), event_id))
    return _event(row)


def state(conn: sqlite3.Connection, run_id: str, item_key: str) -> list[str]:
    """The kinds active for one item, in KINDS order."""
    active = _active(conn, run_id, item_key)
    return [k for k in KINDS if k in active]


def run_state(conn: sqlite3.Connection, run_id: str) -> dict[str, set[str]]:
    """The active kinds of every item of one run, by item key (for the pressed buttons of the digest page)."""
    out: dict[str, set[str]] = {}
    rows = conn.execute(
        "SELECT item_key, kind FROM feedback WHERE run_id = ? AND undone_at IS NULL", (run_id,)
    ).fetchall()
    for item_key, kind in rows:
        out.setdefault(item_key, set()).add(kind)
    return out


def recent(conn: sqlite3.Connection, limit: int = 60) -> list[Event]:
    """Active events, newest first (the "Recent feedback" list of the settings page).

    Sorted by `julianday(created_at)`, which reads the UTC offset: imported events (`news-digest import`) and new
    ones may carry different offsets, so the time strings alone do not sort in time order.
    """
    rows = conn.execute(
        "SELECT * FROM feedback WHERE undone_at IS NULL ORDER BY julianday(created_at) DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [_event(r) for r in rows]


def _active(conn: sqlite3.Connection, run_id: str, item_key: str) -> set[str]:
    rows = conn.execute(
        "SELECT kind FROM feedback WHERE run_id = ? AND item_key = ? AND undone_at IS NULL", (run_id, item_key)
    ).fetchall()
    return {r[0] for r in rows}


def _undo_kinds(conn: sqlite3.Connection, run_id: str, item_key: str, kinds: tuple[str, ...], stamp: str) -> None:
    marks = ", ".join("?" for _ in kinds)
    conn.execute(
        f"UPDATE feedback SET undone_at = ? WHERE run_id = ? AND item_key = ? AND kind IN ({marks}) "
        "AND undone_at IS NULL",
        (stamp, run_id, item_key, *kinds),
    )


def _event(row: sqlite3.Row) -> Event:
    return Event(
        id=row["id"],
        run_id=row["run_id"],
        item_key=row["item_key"],
        kind=row["kind"],
        area=row["area"],
        headline=row["headline"],
        source=row["source"],
        created_at=row["created_at"],
    )
