"""Feed parsers, cleaning, sources.json and the fetch step end to end on the recorded fixtures."""

import json
import os
import textwrap
from datetime import UTC, datetime
from typing import ClassVar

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
    assert refs == [str(n) for n in range(1, 11)] + ["r1", "r2"]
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


# --- run_fetch: config, prefs and the run folder -----------------------------------------------------------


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


def test_run_fetch_creates_the_run_folder(tmp_path, fixtures, secret_file, monkeypatch):
    monkeypatch.setattr(reddit, "TOKENS", reddit.TokenCache())
    cfg = make_config(tmp_path, fixtures, secret_file)
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    set_pref(conn, "muted_sources", ["Lobste.rs"])
    out = brief.run_fetch(cfg, conn, now=NOW, transport=FakeTransport(), sleep=lambda s: None)
    assert out.run_id == "2026-11-28-0800"  # 07:00 UTC in Africa/Tunis
    assert out.run_dir == cfg.data_dir / "runs" / "2026-11-28-0800"
    assert out.run_dir.stat().st_mode & 0o077 == 0
    raw = load(out.run_dir / "raw.json")
    assert raw["version"] == 2 and raw["timezone"] == "Africa/Tunis" and raw["window_hours"] == 24
    assert not any(i["source"] == "Lobste.rs" for i in raw["items"])
    assert (out.run_dir / "brief.txt").read_text(encoding="utf-8") == out.brief
    with pytest.raises(FileExistsError):
        brief.run_fetch(cfg, conn, now=NOW, transport=FakeTransport(), sleep=lambda s: None)
    conn.close()


def test_run_fetch_trims_to_max_input_tokens(tmp_path, fixtures, secret_file):
    cfg = make_config(tmp_path, fixtures, secret_file, "[text]\nmax_input_tokens = 1000\n")
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    full = collect(fixtures, FakeTransport(), secret_file)
    assert brief.estimate_tokens(brief.build_brief(full, 10**9)[0]) > 400
    out = brief.run_fetch(cfg, conn, now=NOW, window_hours=24, transport=FakeTransport(), sleep=lambda s: None)
    assert brief.estimate_tokens(out.brief) <= 1000
    conn.close()


def test_urllib_transport_is_the_default_and_sends_the_user_agent(monkeypatch):
    seen = {}

    class FakeResp:
        status = 200
        headers: ClassVar[dict[str, str]] = {"Content-Type": "text/xml"}

        def read(self, n):
            return b"x" * 10

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout):
        seen["ua"] = req.get_header("User-agent")
        seen["timeout"] = timeout
        return FakeResp()

    monkeypatch.setattr(fetch.urllib.request, "urlopen", fake_urlopen)
    resp = fetch.urllib_transport(Request("https://example.com/feed"))
    assert resp.body == b"x" * 10 and resp.headers == {"content-type": "text/xml"}
    assert seen == {"ua": fetch.USER_AGENT, "timeout": fetch.TIMEOUT_S}


def test_urllib_transport_caps_the_size(monkeypatch):
    class Big:
        status = 200
        headers: ClassVar[dict[str, str]] = {}

        def read(self, n):
            return b"x" * n

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(fetch.urllib.request, "urlopen", lambda req, timeout: Big())
    with pytest.raises(fetch.TooLarge):
        fetch.urllib_transport(Request("https://example.com/feed"))
