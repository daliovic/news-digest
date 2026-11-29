import json

import pytest

from news_digest.tts import audio
from news_digest.tts.base import (
    BadAudio,
    ConfigError,
    ProviderError,
    QuotaExceeded,
    RequestRejected,
    TooLong,
    TtsRequest,
)
from news_digest.tts.gemini import MESSAGE_LIMIT, GeminiTts, quota_scope, quota_violations

from . import recorded as rec
from .conftest import usage_rows

KEY = "test-key-not-real"
SECTIONS = ["مَرْحَبًا بِكُمْ فِي النَّشْرَةِ.", "وَفِي أَخْبَارِ الأَمْنِ الرَّقْمِيِّ.", "إِلَى اللِّقَاءِ."]


def request(sections=None, **kw):
    return TtsRequest(sections=list(sections or SECTIONS), language="ar", voice="Aoede", style="news broadcast", **kw)


def make(common, responses):
    http = rec.RecordedHttp(list(responses))
    return GeminiTts(api_key=KEY, http=http, **common), http


def ok_pairs(n):
    """For n sections: n countTokens answers (all checked first), then n generateContent answers."""
    return [rec.count_ok()] * n + [rec.generate_ok(response_id=f"resp-{i}") for i in range(n)]


def test_body_shape_and_key_only_in_header(common, tmp_path):
    tts, http = make(common, ok_pairs(1))
    tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    count, gen = http.calls
    assert gen.url == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash-tts:generateContent"
    assert count.url.endswith("/models/gemini-3.8-flash-tts:countTokens")
    assert gen.json == {
        "contents": [{"parts": [{"text": SECTIONS[0], "speechMetadata": {"style": "news broadcast"}}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Aoede"}}},
        },
    }
    for call in http.calls:
        assert call.headers["x-goog-api-key"] == KEY
        assert KEY not in call.url
        assert KEY.encode() not in call.body


def test_no_style_sends_no_speech_metadata(common, tmp_path):
    tts, http = make(common, ok_pairs(1))
    req = TtsRequest(sections=SECTIONS[:1], language="ar", voice="Kore")
    tts.synthesize(req, tmp_path / "out")
    assert http.calls[1].json["contents"][0]["parts"][0] == {"text": SECTIONS[0]}


def test_count_tokens_precedes_every_generate_with_an_identical_body(common, tmp_path):
    tts, http = make(common, ok_pairs(3))
    result = tts.synthesize(request(), tmp_path / "out")

    methods = [c.method for c in http.calls]
    assert methods == ["countTokens"] * 3 + ["generateContent"] * 3
    counts = [c for c in http.calls if c.method == "countTokens"]
    gens = [c for c in http.calls if c.method == "generateContent"]
    for count, gen in zip(counts, gens, strict=True):
        wrapped = count.json["generateContentRequest"]
        assert wrapped.pop("model") == "models/gemini-3.8-flash-tts"
        assert wrapped == gen.json  # the exact same body
        assert http.calls.index(count) < http.calls.index(gen)
    assert [g.json["contents"][0]["parts"][0]["text"] for g in gens] == SECTIONS
    assert result.request_ids == ["resp-0", "resp-1", "resp-2"]


def test_validate_runs_count_tokens_only_and_spends_nothing(common, conn):
    tts, http = make(common, [rec.count_ok()] * 3)
    tts.validate(request())
    assert [c.method for c in http.calls] == ["countTokens"] * 3
    assert usage_rows(conn) == []


def test_count_tokens_failure_sends_nothing(common, conn, tmp_path):
    tts, http = make(common, [rec.count_ok(), rec.bad_request()])
    with pytest.raises(RequestRejected, match="countTokens") as e:
        tts.synthesize(request(), tmp_path / "out")
    assert not isinstance(e.value, TooLong)  # a 400 from countTokens is not a size problem
    assert [c.method for c in http.calls] == ["countTokens", "countTokens"]
    assert usage_rows(conn) == []


def test_too_many_input_tokens_is_refused_before_sending(common, conn, tmp_path):
    tts, http = make(common, [rec.count_ok(8193)])
    with pytest.raises(TooLong, match="8193 input tokens"):
        tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    assert len(http.calls) == 1
    assert usage_rows(conn) == []


def test_too_long_for_the_audio_limit_is_refused_without_any_call(common, tmp_path):
    tts, http = make(common, [])
    with pytest.raises(TooLong, match="audio tokens"):
        tts.synthesize(request(["ب" * 12_000]), tmp_path / "out")
    assert http.calls == []


def test_wav_answer_is_kept_as_is(common, tmp_path):
    wav = audio.sine_wav(0.5)
    tts, _ = make(common, [rec.count_ok(), rec.generate_ok(wav)])
    result = tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    assert result.sections[0].path.read_bytes() == wav
    assert result.sections[0].duration_s == pytest.approx(0.5)


def test_raw_pcm_answer_is_wrapped_in_a_wav_header(common, tmp_path):
    pcm = audio.sine_wav(0.5)[44:]  # the samples without the RIFF header
    tts, _ = make(common, [rec.count_ok(), rec.generate_ok(raw=pcm, mime="audio/L16;codec=pcm;rate=24000")])
    result = tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    data = result.sections[0].path.read_bytes()
    assert data[:4] == b"RIFF"
    assert audio.wav_info(data).duration_s == pytest.approx(0.5)


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (rec.generate_ok(raw=b"\x00\x01" * 100, mime="audio/L16;codec=pcm;rate=16000"), "16000 Hz"),
        (rec.generate_no_audio(), "without audio"),
        (rec.json_response(200, {"candidates": [{"content": {"parts": [{"inlineData": {"data": "@@@"}}]}}]}), "base64"),
    ],
)
def test_unusable_audio_is_bad_audio_and_counts(common, conn, tmp_path, answer, error):
    tts, _ = make(common, [rec.count_ok(), answer])
    with pytest.raises(BadAudio, match=error):
        tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    assert [r["ok"] for r in usage_rows(conn)] == [0]


@pytest.mark.parametrize(
    ("answer", "error", "scope"),
    [
        (rec.bad_request(), RequestRejected, None),
        (rec.key_refused(), ConfigError, None),
        (rec.key_invalid(), ConfigError, None),
        (rec.quota_429_no_details(), QuotaExceeded, "unknown"),
        (rec.server_error(), ProviderError, None),
        (rec.timeout(), ProviderError, None),
        (rec.quota_429("minute"), QuotaExceeded, "minute"),
        (rec.quota_429("day"), QuotaExceeded, "day"),
    ],
)
def test_no_retry_on_any_error(common, conn, tmp_path, answer, error, scope):
    """The first failure stops the job: one generate call, no second try, no later section."""
    tts, http = make(common, [rec.count_ok()] * 3 + [rec.generate_ok(), answer])
    with pytest.raises(error) as info:
        tts.synthesize(request(), tmp_path / "out")
    assert [c.method for c in http.calls] == ["countTokens"] * 3 + ["generateContent"] * 2
    assert http.responses == []
    assert KEY not in str(info.value)
    if scope:
        assert info.value.scope == scope
    rows = [r for r in usage_rows(conn) if r["kind"] == "request"]
    assert [r["ok"] for r in rows] == [1, 0]  # the failed attempt counts


def test_per_minute_429_says_try_again_in_a_minute(common, tmp_path):
    tts, _ = make(common, [rec.count_ok(), rec.quota_429("minute")])
    with pytest.raises(QuotaExceeded, match="try again in a minute"):
        tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")


def test_usage_and_cost_come_from_usage_metadata(common, conn, tmp_path):
    tts, _ = make(common, [rec.count_ok(469), rec.generate_ok(prompt_tokens=470, audio_tokens=1182)])
    result = tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    s = result.sections[0]
    assert (s.input_tokens, s.output_tokens) == (470, 1182)
    assert s.cost_usd == pytest.approx((470 * 0.5 + 1182 * 9.0) / 1e6)
    row = usage_rows(conn)[0]
    assert (row["ok"], row["input_tokens"], row["output_tokens"]) == (1, 470, 1182)
    assert row["cost_usd"] == pytest.approx(s.cost_usd)


def test_custom_base_url_and_model(common, tmp_path):
    http = rec.RecordedHttp(ok_pairs(1))
    tts = GeminiTts(
        api_key=KEY, http=http, base_url="http://127.0.0.1:9/v1beta/", model="gemini-3.8-flash-lite-tts", **common
    )
    tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    assert http.calls[1].url == "http://127.0.0.1:9/v1beta/models/gemini-3.8-flash-lite-tts:generateContent"
    assert http.calls[0].json["generateContentRequest"]["model"] == "models/gemini-3.8-flash-lite-tts"


def test_quota_scope_reads_quota_failure_details():
    day = json.loads(rec.quota_429("day").body)["error"]["details"]
    minute = json.loads(rec.quota_429("minute").body)["error"]["details"]
    assert quota_scope(day) == "day"
    assert quota_scope(minute) == "minute"
    assert quota_scope(day + minute) == "day"
    assert quota_scope([]) == "unknown"
    assert quota_scope("not a list") == "unknown"


def test_generate_body_bytes_are_the_checked_bytes(common, tmp_path):
    """The body is serialized once: the generate request carries exactly those bytes."""
    tts, http = make(common, ok_pairs(1))
    tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    count, gen = http.calls
    inner = dict(count.json["generateContentRequest"])
    inner.pop("model")
    assert json.dumps(inner, ensure_ascii=False).encode() == gen.body


def test_real_client_does_not_follow_redirects():
    """A redirect could carry the key header to another host, so the real client refuses to follow it."""
    from news_digest.tts.http import _NoRedirect

    assert _NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.example/") is None


def test_wrong_key_says_check_the_key(common, tmp_path):
    tts, _ = make(common, [rec.key_invalid()])
    with pytest.raises(ConfigError, match="check the key"):
        tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")


def test_count_tokens_429_is_not_the_tts_daily_quota(common, conn, tmp_path):
    """countTokens has its own limits: even a per-day 429 there does not mark the day or say it is used up."""
    tts, http = make(common, [rec.quota_429("day")])
    with pytest.raises(QuotaExceeded, match="no TTS request was sent") as info:
        tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    assert info.value.scope == "unknown"
    assert "Daily quota" not in str(info.value)
    assert [c.method for c in http.calls] == ["countTokens"]
    assert usage_rows(conn) == []


QUOTA_ID = "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"


def test_a_long_429_keeps_the_quota_name_and_cuts_only_the_free_text(common, tmp_path):
    """M8 live log: the old cut ended in the middle of the metric name. The quota fields now come first, whole."""
    tts, _ = make(common, [rec.count_ok(), rec.quota_429_long()])
    with pytest.raises(QuotaExceeded) as info:
        tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    e = info.value
    assert e.scope == "minute"
    assert e.quota == (f"{QUOTA_ID}, metric generate_content_free_tier_requests, limit 3",)
    text = str(e)
    assert text.startswith(
        f"Gemini generateContent: HTTP 429 RESOURCE_EXHAUSTED (quota {QUOTA_ID}, "
        "metric generate_content_free_tier_requests, limit 3): You exceeded your current quota"
    )
    free = " ".join(rec.LONG_QUOTA_MESSAGE.split())  # line breaks become spaces in the log line
    assert text.endswith(f"): {free[: MESSAGE_LIMIT - 3]}.... Per-minute limit: try again in a minute")
    assert "Please retry in" not in text  # the end of the free text was cut


def test_a_429_without_quota_failure_has_no_quota_part(common, tmp_path):
    tts, _ = make(common, [rec.count_ok(), rec.quota_429_no_details()])
    with pytest.raises(QuotaExceeded) as info:
        tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    assert info.value.quota == ()
    assert "(quota" not in str(info.value)


def test_the_key_is_redacted_from_the_quota_fields_and_the_free_text(common, tmp_path):
    """No key is expected in these fields, but the redaction runs on them anyway, before any cut."""
    answer = rec.quota_429_long(message="x" * (MESSAGE_LIMIT - 10) + KEY, quota_id=f"Id-{KEY}")
    tts, _ = make(common, [rec.count_ok(), answer])
    with pytest.raises(QuotaExceeded) as info:
        tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    text = str(info.value)
    assert KEY not in text and KEY[:8] not in text  # also no piece of it left by the cut
    assert "Id-[key]" in text and info.value.quota[0].startswith("Id-[key],")


def test_a_key_across_the_quota_field_cut_leaves_no_piece(common, tmp_path):
    """85 + 17 characters: the cut at QUOTA_FIELD_LIMIT (100) would keep "test-key-not". The quotaId is redacted
    before the cut, so no piece is left."""
    tts, _ = make(common, [rec.count_ok(), rec.quota_429_long(quota_id="q" * 85 + KEY)])
    with pytest.raises(QuotaExceeded) as info:
        tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    text = str(info.value)
    assert KEY[:8] not in text and KEY[:8] not in info.value.quota[0]
    assert "q" * 85 + "[key]" in text


def test_count_tokens_429_also_names_the_quota(common, tmp_path):
    tts, _ = make(common, [rec.quota_429_long()])
    with pytest.raises(QuotaExceeded, match="no TTS request was sent") as info:
        tts.synthesize(request(SECTIONS[:1]), tmp_path / "out")
    assert QUOTA_ID in str(info.value) and info.value.quota


def test_quota_violations_are_short_and_bounded():
    details = json.loads(rec.quota_429("day").body)["error"]["details"]
    assert quota_violations(details) == [
        "GenerateRequestsPerDayPerProjectPerModel-FreeTier, metric generate_requests_per_model_per_day, limit 10"
    ]
    many = [
        {
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [{"quotaId": "q" * 500, "limit": 5}] * 5 + ["not a dict", {}],
        }
    ]
    lines = quota_violations(many)
    assert len(lines) == 3
    assert lines[0] == "q" * 97 + "..., limit 5"
    assert quota_violations("not a list") == []
