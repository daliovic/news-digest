"""SQLite database (`<data_dir>/app.db`): WAL mode and numbered SQL migrations.

Migrations are files named `NNNN_<name>.sql` in `store/migrations/`. On open, every migration with a number
higher than the one in `schema_version` runs in its own transaction, in order. A database made by a newer
version of the app (a higher number than the code knows) is refused.
"""

import re
import sqlite3
from dataclasses import dataclass
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

DB_NAME = "app.db"
MIGRATION_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


class MigrationError(Exception):
    """The migrations are broken, or the database is newer than this app."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


def load_migrations(folder: Traversable | Path | None = None) -> list[Migration]:
    """Read the migration files, sorted by number. Numbers must be 1, 2, 3, ... with no gap."""
    folder = folder if folder is not None else resources.files("news_digest.store") / "migrations"
    found = []
    for entry in folder.iterdir():
        m = MIGRATION_NAME.match(entry.name)
        if m:
            found.append(Migration(int(m[1]), entry.name, entry.read_text(encoding="utf-8")))
        elif entry.name.endswith(".sql"):
            raise MigrationError(f"bad migration file name: {entry.name} (expected NNNN_name.sql)")
    found.sort(key=lambda mig: mig.version)
    for expected, mig in enumerate(found, 1):
        if mig.version != expected:
            raise MigrationError(f"migration numbers must be 1, 2, 3, ...: found {mig.name} at place {expected}")
    return found


def connect(path: Path, migrations: list[Migration] | None = None) -> sqlite3.Connection:
    """Open (or create) the database, turn on WAL mode and run any pending migrations."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        migrate(conn, migrations if migrations is not None else load_migrations())
    except BaseException:
        conn.close()
        raise
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    """The version stored in `schema_version`, or 0 for a new database."""
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'").fetchone()
    if not exists:
        return 0
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    return int(row[0]) if row else 0


def migrate(conn: sqlite3.Connection, migrations: list[Migration]) -> int:
    """Run pending migrations. Returns the new schema version.

    Another process (for example `serve` and a cron `run`) may migrate the same file at the same time, so the
    version is read again after `BEGIN IMMEDIATE` takes the write lock, and migrations already applied are skipped.
    """
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    latest = migrations[-1].version if migrations else 0
    current = _check_not_newer(schema_version(conn), latest)
    for mig in migrations:
        if mig.version <= current:
            continue
        try:
            conn.execute("BEGIN IMMEDIATE")
            current = _check_not_newer(schema_version(conn), latest)
            if mig.version <= current:  # another process applied it while we waited for the lock
                conn.execute("COMMIT")
                continue
            # executescript() would commit the open transaction first, so run statement by statement.
            for statement in _split_sql(mig.sql):
                conn.execute(statement)
            conn.execute("DELETE FROM schema_version")
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (mig.version,))
            conn.execute("COMMIT")
        except BaseException as e:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if isinstance(e, sqlite3.Error):
                raise MigrationError(f"migration {mig.name} failed: {e}") from e
            raise
        current = mig.version
    return current


def _check_not_newer(current: int, latest: int) -> int:
    if current > latest:
        raise MigrationError(
            f"the database is at schema version {current}, newer than this app knows ({latest}); upgrade news-digest"
        )
    return current


def _split_sql(sql: str) -> list[str]:
    """Split a migration into complete statements (sqlite3.complete_statement handles quotes and comments)."""
    statements, buffer = [], ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            if buffer.strip():
                statements.append(buffer.strip())
            buffer = ""
    if buffer.strip() and not _only_comments(buffer):
        raise MigrationError("migration ends with an incomplete statement")
    return statements


def _only_comments(text: str) -> bool:
    return all(not line.strip() or line.strip().startswith("--") for line in text.splitlines())
