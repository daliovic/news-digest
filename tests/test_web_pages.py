"""Pages render the fixture digest, and a short page for older digests (spec section 6 and 9, Web)."""

import copy
import json
import os
import re
import shutil
import sqlite3

import pytest
from starlette.testclient import TestClient

from news_digest.store import db
from news_digest.web import app as web_app
from tests.web_data import OLD_RUN, RUN, V1_RUNS, make_config, make_data_dir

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


SKIMMING = "Examplia bank finds card skimmers on cash machines in Sampleton"
ROUTER = "Router firmware patch fixes a remote login flaw"


def test_digest_renders(site):
    r = site.get(f"/r/{RUN}")
    assert r.status_code == 200
    html, text = r.text, text_of(r.text)
    assert "Saturday, 28 November" in text
    # the area sections in config order, with the rank headlines and notes
    order = [text.index(t) for t in ("Money &amp; banks 1", "Security &amp; privacy 2", "Work &amp; tech stack 2")]
    assert order == sorted(order) and "Daily life 1" in text
    assert SKIMMING in text and "Check your card statements if you used a Sampleton cash machine" in text
    # links come from refs: the item URL, and its discussion
    assert 'href="https://security.example.com/2026/11/router-patch"' in html
    assert 'href="https://security.example.com/2026/11/router-patch#comments"' in html
    # the source title is the link's tooltip
    assert 'title="Made-up router firmware patch fixes a remote login flaw">Router firmware patch' in html
    assert "2 warnings in this run" in text and "Example Broken Feed" in text
    assert "Generated 08:03 (Africa/Tunis)" in text and "1.0k in · 200 out · $0.00" in text  # rank (search off)
    assert "13 items" in text and "2 articles read" in text and "13 stories" in text
    # the feed error count links to the run's list of feed errors
    assert f'6 feeds (<a class="stat-link" href="/r/{RUN}/feed-errors">1 error</a>)' in html
    assert "For you" not in text and "Also happening" not in text and "Forums" not in text


def test_item_meta_comes_from_raw(site):
    text = text_of(site.get(f"/r/{RUN}").text)
    assert "Example Security Wire 06:10" in text  # the payment app item
    assert "r/examplehomelab 640 88 Fri 20:05" in text  # a Reddit post: points and comments
    assert "Sampleton Times Fri 18:45 Feed text only" in text  # a Google News item is never read


def test_feedback_buttons_are_in_place(site):
    html = site.get(f"/r/{RUN}").text
    assert html.count('class="fb compact"') == 6  # icon-only buttons on every item
    assert 'data-key="fictional-bank-of-examplia-warns-customers-about-card"' in html  # the slug of the item


def test_feed_text_only_follows_the_read_step(site):
    html = site.get(f"/r/{RUN}").text
    router = html.split(ROUTER, 1)[1].split("</li>", 1)[0]
    assert "Feed text only</span>" in router  # read, but behind a paywall
    skimming = html.split(SKIMMING, 1)[1].split("</li>", 1)[0]
    assert "Feed text only" not in skimming  # read ok
    unread = html.split("Payment app turns on two-step login", 1)[1].split("</li>", 1)[0]
    assert "Feed text only" not in unread  # never tried: no badge


def test_also_links_name_the_other_sources(data_dir):
    path = data_dir / "runs" / RUN / "digest.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["sections"][1]["items"][0]["refs"] = ["3", "6"]  # a merged story: the router patch and an HN post
    path.write_text(json.dumps(doc), encoding="utf-8")
    html = client_for(make_config(data_dir)).get(f"/r/{RUN}").text
    assert 'Also: <a href="https://editor.example.net/"' in html and ">Hacker News</a>" in html


@pytest.mark.parametrize("run_id", (*V1_RUNS, OLD_RUN))
def test_older_digests_get_a_short_page(site, run_id):
    r = site.get(f"/r/{run_id}")
    assert r.status_code == 200
    assert "made by an older version of the app" in r.text
    assert "Fictional Bank of Examplia" not in r.text and "evil" not in r.text


def test_home_lists_the_top_stories(site):
    r = site.get("/")
    html, text = r.text, text_of(r.text)
    assert "Saturday, 28 November" in text and "6 top stories" in text
    assert f'href="/r/{RUN}#area-money">{SKIMMING}</a>' in html
    assert text.index(SKIMMING) < text.index(ROUTER)  # in the order of `top`
    assert "Money &amp; banks Check your card statements" in text
    assert "Recent runs" in text and "Sat 28 Nov, 08:00" in text


def test_home_skips_a_newer_older_digest(data_dir):
    shutil.copytree(data_dir / "runs" / OLD_RUN, data_dir / "runs" / "2026-11-29-0800")  # an older format, newer
    text = text_of(client_for(make_config(data_dir)).get("/").text)
    assert "Saturday, 28 November" in text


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
    assert f'href="/r/{RUN}#area-security">' in html
    assert re.search(r"Security &amp; privacy<span class=\"count\">2</span>", html)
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
        (RUN, "2026-11-28T08:00:00+01:00", "ok", 0.5, 1),
    )
    conn.close()
    html = client_for(make_config(data_dir)).get("/archive").text
    assert "Fri 27 Nov, 19:42" in html and "failed validation twice" in html
    assert 'class="pill pill-act pill-dot">Failed' in html
    assert "$0.50" in html and "Radio</span>" in html


def _two_runs(data_dir):
    """A second current run with the same stories (the same slugs) an hour later."""
    shutil.copytree(data_dir / "runs" / RUN, data_dir / "runs" / "2026-11-28-0900")
    return client_for(make_config(data_dir))


def test_story_page_lists_every_run_in_order(data_dir):
    site = _two_runs(data_dir)
    r = site.get("/story/fictional-bank-of-examplia-warns-customers-about-card")
    text = text_of(r.text)
    assert r.status_code == 200 and "2 mentions" in text and SKIMMING in text
    assert text.count("Sat 28 Nov") == 2 and "Money &amp; banks" in text


def test_stories_page_lists_developing_stories(data_dir):
    text = text_of(_two_runs(data_dir).get("/stories").text)
    assert SKIMMING in text and "2 runs" in text


def test_stories_page_without_repeats(site):
    assert "No story has appeared in more than one digest yet." in text_of(site.get("/stories").text)


def test_search_finds_headlines_and_notes(site):
    text = text_of(site.get("/search", params={"q": "ROUTER firmware"}).text)
    assert ROUTER in text and "1 result" in text
    assert SKIMMING not in text
    assert "Sampleton plans three new bus lines" in text_of(site.get("/search", params={"q": "trips"}).text)
    assert "No headline" in text_of(site.get("/search", params={"q": "zebra"}).text)
    assert site.get("/search").status_code == 200


def test_unknown_story_is_404(site):
    assert site.get("/story/no-such-story").status_code == 404


def test_search_query_is_escaped(site):
    html = site.get("/search", params={"q": "<script>alert(1)</script>"}).text
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html


def test_pages_never_link_a_written_url(data_dir):
    """Architecture 7: a digest can only link refs the app fetched."""
    path = data_dir / "runs" / RUN / "digest.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    item = doc["sections"][1]["items"][0]
    item["url"] = "https://evil.example/item"
    item["discussion_url"] = "https://evil.example/thread"
    item["refs"] = ["3", "https://evil.example/ref"]
    path.write_text(json.dumps(doc), encoding="utf-8")
    html = client_for(make_config(data_dir)).get(f"/r/{RUN}").text
    assert "evil.example" not in html
    assert 'href="https://security.example.com/2026/11/router-patch"' in html


def test_text_from_feeds_is_escaped(data_dir):
    run = data_dir / "runs" / RUN
    digest = (run / "digest.json").read_text(encoding="utf-8")
    digest = digest.replace("Router firmware patch", "<img src=x onerror=alert(1)> Router firmware patch")
    (run / "digest.json").write_text(digest, encoding="utf-8")
    html = client_for(make_config(data_dir)).get(f"/r/{RUN}").text
    assert "<img src=x" not in html and "&lt;img src=x onerror=alert(1)&gt;" in html


def test_broken_digest_is_skipped(data_dir):
    (data_dir / "runs" / "2026-11-29-0800").mkdir()
    (data_dir / "runs" / "2026-11-29-0800" / "digest.json").write_text("{not json", encoding="utf-8")
    site = client_for(make_config(data_dir))
    assert site.get("/r/2026-11-29-0800").status_code == 404
    assert "Saturday, 28 November" in site.get("/").text


def test_digest_without_raw_json_still_renders(data_dir):
    (data_dir / "runs" / RUN / "raw.json").unlink()
    r = client_for(make_config(data_dir)).get(f"/r/{RUN}")
    assert r.status_code == 200 and ROUTER in r.text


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
    shutil.copytree(data_dir / "runs" / RUN, data_dir / "runs" / "2026-11-29-0800")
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


@pytest.mark.parametrize("run_id", [RUN, "2026-11-23-0800"])
@pytest.mark.parametrize("bad", [["x", ["y"]], {"a": {"b": 1}}, 7])
def test_malformed_digest_fields_never_break_pages(data_dir, run_id, bad):
    """Every field of the latest digest or an older digest set to a wrong type: pages still render."""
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
