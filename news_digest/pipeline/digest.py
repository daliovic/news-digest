"""One digest run, as in architecture 3.4: fetch, context, shortlist, read, digest, validate, save.

`[digest] pipeline` picks how the digest task gets the articles. "single" (the default): the article text.
"two_stage": an `understand` stage after "read" writes one profile independent note per article (stage A,
cached, `pipeline.understand`), and the digest task (stage B, `DIGEST_TWO_STAGE`) reads the notes instead of the
text. The output format is the same, so pages, radio and archive do not change. A two-stage run sends a
`{"type": "pipeline", "pipeline": "two_stage"}` event first, so the run page shows the extra stage.

The data steps are given as functions (`DigestSteps`), so this module does not depend on how they are built:
- `fetch(run_dir, window_hours, cancel)` writes `raw.json` and `brief.txt` (spec 4.1) and returns warnings
  (feed errors are read from `raw.json`, so it returns only the others, such as trimming or Reddit refusals);
- `read_articles(run_dir, refs, cancel)` reads the articles of the shortlisted refs, writes `articles.json`
  (spec 4.1) and returns warnings;
- `history(limit)` returns the stories of the last `limit` runs before this one;
- `feedback()` returns the reader's feedback summary.

`default_steps()` builds the real fetch step (`pipeline.brief.fetch_into`) with the brief budget of
`brief_token_budget()` (the tokens that the other model inputs leave free in both tasks), and the real read step
(`pipeline.articles.read_into`, with the SSRF guard). Its history and feedback steps are `pipeline.history` and
`pipeline.feedback` unless the caller gives others.

Events go to `on_event` as dicts: `{"type": "stage", "stage": ...}`, `{"type": "detail", ...}`,
`{"type": "warning", "message": ...}`, `{"type": "error", "message": ...}` and, at the end,
`{"type": "done", "run_id", "input_tokens", "output_tokens", "cost_usd", "pipeline", "stages"}`, plus `cost_note`
("cost unknown (no [text.prices])") when an API method has no cost, and `answered_models` (the model ids the API
answers named, so a router's fallback model shows) when the method gives them. `stages` maps each model stage
(`shortlist`, `understand`, `digest`) to its `input_tokens`, `output_tokens` and `cost_usd`; `digest.json` keeps
it as `usage_by_stage`, next to `pipeline` (and, for a two-stage run, the `understand` counts: articles, notes
from the cache, new notes, private ones, calls). `news-digest compare-runs` reads them.

After a fetch that was not cancelled, the outcome of each source read goes to the `source_failures` table
(failed runs in a row per source, for Settings > Sources), also when a later stage fails.

On invalid model output after the retry, the run fails (status `failed` in the `runs` table, an `error` event,
InvalidOutput raised) and the raw outputs stay in `outputs/` of the run folder.
"""

import dataclasses
import datetime as dt
import json
import os
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from news_digest.config import Config, TextConfig
from news_digest.pipeline import articles as article_step
from news_digest.pipeline.articles import ARTICLE_TEXT_CHARS, PUBLIC_WEB, Guard
from news_digest.pipeline.brief import SOURCES_FILE, brief_budget, estimate_tokens, fetch_into, source_outcomes
from news_digest.pipeline.context import FeedbackSummary, HistoryEntry
from news_digest.pipeline.feedback import feedback_step
from news_digest.pipeline.fetch import Transport, urllib_transport
from news_digest.pipeline.history import history_step
from news_digest.pipeline.understand import NoteCache, PrivacyRule, understand_articles
from news_digest.pipeline.validate import TEXT_LIMITS, load_context
from news_digest.store import runs, source_failures
from news_digest.textgen.base import (
    MAX_ERRORS_SHOWN,
    Adapter,
    Cancelled,
    OnEvent,
    Task,
    TextGenError,
    TextResult,
    Usage,
    generate,
    old_prices_warning,
    retry_input,
    unknown_cost_note,
)
from news_digest.textgen.tasks import DIGEST, DIGEST_TWO_STAGE, SHORTLIST, UNDERSTAND, brief_lines, data_line

DIGEST_VERSION = 2
MODEL_STAGES = ("shortlist", "understand", "digest")  # the stages that call a model, in order
# Room kept for inputs that are not known before the fetch (upper bounds, for the brief budget).
RETRY_ERROR_CHARS = 300  # one error line of the retry input
# The placeholder character of those reserves: 2 UTF-8 bytes, the worst case for Arabic text (an ASCII "x" is
# 1 byte, so it would reserve about half the tokens an Arabic article needs).
WIDE_CHAR = "\u0628"  # ARABIC LETTER BEH


class FetchStep(Protocol):
    def __call__(self, run_dir: Path, window_hours: int, cancel: threading.Event) -> list[str]: ...


class ReadStep(Protocol):
    def __call__(self, run_dir: Path, refs: list[str], cancel: threading.Event) -> list[str]: ...


@dataclass(frozen=True)
class DigestSteps:
    fetch: FetchStep
    read_articles: ReadStep
    history: Callable[[int], list[HistoryEntry]]
    feedback: Callable[[], FeedbackSummary]


@dataclass(frozen=True)
class DigestOutcome:
    run_id: str
    run_dir: Path
    digest: dict
    usage: Usage
    warnings: tuple[str, ...] = field(default_factory=tuple)


def run_digest(
    cfg: Config,
    run_id: str,
    steps: DigestSteps,
    db: sqlite3.Connection,
    on_event: OnEvent,
    cancel: threading.Event,
    *,
    window_hours: int | None = None,
    model: str | None = None,
    adapter: Adapter | None = None,
    now: Callable[[], dt.datetime] | None = None,
) -> DigestOutcome:
    """Run the whole digest pipeline for a new run folder and save `digest.json`.

    `window_hours` and `model` come from the run page or prefs; they default to the config. `model` applies
    to both tasks and must be one of `[text] models`. `adapter` replaces the configured text method (tests).
    """
    clock = now or (lambda: dt.datetime.now(dt.UTC))
    tz = ZoneInfo(cfg.timezone)
    hours = window_hours if window_hours is not None else cfg.digest.window_hours
    shortlist_cfg = _task_cfg(cfg, "shortlist", model)
    digest_cfg = _task_cfg(cfg, "digest", model)
    two_stage = cfg.digest.pipeline == "two_stage"
    understand_cfg = _task_cfg(cfg, "understand", model) if two_stage else None
    task_cfgs = [c for c in (shortlist_cfg, understand_cfg, digest_cfg) if c is not None]
    folder = runs.create_run_dir(cfg.data_dir, run_id)
    runs.start_run(db, run_id, _iso(clock(), tz), digest_cfg.method, digest_cfg.model, hours)
    run = _Run(cfg, run_id, folder, steps, db, on_event, cancel, adapter)
    try:
        if two_stage:
            on_event({"type": "pipeline", "pipeline": "two_stage", "run_id": run_id})
        prices_warning = old_prices_warning(task_cfgs, clock().astimezone(tz).date())
        if prices_warning:
            run._warn([prices_warning])
        outcome = run.execute(hours, shortlist_cfg, digest_cfg, lambda: _iso(clock(), tz), understand_cfg, clock)
    except BaseException as e:
        status = "cancelled" if isinstance(e, Cancelled) else "failed"
        message = str(e) or type(e).__name__
        runs.finish_run(
            db,
            run_id,
            status,
            items=run.items,
            feed_errors=run.feed_errors,
            input_tokens=run.usage.input_tokens,
            output_tokens=run.usage.output_tokens,
            cost_usd=run.usage.cost_usd,
            error=message,
        )
        spent = run.usage
        if spent.input_tokens or spent.output_tokens or spent.cost_usd:
            event = {"type": "spent", "job": "digest", "run_id": run_id, **spent.as_dict()}
            event.update(pipeline=cfg.digest.pipeline, stages=run.stages())
            note = unknown_cost_note(task_cfgs) if spent.cost_usd is None else None
            if note:
                event["cost_note"] = note
            on_event(event)
        on_event({"type": "error", "run_id": run_id, "message": message})
        raise
    stats, usage = outcome.digest["stats"], outcome.usage
    runs.finish_run(
        db,
        run_id,
        "ok",
        items=stats["items"],
        feed_errors=stats["feed_errors"],
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cost_usd=usage.cost_usd,
    )
    done = {"type": "done", "run_id": run_id, **usage.as_dict(), "pipeline": cfg.digest.pipeline}
    done["stages"] = run.stages()
    if run.answered_models:
        done["answered_models"] = run.answered_models
    note = unknown_cost_note(task_cfgs) if usage.cost_usd is None else None
    if note:
        done["cost_note"] = note
    on_event(done)
    return outcome


class _Run:
    """The state of one run while it executes (what failed runs still record)."""

    def __init__(self, cfg, run_id, folder, steps, db, on_event, cancel, adapter):
        self.cfg: Config = cfg
        self.run_id: str = run_id
        self.folder: Path = folder
        self.steps: DigestSteps = steps
        self.db: sqlite3.Connection = db
        self.on_event: OnEvent = on_event
        self.cancel: threading.Event = cancel
        self.adapter = adapter
        self.usage = Usage(0, 0, 0.0)
        self.stage_usage: dict[str, Usage] = {}  # per model stage (MODEL_STAGES)
        self.understand_stats: dict[str, int] | None = None
        self.answered_models: list[str] = []  # the models the answers named (a router may change them)
        self.items: int | None = None
        self.feed_errors: int | None = None
        self.warnings: list[str] = []

    def execute(
        self,
        hours: int,
        shortlist_cfg: TextConfig,
        digest_cfg: TextConfig,
        stamp,
        understand_cfg: TextConfig | None = None,
        clock: Callable[[], dt.datetime] | None = None,
    ) -> DigestOutcome:
        """The stages of the run. With `understand_cfg` (a two-stage run) the `understand` stage writes the notes
        and the digest task reads them instead of the article text."""
        cfg = self.cfg
        self._stage("fetch")
        fetch_warnings = self.steps.fetch(self.folder, hours, self.cancel)
        raw = _load_json(self.folder / "raw.json")
        brief = (self.folder / "brief.txt").read_text(encoding="utf-8")
        self.items = len(raw.get("items", []))
        self.feed_errors = len(raw.get("errors", []))
        self._warn(raw.get("errors", []))
        self._warn(fetch_warnings)
        if not self.cancel.is_set():  # a cancelled fetch skips sources, which says nothing about them
            source_failures.record(self.db, self.run_id, source_outcomes(raw))

        self._stage("context")
        profile = self._read_profile(cfg.data_dir / "profile.md")
        history = self.steps.history(cfg.digest.history_runs)
        feedback = self.steps.feedback()
        inputs = task_inputs(cfg, profile, brief, history, feedback)
        pairs = [(h.run, h.slug) for h in history]
        area_ids = [a.id for a in cfg.digest.areas]
        inputs["context"] = load_context(self.folder, self.run_id, area_ids, cfg.digest.for_you_max, pairs)

        self._stage("shortlist")
        shortlist = self._generate(SHORTLIST, inputs, shortlist_cfg)
        picks = shortlist.data["for_you"]

        self._stage("read")
        self._warn(self.steps.read_articles(self.folder, [p["ref"] for p in picks], self.cancel))
        articles = _load_json(self.folder / "articles.json").get("articles", [])
        inputs["shortlist"] = picks
        inputs["context"] = load_context(self.folder, self.run_id, area_ids, cfg.digest.for_you_max, pairs)
        if understand_cfg is None:
            inputs["articles"] = [{k: a.get(k, "") for k in ("ref", "source_ref", "status", "text")} for a in articles]
            digest_task = DIGEST
        else:
            self._stage("understand")
            inputs["articles"] = self._understand(articles, raw, understand_cfg, clock)
            digest_task = DIGEST_TWO_STAGE

        self._stage("digest")
        written = self._generate(digest_task, inputs, digest_cfg)

        self._stage("save")
        digest = {
            "version": DIGEST_VERSION,
            "run_id": self.run_id,
            "generated_at": stamp(),
            "window_hours": hours,
            "method": {"kind": digest_cfg.method, "model": digest_cfg.model},
            "stats": {
                "items": self.items,
                **source_stats(raw),
                "feed_errors": self.feed_errors,
                "articles_read": sum(1 for a in articles if a.get("status") == "ok"),
                "for_you_with_text": for_you_with_text(written.data.get("for_you", []), articles),
            },
            "usage": self.usage.as_dict(),
            "pipeline": cfg.digest.pipeline,
            "usage_by_stage": self.stages(),
            **({"understand": self.understand_stats} if self.understand_stats is not None else {}),
            "warnings": self.warnings,
            **written.data,
        }
        _write_json_atomic(self.folder / "digest.json", digest)
        return DigestOutcome(self.run_id, self.folder, digest, self.usage, tuple(self.warnings))

    def _understand(
        self, articles: list[dict], raw: dict, text_cfg: TextConfig, clock: Callable[[], dt.datetime] | None
    ) -> list[dict]:
        """Stage A: the notes of the `ok` articles (cache or `understand` task), and the article entries of the
        digest input with the note in place of the text. An article without a note keeps ref, source and status."""
        items = {str(i.get("ref")): i for i in raw.get("items", [])}
        cache = NoteCache(self.db, clock or (lambda: dt.datetime.now(dt.UTC)))
        privacy = PrivacyRule.from_file(self.cfg.data_dir / SOURCES_FILE)

        def call(inputs: dict) -> tuple[TextResult, str, str | None]:
            return self._generate(UNDERSTAND, inputs, text_cfg), text_cfg.method, text_cfg.model

        outcome = understand_articles(
            articles, items, self.cfg.language, cache, privacy, call, text_cfg.max_input_tokens
        )
        self.understand_stats = outcome.stats
        s = outcome.stats
        detail = f"{s['articles']} articles: {s['cached']} notes from the cache, {s['new']} new in {s['calls']} call(s)"
        if s["private"]:
            detail += f", {s['private']} from private sources (not cached)"
        self.on_event({"type": "detail", "task": "understand", "detail": detail})
        out = []
        for a in articles:
            entry = {k: a.get(k, "") for k in ("ref", "source_ref", "status")}
            note = outcome.notes.get(str(a.get("ref")))
            if note is not None:
                entry.update(note)
            out.append(entry)
        return out

    def _generate(self, task: Task, inputs: dict, text_cfg: TextConfig) -> TextResult:
        """Run one model task and add its usage to the run and to its stage (the task name)."""
        self._check_cancel()
        try:
            result = generate(
                task, inputs, text_cfg, self.on_event, self.cancel, adapter=self.adapter, run_dir=self.folder
            )
        except TextGenError as e:
            self._spend(task.name, e.usage)
            raise
        self._spend(task.name, result.usage)
        # generate() already sent these as warning events: keep them for digest.json without a second event.
        self.warnings += [w for w in result.warnings if w not in self.warnings]
        self.answered_models += [m for m in result.answered_models if m not in self.answered_models]
        return result

    def _spend(self, stage: str, usage: Usage) -> None:
        self.usage = self.usage + usage
        self.stage_usage[stage] = self.stage_usage.get(stage, Usage(0, 0, 0.0)) + usage

    def stages(self) -> dict[str, dict]:
        """The usage of each model stage that ran, in MODEL_STAGES order."""
        return {s: self.stage_usage[s].as_dict() for s in MODEL_STAGES if s in self.stage_usage}

    def _stage(self, name: str) -> None:
        self._check_cancel()
        self.on_event({"type": "stage", "stage": name, "run_id": self.run_id})

    def _warn(self, warnings: list[str]) -> None:
        for w in warnings:
            if w not in self.warnings:
                self.warnings.append(w)
                self.on_event({"type": "warning", "message": w})

    def _read_profile(self, path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            self._warn([f"no reader profile ({path.name}): the digest is judged without one"])
            return ""

    def _check_cancel(self) -> None:
        if self.cancel.is_set():
            raise Cancelled("digest run cancelled")


def task_inputs(
    cfg: Config, profile: str, brief: str, history: list[HistoryEntry], feedback: FeedbackSummary
) -> dict[str, Any]:
    """The inputs that the shortlist and digest tasks share."""
    return {
        "areas": list(cfg.digest.areas),
        "for_you_max": cfg.digest.for_you_max,
        "language": cfg.language,
        "profile": profile,
        "brief": brief,
        "history": [dataclasses.asdict(h) for h in history],
        "feedback": {
            "muted_topics": list(feedback.muted_topics),
            "more_like": list(feedback.more_like),
            "less_like": list(feedback.less_like),
        },
    }


def brief_input_tokens(brief: str) -> int:
    """The tokens a brief costs in the task input, where each line is a JSON row (textgen.tasks)."""
    return estimate_tokens("\n".join(data_line(row) for row in brief_lines(brief)))


def brief_token_budget(
    cfg: Config,
    profile: str,
    history: list[HistoryEntry],
    feedback: FeedbackSummary,
    *,
    model: str | None = None,
) -> int:
    """The tokens left for the brief in both tasks, from their `max_input_tokens`.

    Each task subtracts its system prompt, its JSON schema, its user input without the brief (profile,
    history, feedback) and the largest retry error block. The digest task also subtracts what it gets after
    the shortlist, at its largest: `for_you_max` picks with a full reason and as many articles of
    ARTICLE_TEXT_CHARS. The brief must fit the smaller of the two.
    """
    inputs = task_inputs(cfg, profile, "", history, feedback)
    retry = retry_input("", [WIDE_CHAR * RETRY_ERROR_CHARS] * MAX_ERRORS_SHOWN)
    n = cfg.digest.for_you_max
    digest_inputs = {
        **inputs,
        "shortlist": [{"ref": "r9999", "reason": WIDE_CHAR * TEXT_LIMITS["reason"]}] * n,
        "articles": [{"ref": "a99", "source_ref": "r9999", "status": "ok", "text": WIDE_CHAR * ARTICLE_TEXT_CHARS}] * n,
    }
    budgets = []
    for task, task_in in ((SHORTLIST, inputs), (DIGEST, digest_inputs)):
        text_cfg = _task_cfg(cfg, task.name, model)
        other = (task.system(task_in), task.user(task_in), json.dumps(task.schema), retry)
        budgets.append(brief_budget(text_cfg.max_input_tokens, *other))
    return min(budgets)


def default_steps(
    cfg: Config,
    conn: sqlite3.Connection,
    *,
    history: Callable[[int], list[HistoryEntry]] | None = None,
    feedback: Callable[[], FeedbackSummary] | None = None,
    model: str | None = None,
    transport: Transport = urllib_transport,
    article_guard: Guard = PUBLIC_WEB,
    now: Callable[[], dt.datetime] | None = None,
) -> DigestSteps:
    """The steps of a real run. The fetch step is `fetch_into` with the brief budget, which it computes from
    the profile, history and feedback just before it fetches. The read step is `articles.read_into`, whose
    requests go through the SSRF guard `article_guard` (tests pass one that also allows a 127.0.0.1 server).
    `history` and `feedback` default to the run folders (`pipeline.history`) and the database
    (`pipeline.feedback`); tests may give their own."""
    if history is None:
        history = history_step(cfg.data_dir)
    if feedback is None:
        feedback = feedback_step(conn, now=now)

    def fetch(run_dir: Path, window_hours: int, cancel: threading.Event) -> list[str]:
        try:
            profile = (cfg.data_dir / "profile.md").read_text(encoding="utf-8")
        except FileNotFoundError:
            profile = ""  # the run warns about it at its context stage
        budget = brief_token_budget(cfg, profile, history(cfg.digest.history_runs), feedback(), model=model)
        return fetch_into(
            cfg,
            conn,
            run_dir,
            window_hours,
            cancel,
            brief_tokens=budget,
            brief_cost=brief_input_tokens,
            transport=transport,
            now=now() if now else None,
        )

    def read_articles(run_dir: Path, refs: list[str], cancel: threading.Event) -> list[str]:
        return article_step.read_into(run_dir, refs, cancel, guard=article_guard)

    return DigestSteps(fetch=fetch, read_articles=read_articles, history=history, feedback=feedback)


def for_you_with_text(for_you: list[dict], articles: list[dict]) -> int:
    """How many "For you" stories have article text: a link to an `ok` article, or to the item it was read
    from. With the number of `for_you` stories, it gives the share of stories written from article text."""
    read = {str(a.get("ref")) for a in articles if a.get("status") == "ok"}
    read |= {str(a.get("source_ref")) for a in articles if a.get("status") == "ok"}
    return sum(1 for story in for_you if any(link.get("ref") in read for link in story.get("links", [])))


def source_stats(raw: dict) -> dict[str, int]:
    """`feeds`: sources that are not Reddit (RSS/Atom, Hacker News, Lobste.rs); `reddit`: subreddits that were
    read (spec 4.2).

    Both count the sources of the run (`counts` keys), with or without items. A subreddit in `not_read` (Reddit
    skipped, or stopped before it) was not read, so it is not counted: a skipped Reddit gives 0. A subreddit that
    gave a listing or a per-source error was read. A raw.json without `source_types` (older files) has no known
    types: every source counts as a feed and `reddit` is 0.
    """
    counts = raw.get("counts", {})
    types = raw.get("source_types", {})
    not_read = set(raw.get("not_read", []))
    subs = [name for name in counts if types.get(name) == "reddit"]
    return {"feeds": len(counts) - len(subs), "reddit": sum(1 for name in subs if name not in not_read)}


def _task_cfg(cfg: Config, task: str, model: str | None) -> TextConfig:
    """The text config of a task, with the run-page model when the task uses the [text] method and model.

    A task whose [text.tasks.<task>] sets another method or its own model keeps it: the run-page model is
    one of `[text] models`, which belong to the [text] method.
    """
    text_cfg = cfg.text_for(task)
    if model is None:
        return text_cfg
    if model not in cfg.text.models:
        raise ValueError(f"model {model!r} is not in [text] models")
    if text_cfg.method != cfg.text.method or text_cfg.model != cfg.text.model:
        return text_cfg
    return dataclasses.replace(text_cfg, model=model)


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _iso(moment: dt.datetime, tz: ZoneInfo) -> str:
    return moment.astimezone(tz).isoformat(timespec="seconds")
