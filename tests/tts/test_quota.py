import datetime as dt

import pytest

from news_digest.tts.base import ProviderError, QuotaExceeded, TtsRequest
from news_digest.tts.fake import FakeTTS
from news_digest.tts.gemini import GeminiTts
from news_digest.tts.quota import QuotaCounter

from . import recorded as rec
from .conftest import usage_rows


def counter(conn, clock, cap=3, zone="America/Los_Angeles"):
    return QuotaCounter(conn, provider="gemini", model="m", cap=cap, reset_zone=zone, clock=clock)


def req(n):
    return TtsRequest(sections=[f"section number {i}" for i in range(n)], language="en", voice="Aoede")


def test_attempts_count_before_and_after_finish(conn, clock):
    q = counter(conn, clock)
    attempt = q.record_attempt(job_id=7)
    row = usage_rows(conn)[0]
    assert (row["ok"], row["job_id"], row["kind"], row["day"]) == (None, 7, "request", "2026-11-28")
    assert q.status().used == 1  # counted while in flight
    q.finish(attempt, ok=False)
    assert q.status().used == 1  # a failure still counts
    assert q.status().left == 2


def test_refuses_over_the_cap(conn, clock):
    q = counter(conn, clock, cap=2)
    q.ensure(2)
    with pytest.raises(QuotaExceeded) as info:
        q.ensure(3)
    assert info.value.scope == "local"
    q.record_attempt()
    q.record_attempt()
    with pytest.raises(QuotaExceeded):
        q.record_attempt()
    assert len(usage_rows(conn)) == 2


def test_day_resets_at_midnight_in_the_quota_zone(conn, clock):
    q = counter(conn, clock, cap=1)
    clock.current = dt.datetime(2026, 11, 29, 7, 59, tzinfo=dt.UTC)  # 23:59 on 28 Nov in Los Angeles
    q.record_attempt()
    assert q.status().left == 0
    assert q.resets_at() == dt.datetime(2026, 11, 29, 8, 0, tzinfo=dt.UTC)
    clock.current = dt.datetime(2026, 11, 29, 8, 0, tzinfo=dt.UTC)  # midnight in Los Angeles
    assert q.day() == "2026-11-29"
    assert q.status().left == 1


def test_another_zone_resets_at_its_own_midnight(conn, clock):
    clock.current = dt.datetime(2026, 11, 28, 23, 30, tzinfo=dt.UTC)
    assert counter(conn, clock, zone="Africa/Tunis").day() == "2026-11-29"
    assert counter(conn, clock, zone="America/Los_Angeles").day() == "2026-11-28"


def test_counts_are_per_provider_and_model(conn, clock):
    counter(conn, clock).record_attempt()
    other = QuotaCounter(conn, provider="gemini", model="other", cap=3, reset_zone="UTC", clock=clock)
    assert other.status().used == 0


def test_day_exhausted_sets_the_count_to_the_cap(conn, clock):
    q = counter(conn, clock, cap=10)
    q.record_attempt()
    q.mark_day_exhausted()
    assert q.status().used == 10
    assert q.status().left == 0
    clock.current += dt.timedelta(days=1)
    assert q.status().used == 0


def test_quota_refuses_before_sending(common, conn, clock, tmp_path):
    """Not enough left for every section: nothing is sent and nothing is counted."""
    common["daily_request_cap"] = 2
    tts = FakeTTS(**common)
    with pytest.raises(QuotaExceeded, match="3 TTS request"):
        tts.synthesize(req(3), tmp_path / "out")
    assert tts.sent == []
    assert usage_rows(conn) == []


def test_gemini_quota_refuses_before_any_call(common, conn, tmp_path):
    common["daily_request_cap"] = 1
    http = rec.RecordedHttp([])
    tts = GeminiTts(api_key="k", http=http, **common)
    with pytest.raises(QuotaExceeded):
        tts.synthesize(req(2), tmp_path / "out")
    assert http.calls == []  # not even countTokens
    assert usage_rows(conn) == []


def test_per_day_429_sets_the_count_to_the_cap(common, conn, tmp_path):
    http = rec.RecordedHttp([rec.count_ok(), rec.quota_429("day")])
    tts = GeminiTts(api_key="k", http=http, **common)
    with pytest.raises(QuotaExceeded) as info:
        tts.synthesize(req(1), tmp_path / "out")
    assert info.value.scope == "day"
    assert tts.quota_status().used == 10
    assert tts.quota_status().left == 0


def test_per_minute_429_leaves_the_count_as_it_is(common, conn, tmp_path):
    http = rec.RecordedHttp([rec.count_ok(), rec.quota_429("minute")])
    tts = GeminiTts(api_key="k", http=http, **common)
    with pytest.raises(QuotaExceeded, match="try again in a minute") as info:
        tts.synthesize(req(1), tmp_path / "out")
    assert info.value.scope == "minute"
    assert tts.quota_status().used == 1  # only the failed attempt itself
    assert [r["kind"] for r in usage_rows(conn)] == ["request"]


def test_a_failure_counts(common, conn, tmp_path):
    tts = FakeTTS(fail={0: ProviderError("boom")}, **common)
    with pytest.raises(ProviderError):
        tts.synthesize(req(2), tmp_path / "out")
    assert tts.quota_status().used == 1
    assert [r["ok"] for r in usage_rows(conn)] == [0]
