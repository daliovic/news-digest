"""The worst case of one source finder job, shown before it starts (spec section 10). Local: no network call.

A job usually makes at most MAX_ATTEMPTS calls (the first try and one retry for invalid output). The retries of a
provider error (HTTP 429, 5xx) raise that to MAX_CALLS: the `retry_*` fields. Those failed calls are usually not
billed, but one may be (a `claude` run that fails after its turns, a paused search whose continuation fails, a
connection reset while reading the answer), so the retry bound counts them in full and the overrun check uses it.
`claude_cli` stops each call at `max_budget_usd`, a real cap. The API methods have no spend cap: their worst case
is the configured token limits (search results come back as input tokens, which the provider does not cap at
`max_input_tokens`), priced with `[source_finder.prices]` when they belong to its model, plus `search_max_uses`
searches per call at `search_price_usd` when it is set (`openai_compat` without it: Exa's price, 0.007 USD plus
0.001 USD per result above 10). `openai_compat` (OpenRouter) runs a tool loop inside one call: up to
`search_max_uses` + 1 model turns, each with its own input and output, so its token limits count once per turn.
"""

from dataclasses import dataclass

from news_digest.config import SourceFinderConfig
from news_digest.textgen.base import MAX_ATTEMPTS, MAX_CALLS, Usage
from news_digest.textgen.openai_compat import exa_search_price, model_turns


@dataclass(frozen=True)
class FinderEstimate:
    method: str
    model: str
    calls: int
    turns_per_call: int  # model turns in one call at most (OpenRouter's tool loop; 1 for the other methods)
    tokens: int | None  # None for claude_cli (its cap is the budget)
    searches: int  # searches assumed at most (OpenRouter: not capped by the app)
    cost_usd: float | None  # None when it cannot be computed
    notes: tuple[str, ...] = ()

    # The same with the retries of a provider error: every number scales with the calls.
    @property
    def retry_calls(self) -> int:
        return MAX_CALLS

    @property
    def retry_tokens(self) -> int | None:
        return None if self.tokens is None else self.tokens * MAX_CALLS // self.calls

    @property
    def retry_searches(self) -> int:
        return self.searches * MAX_CALLS // self.calls

    @property
    def retry_cost_usd(self) -> float | None:
        return None if self.cost_usd is None else self.cost_usd * MAX_CALLS / self.calls

    def as_dict(self) -> dict:
        return {
            "method": self.method,
            "model": self.model,
            "calls": self.calls,
            "turns_per_call": self.turns_per_call,
            "tokens": self.tokens,
            "searches": self.searches,
            "cost_usd": self.cost_usd,
            "retry_calls": self.retry_calls,
            "retry_tokens": self.retry_tokens,
            "retry_searches": self.retry_searches,
            "retry_cost_usd": self.retry_cost_usd,
            "notes": list(self.notes),
        }


def estimate(finder: SourceFinderConfig) -> FinderEstimate:
    t = finder.text
    searches = MAX_ATTEMPTS * finder.search_max_uses
    if t.method == "claude_cli":
        return FinderEstimate(
            t.method,
            t.model,
            MAX_ATTEMPTS,
            1,
            None,
            searches,
            MAX_ATTEMPTS * t.max_budget_usd,
            (f"claude stops each call at max_budget_usd ({t.max_budget_usd:g} USD); a subscription login may not be "
             "billed in USD at all",),
        )  # fmt: skip
    turns = model_turns(finder.search_max_uses) if t.method == "openai_compat" else 1
    tokens_in = MAX_ATTEMPTS * turns * t.max_input_tokens
    tokens_out = MAX_ATTEMPTS * turns * t.max_output_tokens
    notes = ["the token count is the configured limit; search results are input tokens the provider does not cap"]
    if t.method == "openai_compat":
        notes.append(
            f"OpenRouter runs up to {turns} model turns in one call (one per search, then the answer); each turn "
            "reads the whole context again and may write up to max_output_tokens, reasoning tokens included"
        )
        notes.append("the job log shows the cost OpenRouter reports")
        notes.append(
            f"OpenRouter runs at most {finder.search_max_uses} searches per call (a model can ask for more, and the "
            "count OpenRouter reports may include them); the app makes no further call once the searches reach "
            f"{searches}, but it cannot stop a call that has started"
        )
    if t.method == "anthropic_compat":
        notes.append(
            "a paused search is continued (at most 3 times) and each continuation sends the whole context again, "
            "so one call can read its input several times"
        )
    cost: float | None = None
    search_price = search_price_of(finder)
    if t.prices is None:
        notes.append("cost unknown (no [source_finder.prices])")
    elif t.prices.model != t.model:
        notes.append(f"cost unknown ([source_finder.prices] is for {t.prices.model}, not {t.model})")
    else:
        cost = (tokens_in * t.prices.input + tokens_out * t.prices.output) / 1_000_000
        if search_price is not None:
            cost += searches * search_price
        else:
            notes.append("web searches not counted (no search_price_usd)")
    return FinderEstimate(t.method, t.model, MAX_ATTEMPTS, turns, tokens_in + tokens_out, searches, cost, tuple(notes))


def search_price_of(finder: SourceFinderConfig) -> float | None:
    """USD per web search: `search_price_usd` when set; for openai_compat, else Exa's price (the engine is fixed)."""
    if finder.search_price_usd is not None:
        return finder.search_price_usd
    if finder.text.method == "openai_compat":
        return exa_search_price(finder.search_max_results)
    return None


def overruns(est: FinderEstimate, usage: Usage, cost_usd: float | None, max_output_tokens: int) -> list[str]:
    """What the job really used beyond the worst case it showed, with the provider retries (the `retry_*` bound):
    one line per overrun (empty when none). The provider should make these impossible; a line here means the worst
    case was not a real limit."""
    lines = []
    if usage.web_searches > est.retry_searches:
        lines.append(f"{usage.web_searches} web searches, more than the cap of {est.retry_searches}")
    if est.tokens is not None:
        out_cap = est.retry_calls * est.turns_per_call * max_output_tokens
        if usage.output_tokens > out_cap:
            lines.append(f"{usage.output_tokens} output tokens, more than the limit of {out_cap}")
    worst = est.retry_cost_usd
    if cost_usd is not None and worst is not None and cost_usd > worst:
        lines.append(f"cost {cost_usd:.4f} USD, more than the worst case of {worst:.4f} USD")
    return lines
