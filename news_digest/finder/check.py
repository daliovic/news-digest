"""The app's check of one candidate feed (spec section 10). No model is involved.

In order: the fetch goes through the article guard (public http and https only, every redirect hop checked, no
proxy) with one deadline and a size cap, paced per host like the feeds of a run (`[fetch]`, one retry on a 429 or a
503 with Retry-After). Then the body must be an RSS 2.0 or Atom feed that the run's parser reads, with at least
`min_recent_items` items in the last RECENT_DAYS days, it must not be paywall only, and the URL that answered must
not be a current source.

"Paywall only" is kept simple: none of the recent items has a summary of at least MIN_SUMMARY_CHARS, and at least
one recent item has a paywall marker in its title or summary (a phrase of the article reader's paywall list, or
"[$]"). Such a feed gives the digest headlines that cannot be read.
"""

import threading
import time
import urllib.error
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from news_digest.config import FetchConfig
from news_digest.finder.candidates import url_key
from news_digest.pipeline.articles import (
    PAYWALL_PHRASES,
    PUBLIC_WEB,
    Blocked,
    Guard,
    Paywall,
    get_page,
    guarded_transport,
)
from news_digest.pipeline.fetch import (
    ATOM,
    MAX_BYTES,
    HostGate,
    Request,
    Response,
    Source,
    TooLarge,
    clean,
    host_of,
    parse_rss,
    send_with_retry,
)

RECENT_DAYS = 14
CHECK_DEADLINE_S = 30.0  # one candidate: every redirect hop and the body
MIN_SUMMARY_CHARS = 80  # a summary this long is readable text
TITLE_CHARS = 120
PAYWALL_MARK = "[$]"
FEED_ACCEPT = "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.9, */*;q=0.5"


@dataclass(frozen=True)
class FeedCheck:
    """The result of one check. `detail` says what was found, or why the feed was refused."""

    ok: bool
    detail: str
    feed_url: str | None = None  # the URL that answered, after redirects
    title: str | None = None  # the feed's own title
    items: int | None = None
    recent_items: int | None = None


class FeedChecker:
    """Checks candidates one after the other. One instance per job: it keeps the host gates (pacing)."""

    def __init__(
        self,
        pacing: FetchConfig,
        *,
        min_recent_items: int,
        now: datetime,
        cancel: threading.Event,
        guard: Guard = PUBLIC_WEB,
        deadline_s: float = CHECK_DEADLINE_S,
        sleep: Callable[[float], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.pacing = pacing
        self.min_recent_items = min_recent_items
        self.now = now
        self.cancel = cancel
        self.guard = guard
        self.deadline_s = deadline_s
        self.sleep = sleep or cancel.wait  # a cancel ends a pacing wait at once
        self.clock = clock
        self.transport = guarded_transport(guard, max_bytes=MAX_BYTES)
        self.gates: dict[str, HostGate] = {}

    def check(self, url: str, source_keys: set[str]) -> FeedCheck:
        """Fetch and check one candidate URL. `source_keys`: the normalized URLs of the current sources."""
        try:
            page = get_page(url, self._send, self.guard, deadline_s=self.deadline_s, accept=FEED_ACCEPT)
        except Exception as e:
            return FeedCheck(False, fetch_problem(e))
        final = page.url
        if url_key(final) in source_keys:
            return FeedCheck(False, "already in sources.json (after redirects)", final)
        return check_body(page.response, final, now=self.now, min_recent_items=self.min_recent_items)

    def _send(self, req: Request) -> Response:
        host = host_of(req.url) or ""
        gate = self.gates.get(host)
        if gate is None:
            gate = self.gates[host] = HostGate(self.pacing.interval_for(host), self.sleep, self.clock)
        if gate.refused:
            raise HostWaits(f"{host} asked to wait, not sent")
        gate.wait()
        return send_with_retry(req, self.transport, gate, self.cancel)


class HostWaits(Exception):
    """A host asked to wait (429) earlier in this job: no more requests go to it."""


def check_body(resp: Response, final_url: str, *, now: datetime, min_recent_items: int) -> FeedCheck:
    """The feed rules on a fetched body: RSS or Atom, recent items, not paywall only."""
    kind = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    try:
        root = ET.fromstring(resp.body)
    except ET.ParseError:
        what = f"a web page ({kind})" if "html" in kind else "not XML"
        return FeedCheck(False, f"not an RSS or Atom feed ({what})", final_url)
    if root.tag != "rss" and root.tag != ATOM + "feed":
        if root.tag.endswith("RDF"):
            return FeedCheck(False, "an RSS 1.0 (RDF) feed, which the app does not read", final_url)
        if "html" in kind or root.tag.lower().endswith("html"):
            return FeedCheck(False, f"not an RSS or Atom feed (a web page ({kind or 'html'}))", final_url)
        return FeedCheck(False, "not an RSS or Atom feed (unknown XML)", final_url)
    title = _feed_title(root)
    try:
        items = parse_rss(Source(section="finder", name=title or "candidate", type="rss", url=final_url), resp.body)
    except ET.ParseError:
        return FeedCheck(False, "not an RSS or Atom feed (not XML)", final_url, title)
    since = now - timedelta(days=RECENT_DAYS)
    recent = [i for i in items if i["published"] and datetime.fromisoformat(i["published"]) >= since]
    found = dict(feed_url=final_url, title=title, items=len(items), recent_items=len(recent))
    if len(recent) < min_recent_items:
        return FeedCheck(False, f"only {len(recent)} items in the last {RECENT_DAYS} days", **found)
    if is_paywall_only(recent):
        return FeedCheck(False, "paywall only: no recent item has a readable summary", **found)
    return FeedCheck(True, f"{len(recent)} items in the last {RECENT_DAYS} days ({len(items)} in the feed)", **found)


def is_paywall_only(recent: list[dict]) -> bool:
    """No readable summary in any recent item, and a paywall marker in at least one (see the module text)."""
    if any(len(i["desc"]) >= MIN_SUMMARY_CHARS for i in recent):
        return False
    return any(PAYWALL_MARK in f"{i['title']} {i['desc']}" or PAYWALL_PHRASES.search(f"{i['title']} {i['desc']}")
               for i in recent)  # fmt: skip


def _feed_title(root: ET.Element) -> str | None:
    text = root.findtext("channel/title") if root.tag == "rss" else root.findtext(ATOM + "title")
    return clean(text, TITLE_CHARS) or None


def fetch_problem(e: BaseException) -> str:
    """Why a candidate could not be fetched, in one short line."""
    if isinstance(e, Blocked):
        return f"refused by the address guard ({e})"
    if isinstance(e, HostWaits):
        return str(e)
    if isinstance(e, Paywall):
        return "paywall (HTTP 402)"
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, TimeoutError):
        return "no full answer in time"
    if isinstance(e, TooLarge):
        return f"the answer is too large ({e})"
    if isinstance(e, urllib.error.URLError) and isinstance(e.reason, BaseException):
        if isinstance(e.reason, Blocked):
            return f"refused by the address guard ({e.reason})"
        e = e.reason
    return clean(f"{type(e).__name__}: {str(e)[:120]}")
