"""The settings page: preferences, profile and sources editors, provider "Test" buttons (task T3.2)."""

import dataclasses
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from news_digest.config import RedditConfig, parse_config
from news_digest.store import db
from news_digest.store.prefs import get_pref, load_prefs
from news_digest.web import app as web_app
from news_digest.web.settings import ProviderChecks
from tests.textgen_http import FAKE_KEY, FakeTransport, recorded
from tests.web_data import make_config, make_data_dir

BASE = "http://127.0.0.1:8790"
WRITE = {"Origin": BASE, "X-ND-Token": "tok"}
FORM = {"Origin": BASE}
FAKE_CLAUDE = Path(__file__).resolve().parent / "fake_claude.py"
TTS_KEY = "AIza-fake-settings-key-DO-NOT-LEAK-51c2"


@pytest.fixture
def data_dir(tmp_path):
    return make_data_dir(tmp_path / "data")


def client(cfg):
    [(_, app)] = web_app.listener_apps(cfg, "tok")
    return TestClient(app, base_url=BASE), app.app.state.handlers


@pytest.fixture
def site(data_dir):
    return client(make_config(data_dir))[0]


def connect(data_dir):
    return db.connect(data_dir / db.DB_NAME)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- preferences -------------------------------------------------------------------------------------------

PREFS = {
    "token": "tok",
    "window": "48h",
    "schedule_enabled": "on",
    "schedule_time": "07:30",
    "radio_auto": "on",
    "music": "music/krasnoshchok-news-breaking-news-607255.mp3",
}
MUTES = {
    "token": "tok",
    "muted_sources": "Example Wire\n\n  example wire \nOther Feed",
    "muted_topics": "football\r\nroyal weddings",
}


def test_save_preferences(site, data_dir):
    r = site.post("/settings/prefs", data=PREFS, headers=FORM, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings?saved=prefs"
    conn = connect(data_dir)
    try:
        p = load_prefs(conn, make_config(data_dir))
        assert get_pref(conn, "model") is None  # there is no model preference
    finally:
        conn.close()
    assert (p.window, p.schedule_time) == ("48h", "07:30")
    assert p.schedule_enabled and p.radio_auto
    assert p.music == "music/krasnoshchok-news-breaking-news-607255.mp3"
    html = site.get("/settings?saved=prefs").text
    assert "Preferences saved" in html
    assert '<option value="48h" selected>' in html
    assert "data-schedule-switch checked" in html and 'value="07:30"' in html
    assert 'id="model"' not in html and "muted_sources" not in html  # model is gone, mutes are on Feedback


def test_a_model_field_is_ignored(site, data_dir):
    site.post("/settings/prefs", data={**PREFS, "model": "opus"}, headers=FORM)
    conn = connect(data_dir)
    try:
        assert get_pref(conn, "model") is None
    finally:
        conn.close()


def test_general_save_keeps_the_mutes(site, data_dir):
    site.post("/settings/mutes", data=MUTES, headers=FORM)
    site.post("/settings/prefs", data=PREFS, headers=FORM)
    conn = connect(data_dir)
    try:
        p = load_prefs(conn, make_config(data_dir))
    finally:
        conn.close()
    assert p.muted_sources == ("Example Wire", "Other Feed") and p.muted_topics == ("football", "royal weddings")


def test_save_mutes_on_the_feedback_tab(site, data_dir):
    r = site.post("/settings/mutes", data=MUTES, headers=FORM, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/feedback?saved=mutes"
    conn = connect(data_dir)
    try:
        p = load_prefs(conn, make_config(data_dir))
    finally:
        conn.close()
    assert p.muted_sources == ("Example Wire", "Other Feed")
    assert p.muted_topics == ("football", "royal weddings")
    html = site.get("/settings/feedback?saved=mutes").text
    assert "Muted sources and topics saved" in html
    assert ">Example Wire\nOther Feed</textarea>" in html


def test_bad_mutes_are_refused_and_shown_again(site, data_dir):
    r = site.post("/settings/mutes", data={**MUTES, "muted_sources": "x" * 121}, headers=FORM)
    assert r.status_code == 400
    assert "Not saved" in r.text and "line 1 is longer than 120 characters" in r.text
    assert 'id="feedback-h"' in r.text and "x" * 121 in r.text  # the Feedback tab, with what was typed
    assert not (data_dir / db.DB_NAME).exists()


def test_unchecked_boxes_turn_off(site, data_dir):
    site.post("/settings/prefs", data=PREFS, headers=FORM)
    off = {k: v for k, v in PREFS.items() if k not in ("schedule_enabled", "radio_auto")}
    site.post("/settings/prefs", data=off, headers=FORM)
    conn = connect(data_dir)
    try:
        p = load_prefs(conn, make_config(data_dir))
    finally:
        conn.close()
    assert not p.schedule_enabled and not p.radio_auto


def test_the_time_is_checked_only_when_the_daily_run_is_on(site, data_dir):
    site.post("/settings/prefs", data=PREFS, headers=FORM)
    off = {k: v for k, v in PREFS.items() if k != "schedule_enabled"}
    for time in ("", "25:00"):
        r = site.post("/settings/prefs", data={**off, "schedule_time": time}, headers=FORM, follow_redirects=False)
        assert r.status_code == 303
    conn = connect(data_dir)
    try:
        p = load_prefs(conn, make_config(data_dir))
    finally:
        conn.close()
    assert not p.schedule_enabled and p.schedule_time == "07:30"  # the saved time is kept
    html = site.get("/settings").text
    assert "data-schedule-time" in html and " required" not in html.split('id="schedule_time"')[1].split(">")[0]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"window": "999h"}, "Time window"),
        ({"schedule_time": "25:00"}, "HH:MM"),
        ({"schedule_time": ""}, "HH:MM"),
    ],
)
def test_bad_preferences_are_refused(site, data_dir, change, message):
    r = site.post("/settings/prefs", data={**PREFS, **change}, headers=FORM)
    assert r.status_code == 400
    assert "Not saved" in r.text and message in r.text
    assert not (data_dir / db.DB_NAME).exists()


def test_the_migration_removes_a_saved_model(data_dir):
    path = data_dir / db.DB_NAME
    conn = db.connect(path, [m for m in db.load_migrations() if m.version < 4])
    try:
        conn.execute("INSERT INTO prefs (key, value) VALUES ('model', '\"opus\"'), ('window', '\"48h\"')")
        conn.commit()
    finally:
        conn.close()
    conn = connect(data_dir)
    try:
        assert get_pref(conn, "model") is None and get_pref(conn, "window") == "48h"
    finally:
        conn.close()


# --- profile -----------------------------------------------------------------------------------------------


def test_save_profile_and_area_check(site, data_dir):
    # The test profile writes bare ids ("- money: ..."), which name no area (the doctor rule, spec 4.5); "daily life
    # in Sampleton" names the life area by its title.
    html = site.get("/settings/profile").text
    assert "Areas of the config not named in the profile: money, security, work (write" in html
    text = "# Who\nA reader.\n\n## Decision areas\n- `money`: banks\n- Daily life: prices\n- `garden`: plants\n"
    r = site.post("/settings/profile", data={"token": "tok", "profile": text}, headers=FORM, follow_redirects=False)
    assert r.status_code == 303
    assert (data_dir / "profile.md").read_text(encoding="utf-8") == text
    html = site.get("/settings/profile?saved=profile").text
    assert "Profile saved" in html
    assert "not named in the profile: security, work (write" in html


@pytest.mark.parametrize("name", ["profile.example.md", "profile.tunisia.md"])
def test_example_profiles_pass_the_area_check(site, data_dir, name):
    text = (Path(__file__).resolve().parent.parent / "examples" / name).read_text(encoding="utf-8")
    r = site.post("/settings/profile", data={"token": "tok", "profile": text}, headers=FORM, follow_redirects=False)
    assert r.status_code == 303
    html = site.get("/settings/profile").text
    assert "All 4 areas of the config are named in the profile" in html
    assert "not named in the profile" not in html


def test_empty_profile_is_refused(site, data_dir):
    before = digest(data_dir / "profile.md")
    r = site.post("/settings/profile", data={"token": "tok", "profile": "  \n"}, headers=FORM)
    assert r.status_code == 400 and "The profile is empty" in r.text
    assert digest(data_dir / "profile.md") == before


# --- sources -----------------------------------------------------------------------------------------------


def test_sources_summary_is_shown(site):
    assert re.search(r"Valid JSON, \d+ feeds, \d+ subreddit", site.get("/settings/sources").text)


SETUP_URL = "https://github.com/daliovic/news-digest/blob/main/docs/reddit-setup.md"


def test_reddit_not_set_up_shows_one_quiet_note(site):
    page = site.get("/settings/sources").text
    [note] = re.findall(r"<span class=\"help\" data-reddit-note>(.*?)</span>", page)
    assert note.startswith("1 subreddit skipped: Reddit is not set up (no [reddit] table in config).")
    assert f'href="{SETUP_URL}"' in note and 'rel="noopener noreferrer"' in note


def test_no_reddit_note_when_reddit_is_set_up_or_unused(data_dir, tmp_path):
    cfg = make_config(data_dir)
    with_reddit = dataclasses.replace(cfg, reddit=RedditConfig("abcdefgh1234", tmp_path / "reddit-secret"))
    assert "data-reddit-note" not in client(with_reddit)[0].get("/settings/sources").text
    (data_dir / "sources.json").write_text('{"sections": {"tech": "Tech"}, "sources": []}', encoding="utf-8")
    assert "data-reddit-note" not in client(cfg)[0].get("/settings/sources").text
    (data_dir / "sources.json").write_text("{not json", encoding="utf-8")
    assert "data-reddit-note" not in client(cfg)[0].get("/settings/sources").text


def test_invalid_sources_json_is_refused_and_the_file_is_unchanged(site, data_dir):
    path = data_dir / "sources.json"
    before = digest(path)
    bad = '{"sections": {"tech": "Tech"}, "sources": [}'
    r = site.post("/settings/sources", data={"token": "tok", "sources": bad}, headers=FORM)
    assert r.status_code == 400
    assert "invalid JSON at line 1" in r.text
    assert "{&#34;sections&#34;" in r.text or "{&quot;sections&quot;" in r.text  # the text is kept for editing
    assert digest(path) == before


def test_sources_that_break_the_rules_are_refused(site, data_dir):
    path = data_dir / "sources.json"
    before = digest(path)
    bad = {
        "sections": {"tech": "Tech"},
        "sources": [
            {"section": "tech", "name": "A", "type": "rss", "url": "ftp://x"},
            {"section": "nope", "name": "B", "type": "reddit", "subreddit": "r/bad"},
        ],
        "reddit": {"tech": ["x"]},
    }
    r = site.post("/settings/sources", data={"token": "tok", "sources": json.dumps(bad)}, headers=FORM)
    assert r.status_code == 400
    for message in (
        "sources[0].url: must be an http or https URL",
        "sources[1].section: must be one of the ids in sections",
        "sources[1].subreddit",
        "reddit: unknown key",
    ):
        assert message in r.text
    assert digest(path) == before


def test_valid_sources_are_saved_as_written(site, data_dir):
    text = '{\n  "sections": {"tech": "Tech"},\n  "sources": [\n    {"section": "tech", "name": "HN", "type": "hn",'
    text += ' "url": "https://hn.algolia.com/api/v1/search?tags=story"}\n  ]\n}\n'
    r = site.post("/settings/sources", data={"token": "tok", "sources": text}, headers=FORM, follow_redirects=False)
    assert r.status_code == 303
    assert (data_dir / "sources.json").read_text(encoding="utf-8") == text
    assert "Valid JSON, 1 feed" in site.get("/settings/sources").text
    assert not [p for p in data_dir.iterdir() if p.name.startswith(".sources.json.")]  # no temp file left


def test_forms_need_the_token_field(site, data_dir):
    before = digest(data_dir / "sources.json")
    r = site.post("/settings/sources", data={"sources": "{}"}, headers=FORM)
    assert r.status_code == 403
    r = site.post("/settings/sources", data={"token": "tok", "sources": "{}"}, headers={"Origin": "http://x.test"})
    assert r.status_code == 403
    assert digest(data_dir / "sources.json") == before


# --- providers ---------------------------------------------------------------------------------------------


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    """The fake `claude` on PATH. A model call would write call.json; `auth status` writes only auth.json."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text(f"#!{sys.executable}\n" + FAKE_CLAUDE.read_text())
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "claude-log"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    return log


def test_text_test_for_claude_cli_runs_only_auth_status(site, fake_claude, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-fake-value")
    r = site.post("/api/providers/test", json={"kind": "text"}, headers=WRITE)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and "logged in" in body["message"] and "max plan" in body["message"]
    assert re.fullmatch(r"\d\d:\d\d", body["checked_at"])
    seen = json.loads((fake_claude / "auth.json").read_text())
    assert seen["argv"] == ["auth", "status", "--json"]
    assert seen["anthropic_vars"] == []  # runs without the ANTHROPIC_* variables
    assert not (fake_claude / "call.json").exists()  # no model call
    assert "x@y.z" not in r.text  # the account email is never returned


def test_text_test_reports_logged_out(site, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_AUTH", "out")
    body = site.post("/api/providers/test", json={"kind": "text"}, headers=WRITE).json()
    assert body["ok"] is False and "not logged in" in body["message"]


def test_text_test_without_claude_on_path(site, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    body = site.post("/api/providers/test", json={"kind": "text"}, headers=WRITE).json()
    assert body["ok"] is False and "not found on PATH" in body["message"]


def api_config(data_dir, key_file):
    data = {
        "data_dir": str(data_dir),
        "timezone": "Africa/Tunis",
        "server": {"port": 8790},
        "text": {
            "method": "openai_compat",
            "base_url": "https://openrouter.ai/api/v1",
            "model": "google/gemini-3-flash",
            "models": ["google/gemini-3-flash"],
            "api_key_file": str(key_file),
        },
        "tts": {"api_key_file": str(key_file)},
    }
    return parse_config(data, data_dir / "config.toml")


@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "keys" / "api-key"
    path.parent.mkdir()
    path.write_text(FAKE_KEY + "\n")
    path.chmod(0o600)
    return path


def test_text_test_for_an_api_sends_only_a_get(data_dir, key_file):
    cfg = api_config(data_dir, key_file)
    site, handlers = client(cfg)
    transport = FakeTransport([recorded("openrouter_key.json")])
    handlers.checks = ProviderChecks(cfg, text_transport=transport, environ={})
    body = site.post("/api/providers/test", json={"kind": "text"}, headers=WRITE).json()
    assert body["ok"] is True and "OpenRouter accepted the key" in body["message"]
    assert [(s.method, s.url, s.body) for s in transport.sent] == [("GET", "https://openrouter.ai/api/v1/key", None)]


def test_text_test_error_never_returns_the_key(data_dir, key_file):
    cfg = api_config(data_dir, key_file)
    site, handlers = client(cfg)
    handlers.checks = ProviderChecks(cfg, text_transport=FakeTransport([recorded("openrouter_error_401.json")]))
    r = site.post("/api/providers/test", json={"kind": "text"}, headers=WRITE)
    assert r.json()["ok"] is False
    assert FAKE_KEY not in r.text


class TtsHttp:
    """GET answers only. countTokens, generateContent or /audio/speech (all POST) fail the test."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.gets = []

    def get(self, url, headers, timeout):
        self.gets.append(url)
        return self.responses.pop(0)

    def post(self, url, headers, body, timeout):
        raise AssertionError(f"the TTS test sent a POST to {url}")


def tts_answer(status, data):
    from news_digest.tts.http import HttpResponse

    return HttpResponse(status, json.dumps(data).encode(), {"content-type": "application/json"})


def test_tts_test_reads_the_model_and_uses_no_quota(data_dir, key_file):
    cfg = api_config(data_dir, key_file)
    site, handlers = client(cfg)
    http = TtsHttp(tts_answer(200, {"name": "models/gemini-3.8-flash-tts"}))
    handlers.checks = ProviderChecks(cfg, tts_http=http, environ={})
    body = site.post("/api/providers/test", json={"kind": "tts"}, headers=WRITE).json()
    assert body["ok"] is True and "Gemini accepted the key" in body["message"]
    assert http.gets == ["https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash-tts"]
    conn = connect(data_dir)
    try:
        assert conn.execute("SELECT COUNT(*) FROM tts_usage").fetchone()[0] == 0
    finally:
        conn.close()
    assert "0 of 10 requests (local count)" in site.get("/settings/providers").text


def test_tts_test_error_never_returns_the_key(data_dir, key_file):
    cfg = api_config(data_dir, key_file)
    site, handlers = client(cfg)
    echo = {"error": {"code": 403, "message": f"key {FAKE_KEY} refused", "status": "PERMISSION_DENIED"}}
    handlers.checks = ProviderChecks(cfg, tts_http=TtsHttp(tts_answer(403, echo)), environ={})
    r = site.post("/api/providers/test", json={"kind": "tts"}, headers=WRITE)
    assert r.json()["ok"] is False and "check the key" in r.json()["message"]
    assert FAKE_KEY not in r.text


def test_settings_page_shows_key_paths_never_keys(data_dir, key_file):
    site, _ = client(api_config(data_dir, key_file))
    html = site.get("/settings/providers").text
    assert str(key_file) in html
    assert FAKE_KEY not in html
    # API methods have no spend cap, so the page shows the worst case: rank (search off, so no extract), 2 attempts
    retries = "up to 4 calls if the provider fails and the retries run"
    assert f"Worst case per run <b>2 calls, 216,000 tokens (set prices to see the cost); {retries}</b>" in html


def test_provider_test_refuses_an_unknown_kind(site):
    r = site.post("/api/providers/test", json={"kind": "radio"}, headers=WRITE)
    assert r.status_code == 400 and "error" in r.json()


def test_settings_page_renders_without_a_database(site, data_dir):
    assert "No feedback yet" in site.get("/settings/feedback").text
    html = site.get("/settings/providers").text
    assert 'data-provider-test="text"' in html and 'data-provider-test="tts"' in html
    for path in ("/settings", "/settings/profile", "/settings/sources", "/settings/server"):
        assert site.get(path).status_code == 200
    assert not (data_dir / db.DB_NAME).exists()


def test_tts_test_with_a_broken_key_never_logs_or_returns_it(data_dir, tmp_path, caplog):
    bad = tmp_path / "keys" / "bad-key"
    bad.parent.mkdir(exist_ok=True)
    bad.write_text("abc\nSECRET-KEY-PART\n")
    bad.chmod(0o600)
    site, _ = client(api_config(data_dir, bad))
    with caplog.at_level("DEBUG"):
        r = site.post("/api/providers/test", json={"kind": "tts"}, headers=WRITE)
    assert r.status_code == 200
    assert r.json()["ok"] is False and "printable ASCII" in r.json()["message"]
    assert "SECRET" not in r.text and "SECRET" not in caplog.text


def test_music_must_be_one_of_the_listed_tracks(site, data_dir):
    r = site.post("/settings/prefs", data={**PREFS, "music": "/etc/passwd"}, headers=FORM, follow_redirects=False)
    assert r.status_code == 400 and "Music: choose one of the listed tracks" in r.text


def test_radio_off_hides_the_radio_fields_and_keeps_them(data_dir):
    cfg = make_config(data_dir)  # make_config leaves [radio] enabled at its default, false
    on = client(dataclasses.replace(cfg, radio=dataclasses.replace(cfg.radio, enabled=True)))[0]
    assert on.post("/settings/prefs", data=PREFS, headers=FORM, follow_redirects=False).status_code == 303
    site = client(cfg)[0]
    html = site.get("/settings").text
    assert html.count("data-radio-off") == 1 and "Radio is off. To turn it on" in html
    assert 'id="music"' not in html and 'type="checkbox" name="radio_auto"' not in html
    # the form sends the saved radio choices back as hidden fields, so a save keeps them
    hidden = dict(re.findall(r'<input type="hidden" name="(radio_auto|music)" value="([^"]*)">', html))
    assert hidden == {"radio_auto": "on", "music": PREFS["music"]}
    form = {"token": "tok", "window": "24h", "schedule_time": "07:30", **hidden}
    assert site.post("/settings/prefs", data=form, headers=FORM, follow_redirects=False).status_code == 303
    conn = connect(data_dir)
    try:
        p = load_prefs(conn, cfg)
    finally:
        conn.close()
    assert p.radio_auto and p.music == PREFS["music"] and p.window == "24h"


def test_radio_on_has_no_off_note(data_dir):
    import dataclasses

    cfg = make_config(data_dir)
    on = client(dataclasses.replace(cfg, radio=dataclasses.replace(cfg.radio, enabled=True)))[0]
    assert "data-radio-off" not in on.get("/settings").text
