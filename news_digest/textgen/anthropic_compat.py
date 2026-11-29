"""Anthropic-compatible Messages adapter (task T2.3, architecture 3.5).

`POST {base_url}/v1/messages` (the base URL has no `/v1`, for example `https://api.anthropic.com`), with
`x-api-key` and `anthropic-version`. `[text] structured`:
- `json_schema`: `output_config: {format: {type: "json_schema", schema}}`;
- `none`: no `output_config` (prompt and validation only), for servers that do not support it;
- `json_object` has no Messages equivalent and is a ConfigError.
The body has `max_tokens` (required by the Messages API, from `max_output_tokens` of the task config) and never
has `tools`. With no key configured (a local server), no `x-api-key` header is sent.

The "Test" check never calls a model: `GET {base_url}/v1/models` with the key. Only `api.anthropic.com` is known to
check the key there; for other servers the result says "key not checked".
"""

import threading
from collections.abc import Mapping
from typing import Any

from news_digest.config import TextConfig
from news_digest.textgen.base import (
    AdapterRequest,
    AdapterResponse,
    ConfigError,
    OnEvent,
    ProviderError,
    Usage,
    priced,
)
from news_digest.textgen.http_api import (
    CHECK_TIMEOUT_S,
    CheckResult,
    HttpTransport,
    Redactor,
    Transport,
    base_headers,
    host_of,
    int_or_zero,
    json_body,
    load_key,
    no_room_message,
    parse_json,
    raise_for_status,
    require_base_url,
    stop_warning,
)

ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_HOST = "api.anthropic.com"
HINT_400 = "if this server does not support output_config, set structured to none"


def request_body(request: AdapterRequest) -> dict[str, Any]:
    """The Messages body. Only these keys are ever sent: no tools, no files, no other settings."""
    cfg = request.cfg
    body: dict[str, Any] = {
        "model": cfg.model,
        "max_tokens": cfg.max_output_tokens,
        "system": request.system,
        "messages": [{"role": "user", "content": request.user}],
    }
    if cfg.structured == "json_schema":
        body["output_config"] = {"format": {"type": "json_schema", "schema": request.schema}}
    elif cfg.structured != "none":
        raise ConfigError(
            f"structured mode {cfg.structured!r} is not supported by anthropic_compat (use json_schema or none)"
        )
    return body


def _headers(key: str | None, *, with_body: bool) -> dict[str, str]:
    extra = {"anthropic-version": ANTHROPIC_VERSION}
    if with_body:
        extra["Content-Type"] = "application/json"
    if key:
        extra["x-api-key"] = key
    return base_headers(extra)


class AnthropicCompat:
    """The `anthropic_compat` adapter. `transport` and `environ` are replaced in tests."""

    def __init__(self, transport: Transport | None = None, environ: Mapping[str, str] | None = None):
        self.transport = transport or HttpTransport()
        self.environ = environ

    def complete(self, request: AdapterRequest, on_event: OnEvent, cancel: threading.Event) -> AdapterResponse:
        cfg = request.cfg
        base = require_base_url(cfg)
        body = request_body(request)
        key = load_key(cfg, self.environ)
        redact = Redactor(key)
        where = f"{request.task}: {host_of(base)}"
        on_event(
            {
                "type": "detail",
                "task": request.task,
                "detail": f"POST {host_of(base)} v1/messages (model {cfg.model}, "
                f"structured {cfg.structured}, max_tokens {cfg.max_output_tokens})",
            }
        )
        response = self.transport.request(
            "POST", f"{base}/v1/messages", _headers(key, with_body=True), json_body(body), cfg.timeout_s, cancel, redact
        )
        raise_for_status(response, where, redact, HINT_400 if cfg.structured == "json_schema" else "")
        data = parse_json(response, where, redact)
        text, stop = _answer_text(data, where, cfg.max_output_tokens)
        usage = priced(_usage(data), cfg)
        warning = stop_warning(request.task, stop, cfg.max_output_tokens, "max_tokens", ("end_turn", None))
        if warning:
            on_event({"type": "warning", "task": request.task, "message": redact(warning)})
        on_event(
            {
                "type": "detail",
                "task": request.task,
                "detail": f"model answered ({usage.input_tokens} input tokens, {usage.output_tokens} output tokens)",
            }
        )
        return AdapterResponse(text, usage)


def _answer_text(data: Any, where: str, max_tokens: int) -> tuple[str, str | None]:
    if not isinstance(data, dict) or not isinstance(data.get("content"), list):
        raise ProviderError(f"{where}: the answer has no content", retryable=False)
    texts = [b["text"] for b in data["content"] if isinstance(b, dict) and b.get("type") == "text"]
    text = "".join(t for t in texts if isinstance(t, str))
    stop = data.get("stop_reason")
    stop = stop if isinstance(stop, str) else None
    if not text and stop == "max_tokens":
        raise ProviderError(no_room_message(where, "max_tokens", max_tokens), retryable=False)
    if not text:
        raise ProviderError(f"{where}: the answer has no text (stop_reason {stop})", retryable=False)
    return text, stop


def _usage(data: dict) -> Usage:
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return Usage()
    cached = int_or_zero(usage.get("cache_creation_input_tokens")) + int_or_zero(usage.get("cache_read_input_tokens"))
    # The Messages API reports no cost: cost_usd stays None here and comes from [text.prices] when set
    # (cache tokens are priced at the input price, so that cost is approximate: cache writes cost more and cache
    # reads less than input).
    return Usage(int_or_zero(usage.get("input_tokens")) + cached, int_or_zero(usage.get("output_tokens")), None)


def check_connection(
    cfg: TextConfig, transport: Transport | None = None, environ: Mapping[str, str] | None = None
) -> CheckResult:
    """The "Test" button: `GET /v1/models`, never a model call. Raises the textgen errors on failure."""
    base = require_base_url(cfg)
    host = host_of(base)
    key = load_key(cfg, environ)
    redact = Redactor(key)
    if host == ANTHROPIC_HOST and not key:
        raise ConfigError("the Anthropic API needs a key (set api_key_file or api_key_env)")
    transport = transport or HttpTransport()
    timeout = min(cfg.timeout_s, CHECK_TIMEOUT_S)
    response = transport.request(
        "GET", f"{base}/v1/models", _headers(key, with_body=False), None, timeout, threading.Event(), redact
    )
    raise_for_status(response, f"test: {host}", redact)
    data = parse_json(response, f"test: {host}", redact)
    models = data.get("data") if isinstance(data, dict) else None
    count = f", {len(models)} models listed" if isinstance(models, list) else ""
    if host == ANTHROPIC_HOST:
        return CheckResult(f"Anthropic accepted the key{count}", key_checked=True)
    return CheckResult(f"{host} answered GET /v1/models{count} (key not checked)", key_checked=False)
