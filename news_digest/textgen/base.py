"""The text generation interface: generate(), TextResult and errors (architecture 3.5).

`generate()` is shared by every text method. It builds the prompt of a task, calls the adapter, parses and
validates the JSON answer, and retries once with the list of errors. An answer that the provider cut at the output
token limit (`AdapterResponse.cut`) and that is not valid is not retried: the same limit would cut the retry too,
so generate() raises OutputCut at once. With `structured = "none"`, a required key that the model left out and
whose schema allows null is filled with null before the check (a `detail` event lists them).

A retryable provider error (a rate limit (HTTP 429), a busy or failing server (408, 409, 425, 5xx), a network
error, or a failed `claude` run) is retried too, at most PROVIDER_RETRIES times per task, after a wait (the
Retry-After of the answer when given, capped at RETRY_WAIT_MAX_S). An error carries the usage of a failed call
the provider may have billed; generate() adds it to the task's usage. An adapter only turns (system prompt, user
input, JSON schema) into text plus usage.

Files written in the run folder (spec 4.1), when `run_dir` is given:
- `inputs/<task>.json`: the exact system prompt and the user input of every attempt (no secrets).
- `outputs/<task>-<attempt>.txt`: the raw model output of every attempt, kept when the run fails.
- `outputs/<task>-<attempt>.meta.json`: the model asked for, the model the answer named (`answered_model`, null
  when the method gives none) and the usage of that attempt.
"""

import datetime as dt
import json
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import jsonschema

from news_digest.config import API_TEXT_METHODS, PRICES_MAX_AGE_DAYS, TextConfig, no_model_message

MAX_ATTEMPTS = 2  # the first try and one retry with the error list
PROVIDER_RETRIES = 2  # extra calls after a retryable provider error, for the whole task
MAX_CALLS = MAX_ATTEMPTS + PROVIDER_RETRIES  # the most calls one task makes (worst case estimates count these)
RETRY_WAIT_S = (5.0, 15.0)  # wait before provider retry 1 and 2 when the answer gives no Retry-After
RETRY_WAIT_MAX_S = 60.0  # a longer Retry-After is cut to this
FREE_MODEL_HINT = "free models are rate limited upstream; try again later or pick a paid model"
MAX_ERRORS_SHOWN = 30  # errors sent back to the model on the retry
HINTED_ERROR_CHARS = (
    260  # an "unexpected key" error with the keys hint (with its path, under pipeline.digest.RETRY_ERROR_CHARS)
)
# The whole answer is one Markdown code block (```json ... ```). Models wrap JSON like this when nothing holds
# them to a schema (structured = "none", for example behind 9router), even when the prompt says "JSON only".
FENCED_ANSWER = re.compile(r"\A\s*```[A-Za-z]*[ \t]*\n(.*)\n[ \t]*```\s*\Z", re.DOTALL)

OnEvent = Callable[[dict], None]


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None  # None when the method does not report a cost
    web_searches: int = 0  # web searches the provider reports (source finder only)

    def __add__(self, other: "Usage") -> "Usage":
        cost = None if self.cost_usd is None or other.cost_usd is None else self.cost_usd + other.cost_usd
        return Usage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            cost,
            self.web_searches + other.web_searches,
        )

    def as_dict(self) -> dict[str, Any]:
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens, "cost_usd": self.cost_usd}


ZERO_USAGE = Usage(0, 0, 0.0)


def priced(usage: Usage, cfg: TextConfig) -> Usage:
    """An API usage with its cost: the cost the provider reported (OpenRouter), else one from [text.prices] when
    they belong to the model of this request, else None. Prices are never guessed. Anthropic cache tokens are
    counted as input tokens, so with caching this cost is approximate (cache writes cost more and cache reads less
    than input)."""
    prices = cfg.prices
    if usage.cost_usd is not None or prices is None or prices.model != cfg.model:
        return usage
    if usage.input_tokens == 0 and usage.output_tokens == 0:
        return usage  # no token counts in the answer: a cost of 0 would be wrong
    cost = (usage.input_tokens * prices.input + usage.output_tokens * prices.output) / 1_000_000
    return Usage(usage.input_tokens, usage.output_tokens, cost, usage.web_searches)


def unknown_cost_note(cfgs: list[TextConfig]) -> str | None:
    """Why an API run has no cost, for the job log: the first API task config whose cost cannot be computed."""
    for cfg in cfgs:
        if cfg.method not in API_TEXT_METHODS:
            continue
        if cfg.prices is None:
            return "cost unknown (no [text.prices])"
        if cfg.prices.model != cfg.model:
            return f"cost unknown ([text.prices] is for {cfg.prices.model}, not {cfg.model})"
    return None


def old_prices_warning(cfgs: list[TextConfig], today: dt.date) -> str | None:
    """A warning when [text.prices] used by an API task were checked over PRICES_MAX_AGE_DAYS ago."""
    for cfg in cfgs:
        p = cfg.prices
        if cfg.method in API_TEXT_METHODS and p is not None and p.model == cfg.model:
            age = (today - p.checked).days
            if age > PRICES_MAX_AGE_DAYS:
                return f"Text prices were checked {age} days ago ({p.checked}); check them again"
    return None


class TextGenError(Exception):
    """Base class of every text generation error.

    `usage` holds the tokens and cost already spent on the task when it failed (earlier attempts included), so
    a failed run still records them. generate() sets it; it is zero for errors raised before any call.
    """

    usage: Usage = ZERO_USAGE


class ConfigError(TextGenError):
    """The text method is not usable with this config (unknown method, bad base URL, missing key file)."""


class AuthError(TextGenError):
    """The provider refused the login or key (401, logged out)."""


class ProviderError(TextGenError):
    """The provider failed (429, 5xx, overloaded). `retryable` tells the caller if a later try may work.

    `status`: the HTTP status when the error is an HTTP answer. `retry_after_s`: the Retry-After of that answer in
    seconds, when it gave one."""

    def __init__(self, message: str, *, retryable: bool, status: int | None = None, retry_after_s: float | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status
        self.retry_after_s = retry_after_s


class Timeout(TextGenError):
    """The call took longer than `timeout_s`."""


class Cancelled(TextGenError):
    """The job was cancelled."""


class InvalidOutput(TextGenError):
    """The model output was still invalid after the retry. The raw outputs stay in `raw_paths`."""

    def __init__(
        self,
        task: str,
        errors: list[str],
        raw_paths: list[Path],
        usage: Usage | None = None,
        message: str | None = None,
    ):
        self.task = task
        self.usage = usage if usage is not None else ZERO_USAGE
        self.errors = list(errors)
        self.raw_paths = list(raw_paths)
        if message is None:
            shown = "; ".join(self.errors[:5]) + (f" (and {len(self.errors) - 5} more)" if len(self.errors) > 5 else "")
            message = f"{task}: invalid model output after {MAX_ATTEMPTS} attempts: {shown}"
        super().__init__(message)


class OutputCut(InvalidOutput):
    """The provider cut the answer at the output token limit and the answer is not valid. It is not retried:
    the retry has the same limit and a longer input, so it would very likely be cut again. Raising the limit is
    the owner's choice (it changes the worst case cost), so the app never raises it by itself."""

    def __init__(
        self, task: str, attempt: int, max_tokens: int, errors: list[str], raw_paths: list[Path], usage: Usage
    ):
        self.attempt = attempt
        self.max_tokens = max_tokens
        message = (
            f"{task}: the answer stopped at the output token limit (max_output_tokens = {max_tokens}) on attempt "
            f"{attempt} and is not valid, so it was not retried (the same limit would cut the retry too). Raise "
            f"max_output_tokens in [text] or [text.tasks.{task}]; a reasoning model also spends output tokens on "
            "its reasoning"
        )
        shown = "; ".join(errors[:2]) + (f" (and {len(errors) - 2} more)" if len(errors) > 2 else "")
        if shown:
            message += f". Errors: {shown}"
        super().__init__(task, errors, raw_paths, usage, message)


@dataclass(frozen=True)
class WebSearch:
    """The provider's web search tool, the one tool a model may get (the source finder, spec section 10).

    `max_uses`: searches per call (claude_cli: extra turns; anthropic_compat: `max_uses`). `max_results`: results
    per search (OpenRouter). Never file access, fetch or code execution."""

    max_uses: int
    max_results: int


@dataclass(frozen=True)
class AdapterRequest:
    """What an adapter sends to the model. The adapter must not add tools, files or settings. The one exception
    is `web_search`: when it is set, the adapter adds its provider's web search tool, and nothing else."""

    task: str
    system: str
    user: str
    schema: dict
    cfg: TextConfig
    attempt: int
    web_search: WebSearch | None = None


@dataclass(frozen=True)
class AdapterResponse:
    """`model`: the model id the answer names (the `model` field of an API answer), or None. A router such as
    9router or OpenRouter may answer with another model than the one asked for (a combo fallback).
    `cut`: True when the provider says the answer stopped at the output token limit (finish_reason `length`,
    stop_reason `max_tokens`)."""

    text: str
    usage: Usage = field(default_factory=Usage)
    model: str | None = None
    cut: bool = False


class Adapter(Protocol):
    def complete(self, request: AdapterRequest, on_event: OnEvent, cancel: threading.Event) -> AdapterResponse: ...


@dataclass(frozen=True)
class Task:
    """One text task: a prompt, a JSON schema and the app rules on top of the schema.

    `system(inputs)` returns the system prompt, `user(inputs)` the user input, and `check(data, inputs)` the
    list of rule errors (empty when the data is valid). The schema uses only the subset every provider accepts.
    `web_search`: only a task marked True may be called with web search (the source finder).
    `retry_warnings(previous, data, inputs)`: when an answer passes on the retry, the warnings to log about what
    it changed from the rejected answer (`previous`, the parsed data of that answer), for example a part it left
    out. None: no such check.
    """

    name: str
    schema: dict
    system: Callable[[dict], str]
    user: Callable[[dict], str]
    check: Callable[[Any, dict], list[str]]
    web_search: bool = False
    retry_warnings: Callable[[Any, Any, dict], list[str]] | None = None


@dataclass(frozen=True)
class TextResult:
    data: Any
    usage: Usage
    attempts: int
    raw_path: Path | None  # raw output of the attempt that passed
    raw_paths: tuple[Path, ...] = ()
    answered_models: tuple[str, ...] = ()  # the models the answers named, in order, without repeats
    warnings: tuple[str, ...] = ()  # from Task.retry_warnings, already sent as `warning` events


def generate(
    task: str | Task,
    inputs: dict,
    cfg: TextConfig,
    on_event: OnEvent,
    cancel: threading.Event,
    *,
    adapter: Adapter | None = None,
    run_dir: Path | None = None,
    web_search: WebSearch | None = None,
) -> TextResult:
    """Run one task: prompt, call, parse, validate, and one retry with the error list.

    A retryable ProviderError is retried with the same input, at most PROVIDER_RETRIES times for the task, after
    a wait (see retry_wait_s) that `cancel` stops at once. Each retry is a `warning` event in the job log.
    `web_search` gives the model its provider's web search tool; only a task marked `web_search=True` may get it
    (a ValueError otherwise). Raises InvalidOutput after the retry, OutputCut (an InvalidOutput) at once when an
    invalid answer was cut at the output token limit, Cancelled when `cancel` is set, and passes
    the other adapter errors (ConfigError, AuthError, a ProviderError that is not retryable or has no retry left,
    Timeout, Cancelled) on. A config with no
    model (an API method without a `model` line) is a ConfigError before any call.
    """
    spec = task if isinstance(task, Task) else get_task(task)
    if web_search is not None and not spec.web_search:
        raise ValueError(f"task {spec.name} may not use web search")
    if cfg.model is None:
        raise ConfigError(no_model_message(f"the {spec.name} task", cfg.method))
    if adapter is None:
        adapter = adapter_for(cfg)
    system = spec.system(inputs)
    first_user = spec.user(inputs)
    users: list[str] = []
    raw_paths: list[Path] = []
    usage = ZERO_USAGE
    errors: list[str] = []
    answered: list[str] = []
    previous: Any = None  # the parsed data of the rejected answer, for Task.retry_warnings
    retries = 0
    try:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if cancel.is_set():
                raise Cancelled(f"{spec.name}: cancelled")
            user = first_user if attempt == 1 else retry_input(first_user, errors)
            users.append(user)
            if run_dir is not None:
                _write_inputs(run_dir, spec.name, cfg, system, users)
            on_event({"type": "detail", "task": spec.name, "detail": f"calling the model (attempt {attempt})"})
            request = AdapterRequest(spec.name, system, user, spec.schema, cfg, attempt, web_search)
            while True:
                try:
                    response = adapter.complete(request, on_event, cancel)
                    break
                except ProviderError as e:
                    if not e.retryable or retries >= PROVIDER_RETRIES:
                        raise _with_hint(e, cfg) from None
                    usage = usage + e.usage
                    e.usage = ZERO_USAGE  # counted now, so the except below does not count it again
                    retries += 1
                    wait = retry_wait_s(e, retries)
                    on_event(
                        {
                            "type": "warning",
                            "task": spec.name,
                            "message": f"{e}; retrying in {wait:g} s (retry {retries} of {PROVIDER_RETRIES})",
                        }
                    )
                    if _wait_before_retry(cancel, wait):
                        raise Cancelled(f"{spec.name}: cancelled") from None
            usage = usage + response.usage
            if response.model and response.model not in answered:
                answered.append(response.model)
            raw_path = None
            if run_dir is not None:
                raw_path = _write_output(run_dir, spec.name, attempt, response.text)
                _write_meta(run_dir, spec.name, attempt, cfg, response)
            if raw_path is not None:
                raw_paths.append(raw_path)
            on_event({"type": "stage", "stage": "validate", "task": spec.name, "attempt": attempt})
            data, errors = parse_answer(response.text)
            if not errors:
                if cfg.structured == "none":
                    filled = fill_nullable(spec.schema, data)
                    if filled:
                        on_event({"type": "detail", "task": spec.name, "detail": _filled_detail(attempt, filled)})
                errors = check_data(spec, data, inputs)
            if not errors:
                warnings = _retry_warnings(spec, previous, data, inputs) if attempt > 1 else []
                for w in warnings:
                    on_event({"type": "warning", "task": spec.name, "message": w})
                return TextResult(data, usage, attempt, raw_path, tuple(raw_paths), tuple(answered), tuple(warnings))
            on_event(
                {
                    "type": "warning",
                    "task": spec.name,
                    "message": f"{spec.name}: attempt {attempt} gave invalid output ({len(errors)} errors)",
                    "errors": errors[:MAX_ERRORS_SHOWN],
                }
            )
            if response.cut:
                raise OutputCut(spec.name, attempt, cfg.max_output_tokens, errors, raw_paths, usage)
            previous = data
        raise InvalidOutput(spec.name, errors, raw_paths, usage)
    except TextGenError as e:
        if not isinstance(e, InvalidOutput):  # InvalidOutput already carries the usage of both attempts
            # Keep what the earlier attempts spent, plus any usage the adapter put on its error.
            e.usage = usage + e.usage
        raise


def retry_wait_s(error: ProviderError, retry: int) -> float:
    """Seconds to wait before provider retry number `retry` (1-based): the Retry-After of the error when given,
    else RETRY_WAIT_S, never more than RETRY_WAIT_MAX_S."""
    default = RETRY_WAIT_S[min(retry, len(RETRY_WAIT_S)) - 1]
    wait = error.retry_after_s if error.retry_after_s is not None else default
    return max(0.0, min(wait, RETRY_WAIT_MAX_S))


def _wait_before_retry(cancel: threading.Event, seconds: float) -> bool:
    """Wait `seconds`; True when the job was cancelled during the wait (tests replace this function)."""
    return cancel.wait(seconds)


def _with_hint(error: ProviderError, cfg: TextConfig) -> ProviderError:
    """The final error, with a hint added for a rate limit (HTTP 429) on a free model (an id ending in ":free")."""
    if error.status != 429 or not (cfg.model or "").endswith(":free"):
        return error
    hinted = ProviderError(
        f"{error} ({FREE_MODEL_HINT})",
        retryable=error.retryable,
        status=error.status,
        retry_after_s=error.retry_after_s,
    )
    hinted.usage = error.usage
    return hinted


def parse_and_check(spec: Task, text: str, inputs: dict) -> tuple[Any, list[str]]:
    """Parse the JSON text, check the schema, then the app rules. Returns (data, errors).

    An answer that is only one Markdown code block is read without the fence; the JSON inside gets the same checks.
    """
    data, errors = parse_answer(text)
    if errors:
        return data, errors
    return data, check_data(spec, data, inputs)


def parse_answer(text: str) -> tuple[Any, list[str]]:
    """Parse the JSON text of an answer (one Markdown code block is read without the fence). Returns (data, errors)."""
    fenced = FENCED_ANSWER.match(text) if isinstance(text, str) else None
    try:
        return json.loads(fenced.group(1) if fenced else text), []
    except (ValueError, TypeError) as e:
        return None, [f"output is not valid JSON ({e})"]


def check_data(spec: Task, data: Any, inputs: dict) -> list[str]:
    """The schema errors of parsed data, then (when there are none) the app rules of the task."""
    errors = schema_errors(spec.schema, data)
    if errors:
        return errors
    return spec.check(data, inputs)


def fill_nullable(schema: dict, data: Any, path: tuple = ()) -> list[str]:
    """Set to null every required key that `data` leaves out and whose schema allows null, in place. Returns the
    paths of the keys it filled, like `sections[5].items[0].slug`.

    Used only with `structured = "none"`, where nothing holds the model to the schema: a small model often leaves
    out a key whose value would be null anyway, and a retry for that can make it break other parts. A key whose
    schema does not allow null is never filled, so it stays an error.
    """
    filled: list[str] = []
    if isinstance(data, dict):
        props = schema.get("properties")
        props = props if isinstance(props, dict) else {}
        for key in schema.get("required", []):
            if key not in data and isinstance(props.get(key), dict) and _allows_null(props[key]):
                data[key] = None
                filled.append(json_path((*path, key)))
        for key, value in data.items():
            if isinstance(props.get(key), dict):
                filled += fill_nullable(props[key], value, (*path, key))
    elif isinstance(data, list) and isinstance(schema.get("items"), dict):
        for i, value in enumerate(data):
            filled += fill_nullable(schema["items"], value, (*path, i))
    for branch in schema.get("anyOf", []):
        # Fill only through a branch of the same JSON type as the data (an object inside "object or null").
        if isinstance(branch, dict) and _same_kind(branch, data):
            filled += fill_nullable(branch, data, path)
    return filled


def _allows_null(schema: dict) -> bool:
    return jsonschema.Draft202012Validator(schema).is_valid(None)


def _same_kind(schema: dict, data: Any) -> bool:
    kind = schema.get("type")
    return (kind == "object" and isinstance(data, dict)) or (kind == "array" and isinstance(data, list))


def _filled_detail(attempt: int, filled: list[str]) -> str:
    shown = ", ".join(filled[:10]) + (f" and {len(filled) - 10} more" if len(filled) > 10 else "")
    return f"attempt {attempt}: filled {len(filled)} missing keys that allow null with null ({shown})"


def _retry_warnings(spec: Task, previous: Any, data: Any, inputs: dict) -> list[str]:
    if spec.retry_warnings is None or previous is None:
        return []
    return spec.retry_warnings(previous, data, inputs)


def schema_errors(schema: dict, data: Any) -> list[str]:
    """Readable JSON schema errors, like `for_you[0].slug: 'X' is not of type 'string'`.

    An "unexpected key" error also names the keys that object needs, so on the retry the model removes the key
    only there and does not drop the same key from other objects that require it."""
    validator = jsonschema.Draft202012Validator(schema)
    found = sorted(validator.iter_errors(data), key=lambda e: [str(p) for p in e.absolute_path])
    return [f"{json_path(e.absolute_path)}: {_error_text(e)}" for e in found]


def _error_text(error: jsonschema.ValidationError) -> str:
    """The message of a schema error. For an unexpected key, it adds the keys the object needs (cut to
    HINTED_ERROR_CHARS in all, so a retry error line stays short)."""
    required = error.schema.get("required") if isinstance(error.schema, dict) else None
    if error.validator != "additionalProperties" or not isinstance(required, list) or not required:
        return _short(error.message)
    keys = ", ".join(map(str, required))
    hint = f"; remove it only from this object (it needs the keys {keys}) and keep the keys other objects need"
    return _short(error.message + hint, HINTED_ERROR_CHARS)


def json_path(parts) -> str:
    out = ""
    for p in parts:
        out += f"[{p}]" if isinstance(p, int) else (f".{p}" if out else str(p))
    return out or "(top level)"


def retry_input(first_user: str, errors: list[str]) -> str:
    shown = errors[:MAX_ERRORS_SHOWN]
    more = len(errors) - len(shown)
    lines = "\n".join(f"- {e}" for e in shown)
    if more > 0:
        lines += f"\n- and {more} more errors of the same kinds"
    return (
        f"{first_user}\n\n<previous_answer_errors>\nYour previous answer was rejected by the app because of these "
        f"errors:\n{lines}\nWrite the whole answer again with these errors fixed. Follow every rule above.\n"
        "</previous_answer_errors>\n"
    )


def _short(message: str, limit: int = 200) -> str:
    return message if len(message) <= limit else message[: limit - 3] + "..."


def _write_inputs(run_dir: Path, task: str, cfg: TextConfig, system: str, users: list[str]) -> None:
    folder = run_dir / "inputs"
    folder.mkdir(parents=True, exist_ok=True)
    body = {"task": task, "method": cfg.method, "model": cfg.model, "system": system, "user_inputs": users}
    (folder / f"{task}.json").write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_output(run_dir: Path, task: str, attempt: int, text: str) -> Path:
    folder = run_dir / "outputs"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{task}-{attempt}.txt"
    path.write_text(text, encoding="utf-8")
    return path


def _write_meta(run_dir: Path, task: str, attempt: int, cfg: TextConfig, response: AdapterResponse) -> None:
    """`outputs/<task>-<attempt>.meta.json`: the model asked for, the model the answer named and the usage."""
    u = response.usage
    body = {
        "task": task,
        "attempt": attempt,
        "method": cfg.method,
        "requested_model": cfg.model,
        "answered_model": response.model,
        "input_tokens": u.input_tokens,
        "output_tokens": u.output_tokens,
        "cost_usd": u.cost_usd,
    }
    path = run_dir / "outputs" / f"{task}-{attempt}.meta.json"
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def get_task(name: str) -> Task:
    from news_digest.textgen.tasks import TASKS

    try:
        return TASKS[name]
    except KeyError:
        raise ValueError(f"unknown text task: {name}") from None


def adapter_for(cfg: TextConfig) -> Adapter:
    """The adapter of `cfg.method`."""
    if cfg.method == "claude_cli":
        from news_digest.textgen.claude_cli import ClaudeCli

        return ClaudeCli()
    if cfg.method == "openai_compat":
        from news_digest.textgen.openai_compat import OpenAICompat

        return OpenAICompat()
    if cfg.method == "anthropic_compat":
        from news_digest.textgen.anthropic_compat import AnthropicCompat

        return AnthropicCompat()
    raise ConfigError(f"text method {cfg.method!r} is not available in this version yet")


__all__ = [
    "MAX_ATTEMPTS",
    "MAX_CALLS",
    "PROVIDER_RETRIES",
    "Adapter",
    "AdapterRequest",
    "AdapterResponse",
    "AuthError",
    "Cancelled",
    "ConfigError",
    "InvalidOutput",
    "OutputCut",
    "ProviderError",
    "Task",
    "TextGenError",
    "TextResult",
    "Timeout",
    "Usage",
    "WebSearch",
    "adapter_for",
    "check_data",
    "fill_nullable",
    "generate",
    "get_task",
    "parse_and_check",
    "parse_answer",
    "schema_errors",
]
