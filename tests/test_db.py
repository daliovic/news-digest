import sqlite3
from pathlib import Path

import pytest

from news_digest.store import db

TABLES = {"runs", "jobs", "feedback", "tts_usage", "prefs", "source_failures", "source_proposals", "schema_version"}
LATEST = len(db.load_migrations())  # the version of a new database
NEXT = f"{LATEST + 1:04d}"  # the number of a test migration after the real ones


def tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {r[0] for r in rows}


def columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def copy_migrations(tmp_path: Path) -> Path:
    folder = tmp_path / "migrations"
    folder.mkdir()
    for mig in db.load_migrations():
        (folder / mig.name).write_text(mig.sql, encoding="utf-8")
    return folder


def test_empty_db_gets_every_table_and_wal(tmp_path):
    conn = db.connect(tmp_path / "data" / db.DB_NAME)
    assert tables(conn) >= TABLES
    assert db.schema_version(conn) == len(db.load_migrations())
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 1
    conn.close()


def test_tables_have_the_columns_of_spec_4_3(tmp_path):
    conn = db.connect(tmp_path / db.DB_NAME)
    assert columns(conn, "runs") == [
        "id",
        "created_at",
        "status",
        "method",
        "model",
        "window_hours",
        "items",
        "feed_errors",
        "input_tokens",
        "output_tokens",
        "cost_usd",
        "error",
        "has_radio",
        "web_searches",
    ]
    assert columns(conn, "jobs") == ["id", "kind", "run_id", "status", "trigger", "started_at", "ended_at", "error"]
    assert columns(conn, "feedback") == [
        "id",
        "run_id",
        "item_key",
        "kind",
        "area",
        "headline",
        "source",
        "created_at",
        "undone_at",
    ]
    assert columns(conn, "tts_usage") == [
        "id",
        "provider",
        "model",
        "day",
        "job_id",
        "ok",
        "input_tokens",
        "output_tokens",
        "cost_usd",
        "created_at",
        "kind",
    ]
    assert columns(conn, "prefs") == ["key", "value"]
    assert columns(conn, "source_failures") == ["source", "streak", "last_error", "last_run"]
    assert columns(conn, "source_proposals") == [
        "id", "url", "feed_url", "title", "site_name", "area", "section", "language", "reason", "check_ok",
        "check_detail", "items", "recent_items", "status", "job_id", "created_at", "decided_at",
    ]  # fmt: skip
    assert columns(conn, "schema_version") == ["version"]
    conn.close()


def test_enum_columns_refuse_unknown_values(tmp_path):
    conn = db.connect(tmp_path / db.DB_NAME)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO runs (id, created_at, status) VALUES ('x', 'now', 'weird')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO jobs (kind, status, trigger) VALUES ('digest', 'queued', 'cron')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO feedback (run_id, item_key, kind, created_at) VALUES ('r', 'k', 'meh', 'now')")
    conn.close()


def test_existing_db_keeps_data_and_does_not_rerun(tmp_path):
    path = tmp_path / db.DB_NAME
    conn = db.connect(path)
    conn.execute("INSERT INTO prefs (key, value) VALUES ('window', '\"24h\"')")
    conn.close()

    conn = db.connect(path)
    assert conn.execute("SELECT value FROM prefs WHERE key = 'window'").fetchone()[0] == '"24h"'
    assert db.schema_version(conn) == LATEST
    assert conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 1
    conn.close()


def test_existing_db_runs_only_new_migrations(tmp_path):
    path = tmp_path / db.DB_NAME
    conn = db.connect(path)
    conn.execute("INSERT INTO runs (id, created_at, status) VALUES ('2026-11-28-0800', 'now', 'ok')")
    conn.close()

    folder = copy_migrations(tmp_path)
    (folder / f"{NEXT}_add_note.sql").write_text(
        "-- test migration\nALTER TABLE runs ADD COLUMN note TEXT;\nCREATE TABLE extra (id INTEGER PRIMARY KEY);\n",
        encoding="utf-8",
    )
    conn = db.connect(path, db.load_migrations(folder))
    assert db.schema_version(conn) == LATEST + 1
    assert "note" in columns(conn, "runs")
    assert "extra" in tables(conn)
    assert conn.execute("SELECT status FROM runs").fetchone()[0] == "ok"
    conn.close()


def test_failed_migration_rolls_back(tmp_path):
    path = tmp_path / db.DB_NAME
    db.connect(path).close()
    folder = copy_migrations(tmp_path)
    (folder / f"{NEXT}_broken.sql").write_text(
        "CREATE TABLE half_done (id INTEGER);\nINSERT INTO no_such_table VALUES (1);\n", encoding="utf-8"
    )
    with pytest.raises(db.MigrationError, match=rf"{NEXT}_broken\.sql"):
        db.connect(path, db.load_migrations(folder))
    conn = db.connect(path)
    assert db.schema_version(conn) == LATEST
    assert "half_done" not in tables(conn)
    conn.close()


def test_db_newer_than_app_is_refused(tmp_path):
    path = tmp_path / db.DB_NAME
    conn = db.connect(path)
    conn.execute("UPDATE schema_version SET version = 99")
    conn.close()
    with pytest.raises(db.MigrationError, match="newer than this app"):
        db.connect(path)


def test_migration_numbers_must_have_no_gap(tmp_path):
    folder = copy_migrations(tmp_path)
    (folder / f"{LATEST + 2:04d}_skip.sql").write_text("SELECT 1;\n", encoding="utf-8")
    with pytest.raises(db.MigrationError, match="1, 2, 3"):
        db.load_migrations(folder)


def test_bad_migration_file_name_is_refused(tmp_path):
    folder = copy_migrations(tmp_path)
    (folder / "two.sql").write_text("SELECT 1;\n", encoding="utf-8")
    with pytest.raises(db.MigrationError, match="bad migration file name"):
        db.load_migrations(folder)


def test_incomplete_statement_is_refused():
    with pytest.raises(db.MigrationError, match="incomplete"):
        db._split_sql("CREATE TABLE x (id INTEGER)")


class RacyConnection(sqlite3.Connection):
    """Lets another process migrate the same file just before this connection takes the write lock."""

    other_path: Path | None = None

    def execute(self, sql, *args):
        if sql == "BEGIN IMMEDIATE" and RacyConnection.other_path is not None:
            path, RacyConnection.other_path = RacyConnection.other_path, None
            db.connect(path).close()
        return super().execute(sql, *args)


def test_concurrent_first_open_does_not_rerun_migrations(tmp_path):
    path = tmp_path / db.DB_NAME
    conn = sqlite3.connect(path, isolation_level=None, factory=RacyConnection)
    RacyConnection.other_path = path
    try:
        assert db.migrate(conn, db.load_migrations()) == LATEST
        assert RacyConnection.other_path is None  # the other connection did run first
        assert conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 1
        assert tables(conn) >= TABLES
    finally:
        RacyConnection.other_path = None
        conn.close()
