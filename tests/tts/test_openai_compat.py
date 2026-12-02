import pytest

from news_digest.tts import audio
from news_digest.tts.base import BadAudio, ConfigError, ProviderError, QuotaExceeded, RequestRejected, TtsRequest
from news_digest.tts.openai_compat import MAX_INPUT_CHARS, OpenAICompatTts

from . import recorded as rec
from .conftest import usage_rows

KEY = "test-key-not-real"
BASE_URL = "https://openrouter.ai/api/v1"
MODEL = "google/gemini-3.8-flash-tts"


def make(common, responses):
    http = rec.RecordedHttp(list(responses))
    return OpenAICompatTts(api_key=KEY, base_url=BASE_URL + "/", http=http, model=MODEL, **common), http


def req(sections=("first section", "second section"), style="news broadcast"):
    return TtsRequest(sections=list(sections), language="ar", voice="Aoede", style=style)


def test_body_headers_and_request_ids(common, tmp_path):
    tts, http = make(common, [rec.speech_ok(generation_id="gen-a"), rec.speech_ok(generation_id="gen-b")])
    result = tts.synthesize(req(), tmp_path / "o")
    first = http.calls[0]
    assert first.url == "https://openrouter.ai/api/v1/audio/speech"
    assert first.json == {
        "model": MODEL,
        "input": "first section",
        "voice": "Aoede",
        "instructions": "news broadcast",
        "response_format": "wav",
    }
    assert first.headers["Authorization"] == f"Bearer {KEY}"
    assert KEY not in first.url
    assert result.request_ids == ["gen-a", "gen-b"]
    assert result.cost_usd is None  # the answer has no token counts
    assert [s.answered_model for s in result.sections] == [None, None]  # nor a model name: none is made up


def test_no_style_sends_no_instructions(common, tmp_path):
    tts, http = make(common, [rec.speech_ok()])
    tts.synthesize(req(["x y z"], style=""), tmp_path / "o")
    assert "instructions" not in http.calls[0].json


def test_wav_and_raw_pcm_are_decoded(common, tmp_path):
    pcm = audio.sine_wav(0.5)[44:]
    tts, _ = make(common, [rec.speech_ok(), rec.speech_ok(pcm, content_type="audio/pcm")])
    result = tts.synthesize(req(), tmp_path / "o")
    assert result.durations_s[0] == pytest.approx(1.2)
    assert result.durations_s[1] == pytest.approx(0.5)


def test_validate_is_local(common):
    tts, http = make(common, [])
    tts.validate(req())
    with pytest.raises(RequestRejected, match="characters"):
        tts.validate(req(["a" * (MAX_INPUT_CHARS + 1)]))
    assert http.calls == []


@pytest.mark.parametrize(
    ("answer", "error", "scope"),
    [
        (rec.openrouter_error(400, "voice is not valid"), RequestRejected, None),
        (rec.openrouter_error(401, "No auth credentials found"), ConfigError, None),
        (rec.openrouter_error(402, "Insufficient credits"), QuotaExceeded, "credits"),
        (rec.openrouter_error(429, "Rate limit exceeded"), QuotaExceeded, "unknown"),
        (
            rec.json_response(429, {"error": {"message": "You exceeded your quota", "code": "insufficient_quota"}}),
            QuotaExceeded,
            "credits",
        ),
        (rec.speech_ok(b"ID3\x04\x00" + b"\xff\xfb" * 500, content_type="audio/mpeg"), BadAudio, None),
        (rec.openrouter_error(502, "Provider returned error"), ProviderError, None),
        (rec.timeout(), ProviderError, None),
        (rec.json_response(200, {"ok": True}), ProviderError, None),
    ],
)
def test_no_retry_on_any_error(common, conn, tmp_path, answer, error, scope):
    tts, http = make(common, [answer])
    with pytest.raises(error) as info:
        tts.synthesize(req(), tmp_path / "o")
    assert len(http.calls) == 1
    assert KEY not in str(info.value)
    if scope:
        assert info.value.scope == scope
    assert [r["ok"] for r in usage_rows(conn)] == [0]


def test_mp3_answer_is_bad_audio_and_not_cached(common, cache, tmp_path):
    tts, _ = make(common, [rec.speech_ok(b"ID3\x04\x00" + b"\xff\xfb" * 500, content_type="audio/mpeg")])
    with pytest.raises(BadAudio, match="audio/mpeg"):
        tts.synthesize(req(["one section"]), tmp_path / "o")
    assert not cache.folder.exists() or list(cache.folder.iterdir()) == []
