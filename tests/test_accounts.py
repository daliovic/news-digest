"""The accounts store of login mode (architecture section 7): users, argon2id hashes, sessions."""

import sqlite3
import stat

import pytest

from news_digest.accounts import (
    REAUTH_S,
    SESSION_S,
    TOUCH_EVERY_S,
    AccountError,
    Accounts,
    accounts_db_path,
    csrf_token,
    token_hash,
)
from tests.auth_helpers import PASSWORD, Clock, cheap_hasher


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def accounts(tmp_path, clock):
    return Accounts(accounts_db_path(tmp_path), clock=clock, hasher=cheap_hasher())


def test_path_is_in_the_data_folder_and_the_file_is_private(tmp_path, accounts):
    assert accounts.path == tmp_path / "accounts.db"
    accounts.add_user("me@example.com", PASSWORD, "admin")
    assert stat.S_IMODE(accounts.path.stat().st_mode) == 0o600


def test_schema_has_the_multi_user_tables(accounts):
    accounts.add_user("me@example.com", PASSWORD, "admin")
    conn = sqlite3.connect(accounts.path)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"users", "identities", "sessions", "invites"} <= tables
    assert conn.execute("SELECT provider, subject FROM identities").fetchall() == [("password", "me@example.com")]
    conn.close()


def test_password_is_stored_as_argon2id(accounts):
    accounts.add_user("Me@Example.com ", PASSWORD, "admin")
    conn = sqlite3.connect(accounts.path)
    [(email, hashed)] = conn.execute("SELECT email, password_hash FROM users").fetchall()
    conn.close()
    assert email == "me@example.com"
    assert hashed.startswith("$argon2id$") and PASSWORD not in hashed


@pytest.mark.parametrize(
    ("email", "password", "role", "message"),
    [
        ("not-an-email", PASSWORD, "user", "email"),
        ("me@example.com", "short", "user", "at least 10"),
        ("me@example.com", "x" * 1025, "user", "at most"),
        ("me@example.com", PASSWORD, "root", "role"),
    ],
)
def test_add_user_refuses_bad_values(accounts, email, password, role, message):
    with pytest.raises(AccountError, match=message):
        accounts.add_user(email, password, role)


def test_email_is_unique_without_case(accounts):
    accounts.add_user("me@example.com", PASSWORD)
    with pytest.raises(AccountError, match="already exists"):
        accounts.add_user("ME@example.com", PASSWORD)


def test_authenticate(accounts):
    accounts.add_user("me@example.com", PASSWORD, "admin")
    user = accounts.authenticate("ME@example.com", PASSWORD)
    assert user is not None and user.is_admin
    assert accounts.authenticate("me@example.com", "wrong password!") is None
    assert accounts.authenticate("nobody@example.com", PASSWORD) is None
    assert accounts.authenticate("", PASSWORD) is None
    assert accounts.authenticate("me@example.com", "x" * 5000) is None


def test_disabled_user_cannot_log_in_and_loses_sessions(accounts):
    user = accounts.add_user("me@example.com", PASSWORD)
    new = accounts.create_session(user.id)
    assert accounts.set_status("me@example.com", "disabled") == 1
    assert accounts.authenticate("me@example.com", PASSWORD) is None
    assert accounts.lookup(new.token) is None
    accounts.set_status("me@example.com", "active")
    assert accounts.authenticate("me@example.com", PASSWORD) is not None


def test_rehash_on_login_when_parameters_change(tmp_path, clock):
    old = Accounts(accounts_db_path(tmp_path), clock=clock, hasher=cheap_hasher())
    old.add_user("me@example.com", PASSWORD)
    stronger = Accounts(accounts_db_path(tmp_path), clock=clock, hasher=cheap_hasher(time_cost=2))

    def stored():
        conn = sqlite3.connect(old.path)
        value = conn.execute("SELECT password_hash FROM users").fetchone()[0]
        conn.close()
        return value

    before = stored()
    assert "t=1" in before
    assert stronger.authenticate("me@example.com", "wrong password!") is None
    assert stored() == before  # a wrong password changes nothing
    assert stronger.authenticate("me@example.com", PASSWORD) is not None
    assert "t=2" in stored()
    assert stronger.authenticate("me@example.com", PASSWORD) is not None


def test_session_tokens_are_stored_hashed(accounts):
    user = accounts.add_user("me@example.com", PASSWORD)
    new = accounts.create_session(user.id, "Firefox " * 100)
    conn = sqlite3.connect(accounts.path)
    row = conn.execute("SELECT token_hash, csrf_hash, user_agent FROM sessions").fetchone()
    conn.close()
    assert row[0] == token_hash(new.token) and new.token not in row
    assert row[1] == token_hash(csrf_token(new.token))
    assert len(row[2]) == 200
    assert new.session.csrf_ok(csrf_token(new.token))
    assert not new.session.csrf_ok("")
    assert not new.session.csrf_ok(new.token)


def test_session_rolls_and_expires(accounts, clock):
    user = accounts.add_user("me@example.com", PASSWORD)
    new = accounts.create_session(user.id)
    session, refreshed = accounts.lookup(new.token)
    assert not refreshed
    clock.advance(TOUCH_EVERY_S + 1)
    session2, refreshed = accounts.lookup(new.token)
    assert refreshed and session2.expires_at > session.expires_at
    clock.advance(SESSION_S - 10)  # still inside the moved end
    assert accounts.lookup(new.token) is not None
    clock.advance(SESSION_S + 1)
    assert accounts.lookup(new.token) is None
    assert accounts.sessions_for(user.id) == []


def test_unknown_or_odd_tokens(accounts):
    assert accounts.lookup("nothing-here") is None  # no file yet, and none is made
    assert not accounts.path.exists()
    accounts.add_user("me@example.com", PASSWORD)
    assert accounts.lookup("nothing-here") is None
    assert accounts.lookup("") is None
    assert accounts.lookup("x" * 500) is None


def test_reauth_window(accounts, clock):
    user = accounts.add_user("me@example.com", PASSWORD)
    new = accounts.create_session(user.id)
    assert accounts.recently_confirmed(new.session)  # a login is a fresh password entry
    clock.advance(REAUTH_S + 1)
    session, _ = accounts.lookup(new.token)
    assert not accounts.recently_confirmed(session)
    accounts.mark_confirmed(session.id)
    session, _ = accounts.lookup(new.token)
    assert accounts.recently_confirmed(session)


def test_change_password_keeps_only_the_current_session(accounts):
    user = accounts.add_user("me@example.com", PASSWORD)
    keep = accounts.create_session(user.id)
    other = accounts.create_session(user.id)
    assert accounts.check_password(user.id, PASSWORD)
    assert not accounts.check_password(user.id, "wrong password!")
    with pytest.raises(AccountError):
        accounts.change_password(user.id, "short", keep.session.id)
    assert accounts.change_password(user.id, "a new password 1", keep.session.id) == 1
    assert accounts.lookup(keep.token) is not None and accounts.lookup(other.token) is None
    assert accounts.authenticate("me@example.com", "a new password 1") is not None


def test_admin_password_reset_ends_every_session(accounts):
    user = accounts.add_user("me@example.com", PASSWORD)
    new = accounts.create_session(user.id)
    assert accounts.set_password("me@example.com", "a new password 1") == 1
    assert accounts.lookup(new.token) is None
    with pytest.raises(AccountError, match="no user"):
        accounts.set_password("nobody@example.com", "a new password 1")


def test_has_active_admin_and_list(accounts):
    assert not accounts.has_active_admin()
    accounts.add_user("user@example.com", PASSWORD, "user")
    assert not accounts.has_active_admin()
    admin = accounts.add_user("admin@example.com", PASSWORD, "admin")
    accounts.create_session(admin.id)
    assert accounts.has_active_admin()
    listed = {u.email: (u.role, u.status, n) for u, n in accounts.list_users()}
    assert listed == {"user@example.com": ("user", "active", 0), "admin@example.com": ("admin", "active", 1)}
    accounts.set_status("admin@example.com", "disabled")
    assert not accounts.has_active_admin()
