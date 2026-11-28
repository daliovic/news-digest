"""The reddit source on Reddit's OAuth API (app-only), with recorded responses only."""

import base64
import json
import os
import urllib.error
import urllib.parse
from datetime import UTC, datetime

import pytest

from news_digest.config import RedditConfig
from news_digest.pipeline import reddit
from news_digest.pipeline.fetch import Response, Source
from tests.fake_http import FEEDS, TOKEN_URL, FakeTransport, http_error

SINCE = datetime(2026, 11, 27, 7, 0, tzinfo=UTC)
SECRET = "fake-reddit-secret-must-never-show"
TOKEN = "fake-reddit-token-must-never-show"
LISTING = "https://oauth.reddit.com/r/"


class Clock:
    """A fake monotonic clock; sleeping moves it forward."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 3))
        self.now += seconds


def sub(name="examplehomelab", limit=5) -> Source:
    return Source("tech", f"r/{name}", "reddit", limit, subreddit=name)


def token_reply(value=TOKEN, expires_in=86400) -> Response:
    body = {"access_token": value, "token_type": "bearer", "expires_in": expires_in, "scope": "*"}
    return Response(200, {}, json.dumps(body).encode())


def listing_reply(headers=None) -> Response:
    return Response(200, headers or {}, (FEEDS / "reddit.json").read_bytes())


@pytest.fixture
def cfg(tmp_path) -> RedditConfig:
    path = tmp_path / "client-secret"
    path.write_text(SECRET + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return RedditConfig("abcdefgh1234", path, None, "sample_user")


def run(cfg, transport, sources=None, clock=None, tokens=None, environ=None):
    clock = clock or Clock()
    return reddit.fetch_reddit(
        sources if sources is not None else [sub()],
        SINCE,
        cfg,
        transport,
        environ=environ if environ is not None else {},
        sleep=clock.sleep,
        clock=clock,
        tokens=tokens or reddit.TokenCache(),
    )


def routes(**overrides):
    r = {TOKEN_URL: token_reply(), LISTING: listing_reply()}
    r.update(overrides)
    return r


def no_secret_anywhere(result, *extra):
    text = json.dumps([[s.name, items] for s, items in result.results]) + "\n".join(result.warnings)
    text += "\n".join(str(e) for e in extra)
    assert SECRET not in text and TOKEN not in text
    assert base64.b64encode(f"abcdefgh1234:{SECRET}".encode()).decode() not in text


# --- requests ----------------------------------------------------------------------------------------------


def test_user_agent_has_reddits_form(cfg):
    assert reddit.user_agent(cfg).endswith(":news-digest:" + reddit.__version__ + " (by /u/sample_user)")
    assert reddit.user_agent(RedditConfig("abcdefgh1234", cfg.client_secret_file)).count("(by") == 0


def test_token_then_listing_requests(cfg):
    transport = FakeTransport(routes())
    result = run(cfg, transport)
    token_req, listing_req = transport.requests
    assert token_req.url == TOKEN_URL and token_req.method == "POST"
    assert token_req.data == b"grant_type=client_credentials"
    basic = token_req.headers["Authorization"].removeprefix("Basic ")
    assert base64.b64decode(basic).decode() == f"abcdefgh1234:{SECRET}"
    assert token_req.headers["User-Agent"] == reddit.user_agent(cfg)
    url = urllib.parse.urlsplit(listing_req.url)
    assert (url.scheme, url.netloc, url.path) == ("https", "oauth.reddit.com", "/r/examplehomelab/top")
    assert urllib.parse.parse_qs(url.query) == {"t": ["day"], "limit": ["10"], "raw_json": ["1"]}
    assert listing_req.headers["Authorization"] == f"bearer {TOKEN}"
    assert listing_req.headers["User-Agent"] == reddit.user_agent(cfg)
    assert result.warnings == []
    no_secret_anywhere(result)


def test_listing_items_keep_scores_and_comments(cfg):
    [(_, items)] = run(cfg, FakeTransport(routes())).results
    assert [(i["score"], i["comments"]) for i in items] == [(1520, 210), (640, 88)]
    first, second = items
    assert first["source"] == "r/examplehomelab" and first["subreddit"] == "examplehomelab"
    assert first["discussion_url"] == (
        "https://www.reddit.com/r/examplehomelab/comments/aa0002/my_fictional_homelab_rack_after_one_year/"
    )
    assert first["desc"] == "Three small machines, one switch and a lot of labels."
    assert second["url"] == "https://news.example.com/2026/11/nas-updates-end"
    assert second["published"] == "2026-11-27T19:05+00:00"


def test_pinned_nsfw_and_old_posts_are_dropped(cfg):
    listing = json.loads((FEEDS / "reddit.json").read_text())
    children = listing["data"]["children"]
    children[0]["data"]["stickied"] = False  # aa0001 is now only too old
    children[2]["data"]["over_18"] = True
    transport = FakeTransport(
        routes(**{"https://oauth.reddit.com/r/": Response(200, {}, json.dumps(listing).encode())})
    )
    [(_, items)] = run(cfg, transport).results
    assert [i["title"] for i in items] == ["My fictional homelab rack after one year"]


def test_limit_caps_the_posts(cfg):
    [(_, items)] = run(cfg, FakeTransport(routes()), [sub(limit=1)]).results
    assert len(items) == 1 and items[0]["score"] == 1520


def test_no_reddit_sources_sends_nothing(cfg):
    transport = FakeTransport(routes())
    result = run(cfg, transport, [])
    assert result.results == [] and result.warnings == [] and transport.requests == []


# --- token cache -------------------------------------------------------------------------------------------


def test_token_is_kept_in_memory_between_runs(cfg):
    transport, tokens, clock = FakeTransport(routes()), reddit.TokenCache(), Clock()
    run(cfg, transport, clock=clock, tokens=tokens)
    run(cfg, transport, clock=clock, tokens=tokens)
    assert len(transport.urls(TOKEN_URL)) == 1 and len(transport.urls(LISTING)) == 2


def test_expired_token_is_renewed(cfg):
    transport, tokens, clock = (
        FakeTransport(routes(**{TOKEN_URL: token_reply(expires_in=3600)})),
        reddit.TokenCache(),
        Clock(),
    )
    run(cfg, transport, clock=clock, tokens=tokens)
    clock.now += 3600 - reddit.TOKEN_MARGIN_S + 1
    run(cfg, transport, clock=clock, tokens=tokens)
    assert len(transport.urls(TOKEN_URL)) == 2


def test_token_is_never_written_to_disk(cfg, tmp_path):
    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}
    run(cfg, FakeTransport(routes()))
    after = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}
    assert before == after


# --- 401, 403, 429 and other errors -------------------------------------------------------------------------


def test_401_gets_one_new_token_once(cfg):
    transport = FakeTransport(routes(**{LISTING: [http_error(LISTING, 401), listing_reply()]}))
    result = run(cfg, transport)
    assert len(transport.urls(TOKEN_URL)) == 2 and len(transport.urls(LISTING)) == 2
    assert result.warnings == [] and result.results[0][1]


def test_second_401_stops_reddit(cfg):
    transport = FakeTransport(routes(**{LISTING: http_error(LISTING, 401)}))
    result = run(cfg, transport, [sub("one_sub"), sub("two_sub")])
    assert len(transport.urls(TOKEN_URL)) == 2 and len(transport.urls(LISTING)) == 2
    assert result.warnings == ["Reddit: r/one_sub: HTTP 401 (the token was refused); this run has no Reddit posts"]
    assert all(items == [] for _, items in result.results)


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (http_error(LISTING, 403), "HTTP 403 (access refused)"),
        (http_error(LISTING, 429), "HTTP 429 (rate limited)"),
        (http_error(LISTING, 500), "HTTP 500"),
        (urllib.error.URLError("timed out"), "URLError"),
        (TimeoutError("read timed out"), "TimeoutError"),
        (Response(200, {}, b"<html>blocked</html>"), "bad answer"),
        (Response(200, {}, b'{"kind": "t3"}'), "not a Reddit listing"),
    ],
)
def test_errors_stop_reddit_with_one_warning_and_no_retry(cfg, error, text):
    transport = FakeTransport(routes(**{LISTING: error}))
    result = run(cfg, transport, [sub("one_sub"), sub("two_sub")])
    [warning] = result.warnings
    assert warning.startswith("Reddit: r/one_sub: ") and text in warning
    assert warning.endswith("this run has no Reddit posts")
    assert len(transport.urls(LISTING)) == 1  # no retry, and the second subreddit is not asked
    assert [items for _, items in result.results] == [[], []]
    no_secret_anywhere(result)


def test_error_on_a_later_subreddit_drops_every_post(cfg):
    transport = FakeTransport(routes(**{LISTING: [listing_reply(), http_error(LISTING, 429)]}))
    result = run(cfg, transport, [sub("one_sub"), sub("two_sub")])
    assert [items for _, items in result.results] == [[], []]
    assert result.warnings[0].startswith("Reddit: r/two_sub: HTTP 429")


@pytest.mark.parametrize("code", [400, 401, 403])
def test_refused_login_stops_reddit(cfg, code):
    transport = FakeTransport(routes(**{TOKEN_URL: http_error(TOKEN_URL, code)}))
    result = run(cfg, transport)
    assert result.warnings == [
        f"Reddit: login failed (HTTP {code}); check reddit.client_id and the client secret "
        "(see docs/reddit-setup.md); this run has no Reddit posts"
    ]
    assert transport.urls(LISTING) == []
    no_secret_anywhere(result)


@pytest.mark.parametrize(
    "reply",
    [
        Response(200, {}, b'{"error": "invalid_grant"}'),
        Response(200, {}, b'{"access_token": "x", "token_type": "mac"}'),
        Response(200, {}, b"not json"),
        token_reply(expires_in=0),
    ],
)
def test_bad_token_answer_stops_reddit(cfg, reply):
    result = run(cfg, FakeTransport(routes(**{TOKEN_URL: reply})))
    assert result.warnings == ["Reddit: the token answer has no bearer access token; this run has no Reddit posts"]


def test_token_network_error_stops_reddit(cfg):
    result = run(cfg, FakeTransport(routes(**{TOKEN_URL: urllib.error.URLError("no route")})))
    assert "the token request failed (URLError" in result.warnings[0]


# --- rate limits -------------------------------------------------------------------------------------------


def test_requests_are_spaced(cfg):
    clock = Clock()
    run(cfg, FakeTransport(routes()), [sub("one_sub"), sub("two_sub"), sub("three_sub")], clock=clock)
    assert clock.sleeps == [reddit.MIN_INTERVAL_S] * 3  # token, then 3 listings: 3 gaps


def test_used_up_rate_limit_waits_for_a_near_reset(cfg):
    clock = Clock()
    headers = {"X-Ratelimit-Remaining": "0.0", "X-Ratelimit-Reset": "20", "X-Ratelimit-Used": "100"}
    transport = FakeTransport(routes(**{LISTING: listing_reply(headers)}))
    result = run(cfg, transport, [sub("one_sub"), sub("two_sub")], clock=clock)
    assert result.warnings == []
    assert clock.sleeps == [reddit.MIN_INTERVAL_S, 20.0]


def test_used_up_rate_limit_with_a_far_reset_stops_reddit(cfg):
    clock = Clock()
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "400"}
    transport = FakeTransport(routes(**{LISTING: listing_reply(headers)}))
    result = run(cfg, transport, [sub("one_sub"), sub("two_sub")], clock=clock)
    assert result.warnings == ["Reddit: the API rate limit is used up for 400 s; this run has no Reddit posts"]
    assert len(transport.urls(LISTING)) == 1
    assert all(items == [] for _, items in result.results)


def test_rate_limit_headers_on_an_error_are_read(cfg):
    clock = Clock()
    error = http_error(LISTING, 401, {"X-Ratelimit-Remaining": "0", "X-Ratelimit-Reset": "5"})
    transport = FakeTransport(routes(**{LISTING: [error, listing_reply()]}))
    run(cfg, transport, clock=clock)
    assert 5.0 in clock.sleeps


# --- config and secret -------------------------------------------------------------------------------------


def test_no_reddit_table_skips_with_one_warning():
    transport = FakeTransport(routes())
    result = run(None, transport, [sub("one_sub"), sub("two_sub")])
    assert result.warnings == ["Reddit: 2 subreddit(s) skipped: no [reddit] table in config (see docs/reddit-setup.md)"]
    assert transport.requests == [] and [i for _, i in result.results] == [[], []]


def test_missing_or_empty_secret_skips_with_one_warning(cfg, tmp_path):
    missing = RedditConfig("abcdefgh1234", tmp_path / "none")
    result = run(missing, FakeTransport(routes()))
    assert result.warnings == [
        f"Reddit: 1 subreddit(s) skipped: no client secret file at {tmp_path / 'none'} (see docs/reddit-setup.md)"
    ]
    cfg.client_secret_file.write_text("  \n", encoding="utf-8")
    assert "is empty" in run(cfg, FakeTransport(routes())).warnings[0]


def test_secret_env_wins_over_the_file(cfg):
    env_cfg = RedditConfig("abcdefgh1234", cfg.client_secret_file, "ND_TEST_REDDIT_SECRET")
    assert reddit.read_secret(env_cfg, {"ND_TEST_REDDIT_SECRET": " from-env "}) == ("from-env", "")
    assert reddit.read_secret(env_cfg, {"ND_TEST_REDDIT_SECRET": ""}) == (SECRET, "")
    assert reddit.read_secret(env_cfg, {}) == (SECRET, "")


def test_secret_and_token_never_reach_output(cfg, capsys, caplog):
    scenarios = [
        routes(),
        routes(**{LISTING: http_error(LISTING, 403)}),
        routes(**{TOKEN_URL: http_error(TOKEN_URL, 401)}),
        routes(**{LISTING: urllib.error.URLError(f"failed for {LISTING}")}),
    ]
    for r in scenarios:
        no_secret_anywhere(run(cfg, FakeTransport(r)))
    out = capsys.readouterr()
    for text in (out.out, out.err, caplog.text):
        assert SECRET not in text and TOKEN not in text
    assert SECRET not in repr(reddit.RedditStop("x")) and SECRET not in repr(cfg)
