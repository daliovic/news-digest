"""Anthropic-compatible Messages adapter (task T2.3, architecture 3.5).

`POST {base_url}/v1/messages` (the base URL has no `/v1`, for example `https://api.anthropic.com`), with
`x-api-key` and `anthropic-version`. `[text] structured`:
- `json_schema`: `output_config: {format: {type: "json_schema", schema}}`;
- `none`: no `output_config` (prompt and validation only), for servers that do not support it;
- `json_object` has no Messages equivalent and is a ConfigError.
`reasoning` (a [text] or step setting, absent by default) adds `output_config: {effort: <level>}`, the Messages API
effort (https://platform.claude.com/docs/en/build-with-claude/effort): `low`, `medium` or `high`
(`config.ANTHROPIC_EFFORTS`). Models that think hide the thinking, but it counts against `max_tokens`, so a lower
effort leaves more of it for the answer (and `max_output_tokens` defaults to 32000 here). Without the setting no
effort is sent (the model's default applies).
The body has `max_tokens` (required by the Messages API, from `max_output_tokens` of the task config) and no
`tools`, except for a request with `web_search` (the source finder, spec section 10): then `tools` holds only the
server tool `web_search_20250305` with `max_uses`. Later versions (`web_search_20260209` and up) run code on the
server to filter results, so they are not used. The answer is the text after the last search result block, and a
`pause_turn` stop is continued (the assistant content sent back as is), at most MAX_CONTINUES times, each with
`max_uses` set to the searches left (none left: the call fails). With no key
configured (a local server), no `x-api-key` header is sent.

The "Test" check never calls a model: `GET {base_url}/v1/models` with the key. Only `api.anthropic.com` is known to
check the key there; for other servers the result says "key not checked".
"""

import threading
from collections.abc import Mapping
from typing import Any

from news_digest.config import ANTHROPIC_EFFORTS, TextConfig
from news_digest.textgen.base import (
    AdapterRequest,
    AdapterResponse,
    ConfigError,
    OnEvent,
    ProviderError,
    TextGenError,
    Usage,
    priced,
)
from news_digest.textgen.http_api import (
    CHECK_TIMEOUT_S,
    CheckResult,
    HttpTransport,
    Redactor,
    Transport,
    answered_detail,
    answered_model,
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
WEB_SEARCH_TOOL = "web_search_20250305"  # basic web search; later versions add server-side code execution
MAX_CONTINUES = 3  # `pause_turn` continuations of one call (web search)
SEARCH_BLOCKS = ("server_tool_use", "web_search_tool_result")
ANTHROPIC_HOST = "api.anthropic.com"
HINT_400 = "if this server does not support output_config, set structured to none"


def request_body(request: AdapterRequest) -> dict[str, Any]:
    """The Messages body. Only these keys are ever sent: no tools (but the web search server tool for a request
    with `web_search`), no files, no other settings (but the effort, when `reasoning` is set)."""
    cfg = request.cfg
    body: dict[str, Any] = {
        "model": cfg.model,
        "max_tokens": cfg.max_output_tokens,
        "system": request.system,
        "messages": [{"role": "user", "content": request.user}],
    }
    output_config: dict[str, Any] = {}
    if cfg.structured == "json_schema":
        output_config["format"] = {"type": "json_schema", "schema": request.schema}
    elif cfg.structured != "none":
        raise ConfigError(
            f"structured mode {cfg.structured!r} is not supported by anthropic_compat (use json_schema or none)"
        )
    if cfg.reasoning is not None:
        if cfg.reasoning not in ANTHROPIC_EFFORTS:
            raise ConfigError(
                f"reasoning {cfg.reasoning!r} is not supported by anthropic_compat (use low, medium or high)"
            )
        output_config["effort"] = cfg.reasoning
    if output_config:
        body["output_config"] = output_config
    if request.web_search is not None:
        body["tools"] = [{"type": WEB_SEARCH_TOOL, "name": "web_search", "max_uses": request.web_search.max_uses}]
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
                f"structured {cfg.structured}, max_tokens {cfg.max_output_tokens}"
                + (f", effort {cfg.reasoning})" if cfg.reasoning is not None else ")"),
            }
        )
        hint = HINT_400 if cfg.structured == "json_schema" else ""
        response = self.transport.request(
            "POST", f"{base}/v1/messages", _headers(key, with_body=True), json_body(body), cfg.timeout_s, cancel, redact
        )
        raise_for_status(response, where, redact, hint)
        data = parse_json(response, where, redact)
        raw_usage = _usage(data)
        try:  # every request below was billed: a later error still carries what they used
            continues = 0
            while request.web_search is not None and isinstance(data, dict) and data.get("stop_reason") == "pause_turn":
                # A long search turn was paused: send the assistant content back as is to let it go on.
                if continues >= MAX_CONTINUES:
                    message = f"{where}: the search was still paused after {MAX_CONTINUES} continuations"
                    raise ProviderError(message, retryable=False)
                left = request.web_search.max_uses - raw_usage.web_searches
                if left <= 0:
                    uses = request.web_search.max_uses
                    message = f"{where}: the search was paused after using all {uses} searches (search_max_uses)"
                    raise ProviderError(message, retryable=False)
                continues += 1
                on_event({"type": "detail", "task": request.task, "detail": f"search paused, continuing ({continues})"})
                # The continuation may use only the searches left of this call's budget.
                tools = [{**body["tools"][0], "max_uses": left}]
                messages = [*body["messages"], {"role": "assistant", "content": data.get("content")}]
                body = {**body, "tools": tools, "messages": messages}
                response = self.transport.request(
                    "POST",
                    f"{base}/v1/messages",
                    _headers(key, with_body=True),
                    json_body(body),
                    cfg.timeout_s,
                    cancel,
                    redact,
                )
                raise_for_status(response, where, redact, hint)
                data = parse_json(response, where, redact)
                raw_usage = raw_usage + _usage(data)
            text, stop = _answer_text(data, where, cfg.max_output_tokens)
        except TextGenError as e:
            e.usage = priced(raw_usage, cfg) + e.usage
            raise
        usage = priced(raw_usage, cfg)
        model = answered_model(data, redact)
        warning = stop_warning(request.task, stop, cfg.max_output_tokens, "max_tokens", ("end_turn", None))
        if warning:
            on_event({"type": "warning", "task": request.task, "message": redact(warning)})
        on_event(
            {
                "type": "detail",
                "task": request.task,
                "detail": answered_detail(model, cfg.model, usage),
                "answered_model": model,
            }
        )
        return AdapterResponse(text, usage, model, cut=stop == "max_tokens")


def _answer_text(data: Any, where: str, max_tokens: int) -> tuple[str, str | None]:
    if not isinstance(data, dict) or not isinstance(data.get("content"), list):
        raise ProviderError(f"{where}: the answer has no content", retryable=False)
    blocks = [b for b in data["content"] if isinstance(b, dict)]
    last_search = max((i for i, b in enumerate(blocks) if b.get("type") in SEARCH_BLOCKS), default=-1)
    # With web search, the text before the last search is the model's talk about searching: the answer follows it.
    texts = [b["text"] for b in blocks[last_search + 1 :] if b.get("type") == "text"]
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
    server = usage.get("server_tool_use")
    searches = int_or_zero(server.get("web_search_requests")) if isinstance(server, dict) else 0
    tokens_in = int_or_zero(usage.get("input_tokens")) + cached
    return Usage(tokens_in, int_or_zero(usage.get("output_tokens")), None, searches)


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
