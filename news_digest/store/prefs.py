"""Preferences in the `prefs` table (spec 4.4): one JSON value per key. A value in prefs wins over config."""

import json
import sqlite3
from typing import Any


def get_pref(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    """The JSON value stored for `key`, or `default` when there is none or it is not valid JSON."""
    row = conn.execute("SELECT value FROM prefs WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row[0])
    except json.JSONDecodeError:
        return default


def set_pref(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        "INSERT INTO prefs (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )


def muted_sources(conn: sqlite3.Connection) -> set[str]:
    """Muted source and outlet names, lowercased (the "Mute" button on digest items)."""
    value = get_pref(conn, "muted_sources", [])
    if not isinstance(value, list):
        return set()
    return {v.strip().lower() for v in value if isinstance(v, str) and v.strip()}
