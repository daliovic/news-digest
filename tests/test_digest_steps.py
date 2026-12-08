"""The real fetch and read steps in a digest run: default_steps and the run folder mode."""

import dataclasses
import datetime as dt
import json
import os
import shutil
import threading

import pytest

from news_digest.config import RedditConfig
from news_digest.pipeline import reddit
from news_digest.pipeline.articles import PUBLIC_WEB
from news_digest.pipeline.digest import DigestSteps, FeedbackSummary, default_steps, run_digest
from news_digest.pipeline.fetch import Response
from news_digest.store import db as store_db
from news_digest.store import runs
from news_digest.textgen.base import Usage
from news_digest.textgen.fake import FakeText
from tests.digest_helpers import FIXTURE_RANK_ANSWER, FIXTURES, RUN_ID, example_config, fixture_steps, load
from tests.fake_http import FEEDS, FIXTURE_ROUTES, FakeTransport
from tests.local_http import base_url, loopback_guard, routes_handler, serve

NOW = dt.datetime(2026, 11, 28, 7, 0, tzinfo=dt.UTC)
FEEDBACK = FeedbackSummary(muted_topics=("celebrity",), more_like=("Router patch",), less_like=())


class Cancel(threading.Event):
    """A cancel flag whose waits end at once, so the Reddit spacing never sleeps in tests."""

    def wait(self, timeout=None):
        return self.is_set()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(reddit, "TOKENS", reddit.TokenCache())
    secret = tmp_path / "reddit-secret"
    secret.write_text("fake-reddit-secret-for-tests\n", encoding="utf-8")
    os.chmod(secret, 0o600)
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    (data / "sources.json").write_text((FIXTURES / "sources.json").read_text(encoding="utf-8"), encoding="utf-8")
    (data / "profile.md").write_text("I am a developer in Sampleton.\n", encoding="utf-8")
    base = example_config(data)
    # No extract step here: these tests compare the files the real steps write (test_web_search_run.py has it).
    digest = dataclasses.replace(base.digest, extract_facts=False)
    return dataclasses.replace(base, reddit=RedditConfig("abcdefgh1234", secret), digest=digest)


@pytest.fixture
def db(cfg):
    conn = store_db.connect(cfg.data_dir / "app.db")
    yield conn
    conn.close()


# The real read step reads the article pages from a local server on 127.0.0.1, through the real guarded
# transport with a guard that also allows that server. The fixture feeds are served with their article hosts
# moved to the server (`moved`), so raw.json and articles.json are the fixtures with the same change. With the
# picks of ARTICLE_PICKS the pages give: an ok article behind a redirect, a paywall, an ok article, a Google
# News item (never fetched) and a page that fails (404).
ARTICLE_HOSTS = {
    "https://security.example.com": "/security",
    "https://blog.example.org": "/blog",
    "https://editor.example.net": "/editor",
}
ARTICLE_PICKS = [a["source_ref"] for a in load(FIXTURES / "articles.json")["articles"]]


def moved(text: str, base: str) -> str:
    for host, path in ARTICLE_HOSTS.items():
        text = text.replace(host, base + path)
    return text


def moved_feeds(base: str) -> FakeTransport:
    """The fixture feeds (FakeTransport routes) with the article hosts moved to the local server."""
    routes = {}
    for url, name in FIXTURE_ROUTES.items():
        routes[url] = Response(200, {}, moved((FEEDS / name).read_text(encoding="utf-8"), base).encode("utf-8"))
    return FakeTransport(routes)


def article_pages() -> dict[str, tuple[int, dict[str, str], bytes]]:
    """The server's pages by path, from the fixture articles (their URLs moved to the server)."""
    by_source = {a["source_ref"]: a for a in load(FIXTURES / "articles.json")["articles"]}
    a1, a2, a3 = (moved(by_source[ref]["url"], "") for ref in ("2", "3", "4"))
    page = {"Content-Type": "text/html; charset=utf-8"}

    def html(body: str):
        return 200, page, body.encode("utf-8")

    return {
        a1 + "?utm_source=rss&utm_medium=feed": (301, {"Location": a1}, b""),  # the feed URL of item 2
        a1: html(f"<nav>Menu</nav><article><p>{by_source['2']['text']}</p></article><footer>(c)</footer>"),
        a2: html('<script type="application/ld+json">{"isAccessibleForFree": false}</script><p>Teaser</p>'),
        a3: html(f"<main><h1>Runtime</h1></main><article><p>{by_source['4']['text']}</p></article>"),
    }


@pytest.fixture
def pages():
    with serve(routes_handler(article_pages())) as server:
        yield server


def article_rank() -> dict:
    """A rank answer whose top stories, best first, are the clusters of ARTICLE_PICKS (one cluster per item, `c<ref>`
    for a feed item)."""
    areas = ["money", "security", "work", "life", "work"]
    keep = [
        {
            "id": f"c{ref}",
            "same_as": [],
            "new": "",
            "headline": "A story.",
            "note": "Why it matters.",
            "area": area,
            "score": score,
        }
        for ref, area, score in zip(ARTICLE_PICKS, areas, (5, 4, 3, 2, 1), strict=True)
    ]
    return {"keep": keep}


def real_steps(cfg, db, transport=None, article_guard=PUBLIC_WEB):
    return default_steps(
        cfg,
        db,
        feedback=fixture_steps().feedback,
        transport=transport or FakeTransport(),
        article_guard=article_guard,
        now=lambda: NOW,
    )


def with_fixture_articles(steps: DigestSteps) -> DigestSteps:
    """The steps with the read step replaced by a copy of the fixture articles.json (no page is read)."""
    return dataclasses.replace(steps, read_articles=fixture_steps().read_articles)


def test_run_with_the_real_fetch_and_read_steps_writes_a_valid_digest(cfg, db, pages):
    base = base_url(pages)
    transport = moved_feeds(base)
    fake = FakeText({"rank": [article_rank()]}, usage=Usage(1000, 200, 0.01))
    steps = real_steps(cfg, db, transport, article_guard=loopback_guard(pages))
    outcome = run_digest(cfg, RUN_ID, steps, db, [].append, Cancel(), adapter=fake, now=lambda: NOW)
    folder = cfg.data_dir / "runs" / RUN_ID
    raw = load(folder / "raw.json")
    assert raw == json.loads(moved((FIXTURES / "raw.json").read_text(encoding="utf-8"), base))
    assert not (folder / "brief.txt").exists()
    assert transport.requests  # every feed request went to the fake transport
    digest = load(folder / "digest.json")
    assert digest == outcome.digest
    assert digest["top"] == ["c2", "c3", "c4", "c10", "c6"]
    assert digest["stats"]["items"] == len(raw["items"]) and digest["stats"]["reddit"] == 1
    # The read step read the picks through the guard (never the Google News item) and wrote the fixture's
    # articles.json, with the URLs on the local server.
    assert load(folder / "articles.json") == json.loads(
        moved((FIXTURES / "articles.json").read_text(encoding="utf-8"), base)
    )
    assert sorted(pages.seen) == sorted(
        ["/security/2026/11/examplia-bank-skimming?utm_source=rss&utm_medium=feed",
         "/security/2026/11/examplia-bank-skimming", "/security/2026/11/router-patch", "/blog/runtime-9-1",
         "/editor/"]
    )  # fmt: skip
    assert digest["stats"]["articles_read"] == 2
    assert any("article a5" in w and "HTTP 404" in w for w in digest["warnings"])


def test_the_default_article_guard_refuses_the_local_server(cfg, db, pages):
    """Without a test guard, the read step of default_steps uses PUBLIC_WEB: loopback is never read."""
    run = cfg.data_dir / "runs" / "manual"
    run.mkdir(parents=True)
    items = [{"ref": "1", "source": "Local", "url": base_url(pages) + "/blog/runtime-9-1"}]
    (run / "raw.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    warnings = real_steps(cfg, db).read_articles(run, ["1"], Cancel())
    assert load(run / "articles.json")["articles"][0]["status"] == "failed"
    assert "Blocked" in warnings[0] and pages.seen == []


def test_run_folders_have_mode_700(cfg, db):
    old = os.umask(0o022)
    try:
        fake = FakeText({"rank": [FIXTURE_RANK_ANSWER]})
        run_digest(cfg, RUN_ID, fixture_steps(), db, [].append, threading.Event(), adapter=fake, now=lambda: NOW)
    finally:
        os.umask(old)
    for folder in (cfg.data_dir / "runs", cfg.data_dir / "runs" / RUN_ID):
        assert folder.stat().st_mode & 0o777 == 0o700, folder


def test_create_run_dir_refuses_an_existing_run(tmp_path):
    folder = runs.create_run_dir(tmp_path, RUN_ID)
    assert folder == tmp_path / "runs" / RUN_ID and folder.stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        runs.create_run_dir(tmp_path, RUN_ID)
    with pytest.raises(ValueError):
        runs.create_run_dir(tmp_path, "../x")


def test_default_shown_and_feedback_read_the_data_folder_and_database(cfg, db):
    """Without `feedback`, the steps read the feedback table (T1.3); `shown` reads the run folders."""
    earlier = "2026-11-27-0800"
    shutil.copytree(FIXTURES / "runs" / earlier, cfg.data_dir / "runs" / earlier)  # an older digest: not used
    db.execute(
        "INSERT INTO feedback (run_id, item_key, kind, area, headline, source, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (earlier, "x", "up", "security", "Liked story", "Wire", "2026-11-27T09:00:00+01:00"),
    )
    steps = with_fixture_articles(default_steps(cfg, db, transport=FakeTransport(), now=lambda: NOW))
    assert steps.shown(cfg.digest.history_runs) == []
    assert steps.feedback().more_like == ("[security] Liked story (Wire)",)
    fake = FakeText({"rank": [FIXTURE_RANK_ANSWER]}, usage=Usage(1000, 200, 0.01))
    run_digest(cfg, RUN_ID, steps, db, [].append, Cancel(), adapter=fake, now=lambda: NOW)
    later = FakeText({"rank": [{"keep": []}]})
    run_digest(cfg, "2026-11-28-0900", steps, db, [].append, Cancel(), adapter=later, now=lambda: NOW)
    assert "[security] Liked story (Wire)" in fake.calls("rank")[0].user
    assert {s.run_id for s in steps.shown(5)} == {RUN_ID}  # the later run showed nothing
