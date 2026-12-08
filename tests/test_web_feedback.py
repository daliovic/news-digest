"""Feedback toggles, undo and mute (spec 5 and 6, task T3.2)."""

import datetime as dt
import re

import pytest
from starlette.testclient import TestClient

from news_digest.store import db, prefs
from news_digest.store import feedback as fb
from news_digest.web import app as web_app
from tests.web_data import RUN, make_config, make_data_dir

BASE = "http://127.0.0.1:8790"
WRITE = {"Origin": BASE, "X-ND-Token": "tok"}
STORY = "fictional-bank-of-examplia-warns-customers-about-card"  # the money story of fixtures/digest.json


@pytest.fixture
def data_dir(tmp_path):
    return make_data_dir(tmp_path / "data")


@pytest.fixture
def site(data_dir):
    [(_, app)] = web_app.listener_apps(make_config(data_dir), "tok")
    return TestClient(app, base_url=BASE)


def press(site, kind, key=STORY, run_id=RUN):
    return site.post("/api/feedback", json={"run_id": run_id, "item_key": key, "kind": kind}, headers=WRITE)


def rows(data_dir):
    conn = db.connect(data_dir / db.DB_NAME)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM feedback ORDER BY id")]
    finally:
        conn.close()


def area_item_keys(html):
    """Feedback keys of the icon-only (compact) buttons, the area section items."""
    return re.findall(r'<div class="fb compact"[^>]*data-key="([^"]+)"', html)


# --- toggle ------------------------------------------------------------------------------------------------


def test_press_saves_one_event_with_text_from_the_digest(site, data_dir):
    r = press(site, "up")
    assert r.status_code == 200
    assert r.json() == {"state": ["up"]}
    [row] = rows(data_dir)
    assert row["run_id"] == RUN and row["item_key"] == STORY and row["kind"] == "up"
    assert row["area"] == "money" and "Examplia" in row["headline"] and row["source"] == "Example Security Wire"
    assert row["undone_at"] is None and dt.datetime.fromisoformat(row["created_at"]).tzinfo is not None


def test_second_press_removes_it(site, data_dir):
    press(site, "up")
    assert press(site, "up").json() == {"state": []}
    [row] = rows(data_dir)
    assert row["undone_at"] is not None  # kept as history, not deleted


def test_up_and_down_replace_each_other_and_done_is_separate(site, data_dir):
    press(site, "up")
    assert press(site, "down").json() == {"state": ["down"]}
    assert press(site, "done").json() == {"state": ["down", "done"]}
    assert press(site, "up").json() == {"state": ["up", "done"]}
    active = [(r["kind"]) for r in rows(data_dir) if r["undone_at"] is None]
    assert sorted(active) == ["done", "up"]


def test_every_item_takes_feedback(site, data_dir):
    html = site.get(f"/r/{RUN}").text
    keys = area_item_keys(html)
    assert len(keys) == 6 and keys[0] == STORY
    assert press(site, "down", key=keys[-1]).json() == {"state": ["down"]}
    assert rows(data_dir)[0]["area"] == "life"
    # "r1" is not in the digest, so the key is not found
    assert press(site, "up", key="r1").status_code == 404


def test_pressed_buttons_and_done_fade_are_rendered(site):
    press(site, "up")
    press(site, "done")
    html = site.get(f"/r/{RUN}").text
    row = html[html.index('<li data-feedback-item class="is-done">') :]
    row = row[: row.index("</li>")]
    assert f'data-key="{STORY}"' in row
    assert 'data-kind="up" aria-pressed="true"' in row
    assert 'data-kind="down" aria-pressed="false"' in row
    assert 'data-kind="done" aria-pressed="true"' in row
    assert html.count('class="is-done"') == 1


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"run_id": RUN, "item_key": STORY, "kind": "love"}, 400),
        ({"run_id": "2026-11-28", "item_key": STORY, "kind": "up"}, 400),
        ({"run_id": "../../etc", "item_key": STORY, "kind": "up"}, 400),
        ({"run_id": RUN, "item_key": "../x", "kind": "up"}, 400),
        ({"run_id": RUN, "item_key": 12, "kind": "up"}, 400),
        ({"run_id": RUN, "item_key": "not-in-this-run", "kind": "up"}, 404),
        ({"run_id": "2020-01-01-0800", "item_key": STORY, "kind": "up"}, 404),
    ],
)
def test_bad_feedback_is_refused(site, data_dir, body, status):
    r = site.post("/api/feedback", json=body, headers=WRITE)
    assert r.status_code == status
    assert "error" in r.json()
    assert not (data_dir / db.DB_NAME).exists() or rows(data_dir) == []


def test_feedback_needs_json(site):
    r = site.post("/api/feedback", content=b"run_id=x", headers={**WRITE, "Content-Type": "text/plain"})
    assert r.status_code == 415
    r = site.post("/api/feedback", content=b"[1, 2]", headers={**WRITE, "Content-Type": "application/json"})
    assert r.status_code == 400
    r = site.post("/api/feedback", content=b"x" * 20000, headers={**WRITE, "Content-Type": "application/json"})
    assert r.status_code == 413


def test_writes_pass_the_security_layer(site, data_dir):
    body = {"run_id": RUN, "item_key": STORY, "kind": "up"}
    assert site.post("/api/feedback", json=body, headers={"X-ND-Token": "tok"}).status_code == 403  # no Origin
    assert site.post("/api/feedback", json=body, headers={"Origin": BASE}).status_code == 403  # no token
    evil = {"Origin": "http://evil.example", "X-ND-Token": "tok"}
    assert site.post("/api/feedback", json=body, headers=evil).status_code == 403
    for path in ("/api/feedback/1/undo", "/api/prefs/mute", "/api/providers/test"):
        assert site.post(path, json={}, headers={"Origin": BASE}).status_code == 403
    assert not (data_dir / db.DB_NAME).exists()


def test_reading_pages_never_creates_the_database(site, data_dir):
    for path in ("/", f"/r/{RUN}", "/settings"):
        assert site.get(path).status_code == 200
    assert not (data_dir / db.DB_NAME).exists()


# --- undo --------------------------------------------------------------------------------------------------


def test_recent_feedback_lists_events_with_undo(site):
    press(site, "up")
    press(site, "done")
    html = site.get("/settings/feedback").text
    undo_ids = re.findall(r'data-undo="(\d+)"', html)
    assert undo_ids == ["2", "1"]  # newest first
    assert "Examplia" in html


def test_undo_one_event(site, data_dir):
    press(site, "up")
    press(site, "done")
    r = site.post("/api/feedback/1/undo", headers=WRITE)
    assert r.status_code == 200
    assert r.json() == {"id": 1, "run_id": RUN, "item_key": STORY, "state": ["done"]}
    assert re.findall(r'data-undo="(\d+)"', site.get("/settings/feedback").text) == ["2"]
    html = site.get(f"/r/{RUN}").text
    assert 'data-kind="up" aria-pressed="true"' not in html
    # undoing it again, or an unknown id, is a 404
    assert site.post("/api/feedback/1/undo", headers=WRITE).status_code == 404
    assert site.post("/api/feedback/99/undo", headers=WRITE).status_code == 404
    assert [r["undone_at"] is None for r in rows(data_dir)] == [False, True]


@pytest.mark.parametrize("event_id", ["0", "-1", "abc", "1.5", "1%2F..%2F2"])
def test_undo_refuses_bad_ids(site, event_id):
    assert site.post(f"/api/feedback/{event_id}/undo", headers=WRITE).status_code == 404


# --- mute --------------------------------------------------------------------------------------------------


def test_mute_a_source_and_a_topic(site, data_dir):
    r = site.post("/api/prefs/mute", json={"kind": "source", "value": "  Hacker   News "}, headers=WRITE)
    assert r.status_code == 200
    assert r.json() == {"kind": "source", "value": "Hacker News", "muted": ["Hacker News"]}
    # a repeat in another case is not added twice
    again = site.post("/api/prefs/mute", json={"kind": "source", "value": "hacker news"}, headers=WRITE)
    assert again.json()["muted"] == ["Hacker News"]
    r = site.post("/api/prefs/mute", json={"kind": "topic", "value": "football"}, headers=WRITE)
    assert r.json()["muted"] == ["football"]
    conn = db.connect(data_dir / db.DB_NAME)
    try:
        assert prefs.muted_sources(conn) == {"hacker news"}  # what the fetch step reads
        assert prefs.get_pref(conn, "muted_topics") == ["football"]  # what the feedback step reads
    finally:
        conn.close()


@pytest.mark.parametrize(
    "body",
    [{"kind": "author", "value": "x"}, {"kind": "source", "value": ""}, {"kind": "source", "value": 3},
     {"kind": "source", "value": "x" * 121}, {"kind": "topic"}],
)  # fmt: skip
def test_bad_mute_is_refused(site, body):
    r = site.post("/api/prefs/mute", json=body, headers=WRITE)
    assert r.status_code == 400 and "error" in r.json()


# --- store helpers -----------------------------------------------------------------------------------------


def test_store_toggle_and_recent(tmp_path):
    conn = db.connect(tmp_path / db.DB_NAME)
    try:
        t0 = dt.datetime(2026, 11, 28, 8, 0, tzinfo=dt.UTC)
        assert fb.toggle(conn, RUN, "a", "up", now=t0) == ["up"]
        assert fb.toggle(conn, RUN, "b", "done", now=t0 + dt.timedelta(minutes=1)) == ["done"]
        assert fb.toggle(conn, RUN, "a", "down", now=t0 + dt.timedelta(minutes=2)) == ["down"]
        assert [(e.item_key, e.kind) for e in fb.recent(conn)] == [("a", "down"), ("b", "done")]
        assert fb.run_state(conn, RUN) == {"a": {"down"}, "b": {"done"}}
        with pytest.raises(ValueError):
            fb.toggle(conn, RUN, "a", "love")
    finally:
        conn.close()


def test_recent_sorts_by_time_across_utc_offsets(tmp_path):
    conn = db.connect(tmp_path / db.DB_NAME)
    try:
        insert = "INSERT INTO feedback (run_id, item_key, kind, created_at) VALUES (?, ?, 'up', ?)"
        conn.execute(insert, (RUN, "new", "2026-11-28T08:45:00+00:00"))  # 09:45 in Tunis
        conn.execute(insert, (RUN, "imported", "2026-11-28T09:30:00+01:00"))  # 08:30 UTC, older
        assert [e.item_key for e in fb.recent(conn)] == ["new", "imported"]
    finally:
        conn.close()


def test_area_items_have_a_mute_button_rendered_pressed_once_muted(site):
    """The "Mute this source" button moved from the old "For you" cards to the area item rows (JS only, like the
    feedback buttons: it posts to /api/prefs/mute with the write token)."""
    html = site.get(f"/r/{RUN}").text
    source = re.search(r'data-mute-source="([^"]+)" aria-pressed="false"', html)[1]
    site.post("/api/prefs/mute", json={"kind": "source", "value": source.upper()}, headers=WRITE)
    html = site.get(f"/r/{RUN}").text
    assert f'data-mute-source="{source}" aria-pressed="true"' in html
    assert f'data-mute-source="{source}" aria-pressed="false"' not in html
