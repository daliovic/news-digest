"""A fake search backend for tests: canned hits per query, and a record of every call."""

import datetime as dt
import threading
from collections.abc import Callable, Mapping, Sequence

from news_digest.search.base import Hit, SearchError, SearchResult
from news_digest.textgen.base import Usage


class FakeSearch:
    """`results` maps a query (or "*" for any other) to its hits, or to a SearchError to raise. Each search costs
    `price` and counts one search."""

    name = "fake"

    def __init__(
        self,
        results: Mapping[str, Sequence[Hit] | SearchError] | Callable[[str], Sequence[Hit]] | None = None,
        price: float | None = 0.007,
    ):
        self.results = results or {}
        self.price = price
        self.calls: list[dict] = []

    def search(
        self, query: str, *, since: dt.datetime | None, max_results: int, cancel: threading.Event
    ) -> SearchResult:
        self.calls.append({"query": query, "since": since, "max_results": max_results})
        found = self.results(query) if callable(self.results) else self.results.get(query, self.results.get("*", ()))
        if isinstance(found, SearchError):
            raise found
        return SearchResult(tuple(found)[:max_results], Usage(0, 0, self.price, 1))
