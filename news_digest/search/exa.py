"""Exa's search API with its own key (spec section 11): `POST {base}/search`, key in `x-api-key`.

Body: `query`, `type: "auto"`, `category: "news"`, `numResults`, `startPublishedDate` (ISO 8601 UTC, when the use
has a window), `excludeDomains` (`[search] blocked_domains`) and `userLocation` (`[search] country`). No
`contents`: the app reads the pages itself through the SSRF guard. Each result has `url`, `title` and
`publishedDate` (an estimate from the page, ISO 8601 UTC, or missing). The cost is `costDollars.total` of the
answer when it is a number, else `[search] price_usd`, else EXA_SEARCH_USD (Exa's "auto" price, 10 results
included).

Docs: https://exa.ai/docs/reference/search (read 2026-12-08). No Exa key was available while this was built: the
request and answer shapes come from the docs and are tested with recorded fixtures only.
"""

import datetime as dt
import threading
from collections.abc import Mapping
from typing import Any

from news_digest.config import SearchConfig
from news_digest.search.base import Hit, SearchError, SearchResult, parse_age
from news_digest.textgen.base import TextGenError, Usage
from news_digest.textgen.http_api import (
    HttpTransport,
    Redactor,
    Transport,
    base_headers,
    host_of,
    json_body,
    load_key,
    parse_json,
    raise_for_status,
)

EXA_SEARCH_USD = 0.007  # one "auto" search with up to 10 results (https://exa.ai/pricing, read 2026-12-08)


def request_body(query: str, since: dt.datetime | None, max_results: int, cfg: SearchConfig) -> dict[str, Any]:
    body: dict[str, Any] = {"query": query, "type": "auto", "category": "news", "numResults": max_results}
    if since is not None:
        body["startPublishedDate"] = since.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    if cfg.blocked_domains:
        body["excludeDomains"] = list(cfg.blocked_domains)
    if cfg.country:
        body["userLocation"] = cfg.country
    return body


class ExaSearch:
    name = "exa"

    def __init__(self, cfg: SearchConfig, transport: Transport | None = None, environ: Mapping[str, str] | None = None):
        self.cfg = cfg
        self.transport = transport or HttpTransport()
        self.environ = environ

    def search(
        self, query: str, *, since: dt.datetime | None, max_results: int, cancel: threading.Event
    ) -> SearchResult:
        base = self.cfg.url
        try:
            key = load_key(self.cfg, self.environ)
            if not key:
                raise SearchError("Exa needs an API key (set api_key_name, api_key_file or api_key_env in [search])")
            redact = Redactor(key)
            where = f"search: {host_of(base)}"
            headers = base_headers({"Content-Type": "application/json", "x-api-key": key})
            body = json_body(request_body(query, since, max_results, self.cfg))
            response = self.transport.request(
                "POST", f"{base}/search", headers, body, self.cfg.timeout_s, cancel, redact
            )
            raise_for_status(response, where, redact)
            data = parse_json(response, where, redact)
        except SearchError:
            raise
        except TextGenError as e:
            raise SearchError(str(e)) from None
        return SearchResult(parse_hits(data), Usage(0, 0, _cost(data, self.cfg.price_usd or EXA_SEARCH_USD), 1))


def parse_hits(data: Any) -> tuple[Hit, ...]:
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise SearchError("search: the Exa answer has no results list")
    hits = []
    now = dt.datetime.now(dt.UTC)
    for r in results:
        if not isinstance(r, dict) or not isinstance(r.get("url"), str):
            continue
        title = r.get("title") if isinstance(r.get("title"), str) else ""
        published = parse_age(r.get("publishedDate"), now) if isinstance(r.get("publishedDate"), str) else None
        snippet = ""
        highlights = r.get("highlights")
        if isinstance(highlights, list) and highlights and isinstance(highlights[0], str):
            snippet = highlights[0]
        hits.append(Hit(r["url"], title or "", published, snippet))
    return tuple(hits)


def _cost(data: Any, default: float) -> float:
    cost = data.get("costDollars") if isinstance(data, dict) else None
    total = cost.get("total") if isinstance(cost, dict) else None
    if isinstance(total, int | float) and not isinstance(total, bool) and total >= 0:
        return float(total)
    return default
