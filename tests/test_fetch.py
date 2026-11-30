"""Feed parsers, cleaning, sources.json and the fetch step end to end on the recorded fixtures."""

import dataclasses
import email.message
import io
import json
import os
import textwrap
import threading
import urllib.error
import urllib.request
import urllib.response
from datetime import UTC, datetime

import pytest

from news_digest.config import RedditConfig, load_config_file
from news_digest.pipeline import brief, fetch, reddit
from news_digest.pipeline.fetch import Request, Response, Source, clean, normalize_url, parse_date, safe_url
from news_digest.store import db
from news_digest.store.prefs import set_pref
from tests.fake_http import FEEDS, FakeTransport

NOW = datetime(2026, 11, 28, 7, 0, tzinfo=UTC)
SINCE = datetime(2026, 11, 27, 7, 0, tzinfo=UTC)


def src(kind="rss", url="https://feeds.example.com/feed.xml", **kw) -> Source:
    defaults = {"section": "tech", "name": "Example", "type": kind, "url": url}
    defaults.update(kw)
    return Source(**defaults)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def secret_file(tmp_path):
    path = tmp_path / "reddit-secret"
    path.write_text("fake-reddit-secret-for-tests\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def collect(fixtures, transport, secret_file, muted=frozenset(), max_tokens=100_000):
    return brief.collect(
        fetch.load_sources(fixtures / "sources.json"),
        now=NOW,
        window_hours=24,
        timezone="Africa/Tunis",
        muted=set(muted),
        reddit_cfg=RedditConfig("abcdefgh1234", secret_file),
        transport=transport,
        reddit_options={"sleep": lambda s: None, "tokens": reddit.TokenCache()},
    )


# --- clean and URLs ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "char",
    ["\x00", "\x07", "\x1b", "\x7f", "\x85", "​", "‎", "‏", "‪", "‮", "⁦", "⁩", "؜", "﻿", "⁠"],
)
def test_clean_removes_control_and_bidi_characters(char):
    assert clean(f"safe{char} text{char}") == "safe text"


def test_clean_strips_html_entities_and_whitespace():
    assert clean("<p>A &amp; <b>B</b>\n\t C&#x202E;</p>") == "A & B C"


def test_clean_caps_the_length():
    out = clean("word " * 100, 20)
    assert len(out) <= 20 and out.endswith("...")


def test_clean_keeps_arabic_text():
    assert clean("<p>أخبار‏ اليوم</p>") == "أخبار اليوم"


def test_normalize_url_drops_tracking_fragment_and_slash():
    a = normalize_url("HTTPS://Example.COM/a/?utm_source=x&id=3&fbclid=y#top")
    assert a == "https://example.com/a?id=3"
    assert normalize_url("https://example.com/a") == a.replace("?id=3", "")


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("https://example.com/x", True),
        ("http://example.com", True),
        ("javascript:alert(1)", False),
        ("ftp://example.com", False),
        ("https://exa mple.com", False),
        ("/relative", False),
        ("", False),
        (None, False),
    ],
)
def test_safe_url(value, ok):
    assert bool(safe_url(value)) == ok


def test_parse_date_formats():
    assert parse_date("Fri, 27 Nov 2026 18:30:00 +0000") == datetime(2026, 11, 27, 18, 30, tzinfo=UTC)
    assert parse_date("2026-11-27T22:10:00.000-06:00") == datetime(2026, 11, 28, 4, 10, tzinfo=UTC)
    assert parse_date("2026-11-27T15:00:00Z") == datetime(2026, 11, 27, 15, tzinfo=UTC)
    assert parse_date("2026-11-27T15:00:00") == datetime(2026, 11, 27, 15, tzinfo=UTC)
    assert parse_date("not a date") is None
    assert parse_date(None) is None


# --- parsers, one per feed type ----------------------------------------------------------------------------


def test_parse_rss():
    items = fetch.parse_rss(src(), (FEEDS / "rss.xml").read_bytes())
    assert len(items) == 4
    skimming = items[0]
    assert skimming["title"] == "Fictional Bank of Examplia warns customers about card skimming"
    assert skimming["url"].endswith("?utm_source=rss&utm_medium=feed")
    assert skimming["published"] == "2026-11-27T18:30+00:00"
    assert "‮" not in skimming["desc"] and "<" not in skimming["desc"]
    assert skimming["desc"].startswith("The fictional bank said")
    assert items[1]["discussion_url"] == "https://security.example.com/2026/11/router-patch#comments"
    assert skimming["via_google_news"] is False


def test_parse_atom_prefers_published_and_alternate_link():
    items = fetch.parse_rss(src(), (FEEDS / "atom.xml").read_bytes())
    assert [i["url"] for i in items] == ["https://blog.example.org/runtime-9-1", "https://blog.example.org/cli-flags"]
    assert items[0]["published"] == "2026-11-27T15:00+00:00"
    assert items[1]["published"] == "2026-11-27T09:45+00:00"  # no <published>: <updated>
    assert items[1]["desc"] == "The flags --old-mode and --legacy stop working in version 10."


def test_parse_google_news_takes_the_outlet_and_no_description():
    source = src(url="https://news.google.com/rss/search?q=Sampleton")
    [item] = fetch.parse_rss(source, (FEEDS / "gnews.xml").read_bytes())
    assert item["title"] == "Sampleton city plans three new bus lines"
    assert item["outlet"] == "Sampleton Times"
    assert item["desc"] == ""
    assert item["via_google_news"] is True


def test_parse_hn():
    items = fetch.parse_hn(src("hn"), (FEEDS / "hn.json").read_bytes())
    assert [i["score"] for i in items] == [412, 233, 98]
    ask = items[1]
    assert ask["url"] == ask["discussion_url"] == "https://news.ycombinator.com/item?id=90000002"
    assert ask["comments"] == 301
    assert items[0]["published"] == "2026-11-27T20:00+00:00"


def test_parse_lobsters():
    items = fetch.parse_lobsters(src("lobsters"), (FEEDS / "lobsters.json").read_bytes())
    assert items[0]["desc"] == "databases, programming"
    assert items[0]["published"] == "2026-11-28T04:10+00:00"
    assert items[1]["url"] == "https://lobste.rs/s/zz9xx2"  # no url: the discussion
    assert (items[0]["score"], items[0]["comments"]) == (45, 12)


def test_parsers_drop_unsafe_urls_and_keep_fresh_drops_them():
    data = b"""<rss><channel>
      <item><title>Bad link</title><link>javascript:alert(1)</link><pubDate>DATE</pubDate></item>
      <item><title></title><link>https://ok.example.com/</link><pubDate>DATE</pubDate></item>
      <item><title>No date</title><link>https://ok.example.com/2</link></item>
      <item><title>Good</title><link>https://ok.example.com/3</link><pubDate>DATE</pubDate></item>
    </channel></rss>""".replace(b"DATE", b"Fri, 27 Nov 2026 18:30:00 +0000")
    items = fetch.parse_rss(src(), data)
    assert [i["title"] for i in fetch.keep_fresh(items, SINCE, 10)] == ["Good"]


def test_keep_fresh_sorts_by_score_or_time_and_caps():
    items = fetch.parse_hn(src("hn"), (FEEDS / "hn.json").read_bytes())
    assert [i["score"] for i in fetch.keep_fresh(items, SINCE, 2)] == [412, 233]
    feed = fetch.parse_rss(src(), (FEEDS / "rss.xml").read_bytes())
    fresh = fetch.keep_fresh(feed, SINCE, 10)
    assert [i["published"] for i in fresh] == sorted((i["published"] for i in fresh), reverse=True)
    assert all("Old story" not in i["title"] for i in fresh)


def test_fetch_feed_reports_errors_and_fills_since():
    transport = FakeTransport({"https://hn.algolia.com/": "hn.json"})
    url = "https://hn.algolia.com/api/v1/search_by_date?numericFilters=created_at_i>{since}"
    items, error = fetch.fetch_feed(src("hn", url), SINCE, NOW, transport)
    assert error is None and items
    assert transport.urls()[0].endswith(f"created_at_i>{int(SINCE.timestamp())}")
    items, error = fetch.fetch_feed(src(name="Gone"), SINCE, NOW, transport)
    assert items == [] and error == "Gone: HTTPError: HTTP Error 404: Not Found"
    bad = FakeTransport({"https://feeds.example.com/": Response(200, {}, b"<rss><channel><item>")})
    items, error = fetch.fetch_feed(src(), SINCE, NOW, bad)
    assert items == [] and error.startswith("Example: ParseError: ")


def test_min_hours_widens_the_window():
    transport = FakeTransport({"https://feeds.example.com/": "rss.xml"})
    narrow, _ = fetch.fetch_feed(src(), SINCE, NOW, transport)
    wide, _ = fetch.fetch_feed(src(min_hours=200), SINCE, NOW, transport)
    assert len(wide) == len(narrow) + 1


# --- sources.json ------------------------------------------------------------------------------------------


def test_fixture_sources_load(fixtures):
    sources = fetch.load_sources(fixtures / "sources.json")
    assert [s.type for s in sources.sources].count("reddit") == 1
    reddit_source = next(s for s in sources.sources if s.type == "reddit")
    assert (reddit_source.subreddit, reddit_source.limit, reddit_source.url) == ("examplehomelab", 5, None)
    assert next(s for s in sources.sources if s.name == "Sample Dev Blog").min_hours == 72


@pytest.mark.parametrize(
    ("change", "key"),
    [
        ({"type": "mastodon"}, "sources[0].type"),
        ({"section": "nope"}, "sources[0].section"),
        ({"url": "ftp://x"}, "sources[0].url"),
        ({"limit": 0}, "sources[0].limit"),
        ({"limit": True}, "sources[0].limit"),
        ({"min_hours": -1}, "sources[0].min_hours"),
        ({"colour": "red"}, "sources[0].colour"),
        ({"name": ""}, "sources[0].name"),
        ({"subreddit": "x"}, "sources[0].subreddit"),
        ({"type": "reddit", "url": None, "subreddit": "r/homelab"}, "sources[0].subreddit"),
        ({"type": "reddit", "url": None, "subreddit": "homelab", "min_hours": 48}, "sources[0].min_hours"),
    ],
)
def test_bad_sources(change, key):
    entry = {"section": "tech", "name": "A", "type": "rss", "url": "https://a.example.com/feed"}
    entry.update(change)
    entry = {k: v for k, v in entry.items() if v is not None}
    with pytest.raises(fetch.SourcesError) as exc:
        fetch.parse_sources({"sections": {"tech": "Tech"}, "sources": [entry]})
    assert any(f": {key}: " in e for e in exc.value.errors), exc.value.errors


def test_old_reddit_map_and_repeated_names_are_refused():
    entry = {"section": "tech", "name": "A", "type": "rss", "url": "https://a.example.com/feed"}
    with pytest.raises(fetch.SourcesError) as exc:
        fetch.parse_sources({"sections": {"tech": "Tech"}, "sources": [entry, entry], "reddit": {}})
    assert any(": reddit: unknown key" in e and "import" in e for e in exc.value.errors)
    assert any(": sources[1].name: repeats" in e for e in exc.value.errors)


def test_sources_file_errors(tmp_path):
    with pytest.raises(fetch.SourcesError, match="not found"):
        fetch.load_sources(tmp_path / "none.json")
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    with pytest.raises(fetch.SourcesError, match="invalid JSON"):
        fetch.load_sources(tmp_path / "bad.json")


# --- the whole fetch step on the fixtures ------------------------------------------------------------------


def test_fetch_writes_the_fixture_raw_and_brief(fixtures, secret_file, tmp_path):
    raw = collect(fixtures, FakeTransport(), secret_file)
    written, text = brief.write_run_files(tmp_path, raw, 100_000)
    assert load(tmp_path / "raw.json") == load(fixtures / "raw.json") == written
    assert (tmp_path / "brief.txt").read_text(encoding="utf-8") == (fixtures / "brief.txt").read_text(encoding="utf-8")
    assert text == (fixtures / "brief.txt").read_text(encoding="utf-8")


def test_refs_are_strings_feed_then_reddit(fixtures, secret_file):
    raw = collect(fixtures, FakeTransport(), secret_file)
    refs = [i["ref"] for i in raw["items"]]
    assert refs == [str(n) for n in range(1, 11)] + ["r1", "r2", "r3"]
    assert all(isinstance(r, str) for r in refs)


def test_duplicate_story_keeps_the_first_with_also_in(fixtures, secret_file):
    raw = collect(fixtures, FakeTransport(), secret_file)
    router = [i for i in raw["items"] if "router" in i["title"]]
    assert len(router) == 1 and router[0]["source"] == "Example Security Wire"
    assert router[0]["also_in"] == ["Hacker News"]
    assert raw["counts"]["Hacker News"] == 2


def test_reddit_posts_are_not_merged_into_feed_items(fixtures, secret_file):
    routes = dict(FakeTransport().routes)
    listing = json.loads((FEEDS / "reddit.json").read_text())
    listing["data"]["children"][2]["data"]["url"] = "https://security.example.com/2026/11/payment-app-2fa"
    routes["https://oauth.reddit.com/r/examplehomelab/top"] = Response(200, {}, json.dumps(listing).encode())
    raw = collect(fixtures, FakeTransport(routes), secret_file)
    same = [i for i in raw["items"] if i["url"] == "https://security.example.com/2026/11/payment-app-2fa"]
    assert [i["ref"] for i in same] == ["1", "r2"]


def test_muted_sources_and_outlets_are_skipped(fixtures, secret_file):
    transport = FakeTransport()
    raw = collect(fixtures, transport, secret_file, muted={"hacker news", "sampleton times", "r/examplehomelab"})
    sources = {i["source"] for i in raw["items"]}
    assert "Hacker News" not in sources and "r/examplehomelab" not in sources
    assert not any(i.get("outlet") == "Sampleton Times" for i in raw["items"])
    assert "Hacker News" not in raw["counts"]
    assert not transport.urls("https://hn.algolia.com/") and not transport.urls("https://oauth.reddit.com/")
    # The router story is now only in its first source, with no also_in.
    assert "also_in" not in next(i for i in raw["items"] if "router" in i["title"])


def test_times_follow_the_configured_time_zone(fixtures, secret_file):
    raw = collect(fixtures, FakeTransport(), secret_file)
    raw = {**raw, "timezone": "Asia/Tokyo"}
    text, _ = brief.build_brief(raw, 100_000)
    assert "times are Asia/Tokyo 'DD HH:MM'" in text
    assert "1 | Example Security Wire | 28 14:10 |" in text  # 05:10 UTC is 14:10 in Tokyo


# --- fetch_into: config, prefs, the given run folder, budget and cancel ----------------------------------


class Cancel(threading.Event):
    """A cancel flag whose waits end at once, so tests never sleep."""

    def wait(self, timeout=None):
        return self.is_set()


def make_config(tmp_path, fixtures, secret_file, extra=""):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "sources.json").write_text((fixtures / "sources.json").read_text(), encoding="utf-8")
    body = f"""
        data_dir = "{data_dir}"
        timezone = "Africa/Tunis"
        [reddit]
        client_id = "abcdefgh1234"
        client_secret_file = "{secret_file}"
    """
    path = tmp_path / "config.toml"
    path.write_text(textwrap.dedent(body) + extra, encoding="utf-8")
    return load_config_file(path)


def test_fetch_into_writes_into_the_given_folder(tmp_path, fixtures, secret_file, monkeypatch):
    monkeypatch.setattr(reddit, "TOKENS", reddit.TokenCache())
    cfg = make_config(tmp_path, fixtures, secret_file)
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    set_pref(conn, "muted_sources", ["Lobste.rs"])
    run_dir = tmp_path / "some-run"
    run_dir.mkdir()
    warnings = brief.fetch_into(cfg, conn, run_dir, 24, Cancel(), transport=FakeTransport(), now=NOW)
    assert sorted(p.name for p in run_dir.iterdir()) == ["brief.txt", "raw.json"]
    assert not (cfg.data_dir / "runs").exists()  # fetch never makes run folders
    raw = load(run_dir / "raw.json")
    assert warnings == raw["warnings"] == []
    assert raw["version"] == 2 and raw["timezone"] == "Africa/Tunis" and raw["window_hours"] == 24
    assert not any(i["source"] == "Lobste.rs" for i in raw["items"])
    conn.close()


def test_fetch_into_needs_an_existing_folder(tmp_path, fixtures, secret_file):
    cfg = make_config(tmp_path, fixtures, secret_file)
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    with pytest.raises(FileNotFoundError):
        brief.fetch_into(cfg, conn, tmp_path / "missing", 24, Cancel(), transport=FakeTransport(), now=NOW)
    conn.close()


def test_fetch_into_returns_warnings_not_feed_errors(tmp_path, fixtures, secret_file):
    cfg = make_config(tmp_path, fixtures, secret_file)
    cfg = dataclasses.replace(cfg, reddit=None)
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    warnings = brief.fetch_into(cfg, conn, tmp_path, 24, Cancel(), transport=FakeTransport(), now=NOW)
    assert warnings == []  # Reddit not set up: no warning in the digest (W2)
    assert load(tmp_path / "raw.json")["errors"] == ["Example Broken Feed: HTTPError: HTTP Error 404: Not Found"]
    conn.close()


def test_fetch_into_paces_with_the_fetch_config(tmp_path, fixtures, secret_file, monkeypatch):
    cfg = make_config(tmp_path, fixtures, secret_file, "[fetch]\nmin_interval_s = 1.5\n")
    seen = {}

    def fake_fetch_feeds(sources, since, now, transport, cancel=None, **kw):
        seen.update(kw)
        return [(s, [], None) for s in sources]

    monkeypatch.setattr(brief, "fetch_feeds", fake_fetch_feeds)
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    brief.fetch_into(cfg, conn, tmp_path, 24, Cancel(), transport=FakeTransport(), now=NOW)
    conn.close()
    assert seen == {"pacing": cfg.fetch} and cfg.fetch.min_interval_s == 1.5


def test_fetch_into_trims_to_the_brief_budget(tmp_path, fixtures, secret_file):
    cfg = make_config(tmp_path, fixtures, secret_file, "[text]\nmax_input_tokens = 1000\n")
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    run = tmp_path / "run"
    run.mkdir()
    # No budget given: the whole max_input_tokens of the shortlist task.
    brief.fetch_into(cfg, conn, run, 24, Cancel(), transport=FakeTransport(), now=NOW)
    assert brief.estimate_tokens((run / "brief.txt").read_text(encoding="utf-8")) <= 1000
    budget = brief.brief_budget(1000, "x" * 2400)  # other inputs of about 600 tokens
    assert budget == 400
    warnings = brief.fetch_into(cfg, conn, run, 24, Cancel(), brief_tokens=budget, transport=FakeTransport(), now=NOW)
    assert brief.estimate_tokens((run / "brief.txt").read_text(encoding="utf-8")) <= 400
    assert any(w.startswith("brief trimmed to fit its budget of 400 tokens (estimated)") for w in warnings)
    conn.close()


def test_brief_budget_never_goes_below_zero():
    assert brief.brief_budget(100, "x" * 4000) == 0
    assert brief.brief_budget(100) == 100


def test_source_types_name_every_active_source(fixtures, secret_file):
    raw = collect(fixtures, FakeTransport(), secret_file, muted={"lobste.rs"})
    assert raw["source_types"] == {
        "Example Security Wire": "rss",
        "Sample Dev Blog": "rss",
        "Example Broken Feed": "rss",  # 0 items, still listed
        "Hacker News": "hn",
        "Sampleton news (Google News)": "rss",
        "r/examplehomelab": "reddit",
    }
    assert set(raw["source_types"]) == set(raw["counts"])


def test_not_read_lists_the_subreddits_of_a_skipped_reddit(fixtures):
    raw = brief.collect(
        fetch.load_sources(fixtures / "sources.json"),
        now=NOW,
        window_hours=24,
        timezone="Africa/Tunis",
        muted=set(),
        reddit_cfg=None,
        transport=FakeTransport(),
    )
    assert raw["not_read"] == ["r/examplehomelab"]
    assert raw["counts"]["r/examplehomelab"] == 0 and raw["source_types"]["r/examplehomelab"] == "reddit"


def test_zero_score_and_comments_are_kept(fixtures, secret_file):
    raw = collect(fixtures, FakeTransport(), secret_file)
    r3 = next(i for i in raw["items"] if i["ref"] == "r3")
    assert (r3["score"], r3["comments"]) == (0, 0)
    text, _ = brief.build_brief(raw, 100_000)
    assert "r3 | r/examplehomelab | 28 00:00 | 0p/0c |" in text
    assert brief._tidy({"ref": "1", "source": "S", "score": 0, "x": False, "y": None, "z": "", "w": []}) == {
        "ref": "1",
        "source": "S",
        "score": 0,
    }


def test_cancel_skips_feeds_and_reddit_but_writes_the_files(tmp_path, fixtures, secret_file):
    cfg = make_config(tmp_path, fixtures, secret_file)
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    cancel = Cancel()
    cancel.set()
    transport = FakeTransport()
    warnings = brief.fetch_into(cfg, conn, tmp_path, 24, cancel, transport=transport, now=NOW)
    assert transport.requests == []
    assert load(tmp_path / "raw.json")["items"] == []
    assert warnings == ["Reddit stopped: cancelled; 1 subreddit(s) not read"]
    assert load(tmp_path / "raw.json")["not_read"] == ["r/examplehomelab"]
    conn.close()


# --- urllib transport (a fake HTTPS handler, no sockets) ----------------------------------------------------


class FakeHttps(urllib.request.HTTPSHandler):
    """Answers https requests from `pages` (url -> (status, headers, body)) and records them."""

    def __init__(self, pages):
        super().__init__()
        self.pages = pages
        self.seen: list[tuple[str, dict[str, str]]] = []

    def https_open(self, req):
        self.seen.append((req.full_url, dict(req.header_items())))
        code, headers, body = self.pages.get(req.full_url, (404, {}, b""))
        msg = email.message.Message()
        for k, v in headers.items():
            msg[k] = v
        resp = urllib.response.addinfourl(io.BytesIO(body), msg, req.full_url, code)
        resp.msg = "Found" if code == 302 else "OK"
        return resp


@pytest.fixture
def fake_https(monkeypatch):
    def install(pages):
        handler = FakeHttps(pages)
        real = urllib.request.build_opener
        monkeypatch.setattr(fetch.urllib.request, "build_opener", lambda *h: real(handler, *h))
        return handler

    return install


REDIRECT = {
    "https://api.example.com/start": (302, {"Location": "https://other.example.net/steal"}, b""),
    "https://other.example.net/steal": (200, {"Content-Type": "text/plain"}, b"moved"),
}


def test_urllib_transport_sends_the_user_agent_and_lowercases_headers(fake_https):
    handler = fake_https({"https://example.com/feed": (200, {"Content-Type": "text/xml"}, b"x" * 10)})
    resp = fetch.urllib_transport(Request("https://example.com/feed"))
    assert resp.status == 200 and resp.body == b"x" * 10 and resp.headers == {"content-type": "text/xml"}
    assert handler.seen[0][1]["User-agent"] == fetch.USER_AGENT


def test_urllib_transport_caps_the_size(fake_https):
    fake_https({"https://example.com/big": (200, {}, b"x" * (fetch.MAX_BYTES + 1))})
    with pytest.raises(fetch.TooLarge):
        fetch.urllib_transport(Request("https://example.com/big"))


def test_feed_requests_follow_redirects(fake_https):
    handler = fake_https(REDIRECT)
    assert fetch.urllib_transport(Request("https://api.example.com/start")).body == b"moved"
    assert [url for url, _ in handler.seen] == ["https://api.example.com/start", "https://other.example.net/steal"]


def test_requests_with_credentials_never_follow_a_redirect(fake_https):
    handler = fake_https(REDIRECT)
    req = Request("https://api.example.com/start", headers={"Authorization": "bearer x"}, follow_redirects=False)
    with pytest.raises(urllib.error.HTTPError) as exc:
        fetch.urllib_transport(req)
    assert exc.value.code == 302
    assert [url for url, _ in handler.seen] == ["https://api.example.com/start"]  # nothing sent to the target
