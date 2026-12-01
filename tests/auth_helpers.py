"""Helpers for the login mode tests: a cheap password hasher, a clock the test moves, and a logged-in client."""

import re
from pathlib import Path

from argon2 import PasswordHasher
from starlette.testclient import TestClient

from news_digest.accounts import Accounts, accounts_db_path
from news_digest.web import app as web_app
from news_digest.web.auth import Gate, RateLimiter, parse_networks
from tests.web_data import make_config, make_data_dir

PUBLIC = "https://news.example.com"
PASSWORD = "correct horse battery"
ADMIN = "admin@example.com"
USER = "user@example.com"
TOKEN = "start-token-not-used-in-login-mode"


def cheap_hasher(**changes) -> PasswordHasher:
    """argon2id with tiny costs, so the tests stay fast (the app uses argon2-cffi defaults)."""
    params = {"time_cost": 1, "memory_cost": 8, "parallelism": 1, **changes}
    return PasswordHasher(**params)


class Clock:
    def __init__(self, now: float = 1_800_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def login_config(tmp_path: Path, **server):
    values = {"remote_access": "login", "hosts": ["news.example.com"], **server}
    return make_config(make_data_dir(tmp_path), **values)


def make_accounts(cfg, clock: Clock | None = None) -> Accounts:
    return Accounts(accounts_db_path(cfg.data_dir), clock=clock or Clock(), hasher=cheap_hasher())


def login_site(tmp_path: Path, *, users=((ADMIN, "admin"), (USER, "user")), clock=None, limiter=None, **server):
    """(client, accounts, gate) for a login-mode app with these users (password PASSWORD)."""
    cfg = login_config(tmp_path, **server)
    clock = clock or Clock()
    accounts = make_accounts(cfg, clock)
    for email, role in users:
        accounts.add_user(email, PASSWORD, role)
    gate = Gate(
        accounts,
        secure_cookies=cfg.server.secure_cookies,
        trusted_proxies=parse_networks(cfg.server.trusted_proxies),
        limiter=limiter or RateLimiter(clock=clock),
    )
    [(_, app)] = web_app.listener_apps(cfg, TOKEN, gate=gate)
    return TestClient(app, base_url=PUBLIC), accounts, gate


def log_in(client: TestClient, email: str = ADMIN, password: str = PASSWORD, **extra):
    return client.post(
        "/login",
        data={"email": email, "password": password, **extra},
        headers={"Origin": PUBLIC},
        follow_redirects=False,
    )


def page_token(client: TestClient, path: str = "/settings") -> str:
    r = client.get(path)
    assert r.status_code == 200, r.text[:200]
    return re.search(r'name="nd-token" content="([^"]+)"', r.text)[1]
