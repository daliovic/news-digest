"""Settings: the preferences form, the profile and sources editors, and the provider "Test" checks.

Profile and sources are files in the data folder (spec 4.5). They are saved only when they pass the checks:
sources go through `parse_sources` of `pipeline/fetch.py` (the same rules as a run), and the profile must be
non-empty UTF-8 text. A profile that does not name every area of `[digest] areas` (by its id in backticks or its
title) is saved with a warning: the same rule as `doctor`, from `news_digest/profile.py`.

The "Test" checks never call a model and never use quota (architecture 3.5): `claude auth status` for
`claude_cli`, `check_connection()` of the API adapters, and `tts.connection.check_connection()` (one GET).
"""

import datetime as dt
import json
import os
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from news_digest.config import API_TEXT_METHODS, Config, TextConfig
from news_digest.pipeline import reddit
from news_digest.pipeline.collect import source_outcomes
from news_digest.pipeline.fetch import SourcesError, parse_sources
from news_digest.profile import missing_areas
from news_digest.radio import music as music_lib
from news_digest.store.prefs import MAX_MUTED, SCHEDULE_TIME, Prefs, clean_entry
from news_digest.store.source_failures import Failing
from news_digest.textgen.base import MAX_ATTEMPTS, MAX_CALLS

MAX_PROFILE_CHARS = 100_000
MAX_SOURCES_CHARS = 1_000_000


@dataclass(frozen=True)
class FormResult:
    """A checked form: `errors` stop the save; `notes` are shown after a save (warnings or a summary)."""

    errors: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


# --- preferences -------------------------------------------------------------------------------------------


def parse_prefs(
    form: Mapping[str, list[str]], cfg: Config, windows: tuple[str, ...], current: Prefs
) -> tuple[Prefs | None, list[str]]:
    """The General preferences from the form fields, or None and the errors. The muted lists are not in this form
    (`parse_mutes`): they are kept from `current`. The daily run time is checked only when the daily run is on;
    with it off, a missing or bad time keeps the saved one."""
    errors = []
    window = _one(form, "window")
    if window not in windows:
        errors.append("Time window: choose one of the listed windows")
    enabled = _one(form, "schedule_enabled") == "on"
    time = (_one(form, "schedule_time") or "").strip()
    if not SCHEDULE_TIME.match(time):
        if enabled:
            errors.append("Daily run: the time must be HH:MM (24 hours)")
        time = current.schedule_time
    music = _one(form, "music")
    if not music_lib.is_choice(cfg, music):
        errors.append("Music: choose one of the listed tracks")
    if errors:
        return None, errors
    prefs = Prefs(
        window=window or cfg.digest.window,
        schedule_enabled=enabled,
        schedule_time=time,
        radio_auto=_one(form, "radio_auto") == "on",
        music=music or cfg.radio.music,
        muted_sources=current.muted_sources,
        muted_topics=current.muted_topics,
    )
    return prefs, []


def parse_mutes(form: Mapping[str, list[str]]) -> tuple[tuple[str, ...], tuple[str, ...], list[str]]:
    """The muted sources and topics of the Feedback form (one per line, cleaned, no repeats), and the errors."""
    errors = []
    lists = {}
    for field, title in (("muted_sources", "Muted sources"), ("muted_topics", "Muted topics")):
        values, bad = _lines(_one(form, field) or "")
        if bad:
            errors.append(f"{title}: line {bad} is longer than 120 characters")
        if len(values) > MAX_MUTED:
            errors.append(f"{title}: at most {MAX_MUTED} entries")
        lists[field] = tuple(values)
    return lists["muted_sources"], lists["muted_topics"], errors


def _lines(text: str) -> tuple[list[str], int | None]:
    """One entry per line, cleaned, without repeats (case-insensitive). Also the first line that is too long."""
    out, seen, bad = [], set(), None
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        value = clean_entry(line)
        if value is None:
            bad = bad or n
            continue
        if value.lower() not in seen:
            seen.add(value.lower())
            out.append(value)
    return out, bad


def _one(form: Mapping[str, list[str]], name: str) -> str | None:
    values = form.get(name) or []
    return values[0] if len(values) == 1 else None


# --- profile and sources -----------------------------------------------------------------------------------


def check_profile(text: str, cfg: Config) -> FormResult:
    if not text.strip():
        return FormResult(errors=("The profile is empty",))
    if len(text) > MAX_PROFILE_CHARS:
        return FormResult(errors=(f"The profile is longer than {MAX_PROFILE_CHARS:,} characters",))
    return FormResult(notes=(area_note(text, cfg),))


def area_note(text: str, cfg: Config) -> str:
    """One line on whether the profile names every area of `[digest] areas` (a warning, never an error). The same
    rule as `news-digest doctor` (`profile.missing_areas`)."""
    missing = missing_areas(text, cfg.digest.areas)
    if not missing:
        return f"All {len(cfg.digest.areas)} areas of the config are named in the profile"
    return (
        "Areas of the config not named in the profile: "
        + ", ".join(missing)
        + " (write each area's id in backticks, like `money`, or its title)"
    )


def check_sources(text: str) -> FormResult:
    """Valid JSON that passes `parse_sources`, the rules a run uses."""
    if len(text) > MAX_SOURCES_CHARS:
        return FormResult(errors=(f"sources.json is longer than {MAX_SOURCES_CHARS:,} characters",))
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        return FormResult(errors=(f"sources.json: invalid JSON at line {e.lineno}, column {e.colno}: {e.msg}",))
    try:
        sources = parse_sources(data, "sources.json")
    except SourcesError as e:
        return FormResult(errors=tuple(e.errors))
    return FormResult(notes=(sources_summary(sources),))


def reddit_note(text: str | None, cfg: Config) -> str | None:
    """The quiet "Reddit is not set up" note for the sources card (W2), or None. A sources file that does not
    pass the checks gives no note: its errors are shown instead."""
    if not text or cfg.reddit is not None:
        return None
    try:
        return reddit.not_set_up_note(parse_sources(json.loads(text), "sources.json"), cfg.reddit)
    except (json.JSONDecodeError, SourcesError):
        return None


def failing_sources(failing: list[Failing], text: str | None, muted: set[str]) -> list[Failing]:
    """The sources that keep failing (store.source_failures) and are still fetched: in sources.json and not
    muted. A source removed or muted since keeps its row in the table but is not shown. A sources file that does
    not pass the checks shows none (its errors are shown instead)."""
    if not failing or not text:
        return []
    try:
        sources = parse_sources(json.loads(text), "sources.json")
    except (json.JSONDecodeError, SourcesError):
        return []
    fetched = {s.name for s in sources.sources if s.name.lower() not in muted}
    return [f for f in failing if f.source in fetched]


def source_sections(text: str | None) -> dict[str, str]:
    """The sections of sources.json (id to title) for the Accept select, or none when it does not pass the checks."""
    if not text:
        return {}
    try:
        return dict(parse_sources(json.loads(text), "sources.json").sections)
    except (json.JSONDecodeError, SourcesError):
        return {}


SOURCE_TYPE_LABELS = {"rss": "RSS", "hn": "Hacker News", "lobsters": "Lobsters", "reddit": "Reddit"}


@dataclass(frozen=True)
class SourceRow:
    """One row of the Sources list. `state`: "muted", "failed" (`streak` failed runs in a row, the last `error`
    in run `error_run`), "ok" (`items` items in the last run), "not_read" (in the last run but not read, like a
    subreddit while Reddit is not set up) or "new" (not in the last run, or no run yet)."""

    name: str
    type_label: str
    state: str
    items: int = 0
    streak: int = 0
    error: str = ""
    error_run: str = ""

    @property
    def muted(self) -> bool:
        return self.state == "muted"


@dataclass(frozen=True)
class SourceSection:
    id: str
    title: str
    rows: tuple[SourceRow, ...]


def source_list(
    text: str | None, muted: set[str], failures: list[Failing], last_raw: tuple[str, Mapping] | None
) -> tuple[SourceSection, ...] | None:
    """The sources of sources.json grouped by section, in file order, each with its status (Settings > Sources).
    None when the file is missing or does not pass the checks (its errors are shown instead).

    `muted`: the muted names, lowercased. `failures`: every row of `source_failures` (any streak), the record
    of failed runs in a row. `last_raw`: (run id, raw.json) of the newest run that has one, for the item count
    and the outcome of sources with no failure row. A source with a failure row shows that row: a newer raw.json
    without it can only be a cancelled fetch, which says nothing about the source."""
    if not text:
        return None
    try:
        sources = parse_sources(json.loads(text), "sources.json")
    except (json.JSONDecodeError, SourcesError):
        return None
    failed = {f.source: f for f in failures}
    run_id, raw = last_raw if last_raw is not None else ("", {})
    outcomes = source_outcomes(raw)
    counts = raw.get("counts") if isinstance(raw.get("counts"), dict) else {}
    not_read = set(raw.get("not_read") or []) if isinstance(raw.get("not_read"), list) else set()

    def row(s: Any) -> SourceRow:
        label = SOURCE_TYPE_LABELS.get(s.type, s.type)
        if s.name.lower() in muted:
            return SourceRow(s.name, label, "muted")
        if s.name in failed:
            f = failed[s.name]
            return SourceRow(s.name, label, "failed", streak=f.streak, error=f.last_error, error_run=f.last_run)
        if s.name in outcomes:
            error = outcomes[s.name]
            if error is not None:
                return SourceRow(s.name, label, "failed", streak=1, error=error, error_run=run_id)
            items = counts.get(s.name)
            return SourceRow(s.name, label, "ok", items=items if isinstance(items, int) else 0)
        if s.name in not_read:
            return SourceRow(s.name, label, "not_read")
        return SourceRow(s.name, label, "new")

    return tuple(
        SourceSection(sid, title, tuple(row(s) for s in sources.sources if s.section == sid))
        for sid, title in sources.sections.items()
        if any(s.section == sid for s in sources.sources)
    )


def source_names(text: str | None) -> set[str] | None:
    """The source names of sources.json, or None when it is missing or does not pass the checks."""
    if not text:
        return None
    try:
        return {s.name for s in parse_sources(json.loads(text), "sources.json").sources}
    except (json.JSONDecodeError, SourcesError):
        return None


def sources_summary(sources: Any) -> str:
    reddit = sum(1 for s in sources.sources if s.type == "reddit")
    feeds = len(sources.sources) - reddit
    parts = [f"{feeds} feed" + ("" if feeds == 1 else "s")]
    if reddit:
        parts.append(f"{reddit} subreddit" + ("" if reddit == 1 else "s"))
    return "Valid JSON, " + ", ".join(parts)


def write_text(path: Path, text: str) -> None:
    """Replace a file at once (a temp file in the same folder, then rename), so a reader never sees half of it."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# --- provider "Test" checks --------------------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderResult:
    ok: bool
    message: str


class ProviderChecks:
    """The "Test" buttons. Each check can be replaced (tests pass fakes); none calls a model or uses quota."""

    def __init__(
        self,
        cfg: Config,
        *,
        claude: Any = None,
        text_transport: Any = None,
        tts_http: Any = None,
        environ: Mapping[str, str] | None = None,
    ):
        self.cfg = cfg
        self.claude = claude
        self.text_transport = text_transport
        self.tts_http = tts_http
        self.environ = environ

    def with_config(self, cfg: Config) -> "ProviderChecks":
        """The same checks (and test fakes) on another config: the values of a form, for "Test before save"."""
        return ProviderChecks(
            cfg, claude=self.claude, text_transport=self.text_transport, tts_http=self.tts_http, environ=self.environ
        )

    def run(self, kind: str) -> ProviderResult:
        """`kind`: text, tts, tts_fallback or source_finder (the free text check, on `[source_finder]`)."""
        checks: dict[str, Callable[[], ProviderResult]] = {
            "text": self.text,
            "tts": self.tts,
            "tts_fallback": self.tts_fallback,
            "source_finder": lambda: self.text_check(self.cfg.source_finder.text),
            "search": self.search,
        }
        return checks[kind]()

    def search(self) -> ProviderResult:
        """The free check of `[search]` (spec section 11): no search, no model call. OpenRouter checks the key with
        `GET /key`, Anthropic with `GET /v1/models` (the text checks); Exa has no free check, so only the key is
        read."""
        from news_digest.textgen.base import TextGenError
        from news_digest.textgen.http_api import load_key

        s = self.cfg.search
        if not s.enabled:
            return ProviderResult(True, "Web search is off")
        if s.backend == "exa":
            try:
                key = load_key(s, self.environ)
            except TextGenError as e:
                return ProviderResult(False, str(e) or type(e).__name__)
            if not key:
                return ProviderResult(False, "Exa needs an API key")
            return ProviderResult(True, "Exa key found (not checked: Exa has no free check; the first run shows it)")
        method = "openai_compat" if s.backend == "openrouter" else "anthropic_compat"
        text = TextConfig(
            method=method,
            model=s.model,
            models=(s.model,) if s.model else (),
            base_url=s.url,
            api_key_file=s.api_key_file,
            api_key_env=s.api_key_env,
            api_key_name=s.api_key_name,
            api_key_saved=s.api_key_saved,
            api_key_typed=s.api_key_typed,
            timeout_s=s.timeout_s,
        )
        return self.text_check(text)

    def text(self) -> ProviderResult:
        return self.text_check(self.cfg.text)

    def text_check(self, cfg: Any) -> ProviderResult:
        """The free check of one text config (a `TextConfig`): no model call, no search, no quota."""
        from news_digest.textgen.base import TextGenError

        try:
            if cfg.method == "claude_cli":
                from news_digest.textgen.claude_cli import ClaudeCli

                status = (self.claude or ClaudeCli()).auth_status()
                plan = f", {status.subscription_type} plan" if status.ok and status.subscription_type else ""
                return ProviderResult(status.ok, status.detail + plan)
            if cfg.method == "openai_compat":
                from news_digest.textgen.openai_compat import check_connection
            elif cfg.method == "anthropic_compat":
                from news_digest.textgen.anthropic_compat import check_connection
            else:
                return ProviderResult(False, f"No test for text method {cfg.method} in this version")
            result = check_connection(cfg, self.text_transport, self.environ)
            return ProviderResult(True, result.message)
        except TextGenError as e:
            return ProviderResult(False, str(e) or type(e).__name__)

    def tts(self) -> ProviderResult:
        return self._tts(self.cfg.tts, "tts")

    def tts_fallback(self) -> ProviderResult:
        """The same free check, for the saved [tts.fallback]."""
        if self.cfg.tts.fallback is None:
            return ProviderResult(False, "No TTS fallback in the saved config ([tts.fallback])")
        return self._tts(self.cfg.tts.fallback, "tts.fallback")

    def _tts(self, cfg: Any, table: str) -> ProviderResult:
        from news_digest.tts.base import TtsError
        from news_digest.tts.connection import check_connection

        try:
            result = check_connection(cfg, self.tts_http, self.environ, table)
        except TtsError as e:
            return ProviderResult(False, str(e) or type(e).__name__)
        return ProviderResult(True, result.message)


def worst_case(cfg: Config) -> str | None:
    """API methods have no spend cap: the most one run can cost (architecture 3.5, F21). None for CLI methods.

    A run has the text tasks rank, extract (with `[digest] extract_facts`) and search_plan (with a `[search]`
    backend and a news search budget). The web searches themselves are not in this line: the run page and `doctor` show
    their worst case (`search.estimate`). The usual worst case is MAX_ATTEMPTS calls per task call (one retry for
    invalid output), each up to the task's `max_input_tokens` plus `max_output_tokens`. The bound after it adds the
    retries of a provider error (HTTP 429, 5xx): MAX_CALLS per task. Those failed calls are usually not billed, but
    one that fails after the provider did the work (a connection reset while reading the answer) may be, so the
    bound counts them in full. With prices for the model of each task (prices belong to the model of the table that
    sets them) the line is money; without, tokens and a hint to set prices. The form has prices for the Writing
    model only: a step with its own model gets its prices in the config file (`[text.tasks.<task>.prices]`), and
    the hint names that table.
    """
    if cfg.text.method not in API_TEXT_METHODS:
        return None
    news_searches = min(cfg.search.news_searches, cfg.search.max_searches) if cfg.search.enabled else 0
    tasks = {"search_plan": int(news_searches > 0), "rank": 1,
             "extract": int(cfg.digest.extract_facts)}  # fmt: skip
    tasks = {task: n for task, n in tasks.items() if n}
    tokens, cost, hints, task_calls = 0, 0.0, [], 0
    for task, calls_of_task in tasks.items():
        t = cfg.text_for(task)
        task_calls += calls_of_task
        tokens += calls_of_task * MAX_ATTEMPTS * (t.max_input_tokens + t.max_output_tokens)
        if t.prices is not None and t.prices.model == t.model:
            per_call = (t.max_input_tokens * t.prices.input + t.max_output_tokens * t.prices.output) / 1e6
            cost += calls_of_task * MAX_ATTEMPTS * per_call
        elif t.model == cfg.text.model:
            hints.append("set prices")
        else:
            hints.append(f"set [text.tasks.{task}.prices] in the config file")
    calls, bound_calls = task_calls * MAX_ATTEMPTS, task_calls * MAX_CALLS
    retries = "if the provider fails and the retries run"
    if not hints:
        bound = cost * MAX_CALLS / MAX_ATTEMPTS
        return (
            f"about ${cost:.2f} ({calls} calls, {tokens:,} tokens); up to ${bound:.2f} ({bound_calls} calls) {retries}"
        )
    hint = " and ".join(dict.fromkeys(hints))
    return f"{calls} calls, {tokens:,} tokens ({hint} to see the cost); up to {bound_calls} calls {retries}"


def checked_at(tz: Any) -> str:
    return dt.datetime.now(tz).strftime("%H:%M")
