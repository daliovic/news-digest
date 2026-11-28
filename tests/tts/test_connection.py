"""The TTS "Test" check (tts/connection.py): one GET, never countTokens or generate, no quota used."""

import dataclasses
import json
from dataclasses import dataclass, field

import pytest

from news_digest.config import TtsConfig
from news_digest.tts.base import ConfigError, ProviderError, QuotaExceeded
from news_digest.tts.connection import check_connection
from news_digest.tts.http import HttpResponse, TransportError
from news_digest.tts.quota import QuotaCounter

from .conftest import usage_rows

FAKE_KEY = "AIza-fake-tts-key-DO-NOT-LEAK-93b1"


@dataclass
class GetOnlyHttp:
    """Answers GETs with recorded responses. A POST (countTokens, generateContent, /audio/speech) fails the test."""

    responses: list = field(default_factory=list)
    gets: list[tuple[str, dict]] = field(default_factory=list)

    def get(self, url, headers, timeout):
        self.gets.append((url, dict(headers)))
        r = self.responses.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r

    def post(self, url, headers, body, timeout):
        raise AssertionError(f"the TTS check sent a POST to {url}")


def answer(status, data):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    return HttpResponse(status, body, {"content-type": "application/json"})


def gemini_model():
    return answer(
        200,
        {
            "name": "models/gemini-3.8-flash-tts",
            "displayName": "Gemini 3.8 Flash TTS",
            "supportedGenerationMethods": ["countTokens", "generateContent"],
        },
    )


@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "api-key"
    path.write_text(FAKE_KEY + "\n")
    path.chmod(0o600)
    return path


def cfg(key_file, **changes):
    return dataclasses.replace(TtsConfig(api_key_file=key_file), **changes)


def test_gemini_gets_the_model_with_the_key_in_a_header(key_file):
    http = GetOnlyHttp([gemini_model()])
    result = check_connection(cfg(key_file), http, environ={})
    assert result.key_checked
    assert "Gemini accepted the key" in result.message and "gemini-3.8-flash-tts" in result.message
    [(url, headers)] = http.gets
    assert url == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash-tts"
    assert headers["x-goog-api-key"] == FAKE_KEY
    assert FAKE_KEY not in url
    assert ":countTokens" not in url and ":generateContent" not in url


def test_gemini_check_never_touches_the_quota(key_file, conn, clock):
    counter = QuotaCounter(conn, provider="gemini", model="gemini-3.8-flash-tts", cap=10,
                           reset_zone="America/Los_Angeles", clock=clock)  # fmt: skip
    before = counter.status()
    check_connection(cfg(key_file), GetOnlyHttp([gemini_model()]), environ={})
    with pytest.raises(ConfigError):
        check_connection(cfg(key_file), GetOnlyHttp([answer(403, {"error": {"code": 403}})]), environ={})
    assert usage_rows(conn) == []
    assert counter.status() == before


@pytest.mark.parametrize(
    ("status", "error", "kind", "hint"),
    [
        (400, {"code": 400, "message": "API key not valid.", "status": "INVALID_ARGUMENT",
               "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}]},
         ConfigError, "check the key"),
        (403, {"code": 403, "message": "Denied", "status": "PERMISSION_DENIED"}, ConfigError, "check the key"),
        (404, {"code": 404, "message": "models/nope is not found", "status": "NOT_FOUND"}, ConfigError, "tts.model"),
        (429, {"code": 429, "message": "Too many", "status": "RESOURCE_EXHAUSTED"}, QuotaExceeded, "rate limit"),
        (500, {"code": 500, "message": "Internal", "status": "INTERNAL"}, ProviderError, "HTTP 500"),
    ],
)  # fmt: skip
def test_gemini_errors_are_mapped(key_file, status, error, kind, hint):
    with pytest.raises(kind, match=hint):
        check_connection(cfg(key_file), GetOnlyHttp([answer(status, {"error": error})]), environ={})


def test_the_key_never_appears_in_errors(key_file):
    echo = {"error": {"code": 400, "message": f"bad key {FAKE_KEY} in request", "status": "INVALID_ARGUMENT"}}
    with pytest.raises(ProviderError) as caught:
        check_connection(cfg(key_file), GetOnlyHttp([answer(500, echo)]), environ={})
    assert FAKE_KEY not in str(caught.value)
    with pytest.raises(ConfigError) as caught:
        check_connection(cfg(key_file), GetOnlyHttp([answer(401, echo)]), environ={})
    assert FAKE_KEY not in str(caught.value) and "[key]" in str(caught.value)
    with pytest.raises(ProviderError) as caught:
        check_connection(cfg(key_file), GetOnlyHttp([TransportError(f"connection failed ({FAKE_KEY})")]), environ={})
    assert FAKE_KEY not in str(caught.value)
    assert caught.value.__cause__ is None  # the transport error (and its text) is not chained


def test_gemini_answer_that_is_not_json(key_file):
    with pytest.raises(ProviderError, match="not JSON"):
        check_connection(cfg(key_file), GetOnlyHttp([answer(200, b"<html>")]), environ={})


def test_missing_key_file_stops_before_any_request(tmp_path):
    http = GetOnlyHttp()
    with pytest.raises(ConfigError, match="not found"):
        check_connection(cfg(tmp_path / "missing"), http, environ={})
    assert http.gets == []


def test_openrouter_checks_the_key(key_file):
    http = GetOnlyHttp([answer(200, {"data": {"label": "x", "limit_remaining": 4.5}})])
    c = cfg(key_file, provider="openai_compat", base_url="https://openrouter.ai/api/v1/", model="google/x-tts")
    result = check_connection(c, http, environ={})
    assert result.key_checked and "credit left: 4.5 USD" in result.message
    [(url, headers)] = http.gets
    assert url == "https://openrouter.ai/api/v1/key"
    assert headers["Authorization"] == f"Bearer {FAKE_KEY}"


def test_other_openai_compatible_servers_say_key_not_checked(key_file):
    http = GetOnlyHttp([answer(200, {"data": [{"id": "a"}, {"id": "b"}]})])
    c = cfg(key_file, provider="openai_compat", base_url="https://tts.example.test/v1", model="voice-1")
    result = check_connection(c, http, environ={})
    assert not result.key_checked
    assert result.message == "tts.example.test answered GET /models, 2 models listed (key not checked)"
    assert http.gets[0][0] == "https://tts.example.test/v1/models"


def test_openai_compat_401_names_the_key_file(key_file):
    c = cfg(key_file, provider="openai_compat", base_url="https://openrouter.ai/api/v1")
    with pytest.raises(ConfigError, match="check the key"):
        check_connection(c, GetOnlyHttp([answer(401, {"error": {"code": 401, "message": "No auth"}})]), environ={})


def test_key_from_the_environment_wins(key_file):
    http = GetOnlyHttp([gemini_model()])
    check_connection(cfg(key_file, api_key_env="GEMINI_KEY"), http, environ={"GEMINI_KEY": "env-key-1"})
    assert http.gets[0][1]["x-goog-api-key"] == "env-key-1"
