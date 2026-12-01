"""Feed errors you can see (W3): the per-run list, the links to it, and sources that fail run after run."""

import dataclasses
import datetime as dt
import json
import re
import shutil
import threading

import pytest
from starlette.testclient import TestClient

from news_digest.pipeline.brief import FeedError, collect, source_errors, source_outcomes
from news_digest.pipeline.digest import run_digest
from news_digest.pipeline.fetch import Source, Sources
from news_digest.store import db
from news_digest.store import source_failures as sf
from news_digest.store.prefs import set_pref
from news_digest.textgen.base import Cancelled
from news_digest.textgen.fake import FakeText
from news_digest.web import app as web_app
from tests.digest_helpers import FIXTURES, example_config, fixture_steps, model_digest, model_shortlist
from tests.fake_http import FakeTransport, http_error
from tests.web_data import V2_RUN, make_config, make_data_dir

BASE = "http://127.0.0.1:8790"
BROKEN = "Example Broken Feed"
GNEWS = "Sampleton news (Google News)"
HOSTILE = '<script>alert("x")</script> & <b>bold</b>'


def text_of(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def site_for(data_dir):
    [(_, app)] = web_app.listener_apps(make_config(data_dir), "tok")
    return TestClient(app, base_url=BASE)


def raw_with(errors, counts=None, not_read=()):
    counts = counts if counts is not None else {"A": 1, "A: B": 0, BROKEN: 0, GNEWS: 0, "r/sub": 0}
    return {"counts": counts, "errors": errors, "not_read": list(not_read)}


# --- errors per source in raw.json ----------------------------------------------------------------------------


def test_source_errors_split_the_source_name_off():
    raw = raw_with(
        [
            f"{BROKEN}: HTTPError: HTTP Error 404: Not Found",
            f"{GNEWS}: news.google.com asked to wait, not sent",
            "A: B: URLError: timed out",  # the longest matching name wins ("A: B", not "A")
            "Something else broke",
        ]
    )
    assert source_errors(raw) == [
        FeedError(BROKEN, "HTTPError: HTTP Error 404: Not Found"),
        FeedError(GNEWS, "news.google.com asked to wait, not sent"),
        FeedError("A: B", "URLError: timed out"),
        FeedError("", "Something else broke"),
    ]


def test_source_errors_accept_odd_files():
    assert source_errors({}) == []
    assert source_errors({"errors": "x", "counts": []}) == []
    assert source_errors({"errors": [1, "Feed: down"], "counts": None}) == [FeedError("", "Feed: down")]


def test_source_outcomes_cover_every_source_read():
    raw = raw_with(
        [f"{BROKEN}: HTTPError: HTTP Error 404: Not Found", f"{GNEWS}: news.google.com asked to wait, not sent"],
        not_read=["r/sub"],
    )
    assert source_outcomes(raw) == {
        "A": None,
        "A: B": None,
        BROKEN: "HTTPError: HTTP Error 404: Not Found",
        GNEWS: "news.google.com asked to wait, not sent",  # a paced host that refused counts as a failure
    }  # r/sub was not read (Reddit skipped): no outcome


# --- failed runs in a row -------------------------------------------------------------------------------------


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / db.DB_NAME)
    yield c
    c.close()


def streaks(conn):
    return {f.source: (f.streak, f.last_error, f.last_run) for f in sf.failing(conn, 1)}


def test_streak_counts_fails_resets_on_success_and_starts_again(conn):
    sf.record(conn, "2026-11-01-0800", {"Feed": "HTTP 500", "Other": None})
    sf.record(conn, "2026-11-02-0800", {"Feed": "HTTP 502", "Other": None})
    assert streaks(conn) == {"Feed": (2, "HTTP 502", "2026-11-02-0800")}
    sf.record(conn, "2026-11-03-0800", {"Feed": "timed out"})
    assert sf.failing(conn) == [sf.Failing("Feed", 3, "timed out", "2026-11-03-0800")]  # 3 = FAILING_RUNS

    sf.record(conn, "2026-11-04-0800", {"Feed": None})  # it works again: no longer flagged
    assert streaks(conn) == {}
    sf.record(conn, "2026-11-05-0800", {"Feed": "HTTP 404"})  # fails again: the count starts over
    assert streaks(conn) == {"Feed": (1, "HTTP 404", "2026-11-05-0800")}
    assert sf.failing(conn) == []


def test_a_source_not_read_keeps_its_streak(conn):
    for day in ("01", "02", "03"):
        sf.record(conn, f"2026-11-{day}-0800", {"Feed": "down"})
    sf.record(conn, "2026-11-04-0800", {})  # muted, or Reddit skipped: no outcome for it
    assert streaks(conn) == {"Feed": (3, "down", "2026-11-03-0800")}


def test_failing_lists_the_longest_streak_first(conn):
    for day in ("01", "02", "03", "04"):
        sf.record(conn, f"2026-11-{day}-0800", {"Old": "x", **({"New": "y"} if day != "01" else {})})
    assert [(f.source, f.streak) for f in sf.failing(conn)] == [("Old", 4), ("New", 3)]


# --- the pipeline records each run ----------------------------------------------------------------------------


@pytest.fixture
def cfg(tmp_path):
    cfg = example_config(tmp_path / "data")
    cfg.data_dir.mkdir()
    (cfg.data_dir / "profile.md").write_text("I am a developer in Sampleton.\n", encoding="utf-8")
    return cfg


def pipeline_run(cfg, conn, run_id, steps, cancel=None):
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [model_digest()]})
    return run_digest(cfg, run_id, steps, conn, [].append, cancel or threading.Event(), adapter=fake)


def test_each_run_records_its_sources(cfg, tmp_path):
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    for n in range(3):
        pipeline_run(cfg, conn, f"2026-11-2{n}-0800", fixture_steps())
    # the fixture raw.json: Example Broken Feed failed, every other source was read
    assert streaks(conn) == {BROKEN: (3, "HTTPError: HTTP Error 404: Not Found", "2026-11-22-0800")}

    fixed = tmp_path / "fixed"
    fixed.mkdir()
    for name in ("raw.json", "brief.txt", "articles.json"):
        shutil.copy(FIXTURES / name, fixed / name)
    raw = json.loads((fixed / "raw.json").read_text(encoding="utf-8"))
    raw["errors"] = []
    (fixed / "raw.json").write_text(json.dumps(raw), encoding="utf-8")
    pipeline_run(cfg, conn, "2026-11-23-0800", fixture_steps(fixed))
    assert streaks(conn) == {}
    conn.close()


def test_a_cancelled_fetch_records_nothing(cfg):
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    cancel = threading.Event()
    steps = fixture_steps()
    inner = steps.fetch

    def fetch(run_dir, hours, c):
        out = inner(run_dir, hours, c)
        cancel.set()  # a cancel during the fetch: skipped sources look like sources without errors
        return out

    with pytest.raises(Cancelled):
        pipeline_run(cfg, conn, "2026-11-20-0800", dataclasses.replace(steps, fetch=fetch), cancel)
    assert streaks(conn) == {}
    conn.close()


# --- pages ----------------------------------------------------------------------------------------------------


@pytest.fixture
def data_dir(tmp_path):
    return make_data_dir(tmp_path / "data")


def test_run_rows_link_the_feed_error_count(data_dir):
    conn = db.connect(data_dir / db.DB_NAME)
    conn.execute(
        "INSERT INTO runs (id, created_at, status, items, feed_errors) VALUES (?, ?, 'ok', 12, 1)",
        (V2_RUN, "2026-11-28T08:00:00+01:00"),
    )
    conn.close()
    site = site_for(data_dir)
    link = f'<a class="stat-link" href="/r/{V2_RUN}/feed-errors">1 feed error</a>'
    assert link in site.get("/archive").text
    assert link in site.get("/").text  # Recent runs on Home


def test_feed_errors_page_lists_each_failed_source(data_dir):
    r = site_for(data_dir).get(f"/r/{V2_RUN}/feed-errors")
    assert r.status_code == 200
    text = text_of(r.text)
    assert "Feed errors" in text and "1 source failed" in text
    assert f"{BROKEN} HTTPError: HTTP Error 404: Not Found" in text
    assert f'href="/r/{V2_RUN}"' in r.text  # back to the digest


def test_feed_errors_are_escaped(data_dir):
    raw_path = data_dir / "runs" / V2_RUN / "raw.json"
    raw = json.loads(raw_path.read_text(encoding="utf-8"))
    raw["errors"] = [f"{BROKEN}: {HOSTILE}"]
    raw_path.write_text(json.dumps(raw), encoding="utf-8")
    html = site_for(data_dir).get(f"/r/{V2_RUN}/feed-errors").text
    assert "<script>" not in html and "<b>bold</b>" not in html
    assert "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt; &amp; &lt;b&gt;bold&lt;/b&gt;" in html


def test_feed_errors_page_for_a_run_without_a_digest(data_dir):
    run_id = "2026-11-27-1942"
    folder = data_dir / "runs" / run_id
    folder.mkdir()
    shutil.copy(FIXTURES / "raw.json", folder / "raw.json")
    conn = db.connect(data_dir / db.DB_NAME)
    conn.execute(
        "INSERT INTO runs (id, created_at, status, feed_errors, error) VALUES (?, ?, 'failed', 1, 'model failed')",
        (run_id, "2026-11-27T19:42:00+01:00"),
    )
    conn.close()
    site = site_for(data_dir)
    assert f'href="/r/{run_id}/feed-errors">1 feed error</a>' in site.get("/archive").text
    r = site.get(f"/r/{run_id}/feed-errors")
    assert r.status_code == 200 and BROKEN in r.text
    assert f'href="/r/{run_id}"' not in r.text  # no digest to go back to


def test_feed_errors_page_without_raw_json_or_errors(data_dir):
    site = site_for(data_dir)
    v1 = "2026-11-22-0800"
    (data_dir / "runs" / v1 / "raw.json").unlink(missing_ok=True)
    assert "feed errors are not known" in site.get(f"/r/{v1}/feed-errors").text
    raw_path = data_dir / "runs" / V2_RUN / "raw.json"
    raw = json.loads(raw_path.read_text(encoding="utf-8"))
    raw["errors"] = []
    raw_path.write_text(json.dumps(raw), encoding="utf-8")
    assert "read without an error" in site.get(f"/r/{V2_RUN}/feed-errors").text


@pytest.mark.parametrize("run_id", ["2030-01-01-0800", "not-a-run"])
def test_feed_errors_page_of_an_unknown_run_is_404(data_dir, run_id):
    assert site_for(data_dir).get(f"/r/{run_id}/feed-errors").status_code == 404


# --- Settings > Sources ---------------------------------------------------------------------------------------


def record_runs(data_dir, outcomes_per_run):
    conn = db.connect(data_dir / db.DB_NAME)
    for n, outcomes in enumerate(outcomes_per_run, 1):
        sf.record(conn, f"2026-11-{n:02d}-0800", outcomes)
    return conn


def source_row(html, name):
    """The <li> of one source in the Settings > Sources list."""
    start = html.rindex("<li", 0, html.index(f'data-source-row="{name}"'))
    return html[start : html.index("</li>", start)]


def test_settings_flags_a_source_that_keeps_failing(data_dir):
    record_runs(data_dir, [{BROKEN: "HTTP 404", GNEWS: "asked to wait"}] * 2 + [{BROKEN: HOSTILE, GNEWS: None}]).close()
    html = site_for(data_dir).get("/settings/sources").text
    summary = html[html.index("data-failing-sources") : html.index("</p>", html.index("data-failing-sources"))]
    assert "1 source failed in the last 3 or more runs in a row" in text_of(summary)
    row = source_row(html, BROKEN)
    assert 'data-state="failed"' in row and "is-failing" in row
    assert "Failed in the last 3 runs in a row:" in text_of(row)
    assert 'href="/r/2026-11-03-0800/feed-errors"' in row
    assert "<script>" not in row and "&lt;script&gt;" in row  # the last error is escaped
    assert 'data-state="ok"' in source_row(html, GNEWS)  # it worked again in the last run


def test_settings_does_not_flag_short_streaks_or_sources_no_longer_fetched(data_dir):
    conn = record_runs(data_dir, [{BROKEN: "down", "Removed Feed": "down", "Hacker News": "down"}] * 3)
    set_pref(conn, "muted_sources", ["hacker news"])
    sf.record(conn, "2026-11-04-0800", {BROKEN: None})
    sf.record(conn, "2026-11-05-0800", {BROKEN: "down again"})
    conn.close()
    assert "data-failing-sources" not in site_for(data_dir).get("/settings/sources").text


def test_settings_works_with_a_database_before_the_migration(data_dir):
    conn = db.connect(data_dir / db.DB_NAME)
    conn.execute("DROP TABLE source_failures")
    conn.close()
    r = site_for(data_dir).get("/settings/sources")
    assert r.status_code == 200 and "data-failing-sources" not in r.text


# --- names that clean() would change --------------------------------------------------------------------------

ODD_NAMES = ("Le  Monde", "Tom&amp;Co", "Ars <Tech>")
GNEWS_URL = "https://news.google.com/rss/search?q="


def collect_odd_names():
    """A real collect() where every source fails: two by a 404, and two Google News sources where the second is
    not sent because the host asked to wait. The names keep double spaces, entities and tags."""
    sources = (
        Source(section="tech", name=ODD_NAMES[0], type="rss", url="https://a.example/feed"),
        Source(section="tech", name=ODD_NAMES[1], type="rss", url="https://b.example/feed"),
        Source(section="tech", name="G <1>", type="rss", url=f"{GNEWS_URL}1"),
        Source(section="tech", name=ODD_NAMES[2], type="rss", url=f"{GNEWS_URL}2"),
    )
    transport = FakeTransport({GNEWS_URL: http_error(GNEWS_URL, 429, {"Retry-After": "1"})})
    return collect(
        Sources({"tech": "Tech"}, sources),
        now=dt.datetime(2026, 11, 28, 7, 0, tzinfo=dt.UTC),
        window_hours=24,
        timezone="UTC",
        muted=set(),
        reddit_cfg=None,
        transport=transport,
        fetch_options={"sleep": lambda s: None},
    )


def test_names_that_clean_would_change_still_match_their_errors():
    raw = collect_odd_names()
    outcomes = source_outcomes(raw)
    assert outcomes[ODD_NAMES[0]] == outcomes[ODD_NAMES[1]] == "HTTPError: HTTP Error 404: Not Found"
    assert outcomes[ODD_NAMES[2]] == "news.google.com asked to wait, not sent"
    assert "429" in outcomes["G <1>"]
    assert all(e.source for e in source_errors(raw))  # no "Unknown source"


def test_names_that_clean_would_change_are_flagged_and_listed(tmp_path):
    raw = collect_odd_names()
    data_dir = make_data_dir(tmp_path / "data")
    (data_dir / "runs" / V2_RUN / "raw.json").write_text(json.dumps(raw), encoding="utf-8")
    sources = json.loads((data_dir / "sources.json").read_text(encoding="utf-8"))
    sources["sources"] += [
        {"section": "tech", "name": name, "type": "rss", "limit": 5, "url": f"https://x{n}.example/feed"}
        for n, name in enumerate(ODD_NAMES)
    ]
    (data_dir / "sources.json").write_text(json.dumps(sources), encoding="utf-8")
    conn = db.connect(data_dir / db.DB_NAME)
    for day in ("01", "02", "03"):
        sf.record(conn, f"2026-11-{day}-0800", source_outcomes(raw))
    conn.close()
    site = site_for(data_dir)

    escaped = ("Le  Monde", "Tom&amp;amp;Co", "Ars &lt;Tech&gt;")
    html = site.get("/settings/sources").text
    assert "3 sources failed in the last 3 or more runs in a row" in text_of(html)
    for name in escaped:
        row = source_row(html, name)
        assert f'<div class="row-title">{name}</div>' in row
        assert "Failed in the last 3 runs in a row" in row
    assert "<Tech>" not in html

    page = site.get(f"/r/{V2_RUN}/feed-errors").text
    for name in escaped:
        assert f'<div class="row-title">{name}</div>' in page
    assert "Unknown source" not in page and "<Tech>" not in page
