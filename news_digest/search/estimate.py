"""The worst case of the web searches of one digest run (spec section 11), shown before a run. Local: no network.

A run makes at most `min(max_searches, news_searches + fallback_searches + context_searches)` searches
(`SearchBudget` counts each call before it is made). Each costs:
- exa: `price_usd`, else Exa's "auto" price (the results asked for are at most 10, all included);
- openrouter: `price_usd`, else Exa's price through OpenRouter, plus the tokens of the model call (OpenRouter
  reports the real cost after the run). Without `[search.prices]` the cost is None (unknown), as the tokens are
  not counted and the searches alone are not an upper limit;
- anthropic: `price_usd`, else $10 per 1,000 searches, plus the tokens priced with `[search.prices]`: at most
  TOKENS_IN_PER_SEARCH input tokens (the results are input tokens) and MAX_TOKENS output tokens per call.

The model steps that come with web search are counted too (`step_estimates`): `search_plan` when the run makes news
searches, `extract` when `[digest] extract_facts` is on. Each runs at most MAX_ATTEMPTS calls (one retry for an
invalid answer). A call of `claude_cli` stops at `max_budget_usd`. An API call is priced with the step's `[text]`
prices when they belong to its model (else the cost is unknown, as in the source finder estimate): its input is
what the step can really receive (`pipeline.digest.step_input_bound`: profile.md and the saved muted topics for
search_plan, the pages of the read stage for extract, capped at `max_input_tokens`), its output `max_output_tokens`
(reasoning tokens count against it). `codex_cli` reports no USD cost. `cost_usd` is the total: None when the
searches or a step have no known cost. The estimate is for the config's models: a model picked on the run page is
not counted, so the line names the model of each step.

The worst case is far above a usual run, so the run page and the Settings card show the last run's measured cost
of the same stages first (`last_run`, from `usage_by_stage` in its digest.json).
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from news_digest.config import Config, SearchConfig, TextConfig
from news_digest.pipeline.digest import step_input_bound
from news_digest.search import anthropic as anthropic_search
from news_digest.search import openrouter as openrouter_search
from news_digest.search.exa import EXA_SEARCH_USD
from news_digest.textgen.base import MAX_ATTEMPTS

# Input tokens of one search call at most, for the worst case: the live check of 2026-12-08 read 14,236 input
# tokens for one Anthropic search with 10 results; OpenRouter about 3,700 for 5 results.
TOKENS_IN_PER_SEARCH = 25_000
SEARCH_STAGES = ("search_plan", "web_search", "extract")  # the stages of usage_by_stage this estimate covers


@dataclass(frozen=True)
class StepEstimate:
    """The worst case of one model step that comes with web search (`search_plan` or `extract`)."""

    task: str
    method: str
    model: str | None
    calls: int
    cost_usd: float | None  # None: not known (no prices for this model, or codex_cli)
    note: str | None = None  # why the cost is not known

    def as_dict(self) -> dict:
        return {
            "task": self.task,
            "method": self.method,
            "model": self.model,
            "calls": self.calls,
            "cost_usd": self.cost_usd,
            "note": self.note,
        }


@dataclass(frozen=True)
class SearchEstimate:
    backend: str
    searches: int
    price_per_search: float | None
    search_cost_usd: float | None  # the searches alone
    steps: tuple[StepEstimate, ...] = ()
    notes: tuple[str, ...] = ()
    # The last run's measured cost of SEARCH_STAGES that ran: (stage, USD or None when not known)
    last_run: tuple[tuple[str, float | None], ...] = ()

    @property
    def last_run_cost_usd(self) -> float | None:
        """The last run's measured cost of those stages together; None when one is not known or none ran."""
        costs = [c for _, c in self.last_run]
        return None if not costs or any(c is None for c in costs) else sum(c for c in costs if c is not None)

    @property
    def last_run_label(self) -> str:
        """ "$0.050 (search_plan $0.001, web_search $0.045, extract $0.004)", or "" when no such stage ran."""
        if not self.last_run:
            return ""
        parts = ", ".join(f"{stage} {_usd(cost)}" for stage, cost in self.last_run)
        total = self.last_run_cost_usd
        return f"{_usd(total)} ({parts})" if total is not None else f"cost not fully known ({parts})"

    @property
    def steps_label(self) -> str:
        """The model steps and their models for a sentence: "", "the extract step on m", "the search_plan and
        extract steps on m", "the search_plan step on m1 and the extract step on m2"."""
        if not self.steps:
            return ""
        models = {s.model for s in self.steps}
        if len(models) == 1:
            names = " and ".join(s.task for s in self.steps)
            return f"the {names} step{'s' if len(self.steps) > 1 else ''} on {_model(self.steps[0])}"
        return " and ".join(f"the {s.task} step on {_model(s)}" for s in self.steps)

    @property
    def steps_cost_usd(self) -> float | None:
        """The model steps together; None when one of them has no known cost."""
        costs = [s.cost_usd for s in self.steps]
        return None if any(c is None for c in costs) else sum(c for c in costs if c is not None)

    @property
    def cost_usd(self) -> float | None:
        """Searches and model steps together; None when one part has no known cost."""
        steps = self.steps_cost_usd
        return None if self.search_cost_usd is None or steps is None else self.search_cost_usd + steps

    def as_dict(self) -> dict:
        return {
            "backend": self.backend,
            "searches": self.searches,
            "price_per_search": self.price_per_search,
            "search_cost_usd": self.search_cost_usd,
            "steps": [s.as_dict() for s in self.steps],
            "steps_cost_usd": self.steps_cost_usd,
            "cost_usd": self.cost_usd,
            "last_run": [{"stage": stage, "cost_usd": cost} for stage, cost in self.last_run],
            "last_run_cost_usd": self.last_run_cost_usd,
            "notes": list(self.notes),
        }


def _usd(cost: float | None) -> str:
    return f"${cost:.3f}" if cost is not None else "unknown"


def _model(step: StepEstimate) -> str:
    return step.model or step.method


def max_searches(cfg: SearchConfig) -> int:
    if not cfg.enabled:
        return 0
    return min(cfg.max_searches, cfg.news_searches + cfg.fallback_searches + cfg.context_searches)


def estimate(
    config: Config, last_digest: Mapping[str, Any] | None = None, muted_topics: Sequence[str] | None = None
) -> SearchEstimate:
    """The worst case of the web search part of one digest run: the searches and their model steps.
    `last_digest`: the digest.json of the last run, for its measured cost (`last_run`). `muted_topics`: the saved
    list, which search_plan reads (None: the most there can be)."""
    cfg = config.search
    if not cfg.enabled:
        return SearchEstimate("off", 0, None, 0.0, (), ("web search is off",))
    n, price, cost, notes = _searches(cfg)
    steps = step_estimates(config, muted_topics)
    notes += [s.note for s in steps if s.note]
    if steps:
        notes.append(
            "the model steps are counted at the input they can receive (capped at max_input_tokens) and "
            "max_output_tokens, with one retry; a run usually uses much less"
        )
    return SearchEstimate(cfg.backend, n, price, cost, steps, tuple(notes), last_run(last_digest))


def last_run(digest: Mapping[str, Any] | None) -> tuple[tuple[str, float | None], ...]:
    """The measured cost of SEARCH_STAGES in a digest.json (`usage_by_stage`), in that order."""
    stages = digest.get("usage_by_stage") if isinstance(digest, Mapping) else None
    if not isinstance(stages, Mapping):
        return ()
    out: list[tuple[str, float | None]] = []
    for stage in SEARCH_STAGES:
        usage = stages.get(stage)
        if isinstance(usage, Mapping):
            cost = usage.get("cost_usd")
            ok = isinstance(cost, int | float) and not isinstance(cost, bool)
            out.append((stage, float(cost) if ok else None))
    return tuple(out)


def web_steps(config: Config) -> tuple[str, ...]:
    """The model steps that come with web search in a run: `search_plan` when the budget allows a news search,
    `extract` when [digest] extract_facts is on (also the Writing card's worst case, `web.settings.worst_case`)."""
    cfg = config.search
    news = cfg.enabled and min(cfg.news_searches, cfg.max_searches) > 0
    return tuple(t for t, on in (("search_plan", news), ("extract", config.digest.extract_facts)) if on)


def step_estimates(config: Config, muted_topics: Sequence[str] | None = None) -> tuple[StepEstimate, ...]:
    tasks = web_steps(config)
    profile = _profile(config) if "search_plan" in tasks else ""

    def bound(task: str) -> Callable[[], int]:
        return lambda: step_input_bound(config, task, profile, muted_topics)

    return tuple(_step(task, config.text_for(task), bound(task)) for task in tasks)


def _profile(config: Config) -> str:
    try:
        return (config.data_dir / "profile.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _step(task: str, t: TextConfig, input_tokens: Callable[[], int]) -> StepEstimate:
    """`input_tokens`: the most input tokens one call can send (only computed for an API method with prices)."""

    def unknown(why: str) -> StepEstimate:
        return StepEstimate(task, t.method, t.model, MAX_ATTEMPTS, None, f"{task} step: cost unknown ({why})")

    if t.method == "claude_cli":
        return StepEstimate(task, t.method, t.model, MAX_ATTEMPTS, MAX_ATTEMPTS * t.max_budget_usd)
    if t.method == "codex_cli":
        return unknown("codex_cli reports no USD cost")
    if t.prices is None:
        return unknown(f"no prices for {t.model} in [text] or [text.tasks.{task}]")
    if t.prices.model != t.model:
        return unknown(f"the prices are for {t.prices.model}, not {t.model}")
    per_call = input_tokens() * t.prices.input + t.max_output_tokens * t.prices.output
    return StepEstimate(task, t.method, t.model, MAX_ATTEMPTS, MAX_ATTEMPTS * per_call / 1_000_000)


def _searches(cfg: SearchConfig) -> tuple[int, float, float | None, list[str]]:
    """The searches of a run at most, the price of one, their cost (None: unknown) and the notes."""
    n = max_searches(cfg)
    notes: list[str] = []
    if cfg.backend == "exa":
        price = cfg.price_usd if cfg.price_usd is not None else EXA_SEARCH_USD
        notes.append("the job log shows the cost Exa reports")
        return n, price, n * price, notes
    if cfg.backend == "openrouter":
        price = cfg.price_usd if cfg.price_usd is not None else EXA_SEARCH_USD
        out_tokens = openrouter_search.MAX_TOKENS
    else:
        price = cfg.price_usd if cfg.price_usd is not None else anthropic_search.ANTHROPIC_SEARCH_USD
        out_tokens = anthropic_search.MAX_TOKENS
    cost: float | None = n * price
    p = cfg.prices
    if p is not None and p.model == cfg.model:
        cost = (cost or 0.0) + n * (TOKENS_IN_PER_SEARCH * p.input + out_tokens * p.output) / 1_000_000
        notes.append(f"tokens counted as at most {TOKENS_IN_PER_SEARCH} in and {out_tokens} out per search")
    elif cfg.backend == "anthropic":
        cost = None
        notes.append("cost unknown: the search results are input tokens of the model (set [search.prices])")
    else:
        cost = None  # the searches alone are not an upper limit: the model tokens are not counted
        notes.append(
            "cost unknown: the model tokens are not counted (set [search.prices]); OpenRouter reports "
            "the real cost after the run"
        )
    return n, price, cost, notes
