"""OpenAI-compatible Chat Completions adapter (task T2.3, architecture 3.5).

`POST {base_url}/chat/completions` (the base URL includes `/v1`, for example `https://openrouter.ai/api/v1`).
`[text] structured` picks how the answer is held to the schema:
- `json_schema`: `response_format: {type: "json_schema", json_schema: {name, strict: true, schema}}`;
- `json_object`: `response_format: {type: "json_object"}` (valid JSON, the schema is only in the prompt);
- `none`: no `response_format` (prompt and validation only).
The body has `max_tokens` (from `max_output_tokens` of the task config) and no `tools`, except for a request with
`web_search` (the source finder, spec section 10): then `tools` holds only OpenRouter's server tool
`openrouter:web_search` (OpenRouter only; the `web` plugin and the `:online` suffix are deprecated). Its engine is
always `exa`, never `auto` or `native`: OpenRouter enforces `max_uses` only for searches it runs itself (with a
provider's native search it forwards `max_uses` to Anthropic only, so a Gemini model searched 37 times with
`max_uses` 3). `stop_server_tools_when` stops OpenRouter's tool loop after `max_uses` steps, so one request makes at
most `max_uses` + 1 model turns (`model_turns`). The key goes in `Authorization: Bearer`; with no key configured (a
local server), no Authorization header is sent.

`reasoning` (a [text] or step setting, absent by default) adds the server's own reasoning field, picked by the
base_url host (`config.REASONING_FORMATS`): OpenRouter's unified `reasoning: {"effort": <level>}` object
(https://openrouter.ai/docs/guides/best-practices/reasoning-tokens), or `reasoning_effort: <level>` for OpenAI
(https://developers.openai.com/api/reference/resources/chat) and Google's OpenAI compatibility layer
(https://ai.google.dev/gemini-api/docs/openai). "none" is sent as such: it turns reasoning off where the model
allows it. Without the setting the body has no reasoning key at all. The config check refuses it for other servers.

The "Test" check never calls a model: OpenRouter `GET /key` checks the key; any other server gets
`GET {base_url}/models` with the key. When a key is set, a second `GET /models` without it tells whether the
server checks keys: a 401 or 403 there means the first answer accepted the key (9router with `REQUIRE_API_KEY`);
an answer without a key means the server may ignore keys ("key not checked").
"""

import threading
from collections.abc import Mapping
from typing import Any

from news_digest.config import REASONING_LEVELS, TOKEN_PARAMS, TextConfig, reasoning_format, reasoning_refused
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

OPENROUTER_HOST = "openrouter.ai"
WEB_SEARCH_TOOL = "openrouter:web_search"
# OpenRouter runs Exa searches itself, so it enforces max_uses; "auto" picks the provider's native search when the
# model has one, and native search ignores max_uses (but for Anthropic). Exa "auto" mode: 0.007 USD per search.
WEB_SEARCH_ENGINE = "exa"
EXA_SEARCH_USD = 0.007  # one search in Exa "auto" mode, with up to EXA_RESULTS_INCLUDED results
EXA_RESULTS_INCLUDED = 10
EXA_EXTRA_RESULT_USD = 0.001  # each result above EXA_RESULTS_INCLUDED
HINT_400 = "if this server does not support json_schema, set structured to json_object or none"


def request_body(request: AdapterRequest) -> dict[str, Any]:
    """The Chat Completions body. Only these keys are ever sent: no tools (but OpenRouter's web search server tool
    for a request with `web_search`), no files, no other settings (but the reasoning field, when set)."""
    cfg = request.cfg
    if cfg.token_param not in TOKEN_PARAMS:
        raise ConfigError(f"unknown token_param {cfg.token_param!r} for openai_compat")
    body: dict[str, Any] = {
        "model": cfg.model,
        "messages": [
            {"role": "system", "content": request.system},
            {"role": "user", "content": request.user},
        ],
        cfg.token_param: cfg.max_output_tokens,
    }
    if cfg.structured == "json_schema":
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": request.task, "strict": True, "schema": request.schema},
        }
    elif cfg.structured == "json_object":
        body["response_format"] = {"type": "json_object"}
    elif cfg.structured != "none":
        raise ConfigError(f"unknown structured mode {cfg.structured!r} for openai_compat")
    if cfg.reasoning is not None:
        body.update(reasoning_field(cfg))
    if request.web_search is not None:
        if host_of(cfg.base_url or "") != OPENROUTER_HOST:
            raise ConfigError("web search with openai_compat needs OpenRouter (base_url on openrouter.ai)")
        search = request.web_search
        params = {"engine": WEB_SEARCH_ENGINE, "max_results": search.max_results, "max_uses": search.max_uses}
        body["tools"] = [{"type": WEB_SEARCH_TOOL, "parameters": params}]
        # After max_uses searches, a further search call only returns an error to the model, but it still takes a
        # step of the tool loop (30 by default). This stops the loop after max_uses steps; OpenRouter then makes
        # one last turn with tools off, so the request makes at most model_turns(max_uses) model turns.
        body["stop_server_tools_when"] = [{"type": "step_count_is", "step_count": search.max_uses}]
    return body


def reasoning_field(cfg: TextConfig) -> dict[str, Any]:
    """The body key that sets the reasoning effort, in the format of the server (see the module docstring)."""
    if cfg.reasoning not in REASONING_LEVELS:
        raise ConfigError(f"unknown reasoning {cfg.reasoning!r} for openai_compat")
    found = reasoning_format(cfg.method, cfg.base_url)
    if found == "openrouter":
        return {"reasoning": {"effort": cfg.reasoning}}
    if found == "openai":
        return {"reasoning_effort": cfg.reasoning}
    raise ConfigError(f"reasoning is not supported: {reasoning_refused(cfg.method, cfg.base_url, cfg.reasoning)}")


def exa_search_price(max_results: int) -> float:
    """USD per search with the Exa engine (OpenRouter's price list, read 2026-11-30)."""
    return EXA_SEARCH_USD + EXA_EXTRA_RESULT_USD * max(0, max_results - EXA_RESULTS_INCLUDED)


def model_turns(max_uses: int) -> int:
    """Model turns of one web search request at most: one per step of OpenRouter's tool loop, plus the last one.
    Each turn reads the whole context again and may write up to `max_tokens` (reasoning tokens included)."""
    return max_uses + 1


def _headers(key: str | None) -> dict[str, str]:
    extra = {"Content-Type": "application/json"}
    if key:
        extra["Authorization"] = f"Bearer {key}"
    return base_headers(extra)


class OpenAICompat:
    """The `openai_compat` adapter. `transport` and `environ` are replaced in tests."""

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
                "detail": f"POST {host_of(base)} chat/completions (model {cfg.model}, "
                f"structured {cfg.structured}, {cfg.token_param} {cfg.max_output_tokens}"
                + (f", reasoning {cfg.reasoning})" if cfg.reasoning is not None else ")"),
            }
        )
        response = self.transport.request(
            "POST", f"{base}/chat/completions", _headers(key), json_body(body), cfg.timeout_s, cancel, redact
        )
        raise_for_status(response, where, redact, HINT_400 if cfg.structured == "json_schema" else "")
        data = parse_json(response, where, redact)
        usage = priced(_usage(data), cfg)
        try:
            text, finish = _answer_text(data, where, redact, cfg)
        except ProviderError as e:
            # The call was billed (a reasoning model can use all max_tokens before it writes the answer): the job
            # log shows what it spent.
            e.usage = usage
            raise
        model = answered_model(data, redact)
        warning = stop_warning(request.task, finish, cfg.max_output_tokens, "length", ("stop", None), cfg.token_param)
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
        return AdapterResponse(text, usage, model, cut=finish == "length")


def _answer_text(data: Any, where: str, redact: Redactor, cfg: TextConfig) -> tuple[str, str | None]:
    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ProviderError(f"{where}: the answer has no choices", retryable=False)
    choice = choices[0]
    finish = choice.get("finish_reason")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise ProviderError(f"{where}: the answer has no message", retryable=False)
    content = message.get("content")
    if isinstance(content, list):  # some servers send content parts
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    if isinstance(content, str) and content:
        return content, finish if isinstance(finish, str) else None
    refusal = message.get("refusal")
    if isinstance(refusal, str) and refusal:
        # Kept as the raw output, so validation fails, the retry runs and the run folder shows the refusal.
        return refusal, "refusal"
    if finish == "length":
        raise ProviderError(no_room_message(where, cfg.token_param, cfg.max_output_tokens), retryable=False)
    raise ProviderError(f"{where}: the answer has no text (finish_reason {redact(str(finish))})", retryable=False)


def _usage(data: Any) -> Usage:
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return Usage()
    cost = usage.get("cost")  # OpenRouter reports the cost in USD credits; it wins over [text.prices]
    cost_usd = float(cost) if isinstance(cost, int | float) and not isinstance(cost, bool) else None
    server = usage.get("server_tool_use_details")
    searches = int_or_zero(server.get("web_search_requests")) if isinstance(server, dict) else 0
    return Usage(
        int_or_zero(usage.get("prompt_tokens")), int_or_zero(usage.get("completion_tokens")), cost_usd, searches
    )


def check_connection(
    cfg: TextConfig, transport: Transport | None = None, environ: Mapping[str, str] | None = None
) -> CheckResult:
    """The "Test" button: never calls a model and uses no quota. Raises the textgen errors on failure."""
    base = require_base_url(cfg)
    host = host_of(base)
    key = load_key(cfg, environ)
    redact = Redactor(key)
    transport = transport or HttpTransport()
    timeout = min(cfg.timeout_s, CHECK_TIMEOUT_S)
    if host == OPENROUTER_HOST:
        if not key:
            raise ConfigError("OpenRouter needs an API key (set api_key_file or api_key_env)")
        response = transport.request("GET", f"{base}/key", _headers(key), None, timeout, threading.Event(), redact)
        raise_for_status(response, f"test: {host}", redact)
        data = parse_json(response, f"test: {host}", redact)
        info = data.get("data") if isinstance(data, dict) else None
        left = info.get("limit_remaining") if isinstance(info, dict) else None
        message = "OpenRouter accepted the key"
        if isinstance(left, int | float) and not isinstance(left, bool):
            message += f" (credit left: {left:g} USD)"
        return CheckResult(message, key_checked=True)
    response = transport.request("GET", f"{base}/models", _headers(key), None, timeout, threading.Event(), redact)
    raise_for_status(response, f"test: {host}", redact)
    data = parse_json(response, f"test: {host}", redact)
    models = data.get("data") if isinstance(data, dict) else None
    count = f", {len(models)} models listed" if isinstance(models, list) else ""
    if not key:
        return CheckResult(f"{host} answered GET /models{count} (no key set)", key_checked=False)
    if _refuses_without_key(transport, base, timeout, redact):
        return CheckResult(f"{host} accepted the key: GET /models{count}", key_checked=True)
    return CheckResult(f"{host} answered GET /models{count} (key not checked)", key_checked=False)


def _refuses_without_key(transport: Transport, base: str, timeout: float, redact: Redactor) -> bool:
    """True when the server answers GET /models without a key with 401 or 403: then the 200 with the key means it
    accepted the key (9router with REQUIRE_API_KEY, for example). False when it answers anyway (it may ignore
    keys) or the second request fails."""
    try:
        response = transport.request("GET", f"{base}/models", _headers(None), None, timeout, threading.Event(), redact)
    except TextGenError:
        return False
    return response.status in (401, 403)
