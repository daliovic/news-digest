"""Web search for the digest run (spec section 11): the backends, the run budget and the worst case."""

from collections.abc import Mapping

from news_digest.config import Config
from news_digest.search.base import Backend


def backend_for(cfg: Config, environ: Mapping[str, str] | None = None) -> Backend | None:
    """The configured backend, or None when `[search] backend` is "off"."""
    s = cfg.search
    if s.backend == "exa":
        from news_digest.search.exa import ExaSearch

        return ExaSearch(s, environ=environ)
    if s.backend == "openrouter":
        from news_digest.search.openrouter import OpenRouterSearch

        return OpenRouterSearch(s, environ=environ)
    if s.backend == "anthropic":
        from news_digest.search.anthropic import AnthropicSearch

        return AnthropicSearch(s, timezone=cfg.timezone, environ=environ)
    return None
