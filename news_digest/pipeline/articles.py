"""Read the articles of the top stories, with the SSRF guard (task T1.2, architecture 3.4 step 4 and 7).

- `read_into(run_dir, refs, cancel)` is the read step of a run: it reads the items of `refs` from `raw.json`,
  fetches their pages, and writes `articles.json` (spec 4.1). Each article gets an `aN` ref, in the order of
  `refs`, and a status: `ok` (text read), `paywall`, `failed`, or `feed_only` (a Google News item: its links are
  opaque ids, so it is never fetched, spec section 1). Only `ok` articles keep text, capped at
  ARTICLE_TEXT_CHARS. Each `failed` article gives one warning.
- Feed URLs are untrusted, so every request goes through a `Guard`: only http and https on ports 80 and 443,
  and the host must resolve to public addresses only (no loopback, private, link-local, CGNAT or tailnet,
  multicast or reserved address). The address check runs inside the connection, on the addresses it then
  connects to, so a name cannot resolve to a public address for the check and a private one for the connect.
  Redirects are followed here, not by urllib, at most MAX_REDIRECTS, and each hop is a new guarded request.
  Proxies from the environment are not used: the guard must see the real target.
- Pages are capped in size (MAX_ARTICLE_BYTES) and in time: one deadline per article (ARTICLE_DEADLINE_S) for
  all its hops, enforced on the sockets (a timer shuts them down at the deadline, so no read can block past
  it), and at most TIMEOUT_S (or the time left) per socket operation. The name lookup
  (getaddrinfo) has no timeout of its own.

Tests inject a guard (for example one that allows a loopback test server) or a resolver; the production rule
(`PUBLIC_WEB`, `is_public_address`) has no switch to weaken it.
"""

import codecs
import contextlib
import dataclasses
import datetime as dt
import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

from news_digest.pipeline.collect import write_atomic
from news_digest.pipeline.fetch import Request, Response, Transport, build_transport, fold, parse_date

ARTICLE_TEXT_CHARS = 4000  # an article's text cap (architecture 3.4, step 4)
MAX_ARTICLE_BYTES = 2 * 1024 * 1024
TIMEOUT_S = 10.0  # each connect or read on the socket
ARTICLE_DEADLINE_S = 30.0  # one article: every redirect hop and the body
MAX_REDIRECTS = 5
ARTICLE_WORKERS = 6
MIN_TEXT_CHARS = 80  # less text than this is not an article (an empty shell page, a consent wall)
PAYWALL_TEXT_CHARS = 600  # a page this short with a paywall phrase is a paywall teaser
ALLOWED_PORTS = frozenset({80, 443})
CGNAT = ipaddress.ip_network("100.64.0.0/10")  # carrier-grade NAT, also Tailscale's tailnet addresses
IPV4_COMPATIBLE = ipaddress.ip_network("::/96")  # deprecated IPv4-compatible IPv6 (::a.b.c.d), never public
NAT64 = ipaddress.ip_network("64:ff9b::/96")  # the well-known NAT64 prefix: the last 32 bits are an IPv4 address
HTML_TYPES = ("text/html", "application/xhtml+xml")
ACCEPT = "text/html,application/xhtml+xml;q=0.9,text/plain;q=0.8"

STATUSES = ("ok", "paywall", "failed", "feed_only")


# --- SSRF guard --------------------------------------------------------------------------------------------


class Blocked(Exception):
    """A URL or address the guard refuses. Not an OSError, so urllib does not wrap it."""


IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], list[str]]


def is_public_address(ip: IPAddress) -> bool:
    """True for a public unicast address: not loopback, private, link-local, CGNAT or tailnet (100.64.0.0/10),
    multicast, reserved or unspecified. IPv6 site-local (fec0::/10) and IPv4-compatible (::/96) addresses are
    refused; an IPv4 address mapped in IPv6 (::ffff:a.b.c.d) or behind the NAT64 prefix (64:ff9b::a.b.c.d) is
    checked as IPv4."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in IPV4_COMPATIBLE or ip.is_site_local:
            return False
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if isinstance(ip, ipaddress.IPv4Address) and ip in CGNAT:
        return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def system_resolver(host: str, port: int) -> list[str]:
    """Every address of `host` from the system resolver (IPv4 and IPv6, TCP)."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


@dataclass(frozen=True)
class Guard:
    """What an article request may reach. `PUBLIC_WEB` is the production rule; tests make their own."""

    ports: frozenset[int] = ALLOWED_PORTS
    allow: Callable[[IPAddress], bool] = is_public_address
    resolve: Resolver = system_resolver

    def check_url(self, url: str) -> tuple[str, int]:
        """The host and port of an http or https URL on an allowed port, else Blocked."""
        try:
            parts = urllib.parse.urlsplit(url)
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            raise Blocked("not a valid URL") from None
        if parts.scheme not in ("http", "https"):
            raise Blocked(f"scheme {parts.scheme or 'none'!r} is not http or https")
        if not parts.hostname:
            raise Blocked("the URL has no host")
        if port not in self.ports:
            raise Blocked(f"port {port} is not allowed")
        return parts.hostname, port

    def addresses(self, host: str, port: int) -> list[str]:
        """The addresses to connect to. Blocked when the port is not allowed, the name does not resolve, or any
        address it resolves to is not allowed (one bad address is enough to refuse the host)."""
        if port not in self.ports:
            raise Blocked(f"port {port} is not allowed")
        try:
            found = [str(ipaddress.ip_address(host.strip("[]")))]  # an address literal needs no lookup
        except ValueError:
            try:
                found = self.resolve(host, port)
            except OSError as e:
                raise Blocked(f"{host} does not resolve ({e})") from None
        if not found:
            raise Blocked(f"{host} does not resolve")
        for address in found:
            if not self.allow(ipaddress.ip_address(address)):
                raise Blocked(f"{host} resolves to a non-public address ({address})")
        return found

    def connect(self, host: str, port: int, timeout: float | None, deadline: float | None = None) -> socket.socket:
        """A TCP connection to the first checked address of `host` that answers. With a `deadline` (a
        time.monotonic() value), each try waits at most the time left, and no address is tried after it."""
        last: OSError | None = None
        for address in self.addresses(host, port):
            wait = timeout
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"cannot connect to {host} before the request deadline")
                wait = left if wait is None else min(wait, left)
            try:
                return socket.create_connection((address, port), wait)
            except OSError as e:
                last = e
        raise last or OSError(f"cannot connect to {host}")


PUBLIC_WEB = Guard()


class _Watchdog:
    """Enforces a request deadline on its sockets: at the deadline, a timer shuts down every socket the request
    opened, which wakes any read that is blocked on it (the TLS handshake, the status line, the headers or the
    body). The transport cancels the timer when the request is done, on every path."""

    def __init__(self, deadline: float):
        self.fired = False
        self._lock = threading.Lock()
        self._socks: list[socket.socket] = []
        self._timer = threading.Timer(max(0.0, deadline - time.monotonic()), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def watch(self, sock: socket.socket) -> None:
        with self._lock:
            self._socks.append(sock)
            fired = self.fired
        if fired:
            _shutdown(sock)

    def cancel(self) -> None:
        self._timer.cancel()

    def _fire(self) -> None:
        with self._lock:
            self.fired = True
            socks = list(self._socks)
        for sock in socks:
            _shutdown(sock)


def _shutdown(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):  # already closed: nothing is waiting on it
        sock.shutdown(socket.SHUT_RDWR)


@dataclass(frozen=True)
class _RequestLimits:
    """What a guarded connection gets from its request: the guard, the deadline and its watchdog."""

    guard: Guard
    deadline: float | None = None
    watchdog: _Watchdog | None = None

    def connect(self, host: str, port: int, timeout: float | None) -> socket.socket:
        sock = self.guard.connect(host, port, timeout, self.deadline)
        if self.watchdog is not None:
            self.watchdog.watch(sock)
        return sock


class _GuardedHTTPConnection(http.client.HTTPConnection):
    """Connects through the guard (no proxy tunnel: articles never use a proxy). `limits` is set by `_guarded`."""

    limits: _RequestLimits

    def connect(self) -> None:
        self.sock = self.limits.connect(self.host, self.port, self.timeout)


class _GuardedHTTPSConnection(http.client.HTTPSConnection):
    """Connects through the guard, then does TLS for the host name (certificate and name checked). The TLS
    socket is given to the watchdog before its handshake, so the deadline also stops a stalled handshake."""

    limits: _RequestLimits
    tls: ssl.SSLContext

    def connect(self) -> None:
        raw = self.limits.connect(self.host, self.port, self.timeout)
        try:
            sock = self.tls.wrap_socket(raw, server_hostname=self.host, do_handshake_on_connect=False)
        except BaseException:
            raw.close()
            raise
        if self.limits.watchdog is not None:
            self.limits.watchdog.watch(sock)
        try:
            sock.do_handshake()
        except BaseException:
            sock.close()
            raise
        self.sock = sock


def _guarded(cls: type[http.client.HTTPConnection], limits: _RequestLimits, tls: ssl.SSLContext | None = None):
    """A connection factory for urllib's `do_open`, which calls it as `factory(host, timeout=..., ...)`."""

    def make(host: str, **kwargs) -> http.client.HTTPConnection:
        conn = cls(host, **kwargs)
        conn.limits = limits
        if tls is not None:
            conn.tls = tls
        return conn

    return make


class _GuardedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, limits: _RequestLimits):
        super().__init__()
        self.limits = limits

    def http_open(self, req):
        return self.do_open(_guarded(_GuardedHTTPConnection, self.limits), req)


class _GuardedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, limits: _RequestLimits, tls: ssl.SSLContext):
        super().__init__(context=tls)
        self.limits = limits
        self.tls = tls

    def https_open(self, req):
        return self.do_open(_guarded(_GuardedHTTPSConnection, self.limits, self.tls), req, context=self.tls)


def guarded_transport(
    guard: Guard = PUBLIC_WEB,
    *,
    timeout_s: float = TIMEOUT_S,
    max_bytes: int = MAX_ARTICLE_BYTES,
) -> Transport:
    """The transport of article requests: every connection goes through `guard`, no proxy, and the page caps.
    It never follows a redirect itself (a 3xx raises HTTPError), so `get_page` checks every hop's URL and urllib
    never reaches its file or ftp handlers. A request with a `deadline` is stopped at the deadline by a
    watchdog on its sockets, wherever it waits (TimeoutError)."""
    tls = ssl.create_default_context()

    def send(req: Request) -> Response:
        req = dataclasses.replace(req, follow_redirects=False)
        watchdog = _Watchdog(req.deadline) if req.deadline is not None else None
        limits = _RequestLimits(guard, req.deadline, watchdog)
        handlers = (urllib.request.ProxyHandler({}), _GuardedHTTPHandler(limits), _GuardedHTTPSHandler(limits, tls))
        try:
            resp = build_transport(*handlers, timeout_s=timeout_s, max_bytes=max_bytes)(req)
            if watchdog is not None and watchdog.fired:  # the shutdown can end a read as a short, quiet EOF
                raise TimeoutError("request deadline passed")
            return resp
        except (urllib.error.HTTPError, TimeoutError):
            raise  # a full answer (a redirect or an error status) in time, or already a timeout
        except Exception as e:
            if watchdog is not None and watchdog.fired:
                raise TimeoutError("request deadline passed") from e
            raise
        finally:
            if watchdog is not None:
                watchdog.cancel()

    return send


# --- one page ----------------------------------------------------------------------------------------------


class Paywall(Exception):
    pass


@dataclass(frozen=True)
class Page:
    url: str  # the final URL, after redirects
    response: Response


def get_page(
    url: str,
    transport: Transport,
    guard: Guard = PUBLIC_WEB,
    *,
    deadline_s: float = ARTICLE_DEADLINE_S,
    accept: str = ACCEPT,
) -> Page:
    """GET a page and follow at most MAX_REDIRECTS redirects, checking every hop's URL with the guard (the
    guarded transport also checks every hop's addresses). All hops and the body share one deadline,
    `deadline_s` from now. `accept` is the Accept header (the source finder asks for feeds). Raises Blocked,
    Paywall (HTTP 402), HTTPError, TimeoutError or a network error."""
    deadline = time.monotonic() + deadline_s
    for _ in range(MAX_REDIRECTS + 1):
        guard.check_url(url)
        req = Request(url, headers={"Accept": accept}, follow_redirects=False, deadline=deadline)
        try:
            return Page(url, transport(req))
        except urllib.error.HTTPError as e:
            location = e.headers.get("Location") if e.headers else None
            e.close()
            if e.code == 402:
                raise Paywall("HTTP 402 (payment required)") from None
            if e.code in (301, 302, 303, 307, 308) and location:
                url = urllib.parse.urljoin(url, location.strip())
                continue
            raise
    raise Blocked(f"more than {MAX_REDIRECTS} redirects")


def page_text(resp: Response) -> tuple[str, bool]:
    """The page's readable text (cleaned, capped) and whether it looks like a paywall."""
    kind = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if kind and kind not in (*HTML_TYPES, "text/plain"):
        raise ValueError(f"not a web page ({kind})")
    html_text = _decode(resp)
    if kind == "text/plain":
        return fold(html_text, ARTICLE_TEXT_CHARS), False
    parser = _TextParser()
    parser.feed(html_text)
    parser.close()
    text = fold(parser.text(), ARTICLE_TEXT_CHARS)
    return text, looks_like_paywall(html_text, text)


PAYWALL_PHRASES = re.compile(
    r"subscribe to (continue|read)|subscribers only|for subscribers|already a subscriber|"
    r"réservé aux abonnés|reserve aux abonnes|abonnez-vous|déjà abonné|"
    r"هذا المقال (مخصص|متاح) للمشتركين|اشترك (الآن )?لمواصلة",
    re.IGNORECASE,
)
NOT_FREE = re.compile(r"[\"']isAccessibleForFree[\"']\s*:\s*[\"']?false", re.IGNORECASE)


def looks_like_paywall(html_text: str, text: str) -> bool:
    """A page marked not free (schema.org `isAccessibleForFree: false`), or a short page that asks to
    subscribe."""
    if NOT_FREE.search(html_text):
        return True
    return len(text) < PAYWALL_TEXT_CHARS and bool(PAYWALL_PHRASES.search(text))


CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9_.:-]+)""", re.IGNORECASE)


def _decode(resp: Response) -> str:
    """The body as text: the charset of the Content-Type header, else of a <meta> tag, else UTF-8."""
    m = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9_.:-]+)", resp.headers.get("content-type", ""), re.IGNORECASE)
    names = [m.group(1)] if m else []
    meta = CHARSET.search(resp.body[:4096])
    if meta:
        names.append(meta.group(1).decode("ascii"))
    for name in names:
        try:
            return resp.body.decode(codecs.lookup(name).name, errors="replace")
        except LookupError:
            continue
    return resp.body.decode("utf-8", errors="replace")


class _TextParser(HTMLParser):
    """Text of a page without scripts, styles and page furniture (navigation, header, footer, forms).

    The text inside <article> wins when it has enough of it, then <main>, then the whole page."""

    SKIP = frozenset(
        {"script", "style", "noscript", "template", "svg", "iframe", "nav", "header", "footer", "aside",
         "button", "select", "title"}
    )  # fmt: skip
    BLOCK = frozenset(
        {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "article", "section", "main",
         "blockquote", "pre", "tr", "td", "th", "table", "figcaption", "dd", "dt"}
    )  # fmt: skip
    VOID = frozenset({"br", "img", "hr", "meta", "link", "input", "source", "wbr", "area", "base", "col", "embed"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.inside = {"article": 0, "main": 0}
        self.parts: dict[str, list[str]] = {"article": [], "main": [], "all": []}

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            if tag == "br":
                self._add("\n")
            return
        if tag in self.SKIP:
            self.skip += 1
        if tag in self.inside:
            self.inside[tag] += 1
        if tag in self.BLOCK:
            self._add("\n")

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if self.inside.get(tag):
            self.inside[tag] -= 1
        if tag in self.BLOCK:
            self._add("\n")

    def handle_data(self, data):
        if not self.skip:
            self._add(data)

    def _add(self, data: str) -> None:
        self.parts["all"].append(data)
        for name, depth in self.inside.items():
            if depth:
                self.parts[name].append(data)

    def text(self) -> str:
        for name in ("article", "main", "all"):
            text = "".join(self.parts[name])
            if len(" ".join(text.split())) >= MIN_TEXT_CHARS or name == "all":
                return text
        return ""


# --- the read step -----------------------------------------------------------------------------------------


@dataclass
class Article:
    ref: str
    source_ref: str
    url: str
    status: str = "failed"
    text: str = ""
    error: str | None = field(default=None, repr=False)  # why it failed, for the warning; not saved

    def as_dict(self) -> dict:
        return {"ref": self.ref, "source_ref": self.source_ref, "url": self.url, "status": self.status,
                "text": self.text}  # fmt: skip


def is_google_news(item: dict) -> bool:
    return bool(item.get("via_google_news")) or urllib.parse.urlsplit(item.get("url", "")).hostname == (
        "news.google.com"
    )


@dataclass(frozen=True)
class PageRead:
    """One page read through the guard: its final URL, status (`ok`, `paywall` or `failed`), text (`ok` only),
    the publish time the page declares (aware UTC, or None) and why it failed."""

    url: str
    status: str
    text: str = ""
    published: dt.datetime | None = None
    error: str | None = None


def read_page(
    url: str, transport: Transport, guard: Guard = PUBLIC_WEB, *, deadline_s: float = ARTICLE_DEADLINE_S
) -> PageRead:
    """Fetch one page and read its text, paywall signs and publish time. Never raises for a page problem."""
    try:
        page = get_page(url, transport, guard, deadline_s=deadline_s)
        text, paywall = page_text(page.response)
        published = published_time(_decode(page.response))
    except Paywall:
        return PageRead(url, "paywall")
    except Exception as e:
        return PageRead(url, "failed", error=_reason(e))
    if paywall:
        return PageRead(page.url, "paywall", published=published)
    if len(text) < MIN_TEXT_CHARS:
        return PageRead(page.url, "failed", published=published, error="no article text found on the page")
    return PageRead(page.url, "ok", text, published)


def read_article(
    article: Article, transport: Transport, guard: Guard = PUBLIC_WEB, *, deadline_s: float = ARTICLE_DEADLINE_S
) -> Article:
    """Fetch one article and set its final URL, status and text. Never raises for a page problem."""
    found = read_page(article.url, transport, guard, deadline_s=deadline_s)
    article.url, article.status, article.text, article.error = found.url, found.status, found.text, found.error
    return article


# The publish time a page declares: a <meta> tag, a JSON-LD "datePublished", or a <time datetime> tag.
DATE_META = re.compile(
    r"""<meta\b[^>]*\b(?:property|name|itemprop)\s*=\s*["']?(?:article:published_time|og:published_time|"""
    r"""datePublished|pubdate|publishdate|publish-date|parsely-pub-date|sailthru\.date|dc\.date|"""
    r"""dc\.date\.issued|dcterms\.created)["']?[^>]*>""",
    re.IGNORECASE,
)
META_CONTENT = re.compile(r"""\bcontent\s*=\s*["']([^"']{6,40})["']""", re.IGNORECASE)
JSONLD_DATE = re.compile(r'"datePublished"\s*:\s*"([^"]{6,40})"')
TIME_TAG = re.compile(r"""<time\b[^>]*\bdatetime\s*=\s*["']([^"']{6,40})["']""", re.IGNORECASE)
DATE_SCAN_CHARS = 512 * 1024  # dates are in the head or near the top of the article


def published_time(html_text: str) -> dt.datetime | None:
    """The first publish time the page declares, as aware UTC, or None."""
    head = html_text[:DATE_SCAN_CHARS]
    found = [m.group(1) for tag in DATE_META.finditer(head) for m in [META_CONTENT.search(tag.group(0))] if m]
    found += JSONLD_DATE.findall(head)
    found += TIME_TAG.findall(head)
    for value in found:
        when = parse_date(value)
        if when is not None:
            return when
    return None


def _reason(e: BaseException) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, urllib.error.URLError) and isinstance(e.reason, BaseException):
        e = e.reason
    return f"{type(e).__name__}: {str(e)[:120]}"


def plan_articles(items: dict[str, dict], refs: Iterable[str]) -> tuple[list[Article], list[str]]:
    """One Article per known ref (repeats dropped), with refs a1, a2, ... in order, and the warnings for refs
    that are not in raw.json. Google News items are `feed_only` and are not fetched."""
    out: list[Article] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for ref in refs:
        if ref in seen:
            continue
        seen.add(ref)
        item = items.get(ref)
        if item is None:
            warnings.append(f"article not read: ref {ref} is not in raw.json")
            continue
        article = Article(f"a{len(out) + 1}", ref, str(item.get("url", "")))
        if is_google_news(item):
            article.status = "feed_only"
        out.append(article)
    return out, warnings


def read_into(
    run_dir: Path,
    refs: list[str],
    cancel: threading.Event,
    *,
    guard: Guard = PUBLIC_WEB,
    deadline_s: float = ARTICLE_DEADLINE_S,
) -> list[str]:
    """The read step of a run: fetch the articles of `refs` (items of `raw.json`) and write `articles.json`.

    Returns the warnings: one per article that failed and one per unknown ref. After a cancel, articles not
    started yet are left out of `articles.json` (the pipeline then stops at its next stage). Every request
    goes through `guarded_transport(guard)`; tests pass a guard that also allows their 127.0.0.1 server.
    """
    raw = json.loads((run_dir / "raw.json").read_text(encoding="utf-8"))
    items = {str(i.get("ref")): i for i in raw.get("items", [])}
    articles, warnings = plan_articles(items, refs)
    send = guarded_transport(guard)

    def work(article: Article) -> Article | None:
        if article.status == "feed_only":
            return article
        if cancel.is_set():
            return None
        return read_article(article, send, guard, deadline_s=deadline_s)

    with ThreadPoolExecutor(max_workers=ARTICLE_WORKERS) as pool:
        done = [a for a in pool.map(work, articles) if a is not None]
    for a in done:
        if a.status == "failed":
            source = items[a.source_ref].get("outlet") or items[a.source_ref].get("source") or "?"
            warnings.append(fold(f"article {a.ref} ({source}) not read: {a.error}"))
    data = {"articles": [a.as_dict() for a in done]}
    write_atomic(run_dir / "articles.json", json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return warnings
