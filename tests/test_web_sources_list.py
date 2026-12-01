"""Settings > Sources: the source list with each source's status and its Mute or Unmute button (spec section 6)."""

import json
import re
import shutil

import pytest
from starlette.testclient import TestClient

from news_digest.store import db
from news_digest.store import source_failures as sf
from news_digest.store.prefs import get_pref, set_pref
from news_digest.web import app as web_app
from news_digest.web import settings as st
from news_digest.web.runs import RunStore
from tests.auth_helpers import PUBLIC, USER, log_in, login_site, page_token
from tests.digest_helpers import FIXTURES
from tests.web_data import V2_RUN, make_config, make_data_dir

BASE = "http://127.0.0.1:8790"
FORM = {"Origin": BASE}
BROKEN = "Example Broken Feed"
HN = "Hacker News"


@pytest.fixture
def data_dir(tmp_path):
    return make_data_dir(tmp_path / "data")


@pytest.fixture
def site(data_dir):
    [(_, app)] = web_app.listener_apps(make_config(data_dir), "tok")
    return TestClient(app, base_url=BASE)


def text_of(html):
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def row(html, name):
    """The <li> of one source."""
    start = html.rindex("<li", 0, html.index(f'data-source-row="{name}"'))
    return html[start : html.index("</li>", start)]


def muted(data_dir):
    conn = db.connect(data_dir / db.DB_NAME)
    try:
        return get_pref(conn, "muted_sources", [])
    finally:
        conn.close()


def write_raw(data_dir, run_id, raw, *, digest=False):
    folder = data_dir / "runs" / run_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "raw.json").write_text(json.dumps(raw), encoding="utf-8")
    if digest:
        shutil.copy(FIXTURES / "digest.v2.json", folder / "digest.json")


# --- the list ---------------------------------------------------------------------------------------------------


def test_the_list_groups_sources_by_section_with_type_and_last_run_status(site):
    html = site.get("/settings/sources").text
    assert "7 in 5 sections" in text_of(html)
    titles = re.findall(r'<h3 class="src-section"[^>]*>([^<]+)</h3>', html)
    assert titles == ["Security", "My stack", "Tech", "Money", "Daily life"]  # the order of "sections"
    wire = row(html, "Example Security Wire")
    assert 'data-state="ok"' in wire and ">RSS<" in wire and "OK in the last run, 3 items" in text_of(wire)
    assert ">Hacker News<" in row(html, HN) and ">Reddit<" in row(html, "r/examplehomelab")
    # no source_failures row yet: the error comes from the newest raw.json, with a link to its run
    broken = row(html, BROKEN)
    assert 'data-state="failed"' in broken and "is-failing" not in broken
    assert "Failed in the last run: HTTPError: HTTP Error 404: Not Found" in text_of(broken)
    assert f'href="/r/{V2_RUN}/feed-errors"' in broken
    assert 'action="/settings/sources/mute"' in broken and 'name="token" value="tok"' in broken


def test_the_json_editor_is_folded_below_the_list(site):
    html = site.get("/settings/sources").text
    fold = re.search(r"<details [^>]*data-sources-json[^>]*>", html)[0]
    assert " open" not in fold
    assert html.index("data-source-list") < html.index("data-proposals") < html.index("data-sources-json")
    assert "Edit sources.json (advanced)" in html and "Save sources.json" in html
    assert re.search(r"Valid JSON, \d+ feeds", html)


def test_not_read_and_new_sources(data_dir, site):
    sources = json.loads((data_dir / "sources.json").read_text(encoding="utf-8"))
    sources["sources"].append(
        {"section": "tech", "name": "Brand New", "type": "rss", "url": "https://new.example/feed.xml"}
    )
    (data_dir / "sources.json").write_text(json.dumps(sources), encoding="utf-8")
    raw = {
        "counts": {"Example Security Wire": 1, "r/examplehomelab": 0},
        "errors": [],
        "not_read": ["r/examplehomelab"],
    }
    write_raw(data_dir, "2026-12-01-0800", raw)  # a newer run without a digest (it failed after the fetch)
    html = site.get("/settings/sources").text
    assert "OK in the last run, 1 item<" in row(html, "Example Security Wire")
    assert "Not read in the last run" in row(html, "r/examplehomelab")
    assert 'data-state="new"' in row(html, "Brand New") and "Not in the last run" in row(html, "Brand New")


def test_without_any_run_the_rows_say_no_run_yet(data_dir, site):
    shutil.rmtree(data_dir / "runs")
    html = site.get("/settings/sources").text
    wire = row(html, "Example Security Wire")
    assert 'data-state="new"' in wire and "No run yet" in wire and "Not in the last run" not in html


def test_a_failure_row_wins_over_the_last_raw(data_dir, site):
    conn = db.connect(data_dir / db.DB_NAME)
    sf.record(conn, "2026-11-01-0800", {"Lobste.rs": "timed out"})
    sf.record(conn, "2026-11-02-0800", {"Lobste.rs": "timed out again"})
    conn.close()
    lobsters = row(site.get("/settings/sources").text, "Lobste.rs")
    assert "Failed in the last 2 runs in a row: timed out again" in text_of(lobsters)
    assert 'href="/r/2026-11-02-0800/feed-errors"' in lobsters and "is-failing" not in lobsters


def test_a_muted_source_shows_muted_with_unmute(data_dir, site):
    conn = db.connect(data_dir / db.DB_NAME)
    set_pref(conn, "muted_sources", ["hacker news"])  # muted names match without case, like a run
    conn.close()
    hn = row(site.get("/settings/sources").text, HN)
    assert "is-muted" in hn and 'data-state="muted"' in hn and "Muted" in text_of(hn)
    assert 'action="/settings/sources/unmute"' in hn and f'name="source" value="{HN}"' in hn


def test_names_are_escaped(data_dir, site):
    hostile = '<script>alert("x")</script>'
    sources = json.loads((data_dir / "sources.json").read_text(encoding="utf-8"))
    sources["sources"][0]["name"] = hostile
    (data_dir / "sources.json").write_text(json.dumps(sources), encoding="utf-8")
    html = site.get("/settings/sources").text
    assert hostile not in html and "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;" in html


@pytest.mark.parametrize(
    ("text", "message", "open_"),
    [
        (None, "No sources.json in the data folder yet", True),
        ("{not json", "does not pass the checks, so the list cannot be shown", True),
        ('{"sections": {"tech": "Tech"}, "sources": []}', "sources.json has no sources yet", False),
    ],
)
def test_without_sources_the_list_says_why(data_dir, site, text, message, open_):
    path = data_dir / "sources.json"
    if text is None:
        path.unlink()
    else:
        path.write_text(text, encoding="utf-8")
    html = site.get("/settings/sources").text
    assert "data-source-row" not in html and message in html
    fold = re.search(r"<details [^>]*data-sources-json[^>]*>", html)[0]
    assert (" open" in fold) is open_


def test_a_refused_json_save_opens_the_editor(site):
    r = site.post("/settings/sources", data={"token": "tok", "sources": "{bad"}, headers=FORM)
    assert r.status_code == 400
    assert " open" in re.search(r"<details [^>]*data-sources-json[^>]*>", r.text)[0]


# --- Mute and Unmute ----------------------------------------------------------------------------------------------


def test_mute_and_unmute_a_source(data_dir, site):
    r = site.post("/settings/sources/mute", data={"token": "tok", "source": HN}, headers=FORM, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/sources?saved=source-muted"
    assert muted(data_dir) == [HN]
    page = site.get(r.headers["location"]).text
    assert "Source muted; the next run skips it" in page and "is-muted" in row(page, HN)
    # twice: no repeat
    site.post("/settings/sources/mute", data={"token": "tok", "source": HN}, headers=FORM)
    assert muted(data_dir) == [HN]

    r = site.post("/settings/sources/unmute", data={"token": "tok", "source": HN}, headers=FORM, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/sources?saved=source-unmuted"
    assert muted(data_dir) == []
    assert 'data-state="ok"' in row(site.get("/settings/sources").text, HN)


def test_unmute_removes_every_spelling_and_keeps_the_rest(data_dir, site):
    conn = db.connect(data_dir / db.DB_NAME)
    set_pref(conn, "muted_sources", ["hacker news", "Some Outlet", "HACKER NEWS "])
    conn.close()
    site.post("/settings/sources/unmute", data={"token": "tok", "source": HN}, headers=FORM)
    assert muted(data_dir) == ["Some Outlet"]


def test_mute_takes_only_a_name_of_sources_json(data_dir, site):
    r = site.post("/settings/sources/mute", data={"token": "tok", "source": "hacker newz"}, headers=FORM)
    assert r.status_code == 400 and "No source with this name in sources.json" in r.text
    assert "data-source-list" in r.text  # the Sources tab again, with the list
    (data_dir / "sources.json").write_text("{broken", encoding="utf-8")
    r = site.post("/settings/sources/mute", data={"token": "tok", "source": HN}, headers=FORM)
    assert r.status_code == 400 and "Fix sources.json first" in r.text
    assert muted(data_dir) == []


def test_mute_and_unmute_need_the_token_and_origin(data_dir, site):
    for action in ("mute", "unmute"):
        url = f"/settings/sources/{action}"
        assert site.post(url, data={"source": HN}, headers=FORM).status_code == 403
        assert site.post(url, data={"token": "bad", "source": HN}, headers=FORM).status_code == 403
        assert site.post(url, data={"token": "tok", "source": HN}).status_code == 403  # no Origin
        r = site.post(url, data={"token": "tok", "source": HN}, headers={"Origin": "http://evil.test"})
        assert r.status_code == 403
    assert muted(data_dir) == []


@pytest.mark.parametrize("data", [{"token": "tok"}, {"token": "tok", "source": "  "}])
def test_unmute_needs_a_name(site, data):
    assert site.post("/settings/sources/unmute", data=data, headers=FORM).status_code == 400


def test_login_mode_user_can_mute_and_sees_no_server_paths(tmp_path):
    client, _, _ = login_site(tmp_path)
    assert log_in(client, USER).status_code == 303
    html = client.get("/settings/sources").text
    assert "data-source-row" in html
    assert str(tmp_path) not in html and "config.toml" not in html
    token = page_token(client, "/settings/sources")
    r = client.post(
        "/settings/sources/mute",
        data={"token": token, "source": HN},
        headers={"Origin": PUBLIC},
        follow_redirects=False,
    )
    assert r.status_code == 303
    r = client.post("/settings/sources/mute", data={"token": "tok", "source": HN}, headers={"Origin": PUBLIC})
    assert r.status_code == 403  # the start token is not the session's token


# --- the parts ------------------------------------------------------------------------------------------------


def test_latest_raw_is_the_newest_readable_raw_json(data_dir):
    store = RunStore(data_dir)
    assert store.latest_raw()[0] == V2_RUN
    write_raw(data_dir, "2026-12-01-0800", {"counts": {"A": 1}, "errors": []})
    assert store.latest_raw() == ("2026-12-01-0800", {"counts": {"A": 1}, "errors": []})
    (data_dir / "runs" / "2026-12-02-0800").mkdir()
    (data_dir / "runs" / "2026-12-02-0800" / "raw.json").write_text("{broken", encoding="utf-8")
    assert store.latest_raw()[0] == "2026-12-01-0800"  # a broken newer file does not hide older runs
    assert RunStore(data_dir / "nowhere").latest_raw() is None


def test_source_list_without_runs_or_file():
    text = json.dumps(
        {
            "sections": {"a": "A", "b": "B"},
            "sources": [{"section": "a", "name": "X", "type": "rss", "url": "https://x.example/"}],
        }
    )
    [section] = st.source_list(text, set(), [], None)  # section b has no source: not shown
    assert (section.id, section.title, [r.state for r in section.rows]) == ("a", "A", ["new"])
    assert st.source_list(None, set(), [], None) is None
    assert st.source_list("{", set(), [], None) is None
