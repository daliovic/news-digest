"""The worst case of one source finder job, shown before it starts (spec section 10). Local: no network call.

A job makes at most MAX_ATTEMPTS calls (the first try and one retry). `claude_cli` stops each call at
`max_budget_usd`, a real cap. The API methods have no spend cap: their worst case is the configured token limits
(search results come back as input tokens, which the provider does not cap at `max_input_tokens`), priced with
`[source_finder.prices]` when they belong to its model, plus `search_max_uses` searches per call at
`search_price_usd` when it is set. `openai_compat` (OpenRouter) runs a tool loop inside one call: up to
`search_max_uses` + 1 model turns, each with its own input and output, so its token limits count once per turn.
"""

from dataclasses import dataclass

from news_digest.config import SourceFinderConfig
from news_digest.textgen.base import MAX_ATTEMPTS
from news_digest.textgen.openai_compat import model_turns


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

    def as_dict(self) -> dict:
        return {
            "method": self.method,
            "model": self.model,
            "calls": self.calls,
            "turns_per_call": self.turns_per_call,
            "tokens": self.tokens,
            "searches": self.searches,
            "cost_usd": self.cost_usd,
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
    if t.method == "anthropic_compat":
        notes.append(
            "a paused search is continued (at most 3 times) and each continuation sends the whole context again, "
            "so one call can read its input several times"
        )
    cost: float | None = None
    if t.prices is None:
        notes.append("cost unknown (no [source_finder.prices])")
    elif t.prices.model != t.model:
        notes.append(f"cost unknown ([source_finder.prices] is for {t.prices.model}, not {t.model})")
    else:
        cost = (tokens_in * t.prices.input + tokens_out * t.prices.output) / 1_000_000
        if finder.search_price_usd is not None:
            cost += searches * finder.search_price_usd
        else:
            notes.append("web searches not counted (no search_price_usd)")
    return FinderEstimate(t.method, t.model, MAX_ATTEMPTS, turns, tokens_in + tokens_out, searches, cost, tuple(notes))
