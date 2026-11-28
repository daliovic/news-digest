"""The read step (pipeline/articles.py): pages from a local test server on 127.0.0.1, and the SSRF guard.

The production guard (`PUBLIC_WEB`) refuses loopback, so the server tests use a test guard that allows
127.0.0.1 and the server's port only. The production rule is tested on its own, with address literals and an
injected resolver, so no test resolves a real name or opens a connection outside loopback (the conftest guard).
"""

import ipaddress
import json
import socket
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from news_digest.pipeline import articles, digest
from news_digest.pipeline.articles import (
    ARTICLE_TEXT_CHARS,
    MAX_REDIRECTS,
    PUBLIC_WEB,
    Blocked,
    Guard,
    Paywall,
    get_page,
    guarded_transport,
    is_public_address,
    page_text,
    read_into,
)
from news_digest.pipeline.fetch import Request, Response, TooLarge, is_google_news, load_sources
from tests.local_http import base_url, loopback_guard, names, serve

STORY = (
    "The Fictional Water Board of Sampleton said on Monday that tap water will be cut in three districts on "
    "Thursday from 08:00 to 16:00 for pipe repairs. Residents should store water the day before. "
)
ARTICLE_HTML = f"""<!doctype html><html><head><title>Water cut</title><style>p {{color: red}}</style>
<script>var secret = "do not read";</script></head><body>
<nav><a href="/">Home</a> <a href="/news">News</a></nav>
<header>Sampleton Daily</header>
<article><h1>Water cut on Thursday</h1><p>{STORY}</p><p>More details &amp; maps follow.</p></article>
<aside>Most read</aside><footer>Copyright Sampleton Daily</footer></body></html>"""
PAYWALL_HTML = """<html><body><article><h1>Bank fees rise</h1><p>The Fictional Bank of Examplia will raise
its fees.</p><div class="paywall">This article is for subscribers only. Subscribe to continue reading.</div>
</article></body></html>"""
NOT_FREE_HTML = (
    '<html><head><script type="application/ld+json">{"@type": "NewsArticle", "isAccessibleForFree": "False"}'
    f"</script></head><body><article><p>{STORY * 3}</p></article></body></html>"
)
GNEWS_URL = "https://news.google.com/rss/articles/CBMiOpaqueId?oc=5"
DRIP_BYTES = 20
HOPS = {"/hop1": "/hop2", "/hop2": "/hop3", "/hop3": "/ok"}  # each hop waits 0.4 s before it redirects
HUGE_BYTES = articles.MAX_ARTICLE_BYTES + 1024


class Pages(BaseHTTPRequestHandler):
    """The test server's pages. `self.server.seen` records every path asked for."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.seen.append(self.path)
        port = self.server.server_address[1]
        routes = {
            "/ok": (200, "text/html; charset=utf-8", ARTICLE_HTML.encode()),
            "/paywall": (200, "text/html", PAYWALL_HTML.encode()),
            "/not-free": (200, "text/html", NOT_FREE_HTML.encode()),
            "/payment": (402, "text/html", b"<p>Pay first</p>"),
            "/forbidden": (403, "text/html", b"<p>No bots</p>"),
            "/latin1": (200, "text/html; charset=iso-8859-1", f"<p>{STORY} Café à Tunis.</p>".encode("latin-1")),
            "/pdf": (200, "application/pdf", b"%PDF-1.7 " + STORY.encode()),
            "/empty": (200, "text/html", b"<html><body><nav>Menu</nav><p>Hi</p></body></html>"),
            "/long": (200, "text/html", f"<article><p>{STORY * 40}</p></article>".encode()),
        }
        redirects = {
            "/redirect": "/ok",
            "/redirect-abs": f"http://127.0.0.1:{port}/ok",
            "/redirect-private": f"http://10.0.0.7:{port}/ok",
            "/redirect-private-name": f"http://intranet.example:{port}/ok",
            "/redirect-file": "file:///etc/passwd",
            "/redirect-port": f"http://127.0.0.1:{port + 1}/ok",
            "/loop": "/loop",
        }
        if self.path in redirects:
            self.send_response(302)
            self.send_header("Location", redirects[self.path])
            self.end_headers()
            return
        if self.path == "/slow":
            time.sleep(1.5)
        if self.path in HOPS:
            time.sleep(0.4)
            self.send_response(302)
            self.send_header("Location", HOPS[self.path])
            self.end_headers()
            return
        if self.path == "/drip-headers":
            try:
                self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                for _ in range(DRIP_BYTES):  # the headers never end: one byte every 0.2 s
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.2)
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True
            return
        if self.path == "/drip":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(DRIP_BYTES))
            self.end_headers()
            try:
                for _ in range(DRIP_BYTES):  # one byte every 0.2 s: each gap is under the socket timeout
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.2)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the client gave up at its deadline
            return
        if self.path == "/huge":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            chunk = b"<p>" + b"x" * 65_530 + b"</p>"
            sent = 0
            try:
                while sent < HUGE_BYTES:
                    self.wfile.write(chunk)
                    sent += len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the client stopped reading at its cap
            return
        status, kind, body = routes.get(self.path, (404, "text/html", b"<p>Not found</p>"))
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def server():
    with serve(Pages) as srv:
        yield srv


def base(srv) -> str:
    return base_url(srv)


def transport_for(guard: Guard, **caps):
    return guarded_transport(guard, **{"timeout_s": 0.5, **caps})


# A guard that refuses every address: for read steps that must not open any connection.
REFUSE_ALL = Guard(allow=lambda ip: False, resolve=names({}))


# --- the production rule -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "127.8.9.10",
        "10.1.2.3",
        "172.16.0.5",
        "192.168.1.10",
        "100.64.0.1",  # CGNAT
        "100.100.100.100",  # Tailscale's MagicDNS address, in 100.64.0.0/10
        "169.254.169.254",  # link-local (cloud metadata)
        "0.0.0.0",
        "224.0.0.1",
        "255.255.255.255",
        "::1",
        "::",
        "::ffff:127.0.0.1",  # IPv4-mapped loopback
        "::ffff:10.0.0.1",
        "fd00::1",  # unique local
        "fe80::1",  # link-local
        "ff02::1",  # multicast
        "fd7a:115c:a1e0::1",  # Tailscale's IPv6 range (unique local)
        "::7f00:1",  # IPv4-compatible loopback (::/96)
        "::808:808",  # IPv4-compatible, even with a public IPv4 inside
        "64:ff9b::a00:1",  # NAT64 with 10.0.0.1 inside
        "64:ff9b::7f00:1",  # NAT64 with 127.0.0.1 inside
        "fec0::1",  # site-local (deprecated)
    ],
)
def test_production_guard_refuses_non_public_addresses(address):
    assert not is_public_address(ipaddress.ip_address(address))
    with pytest.raises(Blocked, match="non-public"):
        PUBLIC_WEB.addresses(address, 443)


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "64:ff9b::808:808"])
def test_production_guard_allows_public_addresses(address):
    assert PUBLIC_WEB.addresses(address, 443) == [address]


def test_production_guard_refuses_a_name_that_resolves_to_a_private_address():
    guard = Guard(resolve=names({"intranet.example": ["192.168.0.20"], "mixed.example": ["8.8.8.8", "10.0.0.9"]}))
    with pytest.raises(Blocked, match=r"192\.168\.0\.20"):
        guard.addresses("intranet.example", 80)
    with pytest.raises(Blocked, match=r"10\.0\.0\.9"):  # one private address is enough to refuse the host
        guard.addresses("mixed.example", 443)
    with pytest.raises(Blocked, match="does not resolve"):
        guard.addresses("unknown.example", 443)


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://example.com:8765/", "port 8765"),
        ("https://example.com:8443/", "port 8443"),
        ("http://127.0.0.1:8765/", "port 8765"),
        ("file:///etc/passwd", "scheme 'file'"),
        ("ftp://example.com/x", "scheme 'ftp'"),
        ("javascript:alert(1)", "scheme 'javascript'"),
        ("http:///nohost", "no host"),
        ("http://example.com:99999/", "not a valid URL"),
    ],
)
def test_production_guard_refuses_other_schemes_and_ports(url, reason):
    with pytest.raises(Blocked, match=reason):
        PUBLIC_WEB.check_url(url)


def test_production_guard_never_connects_to_loopback(server):
    """The real guarded transport refuses the local server itself: by port, and by address on port 80."""
    send = transport_for(PUBLIC_WEB)
    with pytest.raises(Blocked, match="port"):
        get_page(base(server) + "/ok", send)
    for url in ("http://127.0.0.1/ok", "http://[::1]/ok", "https://127.0.0.1/ok"):
        with pytest.raises(Blocked, match="non-public"):
            get_page(url, send)
    guard = Guard(resolve=names({"localhost": ["127.0.0.1", "::1"]}))
    with pytest.raises(Blocked, match="non-public"):
        get_page("http://localhost/ok", transport_for(guard), guard)
    assert server.seen == []


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_the_address_check_runs_inside_the_connection(scheme):
    """A name that passes the URL check but resolves to a private address is refused by the HTTP and HTTPS
    connections themselves, before any socket is opened."""
    guard = Guard(resolve=names({"news.example": ["10.20.30.40"]}))
    with pytest.raises(Blocked, match=r"10\.20\.30\.40"):
        get_page(f"{scheme}://news.example/story", transport_for(guard), guard)


def test_connections_use_the_addresses_the_guard_checked(server):
    """The connection goes to the address the guard resolved (no second lookup that could give another one):
    the system resolver is never asked for this name (the conftest guard would refuse it)."""
    port = server.server_address[1]
    guard = loopback_guard(server, names({"sampleton.test": ["127.0.0.1"]}))
    page = get_page(f"http://sampleton.test:{port}/ok", transport_for(guard), guard)
    assert page.response.status == 200 and server.seen == ["/ok"]


# --- pages from the local server ---------------------------------------------------------------------------


def test_reads_an_article_without_page_furniture(server):
    guard = loopback_guard(server)
    page = get_page(base(server) + "/ok", transport_for(guard), guard)
    text, paywall = page_text(page.response)
    assert not paywall
    assert text.startswith("Water cut on Thursday The Fictional Water Board")
    assert "More details & maps follow." in text
    for furniture in ("Home", "Sampleton Daily", "Most read", "Copyright", "secret", "color"):
        assert furniture not in text


@pytest.mark.parametrize("path", ["/redirect", "/redirect-abs"])
def test_follows_a_redirect_and_keeps_the_final_url(server, path):
    guard = loopback_guard(server)
    page = get_page(base(server) + path, transport_for(guard), guard)
    assert page.url == base(server) + "/ok"
    assert server.seen == [path, "/ok"]


def test_a_redirect_to_a_private_address_is_refused_before_connecting(server):
    guard = loopback_guard(server)
    with pytest.raises(Blocked, match=r"non-public address \(10\.0\.0\.7\)"):
        get_page(base(server) + "/redirect-private", transport_for(guard), guard)
    assert server.seen == ["/redirect-private"]


def test_a_redirect_to_a_name_with_a_private_address_is_refused(server):
    guard = loopback_guard(server, names({"intranet.example": ["192.168.1.5"]}))
    with pytest.raises(Blocked, match=r"192\.168\.1\.5"):
        get_page(base(server) + "/redirect-private-name", transport_for(guard), guard)


@pytest.mark.parametrize(("path", "reason"), [("/redirect-file", "scheme 'file'"), ("/redirect-port", "port")])
def test_a_redirect_to_another_scheme_or_port_is_refused(server, path, reason):
    guard = loopback_guard(server)
    with pytest.raises(Blocked, match=reason):
        get_page(base(server) + path, transport_for(guard), guard)


def test_the_guarded_transport_never_follows_a_redirect_itself(server):
    guard = loopback_guard(server)
    with pytest.raises(urllib.error.HTTPError) as exc:
        transport_for(guard)(Request(base(server) + "/redirect", follow_redirects=True))
    assert exc.value.code == 302 and server.seen == ["/redirect"]


def test_redirects_are_capped(server):
    guard = loopback_guard(server)
    with pytest.raises(Blocked, match=f"more than {MAX_REDIRECTS} redirects"):
        get_page(base(server) + "/loop", transport_for(guard), guard)
    assert len(server.seen) == MAX_REDIRECTS + 1


def test_a_dripping_body_stops_at_the_deadline(server):
    """A body that sends a byte every 0.2 s never trips the 0.5 s socket timeout; the deadline stops it."""
    guard = loopback_guard(server)
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="deadline"):
        get_page(base(server) + "/drip", transport_for(guard), guard, deadline_s=1.0)
    assert time.monotonic() - started < 2.0  # the deadline plus about one second (the drip alone takes 4 s)


def test_dripping_headers_stop_at_the_deadline(server):
    """The status line and headers are read before the body: the deadline stops them too."""
    guard = loopback_guard(server)
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="deadline"):
        get_page(base(server) + "/drip-headers", transport_for(guard), guard, deadline_s=1.0)
    assert time.monotonic() - started < 2.0  # the deadline plus about one second (the drip alone takes 4 s)


def test_a_stalled_tls_handshake_stops_at_the_deadline():
    """A server that accepts the connection and never answers the TLS hello: the deadline stops the
    handshake, long before the 5 s socket timeout."""
    listener = socket.create_server(("127.0.0.1", 0))
    accepted = []
    thread = threading.Thread(target=lambda: accepted.append(listener.accept()), daemon=True)
    thread.start()
    try:
        port = listener.getsockname()[1]
        guard = loopback_guard(port)
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="deadline"):
            get_page(f"https://127.0.0.1:{port}/", transport_for(guard, timeout_s=5.0), guard, deadline_s=1.0)
        assert time.monotonic() - started < 2.0
    finally:
        thread.join(timeout=1)
        for conn, _ in accepted:
            conn.close()
        listener.close()


def test_guard_connect_tries_no_address_after_the_deadline():
    """With the deadline passed, no address is tried (a connection to 8.8.8.8 would fail the conftest guard)."""
    with pytest.raises(TimeoutError, match="deadline"):
        PUBLIC_WEB.connect("8.8.8.8", 443, 10.0, deadline=time.monotonic() - 1)


def test_one_deadline_covers_every_redirect_hop(server):
    """Each hop is quick enough for the socket timeout, but the three of them together pass the deadline."""
    guard = loopback_guard(server)
    started = time.monotonic()
    with pytest.raises((TimeoutError, urllib.error.URLError)):
        get_page(base(server) + "/hop1", transport_for(guard), guard, deadline_s=1.0)
    assert time.monotonic() - started < 1.6
    assert "/ok" not in server.seen


def test_a_slow_page_times_out(server):
    guard = loopback_guard(server)
    started = time.monotonic()
    with pytest.raises((TimeoutError, urllib.error.URLError)):
        get_page(base(server) + "/slow", transport_for(guard, timeout_s=0.3), guard)
    assert time.monotonic() - started < 1.4


def test_a_huge_page_is_cut_at_the_size_cap(server):
    guard = loopback_guard(server)
    with pytest.raises(TooLarge, match="2 MB"):
        get_page(base(server) + "/huge", transport_for(guard), guard)


def test_http_402_is_a_paywall_and_other_errors_raise(server):
    guard = loopback_guard(server)
    with pytest.raises(Paywall):
        get_page(base(server) + "/payment", transport_for(guard), guard)
    with pytest.raises(urllib.error.HTTPError) as exc:
        get_page(base(server) + "/forbidden", transport_for(guard), guard)
    assert exc.value.code == 403


# --- text and paywall checks -------------------------------------------------------------------------------


def html(body: str, kind: str = "text/html") -> Response:
    return Response(200, {"content-type": kind}, body.encode("utf-8"))


def test_paywall_pages():
    assert page_text(html(PAYWALL_HTML))[1]  # short and asks to subscribe
    assert page_text(html(NOT_FREE_HTML))[1]  # schema.org isAccessibleForFree false
    long_with_phrase = f"<article><p>{STORY * 8}</p><p>Already a subscriber? Log in.</p></article>"
    assert not page_text(html(long_with_phrase))[1]  # a full article with a log-in line is not a paywall


def test_text_is_capped_and_cleaned():
    text, _ = page_text(html(f"<article><p>{STORY * 40}</p><p>a‮b​c</p></article>"))
    assert len(text) <= ARTICLE_TEXT_CHARS and text.endswith("...")
    text, _ = page_text(html(f"<p>{STORY}</p><p>x‮y​z &lt;b&gt;</p>"))
    assert text.endswith("xyz <b>")  # bidi and zero-width characters dropped, entities decoded once


def test_article_text_wins_over_the_rest_of_the_page():
    page = f"<main><p>Short intro.</p></main><div>Sidebar text</div><article><p>{STORY}</p></article>"
    assert page_text(html(page))[0] == STORY.strip()
    short_article = f"<article><p>Tiny.</p></article><p>{STORY}</p>"  # too little in <article>: the whole page
    assert STORY.strip() in page_text(html(short_article))[0]


def test_a_body_wrapped_in_a_form_is_read():
    """ASP.NET WebForms pages put the whole body in one <form>."""
    page = f'<html><body><form id="aspnetForm" method="post"><article><p>{STORY}</p></article></form></body></html>'
    assert page_text(html(page))[0] == STORY.strip()


def test_a_page_without_a_head_end_tag_is_read():
    page = f"<html><head><title>Water cut</title><meta charset='utf-8'><body><p>{STORY}</p></body></html>"
    assert page_text(html(page))[0] == STORY.strip()


def test_charset_from_meta_and_plain_text():
    body = f'<meta charset="windows-1256"><p>{STORY}</p>'.encode("cp1256") + "<p>تونس</p>".encode("cp1256")
    assert page_text(Response(200, {"content-type": "text/html"}, body))[0].endswith("تونس")
    assert page_text(html(f"{STORY} <not a tag>", "text/plain"))[0].endswith("<not a tag>")


def test_other_content_types_are_refused():
    with pytest.raises(ValueError, match="application/pdf"):
        page_text(Response(200, {"content-type": "application/pdf"}, b"%PDF"))


# --- the read step -----------------------------------------------------------------------------------------


def write_raw(run_dir, srv, extra=()):
    b = base(srv)
    items = [
        {"ref": "1", "source": "Sampleton Daily", "url": b + "/redirect"},
        {"ref": "2", "source": "Examplia Money", "url": b + "/paywall"},
        {"ref": "3", "source": "Slow Site", "url": b + "/slow"},
        {"ref": "4", "source": "Google News FR", "via_google_news": True, "url": GNEWS_URL},
        {"ref": "5", "source": "Big Site", "url": b + "/huge"},
        {"ref": "6", "source": "Latin Site", "url": b + "/latin1"},
        {"ref": "7", "source": "Docs", "url": b + "/pdf"},
        {"ref": "8", "source": "Shell", "url": b + "/empty"},
        {"ref": "r1", "source": "r/example", "url": b + "/redirect-private"},
        {"ref": "9", "source": "Long Site", "url": b + "/long"},
        *extra,
    ]
    (run_dir / "raw.json").write_text(json.dumps({"version": 2, "items": items}), encoding="utf-8")


def test_read_into_writes_articles_json_with_every_status(server, tmp_path):
    write_raw(tmp_path, server)
    guard = loopback_guard(server)
    refs = ["1", "2", "3", "4", "5", "1", "6", "7", "8", "r1", "9", "404"]
    warnings = read_into(tmp_path, refs, threading.Event(), guard=guard, deadline_s=1.0)
    saved = json.loads((tmp_path / "articles.json").read_text(encoding="utf-8"))["articles"]
    by_source = {a["source_ref"]: a for a in saved}
    assert [a["ref"] for a in saved] == [f"a{n}" for n in range(1, 11)]  # repeats dropped, unknown ref skipped
    assert [a["source_ref"] for a in saved] == ["1", "2", "3", "4", "5", "6", "7", "8", "r1", "9"]
    assert {k: by_source[k]["status"] for k in by_source} == {
        "1": "ok",
        "2": "paywall",
        "3": "failed",
        "4": "feed_only",
        "5": "failed",
        "6": "ok",
        "7": "failed",
        "8": "failed",
        "r1": "failed",
        "9": "ok",
    }
    assert by_source["1"]["url"] == base(server) + "/ok"  # the final URL after the redirect
    assert by_source["1"]["text"].startswith("Water cut on Thursday")
    assert by_source["6"]["text"].endswith("Café à Tunis.")
    assert len(by_source["9"]["text"]) <= ARTICLE_TEXT_CHARS
    assert by_source["4"]["url"].startswith("https://news.google.com/")  # kept, never fetched
    assert all(a["text"] == "" for a in saved if a["status"] != "ok")
    assert set(saved[0]) == {"ref", "source_ref", "url", "status", "text"}
    assert "/redirect-private" in server.seen and "/ok" in server.seen
    assert warnings[0] == "article not read: ref 404 is not in raw.json"
    failed = {w.split(" ")[1] for w in warnings[1:]}
    assert failed == {by_source[k]["ref"] for k in ("3", "5", "7", "8", "r1")}
    assert any("(Big Site) not read: TooLarge" in w for w in warnings)
    assert any("(r/example) not read: Blocked" in w and "10.0.0.7" in w for w in warnings)
    assert any("(Shell) not read: no article text" in w for w in warnings)


def test_google_news_items_are_never_fetched(tmp_path):
    items = [
        {"ref": "1", "source": "Google News", "url": "https://news.google.com/rss/articles/X?oc=5"},
        {"ref": "2", "source": "Flagged", "via_google_news": True, "url": "https://news.google.com/a"},
    ]
    (tmp_path / "raw.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    assert read_into(tmp_path, ["1", "2"], threading.Event(), guard=REFUSE_ALL) == []  # no request, no warning
    saved = json.loads((tmp_path / "articles.json").read_text(encoding="utf-8"))["articles"]
    assert [a["status"] for a in saved] == ["feed_only", "feed_only"]


def test_a_cancel_leaves_unstarted_articles_out(tmp_path):
    items = [{"ref": "1", "source": "S", "url": "https://example.com/a"}]
    items.append({"ref": "2", "source": "G", "url": "https://news.google.com/rss/articles/X"})
    (tmp_path / "raw.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    cancel = threading.Event()
    cancel.set()
    assert read_into(tmp_path, ["1", "2"], cancel, guard=REFUSE_ALL) == []  # no request, no warning
    saved = json.loads((tmp_path / "articles.json").read_text(encoding="utf-8"))["articles"]
    assert [(a["ref"], a["status"]) for a in saved] == [("a2", "feed_only")]


def test_the_brief_budget_reserves_the_article_cap():
    assert digest.ARTICLE_TEXT_CHARS is ARTICLE_TEXT_CHARS


def test_tunisia_example_sources_use_direct_feeds():
    """Only the sources with no direct publisher feed stay on Google News (docs/research/direct-feeds.md)."""
    sources = load_sources(Path(__file__).resolve().parent.parent / "examples" / "sources.tunisia.json")
    gnews = sorted(s.name for s in sources.sources if is_google_news(s))
    assert gnews == [f"{n} (Google News, feed text only)" for n in ("Anthropic", "Reuters", "TAP")]
    assert {s.subreddit for s in sources.sources if s.type == "reddit"} == {
        "cybersecurity", "programming", "technology", "LocalLLaMA", "ClaudeAI", "worldnews", "Tunisia"
    }  # fmt: skip
    assert "ilboursa" not in json.dumps([s.url for s in sources.sources])  # strict XML parser: left out
