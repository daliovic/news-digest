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
    `service.<table>` / `model_other.<table>` of one table."""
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
    for m in re.finditer(
        r'<input class="[^"]*" id="[^"]*" name="([^"]+)" type="(?:text|password)" value="([^"]*)"', part
    ):
        out.setdefault(m[1], unescape(m[2]))
    for m in re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', part):
        out[m[1]] = unescape(m[2])
    for m in re.finditer(r'<input type="checkbox" name="([^"]+)"[^>]*>', part):
        if re.search(r"\bchecked\b", m[0]):  # a browser sends a checked box only
            out[m[1]] = "on"
    for m in re.finditer(r'<textarea [^>]*name="([^"]+)"[^>]*>(.*?)</textarea>', part, re.S):
        out[m[1]] = unescape(m[2])
    for m in re.finditer(r'<select [^>]*name="([^"]+)"[^>]*>(.*?)</select>', part, re.S):
        chosen = re.search(r'<option value="([^"]*)"[^>]*\bselected\b', m[2])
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
    jobs = {job_of_field(n) for n in names if "." in n}  # backup_on and other switches belong to their card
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
    assert data["service.text"] == "openrouter" and "text.method" not in data  # the Provider sets the method
    assert data["text.models"] == "google/gemini-3-flash\ngoogle/gemini-3-pro"
    assert data["text.api_key_file"] == str(key_file)
    assert data["text.tasks.radio_script.max_output_tokens"] == "16000"
    assert form_of(html, "tts")["tts.prices.checked"] == "2026-11-28"
    assert data["text.structured"] == ""  # not set in the file: the default is said in the select
    assert "Default (JSON schema)" in html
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
    r = save(client, text__tasks__rank__api_key_file=str(tmp_path / "keys" / "none"))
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
    cards = (("text", "Writing"), ("tts", "Voice"), ("source_finder", "Finding sources"), ("search", "Web search"))
    for job, title in cards:
        form = html[html.index(f'action="/settings/providers/{job}"') :]
        form = form[: form.index("</form>")]
        assert f"Save {title}</button>" in form and 'name="token"' in form and 'name="config_sha"' in form
        names = set(re.findall(r'name="([a-z_]+(?:\.[a-z_0-9]+)+)"', form))
        fields = {n for n in names if n in FIELD_JOBS}
        assert fields and {FIELD_JOBS[n] for n in fields} == {job}, (job, fields)
    # the voice card holds the backup voice; the writing card holds the per-step overrides and prices
    assert "service.tts.fallback" in form_of(html, "tts") and "text.tasks.rank.model" in form_of(html)
    # closed until "Change" is pressed (a refused save opens its card, see below)
    assert html.count('<details class="job-edit"') == 4 and 'job-edit" data-job-edit="text" open' not in html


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
        ("tts:gemini", None, "Google Gemini"),
        ("tts:openai_compat", "https://openrouter.ai/api/v1", "OpenRouter"),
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
    section, kind = ("tts", "provider") if method.startswith("tts:") else ("text", "method")
    values = {f"{section}.{kind}": method.removeprefix("tts:"), f"{section}.base_url": base_url or ""}
    assert pv.provider_label(section, values) == label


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
        text__tasks__rank__model="google/gemini-3-pro",
        text__prices__checked="2026-11-30",
        text__prices__input="0.3",
        text__prices__output="2.5",
        text__models="google/gemini-3-flash\r\ngoogle/gemini-3-pro\r\n\r\nother/model",
    )
    assert r.status_code == 303
    cfg = load_config_file(config_path)
    assert cfg.text_for("rank").model == "google/gemini-3-pro"
    assert cfg.text_for("radio_script").max_output_tokens == 16000
    assert cfg.text.prices.checked == dt.date(2026, 11, 30) and cfg.text.prices.output == 2.5
    assert cfg.text.models == ("google/gemini-3-flash", "google/gemini-3-pro", "other/model")


def test_every_error_shows_in_one_round_next_to_its_field(site, config_path):
    # F26: a number that does not parse and a load rule error of another field come back together, by label,
    # each next to its field (aria-invalid, aria-describedby) and in the list at the top with a link to it.
    client, _ = site
    before = config_path.read_bytes()
    r = save(client, text__timeout_s="ten", text__max_output_tokens="0", text__structured="telepathy")
    assert r.status_code == 400 and config_path.read_bytes() == before
    html = unescape(r.text)
    top = html.split("data-provider-errors>")[1].split("</div>")[0]
    for name, text in [
        ("text.timeout_s", "Timeout: enter a whole number of seconds, like 600"),
        ("text.max_output_tokens", "Most output tokens per call: enter a number from 1 to 1000000"),
        ("text.structured", "Structured answers: must be one of"),
    ]:
        fid = "p-" + name.replace(".", "-")
        assert f'<a href="#{fid}">Writing: {text}' in top
        control = re.search(rf'<(?:input|select)[^>]* id="{fid}"[^>]*>', html)[0]
        assert f'aria-invalid="true" aria-describedby="{fid}-error"' in control
        assert re.search(rf'<span class="field-error" id="{fid}-error"[^>]*>.*?{re.escape(text)}', html)
    assert html.count('aria-invalid="true"') == 3
    # the folded Advanced part with a wrong field starts open
    assert '<details class="disclosure advanced" data-advanced="text" open>' in html


def test_a_card_check_and_a_load_rule_error_show_together(site, config_path):
    # the form's own check (no model for the new provider) does not hide the load rules of the other fields
    client, _ = site
    r = choose(client, "text", "anthropic", text__model="", text__timeout_s="ten")
    assert r.status_code == 400
    html = unescape(r.text)
    assert "Writing: Model: choose a model of Anthropic API" in html
    assert "Writing: Timeout: enter a whole number of seconds, like 600" in html
    assert 'id="p-text-model-error"' in html and 'id="p-text-timeout_s-error"' in html


def test_a_bad_typed_key_and_a_load_rule_error_show_together(site, config_path):
    client, _ = site
    before = config_path.read_bytes()
    r = save(client, text__timeout_s="0", **{"secret.text": "two words"})
    assert r.status_code == 400 and config_path.read_bytes() == before
    html = unescape(r.text)
    top = html.split("data-provider-errors>")[1].split("</div>")[0]
    assert '<a href="#p-text-api_key_name">Writing: API key: ' in top
    assert '<a href="#p-text-timeout_s">Writing: Timeout: enter a number from 1 to 86400 (seconds)' in top
    key = re.search(r'<input [^>]*id="p-text-api_key_name"[^>]*>', html)[0]
    assert 'aria-invalid="true" aria-describedby="p-text-api_key_name-error"' in key
    assert "two words" not in html


def test_a_step_server_url_error_opens_its_folds(site, config_path):
    client, _ = site
    r = choose(client, "text", "9router", text__model="m", text__tasks__rank__api_key_env="DIGEST_KEY")
    assert r.status_code == 400
    html = unescape(r.text)
    assert '<a href="#p-text-tasks-rank-base_url">' in html
    control = re.search(r'<input [^>]*id="p-text-tasks-rank-base_url"[^>]*>', html)[0]
    assert 'aria-invalid="true" aria-describedby="p-text-tasks-rank-base_url-error"' in control
    assert '<details class="disclosure advanced" data-step-providers open>' in html
    step = html.split('<details class="disclosure step-provider"')[1:]
    opened = [part.split(">", 1)[0] for part in step if "[text.tasks.rank]" in part.split("</summary>")[0]]
    assert opened == [" open"]


def test_unchanged_form_writes_nothing(site, config_path):
    client, _ = site
    before = config_path.stat().st_mtime_ns
    r = save(client)
    assert r.status_code == 303 and "providers-same" in r.headers["location"]
    assert config_path.stat().st_mtime_ns == before and not ce.backups(config_path)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"text__timeout_s": "ten"}, "Writing: Timeout: enter a whole number of seconds, like 600"),
        ({"text__timeout_s": "0"}, "Writing: Timeout: enter a number from 1 to 86400 (seconds)"),
        ({"tts__min_interval_s": "nan"}, "Voice: Wait between sections: enter a number of seconds, like 30"),
        ({"tts__prices__checked": "yesterday"}, "Checked on: enter a date as YYYY-MM-DD, like 2026-12-01"),
        ({"tts__prices__input": ""}, "Input (USD per 1M tokens): fill this in"),
        ({"text__structured": "telepathy"}, "Writing: Structured answers: must be one of"),
        ({"text__api_key_env": "lower_case"}, "Writing: Key variable: must be an environment variable name"),
        ({"tts__quota_reset": "Mars/Base"}, "Voice: Day resets at midnight in: must be an IANA time zone name"),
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


@pytest.mark.parametrize("field", ["tts.style", "text.api_key_file", "text.tasks.rank.model"])
def test_a_key_value_is_refused_and_never_shown(site, config_path, field, caplog):
    client, _ = site
    before = config_path.read_bytes()
    r = save(client, **{field.replace(".", "__"): LEAK})
    assert r.status_code == 400
    label = pv.FIELDS_BY_NAME[field][1].label.partition(", ")[0]
    assert f"{label}: key values are not allowed in config" in r.text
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
    from news_digest.config import (
        DIGEST_KEYS,
        FINDER_KEYS,
        PRICE_KEYS,
        SEARCH_KEYS,
        TASK_KEYS,
        TEXT_KEYS,
        TTS_FALLBACK_KEYS,
        TTS_KEYS,
    )

    known = {
        "digest": DIGEST_KEYS,
        "text": TEXT_KEYS,
        "text.prices": PRICE_KEYS,
        "tts": TTS_KEYS,
        "tts.prices": PRICE_KEYS,
        "tts.fallback": TTS_FALLBACK_KEYS,
        "tts.fallback.prices": PRICE_KEYS,
        "source_finder": (TASK_KEYS - {"models", "prices"}) | FINDER_KEYS,
        "source_finder.prices": PRICE_KEYS,
        "search": SEARCH_KEYS,
        "search.prices": PRICE_KEYS,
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
    assert "backup_on" not in data and data["tts.fallback.model"] == ""  # the switch is off
    assert "Backup voice: not set" in html and 'data-provider-test="tts_fallback"' not in html
    assert '<input type="checkbox" name="backup_on" data-backup-switch>' in html
    assert 'value="none"' not in html.split('name="service.tts.fallback"')[1].split("</select>")[0]
    assert "[tts.fallback.prices]" not in html  # prices are one fold per card, by block name
    # the fields of a backup voice are hidden until the switch is on; an empty voice means the [tts] voice
    assert "<div data-backup-fields hidden>" in html
    block = html[html.index('data-provider-block-fields="tts.fallback"') :]
    assert "Default: Aoede" in block


def test_saving_a_fallback_writes_its_tables_and_reloads(site, config_path, key_file):
    client, handlers = site
    r = save(
        client,
        backup_on="on",
        service__tts__fallback="openrouter",
        tts__fallback__model="google/gemini-3.8-flash-tts",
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

    # the switch off: both tables go away
    assert save(client, "tts").status_code == 303  # the page form has the switch on: keep
    assert handlers.cfg.tts.fallback is not None
    data = {k: v for k, v in page_form(client, "tts").items() if k != "backup_on"}
    assert client.post("/settings/providers/tts", data=data, headers=FORM, follow_redirects=False).status_code == 303
    assert "[tts.fallback" not in config_path.read_text() and handlers.cfg.tts.fallback is None


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"service__tts__fallback": "gemini"}, "Backup voice: Model: choose a model of Google Gemini (free tier)"),
        (
            {"service__tts__fallback": "gemini", "tts__fallback__model": "gemini-3.8-flash-tts"},
            "Backup voice: Model: must differ from [tts]",
        ),
        (
            {"service__tts__fallback": "openai_compat", "tts__fallback__model": "m"},
            "Backup voice: Server URL: type the address of your server",
        ),
    ],
)
def test_a_bad_fallback_writes_nothing(site, config_path, changes, message):
    client, _ = site
    before = config_path.read_bytes()
    r = save(client, backup_on="on", **changes)
    assert r.status_code == 400 and message in unescape(r.text)
    assert config_path.read_bytes() == before


def test_a_key_value_in_a_fallback_field_is_refused_and_never_shown(site, config_path, caplog):
    client, _ = site
    r = save(client, "tts", backup_on="on", service__tts__fallback="gemini", tts__fallback__model="m",
             tts__fallback__api_key_env=LEAK)  # fmt: skip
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


# --- the Provider choice (spec section 3, "Providers") ------------------------------------------------------


def choose(client, section, provider_id, *, apply=False, **changes):
    """Post the card of `section` with another Provider (and `changes`), like the browser sends it."""
    job = pv.job_of(section)
    data = page_form(client, job)
    for key, value in changes.items():
        data[key.replace("__", ".")] = value
    data[f"service.{section}"] = provider_id
    if apply:
        data["action"] = "apply"
    return client.post(f"/settings/providers/{job}", data=data, headers=FORM, follow_redirects=False)


def options(html, section):
    select = re.search(rf'<select [^>]*name="service\.{re.escape(section)}"[^>]*>(.*?)</select>', html, re.S)[1]
    return re.findall(r'<option value="([^"]+)"', select)


def test_the_provider_select_works_without_js(site):
    client, _ = site
    html = client.get("/settings/providers").text
    for section in ("text", "tts", "tts.fallback", "source_finder"):
        assert f'name="service.{section}"' in html
    assert 'name="action" value="apply"' in html  # Apply shows the fields of the chosen provider on the server
    assert options(html, "text") == [
        "claude_cli", "codex_cli", "openrouter", "gemini", "anthropic", "9router", "openai_compat", "anthropic_compat"
    ]  # fmt: skip
    assert options(html, "source_finder") == ["claude_cli", "openrouter", "anthropic", "anthropic_compat"]
    assert options(html, "tts") == ["gemini", "openrouter", "openai_compat"]
    assert options(html, "tts.fallback") == ["gemini", "openrouter", "openai_compat"]  # on or off: the switch
    assert '<option value="openrouter" selected>OpenRouter</option>' in html  # derived from method and server
    assert "<script>" not in html  # the strict CSP: no inline script
    # only the fields of OpenRouter are shown: no server URL (it is fixed), no Claude Code budget
    assert re.search(r'<div class="field"[^>]*data-show-for="9router anthropic_compat openai_compat" hidden>\s*'
                     r'<label for="p-text-base_url">', html)  # fmt: skip
    assert re.search(r'data-show-for="claude_cli" hidden>\s*<label for="p-text-max_budget_usd">', html)
    # labels in plain words; the config key is only a small hint in Advanced
    assert 'Timeout, seconds <span class="key-hint mono">timeout_s</span>' in html
    assert '<label for="p-text-model">Model</label>' in html
    # Enter in a field submits with the form's first submit button: it must save its own card, not Apply
    for job in pv.JOB_IDS:
        form = html[html.index(f'action="/settings/providers/{job}"') :]
        first = re.search(r'<button[^>]*type="submit"[^>]*>', form)[0]
        assert "data-default-save" in first and 'value="apply"' not in first


def test_apply_shows_the_fields_of_the_new_provider_and_writes_nothing(site, config_path):
    client, _ = site
    before = config_path.read_bytes()
    r = choose(client, "text", "claude_cli", apply=True, text__timeout_s="700")
    assert r.status_code == 200
    assert config_path.read_bytes() == before and not ce.backups(config_path)
    assert "Showing the fields of the chosen provider. Nothing is saved yet." in r.text
    assert "Choose a model for it, then Save." in r.text
    assert '<details class="job-edit" data-job-edit="text" open>' in r.text  # the card stays open
    data = form_of(r.text)
    assert data["service.text"] == "claude_cli"
    assert data["text.model"] == ""  # the model of OpenRouter does not belong to Claude Code
    assert '<option value="sonnet" data-listed>sonnet</option>' in r.text  # the aliases, known without a call
    assert data["text.timeout_s"] == "700"  # what was typed stays
    assert re.search(r'data-show-for="claude_cli">\s*<label for="p-text-max_budget_usd">', r.text)  # now shown


def test_a_provider_change_clears_the_model_and_needs_a_new_one(site, config_path, key_file):
    client, _ = site
    before = config_path.read_bytes()
    r = choose(client, "text", "anthropic")
    assert r.status_code == 400 and "Writing: Model: choose a model of Anthropic API" in r.text
    assert config_path.read_bytes() == before
    assert form_of(r.text)["service.text"] == "anthropic"  # the refused form keeps the chosen provider

    r = choose(client, "text", "anthropic", text__model="claude-sonnet-5.5")
    assert r.status_code == 303
    cfg = load_config_file(config_path)
    assert (cfg.text.method, cfg.text.base_url, cfg.text.model) == (
        "anthropic_compat",
        "https://api.anthropic.com",
        "claude-sonnet-5.5",
    )
    assert cfg.text.models == ("claude-sonnet-5.5",)  # the old Run page choices belonged to OpenRouter
    assert cfg.text.api_key_file != key_file  # the key file of OpenRouter does not go to Anthropic
    assert cfg.text.token_param is None or cfg.text.method == "anthropic_compat"
    assert form_of(client.get("/settings/providers").text)["service.text"] == "anthropic"


def test_9router_uses_its_default_url_and_no_structured_answers(site, config_path):
    client, _ = site
    r = choose(client, "text", "9router", text__model="combo-news")
    assert r.status_code == 303, r.text
    cfg = load_config_file(config_path)
    assert (cfg.text.base_url, cfg.text.structured, cfg.text.token_param) == (
        "http://localhost:20128/v1",
        "none",
        "max_tokens",
    )
    assert form_of(client.get("/settings/providers").text)["service.text"] == "9router"


@pytest.mark.parametrize(
    ("typed", "message"),
    [
        ("", "Writing: Server URL: type the address of your server"),
        ("ftp://router.example.test", "Writing: Server URL: must be an http(s) URL"),
        ("https://user:pw@example.com/v1", "Writing: Server URL: must be an http(s) URL"),
        ("http://[::1", "Writing: Server URL: must be an http(s) URL"),
    ],
)
def test_another_server_needs_its_url(site, config_path, typed, message):
    client, _ = site
    before = config_path.read_bytes()
    r = choose(client, "text", "openai_compat", text__model="m", text__base_url=typed)
    assert r.status_code == 400 and message in unescape(r.text)
    assert config_path.read_bytes() == before


def test_writing_with_an_api_provider_needs_a_model(site, config_path):
    client, _ = site
    r = save(client, text__model="", text__models="")
    assert r.status_code == 400 and "Writing: Model: choose a model" in r.text
    # Claude Code has a default model (an alias)
    assert choose(client, "text", "claude_cli", text__model="sonnet").status_code == 303
    assert save(client, text__model="", text__models="").status_code == 303


def test_the_backup_voice_switch_turns_it_on_and_off(site, config_path):
    client, handlers = site
    r = choose(client, "tts.fallback", "openrouter", backup_on="on", tts__fallback__model="google/gemini-3.8-flash-tts")
    assert r.status_code == 303, r.text
    fb = handlers.cfg.tts.fallback
    assert (fb.provider, fb.base_url, fb.model) == (
        "openai_compat",
        "https://openrouter.ai/api/v1",
        "google/gemini-3.8-flash-tts",
    )
    html = client.get("/settings/providers").text
    assert '<input type="checkbox" name="backup_on" data-backup-switch checked>' in html
    assert '<option value="openrouter" selected>OpenRouter</option>' in html.split('name="service.tts.fallback"')[1]
    assert "<div data-backup-fields>" in html
    # the switch on without a provider choice in the form: the first one
    # off: the tables go
    data = {k: v for k, v in page_form(client, "tts").items() if k != "backup_on"}
    assert client.post("/settings/providers/tts", data=data, headers=FORM, follow_redirects=False).status_code == 303
    assert "[tts.fallback" not in config_path.read_text() and handlers.cfg.tts.fallback is None


def test_turning_off_a_backup_voice_with_a_saved_key_asks_to_confirm(site, config_path):
    client, handlers = site
    r = choose(client, "tts.fallback", "openrouter", backup_on="on", tts__fallback__model="m-tts",
               **{"secret.tts.fallback": "sk-or-v1-backup-key-0000"})  # fmt: skip
    assert r.status_code == 303 and 'api_key_name = "tts.fallback"' in config_path.read_text()
    html = client.get("/settings/providers").text
    assert '<label class="switch" data-backup-key-confirm hidden>' in html  # shown by JS when switched off
    data = {k: v for k, v in page_form(client, "tts").items() if k != "backup_on"}
    before = config_path.read_bytes()
    r = client.post("/settings/providers/tts", data=data, headers=FORM)
    assert r.status_code == 400 and "it has a saved key" in r.text and config_path.read_bytes() == before
    data["backup_remove_key"] = "on"
    assert client.post("/settings/providers/tts", data=data, headers=FORM, follow_redirects=False).status_code == 303
    assert handlers.cfg.tts.fallback is None
    assert keystore.list_keys(keystore.store_path(handlers.cfg.data_dir)) == []


def test_a_refused_backup_off_keeps_the_saved_key(site, config_path):
    # Refused "off" (no confirm), then switched back on and saved: the key and its name stay.
    client, handlers = site
    r = choose(client, "tts.fallback", "openrouter", backup_on="on", tts__fallback__model="m-tts",
               **{"secret.tts.fallback": "sk-or-v1-backup-key-0000"})  # fmt: skip
    assert r.status_code == 303
    store = keystore.store_path(handlers.cfg.data_dir)
    saved = keystore.list_keys(store)
    assert saved
    data = {k: v for k, v in page_form(client, "tts").items() if k != "backup_on"}
    r = client.post("/settings/providers/tts", data=data, headers=FORM)
    assert r.status_code == 400 and "it has a saved key" in r.text
    # the page shows the switch off, asks for the confirm, and keeps the submitted backup fields
    assert '<input type="checkbox" name="backup_on" data-backup-switch>' in r.text
    assert '<label class="switch" data-backup-key-confirm>' in r.text
    assert '<option value="openrouter" selected>OpenRouter</option>' in r.text.split('name="service.tts.fallback"')[1]
    again = form_of(r.text, "tts")
    assert again["tts.fallback.api_key_name"] == "tts.fallback" and again["tts.fallback.model"] == "m-tts"
    again["backup_on"] = "on"
    r = client.post("/settings/providers/tts", data=again, headers=FORM, follow_redirects=False)
    assert r.status_code == 303, r.text
    assert 'api_key_name = "tts.fallback"' in config_path.read_text()
    assert handlers.cfg.tts.fallback is not None and keystore.list_keys(store) == saved


def test_apply_off_then_on_without_js_keeps_the_saved_key(site, config_path):
    # Without JS: switch off and Apply, switch on and Apply, then Save: the provider, model and key stay.
    client, handlers = site
    r = choose(client, "tts.fallback", "openrouter", backup_on="on", tts__fallback__model="m-tts",
               **{"secret.tts.fallback": "sk-or-v1-backup-key-0000"})  # fmt: skip
    assert r.status_code == 303
    store = keystore.store_path(handlers.cfg.data_dir)
    saved = keystore.list_keys(store)
    assert saved
    data = {k: v for k, v in page_form(client, "tts").items() if k != "backup_on"}
    r = client.post("/settings/providers/tts", data={**data, "action": "apply"}, headers=FORM)
    assert r.status_code == 200
    assert '<input type="checkbox" name="backup_on" data-backup-switch>' in r.text
    assert '<label class="switch" data-backup-key-confirm>' in r.text
    data = {**form_of(r.text, "tts"), "backup_on": "on"}
    assert data["tts.fallback.api_key_name"] == "tts.fallback" and data["tts.fallback.model"] == "m-tts"
    r = client.post("/settings/providers/tts", data={**data, "action": "apply"}, headers=FORM)
    assert r.status_code == 200
    assert '<option value="openrouter" selected>OpenRouter</option>' in r.text.split('name="service.tts.fallback"')[1]
    data = form_of(r.text, "tts")
    assert data["backup_on"] == "on" and data["tts.fallback.api_key_name"] == "tts.fallback"
    r = client.post("/settings/providers/tts", data=data, headers=FORM, follow_redirects=False)
    assert r.status_code == 303, r.text
    fb = handlers.cfg.tts.fallback
    assert fb is not None and fb.base_url == "https://openrouter.ai/api/v1" and fb.model == "m-tts"
    assert 'api_key_name = "tts.fallback"' in config_path.read_text() and keystore.list_keys(store) == saved


def test_a_refused_backup_off_shows_a_wrong_backup_field(site, config_path):
    # Without JS: the backup fields stay hidden while the switch shows off, unless one of them has an error.
    client, _ = site
    r = choose(client, "tts.fallback", "openrouter", backup_on="on", tts__fallback__model="m-tts",
               **{"secret.tts.fallback": "sk-or-v1-backup-key-0000"})  # fmt: skip
    assert r.status_code == 303
    data = {k: v for k, v in page_form(client, "tts").items() if k != "backup_on"}
    data["tts.fallback.daily_request_cap"] = "ten"
    r = client.post("/settings/providers/tts", data=data, headers=FORM)
    assert r.status_code == 400 and "it has a saved key" in r.text
    assert '<input type="checkbox" name="backup_on" data-backup-switch>' in r.text
    assert "<div data-backup-fields>" in r.text  # not hidden
    assert 'href="#p-tts-fallback-daily_request_cap"' in r.text
    assert 'id="p-tts-fallback-daily_request_cap-error"' in r.text
    assert '<details class="disclosure advanced" data-advanced="tts.fallback" open>' in r.text
    # no wrong backup field: the fields stay hidden
    del data["tts.fallback.daily_request_cap"]
    r = client.post("/settings/providers/tts", data=data, headers=FORM)
    assert r.status_code == 400 and "<div data-backup-fields hidden>" in r.text


def test_apply_without_js_shows_the_backup_voice_fields(site, config_path):
    client, _ = site
    data = {**page_form(client, "tts"), "backup_on": "on", "action": "apply"}
    r = client.post("/settings/providers/tts", data=data, headers=FORM)
    assert r.status_code == 200 and "<div data-backup-fields>" in r.text
    assert "[tts.fallback" not in config_path.read_text()


def test_a_typed_server_url_gets_https_and_v1(site, config_path):
    client, _ = site
    r = choose(client, "text", "openai_compat", text__model="m", text__base_url="router.example.test")
    assert r.status_code == 303
    cfg = load_config_file(config_path)
    assert cfg.text.base_url == "https://router.example.test/v1" and cfg.text.structured == "none"


def test_fields_of_another_provider_are_emptied(site, config_path):
    client, _ = site
    assert choose(client, "text", "claude_cli", text__model="sonnet", text__max_budget_usd="2.5").status_code == 303
    assert "max_budget_usd = 2.5" in config_path.read_text()
    assert "api_key_file" not in config_path.read_text().split("[text]")[1].split("[")[0]  # no key for the CLI
    # back to OpenRouter: the budget of Claude Code does not stay (it was saved with OpenRouter before)
    r = choose(client, "text", "openrouter", text__model="google/gemini-3.8-flash", text__max_budget_usd="2.5")
    assert r.status_code == 303
    assert "max_budget_usd" not in config_path.read_text()


def test_the_same_provider_keeps_the_model_and_the_key_source(site, config_path, key_file):
    client, _ = site
    assert save(client, text__timeout_s="900").status_code == 303
    cfg = load_config_file(config_path)
    assert cfg.text.model == "google/gemini-3-flash" and cfg.text.api_key_file == key_file


def test_a_key_file_typed_with_the_new_provider_is_kept(site, config_path, tmp_path):
    client, _ = site
    other = tmp_path / "keys" / "gemini"
    r = choose(client, "text", "gemini", text__model="gemini-3.8-flash", text__api_key_file=str(other))
    assert r.status_code == 303
    assert load_config_file(config_path).text.api_key_file == other


def test_a_provider_change_refuses_a_step_model_of_the_old_provider(site, config_path):
    client, _ = site
    assert save(client, text__tasks__radio_script__model="google/gemini-3-pro").status_code == 303
    r = choose(client, "text", "anthropic", text__model="claude-sonnet-5.5")
    assert r.status_code == 400
    text = "Write the radio script (one step): Model: google/gemini-3-pro is a model of the old provider"
    assert text in unescape(r.text) and 'id="p-text-tasks-radio_script-model-error"' in r.text
    r = choose(client, "text", "anthropic", text__model="claude-sonnet-5.5", text__tasks__radio_script__model="")
    assert r.status_code == 303


def test_the_run_page_choices_always_hold_the_model(site, config_path):
    client, _ = site
    r = save(client, text__model="google/gemini-3.8-flash")
    assert r.status_code == 303
    cfg = load_config_file(config_path)
    assert cfg.text.models == ("google/gemini-3.8-flash", "google/gemini-3-flash", "google/gemini-3-pro")


def test_voice_providers(site, config_path, key_file):
    client, _ = site
    r = choose(client, "tts", "openrouter", tts__model="google/gemini-3.8-flash-tts")
    assert r.status_code == 303, r.text
    cfg = load_config_file(config_path)
    assert (cfg.tts.provider, cfg.tts.base_url) == ("openai_compat", "https://openrouter.ai/api/v1")
    assert cfg.tts.api_key_file is None or cfg.tts.api_key_file != key_file  # the Gemini key file does not move
    assert choose(client, "tts", "gemini", tts__model="gemini-3.8-flash-tts").status_code == 303
    cfg = load_config_file(config_path)
    assert (cfg.tts.provider, cfg.tts.base_url) == ("gemini", None)


def test_the_tailscale_listener_refuses_apply(tmp_path, key_file):
    _, main, _ = tailscale_sites(tmp_path, key_file)
    html = main.get("/settings/providers").text
    assert 'name="service.text"' not in html
    data = {"token": "tok", "service.text": "claude_cli", "action": "apply"}
    assert main.post("/settings/providers/text", data=data, headers=FORM).status_code == 403


def test_server_url_and_provider_of():
    assert pv.server_url("router.example.test") == "https://router.example.test/v1"
    assert pv.server_url("http://10.0.0.2:20128/") == "http://10.0.0.2:20128/v1"
    assert pv.server_url("https://r.example.test/api/v1") == "https://r.example.test/api/v1"
    assert pv.server_url("") is None and pv.server_url("https://a b") is None and pv.server_url("http://[::1") is None
    assert pv.provider_of("text", {}) == "claude_cli"  # the default method
    assert pv.provider_of("text", {"text.method": "openai_compat", "text.base_url": "http://127.0.0.1:20128/v1"}) == (
        "9router"
    )
    assert pv.provider_of("text", {"text.method": "openai_compat", "text.base_url": "http://[::1"}) == "openai_compat"
    assert pv.provider_of("tts", {}) == "gemini" and pv.provider_of("tts.fallback", {}) == "none"
    assert pv.provider_of("source_finder", {"source_finder.method": "openai_compat"}) == "openrouter"
    # every provider sets only provider keys, never a model
    for section, providers in pv.PROVIDERS.items():
        for p in providers:
            assert not {"model", "models"} & set(p.values), (section, p.id)


def test_a_text_provider_change_refuses_overrides_that_mix_servers():
    old = {"text.method": "openai_compat", "text.base_url": "https://openrouter.ai/api/v1", "text.model": "m"}
    # (A) own key, server from [text]: its key would go to the new 9router server
    a = pv.apply_provider({**old, "text.tasks.rank.api_key_file": "~/.config/other/key", "text.model": "x"},
                          "text", "9router", old)  # fmt: skip
    assert a.errors == [a.errors[0]] and a.errors[0].startswith(
        "text.tasks.rank.base_url: this step has its own key source"
    )
    # (B) own server, key from [text]: the new 9router key would go to that server
    b = pv.apply_provider({**old, "text.tasks.radio_script.base_url": "https://other.example.test/v1",
                           "text.model": "x"}, "text", "9router", old)  # fmt: skip
    assert b.errors == [b.errors[0]] and b.errors[0].startswith(
        "text.tasks.radio_script.base_url: this step has its own server URL"
    )
    # both halves set, or neither: the override is independent, or follows [text] fully
    own = {"text.tasks.rank.base_url": "https://o.example.test/v1", "text.tasks.rank.api_key_env": "OTHER_KEY"}
    ok = pv.apply_provider({**old, **own, "text.model": "x"}, "text", "9router", old)
    assert not ok.errors
    # the same server: no key moves, so a mixed override is not a problem
    same = pv.apply_provider({**old, "text.api_key_file": "~/k", "text.tasks.rank.api_key_file": "~/other"},
                             "text", "openrouter", {**old, "text.api_key_file": "~/k"})  # fmt: skip
    assert not same.errors and same.values["text.api_key_file"] == "~/k"


def test_mixed_override_refusal_through_the_page(site, config_path):
    client, _ = site
    before = config_path.read_bytes()
    r = choose(client, "text", "9router", text__model="m", text__tasks__rank__api_key_env="DIGEST_KEY")
    text = "Rank the stories (one step): Server URL: this step has its own key source"
    assert r.status_code == 400 and text in unescape(r.text)
    assert config_path.read_bytes() == before


def test_another_scheme_is_another_server():
    old = {"text.method": "openai_compat", "text.base_url": "https://r.example.test/v1", "text.api_key_file": "~/k",
           "text.model": "m"}  # fmt: skip
    plain = pv.apply_provider({**old, "text.base_url": "http://r.example.test/v1"}, "text", "openai_compat", old)
    assert plain.values["text.api_key_file"] == ""
    # https with the default port written out is the same server
    same = pv.apply_provider({**old, "text.base_url": "https://r.example.test:443/v1"}, "text", "openai_compat", old)
    assert same.values["text.api_key_file"] == "~/k"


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
    fill = {**data, "service.text": "claude_cli", "action": "apply"}
    assert user.post("/settings/providers/text", data=fill, headers=origin).status_code == 403

    admin = client("admin@example.com")
    html = admin.get("/settings/providers").text
    assert "You can change AI providers until" in html and "data-edit-until" in html  # the window is visible
    data = form_of(html)  # the form, opened before the password window ends
    data["text.timeout_s"] = "900"
    clock.advance(REAUTH_S + 1)
    html = admin.get("/settings/providers").text
    assert "Confirm your password to change AI providers" in html and "data-edit-until" not in html
    assert 'name="service.text"' not in html and "data-job-edit" not in html
    # a save after the window: refused, but the card comes back with what was typed and the confirm button
    r = admin.post("/settings/providers/text", data=data, headers=origin)
    assert r.status_code == 403 and path.read_bytes() == before and not ce.backups(path)
    assert form_of(r.text)["text.timeout_s"] == "900" and "data-job-edit" in r.text
    assert 'href="/account/confirm?next=/settings/providers"' in r.text and "press Save again" in r.text
    assert 'action="/settings/providers/tts"' not in r.text  # only that card
    fill = {**data, "service.text": "claude_cli", "action": "apply"}
    r = admin.post("/settings/providers/text", data=fill, headers=origin)
    assert r.status_code == 403 and "Confirm your password" in r.text

    r = admin.post("/account/confirm", data={"token": data["token"], "password": PASSWORD}, headers=origin)
    assert r.status_code == 200  # followed back to the settings page
    html = admin.get("/settings/providers").text
    assert "Save Writing" in html and 'name="service.text"' in html
    fill = {**form_of(html), "service.text": "claude_cli", "action": "apply"}
    assert admin.post("/settings/providers/text", data=fill, headers=origin).status_code == 200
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


# --- per-step models, prices fold, worst case (settings redesign PR 7) -------------------------------------------


def test_different_model_per_step_rows(site, config_path):
    client, handlers = site
    from news_digest import model_lists as ml

    html = client.get("/settings/providers").text
    assert "Different model per step" in html and "Every step uses the model above" in html
    for name in pv.STEP_NAMES.values():
        assert f">{name}</label>" in html
    # no list yet: still a select, with "Same as above" and an "Other model id" field
    row = html[html.index('data-step="text.tasks.radio_script"') :][:1500]
    assert '<select class="select" id="p-text-tasks-radio_script-model"' in row and "<datalist" not in html
    assert '<option value="">Same as above</option>' in row and 'name="model_other.text.tasks.radio_script"' in row
    # with the Writing list: a select with "Same as above" first and the list
    target = ml.section_target(handlers.cfg, "text")[0]
    handlers.model_lists._lists[target] = (handlers.model_lists.clock(), ml.ModelList(("a/one", "b/two"), "x", True))
    html = client.get("/settings/providers").text
    row = html[html.index('data-step="text.tasks.radio_script"') :][:1500]
    assert '<option value="">Same as above</option>' in row and '<option value="b/two" data-listed>' in row
    assert save(client, text__tasks__radio_script__model="b/two").status_code == 303
    assert load_config_file(config_path).text_for("radio_script").model == "b/two"
    html = client.get("/settings/providers").text
    assert "1 set: Write the radio script" in html
    # "Other model id" of a row wins over its select
    assert save(client, model_other__text__tasks__rank="c/three").status_code == 303
    assert load_config_file(config_path).text_for("rank").model == "c/three"


def test_a_step_with_its_own_provider_says_so(site):
    client, _ = site
    assert save(client, text__tasks__rank__method="claude_cli", text__tasks__rank__model="opus").status_code == 303
    html = client.get("/settings/providers").text
    row = html[html.index('data-step="text.tasks.rank"') :][:2500]
    assert "Uses its own provider or server (below)." in row and 'data-fetch-models="text.tasks.rank"' in row
    assert "Advanced: use another provider for a step" in html


def test_one_prices_fold_per_card_with_its_summary(site, config_path):
    client, _ = site
    html = client.get("/settings/providers").text
    # Writing, Voice (voice and backup voice), Finding sources, Web search
    assert html.count("Prices for cost estimates") == 4
    voice = html[html.index('data-prices="tts"') :][:6000]
    assert "Prices checked 28 Nov 2026" in voice  # [tts.prices] of the config
    assert 'data-price-block="tts.prices"' in voice and 'data-price-block="tts.fallback.prices"' in voice
    writing = html[html.index('data-prices="text"') :][:600]
    assert "No prices: costs show as unknown" in writing


def test_the_worst_case_is_money_with_prices(site, config_path):
    client, _ = site
    r = save(client, text__prices__checked="2026-12-01", text__prices__input="0.5", text__prices__output="3")
    assert r.status_code == 303
    html = client.get("/settings/providers").text
    # search off, so no extract step: rank x 2 attempts x (100,000 in x $0.50 + 8,000 out x $3) / 1M = $0.148; with
    # the provider retries 4 calls
    line = "about $0.15 (2 calls, 216,000 tokens); up to $0.30 (4 calls) if the provider fails and the retries run"
    assert f"Worst case per run <b>{line}</b>" in html
    assert f"Worst case per run: {line}." in html


RETRIES = "; up to 4 calls if the provider fails and the retries run"


def test_worst_case_prices_belong_to_their_model(config_path):
    from news_digest.web.settings import worst_case

    cfg = load_config_file(config_path)
    # rank only (extract is off by default with search off), two attempts
    assert worst_case(cfg) == f"2 calls, 216,000 tokens (set prices to see the cost){RETRIES}"
    from dataclasses import replace

    from news_digest.config import TextPrices

    prices = TextPrices(dt.date(2026, 12, 1), 1.0, 1.0, cfg.text.model)
    priced = replace(cfg, text=replace(cfg.text, prices=prices), text_tasks={})
    assert worst_case(priced) == (
        "about $0.22 (2 calls, 216,000 tokens); up to $0.43 (4 calls) if the provider fails and the retries run"
    )
    other = replace(priced, text=replace(priced.text, prices=replace(prices, model="another/model")))
    assert worst_case(other).endswith(f"(set prices to see the cost){RETRIES}")  # prices of another model count as none
    # a step with its own model: the form has no prices for it, the hint names its table in the config file
    own = replace(priced, text_tasks={"rank": replace(priced.text, model="own/model")})
    assert worst_case(own) == (
        f"2 calls, 216,000 tokens (set [text.tasks.rank.prices] in the config file to see the cost){RETRIES}"
    )
    # web search adds the search_plan step, and extract on adds its step
    search = replace(priced, search=replace(priced.search, backend="exa", news_searches=4))
    assert worst_case(search).startswith("about $0.43 (4 calls, 432,000 tokens)")
    extract = replace(search, digest=replace(search.digest, extract_facts=True))
    assert worst_case(extract).startswith("about $0.65 (6 calls, 648,000 tokens)")
    # a budget with no news search left makes no search_plan call
    no_news = replace(extract, search=replace(extract.search, max_searches=0))
    assert worst_case(no_news).startswith("about $0.43 (4 calls, 432,000 tokens)")


# --- reasoning ----------------------------------------------------------------------------------------------


def _select(html: str, name: str) -> str:
    start = html.index(f'name="{name}"')
    return html[start : html.index("</select>", start)]


def test_reasoning_is_a_select_in_advanced_and_in_each_step(site):
    client, _ = site
    html = client.get("/settings/providers").text
    writing = _select(html, "text.reasoning")
    assert '<option value="">Default</option>' in writing
    assert '<option value="none">None (no reasoning, where the model allows it)</option>' in writing
    assert '<option value="low">Low</option>' in writing and '<option value="high">High</option>' in writing
    assert (
        writing.index('value="none"')
        < writing.index('<option value="minimal">Minimal</option>')
        < writing.index('value="low"')
    )
    assert "Gemini 3 and some OpenAI models refuse None, so pick Minimal or Low there." in html
    field = html[html.rindex('<div class="field', 0, html.index('name="text.reasoning"')) :]
    assert field.startswith(
        '<div class="field" data-show-for="anthropic anthropic_compat gemini openai_compat openrouter">'
    )
    assert "Anthropic takes Low, Medium or High (the app sends only its effort)." in html
    assert "Same as Writing</option>" in _select(html, "text.tasks.rank.reasoning")
    assert 'name="source_finder.reasoning"' not in html  # the finder has no reasoning line


def test_reasoning_save_round_trip(site, config_path):
    client, handlers = site
    r = save(client, text__reasoning="low")
    assert r.status_code == 303
    assert tomllib.loads(config_path.read_text())["text"]["reasoning"] == "low"
    assert handlers.cfg.text.reasoning == "low" and handlers.cfg.text_for("rank").reasoning == "low"
    html = client.get("/settings/providers").text
    assert '<option value="low" selected>Low</option>' in _select(html, "text.reasoning")
    assert "Same as Writing (Low)</option>" in _select(html, "text.tasks.rank.reasoning")
    r = save(client, text__tasks__rank__reasoning="none")
    assert r.status_code == 303
    data = tomllib.loads(config_path.read_text())
    assert data["text"]["reasoning"] == "low" and data["text"]["tasks"]["rank"] == {"reasoning": "none"}
    assert handlers.cfg.text_for("rank").reasoning == "none"
    html = client.get("/settings/providers").text
    assert '<option value="none" selected>None (no reasoning' in _select(html, "text.tasks.rank.reasoning")
    # emptied: the line goes, and the request is as before
    assert save(client, text__reasoning="", text__tasks__rank__reasoning="").status_code == 303
    data = tomllib.loads(config_path.read_text())
    assert "reasoning" not in data["text"] and "rank" not in data["text"].get("tasks", {})
    assert "reasoning =" not in config_path.read_text()
    assert handlers.cfg.text.reasoning is None


def test_reasoning_is_refused_for_a_step_on_a_cli(site, config_path):
    client, _ = site
    before = config_path.read_bytes()
    r = save(client, text__tasks__rank__method="claude_cli", text__tasks__rank__reasoning="low")
    assert r.status_code == 400 and config_path.read_bytes() == before
    assert "claude_cli has no reasoning setting in this app" in unescape(r.text)


def test_a_provider_without_reasoning_empties_the_field():
    old = {"text.method": "openai_compat", "text.base_url": "https://openrouter.ai/api/v1", "text.model": "m"}
    values = {**old, "text.reasoning": "low", "text.model": "x"}
    assert pv.apply_provider(values, "text", "gemini", old).values["text.reasoning"] == "low"
    assert pv.apply_provider(values, "text", "anthropic", old, check=False).values["text.reasoning"] == "low"
    for provider in ("9router", "claude_cli"):
        assert pv.apply_provider(values, "text", provider, old, check=False).values["text.reasoning"] == "", provider


def test_the_anthropic_preset_writes_32000_output_tokens_and_keeps_a_written_value():
    """Switching to Anthropic sets 32000 unless the user wrote a value; leaving it drops the preset again."""
    old = {"text.method": "openai_compat", "text.base_url": "https://openrouter.ai/api/v1", "text.model": "m"}
    out = pv.apply_provider({**old, "text.model": "x"}, "text", "anthropic", old, check=False).values
    assert out["text.max_output_tokens"] == "32000"
    written = {**old, "text.max_output_tokens": "12000"}
    out = pv.apply_provider({**written, "text.model": "x"}, "text", "anthropic", written, check=False).values
    assert out["text.max_output_tokens"] == "12000"
    typed = {**old, "text.max_output_tokens": "20000", "text.model": "x"}
    assert pv.apply_provider(typed, "text", "anthropic", old, check=False).values["text.max_output_tokens"] == "20000"
    anthropic = {
        "text.method": "anthropic_compat",
        "text.base_url": "https://api.anthropic.com",
        "text.model": "m",
        "text.max_output_tokens": "32000",
    }
    out = pv.apply_provider({**anthropic, "text.model": "x"}, "text", "openrouter", anthropic, check=False).values
    assert out["text.max_output_tokens"] == ""


EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "config.example.toml"


def test_an_install_from_the_example_gets_32000_when_it_picks_anthropic():
    """`news-digest init` copies the example: its [text] must not write an output limit, so the preset applies."""
    old = pv.file_values(ce.read_document(EXAMPLE)[1])
    assert old["text.max_output_tokens"] == "" and old["text.tasks.radio_script.max_output_tokens"] == "32000"
    out = pv.apply_provider({**old, "text.model": "x"}, "text", "anthropic", old, check=False).values
    assert out["text.max_output_tokens"] == "32000"


def test_the_output_limit_hint_is_the_limit_an_empty_field_gets(tmp_path):
    def hints(body: str) -> dict[str, str]:
        path = tmp_path / "config.toml"
        path.write_text(body, encoding="utf-8")
        return pv.placeholders(load_config_file(path))

    anthropic = '[text]\nmethod = "anthropic_compat"\nbase_url = "https://api.anthropic.com"\nmodel = "m"\n'
    openrouter = '[text]\nmethod = "openai_compat"\nbase_url = "https://openrouter.ai/api/v1"\nmodel = "m"\n'
    step = '[text.tasks.rank]\nmethod = "openai_compat"\nbase_url = "https://openrouter.ai/api/v1"\nmodel = "m"\n'
    h = hints(anthropic + step)
    assert h["text.max_output_tokens"] == "32000" and h["text.tasks.rank.max_output_tokens"] == "8000"
    assert h["text.tasks.radio_script.max_output_tokens"] == "32000"
    h = hints(openrouter + "max_output_tokens = 12000\n")
    assert h["text.max_output_tokens"] == "8000" and h["text.tasks.rank.max_output_tokens"] == "12000"
    finder = '[source_finder]\nmethod = "anthropic_compat"\nbase_url = "https://api.anthropic.com"\nmodel = "m"\n'
    assert hints(openrouter + finder)["source_finder.max_output_tokens"] == "32000"
