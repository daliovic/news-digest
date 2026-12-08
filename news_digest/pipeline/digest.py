"""One digest run, as in architecture 3.4.

`[digest] flow` picks the steps:
- "classic" (the default): fetch, context, shortlist, read, digest, validate, save. The digest task writes the
  overview, the "For you" stories and every section from the whole brief.
- "v2": fetch, context, cluster, rank, read, save. The app groups the items into stories (`pipeline.cluster`)
  and drops the stories shown in the last `history_runs` runs; one `rank` call scores the stories, says which
  lines are the same story (`same_as`, merged in code) and writes a headline in the configured language and a
  note for each, from compact lines (no brief, no article text); the app builds the area sections
  (`pipeline.flow_v2`) and reads the articles of the best `read_top` stories, which the radio script uses. No
  "For you", forums or "Also happening". A v2 run sends `{"type": "flow", "flow": "v2"}` first, so the run page
  shows its stages, and its `digest.json` has `"flow": "v2"`, `sections` and `top` (the cluster ids read).

The data steps are given as functions (`DigestSteps`), so this module does not depend on how they are built:
- `fetch(run_dir, window_hours, cancel)` writes `raw.json` and `brief.txt` (spec 4.1) and returns warnings
  (feed errors are read from `raw.json`, so it returns only the others, such as trimming or Reddit refusals);
- `read_articles(run_dir, refs, cancel)` reads the articles of the shortlisted refs, writes `articles.json`
  (spec 4.1) and returns warnings;
- `history(limit)` returns the stories of the last `limit` runs before this one (classic);
- `shown(limit)` returns the stories and items shown in the last `limit` runs, with their URLs and source titles
  (v2);
- `feedback()` returns the reader's feedback summary.

`default_steps()` builds the real fetch step (`pipeline.brief.fetch_into`) with the brief budget of
`brief_token_budget()` (the tokens that the other model inputs leave free in both tasks; a v2 run sends no brief
to a model, so its brief.txt is never trimmed), and the real read step
(`pipeline.articles.read_into`, with the SSRF guard). Its history and feedback steps are `pipeline.history` and
`pipeline.feedback` unless the caller gives others.

Events go to `on_event` as dicts: `{"type": "stage", "stage": ...}`, `{"type": "detail", ...}`,
`{"type": "warning", "message": ...}`, `{"type": "error", "message": ...}` and, at the end,
`{"type": "done", "run_id", "input_tokens", "output_tokens", "cost_usd", "flow", "stages"}`, plus `cost_note`
("cost unknown (no [text.prices])") when an API method has no cost, and `answered_models` (the model ids the API
answers named, so a router's fallback model shows) when the method gives them. `stages` maps each model stage
(`shortlist` and `digest`, or `rank`) to its `input_tokens`, `output_tokens` and `cost_usd`; `digest.json` keeps
it as `usage_by_stage`, next to `flow`. `news-digest compare-runs` reads them.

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
from news_digest.pipeline import flow_v2
from news_digest.pipeline.articles import ARTICLE_TEXT_CHARS, PUBLIC_WEB, Guard
from news_digest.pipeline.brief import brief_budget, estimate_tokens, fetch_into, source_outcomes
from news_digest.pipeline.cluster import ShownStory, cluster_items, drop_shown
from news_digest.pipeline.context import FeedbackSummary, HistoryEntry
from news_digest.pipeline.feedback import feedback_step
from news_digest.pipeline.fetch import Transport, urllib_transport
from news_digest.pipeline.history import history_step, shown_stories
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
from news_digest.textgen.tasks import DIGEST, RANK, SHORTLIST, brief_lines, data_line

DIGEST_VERSION = 2
MODEL_STAGES = ("shortlist", "digest", "rank")  # the stages that call a model, in order
NO_TRIM = 10**12  # the brief budget of a v2 run: its brief.txt is not a model input, so it keeps every line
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
    shown: Callable[[int], list[ShownStory]] = lambda limit: []  # v2 only; the default shows nothing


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
    to the tasks of the flow and must be one of `[text] models`. `adapter` replaces the configured text method (tests).
    """
    clock = now or (lambda: dt.datetime.now(dt.UTC))
    tz = ZoneInfo(cfg.timezone)
    hours = window_hours if window_hours is not None else cfg.digest.window_hours
    v2 = cfg.digest.flow == "v2"
    shortlist_cfg: TextConfig | None = None
    if v2:
        main_cfg = _task_cfg(cfg, "rank", model)
        task_cfgs = [main_cfg]
    else:
        shortlist_cfg = _task_cfg(cfg, "shortlist", model)
        main_cfg = _task_cfg(cfg, "digest", model)
        task_cfgs = [shortlist_cfg, main_cfg]
    folder = runs.create_run_dir(cfg.data_dir, run_id)
    runs.start_run(db, run_id, _iso(clock(), tz), main_cfg.method, main_cfg.model, hours)
    run = _Run(cfg, run_id, folder, steps, db, on_event, cancel, adapter)

    def stamp() -> str:
        return _iso(clock(), tz)

    try:
        if v2:
            on_event({"type": "flow", "flow": "v2", "run_id": run_id})
        prices_warning = old_prices_warning(task_cfgs, clock().astimezone(tz).date())
        if prices_warning:
            run._warn([prices_warning])
        if shortlist_cfg is None:
            outcome = run.execute_v2(hours, main_cfg, stamp)
        else:
            outcome = run.execute(hours, shortlist_cfg, main_cfg, stamp)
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
            event.update(flow=cfg.digest.flow, stages=run.stages())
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
    done = {"type": "done", "run_id": run_id, **usage.as_dict(), "flow": cfg.digest.flow}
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
    ) -> DigestOutcome:
        """The stages of a classic run."""
        cfg = self.cfg
        raw = self._fetch(hours)
        brief = (self.folder / "brief.txt").read_text(encoding="utf-8")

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
        inputs["articles"] = [{k: a.get(k, "") for k in ("ref", "source_ref", "status", "text")} for a in articles]

        self._stage("digest")
        written = self._generate(DIGEST, inputs, digest_cfg)

        self._stage("save")
        digest = {
            "version": DIGEST_VERSION,
            "run_id": self.run_id,
            "generated_at": stamp(),
            "window_hours": hours,
            "flow": "classic",
            "method": {"kind": digest_cfg.method, "model": digest_cfg.model},
            "stats": {
                "items": self.items,
                **source_stats(raw),
                "feed_errors": self.feed_errors,
                "articles_read": sum(1 for a in articles if a.get("status") == "ok"),
                "for_you_with_text": for_you_with_text(written.data.get("for_you", []), articles),
            },
            "usage": self.usage.as_dict(),
            "usage_by_stage": self.stages(),
            "warnings": self.warnings,
            **written.data,
        }
        _write_json_atomic(self.folder / "digest.json", digest)
        return DigestOutcome(self.run_id, self.folder, digest, self.usage, tuple(self.warnings))

    def execute_v2(self, hours: int, rank_cfg: TextConfig, stamp) -> DigestOutcome:
        """The stages of a v2 run: fetch, context, cluster, rank, read, save."""
        cfg = self.cfg
        raw = self._fetch(hours)

        self._stage("context")
        profile = self._read_profile(cfg.data_dir / "profile.md")
        feedback = self.steps.feedback()
        shown = self.steps.shown(cfg.digest.history_runs)

        self._stage("cluster")
        clusters = cluster_items(raw.get("items", []), [a.id for a in cfg.digest.areas])
        kept, dropped = drop_shown(clusters, shown)
        inputs = rank_inputs(cfg, profile, feedback, [])
        budget = brief_budget(
            rank_cfg.max_input_tokens,
            RANK.system(inputs),
            RANK.user(inputs),
            json.dumps(RANK.schema),
            retry_input("", [WIDE_CHAR * RETRY_ERROR_CHARS] * MAX_ERRORS_SHOWN),
        )
        lines, left_out = flow_v2.rank_lines(kept, budget, rank_lines_tokens)
        close = sum(1 for c in kept if c.shown)
        detail = (
            f"{len(raw.get('items', []))} items in {len(clusters)} stories; {len(dropped)} with a link or a title "
            f"shown in the last {cfg.digest.history_runs} runs left out; {close} with a title close to an earlier "
            f"story marked shown; {len(lines)} sent to rank"
        )
        self.on_event({"type": "detail", "detail": detail})
        if left_out:
            self._warn(
                [
                    f"rank input: {left_out} of {len(kept)} stories left out to fit max_input_tokens of the rank "
                    "step, the ones with the fewest sources first"
                ]
            )

        self._stage("rank")
        by_id = {c.id: c for c in kept}
        keep_max = cfg.digest.per_area * len(cfg.digest.areas)
        ranked: list[flow_v2.Ranked] = []
        if lines:
            inputs = rank_inputs(cfg, profile, feedback, lines)
            result = self._generate(RANK, inputs, rank_cfg)
            ranked, warnings = flow_v2.ranked_stories(result.data["keep"], by_id, keep_max)
            self._warn(warnings)
            merges = [f"{r.cluster.id} <- {', '.join(r.merged)}" for r in ranked if r.merged]
            if merges:
                detail = f"rank: {sum(len(r.merged) for r in ranked)} repeated stories merged ({'; '.join(merges)})"
                self.on_event({"type": "detail", "detail": detail})
        sections = flow_v2.build_sections(ranked, cfg.digest.areas, cfg.digest.per_area)
        top = flow_v2.top_stories(ranked, sections, cfg.digest.read_top)

        self._stage("read")
        articles: list[dict] = []
        if top:
            refs = [flow_v2.read_ref(r.cluster) for r in top]
            self._warn(self.steps.read_articles(self.folder, refs, self.cancel))
            articles = _load_json(self.folder / "articles.json").get("articles", [])

        self._stage("save")
        digest = {
            "version": DIGEST_VERSION,
            "flow": "v2",
            "run_id": self.run_id,
            "generated_at": stamp(),
            "window_hours": hours,
            "method": {"kind": rank_cfg.method, "model": rank_cfg.model},
            "stats": {
                "items": self.items,
                **source_stats(raw),
                "feed_errors": self.feed_errors,
                "stories": len(clusters),
                "shown_before": len(dropped),
                "shown_close": close,
                "ranked": len(ranked),
                "merged": sum(len(r.merged) for r in ranked),
                "articles_read": sum(1 for a in articles if a.get("status") == "ok"),
            },
            "usage": self.usage.as_dict(),
            "usage_by_stage": self.stages(),
            "warnings": self.warnings,
            "sections": sections,
            "top": [r.cluster.id for r in top],
        }
        _write_json_atomic(self.folder / "digest.json", digest)
        return DigestOutcome(self.run_id, self.folder, digest, self.usage, tuple(self.warnings))

    def _fetch(self, hours: int) -> dict:
        """The fetch stage: raw.json and brief.txt, the feed errors as warnings and the source outcomes."""
        self._stage("fetch")
        fetch_warnings = self.steps.fetch(self.folder, hours, self.cancel)
        raw = _load_json(self.folder / "raw.json")
        self.items = len(raw.get("items", []))
        self.feed_errors = len(raw.get("errors", []))
        self._warn(raw.get("errors", []))
        self._warn(fetch_warnings)
        if not self.cancel.is_set():  # a cancelled fetch skips sources, which says nothing about them
            source_failures.record(self.db, self.run_id, source_outcomes(raw))
        return raw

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


def rank_inputs(cfg: Config, profile: str, feedback: FeedbackSummary, lines: list[dict]) -> dict[str, Any]:
    """The inputs of the rank task (v2 flow)."""
    return {
        "areas": list(cfg.digest.areas),
        "language": cfg.language,
        "profile": profile,
        "feedback": {
            "muted_topics": list(feedback.muted_topics),
            "more_like": list(feedback.more_like),
            "less_like": list(feedback.less_like),
        },
        "clusters": lines,
        "per_area": cfg.digest.per_area,
        "keep_max": cfg.digest.per_area * len(cfg.digest.areas),
    }


def rank_lines_tokens(lines: list[dict]) -> int:
    """The tokens the cluster lines cost in the rank input, where each is a JSON row (textgen.tasks)."""
    return estimate_tokens("\n".join(data_line({"type": "cluster", **line}) for line in lines))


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
        if cfg.digest.flow == "v2":
            budget = NO_TRIM
        else:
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

    def shown(limit: int) -> list[ShownStory]:
        return shown_stories(cfg.data_dir, limit)

    return DigestSteps(fetch=fetch, read_articles=read_articles, history=history, feedback=feedback, shown=shown)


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
