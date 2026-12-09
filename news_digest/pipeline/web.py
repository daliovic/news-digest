"""What a digest run does with web search and the extraction step (spec section 11, architecture 3.4).

Three uses, all held to one `search.base.SearchBudget`:

1. **News** (`news_items`, after the fetch stage): the `search_plan` model step writes at most `news_searches`
   queries (one per area), each runs once with the run window as `since`. A hit becomes a raw.json item
   (`ref` "sN", `source` WEB_SOURCE, `outlet` its host, `section` the query's area, `via_search` true) only when its
   publish time is inside the window: the time the backend gives, else the time the page declares (read through
   the SSRF guard). A hit with no known time, a URL already in raw.json, or a muted source or outlet is dropped.
   The items then join the same clustering and ranking as feed items.
   A backend time known only to the day is written as a date with no time ("2026-12-08"), so the page never shows
   it as a time of day.
2. **Fallback** (`fallback_pages`, in the read stage): a top story whose article is a paywall, a Google News link,
   failed, or read `ok` with less than SHORT_TEXT_CHARS of text (a menu or a stub, not an article) gets one search
   with its title (since FALLBACK_DAYS): first the stories with no text (paywall, Google News link, failed) in top
   order, then the short `ok` pages, so a short brief never takes the search of a story with nothing. The backends
   without a date filter ignore `since`, so a hit or a page dated before it is skipped, and the hits whose title
   shares at least CLOSE_WORDS words with the story title are tried first. The first other outlet's page that
   reads `ok` (and is not old) is added to the article as a `fallback` page.
3. **Context** (`context_pages`, in the read stage): the top stories the radio uses get one search each (since
   CONTEXT_DAYS) while the budget lasts, first the stories without text of their own (no fallback page, then a
   fallback page only), then the others, best first within each group; up to CONTEXT_PAGES pages of outlets the
   story does not have yet are added as `context` pages.

The `extract` model step (`extract_inputs`, `apply_facts`) then reads every page (articles read `ok` and the added
pages) and writes key facts per page and whether the page reports the story (`same_story`). An added page is kept
only when the step says it reports the same story, so fallback and context run only with `[digest] extract_facts`.

Pages are untrusted data: the text was cleaned by `articles.page_text`, facts are checked by `validate.check_extract`
and folded again here.
"""

import datetime as dt
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from news_digest.pipeline.articles import ARTICLE_TEXT_CHARS, ARTICLE_WORKERS, PageRead, is_google_news
from news_digest.pipeline.cluster import title_words
from news_digest.pipeline.fetch import fold, iso_minutes, normalize_url
from news_digest.pipeline.validate import FACT_CHARS, MAX_FACTS
from news_digest.search.base import DAY, Hit, SearchBudget, host_of, in_window

WEB_SOURCE = "Web search"  # the `source` of search items (mute it to drop every search item)
FALLBACK_DAYS = 7
CONTEXT_DAYS = 3
CONTEXT_PAGES = 2  # other outlets read per context search
FALLBACK_TRIES = 3  # pages tried per fallback search, until one reads ok
NEEDS_FALLBACK = ("paywall", "feed_only", "failed")
SHORT_TEXT_CHARS = 1_000  # an `ok` article with less text than this is a menu or a stub: it gets a fallback too
# Title words a fallback hit must share with the story to be tried before the engine's order. One shared word is
# often a country or a generic word ("Tunisie", accents and Arabic prefixes make others miss), so it does not count.
CLOSE_WORDS = 2

ReadPage = Callable[[str], PageRead]


# --- 1. news ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Query:
    area: str
    query: str


def plan_queries(data: Mapping[str, Any], area_ids: Sequence[str], limit: int) -> list[Query]:
    """The first query of each configured area, in answer order, at most `limit`."""
    out: list[Query] = []
    seen: set[str] = set()
    for entry in data.get("queries", []):
        area, query = entry.get("area"), fold(str(entry.get("query") or ""))
        if area in area_ids and area not in seen and query:
            seen.add(area)
            out.append(Query(area, query))
    return out[:limit]


def news_items(
    budget: SearchBudget,
    queries: Sequence[Query],
    raw: Mapping[str, Any],
    *,
    since: dt.datetime,
    now: dt.datetime,
    read_page: ReadPage,
    muted: Iterable[str],
    cancel: threading.Event,
) -> tuple[list[dict], list[str]]:
    """Run the news queries and return the new raw.json items (refs s1, s2, ...) and the warnings."""
    known = {normalize_url(str(i.get("url"))) for i in raw.get("items", []) if i.get("url")}
    muted_names = {m.lower() for m in muted}
    if WEB_SOURCE.lower() in muted_names:
        return [], []
    found: list[tuple[Query, Hit]] = []
    for q in queries:
        if cancel.is_set():
            break
        hits = budget.search("news", q.query, since=since, cancel=cancel)
        if hits is None:
            break
        for h in hits:
            key = normalize_url(h.url)
            if key in known or h.host in muted_names or is_google_news({"url": h.url}):
                continue
            known.add(key)
            found.append((q, h))
    dated = _dates(found, read_page, since, now, cancel)
    items: list[dict] = []
    dropped = 0
    for (q, h), (published, exact) in zip(found, dated, strict=True):
        if published is None or not in_window(published, since, now):
            dropped += 1
            continue
        item = {
            "ref": f"s{len(items) + 1}",
            "section": q.area,
            "source": WEB_SOURCE,
            "outlet": h.host,
            "title": h.title,
            "url": h.url,
            "published": iso_minutes(published) if exact else published.date().isoformat(),
            "via_search": True,
        }
        if h.snippet:
            item["desc"] = h.snippet
        items.append(item)
    warnings = []
    if dropped:
        warnings.append(f"web search: {dropped} result(s) left out (no publish time inside the run window)")
    return items, warnings


def _dates(
    found: Sequence[tuple[Query, Hit]],
    read_page: ReadPage,
    since: dt.datetime,
    now: dt.datetime,
    cancel: threading.Event,
) -> list[tuple[dt.datetime | None, bool]]:
    """The publish time of each hit and whether it is exact: the backend's when it is surely inside the window,
    else the page's (exact).

    A backend time known only to the day ("1 day ago") can be off by a day: near the start of the window the page
    is read, so a page 24 to 47 hours old is not taken as new."""

    def one(pair: tuple[Query, Hit]) -> tuple[dt.datetime | None, bool]:
        hit = pair[1]
        surely_in = hit.published is not None and (hit.exact or hit.published - DAY >= since)
        if surely_in and in_window(hit.published, since, now):
            return hit.published, hit.exact
        if hit.published is not None and hit.published < since - dt.timedelta(days=2):
            return hit.published, hit.exact  # clearly old: no page read needed
        if cancel.is_set():
            return None, True
        return read_page(hit.url).published, True

    with ThreadPoolExecutor(max_workers=ARTICLE_WORKERS) as pool:
        return list(pool.map(one, found))


# --- 2 and 3. fallback and context pages ------------------------------------------------------------------------


@dataclass(frozen=True)
class Story:
    """A top story as the read stage sees it: its cluster id, title, the hosts of its links and its article."""

    id: str
    title: str
    hosts: frozenset[str]
    article: dict  # the articles.json entry (changed in place: `more` pages are added)


def has_text(article: Mapping[str, Any]) -> bool:
    """True when the article was read `ok` with at least SHORT_TEXT_CHARS of text."""
    return article.get("status") == "ok" and len(str(article.get("text") or "")) >= SHORT_TEXT_CHARS


def needs_fallback(article: Mapping[str, Any]) -> bool:
    """A paywall, a Google News link, a failed read, or an `ok` read with too little text."""
    return article.get("status") in NEEDS_FALLBACK or (article.get("status") == "ok" and not has_text(article))


def fallback_pages(
    budget: SearchBudget, stories: Sequence[Story], *, now: dt.datetime, read_page: ReadPage, cancel: threading.Event
) -> None:
    """For each story without text, one search and the first other outlet's page that reads ok and is not older
    than FALLBACK_DAYS: first the stories with no text at all (NEEDS_FALLBACK), then the short `ok` pages, each in
    top order. Stops only when the fallback budget is used up (or the run is cancelled)."""
    since = now - dt.timedelta(days=FALLBACK_DAYS)
    none = [s for s in stories if s.article.get("status") in NEEDS_FALLBACK]
    short = [s for s in stories if needs_fallback(s.article) and s.article.get("status") not in NEEDS_FALLBACK]
    for story in [*none, *short]:
        if cancel.is_set():
            return
        hits = budget.search("fallback", story.title, since=since, cancel=cancel)
        if hits is None:
            return  # no fallback search left
        skip = story.hosts | {host_of(str(story.article.get("url") or ""))}
        candidates = [
            h for h in hits if h.host not in skip and not is_google_news({"url": h.url}) and not _old_hit(h, since)
        ]
        for h in _closest_first(story.title, candidates)[:FALLBACK_TRIES]:
            page = read_page(h.url)
            if page.status == "ok" and not (page.published is not None and page.published < since):
                _add(story.article, "fallback", h, page)
                break


def _old_hit(hit: Hit, since: dt.datetime) -> bool:
    """The backend dates the hit before `since` (a date known only to the day gets one day of room)."""
    if hit.published is None:
        return False
    return hit.published < (since if hit.exact else since - DAY)


def _closest_first(title: str, hits: Sequence[Hit]) -> list[Hit]:
    """The hits whose title shares the most words with `title` first, counting only CLOSE_WORDS or more shared
    words; the search order among equals (and for every hit that shares fewer)."""
    words = title_words(title)

    def shared(h: Hit) -> int:
        n = len(words & title_words(h.title))
        return n if n >= CLOSE_WORDS else 0

    return sorted(hits, key=lambda h: -shared(h))


def context_order(stories: Sequence[Story]) -> list[Story]:
    """The stories without text of their own first (no fallback page, then a fallback page only), then the
    others; best first within each group (the order given)."""

    def group(s: Story) -> int:
        if has_text(s.article):
            return 2
        return 1 if any(m.get("use") == "fallback" for m in s.article.get("more", [])) else 0

    return sorted(stories, key=group)


def context_pages(
    budget: SearchBudget, stories: Sequence[Story], *, now: dt.datetime, read_page: ReadPage, cancel: threading.Event
) -> None:
    """For the top stories (`context_order`), one search each and up to CONTEXT_PAGES pages of new outlets."""
    for story in context_order(stories):
        if cancel.is_set():
            return
        hits = budget.search("context", story.title, since=now - dt.timedelta(days=CONTEXT_DAYS), cancel=cancel)
        if hits is None:
            return
        have = set(story.hosts) | {host_of(str(m.get("url") or "")) for m in story.article.get("more", [])}
        have.add(host_of(str(story.article.get("url") or "")))
        candidates = []
        for h in hits:
            if h.host not in have and not is_google_news({"url": h.url}):
                have.add(h.host)
                candidates.append(h)
        with ThreadPoolExecutor(max_workers=ARTICLE_WORKERS) as pool:
            pages = list(pool.map(lambda h: read_page(h.url), candidates[: CONTEXT_PAGES * 2]))
        added = 0
        for h, page in zip(candidates, pages, strict=False):
            if page.status == "ok" and added < CONTEXT_PAGES:
                _add(story.article, "context", h, page)
                added += 1


def _add(article: dict, use: str, hit: Hit, page: PageRead) -> None:
    article.setdefault("more", []).append(
        {"use": use, "url": page.url, "outlet": host_of(page.url) or hit.host, "title": hit.title, "text": page.text}
    )


# --- extraction -------------------------------------------------------------------------------------------------


def extract_inputs(stories: Sequence[Story], language: str, text_chars: int = ARTICLE_TEXT_CHARS) -> dict:
    """The `extract` inputs: one page per article read ok (id = its ref) and per added page (id = ref.mN)."""
    pages: list[dict] = []
    for s in stories:
        a = s.article
        if a.get("status") == "ok" and a.get("text"):
            outlet = host_of(str(a.get("url") or ""))
            pages.append({"id": a["ref"], "story": s.id, "outlet": outlet, "text": str(a["text"])[:text_chars]})
        for n, m in enumerate(a.get("more", []), 1):
            pages.append({"id": f"{a['ref']}.m{n}", "story": s.id, "outlet": m["outlet"],
                          "text": str(m["text"])[:text_chars]})  # fmt: skip
    used = {p["story"] for p in pages}
    return {
        "language": language,
        "stories": [{"id": s.id, "title": s.title} for s in stories if s.id in used],
        "pages": pages,
    }


def apply_facts(stories: Sequence[Story], data: Mapping[str, Any]) -> int:
    """Put the facts of the `extract` answer on the articles. An added page that does not report the same story is
    removed. Returns the number of added pages removed."""
    by_id = {str(e["id"]): e for e in data.get("pages", [])}
    removed = 0
    for s in stories:
        a = s.article
        main = by_id.get(str(a.get("ref")))
        if main is not None and a.get("status") == "ok":
            a["same_story"] = bool(main["same_story"])
            a["facts"] = _facts(main) if main["same_story"] else []
        kept = []
        for n, m in enumerate(a.get("more", []), 1):
            entry = by_id.get(f"{a['ref']}.m{n}")
            if entry is None or not entry["same_story"]:
                removed += 1
                continue
            kept.append({**m, "facts": _facts(entry)})
        if "more" in a:
            a["more"] = kept
    return removed


def _facts(entry: Mapping[str, Any]) -> list[str]:
    return [f for f in (fold(str(x), FACT_CHARS + 80) for x in entry.get("facts", [])[:MAX_FACTS]) if f]
