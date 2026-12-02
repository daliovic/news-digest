"""Test before save (spec section 3, "Test before save"): the "Test these settings" button of a card's form checks
the values in the form, not the file. The same rules as a save; a typed key is used once, in memory, and never
written, logged, sent back or sent to another server."""

import json
import logging

import pytest

from news_digest import config_edit as ce
from news_digest import keystore
from news_digest.config import load_config_file
from news_digest.web import providers as pv
from news_digest.web.settings import ProviderChecks
from tests.test_web_providers import (
    FORM,
    config_path,  # noqa: F401 (fixture)
    key_file,  # noqa: F401 (fixture)
    login_sites,
    make_site,
    page_form,
    save,
    tailscale_sites,
)
from tests.textgen_http import FAKE_KEY, FakeTransport, recorded

TYPED = "sk-or-v1-typed-for-a-test-DO-NOT-LEAK-77cc"


@pytest.fixture(autouse=True)
def no_master_env(monkeypatch):
    monkeypatch.delenv(keystore.ENV_MASTER_KEY, raising=False)
    monkeypatch.delenv(keystore.ENV_MASTER_KEY_FILE, raising=False)


@pytest.fixture
def site(config_path):  # noqa: F811
    client, handlers = make_site(config_path)
    transport = FakeTransport()
    handlers.checks = ProviderChecks(handlers.cfg, text_transport=transport, environ={})
    return client, handlers, transport


def form_test(client, section, headers=FORM, **changes):
    job = pv.job_of(section)
    data = {**page_form(client, job), "section": section}
    for key, value in changes.items():
        data[key.replace("__", ".")] = value
    return client.post(f"/settings/providers/{job}/test", data=data, headers=headers)


def test_every_provider_block_has_a_test_button(site):
    client, _, _ = site
    html = client.get("/settings/providers").text
    for section in pv.PROVIDER_SECTIONS:
        job = pv.job_of(section)
        assert f'data-form-test="{section}" data-test-url="/settings/providers/{job}/test"' in html
    assert "A typed key is used once and not saved" in html


def test_the_test_uses_the_form_values_and_writes_nothing(site, config_path):  # noqa: F811
    client, _, transport = site
    before = config_path.read_bytes()
    transport.responses.append(recorded("openrouter_key.json"))
    # the form says 9router on another host: the test goes there, not to the saved OpenRouter
    r = form_test(client, "text", **{"service.text": "openai_compat", "text.base_url": "https://router.example.test"})
    assert r.status_code == 200, r.text
    assert (transport.sent[0].method, transport.sent[0].url) == ("GET", "https://router.example.test/v1/models")
    assert config_path.read_bytes() == before and not ce.backups(config_path)


def test_a_typed_key_is_used_once_and_never_kept_or_shown(site, config_path, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    client, handlers, transport = site
    transport.responses.append(recorded("openai_error_401.json", key=TYPED))  # the server echoes the key it got
    other = {"service.text": "openai_compat", "text.base_url": "https://llm.example.test/v1"}
    r = form_test(client, "text", **other, **{"secret.text": TYPED})
    body = r.json()
    assert body["ok"] is False and "401" in body["message"]
    assert transport.sent[0].url == "https://llm.example.test/v1/models"  # only to the form's server
    assert transport.sent[0].headers["Authorization"] == f"Bearer {TYPED}"  # only in the request header
    store = keystore.store_path(handlers.cfg.data_dir)
    assert not store.exists() and "api_key_name" not in config_path.read_text()  # never saved
    for text in (r.text, caplog.text, config_path.read_text(), client.get("/settings/providers").text):
        assert TYPED not in text
    # the next test without a typed key uses the saved source again (the key file of the config)
    transport.responses.append(recorded("openrouter_key.json"))
    assert form_test(client, "text").json()["ok"] is True
    assert transport.sent[1].headers["Authorization"] == f"Bearer {FAKE_KEY}"


def test_a_saved_key_goes_only_to_its_own_server(site, config_path):  # noqa: F811
    client, _, transport = site
    assert save(client, **{"secret.text": TYPED}).status_code == 303  # saved for openrouter.ai
    # the form points the block at another server: the saved key is not sent there (no key at all)
    transport.responses += [recorded("openrouter_key.json"), recorded("openrouter_key.json")]
    r = form_test(client, "text", **{"service.text": "openai_compat", "text.base_url": "https://other.example.test"})
    assert r.status_code == 200
    assert all("Authorization" not in s.headers for s in transport.sent)
    assert TYPED not in r.text


def test_the_test_refuses_what_a_save_would_refuse(site, config_path):  # noqa: F811
    client, _, transport = site
    r = form_test(client, "text", **{"service.text": "openai_compat", "text.base_url": "ftp://x.example.test"})
    assert r.json()["ok"] is False and "Not tested. Fix these first" in r.json()["message"]
    assert "Server URL: must be an http(s) URL" in r.json()["message"]
    r = form_test(client, "text", **{"text.timeout_s": "ten"})
    assert "Writing: Timeout: enter a whole number of seconds, like 600" in r.json()["message"]
    r = form_test(client, "text", **{"secret.text": "two words"})
    assert "printable ASCII" in r.json()["message"]
    assert transport.sent == []  # nothing invalid is called


def test_the_test_needs_no_model(site):
    """A provider change needs a model to save, not to test (the test calls no model)."""
    client, _, transport = site
    transport.responses.append(recorded("openrouter_key.json"))
    r = form_test(client, "text", **{"service.text": "openai_compat", "text.base_url": "https://r.example.test"})
    assert "choose a model" not in r.text and transport.sent


def test_the_voice_test_uses_the_form_provider(site):
    client, handlers, _ = site
    sent = []

    class Http:
        def get(self, url, headers, timeout):
            from news_digest.tts.http import HttpResponse

            sent.append((url, dict(headers)))
            return HttpResponse(200, json.dumps({"data": {"limit_remaining": 3}}).encode(), {})

        def post(self, url, headers, body, timeout):
            raise AssertionError("a test never sends a speech request")

    handlers.checks = ProviderChecks(handlers.cfg, tts_http=Http(), environ={})
    r = form_test(client, "tts", **{"service.tts": "openrouter", "secret.tts": TYPED, "tts.model": "m"})
    assert r.json()["ok"] is True and "OpenRouter accepted the key" in r.json()["message"]
    assert [url for url, _ in sent] == ["https://openrouter.ai/api/v1/key"]
    assert sent[0][1]["Authorization"] == f"Bearer {TYPED}"
    assert TYPED not in r.text


def test_no_backup_voice_has_nothing_to_test(site):
    client, _, _ = site
    r = form_test(client, "tts.fallback")
    assert r.json() == {"ok": False, "message": "No backup voice is chosen", "checked_at": r.json()["checked_at"]}


def test_the_section_must_belong_to_the_card(site):
    client, _, _ = site
    data = {**page_form(client, "text"), "section": "tts"}
    assert client.post("/settings/providers/text/test", data=data, headers=FORM).status_code == 400
    data["section"] = "text.prices"
    assert client.post("/settings/providers/text/test", data=data, headers=FORM).status_code == 400


@pytest.mark.parametrize(("headers", "drop_token"), [({}, False), ({"Origin": "http://evil.example"}, False),
                                                     (FORM, True)])  # fmt: skip
def test_the_test_needs_the_token_and_origin(site, headers, drop_token):
    client, _, transport = site
    data = {**page_form(client, "text"), "section": "text", "secret.text": TYPED}
    if drop_token:
        del data["token"]
    r = client.post("/settings/providers/text/test", data=data, headers=headers)
    assert r.status_code == 403 and transport.sent == [] and TYPED not in r.text


def test_the_tailscale_listener_cannot_test(tmp_path, key_file):  # noqa: F811
    _, main, _ = tailscale_sites(tmp_path, key_file)
    html = main.get("/settings/providers").text
    assert "data-form-test" not in html  # read only: no form, no button
    data = {"token": "tok", "section": "text", "secret.text": TYPED}
    r = main.post("/settings/providers/text/test", data=data, headers=FORM)
    assert r.status_code == 403 and TYPED not in r.text


def test_login_mode_test_needs_an_admin_with_a_fresh_password(tmp_path, key_file):  # noqa: F811
    from news_digest.accounts import REAUTH_S

    path, clock, client = login_sites(tmp_path, key_file)
    origin = {"Origin": "https://news.example.com"}
    user = client("user@example.com")
    token = user.get("/settings/providers").text.split('name="nd-token" content="')[1].split('"')[0]
    data = {"token": token, "section": "text", "secret.text": TYPED}
    assert user.post("/settings/providers/text/test", data=data, headers=origin).status_code == 403
    admin = client("admin@example.com")
    form = {**page_form(admin, "text"), "section": "text", "secret.text": TYPED}
    clock.advance(REAUTH_S + 1)
    r = admin.post("/settings/providers/text/test", data=form, headers=origin)
    assert r.status_code == 403 and r.json()["message"].startswith("Confirm your password") and TYPED not in r.text
    assert load_config_file(path).text.api_key_typed is None


def test_a_typed_key_is_never_in_a_repr_or_a_saved_config(site, config_path):  # noqa: F811
    _, handlers, _ = site
    cfg = pv.with_typed_key(handlers.cfg, "text", TYPED)
    assert cfg.text.api_key_typed == TYPED and TYPED not in repr(cfg)
    assert cfg.text == handlers.cfg.text  # not part of equality either
    assert load_config_file(config_path).text.api_key_typed is None  # parse_config never sets it


def test_a_refused_voice_key_names_where_it_came_from(site, key_file, tmp_path):  # noqa: F811
    client, handlers, _ = site

    class Refused:
        def get(self, url, headers, timeout):
            from news_digest.tts.http import HttpResponse

            return HttpResponse(401, json.dumps({"error": {"message": "bad key"}}).encode(), {})

    handlers.checks = ProviderChecks(handlers.cfg, tts_http=Refused(), environ={})
    r = form_test(client, "tts", **{"service.tts": "openrouter", "secret.tts": TYPED, "tts.model": "m"})
    assert "check the key typed in the form" in r.json()["message"] and "api_key_file" not in r.json()["message"]
    other = tmp_path / "keys" / "openrouter"  # a key file typed for the new server (the old one is dropped)
    other.write_text(key_file.read_text())
    other.chmod(0o600)
    r = form_test(client, "tts", **{"service.tts": "openrouter", "tts.model": "m", "tts.api_key_file": str(other)})
    assert "check the key in tts.api_key_file" in r.json()["message"]
