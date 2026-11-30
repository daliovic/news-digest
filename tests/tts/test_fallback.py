"""The [tts.fallback] switch in engine.SectionTts (spec section 7, step 5), with FakeTTS and recorded responses.

Nothing here opens a connection: FakeTTS makes sine waves, and the Gemini and OpenRouter adapters get recorded
answers through RecordedHttp.
"""

import pytest

from news_digest.tts.base import (
    BadAudio,
    ConfigError,
    ProviderError,
    QuotaExceeded,
    RequestRejected,
    TtsRequest,
)
from news_digest.tts.engine import Fallback
from news_digest.tts.fake import FakeTTS
from news_digest.tts.gemini import GeminiTts
from news_digest.tts.openai_compat import OpenAICompatTts

from . import recorded as rec
from .conftest import PRICES, usage_rows

SECTIONS = [f"Section number {word} of the episode, with some text." for word in "abcdefg"]
FB_PRICES = type(PRICES)(PRICES.checked, 1.0, 20.0)


def request(sections=SECTIONS):
    return TtsRequest(sections=list(sections), language="en", voice="Aoede", style="news broadcast")


def make(common, *, fallback=True, main_options=None, fb_options=None, fb_cap=10):
    fb = None
    if fallback:
        fb_common = {**common, "daily_request_cap": fb_cap, "min_interval_s": 0.0, "prices": FB_PRICES}
        fb_tts = FakeTTS(provider="fake_fb", model="fake-fb-tts", **fb_common, **(fb_options or {}))
        fb = Fallback(fb_tts, voice="Kore", style="calm")
    main = FakeTTS(fallback=fb, **common, **(main_options or {}))
    return main, (fb.tts if fb else None)


def counts(conn):
    rows = usage_rows(conn)
    out: dict[tuple[str, str], int] = {}
    for r in rows:
        if r["kind"] == "request":
            out[(r["provider"], str(r["ok"]))] = out.get((r["provider"], str(r["ok"])), 0) + 1
    return out


@pytest.mark.parametrize(
    "error",
    [
        QuotaExceeded("429 per day", scope="day"),
        QuotaExceeded("429 per minute", scope="minute"),
        QuotaExceeded("429", scope="unknown"),
        ProviderError("HTTP 503"),
    ],
)
def test_a_429_or_server_error_at_section_3_moves_3_to_7_to_the_fallback(common, conn, tmp_path, error):
    main, fb = make(common, main_options={"fail": {2: error}})
    lines = []
    result = main.synthesize(request(), tmp_path / "out", on_progress=lines.append)
    # Sections 1 and 2 are never sent again; section 3 is sent once to each provider (no retry on the main one).
    assert main.sent == SECTIONS[:3]
    assert fb.sent == SECTIONS[2:]
    assert [(s.provider, s.model) for s in result.sections] == [("fake", "fake-tts")] * 2 + [
        ("fake_fb", "fake-fb-tts")
    ] * 5
    assert counts(conn) == {("fake", "1"): 2, ("fake", "0"): 1, ("fake_fb", "1"): 5}
    assert any("fake fake-tts failed" in line and "fallback fake_fb fake-fb-tts" in line for line in lines)
    assert len(result.wav_paths) == 7 and all(p.is_file() for p in result.wav_paths)
    # Each section costs with the prices of the provider that made it.
    assert result.sections[2].cost_usd == pytest.approx(
        (result.sections[2].input_tokens * 1.0 + result.sections[2].output_tokens * 20.0) / 1e6
    )


def test_a_per_day_429_still_sets_the_main_day_to_the_cap(common, conn, tmp_path):
    main, fb = make(common, main_options={"fail": {2: QuotaExceeded("day", scope="day")}})
    main.synthesize(request(), tmp_path / "out")
    assert main.quota_status().left == 0
    assert fb.quota_status().used == 5


@pytest.mark.parametrize(
    "error",
    [RequestRejected("HTTP 400 bad request"), BadAudio("no audio"), ConfigError("key refused")],
)
def test_a_rejected_request_bad_audio_or_key_problem_does_not_switch(common, conn, tmp_path, error):
    main, fb = make(common, main_options={"fail": {2: error}})
    with pytest.raises(type(error)):
        main.synthesize(request(), tmp_path / "out")
    assert main.sent == SECTIONS[:3]
    assert fb.sent == [] and fb.checked == []
    assert counts(conn) == {("fake", "1"): 2, ("fake", "0"): 1}


def test_the_fallback_also_fails_keeps_the_sections_done_and_counts_both(common, conn, tmp_path):
    main, fb = make(
        common,
        main_options={"fail": {2: QuotaExceeded("429", scope="day")}},
        fb_options={"fail": {4: ProviderError("HTTP 502 from the fallback")}},
    )
    with pytest.raises(ProviderError, match="fallback"):
        main.synthesize(request(), tmp_path / "out")
    assert main.sent == SECTIONS[:3]
    assert fb.sent == SECTIONS[2:5]
    assert counts(conn) == {("fake", "1"): 2, ("fake", "0"): 1, ("fake_fb", "1"): 2, ("fake_fb", "0"): 1}

    # "Try again": the 4 sections done are in the cache (2 main, 2 fallback); only 5, 6 and 7 are sent, and the
    # job starts on the main provider again (its day is used up, so they go to the fallback).
    again, fb2 = make(common)
    result = again.synthesize(request(), tmp_path / "out")
    assert again.sent == [] and fb2.sent == SECTIONS[4:]
    assert [s.cached for s in result.sections] == [True] * 4 + [False] * 3
    assert [s.provider for s in result.sections] == ["fake"] * 2 + ["fake_fb"] * 5


def test_without_a_fallback_a_failure_stops_the_job_as_before(common, conn, tmp_path):
    main, _ = make(common, fallback=False, main_options={"fail": {2: QuotaExceeded("429", scope="day")}})
    with pytest.raises(QuotaExceeded):
        main.synthesize(request(), tmp_path / "out")
    assert main.sent == SECTIONS[:3]
    assert counts(conn) == {("fake", "1"): 2, ("fake", "0"): 1}


def test_the_main_local_count_plans_the_switch_before_anything_is_sent(common, conn, tmp_path):
    main, fb = make({**common, "daily_request_cap": 2})
    lines = []
    result = main.synthesize(request(), tmp_path / "out", on_progress=lines.append)
    assert main.sent == SECTIONS[:2] and fb.sent == SECTIONS[2:]
    assert main.checked == SECTIONS[:2]  # each section is checked only by the provider that sends it
    assert [s.provider for s in result.sections] == ["fake"] * 2 + ["fake_fb"] * 5
    assert "2 request(s) left today (local count), so section 3 and later use the fallback" in lines[0]


def test_not_enough_room_on_both_counts_sends_nothing(common, conn, tmp_path):
    main, fb = make({**common, "daily_request_cap": 2}, fb_cap=4)
    with pytest.raises(QuotaExceeded) as e:
        main.synthesize(request(), tmp_path / "out")
    assert e.value.scope == "local"
    assert main.sent == [] and fb.sent == [] and usage_rows(conn) == []


def test_a_failed_check_on_the_main_provider_switches_before_anything_is_sent(common, conn, tmp_path):
    main, fb = make(common, main_options={"fail_check": {3: ProviderError("countTokens: HTTP 500")}})
    main.synthesize(request(), tmp_path / "out")
    assert main.sent == SECTIONS[:3] and fb.sent == SECTIONS[3:]
    assert fb.checked == SECTIONS[3:]


def test_a_rejected_check_on_the_main_provider_does_not_switch(common, conn, tmp_path):
    main, fb = make(common, main_options={"fail_check": {3: RequestRejected("too long")}})
    with pytest.raises(RequestRejected):
        main.synthesize(request(), tmp_path / "out")
    assert main.sent == [] and fb.sent == [] and fb.checked == []


def test_the_fallback_reads_with_its_own_voice_and_style_and_its_own_cache_key(common, conn, tmp_path):
    main, fb = make(common, main_options={"fail": {0: ProviderError("HTTP 500")}})
    main.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    main_req = request(SECTIONS[:1])
    fb_req = TtsRequest(sections=SECTIONS[:1], language="en", voice="Kore", style="calm")
    main_key = main._cache_key(main_req, "fake-tts", 0)
    fb_key = fb._cache_key(fb_req, "fake-fb-tts", 0)
    assert main_key != fb_key
    assert main.cache.get(main_key) is None  # a fallback section is never served as a main section
    assert fb.cache.get(fb_key) is not None


def test_the_cache_key_differs_by_provider_and_model(common):
    main, fb = make(common)
    req = request(SECTIONS[:1])
    same_model = FakeTTS(provider="fake_fb", model="fake-tts", **common)
    keys = {
        main._cache_key(req, "fake-tts", 0),
        fb._cache_key(req, "fake-fb-tts", 0),
        same_model._cache_key(req, "fake-tts", 0),
    }
    assert len(keys) == 3


def test_regenerate_section_skips_both_caches_and_starts_on_the_main_provider(common, conn, tmp_path):
    main, _fb = make(common, main_options={"fail": {2: ProviderError("HTTP 500")}})
    main.synthesize(request(), tmp_path / "out")
    again, fb2 = make(common)
    result = again.synthesize(request(), tmp_path / "out", skip_cache=frozenset({4}))
    assert again.sent == [SECTIONS[4]] and fb2.sent == []
    assert result.sections[4].provider == "fake" and not result.sections[4].cached


def test_the_estimate_shows_the_fallback_worst_case(common, conn, tmp_path):
    main, _fb = make(common)
    est = main.estimate(request())
    assert (est.provider, est.model) == ("fake", "fake-tts")
    assert est.fallback is not None
    assert (est.fallback.provider, est.fallback.model) == ("fake_fb", "fake-fb-tts")
    worst = (est.input_tokens * 1.0 + est.output_tokens * 20.0) / 1e6
    assert est.fallback.cost_usd == pytest.approx(worst)
    assert est.cost_usd == pytest.approx((est.input_tokens * 0.5 + est.output_tokens * 9.0) / 1e6)
    assert est.fallback.quota.left == 10 and est.quota_left == 20 and est.fits_quota


def test_the_estimate_fits_on_both_counts_together(common, conn):
    main, _ = make({**common, "daily_request_cap": 3})
    est = main.estimate(request())
    assert est.quota.left == 3 and est.fits_quota
    assert any("so 4 section(s) will use the fallback" in w for w in est.warnings)
    alone, _ = make({**common, "daily_request_cap": 3}, fallback=False)
    assert not alone.estimate(request()).fits_quota


def test_the_estimate_without_fallback_prices_says_the_cost_is_not_known(common):
    fb_tts = FakeTTS(provider="fake_fb", model="fake-fb-tts", **{**common, "prices": None})
    main = FakeTTS(fallback=Fallback(fb_tts, "Aoede", ""), **common)
    est = main.estimate(request())
    assert est.fallback.cost_usd is None
    assert any("[tts.fallback.prices]" in w for w in est.warnings)


# --- recorded responses: Gemini direct, OpenRouter as the fallback ----------------------------------------------

KEY = "test-key-not-real"
FB_KEY = "test-fallback-key-not-real"


def real_pair(common, gemini_answers, openrouter_answers):
    or_http = rec.RecordedHttp(list(openrouter_answers))
    fb = OpenAICompatTts(
        api_key=FB_KEY,
        base_url="https://openrouter.ai/api/v1",
        http=or_http,
        model="google/gemini-3.8-flash-tts",
        **{**common, "min_interval_s": 0.0},
    )
    g_http = rec.RecordedHttp(list(gemini_answers))
    main = GeminiTts(api_key=KEY, http=g_http, fallback=Fallback(fb, "Aoede", "news broadcast"), **common)
    return main, g_http, or_http


def test_recorded_gemini_per_day_429_at_section_3_of_7_uses_openrouter(common, conn, tmp_path):
    gemini = [rec.count_ok()] * 7 + [rec.generate_ok(), rec.generate_ok(), rec.quota_429("day")]
    main, g_http, or_http = real_pair(common, gemini, [rec.speech_ok(generation_id=f"gen-{n}") for n in range(5)])
    result = main.synthesize(request(), tmp_path / "out")
    methods = [c.method for c in g_http.calls]
    assert methods == ["countTokens"] * 7 + ["generateContent"] * 3
    assert [c.json["input"] for c in or_http.calls] == SECTIONS[2:]
    for call in or_http.calls:
        assert call.headers["Authorization"] == f"Bearer {FB_KEY}"
        assert KEY not in str(call.headers)
    assert [s.provider for s in result.sections] == ["gemini"] * 2 + ["openai_compat"] * 5
    assert result.sections[3].model == "google/gemini-3.8-flash-tts"
    assert main.quota_status().left == 0  # the per-day 429 set the Gemini day to the cap
    assert main.fallback.tts.quota_status().used == 5


def test_recorded_gemini_server_error_switches(common, conn, tmp_path):
    gemini = [rec.count_ok()] * 3 + [rec.generate_ok(), rec.server_error()]
    main, _g_http, or_http = real_pair(common, gemini, [rec.speech_ok(), rec.speech_ok()])
    result = main.synthesize(request(SECTIONS[:3]), tmp_path / "out")
    assert [s.provider for s in result.sections] == ["gemini", "openai_compat", "openai_compat"]
    assert len(or_http.calls) == 2


def test_recorded_gemini_400_does_not_switch(common, conn, tmp_path):
    gemini = [rec.count_ok()] * 3 + [rec.generate_ok(), rec.bad_request()]
    main, _g_http, or_http = real_pair(common, gemini, [])
    with pytest.raises(RequestRejected):
        main.synthesize(request(SECTIONS[:3]), tmp_path / "out")
    assert or_http.calls == []


def test_recorded_openrouter_fallback_failure_fails_the_job(common, conn, tmp_path):
    gemini = [rec.count_ok()] * 3 + [rec.generate_ok(), rec.quota_429("minute")]
    openrouter = [rec.openrouter_error(402, "Insufficient credits")]
    main, _g_http, _or_http = real_pair(common, gemini, openrouter)
    with pytest.raises(QuotaExceeded):
        main.synthesize(request(SECTIONS[:3]), tmp_path / "out")
    rows = [(r["provider"], r["ok"]) for r in usage_rows(conn) if r["kind"] == "request"]
    assert rows == [("gemini", 1), ("gemini", 0), ("openai_compat", 0)]
