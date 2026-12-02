"""Gemini TTS adapter: `generateContent`, checked first with `countTokens` on the exact same body.

Request shape (from the prototype's src/gemini_tts.py, single voice, and the M0.5 test):

    {"contents": [{"parts": [{"text": "<section>", "speechMetadata": {"style": "news broadcast"}}]}],
     "generationConfig": {"responseModalities": ["AUDIO"],
                          "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Aoede"}}}}}

countTokens takes `{"generateContentRequest": {"model": "models/<model>", ...that body...}}`. It parses the whole
request, generates no audio and uses no TTS quota. The body is serialized once and those bytes are what
generateContent receives, so the check and the request can never differ.

The key goes only in the `x-goog-api-key` header, never in the URL.
"""

import base64
import binascii
import json
from dataclasses import dataclass
from typing import Any

from . import audio
from .base import BadAudio, ConfigError, ProviderError, QuotaExceeded, RequestRejected, TooLong, TtsRequest
from .engine import AUDIO_S_PER_CHAR, AUDIO_TOKENS_PER_S, SectionTts, Sent
from .http import BoundedClient, HttpClient, HttpResponse, TransportError

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-3.8-flash-tts"
MAX_INPUT_TOKENS = 8192  # per request (model page)
MAX_OUTPUT_TOKENS = 15_000  # estimated audio tokens; a margin under the 16,384 limit
COUNT_TIMEOUT_S = 60
GENERATE_TIMEOUT_S = 300
MESSAGE_LIMIT = 300  # characters of a provider error message kept in our error (the quota names are kept whole)
QUOTA_VIOLATIONS = 3  # QuotaFailure violations named in a 429 error
QUOTA_FIELD_LIMIT = 100  # characters of one quotaId, metric or limit
MODEL_NAME_LIMIT = 100  # characters of the answer's modelVersion kept for the job log


@dataclass(frozen=True)
class GeminiBody:
    text: str
    body_json: str  # the generateContent body, serialized once


class GeminiTts(SectionTts):
    provider = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str | None = None,
        http: HttpClient | None = None,
        model: str = DEFAULT_MODEL,
        **kwargs: Any,
    ):
        super().__init__(model=model, **kwargs)
        self._api_key = api_key
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.http = http or BoundedClient()

    def _prepare(self, index: int, text: str, req: TtsRequest, model: str) -> GeminiBody:
        part: dict[str, Any] = {"text": text}
        if req.style:
            part["speechMetadata"] = {"style": req.style}
        body = {
            "contents": [{"parts": [part]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": req.voice}}},
            },
        }
        return GeminiBody(text, json.dumps(body, ensure_ascii=False))

    def _check(self, prepared: GeminiBody, model: str) -> int:
        audio_tokens = len(prepared.text) * AUDIO_S_PER_CHAR * AUDIO_TOKENS_PER_S
        if audio_tokens > MAX_OUTPUT_TOKENS:
            raise TooLong(
                f"a section of {len(prepared.text)} characters gives about {audio_tokens:.0f} audio tokens, over the "
                f"{MAX_OUTPUT_TOKENS} limit; make the section shorter"
            )
        wrapped = {"generateContentRequest": {"model": f"models/{model}", **json.loads(prepared.body_json)}}
        r = self._post(model, "countTokens", json.dumps(wrapped, ensure_ascii=False).encode("utf-8"), COUNT_TIMEOUT_S)
        if r.status != 200:
            raise _error("countTokens (nothing was sent)", r, self._api_key, count_tokens=True)
        total = _json(r, "countTokens").get("totalTokens")
        if not isinstance(total, int) or isinstance(total, bool):
            raise ProviderError("Gemini countTokens: the answer has no totalTokens")
        if total > MAX_INPUT_TOKENS:
            raise TooLong(f"a section has {total} input tokens, over the {MAX_INPUT_TOKENS} limit")
        return total

    def _send(self, prepared: GeminiBody, model: str) -> Sent:
        r = self._post(model, "generateContent", prepared.body_json.encode("utf-8"), GENERATE_TIMEOUT_S)
        if r.status != 200:
            raise _error("generateContent", r, self._api_key)
        data = _json(r, "generateContent")
        block = (data.get("promptFeedback") or {}).get("blockReason")
        if block:
            raise RequestRejected(f"Gemini blocked the request ({block})")
        wav = _audio(data)
        usage = data.get("usageMetadata") or {}
        return Sent(
            wav=wav,
            request_id=data.get("responseId") if isinstance(data.get("responseId"), str) else None,
            input_tokens=_int(usage.get("promptTokenCount")),
            output_tokens=_int(usage.get("candidatesTokenCount")),
            answered_model=_model_version(data),
        )

    def _post(self, model: str, method: str, body: bytes, timeout: float) -> HttpResponse:
        url = f"{self.base_url}/models/{model}:{method}"
        headers = {"Content-Type": "application/json", "x-goog-api-key": self._api_key}
        try:
            return self.http.post(url, headers, body, timeout)
        except TransportError as e:
            counted = "" if method == "countTokens" else "; it may still have counted, so it is not retried"
            raise ProviderError(f"Gemini {method}: {e}{counted}") from e


def _audio(data: dict) -> bytes:
    candidates = data.get("candidates") or []
    first = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
    parts = (first.get("content") or {}).get("parts") or []
    for part in parts:
        inline = part.get("inlineData") if isinstance(part, dict) else None
        if isinstance(inline, dict) and inline.get("data"):
            try:
                raw = base64.b64decode(inline["data"], validate=True)
            except (binascii.Error, ValueError, TypeError) as e:
                raise BadAudio("Gemini audio is not valid base64") from e
            wav, _ = audio.to_wav(raw, str(inline.get("mimeType", "")))
            return wav
    reason = first.get("finishReason") or "none"
    raise BadAudio(f"Gemini answered without audio (finishReason {reason})")


def _json(r: HttpResponse, what: str) -> dict:
    try:
        data = json.loads(r.body)
    except ValueError as e:
        raise ProviderError(f"Gemini {what}: the answer is not JSON") from e
    if not isinstance(data, dict):
        raise ProviderError(f"Gemini {what}: the answer is not a JSON object")
    return data


def _model_version(data: dict) -> str | None:
    """The model that answered (`modelVersion`), for the job log. Cut, because it is text from the provider."""
    value = data.get("modelVersion")
    if not isinstance(value, str):
        return None
    return value.strip()[:MODEL_NAME_LIMIT] or None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _error(what: str, r: HttpResponse, key: str, *, count_tokens: bool = False) -> Exception:
    """Map an HTTP error from Google to a TtsError. Google errors look like
    {"error": {"code": 429, "message": "...", "status": "RESOURCE_EXHAUSTED", "details": [...]}}.

    A 429 names the limits it hit (quotaId, metric, limit) before the free text, so cutting the free text to
    MESSAGE_LIMIT never hides which limit it was. The key is removed from everything before anything is cut.
    countTokens has its own limits, so a 429 there never says anything about the TTS daily quota."""
    try:
        err = json.loads(r.body or b"{}").get("error") or {}
    except (ValueError, AttributeError):
        err = {}
    if not isinstance(err, dict):
        err = {}
    status = str(err.get("status") or "")
    message = _cut(_redact(" ".join(str(err.get("message") or "").split()), key), MESSAGE_LIMIT)
    details = err.get("details") or []
    quota = tuple(quota_violations(details, key)) if r.status == 429 else ()
    text = f"Gemini {what}: HTTP {r.status}{' ' + status if status else ''}"
    if quota:
        text += f" (quota {'; '.join(quota)})"
    text += f": {message}" if message else ""
    if r.status == 429 and count_tokens:
        return QuotaExceeded(
            f"{text}. countTokens limit reached; no TTS request was sent, wait, then try again",
            scope="unknown",
            quota=quota,
        )
    if r.status == 429:
        scope = quota_scope(details)
        if scope == "minute":
            return QuotaExceeded(f"{text}. Per-minute limit: try again in a minute", scope="minute", quota=quota)
        if scope == "day":
            return QuotaExceeded(f"{text}. Daily quota used up: no more TTS requests today", scope="day", quota=quota)
        return QuotaExceeded(text, scope="unknown", quota=quota)
    if r.status in (401, 403) or (r.status == 400 and _key_invalid(details)):
        return ConfigError(f"{text} (check the key in tts.api_key_file)")
    if r.status == 404:
        return ConfigError(f"{text} (check tts.model)")
    if 400 <= r.status < 500:
        return RequestRejected(text)
    return ProviderError(text)


def _redact(text: str, key: str) -> str:
    return text.replace(key, "[key]") if key else text


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def quota_violations(details: Any, key: str = "") -> list[str]:
    """One short line per google.rpc.QuotaFailure violation: quotaId, then the metric (without the
    "generativelanguage.googleapis.com/" service part) and the limit (quotaValue), for example
    "GenerateRequestsPerDayPerProjectPerModel-FreeTier, metric generate_requests_per_model_per_day, limit 10".
    At most QUOTA_VIOLATIONS lines, each field cut to QUOTA_FIELD_LIMIT characters. The key is removed from each
    field before it is cut, so no piece of it is left by a cut."""
    lines = []
    for d in details if isinstance(details, list) else []:
        if not isinstance(d, dict) or not str(d.get("@type", "")).endswith("google.rpc.QuotaFailure"):
            continue
        for v in d.get("violations") or []:
            if not isinstance(v, dict):
                continue
            metric = str(v.get("quotaMetric") or "").rsplit("/", 1)[-1]
            limit = v.get("quotaValue", v.get("limit"))
            parts = [
                str(v.get("quotaId") or ""),
                f"metric {metric}" if metric else "",
                f"limit {limit}" if limit not in (None, "") else "",
            ]
            line = ", ".join(_cut(_redact(" ".join(p.split()), key), QUOTA_FIELD_LIMIT) for p in parts if p)
            if line:
                lines.append(line)
    return lines[:QUOTA_VIOLATIONS]


def _key_invalid(details: Any) -> bool:
    """Google answers a wrong key with HTTP 400 and a google.rpc.ErrorInfo whose reason is API_KEY_INVALID."""
    return any(
        isinstance(d, dict)
        and str(d.get("@type", "")).endswith("google.rpc.ErrorInfo")
        and d.get("reason") == "API_KEY_INVALID"
        for d in (details if isinstance(details, list) else [])
    )


def quota_scope(details: Any) -> str:
    """ "day", "minute" or "unknown", from the google.rpc.QuotaFailure details of a 429.

    A violation looks like {"quotaMetric": "generativelanguage.googleapis.com/generate_requests_per_model_per_day",
    "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier", ...}. A per-day violation wins over a
    per-minute one, because it blocks the rest of the day.
    """
    found = set()
    for d in details if isinstance(details, list) else []:
        if not isinstance(d, dict) or not str(d.get("@type", "")).endswith("google.rpc.QuotaFailure"):
            continue
        for v in d.get("violations") or []:
            if not isinstance(v, dict):
                continue
            ident = (str(v.get("quotaId", "")) + " " + str(v.get("quotaMetric", ""))).lower()
            ident = ident.replace("_", "").replace("-", "")
            if "perday" in ident:
                found.add("day")
            elif "perminute" in ident:
                found.add("minute")
    if "day" in found:
        return "day"
    return "minute" if "minute" in found else "unknown"
