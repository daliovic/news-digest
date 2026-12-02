"""OpenAI-compatible `/audio/speech` adapter, shaped for OpenRouter (docs/research/tts.md, section 2).

    POST {base_url}/audio/speech          (base_url includes /v1, for example https://openrouter.ai/api/v1)
    Authorization: Bearer <key>
    {"model": "google/gemini-3.8-flash-tts", "input": "<section>", "voice": "Aoede",
     "instructions": "news broadcast", "response_format": "wav"}

The answer is the raw audio (WAV, or raw 24 kHz 16-bit PCM for "pcm"); JSON comes only with errors. OpenRouter
sends the generation id in `X-Generation-Id`. There is no dry-run endpoint like countTokens, so validate() only
runs local checks and spends nothing. The answer has no token counts, so the cost of a request is not known here
(the estimate still gives one from the configured prices).
"""

import json
from dataclasses import dataclass
from typing import Any

from . import audio
from .base import ConfigError, ProviderError, QuotaExceeded, RequestRejected, TooLong, TtsRequest
from .engine import SectionTts, Sent
from .http import BoundedClient, HttpClient, HttpResponse, TransportError

MAX_INPUT_CHARS = 4096  # the OpenAI limit for `input` and `instructions`; Gemini sections are far shorter
RESPONSE_FORMAT = "wav"
SPEECH_TIMEOUT_S = 300
MESSAGE_LIMIT = 300


@dataclass(frozen=True)
class SpeechBody:
    text: str
    body_json: str


class OpenAICompatTts(SectionTts):
    provider = "openai_compat"

    def __init__(self, *, api_key: str, base_url: str, http: HttpClient | None = None, **kwargs: Any):
        super().__init__(**kwargs)
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.http = http or BoundedClient()

    def _prepare(self, index: int, text: str, req: TtsRequest, model: str) -> SpeechBody:
        body: dict[str, Any] = {"model": model, "input": text, "voice": req.voice}
        if req.style:
            body["instructions"] = req.style
        body["response_format"] = RESPONSE_FORMAT
        return SpeechBody(text, json.dumps(body, ensure_ascii=False))

    def _check(self, prepared: SpeechBody, model: str) -> None:
        body = json.loads(prepared.body_json)
        if len(body["input"]) > MAX_INPUT_CHARS:
            raise TooLong(
                f"a section has {len(body['input'])} characters, over the {MAX_INPUT_CHARS} limit of /audio/speech"
            )
        if len(body.get("instructions", "")) > MAX_INPUT_CHARS:
            raise RequestRejected(f"tts.style is over {MAX_INPUT_CHARS} characters")
        if not str(body["voice"]).strip():
            raise ConfigError("tts.voice is empty")
        return None

    def _send(self, prepared: SpeechBody, model: str) -> Sent:
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self._api_key}"}
        try:
            r = self.http.post(
                f"{self.base_url}/audio/speech", headers, prepared.body_json.encode("utf-8"), SPEECH_TIMEOUT_S
            )
        except TransportError as e:
            raise ProviderError(f"/audio/speech: {e}; it may still have counted, so it is not retried") from e
        if r.status != 200:
            raise _error(r)
        if r.headers.get("content-type", "").startswith("application/json"):
            raise ProviderError("/audio/speech answered with JSON instead of audio")
        wav, _ = audio.to_wav(r.body, r.headers.get("content-type", ""))
        return Sent(wav=wav, request_id=r.headers.get("x-generation-id") or None)


def _error(r: HttpResponse) -> Exception:
    """OpenRouter: {"error": {"code": 429, "message": "..."}}; OpenAI: {"error": {"message", "type", "code"}}."""
    try:
        err = json.loads(r.body or b"{}").get("error") or {}
    except (ValueError, AttributeError):
        err = {}
    if not isinstance(err, dict):
        err = {}
    message = str(err.get("message") or "")[:MESSAGE_LIMIT]
    code = str(err.get("code") or err.get("type") or "")
    text = f"/audio/speech: HTTP {r.status}{': ' + message if message else ''}"
    if r.status == 402 or code == "insufficient_quota":
        return QuotaExceeded(f"{text} (no credits left with the provider)", scope="credits")
    if r.status == 429:
        return QuotaExceeded(f"{text} (rate limit: wait, then try again)", scope="unknown")
    if r.status in (401, 403):
        return ConfigError(f"{text} (check the key in tts.api_key_file)")
    if r.status == 404:
        return ConfigError(f"{text} (check tts.base_url and tts.model)")
    if 400 <= r.status < 500:
        return RequestRejected(text)
    return ProviderError(text)
