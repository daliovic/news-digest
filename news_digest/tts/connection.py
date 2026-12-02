"""The "Test" button of the TTS provider (architecture 3.5): one GET that never generates audio.

- `gemini`: `GET {base_url}/models/<model>` with the key in `x-goog-api-key`. Google answers only with a valid key,
  so it checks the key and the model name. No countTokens, no generateContent.
- `openai_compat` on OpenRouter: `GET {base_url}/key` checks the key (as the text check does).
- `openai_compat` elsewhere: `GET {base_url}/models` checks only that the server answers ("key not checked").

These checks use no TTS quota: they never write to `tts_usage` and never touch the quota counter. The key goes only
in a request header and is removed from every message.
"""

import json
import os
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..config import TtsConfig
from .base import ConfigError, ProviderError, QuotaExceeded, read_api_key
from .gemini import DEFAULT_BASE_URL, _key_invalid
from .http import BoundedClient, HttpClient, HttpResponse, TransportError

CHECK_TIMEOUT_S = 30
MESSAGE_LIMIT = 300
OPENROUTER_HOST = "openrouter.ai"


@dataclass(frozen=True)
class TtsCheck:
    """The answer of the TTS "Test" check. `key_checked` is False when the server answered but may ignore keys."""

    message: str
    key_checked: bool


def check_connection(
    cfg: TtsConfig, http: HttpClient | None = None, environ: Mapping[str, str] | None = None, table: str = "tts"
) -> TtsCheck:
    """Check one TTS provider (`[tts]`, or `[tts.fallback]` with `table="tts.fallback"`) without using quota.
    Raises TtsError subclasses on failure."""
    key = read_api_key(cfg.api_key_file, cfg.api_key_env, environ, table, cfg.api_key_saved, cfg.api_key_typed)
    client = http or BoundedClient()
    hint = key_hint(cfg, table, environ)
    if cfg.provider == "gemini":
        return _gemini(cfg, key, client, table, hint)
    if cfg.provider == "openai_compat":
        return _openai_compat(cfg, key, client, table, hint)
    raise ConfigError(f"unknown TTS provider: {cfg.provider}")


def key_hint(cfg: TtsConfig, table: str, environ: Mapping[str, str] | None = None) -> str:
    """Where the key that a refused test sent came from, for "check the key in ...": the same order as
    `read_api_key` (a key typed in the Settings form, the variable, the saved key, the file)."""
    env = os.environ if environ is None else environ
    if cfg.api_key_typed:
        return "the key typed in the form"
    if cfg.api_key_env and env.get(cfg.api_key_env, "").strip():
        return f"the key in {table}.api_key_env"
    if cfg.api_key_saved is not None:
        return f"the saved key of {table}"
    return f"the key in {table}.api_key_file"


def _gemini(cfg: TtsConfig, key: str, http: HttpClient, table: str, hint: str) -> TtsCheck:
    base = (cfg.base_url or DEFAULT_BASE_URL).rstrip("/")
    model = urllib.parse.quote(cfg.model, safe="-._")
    r = _get(http, f"{base}/models/{model}", {"x-goog-api-key": key}, "Gemini test", key)
    if r.status != 200:
        raise _gemini_error(r, key, table, hint)
    name = _json(r, "Gemini test", key).get("name")
    shown = name.removeprefix("models/") if isinstance(name, str) and name else cfg.model
    return TtsCheck(f"Gemini accepted the key; model {_short(shown, key)} found", key_checked=True)


def _openai_compat(cfg: TtsConfig, key: str, http: HttpClient, table: str, hint: str) -> TtsCheck:
    if not cfg.base_url:
        raise ConfigError(f"{table}.base_url is required for openai_compat")
    base = cfg.base_url.rstrip("/")
    host = urllib.parse.urlsplit(base).hostname or base
    headers = {"Authorization": f"Bearer {key}"}
    if host == OPENROUTER_HOST:
        r = _get(http, f"{base}/key", headers, f"test: {host}", key)
        if r.status != 200:
            raise _openai_error(r, host, key, table, hint)
        info = _json(r, f"test: {host}", key).get("data")
        left = info.get("limit_remaining") if isinstance(info, dict) else None
        message = "OpenRouter accepted the key"
        if isinstance(left, int | float) and not isinstance(left, bool):
            message += f" (credit left: {left:g} USD)"
        return TtsCheck(message, key_checked=True)
    r = _get(http, f"{base}/models", headers, f"test: {host}", key)
    if r.status != 200:
        raise _openai_error(r, host, key, table, hint)
    models = _json(r, f"test: {host}", key).get("data")
    count = f", {len(models)} models listed" if isinstance(models, list) else ""
    return TtsCheck(f"{host} answered GET /models{count} (key not checked)", key_checked=False)


def _get(http: HttpClient, url: str, headers: dict[str, str], what: str, key: str) -> HttpResponse:
    try:
        return http.get(url, {"Accept": "application/json", **headers}, CHECK_TIMEOUT_S)
    except TransportError as e:
        raise ProviderError(f"{what}: {_short(str(e), key)}") from None


def _json(r: HttpResponse, what: str, key: str) -> dict[str, Any]:
    try:
        data = json.loads(r.body)
    except ValueError:
        raise ProviderError(f"{what}: the answer is not JSON") from None
    if not isinstance(data, dict):
        raise ProviderError(f"{what}: the answer is not a JSON object")
    return data


def _error_body(r: HttpResponse) -> dict:
    try:
        err = json.loads(r.body or b"{}").get("error") or {}
    except (ValueError, AttributeError):
        err = {}
    return err if isinstance(err, dict) else {}


def _gemini_error(r: HttpResponse, key: str, table: str, hint: str) -> Exception:
    err = _error_body(r)
    status = str(err.get("status") or "")
    message = _short(str(err.get("message") or ""), key)
    text = f"Gemini test: HTTP {r.status}{' ' + status if status else ''}{': ' + message if message else ''}"
    if r.status in (401, 403) or (r.status == 400 and _key_invalid(err.get("details"))):
        return ConfigError(f"{text} (check {hint})")
    if r.status == 404:
        return ConfigError(f"{text} (check {table}.model)")
    if r.status == 429:
        return QuotaExceeded(f"{text} (rate limit on the model list: wait, then try again)", scope="unknown")
    return ProviderError(text)


def _openai_error(r: HttpResponse, host: str, key: str, table: str, hint: str) -> Exception:
    message = _short(str(_error_body(r).get("message") or ""), key)
    text = f"test: {host}: HTTP {r.status}{': ' + message if message else ''}"
    if r.status in (401, 403):
        return ConfigError(f"{text} (check {hint})")
    if r.status == 404:
        return ConfigError(f"{text} (check {table}.base_url)")
    if r.status == 429:
        return QuotaExceeded(f"{text} (rate limit: wait, then try again)", scope="unknown")
    return ProviderError(text)


def _short(text: str, key: str) -> str:
    """The text without the key (also in its URL-escaped form), cut to MESSAGE_LIMIT characters."""
    for form in {key, urllib.parse.quote(key, safe=""), urllib.parse.quote_plus(key)}:
        if form:
            text = text.replace(form, "[key]")
    return text[:MESSAGE_LIMIT]
