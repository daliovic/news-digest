import datetime as dt
import threading

import pytest

from news_digest.config import TtsPrices
from news_digest.tts.base import Cancelled, ProviderError, RequestRejected, TtsRequest
from news_digest.tts.engine import AUDIO_S_PER_CHAR
from news_digest.tts.fake import FakeTTS

from .conftest import usage_rows

SECTIONS = ["first section text here", "second section text here", "third section text here"]


def req(sections=SECTIONS):
    return TtsRequest(sections=list(sections), language="en", voice="Aoede", style="calm")


def test_requests_are_spaced_by_min_interval(common, clock, tmp_path):
    FakeTTS(**common).synthesize(req(), tmp_path / "o")
    assert clock.waits == [30.0, 30.0]  # none before the first request


def test_spacing_holds_across_jobs(common, clock, tmp_path):
    """A "Try again" right after a job waits for min_interval_s from the last attempt in tts_usage."""
    FakeTTS(**common).synthesize(req(SECTIONS[:1]), tmp_path / "a")
    clock.current += dt.timedelta(seconds=10)
    FakeTTS(**common).synthesize(req(SECTIONS[1:2]), tmp_path / "b")
    assert clock.waits == [20.0]


def test_wait_is_capped_when_the_clock_moves_back(common, clock, tmp_path):
    FakeTTS(**common).synthesize(req(SECTIONS[:1]), tmp_path / "a")
    clock.current -= dt.timedelta(hours=2)
    FakeTTS(**common).synthesize(req(SECTIONS[1:2]), tmp_path / "b")
    assert clock.waits == [30.0]


def test_no_wait_when_the_last_attempt_is_old(common, clock, tmp_path):
    FakeTTS(**common).synthesize(req(SECTIONS[:1]), tmp_path / "a")
    clock.current += dt.timedelta(minutes=5)
    FakeTTS(**common).synthesize(req(SECTIONS[1:2]), tmp_path / "b")
    assert clock.waits == []


def test_retry_after_a_mid_job_failure_sends_only_the_missing_sections(common, conn, tmp_path):
    failing = FakeTTS(fail={1: ProviderError("HTTP 500")}, **common)
    with pytest.raises(ProviderError):
        failing.synthesize(req(), tmp_path / "o")
    assert failing.sent == SECTIONS[:2]  # stopped at the failure, the third was never sent

    again = FakeTTS(**common)
    result = again.synthesize(req(), tmp_path / "o")
    assert again.sent == SECTIONS[1:]
    assert [s.cached for s in result.sections] == [True, False, False]
    assert [r["ok"] for r in usage_rows(conn)] == [1, 0, 1, 1]


def test_cancel_stops_before_the_next_request(common, tmp_path):
    cancel = threading.Event()

    class CancelAfterFirst(FakeTTS):
        def _send(self, prepared, model):
            sent = super()._send(prepared, model)
            cancel.set()
            return sent

    tts = CancelAfterFirst(**common)
    with pytest.raises(Cancelled):
        tts.synthesize(req(), tmp_path / "o", cancel)
    assert tts.sent == SECTIONS[:1]
    assert tts.quota_status().used == 1


def test_empty_requests_are_refused(common, tmp_path):
    tts = FakeTTS(**common)
    with pytest.raises(RequestRejected):
        tts.synthesize(req([]), tmp_path / "o")
    with pytest.raises(RequestRejected, match="section 2"):
        tts.validate(req(["text", "  "]))


def test_result_sums_usage_and_cost(common, tmp_path):
    result = FakeTTS(**common).synthesize(req(), tmp_path / "o")
    assert result.requests == 3
    assert result.usage["requests"] == 3
    assert result.usage["input_tokens"] == sum(len(s) for s in SECTIONS)
    assert result.cost_usd == pytest.approx(sum(s.cost_usd for s in result.sections))
    assert len(result.wav_paths) == 3 and all(p.exists() for p in result.wav_paths)
    assert result.durations_s[0] == pytest.approx(len(SECTIONS[0]) * 0.055 + 0.4, abs=0.01)


def test_estimate_is_local_and_counts_only_missing_sections(common, tmp_path):
    tts = FakeTTS(**common)
    before = tts.estimate(req())
    assert before.requests == 3 and before.cached == 0
    assert before.audio_s == pytest.approx(sum(len(s) for s in SECTIONS) * AUDIO_S_PER_CHAR)
    assert before.cost_usd == pytest.approx((before.input_tokens * 0.5 + before.output_tokens * 9.0) / 1e6)
    assert before.quota.left == 10 and before.fits_quota
    assert before.warnings == ()
    assert tts.sent == [] and tts.checked == []

    tts.synthesize(req(SECTIONS[:2]), tmp_path / "o")
    after = tts.estimate(req())
    assert (after.requests, after.cached) == (1, 2)
    assert after.quota.left == 8
    assert tts.estimate(req(), skip_cache=frozenset({0})).requests == 2


def test_estimate_warns_about_quota_and_prices(common, clock):
    common["daily_request_cap"] = 2
    common["prices"] = TtsPrices(dt.date(2026, 9, 1), 0.5, 9.0)
    est = FakeTTS(**common).estimate(req())
    assert not est.fits_quota
    assert any("only 2 left" in w for w in est.warnings)
    assert any("88 days ago" in w for w in est.warnings)

    common["prices"] = None
    est = FakeTTS(**common).estimate(req())
    assert est.cost_usd is None
    assert any("no TTS prices" in w for w in est.warnings)
