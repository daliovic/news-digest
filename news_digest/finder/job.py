"""One source finder job (spec section 10, architecture 3.8): context, search, check, save.

`run_finder` sends `stage`, `detail`, `warning` and `done` events like the digest pipeline. The model's inputs and
raw outputs go to `<data_dir>/finder/<job_id>/` (`generate()` writes `inputs/` and `outputs/` there).
"""

import datetime as dt
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from news_digest.config import Config
from news_digest.finder import proposals
from news_digest.finder.candidates import Candidate, candidates_of, url_key
from news_digest.finder.check import FeedChecker
from news_digest.finder.estimate import estimate, overruns
from news_digest.pipeline.articles import PUBLIC_WEB, Guard
from news_digest.pipeline.fetch import SourcesError, load_sources
from news_digest.textgen.base import Adapter, Cancelled, OnEvent, Usage, WebSearch, generate, get_task

FINDER_DIR = "finder"
FINDER_STAGES = (
    ("context", "Profile, areas and sources"),
    ("search", "Search the web"),
    ("check", "Check the feeds"),
    ("save", "Save proposals"),
)


class FinderError(Exception):
    """The job cannot run (no profile, sources.json with problems). The message says what to fix."""


def job_dir(data_dir: Path, job_id: int) -> Path:
    """`<data_dir>/finder/<job_id>/`: the job's events, inputs and outputs."""
    return data_dir / FINDER_DIR / str(job_id)


@dataclass(frozen=True)
class Checked:
    candidate: Candidate
    result: proposals.NewProposal | None  # None: skipped before any request (known URL)
    note: str


def run_finder(
    cfg: Config,
    conn: sqlite3.Connection,
    on_event: OnEvent,
    cancel: threading.Event,
    *,
    job_id: int,
    adapter: Adapter | None = None,
    guard: Guard = PUBLIC_WEB,
    now: Callable[[], dt.datetime] | None = None,
    sleep: Callable[[float], Any] | None = None,
) -> None:
    """Run the source finder once. Raises FinderError, the text generation errors, or Cancelled."""
    clock = now or (lambda: dt.datetime.now(dt.UTC))
    finder = cfg.source_finder
    folder = job_dir(cfg.data_dir, job_id)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)

    on_event({"type": "stage", "stage": "context"})
    profile = _profile(cfg.data_dir / "profile.md")
    try:
        sources = load_sources(cfg.data_dir / "sources.json")
    except SourcesError as e:
        raise FinderError(f"sources.json has problems; fix them in Settings first ({e.errors[0]})") from None
    source_keys = {url_key(s.url) for s in sources.sources if s.url}
    known = proposals.known(conn)
    # Failed ones are left out: a feed that was down may be proposed and checked again.
    kept = {url for url, status in known.items() if status in proposals.KEPT}
    feeds = proposals.known_feed_urls(conn)  # pending, accepted and rejected feeds, after redirects
    known_urls = sorted({s.url for s in sources.sources if s.url} | kept | set(feeds))
    on_event(
        {
            "type": "detail",
            "detail": f"{len(sources.sources)} sources, {len(known)} earlier proposals; "
            f"asking for at most {finder.max_candidates} feeds",
        }
    )

    _check_cancel(cancel)
    on_event({"type": "stage", "stage": "search"})
    inputs = {
        "profile": profile,
        "areas": list(cfg.digest.areas),
        "language": cfg.language,
        "sections": dict(sources.sections),
        "known_urls": known_urls,
        "max_candidates": finder.max_candidates,
    }
    result = generate(
        get_task("source_finder"),
        inputs,
        finder.text,
        on_event,
        cancel,
        adapter=adapter,
        run_dir=folder,
        web_search=WebSearch(finder.search_max_uses, finder.search_max_results),
    )
    found = candidates_of(result.data)
    on_event({"type": "detail", "detail": f"the model proposed {len(found)} feeds"})

    on_event({"type": "stage", "stage": "check"})
    checker = FeedChecker(
        cfg.fetch, min_recent_items=finder.min_recent_items, now=clock(), cancel=cancel, guard=guard, sleep=sleep
    )
    checked: list[Checked] = []
    feed_keys = {url_key(u): status for u, status in feeds.items()}
    for c in found:
        _check_cancel(cancel)
        item = _check_one(c, checker, source_keys, known, feed_keys)
        checked.append(item)
        on_event({"type": "detail", "detail": f"{c.site_name}: {item.note}"})

    on_event({"type": "stage", "stage": "save"})
    stamp = clock().isoformat(timespec="seconds")
    counts = {"proposed": 0, "refused": 0, "skipped": 0}
    for item in checked:
        if item.result is None:
            counts["skipped"] += 1
            continue
        status = proposals.store(conn, item.result, job_id=job_id, now=stamp)
        counts["proposed" if status == "proposed" and item.result.check_ok else "refused"] += 1
    _done(on_event, finder, result.usage, counts)


def _check_one(
    c: Candidate, checker: FeedChecker, source_keys: set[str], known: dict[str, str], feed_keys: dict[str, str]
) -> Checked:
    """Check one candidate. `feed_keys` (the feed URLs of pending, accepted and rejected proposals, with their
    status) grows with each feed that passes, so two candidate URLs that lead to the same feed give one proposal,
    and a candidate that leads to a rejected feed is skipped (not stored)."""
    key = c.key
    if key in source_keys:
        return Checked(c, None, "skipped: already in sources.json")
    status = known.get(key)
    if status == "rejected":
        return Checked(c, None, "skipped: rejected before")
    if status in ("proposed", "accepted"):
        return Checked(c, None, f"skipped: already {status}")
    check = checker.check(c.url, source_keys)
    feed_status = feed_keys.get(url_key(check.feed_url)) if check.feed_url else None
    if feed_status == "rejected":
        return Checked(c, None, "skipped: leads to a feed rejected before")
    if check.ok and feed_status is not None:
        check = replace(check, ok=False, detail="already proposed (after redirects)")
    elif check.ok and check.feed_url:
        feed_keys[url_key(check.feed_url)] = "proposed"
    found = proposals.NewProposal(
        url=key,
        feed_url=check.feed_url,
        title=check.title,
        site_name=c.site_name,
        area=c.area,
        section=c.section,
        language=c.language,
        reason=c.reason,
        check_ok=check.ok,
        check_detail=check.detail,
        items=check.items,
        recent_items=check.recent_items,
    )
    return Checked(c, found, ("proposed: " if check.ok else "refused: ") + check.detail)


def _profile(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        text = ""
    if not text.strip():
        raise FinderError("profile.md is missing or empty; write your profile in Settings first")
    return text


def _check_cancel(cancel: threading.Event) -> None:
    if cancel.is_set():
        raise Cancelled("source finder: cancelled")


def cost_of(finder_method: str, usage: Usage, search_price_usd: float | None) -> float | None:
    """The job's cost: what the method reports (claude_cli, OpenRouter) or the priced tokens, plus the searches
    at `search_price_usd` for anthropic_compat (the Messages API does not price them in the answer)."""
    cost = usage.cost_usd
    if finder_method == "anthropic_compat" and cost is not None and search_price_usd is not None:
        cost += usage.web_searches * search_price_usd
    return cost


def _done(on_event: OnEvent, finder, usage: Usage, counts: dict[str, int]) -> None:
    method = finder.text.method
    cost = cost_of(method, usage, finder.search_price_usd)
    event = {
        "type": "done",
        "job": "source_finder",
        **counts,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "web_searches": usage.web_searches,
        "cost_usd": cost,
    }
    if cost is None:
        event["cost_note"] = "cost unknown (no [source_finder.prices])"
    over = overruns(estimate(finder), usage, cost, finder.text.max_output_tokens)
    if over:
        message = "the job went past the worst case shown before it started: " + "; ".join(over)
        on_event({"type": "warning", "task": "source_finder", "message": message})
        event["warnings"] = over
    on_event(event)
