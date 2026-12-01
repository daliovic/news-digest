"""Accounts for `remote_access = "login"` (architecture section 7): users, password hashes and sessions.

The store is a SQLite file of its own, `accounts.db`, with numbered migrations in `store/accounts_migrations/`
(the same rules as `app.db`). Its place is decided only by `accounts_db_path`: today the data folder, later a
server folder shared by many users (Option B).

Rules:
- Passwords are hashed with argon2id (argon2-cffi defaults). A hash made with older parameters is replaced at the
  next good login.
- Session tokens and write tokens are never stored: only their SHA-256. The write token of a session is derived
  from the session token (HMAC), so a page can show it while the database holds only its hash.
- Sessions last 30 days and roll: using a session moves its end forward (at most once per `TOUCH_EVERY_S`).
- A disabled user cannot log in, and their sessions are deleted.
- Unknown email, wrong password and disabled user give the same answer (`None`) and take about the same time.
"""

import contextlib
import datetime as dt
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from news_digest.store import db

ACCOUNTS_DB_NAME = "accounts.db"
ROLES = ("admin", "user")
STATUSES = ("active", "disabled")
PASSWORD_PROVIDER = "password"

SESSION_DAYS = 30
SESSION_S = SESSION_DAYS * 24 * 3600
TOUCH_EVERY_S = 5 * 60  # a used session moves its end forward at most this often (one write per 5 minutes)
REAUTH_S = 10 * 60  # a provider save needs the password entered in the last 10 minutes
MIN_PASSWORD = 10
MAX_PASSWORD = 1024  # characters; argon2 takes any length, this only keeps a request from being huge
MAX_EMAIL = 254
MAX_USER_AGENT = 200
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+$")
CSRF_LABEL = b"news-digest write token"

_MIGRATIONS: list[db.Migration] | None = None


class AccountError(Exception):
    """A user command cannot be done (bad email, unknown user, weak password). The message is safe to show."""


def accounts_db_path(data_dir: Path) -> Path:
    """Where `accounts.db` lives. The only place that decides it (Option B moves it to a server folder)."""
    return data_dir / ACCOUNTS_DB_NAME


def migrations() -> list[db.Migration]:
    global _MIGRATIONS
    if _MIGRATIONS is None:
        _MIGRATIONS = db.load_migrations(resources.files("news_digest.store") / "accounts_migrations")
    return _MIGRATIONS


def normalize_email(value: str) -> str:
    """The email in lowercase without spaces around it. Raises AccountError when it does not look like one."""
    email = value.strip().lower() if isinstance(value, str) else ""
    if not email or len(email) > MAX_EMAIL or not EMAIL.match(email):
        raise AccountError("not an email address like you@example.com")
    return email


def password_problem(password: str) -> str | None:
    """Why a new password is refused, or None."""
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        return f"the password must have at least {MIN_PASSWORD} characters"
    if len(password) > MAX_PASSWORD:
        return f"the password must have at most {MAX_PASSWORD} characters"
    return None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def csrf_token(session_token: str) -> str:
    """The write token of a session, derived from its session token."""
    return hmac.new(session_token.encode(), CSRF_LABEL, hashlib.sha256).hexdigest()


def _iso(t: float) -> str:
    return dt.datetime.fromtimestamp(int(t), dt.UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class User:
    id: int
    email: str
    role: str
    status: str
    created_at: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


@dataclass(frozen=True)
class Session:
    """A valid session of an active user, as read at the start of a request."""

    id: int
    user_id: int
    email: str
    role: str
    created_at: str
    expires_at: str
    last_seen: str
    reauth_at: str
    user_agent: str
    csrf_hash: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def csrf_ok(self, given: str | None) -> bool:
        """Is `given` this session's write token? (constant time)"""
        return bool(given) and hmac.compare_digest(token_hash(given), self.csrf_hash)


@dataclass(frozen=True)
class NewSession:
    token: str  # the cookie value; shown once, never stored
    session: Session


class Accounts:
    """The accounts store. Every call opens its own connection, so it is safe from any thread."""

    def __init__(
        self, path: Path, clock: Callable[[], float] = time.time, hasher: PasswordHasher | None = None
    ) -> None:
        self.path = path
        self.clock = clock
        self.hasher = hasher or PasswordHasher()
        self._dummy: str | None = None

    @contextlib.contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        new = not self.path.exists()
        conn = db.connect(self.path, migrations())
        if new:
            with contextlib.suppress(OSError):
                self.path.chmod(0o600)
        try:
            yield conn
        finally:
            conn.close()

    def _now(self) -> float:
        return self.clock()

    # --- users

    def add_user(self, email: str, password: str, role: str = "user") -> User:
        email = normalize_email(email)
        if role not in ROLES:
            raise AccountError(f"role must be one of: {', '.join(ROLES)}")
        problem = password_problem(password)
        if problem:
            raise AccountError(problem)
        hashed = self.hasher.hash(password)
        with self._conn() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "INSERT INTO users (email, password_hash, role, status, created_at) VALUES (?, ?, ?, 'active', ?)",
                    (email, hashed, role, _iso(self._now())),
                )
                conn.execute(
                    "INSERT INTO identities (user_id, provider, subject) VALUES (?, ?, ?)",
                    (cur.lastrowid, PASSWORD_PROVIDER, email),
                )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
                raise AccountError(f"a user with the email {email} already exists") from None
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        user = self.get_user(email)
        assert user is not None
        return user

    def get_user(self, email: str) -> User | None:
        try:
            email = normalize_email(email)
        except AccountError:
            return None
        with self._conn() as conn:
            row = conn.execute("SELECT id, email, role, status, created_at FROM users WHERE email = ?", (email,))
            found = row.fetchone()
        return User(**dict(found)) if found else None

    def require_user(self, email: str) -> User:
        user = self.get_user(email)
        if user is None:
            raise AccountError(f"no user with the email {normalize_email(email)}")
        return user

    def list_users(self) -> list[tuple[User, int]]:
        """Every user with the number of sessions that have not ended."""
        now = _iso(self._now())
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT u.id, u.email, u.role, u.status, u.created_at, "
                "(SELECT COUNT(*) FROM sessions s WHERE s.user_id = u.id AND s.expires_at > ?) AS sessions "
                "FROM users u ORDER BY u.id",
                (now,),
            ).fetchall()
        return [(User(r["id"], r["email"], r["role"], r["status"], r["created_at"]), r["sessions"]) for r in rows]

    def has_active_admin(self) -> bool:
        if not self.path.exists():
            return False
        with self._conn() as conn:
            row = conn.execute("SELECT 1 FROM users WHERE role = 'admin' AND status = 'active' LIMIT 1").fetchone()
        return row is not None

    def set_password(self, email: str, password: str) -> int:
        """Set a new password (admin reset from the command line). Ends every session of the user; returns how
        many were ended."""
        user = self.require_user(email)
        problem = password_problem(password)
        if problem:
            raise AccountError(problem)
        self._store_hash(user.id, self.hasher.hash(password))
        return self.revoke_user_sessions(user.id)

    def set_status(self, email: str, status: str) -> int:
        """Enable or disable a user. Disabling ends every session of the user; returns how many were ended."""
        if status not in STATUSES:
            raise AccountError(f"status must be one of: {', '.join(STATUSES)}")
        user = self.require_user(email)
        with self._conn() as conn:
            conn.execute("UPDATE users SET status = ? WHERE id = ?", (status, user.id))
        return self.revoke_user_sessions(user.id) if status == "disabled" else 0

    def _store_hash(self, user_id: int, hashed: str) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hashed, user_id))

    # --- passwords

    def authenticate(self, email: str, password: str) -> User | None:
        """The active user with this email and password, else None (same answer and about the same time for an
        unknown email, a wrong password and a disabled user). Rehashes an old hash after a good password."""
        try:
            email = normalize_email(email)
        except AccountError:
            email = ""
        row = None
        if email and isinstance(password, str) and len(password) <= MAX_PASSWORD:
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT id, email, role, status, created_at, password_hash FROM users WHERE email = ?", (email,)
                ).fetchone()
        if row is None or not row["password_hash"]:
            self._verify(self._dummy_hash(), password if isinstance(password, str) else "")
            return None
        if not self._verify(row["password_hash"], password) or row["status"] != "active":
            return None
        self._maybe_rehash(row["id"], row["password_hash"], password)
        return User(row["id"], row["email"], row["role"], row["status"], row["created_at"])

    def check_password(self, user_id: int, password: str) -> bool:
        """Is this the password of this active user? (for a password change and the confirm step)"""
        if not isinstance(password, str) or len(password) > MAX_PASSWORD:
            return False
        with self._conn() as conn:
            row = conn.execute("SELECT password_hash, status FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None or not row["password_hash"]:
            self._verify(self._dummy_hash(), password)
            return False
        ok = self._verify(row["password_hash"], password) and row["status"] == "active"
        if ok:
            self._maybe_rehash(user_id, row["password_hash"], password)
        return ok

    def change_password(self, user_id: int, new_password: str, keep_session_id: int | None) -> int:
        """Store a new password (the caller checked the current one). Ends the user's other sessions; returns how
        many were ended."""
        problem = password_problem(new_password)
        if problem:
            raise AccountError(problem)
        self._store_hash(user_id, self.hasher.hash(new_password))
        return self.revoke_user_sessions(user_id, except_id=keep_session_id)

    def _verify(self, hashed: str, password: str) -> bool:
        try:
            return self.hasher.verify(hashed, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    def _maybe_rehash(self, user_id: int, hashed: str, password: str) -> None:
        try:
            needs = self.hasher.check_needs_rehash(hashed)
        except InvalidHashError:
            needs = True
        if needs:
            self._store_hash(user_id, self.hasher.hash(password))

    def _dummy_hash(self) -> str:
        if self._dummy is None:
            self._dummy = self.hasher.hash(secrets.token_urlsafe(16))
        return self._dummy

    # --- sessions

    def create_session(self, user_id: int, user_agent: str = "") -> NewSession:
        """A new session (the password was just entered, so it also counts as a confirm step)."""
        token = secrets.token_urlsafe(32)
        now = self._now()
        agent = (user_agent or "")[:MAX_USER_AGENT]
        with self._conn() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (_iso(now),))
            conn.execute(
                "INSERT INTO sessions (token_hash, csrf_hash, user_id, created_at, expires_at, last_seen, reauth_at, "
                "user_agent) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    token_hash(token),
                    token_hash(csrf_token(token)),
                    user_id,
                    _iso(now),
                    _iso(now + SESSION_S),
                    _iso(now),
                    _iso(now),
                    agent,
                ),
            )
        found = self.lookup(token, touch=False)
        assert found is not None
        return NewSession(token, found[0])

    def lookup(self, token: str | None, *, touch: bool = True) -> tuple[Session, bool] | None:
        """The session of this cookie value when it is valid and its user is active, and whether its end was moved
        forward (the cookie must then be sent again). An ended session is deleted."""
        if not token or len(token) > 200:
            return None
        if not self.path.exists():
            return None
        now = self._now()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT s.*, u.email, u.role, u.status FROM sessions s JOIN users u ON u.id = s.user_id "
                "WHERE s.token_hash = ?",
                (token_hash(token),),
            ).fetchone()
            if row is None:
                return None
            if row["expires_at"] <= _iso(now) or row["status"] != "active":
                conn.execute("DELETE FROM sessions WHERE id = ?", (row["id"],))
                return None
            refreshed = False
            last_seen, expires_at = row["last_seen"], row["expires_at"]
            if touch and last_seen <= _iso(now - TOUCH_EVERY_S):
                last_seen, expires_at = _iso(now), _iso(now + SESSION_S)
                conn.execute(
                    "UPDATE sessions SET last_seen = ?, expires_at = ? WHERE id = ?", (last_seen, expires_at, row["id"])
                )
                refreshed = True
        session = Session(
            id=row["id"],
            user_id=row["user_id"],
            email=row["email"],
            role=row["role"],
            created_at=row["created_at"],
            expires_at=expires_at,
            last_seen=last_seen,
            reauth_at=row["reauth_at"],
            user_agent=row["user_agent"],
            csrf_hash=row["csrf_hash"],
        )
        return session, refreshed

    def recently_confirmed(self, session: Session) -> bool:
        """Was the password entered in this session in the last `REAUTH_S` seconds?"""
        return session.reauth_at > _iso(self._now() - REAUTH_S)

    def mark_confirmed(self, session_id: int) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE sessions SET reauth_at = ? WHERE id = ?", (_iso(self._now()), session_id))

    def revoke(self, session_id: int) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

    def revoke_user_sessions(self, user_id: int, except_id: int | None = None) -> int:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE user_id = ? AND id IS NOT ?", (user_id, except_id))
            return cur.rowcount

    def sessions_for(self, user_id: int) -> list[Session]:
        """The user's sessions that have not ended, newest first."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT s.*, u.email, u.role FROM sessions s JOIN users u ON u.id = s.user_id "
                "WHERE s.user_id = ? AND s.expires_at > ? ORDER BY s.last_seen DESC",
                (user_id, _iso(self._now())),
            ).fetchall()
        return [
            Session(
                id=r["id"],
                user_id=r["user_id"],
                email=r["email"],
                role=r["role"],
                created_at=r["created_at"],
                expires_at=r["expires_at"],
                last_seen=r["last_seen"],
                reauth_at=r["reauth_at"],
                user_agent=r["user_agent"],
                csrf_hash=r["csrf_hash"],
            )
            for r in rows
        ]
