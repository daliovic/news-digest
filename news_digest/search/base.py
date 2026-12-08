"""The web search interface of a digest run (spec section 11, architecture 3.9).

A `Backend` runs one search: `search(query, since=..., max_results=..., cancel=...)` returns a `SearchResult` with
the hits (URL, title, publish time when the backend gives one, a short snippet) and the `Usage` of that search
(searches billed and their cost). The backends are `exa.ExaSearch` (Exa's /search, its own key),
`openrouter.OpenRouterSearch` and `anthropic.AnthropicSearch` (a model with the provider's web search server tool
and nothing else, one search per call), and `fake.FakeSearch` for tests.

`SearchBudget` holds a run to its budget: `[search] max_searches` for the whole run and one cap per use
(`news`, `fallback`, `context`). It counts every call as at least one search, before the call, so a run can never
make more calls than the budget. It adds up the cost and keeps a log of the queries for `digest.json`.

Search results are untrusted data like feed items: `clean_hits` strips HTML, control and bidi characters, caps
titles and snippets, keeps only http(s) URLs, and drops repeats. Pages are only ever fetched through the SSRF guard
(`pipeline.articles`).
"""

import datetime as dt
import re
import threading
import urllib.parse
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import NamedTuple, Protocol

from news_digest.config import SearchConfig
from news_digest.pipeline.fetch import DESC_CHARS, TITLE_CHARS, clean, normalize_url, safe_url
from news_digest.textgen.base import ZERO_USAGE, OnEvent, TextGenError, Usage

USES = ("news", "fallback", "context")
QUERY_CHARS = 200  # a query is cut to this (it goes to a third-party search provider)


@dataclass(frozen=True)
class Hit:
    url: str
    title: str
    published: dt.datetime | None = None  # aware UTC; None when the backend gives no date
    snippet: str = ""
    exact: bool = True  # False when `published` is only known to the day ("1 day ago", "April 30, 2025")

    @property
    def host(self) -> str:
        return host_of(self.url)


@dataclass(frozen=True)
class SearchResult:
    hits: tuple[Hit, ...]
    usage: Usage  # web_searches: the searches billed; cost_usd: None when not known


class SearchError(TextGenError):
    """One search failed. `usage` holds what the failed call was billed (a model call may be billed)."""

    def __init__(self, message: str, usage: Usage = ZERO_USAGE):
        super().__init__(message)
        self.usage = usage


class Backend(Protocol):
    name: str

    def search(
        self, query: str, *, since: dt.datetime | None, max_results: int, cancel: threading.Event
    ) -> SearchResult: ...


def host_of(url: str) -> str:
    """The host of a URL without "www.", lower case ("" when it has none)."""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def clean_query(query: str) -> str:
    return clean(query, QUERY_CHARS)


def clean_hits(hits: Iterable[Hit]) -> tuple[Hit, ...]:
    """Untrusted search results made safe: text cleaned and capped, http(s) URLs only, repeats dropped."""
    out: list[Hit] = []
    seen: set[str] = set()
    for h in hits:
        url = safe_url(h.url)
        title = clean(h.title, TITLE_CHARS)
        if not url or not title or not host_of(url):
            continue
        key = normalize_url(url)
        if key in seen:
            continue
        seen.add(key)
        published = h.published.astimezone(dt.UTC) if h.published is not None else None
        out.append(Hit(url, title, published, clean(h.snippet, DESC_CHARS), h.exact))
    return tuple(out)


# --- dates ---------------------------------------------------------------------------------------------------

AGE = re.compile(r"^\s*(\d{1,4})\s+(minute|hour|day|week|month|year)s?\s+ago\s*$", re.IGNORECASE)
AGE_HOURS = {"minute": 1 / 60, "hour": 1, "day": 24, "week": 24 * 7, "month": 24 * 30, "year": 24 * 365}
DATE_FORMATS = ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%Y-%m-%d")
DAY = dt.timedelta(days=1)


class PageAge(NamedTuple):
    when: dt.datetime | None  # aware UTC; None when unknown
    exact: bool  # False when `when` is only known to the day: it can be off by up to one day either way


def parse_age(text: str | None, now: dt.datetime) -> PageAge:
    """A backend's page age as a UTC time: "11 days ago", "April 30, 2025", an ISO date.

    "N days ago" (or weeks, months, years) gives `now` minus N days, and a date with no time gives its midnight
    UTC: both are only known to the day, so `exact` is False. Minutes, hours and a full ISO time are exact."""
    if not text or not isinstance(text, str):
        return PageAge(None, False)
    m = AGE.match(text)
    if m:
        unit = m[2].lower()
        when = now.astimezone(dt.UTC) - dt.timedelta(hours=int(m[1]) * AGE_HOURS[unit])
        return PageAge(when, unit in ("minute", "hour"))
    value = text.strip()
    try:
        when = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        pass
    else:
        exact = "T" in value or " " in value  # "2026-12-07" alone is a day
        return PageAge(when.astimezone(dt.UTC) if when.tzinfo else when.replace(tzinfo=dt.UTC), exact)
    for fmt in DATE_FORMATS:
        try:
            return PageAge(dt.datetime.strptime(value, fmt).replace(tzinfo=dt.UTC), False)
        except ValueError:
            continue
    return PageAge(None, False)


def in_window(published: dt.datetime | None, since: dt.datetime, now: dt.datetime) -> bool:
    """True for a time inside [since, now + 1 h] (a little room for clocks and time zones)."""
    if published is None:
        return False
    return since <= published <= now + dt.timedelta(hours=1)


# --- budget --------------------------------------------------------------------------------------------------


@dataclass
class LogEntry:
    use: str
    query: str
    results: int = 0
    error: str | None = None

    def as_dict(self) -> dict:
        out: dict = {"use": self.use, "query": self.query, "results": self.results}
        if self.error:
            out["error"] = self.error
        return out


@dataclass
class SearchBudget:
    """The searches of one run, held to `[search]` caps (module docstring). Never raises for a failed search: it
    logs a warning and returns no hits, so a search problem never fails a digest run."""

    backend: Backend
    cfg: SearchConfig
    on_event: OnEvent = field(default=lambda e: None)
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(USES, 0))
    usage: Usage = field(default_factory=lambda: Usage(0, 0, 0.0))
    log: list[LogEntry] = field(default_factory=list)

    def cap(self, use: str) -> int:
        return {"news": self.cfg.news_searches, "fallback": self.cfg.fallback_searches,
                "context": self.cfg.context_searches}[use]  # fmt: skip

    @property
    def used(self) -> int:
        return sum(self.counts.values())

    def left(self, use: str) -> int:
        return max(0, min(self.cap(use) - self.counts[use], self.cfg.max_searches - self.used))

    def search(
        self, use: str, query: str, *, since: dt.datetime | None, cancel: threading.Event
    ) -> tuple[Hit, ...] | None:
        """Run one search for `use`. None when the budget has no search left for it (nothing is called)."""
        if use not in USES:
            raise ValueError(f"unknown search use: {use}")
        if self.left(use) <= 0:
            return None
        query = clean_query(query)
        entry = LogEntry(use, query)
        self.log.append(entry)
        if not query:
            entry.error = "empty query"
            return ()
        self.counts[use] += 1  # counted before the call: a call that fails may still be billed
        self.on_event({"type": "detail", "task": "search", "detail": f"{use} search: {query}"})
        try:
            result = self.backend.search(query, since=since, max_results=self.cfg.results_per_search, cancel=cancel)
        except SearchError as e:
            self.usage = self.usage + e.usage
            self._extra(e.usage.web_searches, use)
            entry.error = str(e)
            self.on_event({"type": "warning", "message": f"web search ({use}) failed: {e}"})
            return ()
        self.usage = self.usage + result.usage
        self._extra(result.usage.web_searches, use)
        hits = clean_hits(result.hits)
        entry.results = len(hits)
        return hits

    def _extra(self, reported: int, use: str) -> None:
        """A call that reports more than one search (a provider that ignored max_uses) counts them all."""
        if reported > 1:
            self.counts[use] += reported - 1
            self.on_event({"type": "warning", "message": f"one web search call ({use}) reported {reported} searches"})

    def summary(self) -> dict:
        """The `search` block of digest.json."""
        return {
            "backend": self.cfg.backend,
            "searches": self.used,
            "by_use": dict(self.counts),
            "cost_usd": self.usage.cost_usd,
            "input_tokens": self.usage.input_tokens,
            "output_tokens": self.usage.output_tokens,
            "queries": [e.as_dict() for e in self.log],
        }


BackendFactory = Callable[[SearchConfig], Backend]
