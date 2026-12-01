"""Preferences in the `prefs` table (spec 4.4): one JSON value per key. A value in prefs wins over config."""

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from news_digest.config import Config, check_window
from news_digest.radio import music as music_lib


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


MUTE_KINDS = {"source": "muted_sources", "topic": "muted_topics"}
MAX_MUTE_CHARS = 120
MAX_MUTED = 500


def muted_list(conn: sqlite3.Connection, kind: str) -> list[str]:
    """The muted sources or topics as saved (`kind` is "source" or "topic"), without bad entries."""
    value = get_pref(conn, MUTE_KINDS[kind], [])
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v.strip()]


def add_muted(conn: sqlite3.Connection, kind: str, value: str) -> list[str]:
    """Add one source or topic to its muted list (no repeat, case-insensitive). Returns the new list."""
    current = muted_list(conn, kind)
    if value.lower() not in {v.lower() for v in current}:
        current.append(value)
        set_pref(conn, MUTE_KINDS[kind], current[-MAX_MUTED:])
    return current


def remove_muted(conn: sqlite3.Connection, kind: str, value: str) -> list[str]:
    """Remove one source or topic from its muted list (case-insensitive, every copy). Returns the new list."""
    current = muted_list(conn, kind)
    kept = [v for v in current if v.strip().lower() != value.strip().lower()]
    if kept != current:
        set_pref(conn, MUTE_KINDS[kind], kept)
    return kept


def clean_entry(value: object) -> str | None:
    """One muted source or topic: one line of text, control characters removed, spaces joined, at most
    MAX_MUTE_CHARS characters. None when nothing is left or it is too long."""
    if not isinstance(value, str):
        return None
    text = " ".join("".join(ch for ch in value if ch.isprintable() or ch.isspace()).split())
    if not text or len(text) > MAX_MUTE_CHARS:
        return None
    return text


SCHEDULE_TIME = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
DEFAULT_SCHEDULE_TIME = "08:00"


@dataclass(frozen=True)
class Prefs:
    """The preferences the app edits (spec 4.4), with config defaults filled in. A value in prefs wins."""

    window: str
    schedule_enabled: bool
    schedule_time: str
    radio_auto: bool
    music: str  # a bundled track ("music/<file>") or the config's own file (radio.music.choices)
    muted_sources: tuple[str, ...]
    muted_topics: tuple[str, ...]


def load_prefs(conn: sqlite3.Connection | None, cfg: Config) -> Prefs:
    """Saved preferences over the config defaults. A saved value that is no longer valid (for example a music file
    no longer offered) falls back to the config. `conn` None means no database yet. There is no model preference:
    a run uses `[text] model` unless the Run page picks another of `[text] models`."""

    def pref(key: str) -> Any:
        return get_pref(conn, key) if conn is not None else None

    window = pref("window")
    if not isinstance(window, str) or check_window(window) is not None:
        window = cfg.digest.window
    enabled = pref("schedule_enabled")
    time = pref("schedule_time")
    radio = pref("radio_auto")
    music = pref("music")
    return Prefs(
        window=window,
        schedule_enabled=enabled if isinstance(enabled, bool) else False,
        schedule_time=time if isinstance(time, str) and SCHEDULE_TIME.match(time) else DEFAULT_SCHEDULE_TIME,
        radio_auto=radio if isinstance(radio, bool) else cfg.radio.auto_after_digest,
        music=music if music_lib.is_choice(cfg, music) else cfg.radio.music,
        muted_sources=tuple(muted_list(conn, "source")) if conn is not None else (),
        muted_topics=tuple(muted_list(conn, "topic")) if conn is not None else (),
    )


GENERAL_KEYS = ("window", "schedule_enabled", "schedule_time", "radio_auto", "music")


def save_prefs(conn: sqlite3.Connection, prefs: Prefs) -> None:
    """Write the General preferences (Settings > General) in one transaction (the values must already be valid).
    The muted lists are saved by `save_mutes`."""
    _write(conn, {key: getattr(prefs, key) for key in GENERAL_KEYS})


def save_mutes(conn: sqlite3.Connection, sources: tuple[str, ...], topics: tuple[str, ...]) -> None:
    """Write both muted lists (Settings > Feedback) in one transaction (the entries must already be clean)."""
    _write(conn, {"muted_sources": list(sources), "muted_topics": list(topics)})


def _write(conn: sqlite3.Connection, values: dict[str, Any]) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        for key, value in values.items():
            set_pref(conn, key, value)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
