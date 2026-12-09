"""One digest run, as in architecture 3.4: fetch, context, cluster, rank, read, save.

The app groups the items into stories (`pipeline.cluster`) and drops the stories shown in the last `history_runs`
runs; one `rank` call scores the stories, says which lines are the same story (`same_as`, merged in code) and
writes a headline in the configured language and a note for each, from compact lines (no article text); the app
builds the area sections (`pipeline.rank`) and reads the articles of the best `read_top` stories, which the radio
script uses. `digest.json` (version 3) has `sections` and `top` (the cluster ids read).

The data steps are given as functions (`DigestSteps`), so this module does not depend on how they are built:
- `fetch(run_dir, window_hours, cancel)` writes `raw.json` (spec 4.1) and returns warnings (feed errors are read
  from `raw.json`, so it returns only the others, such as Reddit refusals);
- `read_articles(run_dir, refs, cancel)` reads the articles of the given refs, writes `articles.json` (spec 4.1)
  and returns warnings;
- `shown(limit)` returns the stories shown in the last `limit` runs, with their URLs and source titles;
- `feedback()` returns the reader's feedback summary.

`default_steps()` builds the real fetch step (`pipeline.collect.fetch_into`), the real read step
(`pipeline.articles.read_into`, with the SSRF guard), and the shown and feedback steps (`pipeline.history` and
`pipeline.feedback`) unless the caller gives others.

Events go to `on_event` as dicts: `{"type": "stage", "stage": ...}`, `{"type": "detail", ...}`,
`{"type": "warning", "message": ...}`, `{"type": "error", "message": ...}` and, at the end,
`{"type": "done", "run_id", "input_tokens", "output_tokens", "cost_usd", "stages"}`, plus `cost_note`
("cost unknown (no [text.prices])") when an API method has no cost, and `answered_models` (the model ids the API
answers named, so a router's fallback model shows) when the method gives them. `stages` maps each model stage
(`rank`) to its `input_tokens`, `output_tokens` and `cost_usd`; `digest.json` keeps it as `usage_by_stage`.
`news-digest compare-runs` reads it.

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
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from news_digest.config import Config, TextConfig
from news_digest.pipeline import articles as article_step
from news_digest.pipeline import rank as rank_step
from news_digest.pipeline import web as web_step
from news_digest.pipeline.articles import ARTICLE_TEXT_CHARS, PUBLIC_WEB, Guard, PageRead
from news_digest.pipeline.cluster import ShownStory, cluster_items, drop_shown
from news_digest.pipeline.collect import estimate_tokens, fetch_into, input_budget, source_outcomes
from news_digest.pipeline.context import FeedbackSummary
from news_digest.pipeline.feedback import feedback_step
from news_digest.pipeline.fetch import TITLE_CHARS, Transport, urllib_transport
from news_digest.pipeline.history import shown_stories
from news_digest.search import backend_for
from news_digest.search.base import Backend, SearchBudget
from news_digest.store import runs, source_failures
from news_digest.store.prefs import MAX_MUTE_CHARS, MAX_MUTED, muted_sources
from news_digest.store.runs import DIGEST_VERSION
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
from news_digest.textgen.tasks import EXTRACT, RANK, SEARCH_PLAN, data_line

# The stages that spend (model calls and web searches), in order. `web_search` is the search backend.
MODEL_STAGES = ("search_plan", "web_search", "rank", "extract")
EXTRACT_MIN_CHARS = 800  # the page text cut never goes under this to fit max_input_tokens of the extract step
# Room kept for the retry input in the rank budget (an upper bound).
RETRY_ERROR_CHARS = 300  # one error line of the retry input
# The placeholder character of that reserve: 2 UTF-8 bytes, the worst case for Arabic text.
WIDE_CHAR = "\u0628"  # ARABIC LETTER BEH


class FetchStep(Protocol):
    def __call__(self, run_dir: Path, window_hours: int, cancel: threading.Event) -> list[str]: ...


class ReadStep(Protocol):
    def __call__(self, run_dir: Path, refs: list[str], cancel: threading.Event) -> list[str]: ...


@dataclass(frozen=True)
class DigestSteps:
    fetch: FetchStep
    read_articles: ReadStep
    feedback: Callable[[], FeedbackSummary]
    shown: Callable[[int], list[ShownStory]] = lambda limit: []  # the default shows nothing
    # Web search (spec section 11): the backend (None: no search) and the guarded page reader that checks the dates
    # of search hits and reads fallback and context pages. `muted` gives the muted sources (search hits by outlet).
    search: Backend | None = None
    read_page: Callable[[str], PageRead] | None = None
    muted: Callable[[], set[str]] = lambda: set()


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
    to the rank task and must be one of `[text] models`. `adapter` replaces the configured text method (tests).
    """
    clock = now or (lambda: dt.datetime.now(dt.UTC))
    tz = ZoneInfo(cfg.timezone)
    hours = window_hours if window_hours is not None else cfg.digest.window_hours
    rank_cfg = _task_cfg(cfg, "rank", model)
    folder = runs.create_run_dir(cfg.data_dir, run_id)
    runs.start_run(db, run_id, _iso(clock(), tz), rank_cfg.method, rank_cfg.model, hours)
    run = _Run(cfg, run_id, folder, steps, db, on_event, cancel, adapter, clock)

    def stamp() -> str:
        return _iso(clock(), tz)

    model_cfgs = [rank_cfg, cfg.text_for("search_plan"), cfg.text_for("extract")]
    try:
        prices_warning = old_prices_warning(model_cfgs, clock().astimezone(tz).date())
        if prices_warning:
            run._warn([prices_warning])
        outcome = run.execute(hours, rank_cfg, stamp)
    except BaseException as e:
        status = "cancelled" if isinstance(e, Cancelled) else "failed"
        message = str(e) or type(e).__name__
        spent = run.total_usage()
        runs.finish_run(
            db,
            run_id,
            status,
            items=run.items,
            feed_errors=run.feed_errors,
            input_tokens=spent.input_tokens,
            output_tokens=spent.output_tokens,
            cost_usd=spent.cost_usd,
            web_searches=run.searches(),
            error=message,
        )
        if spent.input_tokens or spent.output_tokens or spent.cost_usd or run.searches():
            event = {"type": "spent", "job": "digest", "run_id": run_id, **spent.as_dict(), "stages": run.stages()}
            if run.searches():
                event["web_searches"] = run.searches()
            note = run.cost_note(model_cfgs) if spent.cost_usd is None else None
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
        web_searches=run.searches(),
    )
    done = {"type": "done", "run_id": run_id, **usage.as_dict(), "stages": run.stages()}
    if run.searches():
        done["web_searches"] = run.searches()
    if run.answered_models:
        done["answered_models"] = run.answered_models
    note = run.cost_note(model_cfgs) if usage.cost_usd is None else None
    if note:
        done["cost_note"] = note
    on_event(done)
    return outcome


class _Run:
    """The state of one run while it executes (what failed runs still record)."""

    def __init__(self, cfg, run_id, folder, steps, db, on_event, cancel, adapter, clock):
        self.cfg: Config = cfg
        self.run_id: str = run_id
        self.folder: Path = folder
        self.steps: DigestSteps = steps
        self.db: sqlite3.Connection = db
        self.on_event: OnEvent = on_event
        self.cancel: threading.Event = cancel
        self.adapter = adapter
        self.clock: Callable[[], dt.datetime] = clock
        self.usage = Usage(0, 0, 0.0)
        self.stage_usage: dict[str, Usage] = {}  # per model stage (MODEL_STAGES)
        self.answered_models: list[str] = []  # the models the answers named (a router may change them)
        self.items: int | None = None
        self.feed_errors: int | None = None
        self.warnings: list[str] = []
        self.budget: SearchBudget | None = None
        if steps.search is not None and cfg.search.enabled:
            self.budget = SearchBudget(steps.search, cfg.search, self._search_event)
        self.search_items = 0

    def execute(self, hours: int, rank_cfg: TextConfig, stamp) -> DigestOutcome:
        """The stages of a run: fetch, context, cluster, rank, read, save."""
        cfg = self.cfg
        raw = self._fetch(hours)

        self._stage("context")
        profile = self._read_profile(cfg.data_dir / "profile.md")
        feedback = self.steps.feedback()
        shown = self.steps.shown(cfg.digest.history_runs)
        if self.budget is not None and self.budget.left("news") > 0:  # else the search_plan call is for nothing
            raw = self._search_news(raw, hours, profile, feedback)

        self._stage("cluster")
        clusters = cluster_items(raw.get("items", []), [a.id for a in cfg.digest.areas])
        kept, dropped = drop_shown(clusters, shown)
        inputs = rank_inputs(cfg, profile, feedback, [])
        budget = input_budget(
            rank_cfg.max_input_tokens,
            RANK.system(inputs),
            RANK.user(inputs),
            json.dumps(RANK.schema),
            retry_input("", [WIDE_CHAR * RETRY_ERROR_CHARS] * MAX_ERRORS_SHOWN),
        )
        lines, left_out = rank_step.rank_lines(kept, budget, rank_lines_tokens)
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
        ranked: list[rank_step.Ranked] = []
        if lines:
            inputs = rank_inputs(cfg, profile, feedback, lines)
            result = self._generate(RANK, inputs, rank_cfg)
            ranked, warnings = rank_step.ranked_stories(result.data["keep"], by_id, cfg.digest.per_area)
            self._warn(warnings)
            merges = [f"{r.cluster.id} <- {', '.join(r.merged)}" for r in ranked if r.merged]
            if merges:
                detail = f"rank: {sum(len(r.merged) for r in ranked)} repeated stories merged ({'; '.join(merges)})"
                self.on_event({"type": "detail", "detail": detail})
        sections = rank_step.build_sections(ranked, cfg.digest.areas, cfg.digest.per_area)
        top = rank_step.top_stories(ranked, sections, cfg.digest.read_top)

        self._stage("read")
        articles: list[dict] = []
        if top:
            refs = [rank_step.read_ref(r.cluster) for r in top]
            self._warn(self.steps.read_articles(self.folder, refs, self.cancel))
            articles = _load_json(self.folder / "articles.json").get("articles", [])
            if cfg.digest.extract_facts and articles:
                self._read_more(top, articles)

        self._stage("save")
        digest = {
            "version": DIGEST_VERSION,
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
                "search_items": self.search_items,
                "web_searches": self.searches(),
                "pages_added": sum(len(a.get("more", [])) for a in articles),
            },
            "usage": self.total_usage().as_dict(),
            "usage_by_stage": self.stages(),
            "warnings": self.warnings,
            "sections": sections,
            "top": [r.cluster.id for r in top],
        }
        if self.budget is not None:
            digest["search"] = self.budget.summary()
        _write_json_atomic(self.folder / "digest.json", digest)
        return DigestOutcome(self.run_id, self.folder, digest, self.total_usage(), tuple(self.warnings))

    def _search_news(self, raw: dict, hours: int, profile: str, feedback: FeedbackSummary) -> dict:
        """The search stage (spec section 11, use 1): the search_plan step writes the queries, the backend runs
        them, and the hits dated inside the window join raw.json as items. A failed plan or search is a warning:
        the run goes on with the feed items."""
        assert self.budget is not None
        cfg = self.cfg
        self._stage("search")
        now = self.clock()
        inputs = {
            "areas": list(cfg.digest.areas),
            "profile": profile,
            "run_date": now.astimezone(ZoneInfo(cfg.timezone)).date(),
            "muted_topics": list(feedback.muted_topics),
            "max_queries": min(cfg.search.news_searches, len(cfg.digest.areas)),
            "window_hours": hours,
        }
        try:
            result = self._generate(SEARCH_PLAN, inputs, cfg.text_for("search_plan"))
        except Cancelled:
            raise
        except TextGenError as e:
            self._warn([f"web search: no news searches, the search_plan step failed ({e})"])
            return raw
        area_ids = [a.id for a in cfg.digest.areas]
        queries = web_step.plan_queries(result.data, area_ids, inputs["max_queries"])
        read = self.steps.read_page or (lambda url: PageRead(url, "failed", error="no page reader"))
        items, warnings = web_step.news_items(
            self.budget,
            queries,
            raw,
            since=now - dt.timedelta(hours=hours),
            now=now,
            read_page=read,
            muted=self.steps.muted(),
            cancel=self.cancel,
        )
        self._warn(warnings)
        self._check_cancel()
        self.search_items = len(items)
        self.on_event(
            {"type": "detail", "detail": f"web search: {len(queries)} queries, {len(items)} new items in the window"}
        )
        if items:
            raw = {**raw, "items": [*raw.get("items", []), *items]}
            article_step.write_atomic(self.folder / "raw.json", json.dumps(raw, ensure_ascii=False, indent=2) + "\n")
        return raw

    def _read_more(self, top: list[rank_step.Ranked], articles: list[dict]) -> None:
        """The rest of the read stage (spec section 11, uses 2 and 3, and the extract step): pages from other
        outlets for the articles not read and for context, then the key facts of every page. A failed extract step
        is a warning: the articles keep their text, and the added pages are dropped (unchecked)."""
        by_ref = {str(a.get("source_ref")): a for a in articles}
        stories = []
        for r in top:
            article = by_ref.get(rank_step.read_ref(r.cluster))
            if article is not None:
                hosts = frozenset(h for h in (web_step.host_of(u) for u in r.cluster.urls) if h)
                stories.append(web_step.Story(r.cluster.id, r.cluster.title, hosts, article))
        read = self.steps.read_page
        if self.budget is not None and read is not None:
            now = self.clock()
            web_step.fallback_pages(self.budget, stories, now=now, read_page=read, cancel=self.cancel)
            self._check_cancel()
            web_step.context_pages(self.budget, stories, now=now, read_page=read, cancel=self.cancel)
            self._check_cancel()
        extract_cfg = self.cfg.text_for("extract")
        inputs = self._fit_extract(stories, extract_cfg)
        if inputs["pages"]:
            try:
                result = self._generate(EXTRACT, inputs, extract_cfg)
            except Cancelled:
                raise
            except TextGenError as e:
                self._warn([f"extract: the key facts step failed, the radio uses the article text ({e})"])
                for s in stories:
                    s.article.pop("more", None)
            else:
                removed = web_step.apply_facts(stories, result.data)
                if removed:
                    self.on_event(
                        {"type": "detail", "detail": f"extract: {removed} added page(s) about another story left out"}
                    )
        _write_json_atomic(self.folder / "articles.json", {"articles": articles})

    def _fit_extract(self, stories: list, extract_cfg: TextConfig) -> dict:
        """The extract inputs, with the page text cut shorter (not under EXTRACT_MIN_CHARS) until they fit
        max_input_tokens of the step."""
        chars = ARTICLE_TEXT_CHARS
        while True:
            inputs = web_step.extract_inputs(stories, self.cfg.language, chars)
            budget = input_budget(
                extract_cfg.max_input_tokens,
                EXTRACT.system(inputs),
                json.dumps(EXTRACT.schema),
                retry_input("", [WIDE_CHAR * RETRY_ERROR_CHARS] * MAX_ERRORS_SHOWN),
            )
            if estimate_tokens(EXTRACT.user(inputs)) <= budget or chars <= EXTRACT_MIN_CHARS:
                return inputs
            chars = max(EXTRACT_MIN_CHARS, chars * 3 // 4)

    def _search_event(self, event: dict) -> None:
        if event.get("type") == "warning":
            self._warn([str(event.get("message", ""))])
        else:
            self.on_event(event)

    def total_usage(self) -> Usage:
        """The model calls and the web searches of the run."""
        return self.usage + self.budget.usage if self.budget is not None else self.usage

    def searches(self) -> int:
        return self.budget.used if self.budget is not None else 0

    def cost_note(self, cfgs: list[TextConfig]) -> str | None:
        note = unknown_cost_note(cfgs)
        if note is None and self.budget is not None and self.budget.usage.cost_usd is None:
            note = "cost unknown (no [search.prices] for the web search model)"
        return note

    def _fetch(self, hours: int) -> dict:
        """The fetch stage: raw.json, the feed errors as warnings and the source outcomes."""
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
        """The usage of each model stage that ran and of the web searches, in MODEL_STAGES order."""
        found = dict(self.stage_usage)
        if self.budget is not None and self.budget.used:
            found["web_search"] = self.budget.usage
        out = {s: found[s].as_dict() for s in MODEL_STAGES if s in found}
        if "web_search" in out:
            out["web_search"]["web_searches"] = self.searches()
        return out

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


def step_input_bound(cfg: Config, task: str, profile: str, muted_topics: Sequence[str] | None = None) -> int:
    """The most input tokens (`estimate_tokens`) one call of `search_plan` or `extract` can send in a run of this
    config, retry reserve included, capped at the step's max_input_tokens (for the worst case of
    `search.estimate`). Text is counted as Arabic (WIDE_CHAR, 2 bytes a character), the worst case of the estimate.

    search_plan: the system prompt, `profile` (profile.md as it is now) and `muted_topics` (the saved list; None:
    the most there can be, MAX_MUTED of MAX_MUTE_CHARS). extract: every page the read stage can have (read_top
    articles, a fallback page per fallback search, CONTEXT_PAGES per context search) at the full page cut; when
    that is over max_input_tokens, `_fit_extract` cuts the pages, but never under EXTRACT_MIN_CHARS, so that floor
    can be over the cap."""
    limit = cfg.text_for(task).max_input_tokens
    reserve = [WIDE_CHAR * RETRY_ERROR_CHARS] * MAX_ERRORS_SHOWN

    def tokens(t: Any, inputs: dict) -> int:
        return (
            estimate_tokens(t.system(inputs))
            + estimate_tokens(json.dumps(t.schema))
            + estimate_tokens(retry_input(t.user(inputs), reserve))
        )

    if task == "search_plan":
        inputs = {
            "areas": list(cfg.digest.areas),
            "profile": profile,
            "run_date": dt.date(2026, 12, 9),  # a Wednesday: the longest weekday name
            "muted_topics": list(muted_topics)
            if muted_topics is not None
            else [WIDE_CHAR * MAX_MUTE_CHARS] * MAX_MUTED,
            "max_queries": min(cfg.search.news_searches, len(cfg.digest.areas)),
            "window_hours": cfg.digest.window_hours,
        }
        return min(tokens(SEARCH_PLAN, inputs), limit)
    if task != "extract":
        raise ValueError(f"no input bound for task {task}")
    s = cfg.search
    top = cfg.digest.read_top
    fallback = min(s.fallback_searches, s.max_searches, top) if s.enabled else 0
    context = min(s.context_searches, s.max_searches, top) if s.enabled else 0
    pages = top + fallback + context * web_step.CONTEXT_PAGES

    def at(chars: int) -> int:
        page = {"story": "c9999", "outlet": "x" * 100, "text": WIDE_CHAR * chars}
        inputs = {
            "language": cfg.language,
            "stories": [{"id": f"c{n}", "title": WIDE_CHAR * TITLE_CHARS} for n in range(top)],
            "pages": [{"id": f"a{n}.m{n}", **page} for n in range(pages)],
        }
        return tokens(EXTRACT, inputs)

    full = at(ARTICLE_TEXT_CHARS)
    return full if full <= limit else max(limit, at(EXTRACT_MIN_CHARS))


def rank_inputs(cfg: Config, profile: str, feedback: FeedbackSummary, lines: list[dict]) -> dict[str, Any]:
    """The inputs of the rank task."""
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


_DEFAULT: Any = object()  # "use the configured search backend" (None means no search)


def default_steps(
    cfg: Config,
    conn: sqlite3.Connection,
    *,
    feedback: Callable[[], FeedbackSummary] | None = None,
    transport: Transport = urllib_transport,
    article_guard: Guard = PUBLIC_WEB,
    now: Callable[[], dt.datetime] | None = None,
    search: Backend | None = _DEFAULT,
) -> DigestSteps:
    """The steps of a real run. The fetch step is `fetch_into`. The read step is `articles.read_into`, whose
    requests go through the SSRF guard `article_guard` (tests pass one that also allows a 127.0.0.1 server).
    `shown` reads the run folders (`pipeline.history`); `feedback` defaults to the database (`pipeline.feedback`);
    tests may give their own. `search` defaults to the `[search]` backend (`search.backend_for`, None when off);
    `read_page` reads one page through the same guard as the articles."""
    if feedback is None:
        feedback = feedback_step(conn, now=now)

    def fetch(run_dir: Path, window_hours: int, cancel: threading.Event) -> list[str]:
        return fetch_into(cfg, conn, run_dir, window_hours, cancel, transport=transport, now=now() if now else None)

    def read_articles(run_dir: Path, refs: list[str], cancel: threading.Event) -> list[str]:
        return article_step.read_into(run_dir, refs, cancel, guard=article_guard)

    def shown(limit: int) -> list[ShownStory]:
        return shown_stories(cfg.data_dir, limit)

    page_transport = article_step.guarded_transport(article_guard)

    def read_page(url: str) -> PageRead:
        return article_step.read_page(url, page_transport, article_guard)

    return DigestSteps(
        fetch=fetch,
        read_articles=read_articles,
        feedback=feedback,
        shown=shown,
        search=backend_for(cfg) if search is _DEFAULT else search,
        read_page=read_page,
        muted=lambda: muted_sources(conn),
    )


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
