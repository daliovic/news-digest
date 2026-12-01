"""The text generation interface: generate(), TextResult and errors (architecture 3.5).

`generate()` is shared by every text method. It builds the prompt of a task, calls the adapter, parses and
validates the JSON answer, and retries once with the list of errors. An adapter only turns (system prompt,
user input, JSON schema) into text plus usage.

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
MAX_ERRORS_SHOWN = 30  # errors sent back to the model on the retry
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
    """The provider failed (429, 5xx, overloaded). `retryable` tells the caller if a later try may work."""

    def __init__(self, message: str, *, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


class Timeout(TextGenError):
    """The call took longer than `timeout_s`."""


class Cancelled(TextGenError):
    """The job was cancelled."""


class InvalidOutput(TextGenError):
    """The model output was still invalid after the retry. The raw outputs stay in `raw_paths`."""

    def __init__(self, task: str, errors: list[str], raw_paths: list[Path], usage: Usage | None = None):
        self.task = task
        self.usage = usage if usage is not None else ZERO_USAGE
        self.errors = list(errors)
        self.raw_paths = list(raw_paths)
        shown = "; ".join(self.errors[:5]) + (f" (and {len(self.errors) - 5} more)" if len(self.errors) > 5 else "")
        super().__init__(f"{task}: invalid model output after {MAX_ATTEMPTS} attempts: {shown}")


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
    9router or OpenRouter may answer with another model than the one asked for (a combo fallback)."""

    text: str
    usage: Usage = field(default_factory=Usage)
    model: str | None = None


class Adapter(Protocol):
    def complete(self, request: AdapterRequest, on_event: OnEvent, cancel: threading.Event) -> AdapterResponse: ...


@dataclass(frozen=True)
class Task:
    """One text task: a prompt, a JSON schema and the app rules on top of the schema.

    `system(inputs)` returns the system prompt, `user(inputs)` the user input, and `check(data, inputs)` the
    list of rule errors (empty when the data is valid). The schema uses only the subset every provider accepts.
    `web_search`: only a task marked True may be called with web search (the source finder).
    """

    name: str
    schema: dict
    system: Callable[[dict], str]
    user: Callable[[dict], str]
    check: Callable[[Any, dict], list[str]]
    web_search: bool = False


@dataclass(frozen=True)
class TextResult:
    data: Any
    usage: Usage
    attempts: int
    raw_path: Path | None  # raw output of the attempt that passed
    raw_paths: tuple[Path, ...] = ()
    answered_models: tuple[str, ...] = ()  # the models the answers named, in order, without repeats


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

    `web_search` gives the model its provider's web search tool; only a task marked `web_search=True` may get it
    (a ValueError otherwise). Raises InvalidOutput after the retry, Cancelled when `cancel` is set, and passes
    adapter errors (ConfigError, AuthError, ProviderError, Timeout, Cancelled) on without a retry. A config with no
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
            response = adapter.complete(request, on_event, cancel)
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
            data, errors = parse_and_check(spec, response.text, inputs)
            if not errors:
                return TextResult(data, usage, attempt, raw_path, tuple(raw_paths), tuple(answered))
            on_event(
                {
                    "type": "warning",
                    "task": spec.name,
                    "message": f"{spec.name}: attempt {attempt} gave invalid output ({len(errors)} errors)",
                    "errors": errors[:MAX_ERRORS_SHOWN],
                }
            )
        raise InvalidOutput(spec.name, errors, raw_paths, usage)
    except TextGenError as e:
        if not isinstance(e, InvalidOutput):  # InvalidOutput already carries the usage of both attempts
            # Keep what the earlier attempts spent, plus any usage the adapter put on its error.
            e.usage = usage + e.usage
        raise


def parse_and_check(spec: Task, text: str, inputs: dict) -> tuple[Any, list[str]]:
    """Parse the JSON text, check the schema, then the app rules. Returns (data, errors).

    An answer that is only one Markdown code block is read without the fence; the JSON inside gets the same checks.
    """
    fenced = FENCED_ANSWER.match(text) if isinstance(text, str) else None
    try:
        data = json.loads(fenced.group(1) if fenced else text)
    except (ValueError, TypeError) as e:
        return None, [f"output is not valid JSON ({e})"]
    errors = schema_errors(spec.schema, data)
    if errors:
        return data, errors
    return data, spec.check(data, inputs)


def schema_errors(schema: dict, data: Any) -> list[str]:
    """Readable JSON schema errors, like `for_you[0].slug: 'X' is not of type 'string'`."""
    validator = jsonschema.Draft202012Validator(schema)
    found = sorted(validator.iter_errors(data), key=lambda e: [str(p) for p in e.absolute_path])
    return [f"{json_path(e.absolute_path)}: {_short(e.message)}" for e in found]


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
    "Adapter",
    "AdapterRequest",
    "AdapterResponse",
    "AuthError",
    "Cancelled",
    "ConfigError",
    "InvalidOutput",
    "ProviderError",
    "Task",
    "TextGenError",
    "TextResult",
    "Timeout",
    "Usage",
    "WebSearch",
    "adapter_for",
    "generate",
    "get_task",
    "parse_and_check",
    "schema_errors",
]
