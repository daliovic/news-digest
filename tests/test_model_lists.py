"""Model lists (W13): each provider's free list, the cache, the Settings "Refresh list" button, the warning for a
model that is not listed, and the doctor lines. Recorded answers only (tests/fixtures/model_lists/), no network."""

import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from news_digest import doctor
from news_digest import model_lists as ml
from news_digest.config import TextConfig, TtsConfig, load_config_file
from news_digest.doctor import INFO, OK, WARN
from news_digest.jobs import JobRunner
from news_digest.textgen.claude_cli import _detail
from news_digest.textgen.http_api import HttpResponse
from news_digest.web import app as web_app
from tests.test_doctor import Calls, by_name, key_file, output, probes, write_config
from tests.textgen_http import FAKE_KEY, FakeTransport

RECORDED = Path(__file__).resolve().parent / "fixtures" / "model_lists"
BASE = "http://127.0.0.1:18790"
WRITE = {"Origin": BASE, "X-ND-Token": "tok"}
ENV = {"TEST_API_KEY": FAKE_KEY}
OPENROUTER = "https://openrouter.ai/api/v1"


def recorded(name: str) -> HttpResponse:
    rec = json.loads((RECORDED / name).read_text(encoding="utf-8"))
    return HttpResponse(rec["status"], json.dumps(rec["body"]).replace("{{key}}", FAKE_KEY).encode(), rec["headers"])


def text_target(method="openai_compat", base_url=OPENROUTER, **changes) -> ml.Target:
    cfg = TextConfig(method=method, base_url=base_url, api_key_env="TEST_API_KEY", **changes)
    return ml.text_target(cfg, "text")


def tts_target(provider="gemini", base_url=None) -> ml.Target:
    return ml.tts_target(TtsConfig(provider=provider, base_url=base_url, api_key_env="TEST_API_KEY"), "tts")


def fetch(target, *responses):
    transport = FakeTransport(list(responses))
    return ml.fetch(target, transport, ENV), transport


# --- parsers -----------------------------------------------------------------------------------------------


def test_openrouter_text_list():
    result, transport = fetch(text_target(), recorded("openrouter_text.json"))
    assert result.listed and result.source == "openrouter.ai"
    assert "google/gemini-3.8-flash" in result.ids and "google/gemini-3-flash" not in result.ids
    assert result.ids == tuple(sorted(result.ids))
    [sent] = transport.sent
    assert (sent.method, sent.url, sent.body) == ("GET", f"{OPENROUTER}/models", None)
    assert sent.headers["Authorization"] == f"Bearer {FAKE_KEY}" and FAKE_KEY not in sent.url


def test_openrouter_speech_list_asks_for_speech_models():
    result, transport = fetch(tts_target("openai_compat", OPENROUTER), recorded("openrouter_speech.json"))
    assert transport.sent[0].url == f"{OPENROUTER}/models?output_modalities=speech"
    assert "google/gemini-3.8-flash-tts" in result.ids


def test_other_openai_server_plain_models_and_no_key_header_without_a_key():
    target = ml.text_target(TextConfig(method="openai_compat", base_url="http://127.0.0.1:11434/v1/"), "text")
    result, transport = fetch(target, recorded("openrouter_text.json"))
    assert transport.sent[0].url == "http://127.0.0.1:11434/v1/models"
    assert "Authorization" not in transport.sent[0].headers
    assert result.source == "127.0.0.1"
    _, transport = fetch(tts_target("openai_compat", "https://tts.example.test/v1"), recorded("openrouter_text.json"))
    assert transport.sent[0].url == "https://tts.example.test/v1/models"  # no speech filter off OpenRouter


def test_anthropic_list_follows_pages():
    target = text_target("anthropic_compat", "https://api.anthropic.com")
    result, transport = fetch(target, recorded("anthropic_page1.json"), recorded("anthropic_page2.json"))
    assert result.ids == ("claude-haiku-5-5", "claude-opus-5-5", "claude-sonnet-5-5")
    assert [s.url for s in transport.sent] == [
        "https://api.anthropic.com/v1/models?limit=1000",
        "https://api.anthropic.com/v1/models?limit=1000&after_id=claude-sonnet-5-5",
    ]
    assert transport.sent[0].headers["x-api-key"] == FAKE_KEY and "anthropic-version" in transport.sent[0].headers


def test_anthropic_api_needs_a_key():
    target = ml.text_target(TextConfig(method="anthropic_compat", base_url="https://api.anthropic.com"), "text")
    with pytest.raises(ml.ListError, match="needs a key"):
        fetch(target)


def test_gemini_list_keeps_generate_and_count_models_over_pages():
    result, transport = fetch(tts_target(), recorded("gemini_page1.json"), recorded("gemini_page2.json"))
    # the live and native audio models lack generateContent or countTokens; text models stay (no output field)
    assert result.ids == ("gemini-3.8-flash", "gemini-3.8-flash-lite-tts", "gemini-3.8-flash-tts")
    assert [s.url for s in transport.sent] == [
        f"{ml.GEMINI_BASE_URL}/models?pageSize=1000",
        f"{ml.GEMINI_BASE_URL}/models?pageSize=1000&pageToken=page-2-token",
    ]
    assert transport.sent[0].headers["x-goog-api-key"] == FAKE_KEY
    assert result.source == "generativelanguage.googleapis.com"


def test_paged_list_stops_after_max_pages():
    endless = [recorded("gemini_page1.json") for _ in range(ml.MAX_PAGES)]
    with pytest.raises(ml.ListError, match="more than"):
        fetch(tts_target(), *endless)


def test_tts_needs_its_key():
    target = ml.tts_target(TtsConfig(provider="gemini"), "tts.fallback")
    with pytest.raises(ml.ListError, match=r"tts\.fallback\.api_key_file"):
        ml.fetch(target, FakeTransport([]), {})


@pytest.mark.parametrize(
    ("target", "answer"),
    [
        (text_target(), "openrouter_error_401.json"),
        (tts_target(), "gemini_error_400_key.json"),
    ],
)
def test_errors_never_hold_the_key(target, answer):
    with pytest.raises(ml.ListError) as e:
        fetch(target, recorded(answer))
    assert FAKE_KEY not in str(e.value) and "[key]" in str(e.value)


def test_bad_answers_are_errors():
    bad = HttpResponse(200, b'{"data": "nope"}', {})
    with pytest.raises(ml.ListError, match="no model list"):
        fetch(text_target(), bad)
    with pytest.raises(ml.ListError, match="not JSON"):
        fetch(text_target(), HttpResponse(200, b"<html>", {}))


def test_claude_cli_offers_the_aliases_without_a_call():
    result, transport = fetch(ml.text_target(TextConfig(), "text"))
    assert result.ids == ml.CLAUDE_ALIASES and not result.listed and transport.sent == []
    assert ml.unknown(("claude-made-up",), result) == []  # aliases are choices, not a list: no warning


def test_codex_cli_has_no_list():
    with pytest.raises(ml.ListError, match="no model list for codex_cli"):
        fetch(ml.text_target(TextConfig(method="codex_cli"), "text"))


def test_unknown_names_the_models_not_listed():
    result, _ = fetch(text_target(), recorded("openrouter_text.json"))
    assert ml.unknown(("google/gemini-3.8-flash", "google/gemini-3-flash"), result) == ["google/gemini-3-flash"]


# --- cache -------------------------------------------------------------------------------------------------


def test_cache_keeps_a_list_for_a_while_and_not_a_failure():
    now = [1000.0]
    transport = FakeTransport([recorded("openrouter_error_401.json"), recorded("openrouter_text.json")])
    lists = ml.ModelLists(transport, ENV, clock=lambda: now[0])
    target = text_target()
    assert lists.get(target) is None
    with pytest.raises(ml.ListError):
        lists.fetch(target)
    first = lists.fetch(target)
    assert lists.fetch(target) is first and lists.get(text_target(model="other")) is first  # model is not in the key
    assert len(transport.sent) == 2
    now[0] += ml.CACHE_S + 1
    assert lists.get(target) is None
    assert lists.get(text_target(base_url="https://other.example/v1")) is None


# --- claude_cli: the resolved model from the init event -------------------------------------------------------


def test_init_detail_records_the_resolved_model():
    init = {"type": "system", "subtype": "init", "model": "claude-haiku-5-5", "apiKeySource": "none"}
    event = _detail("digest", init, "haiku")
    assert event["requested_model"] == "haiku" and event["resolved_model"] == "claude-haiku-5-5"
    assert ml.claude_resolved([event, {"type": "detail", "source": "other"}]) == {"haiku": "claude-haiku-5-5"}
    assert "resolved_model" not in _detail("digest", {"type": "system", "subtype": "init"}, "haiku")


# --- Settings ----------------------------------------------------------------------------------------------

CONFIG = """\
data_dir = "{data_dir}"
timezone = "UTC"

[server]
port = 18790

[text]
method = "openai_compat"
base_url = "https://openrouter.ai/api/v1"
model = "google/gemini-3-flash"
models = ["google/gemini-3-flash", "google/gemini-3.8-flash"]
api_key_env = "TEST_API_KEY"

[text.tasks.digest]
method = "claude_cli"
model = "haiku"

[radio]
enabled = false

[tts]
provider = "gemini"
api_key_env = "TEST_API_KEY"
"""


@pytest.fixture
def site(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.format(data_dir=tmp_path / "data"))
    path.chmod(0o600)
    cfg = load_config_file(path)
    runner = JobRunner(cfg)
    [(_, app)] = web_app.listener_apps(cfg, "tok", runner=runner)
    handlers = app.app.state.handlers
    transport = FakeTransport()
    handlers.model_lists = ml.ModelLists(transport, ENV)
    return TestClient(app, base_url=BASE), handlers, transport, runner


def test_page_has_a_fetch_button_and_a_select_per_model_field(site):
    client, _, transport, _ = site
    html = client.get("/settings/providers").text
    for section in ml.SECTIONS:
        # a step that follows the Writing provider uses the Writing list (its own button only with its own provider)
        assert f'data-fetch-models="{section}"' in html or section.startswith("text.tasks.")
        assert f'data-model-select="{section}"' in html
    assert "<datalist" not in html and "data-model-input" not in html
    assert transport.sent == []  # a page view never fetches


def test_without_a_fetched_list_the_model_is_a_select_with_the_saved_value(site):
    """E2E bug of 2026-12-02: after the 10 minute cache the field was a text box with an empty datalist, and
    "Refresh list" could not turn it into a list. Now it is always a select that the refresh fills."""
    from tests.test_web_providers import save

    client, handlers, transport, _ = site
    saved = handlers.cfg.text.model
    html = client.get("/settings/providers").text
    field = html[html.index('<select class="select" id="p-text-model" name="text.model"') :][:600]
    assert 'data-model-list="text"' in field
    assert '<option value="">Choose a model</option>' in field
    assert f'<option value="{saved}" selected>{saved}</option>' in field and "data-listed" not in field
    assert 'name="model_other.text"' in html
    # the steps without their own provider are filled by the Writing list, the others by their own
    for step in ("shortlist", "digest", "radio_script"):
        row = html[html.index(f'data-step="text.tasks.{step}"') :].split("</select>")[0]
        own = f"text.tasks.{step}" if f'data-fetch-models="text.tasks.{step}"' in html else "text"
        assert f'data-model-list="{own}"' in row
    # without JS the form sends the saved model as it is
    assert save(client).status_code == 303
    assert handlers.cfg.text.model == saved and transport.sent == []


def test_a_step_with_its_own_provider_is_filled_by_its_own_list(site):
    from tests.test_web_providers import save

    client, _, _, _ = site
    assert save(client, text__tasks__digest__method="claude_cli", text__tasks__digest__model="opus").status_code == 303
    html = client.get("/settings/providers").text
    row = html[html.index('data-step="text.tasks.digest"') :][:1500]
    assert 'data-model-list="text.tasks.digest"' in row and 'data-fetch-models="text.tasks.digest"' in row


def test_fetch_models_answers_the_list_and_warns_on_the_page(site):
    client, _, transport, _ = site
    transport.responses.append(recorded("openrouter_text.json"))
    r = client.post("/api/providers/models", json={"section": "text"}, headers=WRITE)
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] and data["listed"] and "google/gemini-3.8-flash" in data["models"]
    assert data["unknown"] == ["google/gemini-3-flash"] and data["source"] == "openrouter.ai"
    assert FAKE_KEY not in r.text
    html = client.get("/settings/providers").text
    assert '<option value="google/gemini-3.8-flash" data-listed>' in html
    assert 'data-model-note="text.model"' in html and 'data-model-note="text.models"' in html
    assert "Not in the list of openrouter.ai" in html and "only a warning" in html
    # the second click uses the cache
    assert client.post("/api/providers/models", json={"section": "text"}, headers=WRITE).json()["ok"]
    assert len(transport.sent) == 1


def test_a_fetched_list_makes_the_model_a_select_with_an_other_model_id(site):
    from tests.test_web_providers import save

    client, handlers, transport, _ = site
    transport.responses.append(recorded("openrouter_text.json"))
    client.post("/api/providers/models", json={"section": "text"}, headers=WRITE)
    html = client.get("/settings/providers").text
    assert '<select class="select" id="p-text-model" name="text.model" data-model-select="text"' in html
    assert '<option value="google/gemini-3.8-flash" data-listed>google/gemini-3.8-flash</option>' in html
    assert '<option value="">Choose a model</option>' in html and 'name="model_other.text"' in html
    assert save(client, model_other__text="made/up-model").status_code == 303  # "Other model id" wins
    assert handlers.cfg.text.model == "made/up-model" and handlers.cfg.text.models[0] == "made/up-model"


def test_a_save_with_an_unlisted_model_goes_through_with_a_warning(site):
    from tests.test_web_providers import save

    client, handlers, transport, _ = site
    transport.responses.append(recorded("openrouter_text.json"))
    client.post("/api/providers/models", json={"section": "text"}, headers=WRITE)
    r = save(client, text__model="google/gemini-3.8-flash", text__models="google/gemini-3.8-flash\nmade/up-model")
    assert r.status_code == 303, r.text
    assert handlers.cfg.text.model == "google/gemini-3.8-flash"
    html = client.get(r.headers["location"]).text
    assert 'data-model-note="text.model"' not in html
    assert 'data-model-note="text.models"' in html and "made/up-model" in html


def test_fetch_models_for_claude_cli_shows_aliases_and_the_last_resolved_id(site):
    client, handlers, transport, runner = site
    job = runner._insert("digest", "manual", "2026-11-30-0800", new_run=True)
    path = handlers.runner.events_file(job)
    path.parent.mkdir(parents=True, exist_ok=True)
    init = {"type": "system", "subtype": "init", "model": "claude-haiku-5-5"}
    path.write_text(json.dumps(_detail("digest", init, "haiku")) + "\n")
    data = client.post("/api/providers/models", json={"section": "text.tasks.digest"}, headers=WRITE).json()
    assert data["ok"] and not data["listed"] and data["models"] == list(ml.CLAUDE_ALIASES)
    assert data["resolved"] == {"haiku": "claude-haiku-5-5"} and transport.sent == []


def test_fetch_models_errors(site):
    client, _, transport, _ = site
    r = client.post("/api/providers/models", json={"section": "server"}, headers=WRITE)
    assert r.status_code == 400
    transport.responses.append(recorded("openrouter_text.json"))
    r = client.post("/api/providers/models", json={"section": "text.tasks.shortlist"}, headers=WRITE)
    assert r.json()["ok"] and r.json()["unknown"] == []  # no own table: the [text] provider, no model named
    assert transport.sent[-1].url == f"{OPENROUTER}/models"
    r = client.post("/api/providers/models", json={"section": "tts.fallback"}, headers=WRITE)
    assert r.json() == {"ok": False, "message": "No [tts.fallback] table in the saved config"}
    transport.responses.append(recorded("gemini_error_400_key.json"))
    r = client.post("/api/providers/models", json={"section": "tts"}, headers=WRITE)
    assert r.status_code == 200 and not r.json()["ok"] and FAKE_KEY not in r.text


def test_fetch_models_needs_origin_and_token(site):
    client, _, transport, _ = site
    assert client.post("/api/providers/models", json={"section": "text"}).status_code == 403
    assert client.post("/api/providers/models", json={"section": "text"}, headers={"Origin": BASE}).status_code == 403
    assert transport.sent == []


# --- doctor ------------------------------------------------------------------------------------------------


class FakeLists:
    def __init__(self, answers):
        self.answers = answers  # host -> ModelList or ListError
        self.calls = []

    def __call__(self, target):
        self.calls.append(target)
        answer = self.answers[target.host]
        if isinstance(answer, Exception):
            raise answer
        return answer


def listed(source, *ids):
    return ml.ModelList(tuple(ids), source, listed=True)


def test_doctor_checks_every_model_against_its_list(tmp_path):
    key = key_file(tmp_path, "k")
    body = f"""
[text]
method = "openai_compat"
base_url = "https://openrouter.ai/api/v1"
model = "google/gemini-3.8-flash"
models = ["google/gemini-3.8-flash", "google/gemini-3-flash"]
api_key_file = "{key}"
[text.tasks.digest]
model = "google/gemini-3.8-flash"
[text.tasks.radio_script]
method = "anthropic_compat"
base_url = "https://api.anthropic.com"
model = "claude-sonnet-5-5"
api_key_file = "{key}"
[radio]
enabled = true
[tts]
api_key_file = "{key}"
model = "gemini-3.8-flash-tts"
[tts.fallback]
provider = "openai_compat"
base_url = "https://openrouter.ai/api/v1"
model = "google/gemini-3.8-flash-tts"
api_key_file = "{key}"
"""
    lists = FakeLists(
        {
            "openrouter.ai": listed("openrouter.ai", "google/gemini-3.8-flash", "google/gemini-3.8-flash-tts"),
            "api.anthropic.com": ml.ListError("models: api.anthropic.com: HTTP 500"),
            "generativelanguage.googleapis.com": listed("generativelanguage.googleapis.com", "gemini-3.8-flash-tts"),
        }
    )
    checks = doctor.run_doctor(str(write_config(tmp_path, body)), probes(Calls(), model_list=lists))
    text = by_name(checks, "text model")[0]
    assert text.status == WARN and "google/gemini-3-flash not in the list of openrouter.ai" in text.detail
    assert by_name(checks, "text.tasks.digest model")[0].status == OK
    assert by_name(checks, "text.tasks.radio_script model")[0].status == WARN
    assert "could not fetch" in by_name(checks, "text.tasks.radio_script model")[0].detail
    assert by_name(checks, "tts model")[0].status == OK
    assert by_name(checks, "tts.fallback model")[0].status == OK  # the speech list, not the text one
    assert by_name(checks, "source_finder model")[0].status == OK  # default: claude_cli sonnet, an alias
    assert not doctor.failed([c for c in checks if c.name.endswith(" model")])
    # one call per provider target: the text and digest targets are the same; the TTS fallback is another kind
    assert len(lists.calls) == 4, lists.calls
    assert FAKE_KEY not in output(checks)


def test_doctor_model_lines_for_claude_cli_and_radio_off(tmp_path):
    lists = FakeLists({})
    body = '[text]\nmodel = "claude-made-up-1"\nmodels = ["claude-made-up-1", "haiku"]\n'
    checks = doctor.run_doctor(str(write_config(tmp_path, body)), probes(Calls(), model_list=lists))
    line = by_name(checks, "text model")[0]
    assert line.status == INFO and "claude-made-up-1 is not a Claude Code alias" in line.detail
    assert not [c for c in checks if c.name.startswith("tts")]  # radio off: no TTS model check
    assert lists.calls == []


def test_fetch_models_on_the_tailscale_listener(tmp_path):
    from tests.test_web_providers import tailscale_sites

    _, main, _ = tailscale_sites(tmp_path, key_file(tmp_path, "web"))
    handlers = main.app.app.state.handlers
    transport = FakeTransport([recorded("openrouter_text.json")])
    handlers.model_lists = ml.ModelLists(transport, ENV)
    html = main.get("/settings/providers").text
    assert "data-providers-read-only" in html and 'data-fetch-models="text"' not in html  # read only: no form
    # the list call of the saved settings still answers (it is free and sends the key only to its own server)
    assert main.post("/api/providers/models", json={"section": "text"}).status_code == 403  # no Origin, no token
    r = main.post("/api/providers/models", json={"section": "text"}, headers=WRITE)
    assert r.status_code == 200 and r.json()["ok"] and "google/gemini-3.8-flash" in r.json()["models"]
    assert len(transport.sent) == 1 and FAKE_KEY not in r.text


def test_gemini_tts_list_says_it_mixes_text_models(site):
    client, _, transport, _ = site
    transport.responses += [recorded("gemini_page1.json"), recorded("gemini_page2.json")]
    data = client.post("/api/providers/models", json={"section": "tts"}, headers=WRITE).json()
    assert data["ok"] and data["note"] == ml.GEMINI_TTS_NOTE
    result, _ = fetch(text_target(), recorded("openrouter_text.json"))
    assert result.note == ""


def test_doctor_says_the_gemini_list_mixes_text_models(tmp_path):
    key = key_file(tmp_path, "k")
    body = f'[radio]\nenabled = true\n[tts]\napi_key_file = "{key}"\nmodel = "gemini-3.8-flash"\n'
    gemini = ml.ModelList(("gemini-3.8-flash", "gemini-3.8-flash-tts"), "generativelanguage.googleapis.com",
                          listed=True, note=ml.GEMINI_TTS_NOTE)  # fmt: skip
    checks = doctor.run_doctor(str(write_config(tmp_path, body)), probes(Calls(), model_list=lambda t: gemini))
    line = by_name(checks, "tts model")[0]
    assert line.status == OK
    assert line.detail == (
        "gemini-3.8-flash listed by generativelanguage.googleapis.com "
        "(this list does not tell TTS models from text models)"
    )
