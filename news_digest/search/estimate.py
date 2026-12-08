"""The worst case of the web searches of one digest run (spec section 11), shown before a run. Local: no network.

A run makes at most `min(max_searches, news_searches + fallback_searches + context_searches)` searches
(`SearchBudget` counts each call before it is made). Each costs:
- exa: `price_usd`, else Exa's "auto" price (the results asked for are at most 10, all included);
- openrouter: `price_usd`, else Exa's price through OpenRouter, plus the tokens of the model call (OpenRouter
  reports the real cost after the run). Without `[search.prices]` the cost is None (unknown), as the tokens are
  not counted and the searches alone are not an upper limit;
- anthropic: `price_usd`, else $10 per 1,000 searches, plus the tokens priced with `[search.prices]`: at most
  TOKENS_IN_PER_SEARCH input tokens (the results are input tokens) and MAX_TOKENS output tokens per call.
The `search_plan` and `extract` model steps are text steps like `rank` (their limits are in `[text]`).
"""

from dataclasses import dataclass

from news_digest.config import SearchConfig
from news_digest.search import anthropic as anthropic_search
from news_digest.search import openrouter as openrouter_search
from news_digest.search.exa import EXA_SEARCH_USD

# Input tokens of one search call at most, for the worst case: the live check of 2026-12-08 read 14,236 input
# tokens for one Anthropic search with 10 results; OpenRouter about 3,700 for 5 results.
TOKENS_IN_PER_SEARCH = 25_000


@dataclass(frozen=True)
class SearchEstimate:
    backend: str
    searches: int
    price_per_search: float | None
    cost_usd: float | None
    notes: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "backend": self.backend,
            "searches": self.searches,
            "price_per_search": self.price_per_search,
            "cost_usd": self.cost_usd,
            "notes": list(self.notes),
        }


def max_searches(cfg: SearchConfig) -> int:
    if not cfg.enabled:
        return 0
    return min(cfg.max_searches, cfg.news_searches + cfg.fallback_searches + cfg.context_searches)


def estimate(cfg: SearchConfig) -> SearchEstimate:
    n = max_searches(cfg)
    if not cfg.enabled:
        return SearchEstimate("off", 0, None, 0.0, ("web search is off",))
    notes: list[str] = []
    if cfg.backend == "exa":
        price = cfg.price_usd if cfg.price_usd is not None else EXA_SEARCH_USD
        notes.append("the job log shows the cost Exa reports")
        return SearchEstimate(cfg.backend, n, price, n * price, tuple(notes))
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
    return SearchEstimate(cfg.backend, n, price, cost, tuple(notes))
