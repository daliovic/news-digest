import datetime as dt
import socket

import pytest

from news_digest.config import TtsPrices
from news_digest.store import db
from news_digest.tts.cache import TtsCache

from .recorded import FakeClock

# 2026-11-28 10:00 in Los Angeles (18:00 UTC): well inside one Pacific day.
START = dt.datetime(2026, 11, 28, 18, 0, tzinfo=dt.UTC)
PRICES = TtsPrices(dt.date(2026, 11, 28), 0.50, 9.00)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """TTS tests never open a connection."""

    def refuse(*args, **kwargs):
        raise AssertionError("a TTS test tried to open a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / db.DB_NAME)
    yield c
    c.close()


@pytest.fixture
def clock():
    return FakeClock(START)


@pytest.fixture
def cache(tmp_path):
    return TtsCache(tmp_path / "cache" / "tts")


@pytest.fixture
def common(conn, cache, clock):
    """Constructor arguments shared by every adapter."""
    return {
        "conn": conn,
        "cache": cache,
        "daily_request_cap": 10,
        "quota_reset": "America/Los_Angeles",
        "min_interval_s": 30.0,
        "prices": PRICES,
        "clock": clock,
    }


def usage_rows(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM tts_usage ORDER BY id")]
