"""Fetch RSS/Atom, Hacker News (Algolia) and Lobste.rs feeds (task T1.1, ported from the old fetch.py).

Every fetched string is untrusted data: this module only cleans and truncates it. TLS is always verified (the
stdlib default). Network access goes through a `Transport`, so tests can pass recorded responses.

Pacing (W1): requests to one host keep `[fetch] host_min_interval_s` between their starts (2.5 s for Google News,
0 for other hosts by default). The sources of a host with an interval are fetched one after the other in one
worker; other sources and other hosts still run in parallel. A 429, or a 503 with Retry-After, is retried once:
after Retry-After (seconds or an HTTP date) when it is at most MAX_RETRY_AFTER_S, else not at all, and after
DEFAULT_BACKOFF_S for a 429 without a usable Retry-After. Never more than one retry. When a host still asks to
wait (a 429, or a 503 with Retry-After, after the retry or with a Retry-After over the cap), the other sources of
its task are not sent in this run: each gets the error "<host> asked to wait, not sent". The waits use the `sleep`
and `clock` given to `fetch_feeds`, so tests never really sleep.

Reddit lives in `reddit.py`; `brief.py` joins both and writes `raw.json` and `brief.txt`.
"""

import html
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from news_digest import __version__
from news_digest.config import FetchConfig
from news_digest.pipeline import gnews

USER_AGENT = f"news-digest/{__version__} (personal RSS reader)"
TIMEOUT_S = 15
MAX_BYTES = 5 * 1024 * 1024
READ_CHUNK = 64 * 1024
TITLE_CHARS = 300
DESC_CHARS = 220
ATOM_CONTENT_CHARS = 3000
FEED_WORKERS = 12
ATOM = "{http://www.w3.org/2005/Atom}"
TRACKING_PARAMS = re.compile(r"^(utm_|fbclid$|gclid$|ref$|ref_src$|cmpid$|at_)")
# C0 controls (but tab and newline, which whitespace folding removes anyway), DEL, C1 controls, zero-width
# characters, bidi marks, embeddings, overrides and isolates, and the byte order mark.
CONTROL_CHARS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f؜​-‏‪-‮⁠-⁤⁦-⁩﻿]")

FEED_TYPES = ("rss", "hn", "lobsters")
SOURCE_TYPES = (*FEED_TYPES, "reddit")
SUBREDDIT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_]{1,20}$")
SECTION_ID = re.compile(r"^[a-z0-9_-]{1,40}$")
MAX_LIMIT = 100
MAX_RETRY_AFTER_S = 60.0  # a longer Retry-After is not waited for: the source fails with the HTTP error
DEFAULT_BACKOFF_S = 5.0  # the wait before the retry of a 429 without a usable Retry-After


# --- text and URLs -----------------------------------------------------------------------------------------


def clean(text: str | None, limit: int | None = None) -> str:
    """Strip HTML tags, decode entities, drop control and bidi characters, fold whitespace, cap the length."""
    if not text:
        return ""
    return fold(html.unescape(re.sub(r"<[^>]+>", " ", text)), limit)


def fold(text: str, limit: int | None = None) -> str:
    """Drop control and bidi characters, fold whitespace, cap the length (for text that has no HTML left)."""
    text = CONTROL_CHARS.sub("", text)
    text = " ".join(text.split())
    if limit and len(text) > limit:
        text = text[: max(limit - 3, 1)].rstrip() + "..."
    return text


def normalize_url(url: str) -> str:
    """Drop tracking parameters, the fragment and a trailing slash, so the same story dedupes."""
    try:
        p = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return url
    query = [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if not TRACKING_PARAMS.match(k)]
    path = p.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), path, urllib.parse.urlencode(query), ""))


def safe_url(url: str | None) -> str:
    """The URL when it is http or https, else an empty string."""
    url = CONTROL_CHARS.sub("", (url or "").strip())
    return url if url.startswith(("https://", "http://")) and not any(c.isspace() for c in url) else ""


def parse_date(value: str | None) -> datetime | None:
    """An RFC 822 or ISO 8601 date as an aware UTC datetime, or None."""
    if not value:
        return None
    value = value.strip()
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        when = None
    if when is None:
        try:
            when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(UTC)


def iso_minutes(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="minutes")


# --- HTTP --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Request:
    url: str
    method: str = "GET"
    headers: Mapping[str, str] = field(default_factory=dict)
    data: bytes | None = None
    # False for requests with credentials: urllib copies every header (Authorization too) to the redirect
    # target, so a 3xx raises urllib.error.HTTPError instead of being followed.
    follow_redirects: bool = True
    # A time.monotonic() value: the request, its body included, must be done by then (TimeoutError if not).
    # Each socket operation then waits at most the time left (and never more than the transport's timeout).
    deadline: float | None = None


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str]
    body: bytes


# A transport sends one request. It returns the response for a 2xx status and raises urllib.error.HTTPError
# for any other status (with the status code and headers), or another exception for network errors.
Transport = Callable[[Request], Response]


class TooLarge(ValueError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib then raises HTTPError with the 3xx status."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def build_transport(
    *handlers: urllib.request.BaseHandler,
    timeout_s: float = TIMEOUT_S,
    max_bytes: int = MAX_BYTES,
) -> Transport:
    """A urllib transport: TLS verified, a timeout for each socket operation, a size cap on the body and the
    request's `deadline`, if it has one. `handlers` replace or add urllib handlers (the article reader passes
    its guarded HTTP and HTTPS handlers)."""

    def transport(req: Request) -> Response:
        headers = {"User-Agent": USER_AGENT, **req.headers}
        r = urllib.request.Request(req.url, data=req.data, headers=headers, method=req.method)
        opener = urllib.request.build_opener(*handlers, *([] if req.follow_redirects else [_NoRedirect()]))
        timeout = timeout_s if req.deadline is None else min(timeout_s, _time_left(req.deadline))
        with opener.open(r, timeout=timeout) as resp:
            body = _read_capped(resp, max_bytes, req.deadline)
            return Response(resp.status, {k.lower(): v for k, v in resp.headers.items()}, body)

    return transport


def _time_left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("request deadline passed")
    return left


def _read_capped(resp: Any, max_bytes: int, deadline: float | None) -> bytes:
    """The body, so a size cap or a deadline stops a large or slow answer early. `read1` returns what one
    socket read gives, so a body that arrives a byte at a time is checked against the deadline after every
    byte, and a body cut short at the deadline is a TimeoutError. This loop alone does not bound a single wait
    (only the socket timeout does) and does not cover the status line and headers: the article transport also
    shuts the socket down at the deadline (`articles._Watchdog`)."""
    chunks: list[bytes] = []
    size = 0
    while chunk := resp.read1(min(READ_CHUNK, max_bytes + 1 - size)):
        chunks.append(chunk)
        size += len(chunk)
        if size > max_bytes:
            raise TooLarge(f"response larger than {_size_text(max_bytes)}")
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError("response not read before the request deadline")
    if deadline is not None and time.monotonic() > deadline:  # an end of the body forced by the deadline
        raise TimeoutError("response not read before the request deadline")
    return b"".join(chunks)


def _size_text(n: int) -> str:
    mb = n / (1024 * 1024)
    return f"{mb:g} MB" if mb >= 1 else f"{n} bytes"


_DEFAULT_TRANSPORT = build_transport()


def urllib_transport(req: Request) -> Response:
    """The real transport of feeds: urllib, TLS verified, a timeout and a 5 MB cap."""
    return _DEFAULT_TRANSPORT(req)


# --- sources.json ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Source:
    section: str
    name: str
    type: str
    limit: int = 15
    url: str | None = None  # rss, hn, lobsters
    subreddit: str | None = None  # reddit
    min_hours: float = 0.0


@dataclass(frozen=True)
class Sources:
    sections: Mapping[str, str]
    sources: tuple[Source, ...]


class SourcesError(Exception):
    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("\n".join(self.errors))


SOURCES_TOP_KEYS = {"sections", "sources", "_comment"}
SOURCE_KEYS = {"section", "name", "type", "limit", "url", "subreddit", "min_hours"}


def load_sources(path: Path) -> Sources:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SourcesError([f"{path}: sources file not found"]) from None
    except (OSError, UnicodeDecodeError) as e:
        raise SourcesError([f"{path}: cannot read sources file ({e})"]) from None
    except json.JSONDecodeError as e:
        raise SourcesError([f"{path}: invalid JSON ({e})"]) from None
    return parse_sources(data, str(path))


def parse_sources(data: Any, where: str = "sources.json") -> Sources:
    """Check sources.json (spec 4.5). Raises SourcesError with every problem found."""
    errors: list[str] = []

    def err(key: str, message: str) -> None:
        errors.append(f"{where}: {key}: {message}")

    if not isinstance(data, dict):
        raise SourcesError([f"{where}: must be a JSON object with sections and sources"])
    for k in data:
        if k not in SOURCES_TOP_KEYS:
            err(k, "unknown key" + (" (convert the old Reddit map with `news-digest import`)" if k == "reddit" else ""))
    sections = data.get("sections")
    if not isinstance(sections, dict) or not all(
        isinstance(k, str) and SECTION_ID.match(k) and isinstance(v, str) and v.strip() for k, v in sections.items()
    ):
        err("sections", "must be an object of section id (a-z, 0-9, _ and -) to a title")
        sections = {}
    raw_sources = data.get("sources")
    if not isinstance(raw_sources, list):
        err("sources", "must be a list")
        raw_sources = []
    out, names = [], set()
    for i, s in enumerate(raw_sources):
        k = f"sources[{i}]"
        if not isinstance(s, dict):
            err(k, "must be an object")
            continue
        before = len(errors)
        for key in s:
            if key not in SOURCE_KEYS:
                err(f"{k}.{key}", "unknown key")
        name, kind, section = s.get("name"), s.get("type"), s.get("section")
        if not isinstance(name, str) or not name.strip():
            err(f"{k}.name", "must be a non-empty string")
        elif name.strip().lower() in names:
            err(f"{k}.name", "repeats the name of an earlier source")
        else:
            names.add(name.strip().lower())
        if kind not in SOURCE_TYPES:
            err(f"{k}.type", f"must be one of: {', '.join(SOURCE_TYPES)}")
        if section not in sections:
            err(f"{k}.section", "must be one of the ids in sections")
        limit = s.get("limit", 15)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
            err(f"{k}.limit", f"must be an integer between 1 and {MAX_LIMIT}")
        min_hours = s.get("min_hours", 0)
        if not isinstance(min_hours, int | float) or isinstance(min_hours, bool) or not 0 <= min_hours <= 30 * 24:
            err(f"{k}.min_hours", "must be a number of hours between 0 and 720")
        url, sub = s.get("url"), s.get("subreddit")
        if kind == "reddit":
            if "min_hours" in s:
                err(f"{k}.min_hours", "is not used by reddit sources (they always read the top posts of the day)")
            if url is not None:
                err(f"{k}.url", "is not used by reddit sources (set subreddit)")
            if not isinstance(sub, str) or not SUBREDDIT.match(sub):
                err(f"{k}.subreddit", "must be a subreddit name like homelab (no r/)")
        elif kind in FEED_TYPES:
            if sub is not None:
                err(f"{k}.subreddit", "is only used by reddit sources")
            if not isinstance(url, str) or not safe_url(url):
                err(f"{k}.url", "must be an http or https URL")
        if len(errors) == before:
            out.append(Source(section, name.strip(), kind, limit, url, sub, float(min_hours)))
    if errors:
        raise SourcesError(errors)
    return Sources(dict(sections), tuple(out))


# --- items and parsers -------------------------------------------------------------------------------------


def make_item(
    source: Source,
    title: str | None,
    url: str | None,
    published: datetime | None,
    desc: str | None = "",
    *,
    score: int | None = None,
    comments: int | None = None,
    discussion: str | None = None,
    outlet: str | None = None,
) -> dict:
    """One item as in raw.json, before refs are set and empty fields dropped."""
    return {
        "section": source.section,
        "source": source.name,
        "outlet": outlet,
        "title": clean(title, TITLE_CHARS),
        "url": safe_url(url),
        "published": iso_minutes(published) if published else None,
        "desc": clean(desc, DESC_CHARS),
        "score": _int_or_none(score),
        "comments": _int_or_none(comments),
        "discussion_url": safe_url(discussion) or None,
        "via_google_news": gnews.HOST in (url or ""),
    }


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def is_google_news(source: Source) -> bool:
    return host_of(source.url) == gnews.HOST


def host_of(url: str | None) -> str | None:
    """The lower-case host name of a URL, or None."""
    try:
        return urllib.parse.urlsplit(url or "").hostname
    except ValueError:
        return None


def parse_rss(source: Source, data: bytes) -> list[dict]:
    """RSS 2.0 items and Atom entries. Google News items get their outlet from <source>, and no description."""
    root = ET.fromstring(data)
    out = []
    gnews = is_google_news(source)
    for el in root.iter("item"):
        title = el.findtext("title") or ""
        outlet = None
        if gnews:
            src = el.find("source")
            outlet = clean(src.text) if src is not None and src.text else None
            if outlet and title.endswith(" - " + outlet):
                title = title[: -len(" - " + outlet)]
        desc = "" if gnews else (el.findtext("description") or "")
        out.append(
            make_item(
                source,
                title,
                el.findtext("link"),
                parse_date(el.findtext("pubDate")),
                desc,
                discussion=el.findtext("comments"),
                outlet=outlet,
            )
        )
    for el in root.iter(ATOM + "entry"):
        link = ""
        for candidate in el.findall(ATOM + "link"):
            if candidate.get("rel", "alternate") == "alternate":
                link = candidate.get("href", "")
                break
        date = el.findtext(ATOM + "published") or el.findtext(ATOM + "updated")
        desc = el.findtext(ATOM + "summary") or el.findtext(ATOM + "content") or ""
        out.append(make_item(source, el.findtext(ATOM + "title"), link, parse_date(date), desc[:ATOM_CONTENT_CHARS]))
    return out


def parse_hn(source: Source, data: bytes) -> list[dict]:
    out = []
    for h in json.loads(data).get("hits", []):
        object_id = str(h.get("objectID", ""))
        discussion = f"https://news.ycombinator.com/item?id={object_id}" if object_id.isdigit() else None
        created = h.get("created_at_i")
        published = datetime.fromtimestamp(created, tz=UTC) if isinstance(created, int | float) else None
        out.append(
            make_item(
                source,
                h.get("title"),
                h.get("url") or discussion,
                published,
                score=h.get("points"),
                comments=h.get("num_comments"),
                discussion=discussion,
            )
        )
    return out


def parse_lobsters(source: Source, data: bytes) -> list[dict]:
    out = []
    for s in json.loads(data):
        tags = s.get("tags") or []
        out.append(
            make_item(
                source,
                s.get("title"),
                s.get("url") or s.get("short_id_url"),
                parse_date(s.get("created_at")),
                desc=", ".join(str(t) for t in tags),
                score=s.get("score"),
                comments=s.get("comment_count"),
                discussion=s.get("short_id_url"),
            )
        )
    return out


PARSERS: dict[str, Callable[[Source, bytes], list[dict]]] = {
    "rss": parse_rss,
    "hn": parse_hn,
    "lobsters": parse_lobsters,
}


def keep_fresh(items: list[dict], since: datetime, limit: int) -> list[dict]:
    """Items with a title, URL and time in the window; by score when there are scores, else newest first."""
    fresh = [
        i
        for i in items
        if i["title"] and i["url"] and i["published"] and datetime.fromisoformat(i["published"]) >= since
    ]
    if any(i["score"] is not None for i in fresh):
        fresh.sort(key=lambda i: i["score"] or 0, reverse=True)
    else:
        fresh.sort(key=lambda i: i["published"], reverse=True)
    return fresh[:limit]


def error_text(source_name: str, e: BaseException) -> str:
    """ "<source name>: <error>". Only the error part is cleaned: the name stays exact, so the error can be matched
    to its source again (`brief.source_errors`)."""
    return f"{source_name}: " + clean(f"{type(e).__name__}: {str(e)[:120]}")


# --- pacing and retry -------------------------------------------------------------------------------------


class HostGate:
    """Spaces the requests of one fetch task: each request starts at least `interval` seconds after the start of
    the one before. A task is one source, or every source of a host that has an interval."""

    def __init__(
        self,
        interval: float = 0.0,
        sleep: Callable[[float], Any] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.interval = interval
        self.sleep = sleep
        self.clock = clock
        self.last: float | None = None
        self.refused = False  # the host still asked to wait: the task sends nothing more to it

    def wait(self, at_least: float = 0.0) -> None:
        """Wait for the interval, and at least `at_least` seconds; then mark the start of a request."""
        now = self.clock()
        due = now + at_least
        if self.last is not None:
            due = max(due, self.last + self.interval)
        if due > now:
            self.sleep(due - now)
        self.last = self.clock()


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """Seconds to wait from a Retry-After value: a number of seconds or an HTTP date (counted from `now`).
    None when the value is missing or cannot be read. A date in the past gives 0."""
    value = (value or "").strip()
    if value.isascii() and value.isdigit():
        return float(int(value))
    when = parse_date(value) if value else None
    if when is None:
        return None
    return max(0.0, (when - now).total_seconds())


def retry_delay(e: urllib.error.HTTPError, now: datetime | None = None) -> float | None:
    """The wait before the one retry of a failed request, or None when it is not retried.

    A 429 is retried after its Retry-After, or DEFAULT_BACKOFF_S without a usable one. A 503 is retried only with
    a Retry-After. A Retry-After over MAX_RETRY_AFTER_S is not retried. An HTTP date is counted from the
    response's Date header when it has one (both come from the server's clock), else from `now`."""
    if e.code not in (429, 503):
        return None
    headers = e.headers
    raw = headers.get("Retry-After") if headers is not None else None
    server_now = parse_date(headers.get("Date")) if headers is not None else None
    delay = parse_retry_after(raw, server_now or now or datetime.now(UTC))
    if delay is None:
        return DEFAULT_BACKOFF_S if e.code == 429 else None
    return delay if delay <= MAX_RETRY_AFTER_S else None


def asks_to_wait(e: urllib.error.HTTPError) -> bool:
    """A 429, or a 503 with Retry-After: the server asks the client to come back later."""
    return e.code == 429 or (e.code == 503 and e.headers is not None and e.headers.get("Retry-After") is not None)


def send_with_retry(
    req: Request, transport: Transport, gate: HostGate, cancel: threading.Event | None = None
) -> Response:
    """Send `req` (the caller has waited for the gate) and retry it once on a 429, or a 503 with Retry-After.
    The retry also keeps the gate's interval. A cancel during the retry wait gives the first error. When the host
    still asks to wait (the retry gets one too, or its Retry-After is over the cap), `gate.refused` is set."""
    try:
        return transport(req)
    except urllib.error.HTTPError as e:
        delay = retry_delay(e)
        if delay is None:
            gate.refused = gate.refused or asks_to_wait(e)
            raise
        gate.wait(delay)
        if cancel is not None and cancel.is_set():
            raise
    try:
        return transport(req)
    except urllib.error.HTTPError as e:
        gate.refused = gate.refused or asks_to_wait(e)
        raise


# --- fetch -------------------------------------------------------------------------------------------------


def fetch_feed(
    source: Source,
    since: datetime,
    now: datetime,
    transport: Transport,
    cancel: threading.Event | None = None,
    gate: HostGate | None = None,
) -> tuple[list[dict], str | None]:
    """One rss, hn or lobsters source: (items, error). Every failure is reported, never hidden.
    After a cancel, sources not started yet are skipped (no items, no error), also when the cancel comes while
    the source waits for its host's interval. After the host of the task still asked to wait (`gate.refused`),
    the source is not sent and gets an error."""
    if cancel is not None and cancel.is_set():
        return [], None
    if gate is not None and gate.refused:
        return [], f"{source.name}: " + clean(f"{host_of(source.url)} asked to wait, not sent")
    if source.min_hours:
        since = min(since, now - timedelta(hours=source.min_hours))
    url = (source.url or "").replace("{since}", str(int(since.timestamp())))
    gate = gate or HostGate()
    gate.wait()
    if cancel is not None and cancel.is_set():
        return [], None
    try:
        items = PARSERS[source.type](source, send_with_retry(Request(url), transport, gate, cancel).body)
    except Exception as e:
        return [], error_text(source.name, e)
    return keep_fresh(items, since, source.limit), None


def plan_tasks(sources: list[Source], pacing: FetchConfig) -> list[list[int]]:
    """Indexes of `sources` per fetch task: one task for all the sources of a host with a minimum interval (in
    the order of `sources`), one task for each other source."""
    tasks: list[list[int]] = []
    task_of_host: dict[str, int] = {}
    for i, source in enumerate(sources):
        host = host_of(source.url) or ""
        if pacing.interval_for(host) > 0:
            if host in task_of_host:
                tasks[task_of_host[host]].append(i)
                continue
            task_of_host[host] = len(tasks)
        tasks.append([i])
    return tasks


def fetch_feeds(
    sources: list[Source],
    since: datetime,
    now: datetime,
    transport: Transport,
    cancel: threading.Event | None = None,
    *,
    pacing: FetchConfig | None = None,
    sleep: Callable[[float], Any] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> list[tuple[Source, list[dict], str | None]]:
    """Fetch every feed source, results in the order of `sources`.

    The sources of a host with a minimum interval (`pacing`) form one task and are fetched one after the other;
    every other source is a task of its own. Tasks run in parallel. `sleep` defaults to `cancel.wait` (a cancel
    ends a wait at once), else `time.sleep`."""
    pacing = pacing or FetchConfig()
    wait = sleep or (cancel.wait if cancel is not None else time.sleep)
    tasks = plan_tasks(sources, pacing)
    results: list[tuple[list[dict], str | None]] = [([], None)] * len(sources)

    def run(task: list[int]) -> None:
        gate = HostGate(pacing.interval_for(host_of(sources[task[0]].url)), wait, clock)
        for i in task:
            results[i] = fetch_feed(sources[i], since, now, transport, cancel, gate)

    with ThreadPoolExecutor(max_workers=FEED_WORKERS) as pool:
        list(pool.map(run, tasks))
    return [(s, items, error) for s, (items, error) in zip(sources, results, strict=True)]
