"""Pages render the v1 and v2 fixtures (spec section 6 and 9, Web)."""

import copy
import json
import os
import re
import shutil
import sqlite3

import pytest
from starlette.testclient import TestClient

from news_digest.store import db
from news_digest.store import feedback as fb
from news_digest.web import app as web_app
from tests.web_data import FIXTURES, V1_RUNS, V2_EARLIER, V2_RUN, make_config, make_data_dir

BASE = "http://127.0.0.1:8790"


def client_for(cfg):
    [(_, app)] = web_app.listener_apps(cfg, "tok")
    return TestClient(app, base_url=BASE)


@pytest.fixture
def data_dir(tmp_path):
    return make_data_dir(tmp_path / "data")


@pytest.fixture
def site(data_dir):
    return client_for(make_config(data_dir))


def text_of(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def test_v2_digest_renders(site):
    r = site.get(f"/r/{V2_RUN}")
    assert r.status_code == 200
    html, text = r.text, text_of(r.text)
    assert "Saturday, 28 November" in text
    assert "Fictional Bank of Examplia finds card skimmers on 12 machines" in text
    # links come from refs: a1 resolves to the article URL, a thread link to the discussion URL
    assert 'href="https://security.example.com/2026/11/examplia-bank-skimming"' in html
    assert 'href="https://news.ycombinator.com/item?id=90000001"' in html
    assert "412 · 128 comments" in text
    # status pills, area titles from config, sections, forums grouped by source, warnings and footer
    assert 'class="pill pill-act pill-dot">Act<' in html
    assert "Security &amp; privacy" in html
    for group in ("Hacker News", "Lobste.rs", "r/examplehomelab"):
        assert f"{group}</div>" in html
    assert "1 warning in this run" in text and "Example Broken Feed" in text
    assert "Generated 08:03 (Africa/Tunis)" in text and "28.1k in · 4.2k out · $0.12" in text
    assert "12 items" in text and "2 articles read" in text
    # the feed error count links to the run's list of feed errors
    assert f'6 feeds (<a class="stat-link" href="/r/{V2_RUN}/feed-errors">1 error</a>)' in html


def test_v2_item_meta_comes_from_raw(site):
    text = text_of(site.get(f"/r/{V2_RUN}").text)
    assert "Example payment app adds two-step login for all users Example Security Wire 06:10" in text
    assert "Sampleton Times Fri 18:45 Feed text only" in text


def test_feedback_buttons_are_in_place(site):
    html = site.get(f"/r/{V2_RUN}").text
    assert html.count('class="fb"') == 3  # More / Less / Done pill group on each "For you" card
    assert html.count('class="fb compact"') == 3  # icon-only buttons on area section items
    assert 'data-key="examplia-bank-skimming"' in html
    assert 'data-key="1"' in html  # an item without a slug uses its ref
    assert '<span class="label">More</span>' in html


def test_feed_text_only_story_is_marked(site):
    html = site.get(f"/r/{V2_RUN}").text
    card = html.split('id="story-made-up-text-editor"', 1)[1].split("</article>", 1)[0]
    assert "Feed text only</span>" in card
    first = html.split('id="story-examplia-bank-skimming"', 1)[1].split("</article>", 1)[0]
    assert "Feed text only</span>" not in first


def test_developing_story_has_a_collapsed_timeline(site):
    html = site.get(f"/r/{V2_RUN}").text
    card = html.split('id="story-examplia-bank-skimming"', 1)[1].split("</article>", 1)[0]
    assert 'href="/story/examplia-bank-skimming"' in card and "Developing · 2 runs" in card
    assert '<details class="history">' in card and '<details class="history" open' not in card
    assert "27 Nov" in card and "Fictional Bank of Examplia checks reports of copied cards" in card
    assert f'href="/r/{V2_EARLIER}#story-examplia-bank-skimming"' in card


@pytest.mark.parametrize("run_id", V1_RUNS)
def test_v1_digests_render(site, run_id):
    r = site.get(f"/r/{run_id}")
    assert r.status_code == 200
    assert "Fictional Bank of Examplia" in r.text


def test_v1_digest_keeps_its_own_heading_stats_and_groups(site):
    html = site.get("/r/2026-11-23-0800").text
    text = text_of(html)
    assert "Monday, 23 November 2026" in text and "News digest · last 24 hours" in text
    assert "4 feeds, 1 error" in text and "Feeds checked 23 Nov 2026, 08:00 Tunis time." in text
    assert "Hacker News &amp; Lobste.rs</div>" in html and "Reddit</div>" in html
    # int refs resolve from the old raw.json; a Reddit item keeps its url and meta
    assert 'href="https://security.example.com/2026/11/router-patch"' in html
    assert 'href="https://news.example.com/2026/11/nas-updates-end"' in html
    assert "r/examplehomelab · 640 upvotes" in text
    # the v1 "previous" builds the same timeline
    assert "Developing · 2 runs" in text and "22 Nov" in text


def test_home_shows_a_compact_for_you_list(site):
    r = site.get("/")
    html, text = r.text, text_of(r.text)
    assert "Saturday, 28 November" in text and "3 for you" in text
    assert f'href="/r/{V2_RUN}#story-examplia-bank-skimming"' in html
    assert 'class="card story"' not in html  # no full story cards on Home
    assert "Recent runs" in text and "Sat 28 Nov, 08:00" in text


def test_home_without_digests_shows_first_steps(tmp_path, monkeypatch):
    from news_digest.web import setup as su

    monkeypatch.setattr(su.shutil, "which", lambda name: "/usr/bin/claude")
    site = client_for(make_config(tmp_path / "empty"))
    r = site.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/setup"  # no profile or sources yet
    (tmp_path / "empty").mkdir()
    (tmp_path / "empty" / "profile.md").write_text("me")
    (tmp_path / "empty" / "sources.json").write_text("{}")
    r = site.get("/")
    assert r.status_code == 200 and "No digest yet" in r.text
    assert site.get("/archive").status_code == 200


def test_sidebar_lists_areas_with_counts(site):
    html = site.get("/archive").text
    assert f'href="/r/{V2_RUN}#area-security">' in html
    assert re.search(r"Security &amp; privacy<span class=\"count\">3</span>", html)
    assert '<a href="/archive" aria-current="page">' in html


def test_archive_lists_runs_newest_first(site):
    text = text_of(site.get("/archive").text)
    assert "4 runs" in text
    order = [text.index(t) for t in ("Sat 28 Nov", "Fri 27 Nov", "Mon 23 Nov", "Sun 22 Nov")]
    assert order == sorted(order)


def test_archive_shows_failed_runs_with_their_error(data_dir):
    conn = db.connect(data_dir / db.DB_NAME)
    conn.execute(
        "INSERT INTO runs (id, created_at, status, method, model, error) VALUES (?, ?, ?, ?, ?, ?)",
        (
            "2026-11-27-1942",
            "2026-11-27T19:42:00+01:00",
            "failed",
            "openai_compat",
            "gemini-3-flash",
            'Model output failed validation twice: section "money" has 11 items (max 8).',
        ),
    )
    conn.execute(
        "INSERT INTO runs (id, created_at, status, cost_usd, has_radio) VALUES (?, ?, ?, ?, ?)",
        (V2_RUN, "2026-11-28T08:00:00+01:00", "ok", 0.5, 1),
    )
    conn.close()
    html = client_for(make_config(data_dir)).get("/archive").text
    assert "Fri 27 Nov, 19:42" in html and "failed validation twice" in html
    assert 'class="pill pill-act pill-dot">Failed' in html
    assert "$0.50" in html and "Radio</span>" in html


def test_story_page_lists_every_run_in_order(site):
    r = site.get("/story/examplia-bank-skimming")
    text = text_of(r.text)
    assert r.status_code == 200 and "4 mentions" in text
    dates = [text.index(d) for d in ("Sun 22 Nov", "Mon 23 Nov", "Fri 27 Nov", "Sat 28 Nov")]
    assert dates == sorted(dates)


def test_unknown_story_is_404(site):
    assert site.get("/story/no-such-story").status_code == 404


def test_stories_page_lists_developing_stories(site):
    text = text_of(site.get("/stories").text)
    assert "Fictional Bank of Examplia finds card skimmers on 12 machines" in text and "4 runs" in text


def test_search_finds_headlines_and_notes(site):
    text = text_of(site.get("/search", params={"q": "ROUTER firmware"}).text)
    assert "Router firmware 4.2 fixes a remote login flaw" in text and "results" in text
    assert "Many practical answers" not in text
    assert "No headline" in text_of(site.get("/search", params={"q": "zebra"}).text)
    assert site.get("/search").status_code == 200


def test_search_query_is_escaped(site):
    html = site.get("/search", params={"q": "<script>alert(1)</script>"}).text
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html


def test_text_from_feeds_is_escaped(data_dir):
    run = data_dir / "runs" / V2_RUN
    digest = (run / "digest.json").read_text(encoding="utf-8")
    digest = digest.replace("Router firmware 4.2", "<img src=x onerror=alert(1)> Router firmware 4.2")
    (run / "digest.json").write_text(digest, encoding="utf-8")
    html = client_for(make_config(data_dir)).get(f"/r/{V2_RUN}").text
    assert "<img src=x" not in html and "&lt;img src=x onerror=alert(1)&gt;" in html


def test_broken_digest_is_skipped(data_dir):
    (data_dir / "runs" / "2026-11-29-0800").mkdir()
    (data_dir / "runs" / "2026-11-29-0800" / "digest.json").write_text("{not json", encoding="utf-8")
    site = client_for(make_config(data_dir))
    assert site.get("/r/2026-11-29-0800").status_code == 404
    assert "Saturday, 28 November" in site.get("/").text


def test_digest_without_raw_json_still_renders(data_dir):
    (data_dir / "runs" / V2_RUN / "raw.json").unlink()
    r = client_for(make_config(data_dir)).get(f"/r/{V2_RUN}")
    assert r.status_code == 200 and "Router firmware 4.2" in r.text


def test_rtl_language_sets_dir_rtl(data_dir):
    site = client_for(make_config(data_dir).__class__(**{**make_config(data_dir).__dict__, "language": "ar"}))
    html = site.get("/").text
    assert '<html lang="ar" dir="rtl">' in html


def test_ltr_by_default(site):
    assert '<html lang="en" dir="ltr">' in site.get("/").text


@pytest.mark.parametrize("path", ["/settings", "/settings/providers", "/about", "/stories"])
def test_other_pages_render(site, path):
    assert site.get(path).status_code == 200


def test_settings_shows_files_and_providers(site):
    html = site.get("/settings").text
    assert '<button class="btn btn-primary" type="submit">Save preferences' in html  # the forms work (T3.2)
    assert 'id="profile"' in site.get("/settings/profile").text
    html = site.get("/settings/providers").text
    # the provider forms are tested in test_web_providers.py
    assert "Writing" in html and "<b>Claude Code</b>" in html and "<b>sonnet</b>" in html
    server = site.get("/settings/server").text
    assert "Remote access" in server and "Data folder" in server and "news-digest doctor" in server


SETTINGS_TABS = {
    "/settings": "prefs-h",
    "/settings/profile": "profile-h",
    "/settings/sources": "sources-h",
    "/settings/feedback": "feedback-h",
    "/settings/providers": "providers-h",
    "/settings/server": "server-h",
}


@pytest.mark.parametrize("path", SETTINGS_TABS)
def test_each_settings_tab_has_its_own_page_and_the_tab_bar(site, path):
    html = site.get(path).text
    assert f'id="{SETTINGS_TABS[path]}"' in html
    assert sum(f'id="{h}"' in html for h in SETTINGS_TABS.values()) == 1  # only its own section
    assert f'<a href="{path}" aria-current="page">' in html
    for other in SETTINGS_TABS:
        assert f'<a href="{other}"' in html


@pytest.mark.parametrize("path", ["/settings/general", "/settings/prefs", "/settings/nope"])
def test_unknown_settings_tabs_are_not_found(site, path):
    assert site.get(path).status_code == 404


def test_not_found_page_is_html(site):
    r = site.get("/no/such/page")
    assert r.status_code == 404 and "Page not found" in r.text


def test_new_run_shows_up_without_restart(data_dir):
    site = client_for(make_config(data_dir))
    assert "Saturday, 28 November" in site.get("/").text
    shutil.copytree(data_dir / "runs" / V2_RUN, data_dir / "runs" / "2026-11-29-0800")
    assert "Sunday, 29 November" in site.get("/").text


def test_database_is_read_only_for_pages(data_dir):
    db.connect(data_dir / db.DB_NAME).close()
    client_for(make_config(data_dir)).get("/archive")
    conn = sqlite3.connect(data_dir / db.DB_NAME)
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    conn.close()


def test_configured_window_is_offered():
    assert web_app.window_choices("24h")[0] == ("24h", "Last 24 hours")
    assert web_app.window_choices("12h")[-1] == ("12h", "Last 12 hours")
    assert web_app.window_choices("3d")[-1] == ("3d", "Last 3 days")


def _field_paths(node, path=()):
    """Every key path in a JSON document (dict keys and list indexes)."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield (*path, key)
            yield from _field_paths(value, (*path, key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield (*path, index)
            yield from _field_paths(value, (*path, index))


def _set(doc, path, value):
    for key in path[:-1]:
        doc = doc[key]
    doc[path[-1]] = value


@pytest.mark.parametrize("run_id", [V2_RUN, "2026-11-23-0800"])
@pytest.mark.parametrize("bad", [["x", ["y"]], {"a": {"b": 1}}, 7])
def test_malformed_digest_fields_never_break_pages(data_dir, run_id, bad):
    """Every field of the latest digest (v2) or a v1 digest set to a wrong type: pages still render."""
    path = data_dir / "runs" / run_id / "digest.json"
    original = json.loads(path.read_text(encoding="utf-8"))
    pages = ["/", f"/r/{run_id}", "/archive", "/stories", "/search?q=bank", "/about"]
    site = client_for(make_config(data_dir))
    stamp = 10**18
    for field in _field_paths(original):
        doc = copy.deepcopy(original)
        _set(doc, field, bad)
        path.write_text(json.dumps(doc), encoding="utf-8")
        stamp += 1
        os.utime(path, ns=(stamp, stamp))  # a new mtime for every version, so the store reads it again
        for page in pages:
            r = site.get(page)
            assert r.status_code == 200, (field, page, r.status_code)


def test_v2_pages_never_link_a_written_url(data_dir):
    """Architecture 7: a version 2 digest can only link refs the app fetched."""
    path = data_dir / "runs" / V2_RUN / "digest.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["for_you"][0]["links"] = [
        {"label": "Phish", "url": "https://evil.example/phish"},
        {"label": "Phish 2", "url": "https://evil.example/phish2", "ref": "a1"},
    ]
    item = doc["sections"][1]["items"][0]
    item["url"] = "https://evil.example/item"
    item["discussion_url"] = "https://evil.example/thread"
    path.write_text(json.dumps(doc), encoding="utf-8")
    html = client_for(make_config(data_dir)).get(f"/r/{V2_RUN}").text
    assert "evil.example" not in html
    assert ">Phish<" not in html  # a link without a ref is dropped
    assert 'href="https://security.example.com/2026/11/examplia-bank-skimming"' in html  # the ref wins
    assert 'href="https://security.example.com/2026/11/router-patch"' in html


def test_v1_pages_keep_their_written_urls(site):
    html = site.get("/r/2026-11-23-0800").text
    assert 'href="https://news.ycombinator.com/item?id=90000004"' in html


def test_renamed_story_links_and_lists_its_earlier_slug(data_dir):
    """A story whose slug changed: the timeline links the old anchor, the story page lists both runs."""
    earlier = data_dir / "runs" / V2_EARLIER / "digest.json"
    doc = json.loads(earlier.read_text(encoding="utf-8"))
    doc["for_you"][0]["slug"] = "examplia-copied-cards"
    earlier.write_text(json.dumps(doc), encoding="utf-8")
    latest = data_dir / "runs" / V2_RUN / "digest.json"
    doc = json.loads(latest.read_text(encoding="utf-8"))
    doc["for_you"][0]["previous"] = {"run": V2_EARLIER, "slug": "examplia-copied-cards"}
    latest.write_text(json.dumps(doc), encoding="utf-8")
    site = client_for(make_config(data_dir))
    html = site.get(f"/r/{V2_RUN}").text
    assert f'href="/r/{V2_EARLIER}#story-examplia-copied-cards"' in html
    for slug in ("examplia-bank-skimming", "examplia-copied-cards"):
        text = text_of(site.get(f"/story/{slug}").text)
        assert "Fri 27 Nov" in text and "Sat 28 Nov" in text and "Mon 23 Nov" in text


def test_feed_text_only_is_one_rule_for_cards_and_rows(data_dir):
    """The same ref gets the same badge on a "For you" card and on a section row."""
    path = data_dir / "runs" / V2_RUN / "digest.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["for_you"][1]["links"] = [{"label": "Router patch", "ref": "3"}]  # item 3: read, paywall
    path.write_text(json.dumps(doc), encoding="utf-8")
    html = client_for(make_config(data_dir)).get(f"/r/{V2_RUN}").text
    card = html.split('id="story-sample-runtime-9-1"', 1)[1].split("</article>", 1)[0]
    row = html.split("Router firmware 4.2 fixes a remote login flaw", 1)[1].split("</li>", 1)[0]
    assert "Feed text only</span>" in card and "Feed text only</span>" in row
    # an item the read step never tried has no badge
    unread = html.split("Example payment app adds two-step login", 1)[1].split("</li>", 1)[0]
    assert "Feed text only" not in unread


def test_stories_page_lists_a_story_whose_slug_changed_every_run(tmp_path):
    """Two runs, two slugs linked by `previous`: one developing story on /stories."""
    data_dir = make_data_dir(tmp_path / "data")
    for run_id in V1_RUNS:  # keep only the two v2 runs
        shutil.rmtree(data_dir / "runs" / run_id)
    earlier = data_dir / "runs" / V2_EARLIER / "digest.json"
    doc = json.loads(earlier.read_text(encoding="utf-8"))
    doc["for_you"][0]["slug"] = "examplia-copied-cards"
    earlier.write_text(json.dumps(doc), encoding="utf-8")
    latest = data_dir / "runs" / V2_RUN / "digest.json"
    doc = json.loads(latest.read_text(encoding="utf-8"))
    doc["for_you"][0]["previous"] = {"run": V2_EARLIER, "slug": "examplia-copied-cards"}
    latest.write_text(json.dumps(doc), encoding="utf-8")
    html = client_for(make_config(data_dir)).get("/stories").text
    assert html.count('class="row-title" href="/story/') == 1
    assert 'href="/story/examplia-bank-skimming"' in html  # the latest slug
    assert "2 runs" in text_of(html)


# --- Home tiles, renamed pages and the Done count (W7, W8, W9) ----------------------------------------------


def test_home_tiles_that_repeat_the_sidebar_are_for_the_phone_only(site):
    html = site.get("/").text
    tiles = html.split('<nav class="tiles"', 1)[1].split("</nav>", 1)[0]
    for name in ("archive", "stories", "settings"):
        assert re.search(rf'<a class="tile tile-nav" href="[^"]+" data-tile="{name}">', tiles)
    assert '<a class="tile" href="/run" data-tile="run">' in tiles  # Run now stays on every screen
    assert html.count(">Run now<") == 1
    css = (web_app.static_dir() / "app.css").read_text(encoding="utf-8")
    wide = css.split("@media (min-width: 961px) {", 1)[1].split("\n}", 1)[0]
    assert ".tile-nav { display: none; }" in wide  # the sidebar shows above 960 px (see the max-width: 960px rule)
    assert "@media (max-width: 960px)" in css


@pytest.mark.parametrize(("old", "new"), [("/runs", "/archive"), ("/jobs", "/run")])
def test_renamed_pages_redirect_with_the_query_string(site, old, new):
    r = site.get(old, follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == new
    r = site.get(f"{old}?job=3&x=a%20b", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == f"{new}?job=3&x=a%20b"
    assert site.get(old).status_code == 200  # the client follows it to the page


@pytest.mark.parametrize("path", ["/", "/archive", "/run", "/radio"])
def test_sidebar_marks_the_page_it_is_on(site, path):
    html = site.get(path).text
    nav = html.split('<nav class="nav">', 1)[1].split("</nav>", 1)[0]
    assert nav.count('aria-current="page"') == 1
    assert f'<a href="{path}" aria-current="page">' in nav


def test_sidebar_links_use_the_new_page_urls(site):
    html = site.get("/").text
    assert '<a href="/archive">' in html and '<a href="/run">' in html
    assert 'href="/runs"' not in html and 'href="/jobs' not in html


def _mark_done(data_dir, *keys):
    conn = db.connect(data_dir / db.DB_NAME)
    try:
        for key in keys:
            fb.toggle(conn, V2_RUN, key, "done", area="security", headline="x", source=None)
        fb.toggle(conn, V2_RUN, "1", "done", area="money", headline="x", source=None)  # an area item, not For you
    finally:
        conn.close()


def test_done_count_shows_on_home_and_the_digest(data_dir):
    site = client_for(make_config(data_dir))
    assert "0 of 3 done" in text_of(site.get("/").text)
    _mark_done(data_dir, "examplia-bank-skimming", "made-up-text-editor")
    for path in ("/", f"/r/{V2_RUN}"):
        html = site.get(path).text
        head = html.split('id="foryou-h"', 1)[1].split("</div>", 1)[0]
        assert "data-done-count" in head and "2 of 3 done" in text_of(head)
    assert 'class="stories" data-for-you' in site.get(f"/r/{V2_RUN}").text  # app.js counts these cards again


def test_done_count_is_hidden_without_for_you_stories(data_dir):
    path = data_dir / "runs" / V2_RUN / "digest.json"
    d = json.loads(path.read_text(encoding="utf-8"))
    d["for_you"] = []
    path.write_text(json.dumps(d), encoding="utf-8")
    site = client_for(make_config(data_dir))
    assert "data-done-count" not in site.get("/").text and "data-done-count" not in site.get(f"/r/{V2_RUN}").text


def test_v2_flow_digest_renders_area_lists_without_for_you(data_dir, tmp_path):
    run = "2026-11-28-1000"
    folder = data_dir / "runs" / run
    folder.mkdir()
    for name in ("raw.json", "articles.json"):
        shutil.copy(FIXTURES / name, folder / name)
    digest = {
        "version": 2,
        "flow": "v2",
        "run_id": run,
        "generated_at": "2026-11-28T10:01:00+01:00",
        "window_hours": 24,
        "method": {"kind": "openai_compat", "model": "cheap/model"},
        "stats": {"items": 13, "feeds": 6, "feed_errors": 0, "stories": 13, "shown_before": 2, "ranked": 2},
        "usage": {"input_tokens": 3000, "output_tokens": 300, "cost_usd": 0.002},
        "usage_by_stage": {"rank": {"input_tokens": 3000, "output_tokens": 300, "cost_usd": 0.002}},
        "warnings": [],
        "sections": [
            {
                "id": "security",
                "items": [
                    {
                        "cluster": "c3",
                        "ref": "3",
                        "refs": ["3", "6"],
                        "headline": "Router patch closes a remote login hole",
                        "title": "Made-up router firmware patch fixes a remote login flaw",
                        "sources": ["Example Security Wire", "Hacker News"],
                        "note": "Update the router firmware.",
                        "score": 4,
                    }
                ],
            }
        ],
        "top": ["c3"],
    }
    (folder / "digest.json").write_text(json.dumps(digest), encoding="utf-8")
    html = client_for(make_config(data_dir)).get(f"/r/{run}").text
    text = text_of(html)
    assert "For you" not in text and "Nothing today needs your attention" not in text
    assert "Router patch closes a remote login hole" in text and "Update the router firmware." in text
    # the rank step wrote the headline; the source title is the link's tooltip
    assert 'title="Made-up router firmware patch fixes a remote login flaw">Router patch closes' in html
    assert 'href="https://security.example.com/2026/11/router-patch"' in html
    assert 'Also: <a href="https://editor.example.net/"' in html and ">Hacker News</a>" in html
    assert "13 stories (2 shown before)" in text


def test_home_of_a_v2_run_lists_the_top_stories(data_dir):
    run = "2026-11-29-0800"  # newer than the fixture runs: the home page shows it
    folder = data_dir / "runs" / run
    folder.mkdir()
    shutil.copy(FIXTURES / "raw.json", folder / "raw.json")
    item = {"cluster": "c2", "ref": "2", "refs": ["2"], "headline": "Bank warns about skimmers", "note": "Check cards."}
    other = {"cluster": "c4", "ref": "4", "refs": ["4"], "headline": "Runtime released", "note": "Faster."}
    digest = {
        "version": 2,
        "flow": "v2",
        "run_id": run,
        "generated_at": "2026-11-29T08:01:00+01:00",
        "window_hours": 24,
        "sections": [{"id": "money", "items": [item]}, {"id": "work", "items": [other]}],
        "top": ["c4", "c2"],
    }
    (folder / "digest.json").write_text(json.dumps(digest), encoding="utf-8")
    text = text_of(client_for(make_config(data_dir)).get("/").text)
    assert "2 top stories" in text and "For you" not in text
    assert text.index("Runtime released") < text.index("Bank warns about skimmers")
    assert "Money &amp; banks Check cards." in text
