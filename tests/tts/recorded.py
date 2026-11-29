"""Recorded provider responses, built by hand (no live calls were made to write them).

Shapes come from docs/research/tts.md, the prototype's src/gemini_tts.py and the M0.5 test logs
(news-digest-tts-test/requests.json and count.json: usageMetadata, modelVersion, responseId, finishReason,
totalTokens). The 429 bodies follow Google's documented error model: `error.details` holds a
`google.rpc.QuotaFailure` whose violations name the quota (per day or per minute) and a `google.rpc.RetryInfo`.
"""

import base64
import datetime as dt
import json
from collections.abc import Mapping
from dataclasses import dataclass, field

from news_digest.tts import audio
from news_digest.tts.http import HttpResponse, TransportError


@dataclass
class Call:
    url: str
    headers: dict[str, str]
    body: bytes
    timeout: float

    @property
    def json(self) -> dict:
        return json.loads(self.body)

    @property
    def method(self) -> str:
        return self.url.rsplit("/", 1)[-1].split(":")[-1]


@dataclass
class RecordedHttp:
    """Answers each POST with the next recorded response (or raises it, for a TransportError)."""

    responses: list = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)

    def post(self, url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> HttpResponse:
        self.calls.append(Call(url, dict(headers), body, timeout))
        if not self.responses:
            raise AssertionError(f"unexpected request to {url}")
        r = self.responses.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r


class FakeClock:
    """Wall time that only moves when the code waits (or a test moves it)."""

    def __init__(self, start: dt.datetime):
        self.current = start
        self.waits: list[float] = []

    def now(self) -> dt.datetime:
        return self.current

    def wait(self, seconds, cancel) -> None:
        if seconds > 0:
            self.waits.append(round(seconds, 3))
            self.current += dt.timedelta(seconds=seconds)


def json_response(status: int, data, headers: Mapping[str, str] | None = None) -> HttpResponse:
    return HttpResponse(status, json.dumps(data).encode(), {"content-type": "application/json", **(headers or {})})


# --- Gemini ------------------------------------------------------------------------------------------------


def count_ok(total: int = 469) -> HttpResponse:
    return json_response(
        200, {"totalTokens": total, "promptTokensDetails": [{"modality": "TEXT", "tokenCount": total}]}
    )


def generate_ok(
    wav: bytes | None = None,
    *,
    mime: str = "audio/wav",
    raw: bytes | None = None,
    prompt_tokens: int = 469,
    audio_tokens: int = 1182,
    response_id: str = "DuQKa__vBJ_qkdUP2IPrqQI",
) -> HttpResponse:
    data = raw if raw is not None else (wav if wav is not None else audio.sine_wav(1.0, lead_s=0.1, trail_s=0.1))
    return json_response(
        200,
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [{"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}}],
                    },
                    "finishReason": "STOP",
                    "index": 0,
                }
            ],
            "usageMetadata": {
                "promptTokenCount": prompt_tokens,
                "candidatesTokenCount": audio_tokens,
                "totalTokenCount": prompt_tokens + audio_tokens,
                "promptTokensDetails": [{"modality": "TEXT", "tokenCount": prompt_tokens}],
                "candidatesTokensDetails": [{"modality": "AUDIO", "tokenCount": audio_tokens}],
                "serviceTier": "standard",
            },
            "modelVersion": "gemini-3.8-flash-tts",
            "responseId": response_id,
        },
    )


def generate_no_audio() -> HttpResponse:
    return json_response(
        200, {"candidates": [{"content": {"role": "model", "parts": []}, "finishReason": "OTHER", "index": 0}]}
    )


def google_error(code: int, status: str, message: str, details: list | None = None) -> HttpResponse:
    return json_response(
        code, {"error": {"code": code, "message": message, "status": status, "details": details or []}}
    )


def quota_429(per: str) -> HttpResponse:
    """A 429 whose QuotaFailure names a per-day ("day") or per-minute ("minute") quota."""
    metric, quota_id, retry = {
        "day": (
            "generativelanguage.googleapis.com/generate_requests_per_model_per_day",
            "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
            "14400s",
        ),
        "minute": (
            "generativelanguage.googleapis.com/generate_requests_per_model",
            "GenerateRequestsPerMinutePerProjectPerModel-FreeTier",
            "27s",
        ),
    }[per]
    return google_error(
        429,
        "RESOURCE_EXHAUSTED",
        "You exceeded your current quota, please check your plan and billing details.",
        [
            {
                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [
                    {
                        "quotaMetric": metric,
                        "quotaId": quota_id,
                        "quotaDimensions": {"location": "global", "model": "gemini-3.8-flash-tts"},
                        "quotaValue": "10",
                    }
                ],
            },
            {"@type": "type.googleapis.com/google.rpc.Help", "links": [{"description": "Learn more", "url": "x"}]},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry},
        ],
    )


# The free text of a real per-minute 429 (M8 live log): long, so the old error cut it in the middle of the
# metric name and nobody could tell which limit was hit.
LONG_QUOTA_MESSAGE = (
    "You exceeded your current quota, please check your plan and billing details. For more information on this "
    "error, head to: https://ai.google.dev/gemini-api/docs/rate-limits. To monitor your current usage, head to: "
    "https://ai.dev/usage?tab=rate-limit. \n* Quota exceeded for metric: "
    "generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 3, model: gemini-3.8-flash-tts"
    "\nPlease retry in 27.512345s."
)


def quota_429_long(
    message: str = LONG_QUOTA_MESSAGE, quota_id: str = "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"
) -> HttpResponse:
    """A per-minute 429 with Google's long free text and full QuotaFailure details."""
    return google_error(
        429,
        "RESOURCE_EXHAUSTED",
        message,
        [
            {
                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [
                    {
                        "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                        "quotaId": quota_id,
                        "quotaDimensions": {"location": "global", "model": "gemini-3.8-flash-tts"},
                        "quotaValue": "3",
                    }
                ],
            },
            {"@type": "type.googleapis.com/google.rpc.Help", "links": [{"description": "Learn more", "url": "x"}]},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "27s"},
        ],
    )


def bad_request() -> HttpResponse:
    return google_error(400, "INVALID_ARGUMENT", 'Invalid JSON payload received. Unknown name "speakr"')


def key_invalid() -> HttpResponse:
    """What Google sends for a wrong key: HTTP 400 with ErrorInfo reason API_KEY_INVALID."""
    return google_error(
        400,
        "INVALID_ARGUMENT",
        "API key not valid. Please pass a valid API key.",
        [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "API_KEY_INVALID",
                "domain": "googleapis.com",
                "metadata": {"service": "generativelanguage.googleapis.com"},
            },
            {
                "@type": "type.googleapis.com/google.rpc.LocalizedMessage",
                "locale": "en-US",
                "message": "API key not valid.",
            },
        ],
    )


def quota_429_no_details() -> HttpResponse:
    return google_error(429, "RESOURCE_EXHAUSTED", "Resource has been exhausted (e.g. check quota).")


def key_refused() -> HttpResponse:
    return google_error(403, "PERMISSION_DENIED", "Method doesn't allow unregistered callers.")


def server_error() -> HttpResponse:
    return google_error(500, "INTERNAL", "An internal error has occurred.")


def timeout() -> TransportError:
    return TransportError("request timed out after 300 s", timeout=True)


# --- OpenAI-compatible (OpenRouter) --------------------------------------------------------------------------


def speech_ok(data: bytes | None = None, content_type: str = "audio/wav", generation_id: str = "gen-1") -> HttpResponse:
    body = data if data is not None else audio.sine_wav(1.0, lead_s=0.1, trail_s=0.1)
    return HttpResponse(200, body, {"content-type": content_type, "x-generation-id": generation_id})


def openrouter_error(code: int, message: str) -> HttpResponse:
    return json_response(code, {"error": {"code": code, "message": message}})
