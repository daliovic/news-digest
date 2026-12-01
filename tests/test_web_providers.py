"""The Settings provider form (W12): edit the provider keys of config.toml, check, back up, write and reload."""

import datetime as dt
import os
import re
import stat
import threading
import tomllib
from html import unescape
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from news_digest import config_edit as ce
from news_digest import keystore
from news_digest.config import load_config_file
from news_digest.jobs import JobRunner
from news_digest.scheduler import Scheduler
from news_digest.web import app as web_app
from news_digest.web import providers as pv
from news_digest.web.security import TailscaleInfo
from tests.textgen_http import FAKE_KEY

BASE = "http://127.0.0.1:18790"
FORM = {"Origin": BASE}
WAIT_S = 10.0
LEAK = "sk-or-v1-fake-provider-form-DO-NOT-LEAK-0a1b"

CONFIG = """\
# my news digest config
data_dir = "{data_dir}"
timezone = "Africa/Tunis"

[server]
port = 18790                         # the port I use

[text]
method = "openai_compat"             # the API route
base_url = "https://openrouter.ai/api/v1"
model = "google/gemini-3-flash"      # default model
models = ["google/gemini-3-flash", "google/gemini-3-pro"]
api_key_file = "{key_file}"          # mode 600
timeout_s = 600

# [text.prices] comes later

[text.tasks.radio_script]            # longer output for Arabic
max_output_tokens = 16000

[radio]
enabled = false

[tts]
provider = "gemini"                  # free tier
voice = "Aoede"
api_key_file = "{key_file}"
daily_request_cap = 10               # counts failed requests too

[tts.prices]                         # USD per 1M tokens
checked = 2026-11-28
input = 0.50
output = 9.00
"""


@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "keys" / "api-key"
    path.parent.mkdir()
    path.write_text(FAKE_KEY + "\n")
    path.chmod(0o600)
    return path


@pytest.fixture
def config_path(tmp_path, key_file):
    path = tmp_path / "conf" / "config.toml"
    path.parent.mkdir()
    path.write_text(CONFIG.format(data_dir=tmp_path / "data", key_file=key_file))
    path.chmod(0o600)
    return path


def make_site(config_path, runner=None):
    cfg = load_config_file(config_path)
    [(_, app)] = web_app.listener_apps(cfg, "tok", runner=runner)
    return TestClient(app, base_url=BASE), app.app.state.handlers


@pytest.fixture
def site(config_path):
    return make_site(config_path)


FIELD_JOBS = {s.name(f): pv.job_of(s.id) for s, f in pv.all_fields()}


def job_of_field(name: str) -> str:
    """The card (job) a form field belongs to: a config field, or `secret.<table>` / `secret_remove.<table>` /
    `preset.<table>` / `preset_url.<table>` of one table."""
    if name in FIELD_JOBS:
        return FIELD_JOBS[name]
    return pv.job_of(name.split(".", 1)[1])


def form_of(html: str, job: str = "text") -> dict[str, str]:
    """The form of one AI providers card as the page shows it (inputs, selects and textareas), like a browser
    would send it."""
    start = html.index(f'action="/settings/providers/{job}"')
    part = html[start : html.index("</form>", start)]
    out = {}
    for m in re.finditer(r'<input class="[^"]*" id="[^"]*" name="([^"]+)" value="([^"]*)"', part):
        out[m[1]] = unescape(m[2])
    for m in re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', part):
        out[m[1]] = unescape(m[2])
    for m in re.finditer(r'<textarea [^>]*name="([^"]+)"[^>]*>(.*?)</textarea>', part, re.S):
        out[m[1]] = unescape(m[2])
    for m in re.finditer(r'<select [^>]*name="([^"]+)">(.*?)</select>', part, re.S):
        chosen = re.search(r"<option selected>([^<]*)</option>", m[2])
        out[m[1]] = unescape(chosen[1]) if chosen else ""
    return out


def all_forms(html: str) -> dict[str, str]:
    """The fields of every card form on the page."""
    return {k: v for job in pv.JOB_IDS for k, v in form_of(html, job).items()}


def page_form(client, job: str = "text") -> dict[str, str]:
    return form_of(client.get("/settings/providers").text, job)


def save(client, job: str | None = None, **changes):
    """Save one card with `changes` (`text__timeout_s` for `text.timeout_s`). The card is the one of the changed
    fields (they must all belong to one card), or `job`."""
    names = [key.replace("__", ".") for key in changes]
    jobs = {job_of_field(n) for n in names}
    job = job or (jobs.pop() if len(jobs) == 1 else "text")
    assert not jobs or jobs == {job}, f"fields of several cards: {names}"
    data = page_form(client, job)
    for name, value in zip(names, changes.values(), strict=True):
        data[name] = value
    return client.post(f"/settings/providers/{job}", data=data, headers=FORM, follow_redirects=False)


# --- the page ---------------------------------------------------------------------------------------------


def test_form_shows_the_file_values_and_never_a_key(site, config_path, key_file):
    client, _ = site
    html = client.get("/settings/providers").text
    data = form_of(html)
    assert data["text.method"] == "openai_compat"
    assert data["text.models"] == "google/gemini-3-flash\ngoogle/gemini-3-pro"
    assert data["text.api_key_file"] == str(key_file)
    assert data["text.tasks.radio_script.max_output_tokens"] == "16000"
    assert form_of(html, "tts")["tts.prices.checked"] == "2026-11-28"
    assert data["text.structured"] == ""  # not set in the file: the default is the placeholder
    assert "Default (json_schema)" in html
    assert data["token"] == "tok" and data["config_sha"] == ce.file_sha(config_path.read_bytes())
    assert FAKE_KEY not in html
    # [server] and data_dir are shown read only, not as fields
    assert not any(k.startswith("server.") or k == "data_dir" for k in data)
    server = client.get("/settings/server").text  # the Server tab
    assert '<span class="mono">127.0.0.1:18790</span>' in server and str(config_path) in server
    assert 'data-provider-test="text"' in html and 'data-provider-test="tts"' in html


def test_key_file_mode_and_missing_file_warnings(site, config_path, key_file, tmp_path):
    client, _ = site
    assert "data-key-file-note" not in client.get("/settings/providers").text
    key_file.chmod(0o644)
    html = client.get("/settings/providers").text
    assert "Group or others can access this file (mode 644)" in html and f"chmod 600 {key_file}" in html
    key_file.chmod(0o600)
    r = save(client, text__tasks__digest__api_key_file=str(tmp_path / "keys" / "none"))
    assert r.status_code == 303
    assert "No file at this path yet." in client.get("/settings/providers").text
    assert FAKE_KEY not in client.get("/settings/providers").text


def test_missing_config_file_shows_a_note_and_no_form_fields(config_path):
    client, _ = make_site(config_path)
    config_path.unlink()
    html = client.get("/settings/providers").text
    assert "config file not found" in html and "The provider form needs this file" in html
    assert 'name="text.model"' not in html and "Save providers" not in html


# --- saving -----------------------------------------------------------------------------------------------


def test_save_changes_only_the_changed_lines(site, config_path):
    client, _ = site
    before = config_path.read_text()
    r = save(client, text__timeout_s="900")
    assert r.status_code == 303 and r.headers["location"] == "/settings/providers?saved=providers"
    # a second card saved right after: the page it reads carries the new file hash
    r = save(client, tts__voice="Kore", tts__style="calm news")
    assert r.status_code == 303 and r.headers["location"] == "/settings/providers?saved=providers"
    after = config_path.read_text()
    assert after == before.replace("timeout_s = 600", "timeout_s = 900").replace(
        'voice = "Aoede"', 'voice = "Kore"'
    ).replace(
        "daily_request_cap = 10               # counts failed requests too\n",
        'daily_request_cap = 10               # counts failed requests too\nstyle = "calm news"\n',
    )
    assert "Providers saved and in use" in client.get("/settings/providers?saved=providers").text


def test_each_card_has_its_own_form_and_save(site):
    client, _ = site
    html = client.get("/settings/providers").text
    assert "AI providers" in html
    for job, title in (("text", "Writing"), ("tts", "Voice"), ("source_finder", "Finding sources")):
        form = html[html.index(f'action="/settings/providers/{job}"') :]
        form = form[: form.index("</form>")]
        assert f"Save {title}</button>" in form and 'name="token"' in form and 'name="config_sha"' in form
        names = set(re.findall(r'name="([a-z_]+(?:\.[a-z_0-9]+)+)"', form))
        fields = {n for n in names if n in FIELD_JOBS}
        assert fields and {FIELD_JOBS[n] for n in fields} == {job}, (job, fields)
    # the voice card holds the backup voice; the writing card holds the per-step overrides and prices
    assert "tts.fallback.provider" in form_of(html, "tts") and "text.tasks.digest.model" in form_of(html)
    # closed until "Change" is pressed (a refused save opens its card, see below)
    assert html.count('<details class="job-edit"') == 3 and 'job-edit" data-job-edit="text" open' not in html


def test_a_card_save_never_changes_another_card(site, config_path):
    """Fields of another card sent with a save (a forged or an old form) are ignored: that card keeps the file."""
    client, _ = site
    before = config_path.read_text()
    data = {**page_form(client, "text"), "text.timeout_s": "900", "tts.voice": "Kore", "tts.daily_request_cap": ""}
    data |= {"secret.tts": "sk-forged-tts-key-0000", "secret.source_finder": "sk-forged-finder-key-0000"}
    r = client.post("/settings/providers/text", data=data, headers=FORM, follow_redirects=False)
    assert r.status_code == 303 and "providers-keys" not in r.headers["location"]
    assert config_path.read_text() == before.replace("timeout_s = 600", "timeout_s = 900")
    store = keystore.store_path(load_config_file(config_path).data_dir)
    assert not store.exists()  # the key fields of another card are not read either
    # nor a "Remove the saved key" of another card
    assert save(client, **{"secret.tts": "sk-real-tts-key-1111"}).status_code == 303
    saved = config_path.read_text()
    data = {**page_form(client, "text"), "secret_remove.tts": "on", "secret.tts": "sk-forged-tts-key-0000"}
    r = client.post("/settings/providers/text", data=data, headers=FORM, follow_redirects=False)
    assert r.status_code == 303 and config_path.read_text() == saved
    assert [(k.name, k.server) for k in keystore.list_keys(store)] == [
        ("tts", "https://generativelanguage.googleapis.com:443")
    ]
    before = saved
    # a voice save without the writing fields keeps them as written (they are not "emptied")
    r = client.post("/settings/providers/tts", data={**page_form(client, "tts"), "tts.voice": "Kore"}, headers=FORM,
                    follow_redirects=False)  # fmt: skip
    assert r.status_code == 303
    cfg = load_config_file(config_path)
    assert cfg.tts.voice == "Kore" and cfg.text.timeout_s == 900 and cfg.text.model == "google/gemini-3-flash"
    assert cfg.tts.api_key_name == "tts"
    assert cfg.text_for("radio_script").max_output_tokens == 16000


def test_an_unknown_card_or_the_old_single_form_is_refused(site, config_path):
    client, _ = site
    before = config_path.read_bytes()
    data = page_form(client)
    assert client.post("/settings/providers/server", data=data, headers=FORM).status_code == 404
    assert client.post("/settings/providers", data=data, headers=FORM).status_code == 405  # one form per card now
    assert config_path.read_bytes() == before


def test_a_refused_card_comes_back_open_with_its_errors(site):
    client, _ = site
    r = save(client, tts__min_interval_s="nan")
    assert r.status_code == 400
    assert '<details class="job-edit" data-job-edit="tts" open>' in r.text
    assert '<details class="job-edit" data-job-edit="text">' in r.text  # the other cards stay closed
    tts = r.text[r.text.index('action="/settings/providers/tts"') :]
    assert "Not saved. Fix these first" in tts[: tts.index("</form>")]
    text = r.text[r.text.index('action="/settings/providers/text"') :]
    assert "Not saved" not in text[: text.index("</form>")]


@pytest.mark.parametrize(
    ("method", "base_url", "label"),
    [
        ("claude_cli", None, "Claude Code"),
        ("codex_cli", None, "Codex CLI"),
        ("gemini", None, "Google Gemini"),
        ("openai_compat", "https://openrouter.ai/api/v1", "OpenRouter"),
        ("openai_compat", "https://generativelanguage.googleapis.com/v1beta/openai", "Google Gemini"),
        ("anthropic_compat", "https://api.anthropic.com", "Anthropic"),
        ("openai_compat", "http://localhost:20128/v1", "9router"),
        ("openai_compat", "http://localhost:8080/v1", "OpenAI-compatible server (localhost:8080)"),
        ("anthropic_compat", "https://llm.example.test/v1", "Anthropic-compatible server (llm.example.test)"),
        ("openai_compat", "", "OpenAI-compatible server"),
    ],
)
def test_provider_label_names_the_provider_in_plain_words(method, base_url, label):
    assert pv.provider_label(method, base_url) == label


def test_empty_fields_remove_keys_and_empty_tables(site, config_path):
    client, _ = site
    r = save(client, text__tasks__radio_script__max_output_tokens="", text__timeout_s="")
    assert r.status_code == 303
    r = save(client, tts__prices__checked="", tts__prices__input="", tts__prices__output="")
    assert r.status_code == 303
    text = config_path.read_text()
    assert "[text.tasks" not in text and "[tts.prices]" not in text and "timeout_s" not in text
    assert "# my news digest config" in text and "# [text.prices] comes later" in text
    cfg = load_config_file(config_path)
    assert cfg.text.timeout_s == 600 and cfg.tts.prices is None and not cfg.text_tasks


def test_new_task_override_and_prices_table(site, config_path):
    client, _ = site
    r = save(
        client,
        text__tasks__digest__model="google/gemini-3-pro",
        text__prices__checked="2026-11-30",
        text__prices__input="0.3",
        text__prices__output="2.5",
        text__models="google/gemini-3-flash\r\ngoogle/gemini-3-pro\r\n\r\nother/model",
    )
    assert r.status_code == 303
    cfg = load_config_file(config_path)
    assert cfg.text_for("digest").model == "google/gemini-3-pro"
    assert cfg.text_for("radio_script").max_output_tokens == 16000
    assert cfg.text.prices.checked == dt.date(2026, 11, 30) and cfg.text.prices.output == 2.5
    assert cfg.text.models == ("google/gemini-3-flash", "google/gemini-3-pro", "other/model")


def test_unchanged_form_writes_nothing(site, config_path):
    client, _ = site
    before = config_path.stat().st_mtime_ns
    r = save(client)
    assert r.status_code == 303 and "providers-same" in r.headers["location"]
    assert config_path.stat().st_mtime_ns == before and not ce.backups(config_path)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"text__model": "not/listed"}, "text.model: is not in text.models"),
        ({"text__timeout_s": "ten"}, "text.timeout_s: must be a whole number"),
        ({"text__timeout_s": "0"}, "text.timeout_s: must be between 1 and"),
        ({"tts__min_interval_s": "nan"}, "tts.min_interval_s: must be a number"),
        ({"tts__prices__checked": "yesterday"}, "tts.prices.checked: must be a date as YYYY-MM-DD"),
        ({"tts__prices__input": ""}, "tts.prices.input: is required"),
        ({"text__method": "telepathy"}, "text.method: must be one of"),
        ({"text__base_url": "https://user:pw@example.com/v1"}, "text.base_url: must be an http or https URL"),
        ({"text__api_key_env": "lower_case"}, "text.api_key_env: must be an environment variable name"),
        ({"tts__quota_reset": "Mars/Base"}, "tts.quota_reset: must be an IANA time zone name"),
    ],
)
def test_validation_error_writes_nothing(site, config_path, changes, message):
    client, handlers = site
    before = config_path.read_bytes()
    r = save(client, **changes)
    assert r.status_code == 400
    assert "Not saved. Fix these first" in r.text and message in unescape(r.text)
    assert config_path.read_bytes() == before and not ce.backups(config_path)
    assert handlers.cfg.text.timeout_s == 600  # nothing reloaded
    # the refused form keeps what was typed
    [field] = changes
    shown = form_of(r.text, job_of_field(field.replace("__", ".")))
    for key, value in changes.items():
        assert shown[key.replace("__", ".")] == value


@pytest.mark.parametrize("field", ["tts.style", "text.api_key_file", "text.tasks.digest.model"])
def test_a_key_value_is_refused_and_never_shown(site, config_path, field, caplog):
    client, _ = site
    before = config_path.read_bytes()
    r = save(client, **{field.replace(".", "__"): LEAK})
    assert r.status_code == 400
    assert f"{field}: key values are not allowed in config" in r.text
    assert LEAK not in r.text and LEAK not in caplog.text
    assert config_path.read_bytes() == before


def test_stale_page_is_refused(site, config_path):
    client, _ = site
    data = page_form(client)
    config_path.write_text(config_path.read_text() + "\n# a hand edit\n")
    data["text.timeout_s"] = "900"
    before = config_path.read_bytes()
    r = client.post("/settings/providers/text", data=data, headers=FORM)
    assert r.status_code == 400 and "changed on disk since this page was opened" in r.text
    assert config_path.read_bytes() == before


@pytest.mark.parametrize(
    ("headers", "drop_token"),
    [({}, False), ({"Origin": "http://evil.example"}, False), (FORM, True)],
)
def test_origin_and_token_are_required(site, config_path, headers, drop_token):
    client, _ = site
    data = page_form(client)
    data["text.timeout_s"] = "900"
    if drop_token:
        del data["token"]
    before = config_path.read_bytes()
    r = client.post("/settings/providers/text", data=data, headers=headers)
    assert r.status_code == 403
    assert config_path.read_bytes() == before


def test_mode_600_is_kept_and_backups_rotate_to_5(site, config_path):
    client, _ = site
    config_path.chmod(0o640)
    originals = []
    for n in range(7):
        originals.append(config_path.read_bytes())
        assert save(client, text__timeout_s=str(700 + n)).status_code == 303
        assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    found = ce.backups(config_path)
    assert len(found) == 5
    assert [p.read_bytes() for p in found] == originals[-5:]
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in found)
    assert not list(config_path.parent.glob(".config.toml.*"))  # no temp file left


def test_a_symlinked_config_writes_its_target(tmp_path, config_path):
    link = tmp_path / "link.toml"
    link.symlink_to(config_path)
    client, _ = make_site(link)
    assert save(client, text__timeout_s="900").status_code == 303
    assert link.is_symlink() and "timeout_s = 900" in config_path.read_text()
    assert len(ce.backups(config_path)) == 1


# --- reload -----------------------------------------------------------------------------------------------


class RecordingJob:
    """A digest job that records its config and waits for `gate` (no pipeline, no model)."""

    def __init__(self):
        self.gate = threading.Event()
        self.started = threading.Event()
        self.configs = []

    def __call__(self, cfg, run_id, conn, on_event, cancel, *, window_hours, model):
        self.configs.append(cfg)
        self.started.set()
        self.gate.wait(WAIT_S)


def test_save_reloads_the_app_and_a_running_job_keeps_its_config(config_path):
    cfg = load_config_file(config_path)
    job = RecordingJob()
    runner = JobRunner(cfg, digest_job=job)
    client, handlers = make_site(config_path, runner=runner)
    scheduler = Scheduler(cfg, runner)
    running = runner.start("digest", "manual")
    assert job.started.wait(WAIT_S)

    assert save(client, text__timeout_s="900").status_code == 303
    assert save(client, tts__voice="Kore").status_code == 303
    assert handlers.cfg.text.timeout_s == 900 and handlers.checks.cfg.tts.voice == "Kore"
    assert runner.cfg.text.timeout_s == 900 and scheduler.cfg.tts.voice == "Kore"
    assert handlers.views.cfg is handlers.cfg
    assert "<b>Kore</b>" in client.get("/settings/providers").text

    job.gate.set()
    assert runner.wait(running.id, WAIT_S)
    assert job.configs[0].text.timeout_s == 600  # the running job kept its config
    job.gate.clear()
    job.started.clear()
    second = runner.start("digest", "manual", window="24h")
    assert job.started.wait(WAIT_S)
    job.gate.set()
    assert runner.wait(second.id, WAIT_S)
    assert job.configs[1].text.timeout_s == 900


def test_restart_only_changes_are_kept_and_noted(site, config_path):
    client, handlers = site
    text = config_path.read_text().replace("port = 18790", "port = 18791")
    config_path.write_text(text)
    html = client.get("/settings/providers").text
    assert "Restart the app to use the new [server] from config.toml" in html
    assert save(client, text__timeout_s="900").status_code == 303
    assert handlers.cfg.server.port == 18790 and handlers.cfg.text.timeout_s == 900
    assert "Restart the app to use the new [server]" in client.get("/settings/providers").text
    server = client.get("/settings/server").text
    assert "data-restart-note" in server and "Restart the app to use the new [server] from config.toml" in server


def test_a_broken_file_on_disk_is_reported(site, config_path):
    client, handlers = site
    config_path.write_text(config_path.read_text() + "\n[surprise]\nx = 1\n")
    html = client.get("/settings/providers").text
    assert "config.toml on disk has errors" in html and "surprise: unknown key" in html
    assert save(client, text__timeout_s="900").status_code == 400
    assert handlers.cfg.text.timeout_s == 600


# --- config_edit --------------------------------------------------------------------------------------------


def test_save_config_without_a_file_makes_no_backup(tmp_path):
    path = tmp_path / "config.toml"
    assert ce.save_config(path, 'language = "en"\n') is None
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and tomllib.loads(path.read_text()) == {"language": "en"}


def test_prune_backups_ignores_other_files(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("")
    for n in range(7):
        (tmp_path / f"config.toml.bak-2026113{n % 10}T000000000000Z").write_text(str(n))
    (tmp_path / "config.toml.bak-mine").write_text("keep")
    gone = ce.prune_backups(path)
    assert len(gone) == 2 and (tmp_path / "config.toml.bak-mine").exists()
    assert [p.read_text() for p in ce.backups(path)] == ["2", "3", "4", "5", "6"]


def test_every_form_field_is_a_known_config_key():
    from news_digest.config import FINDER_KEYS, PRICE_KEYS, TASK_KEYS, TEXT_KEYS, TTS_FALLBACK_KEYS, TTS_KEYS

    known = {
        "text": TEXT_KEYS,
        "text.prices": PRICE_KEYS,
        "tts": TTS_KEYS,
        "tts.prices": PRICE_KEYS,
        "tts.fallback": TTS_FALLBACK_KEYS,
        "tts.fallback.prices": PRICE_KEYS,
        "source_finder": (TASK_KEYS - {"models", "prices"}) | FINDER_KEYS,
        "source_finder.prices": PRICE_KEYS,
    }
    for section, f in pv.all_fields():
        keys = TASK_KEYS if section.id.startswith("text.tasks.") else known[section.id]
        assert f.key in keys, section.name(f)


def test_safe_to_show_drops_key_like_values():
    assert pv.safe_to_show({"a": LEAK, "b": "Kore", "c": f"Bearer {LEAK}", "d": f"x\n{LEAK}"}) == {
        "a": "",
        "b": "Kore",
        "c": "",
        "d": "",
    }


def test_key_file_note_never_opens_the_file(tmp_path, monkeypatch):
    key = tmp_path / "k"
    key.write_text("secret")
    key.chmod(0o600)
    opened = []
    real_open = os.open
    monkeypatch.setattr(os, "open", lambda p, *a, **k: opened.append(p) or real_open(p, *a, **k))
    monkeypatch.setattr(Path, "open", lambda *a, **k: opened.append(a[0]))
    assert pv.key_file_note(str(key)) is None
    key.chmod(0o604)
    assert "mode 604" in pv.key_file_note(str(key))
    assert pv.key_file_note("") is None
    assert not opened


# --- review fixes: key-like values in the file, the Tailscale listener ------------------------------------


@pytest.mark.parametrize(
    ("key", "line"),
    [
        ("api_key_env", f'api_key_env = "{LEAK}"'),
        ("model", f'model = "{LEAK}"'),
        ("style", f'style = "{LEAK}"'),
        ("models", f'models = ["google/gemini-3-flash", "{LEAK}"]'),
    ],
)
def test_a_hand_edited_key_like_value_never_reaches_the_page(site, config_path, key, line):
    client, _ = site
    text = config_path.read_text()
    if key in ("api_key_env", "style"):  # new keys at the end of [tts]
        text = text.replace('voice = "Aoede"\n', f'voice = "Aoede"\n{line}\n')
    elif key == "model":
        text = text.replace('model = "google/gemini-3-flash"      # default model', line)
    else:
        text = text.replace('models = ["google/gemini-3-flash", "google/gemini-3-pro"]', line)
    config_path.write_text(text)
    r = client.get("/settings/providers")
    assert r.status_code == 200
    assert "config.toml on disk has errors" in r.text  # the file fails the checks, and the form still renders
    assert LEAK not in r.text


def tailscale_sites(tmp_path, key_file):
    path = tmp_path / "ts.toml"
    path.write_text(
        CONFIG.format(data_dir=tmp_path / "data", key_file=key_file).replace(
            "port = 18790                         # the port I use",
            'port = 18790\nlocal_port = 18791\nremote_access = "tailscale"\nallowed_logins = ["me@example.com"]',
        )
    )
    path.chmod(0o600)
    cfg = load_config_file(path)
    apps = dict((lis.name, app) for lis, app in web_app.listener_apps(cfg, "tok", TailscaleInfo()))
    main = TestClient(apps["main"], base_url=BASE, headers={"Tailscale-User-Login": "me@example.com"})
    local = TestClient(apps["local"], base_url="http://127.0.0.1:18791")
    return path, main, local


def test_the_tailscale_listener_shows_providers_read_only_and_refuses_a_save(tmp_path, key_file):
    path, main, local = tailscale_sites(tmp_path, key_file)
    html = main.get("/settings/providers").text
    assert "data-providers-read-only" in html and "AI providers can only be changed on this computer" in html
    # the one action that unlocks it: the same page on the local listener
    assert 'href="http://127.0.0.1:18791/settings/providers">Open on this computer</a>' in html
    # read only: the cards show the saved settings as text, with Test, and no form at all
    assert "<form" not in html.split('id="providers-h"', 1)[1]
    assert 'name="text.model"' not in html and "data-job-edit" not in html
    assert "google/gemini-3-flash" in html and 'data-provider-test="text"' in html
    local_html = local.get("/settings/providers").text
    data = form_of(local_html)
    data["text.timeout_s"] = "900"
    before = path.read_bytes()
    r = main.post("/settings/providers/text", data=data, headers=FORM)
    assert r.status_code == 403 and "Edit providers from this machine" in r.text
    assert path.read_bytes() == before and not ce.backups(path)

    # the local listener of the same app saves
    assert "data-providers-read-only" not in local_html and "Save Writing" in local_html
    r = local.post(
        "/settings/providers/text", data=data, headers={"Origin": "http://127.0.0.1:18791"}, follow_redirects=False
    )
    assert r.status_code == 303 and "timeout_s = 900" in path.read_text()


# --- W4b: the TTS fallback section ------------------------------------------------------------------------


class FallbackHttp:
    """GET answers only: the free check. Any POST (a TTS request) fails the test."""

    def __init__(self, status, data):
        self.status, self.data = status, data
        self.gets = []
        self.headers = []

    def get(self, url, headers, timeout):
        import json

        from news_digest.tts.http import HttpResponse

        self.gets.append(url)
        self.headers.append(dict(headers))
        return HttpResponse(self.status, json.dumps(self.data).encode(), {"content-type": "application/json"})

    def post(self, url, headers, body, timeout):
        raise AssertionError(f"the fallback test sent a POST to {url}")


def test_the_fallback_section_is_folded_and_empty_without_a_fallback(site):
    client, _ = site
    html = client.get("/settings/providers").text
    data = form_of(html, "tts")
    assert data["tts.fallback.provider"] == "" and data["tts.fallback.model"] == ""
    assert "Backup voice: not set" in html and 'data-provider-test="tts_fallback"' not in html
    assert "[tts.fallback]" in html and "[tts.fallback.prices]" in html
    assert "Not set" in html  # the empty choice of the fallback provider select
    assert 'placeholder="Aoede"' in html  # an empty fallback voice means the [tts] voice


def test_saving_a_fallback_writes_its_tables_and_reloads(site, config_path, key_file):
    client, handlers = site
    r = save(
        client,
        tts__fallback__provider="openai_compat",
        tts__fallback__model="google/gemini-3.8-flash-tts",
        tts__fallback__base_url="https://openrouter.ai/api/v1",
        tts__fallback__api_key_file=str(key_file),
        tts__fallback__prices__checked="2026-11-30",
        tts__fallback__prices__input="1.0",
        tts__fallback__prices__output="20",
    )
    assert r.status_code == 303, r.text
    text = config_path.read_text()
    assert "[tts.fallback]" in text and "[tts.fallback.prices]" in text
    assert "# counts failed requests too" in text  # comments kept
    fb = handlers.cfg.tts.fallback
    assert fb is not None and fb.model == "google/gemini-3.8-flash-tts" and fb.prices.output == 20.0
    html = client.get("/settings/providers").text
    assert "Backup voice: OpenRouter" in html and 'data-provider-test="tts_fallback"' in html
    assert "0 of 10 requests (local count)" in html  # its own counter line
    assert FAKE_KEY not in html

    # Empty every fallback field: both tables go away.
    empty = {f"tts__fallback__{f.key}": "" for f in pv.TTS_FIELDS}
    empty |= {f"tts__fallback__prices__{f.key}": "" for f in pv.PRICE_FIELDS}
    assert save(client, **empty).status_code == 303
    assert "[tts.fallback" not in config_path.read_text() and handlers.cfg.tts.fallback is None


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"tts__fallback__model": "m"}, "tts.fallback.provider: is required"),
        ({"tts__fallback__provider": "gemini"}, "tts.fallback.model: is required"),
        (
            {"tts__fallback__provider": "gemini", "tts__fallback__model": "gemini-3.8-flash-tts"},
            "tts.fallback.model: must differ from [tts]",
        ),
        ({"tts__fallback__provider": "openai_compat", "tts__fallback__model": "m"}, "tts.fallback.base_url"),
    ],
)
def test_a_bad_fallback_writes_nothing(site, config_path, changes, message):
    client, _ = site
    before = config_path.read_bytes()
    r = save(client, **changes)
    assert r.status_code == 400 and message in unescape(r.text)
    assert config_path.read_bytes() == before


def test_a_key_value_in_a_fallback_field_is_refused_and_never_shown(site, config_path, caplog):
    client, _ = site
    r = save(client, tts__fallback__provider="gemini", tts__fallback__model="m", tts__fallback__api_key_env=LEAK)
    assert r.status_code == 400 and "tts.fallback.api_key_env" in r.text
    assert LEAK not in r.text and LEAK not in caplog.text


def test_the_fallback_test_button_uses_the_free_check_of_its_provider(config_path, key_file):
    from news_digest.web.settings import ProviderChecks

    text = config_path.read_text() + (
        f'\n[tts.fallback]\nprovider = "openai_compat"\nmodel = "google/gemini-3.8-flash-tts"\n'
        f'base_url = "https://openrouter.ai/api/v1"\napi_key_file = "{key_file}"\n'
    )
    config_path.write_text(text)
    client, handlers = make_site(config_path)
    http = FallbackHttp(200, {"data": {"limit_remaining": 4.5}})
    handlers.checks = ProviderChecks(handlers.cfg, tts_http=http, environ={})
    body = client.post("/api/providers/test", json={"kind": "tts_fallback"}, headers={**FORM, "X-ND-Token": "tok"})
    assert body.status_code == 200, body.text
    assert body.json()["ok"] is True and "OpenRouter accepted the key" in body.json()["message"]
    assert http.gets == ["https://openrouter.ai/api/v1/key"]
    assert FAKE_KEY not in body.text

    refused = FallbackHttp(401, {"error": {"code": 401, "message": f"bad key {FAKE_KEY}"}})
    handlers.checks = ProviderChecks(handlers.cfg, tts_http=refused, environ={})
    body = client.post("/api/providers/test", json={"kind": "tts_fallback"}, headers={**FORM, "X-ND-Token": "tok"})
    assert body.json()["ok"] is False and "tts.fallback.api_key_file" in body.json()["message"]
    assert FAKE_KEY not in body.text


def test_the_fallback_test_without_a_fallback_says_so(site):
    client, _ = site
    body = client.post("/api/providers/test", json={"kind": "tts_fallback"}, headers={**FORM, "X-ND-Token": "tok"})
    assert body.json()["ok"] is False and "No TTS fallback" in body.json()["message"]


# --- presets (spec section 3, "Presets") -------------------------------------------------------------------


def preset(client, section, preset_id, url="", **changes):
    data = page_form(client, pv.job_of(section))
    for key, value in changes.items():
        data[key.replace("__", ".")] = value
    data.update({"preset_for": section, f"preset.{section}": preset_id, f"preset_url.{section}": url})
    return client.post("/settings/providers/preset", data=data, headers=FORM, follow_redirects=False)


def test_presets_are_offered_without_js(site):
    client, _ = site
    html = client.get("/settings/providers").text
    for section in ("text", "tts", "tts.fallback"):
        assert f'name="preset.{section}"' in html
        assert f'formaction="/settings/providers/preset" name="preset_for" value="{section}"' in html
    assert 'name="preset.text.tasks.digest"' not in html and 'name="preset.source_finder"' not in html
    assert '<option value="9router-local">9router (on this machine)</option>' in html
    assert "<script>" not in html  # the strict CSP: no inline script
    # Enter in a field submits with the form's first submit button: it must save its own card, not fill a preset
    for job in pv.JOB_IDS:
        form = html[html.index(f'action="/settings/providers/{job}"') :]
        first = re.search(r'<button[^>]*type="submit"[^>]*>', form)[0]
        assert "data-default-save" in first and "formaction" not in first


def test_9router_preset_fills_the_form_and_writes_nothing(site, config_path):
    client, _ = site
    before = config_path.read_bytes()
    r = preset(client, "text", "9router-local", text__timeout_s="700")
    assert r.status_code == 200
    assert config_path.read_bytes() == before and not ce.backups(config_path)
    data = form_of(r.text)
    assert data["text.method"] == "openai_compat"
    assert data["text.base_url"] == "http://localhost:20128/v1"
    assert data["text.structured"] == "none"
    assert data["text.token_param"] == "max_tokens"
    assert data["text.api_key_file"] == "~/.config/9router/api-key"  # another server: the key source changes
    assert data["text.api_key_env"] == ""
    assert data["text.model"] == "google/gemini-3-flash"  # never a model: Fetch models picks it
    assert data["text.timeout_s"] == "700"  # what was typed stays
    assert "data-preset-note" in r.text and "Nothing is saved yet" in r.text and "Fetch models" in r.text
    assert '<details class="job-edit" data-job-edit="text" open>' in r.text  # the card of the preset stays open

    # the filled form saves as usual
    r = client.post("/settings/providers/text", data=data, headers=FORM, follow_redirects=False)
    assert r.status_code == 303
    cfg = load_config_file(config_path)
    assert (cfg.text.base_url, cfg.text.structured, cfg.text.token_param) == (
        "http://localhost:20128/v1",
        "none",
        "max_tokens",
    )
    assert cfg.text.api_key_file == Path("~/.config/9router/api-key").expanduser()


def test_remote_9router_preset_needs_the_typed_url(site, config_path):
    client, _ = site
    r = preset(client, "text", "9router-remote")
    assert r.status_code == 400 and "type the server URL for the preset 9router (remote server)" in r.text
    assert form_of(r.text)["text.base_url"] == "https://openrouter.ai/api/v1"  # unchanged on an error
    r = preset(client, "text", "9router-remote", url="ftp://router.example.test")
    assert r.status_code == 400 and "must be an http(s) URL" in r.text
    r = preset(client, "text", "9router-remote", url="router.example.test")
    assert r.status_code == 200
    data = form_of(r.text)
    assert data["text.base_url"] == "https://router.example.test/v1"
    assert data["text.structured"] == "none"


def test_same_server_keeps_the_key_source(site, key_file):
    client, _ = site
    r = preset(client, "text", "openrouter")
    data = form_of(r.text)
    assert data["text.api_key_file"] == str(key_file)
    assert data["text.structured"] == "json_schema"
    assert "key stays as it was" in r.text


def test_anthropic_preset_removes_token_param_and_tts_preset(site):
    client, _ = site
    data = form_of(preset(client, "text", "anthropic", text__token_param="max_completion_tokens").text)
    assert (data["text.method"], data["text.base_url"], data["text.token_param"]) == (
        "anthropic_compat",
        "https://api.anthropic.com",
        "",
    )
    data = form_of(preset(client, "tts", "openrouter").text, "tts")
    assert (data["tts.provider"], data["tts.base_url"]) == ("openai_compat", "https://openrouter.ai/api/v1")
    assert data["tts.api_key_file"] == "~/.config/openrouter/api-key"


def test_unknown_preset_or_section_is_refused(site):
    client, _ = site
    assert preset(client, "text", "nope").status_code == 400
    assert preset(client, "source_finder", "openrouter").status_code == 400


def test_the_tailscale_listener_refuses_a_preset(tmp_path, key_file):
    _, main, _ = tailscale_sites(tmp_path, key_file)
    html = main.get("/settings/providers").text
    assert 'name="preset.text"' not in html
    data = {"token": "tok", "preset_for": "text", "preset.text": "openrouter"}
    assert main.post("/settings/providers/preset", data=data, headers=FORM).status_code == 403


def test_preset_url_and_key_rules():
    assert pv.preset_url("router.example.test") == "https://router.example.test/v1"
    assert pv.preset_url("http://10.0.0.2:20128/") == "http://10.0.0.2:20128/v1"
    assert pv.preset_url("https://r.example.test/api/v1") == "https://r.example.test/api/v1"
    assert pv.preset_url("") is None and pv.preset_url("https://a b") is None
    local = pv.apply_preset({}, "text", "local")
    assert local.values["text.base_url"] == "http://localhost:8080/v1"
    assert local.values["text.api_key_file"] == "" and not local.errors
    typed = pv.apply_preset({}, "text", "local", "http://127.0.0.1:1234/v1")
    assert typed.values["text.base_url"] == "http://127.0.0.1:1234/v1"
    # a TTS Gemini block with an empty base_url is the same server as the preset: the key source stays
    kept = pv.apply_preset({"tts.provider": "gemini", "tts.api_key_env": "GEMINI_API_KEY"}, "tts", "gemini").values
    assert kept["tts.api_key_env"] == "GEMINI_API_KEY"
    # every preset fills only provider keys, never a model
    for section, presets in pv.PRESETS.items():
        for p in presets:
            assert not {"model", "models"} & set(p.values), (section, p.id)


def test_text_preset_refuses_overrides_that_mix_servers():
    # (A) own key, server from [text]: its key would go to the new 9router server
    a = pv.apply_preset(
        {"text.method": "openai_compat", "text.base_url": "https://openrouter.ai/api/v1",
         "text.tasks.digest.api_key_file": "~/.config/other/key"},
        "text", "9router-local",
    )  # fmt: skip
    assert len(a.errors) == 1 and "text.tasks.digest has its own key source" in a.errors[0]
    assert a.values["text.base_url"] == "https://openrouter.ai/api/v1"  # nothing filled
    # (B) own server, key from [text]: the new 9router key would go to that server
    b = pv.apply_preset(
        {"text.method": "openai_compat", "text.base_url": "https://openrouter.ai/api/v1",
         "text.tasks.radio_script.base_url": "https://other.example.test/v1"},
        "text", "9router-local",
    )  # fmt: skip
    assert len(b.errors) == 1 and "text.tasks.radio_script has its own server URL" in b.errors[0]
    # both halves set, or neither: the override is independent, or follows [text] fully
    ok = pv.apply_preset(
        {"text.tasks.digest.base_url": "https://other.example.test/v1", "text.tasks.digest.api_key_env": "OTHER_KEY"},
        "text", "9router-local",
    )  # fmt: skip
    assert not ok.errors
    # the same server: no key moves, so a mixed override is not a problem
    same = pv.apply_preset(
        {"text.method": "openai_compat", "text.base_url": "https://openrouter.ai/api/v1",
         "text.api_key_file": "~/k", "text.tasks.digest.api_key_file": "~/other"},
        "text", "openrouter",
    )  # fmt: skip
    assert not same.errors and same.values["text.api_key_file"] == "~/k"


def test_mixed_override_refusal_through_the_page(site, config_path):
    client, _ = site
    before = config_path.read_bytes()
    r = preset(client, "text", "9router-local", text__tasks__digest__api_key_env="DIGEST_KEY")
    assert r.status_code == 400 and "text.tasks.digest has its own key source" in unescape(r.text)
    assert config_path.read_bytes() == before


def test_another_scheme_is_another_server():
    values = {"text.method": "openai_compat", "text.base_url": "https://r.example.test/v1", "text.api_key_file": "~/k"}
    plain = pv.apply_preset(values, "text", "9router-remote", "http://r.example.test/v1")
    assert plain.values["text.api_key_file"] == "~/.config/9router/api-key"
    assert "key stays as it was" not in plain.note
    # https with the default port written out is the same server
    same = pv.apply_preset(values, "text", "9router-remote", "https://r.example.test:443/v1")
    assert same.values["text.api_key_file"] == "~/k" and "key stays as it was" in same.note


def test_malformed_urls_give_a_form_error_not_a_crash(site):
    assert pv.preset_url("http://[::1") is None
    values = {"text.method": "openai_compat", "text.base_url": "http://[::1", "text.api_key_file": "~/k"}
    result = pv.apply_preset(values, "text", "9router-local")
    assert not result.errors and result.values["text.api_key_file"] == "~/.config/9router/api-key"
    client, _ = site
    r = preset(client, "text", "9router-remote", url="http://[::1")
    assert r.status_code == 400 and "must be an http(s) URL" in r.text


# --- login mode: an admin saves after entering the password again ------------------------------------------------


def login_sites(tmp_path, key_file):
    from news_digest.accounts import Accounts
    from news_digest.web.auth import Gate, RateLimiter
    from tests.auth_helpers import PASSWORD, Clock, cheap_hasher

    path = tmp_path / "conf" / "config.toml"
    path.parent.mkdir()
    text = CONFIG.format(data_dir=tmp_path / "data", key_file=key_file).replace(
        "port = 18790                         # the port I use",
        'port = 18790\nremote_access = "login"\nhosts = ["news.example.com"]',
    )
    path.write_text(text)
    path.chmod(0o600)
    cfg = load_config_file(path)
    clock = Clock()
    accounts = Accounts(cfg.data_dir / "accounts.db", clock=clock, hasher=cheap_hasher())
    accounts.add_user("admin@example.com", PASSWORD, "admin")
    accounts.add_user("user@example.com", PASSWORD, "user")
    gate = Gate(accounts, limiter=RateLimiter(clock=clock))
    [(_, app)] = web_app.listener_apps(cfg, "tok", gate=gate)

    def client(email):
        c = TestClient(app, base_url="https://news.example.com")
        r = c.post(
            "/login",
            data={"email": email, "password": PASSWORD},
            headers={"Origin": "https://news.example.com"},
            follow_redirects=False,
        )
        assert r.status_code == 303
        return c

    return path, clock, client


def test_login_mode_provider_save_needs_an_admin_with_a_fresh_password(tmp_path, key_file):
    from news_digest.accounts import REAUTH_S
    from tests.auth_helpers import PASSWORD

    path, clock, client = login_sites(tmp_path, key_file)
    origin = {"Origin": "https://news.example.com"}
    before = path.read_bytes()

    user = client("user@example.com")
    html = user.get("/settings/providers").text
    assert "Only an admin can change AI providers" in html and "<form" not in html.split('id="providers-h"', 1)[1]
    token = re.search(r'name="nd-token" content="([^"]+)"', html)[1]
    data = {"token": token, "text.base_url": "https://evil.example/v1"}
    r = user.post("/settings/providers/text", data=data, headers=origin)
    assert r.status_code == 403 and path.read_bytes() == before
    fill = {**data, "preset_for": "text", "preset.text": "openrouter"}
    assert user.post("/settings/providers/preset", data=fill, headers=origin).status_code == 403

    admin = client("admin@example.com")
    html = admin.get("/settings/providers").text
    assert "You can change AI providers until" in html and "data-edit-until" in html  # the window is visible
    data = form_of(html)  # the form, opened before the password window ends
    data["text.timeout_s"] = "900"
    clock.advance(REAUTH_S + 1)
    html = admin.get("/settings/providers").text
    assert "Confirm your password to change AI providers" in html and "data-edit-until" not in html
    assert 'name="preset.text"' not in html and "data-job-edit" not in html
    # a save after the window: refused, but the card comes back with what was typed and the confirm button
    r = admin.post("/settings/providers/text", data=data, headers=origin)
    assert r.status_code == 403 and path.read_bytes() == before and not ce.backups(path)
    assert form_of(r.text)["text.timeout_s"] == "900" and "data-job-edit" in r.text
    assert 'href="/account/confirm?next=/settings/providers"' in r.text and "press Save again" in r.text
    assert 'action="/settings/providers/tts"' not in r.text  # only that card
    assert 'name="preset.text"' not in r.text and "Fill fields" not in r.text  # it would answer a bare 403
    fill = {**data, "preset_for": "text", "preset.text": "openrouter"}
    r = admin.post("/settings/providers/preset", data=fill, headers=origin)
    assert r.status_code == 403 and "Confirm your password" in r.text

    r = admin.post("/account/confirm", data={"token": data["token"], "password": PASSWORD}, headers=origin)
    assert r.status_code == 200  # followed back to the settings page
    html = admin.get("/settings/providers").text
    assert "Save Writing" in html and 'name="preset.text"' in html
    fill = {**form_of(html), "preset_for": "text", "preset.text": "openrouter"}
    assert admin.post("/settings/providers/preset", data=fill, headers=origin).status_code == 200
    # Save again with the form that was refused: it goes through
    r = admin.post("/settings/providers/text", data=data, headers=origin, follow_redirects=False)
    assert r.status_code == 303 and "timeout_s = 900" in path.read_text()


def test_login_mode_shows_key_file_paths_to_admins_only(tmp_path, key_file):
    """The same rule as the Server tab: in login mode a user who is not an admin never sees a server path."""
    from news_digest.accounts import REAUTH_S

    path, clock, client = login_sites(tmp_path, key_file)
    user = client("user@example.com")
    html = user.get("/settings/providers").text
    assert str(key_file) not in html and str(tmp_path) not in html and str(path) not in html
    assert "Key from <b>a key file</b>" in html  # the source without the path
    handlers = user.app.app.state.handlers
    form = handlers._provider_form(None, None, read_only="not_admin", admin=False)
    assert not any(str(tmp_path) in v for v in form["values"].values())
    assert not any(str(tmp_path) in v for v in form["placeholders"].values())
    assert form["path"] is None and form["notes"] == {} and form["master_note"] is None

    admin = client("admin@example.com")
    html = admin.get("/settings/providers").text
    assert f'Key file <b class="mono">{key_file}</b>' in html and "Key from <b>a key file</b>" not in html
    assert form_of(html)["text.api_key_file"] == str(key_file)
    clock.advance(REAUTH_S + 1)  # an admin without a recent password still sees them (read only)
    html = admin.get("/settings/providers").text
    assert f'Key file <b class="mono">{key_file}</b>' in html


def test_the_server_tab_in_tailscale_mode(tmp_path, key_file):
    path, main, local = tailscale_sites(tmp_path, key_file)
    for site in (main, local):
        html = site.get("/settings/server").text
        assert "http://127.0.0.1:18791" in html and "the only address that can change AI providers" in html
        assert "me@example.com" in html and str(path) in html
        assert "master.key" in html and "news-digest doctor" in html
        assert 'Reached through <span class="mono">tailscale serve</span>, not opened directly' in html
        assert "http://127.0.0.1:18790" not in html  # the main port answers 403 when opened directly


def test_the_server_tab_in_login_mode_links_the_account(tmp_path, key_file):
    path, _, client = login_sites(tmp_path, key_file)
    html = client("user@example.com").get("/settings/server").text
    # the file paths are for admins only in login mode
    assert str(path) not in html and "master.key" not in html and str(tmp_path / "data") not in html
    assert "Ask an admin for the server details" in html
    admin = client("admin@example.com").get("/settings/server").text
    assert str(path) in admin and "master.key" in admin and "Ask an admin" not in admin
    assert "Own login, behind a reverse proxy" in html and "news.example.com" in html
    assert '<a href="/account">Account</a>' in html and "news-digest user" in html
