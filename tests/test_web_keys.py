"""The write-only key field of Settings > AI providers: a typed key is saved encrypted (keystore.py) and never comes
back in a page, a message or a log; a block whose server changes loses it; the usual provider write rules apply."""

import json
import logging
import re

import pytest

from news_digest import keystore
from news_digest import model_lists as ml
from tests.test_model_lists import RECORDED
from tests.test_web_providers import (
    FORM,
    config_path,  # noqa: F401 (fixture)
    form_of,
    key_file,  # noqa: F401 (fixture)
    login_sites,
    make_site,
    page_form,
    tailscale_sites,
)
from tests.textgen_http import FakeTransport

TYPED = "sk-or-v1-typed-in-the-page-DO-NOT-LEAK-55aa"
WRITE = {**FORM, "X-ND-Token": "tok"}


@pytest.fixture(autouse=True)
def no_master_env(monkeypatch):
    monkeypatch.delenv(keystore.ENV_MASTER_KEY, raising=False)
    monkeypatch.delenv(keystore.ENV_MASTER_KEY_FILE, raising=False)


@pytest.fixture
def site(config_path):  # noqa: F811
    return make_site(config_path)


def post(client, url="/settings/providers/text", **changes):
    data = page_form(client)
    for key, value in changes.items():
        data[key.replace("__", ".")] = value
    return client.post(url, data=data, headers=FORM, follow_redirects=False)


def recorded(name, key=TYPED):
    from news_digest.textgen.http_api import HttpResponse

    rec = json.loads((RECORDED / name).read_text(encoding="utf-8"))
    return HttpResponse(rec["status"], json.dumps(rec["body"]).replace("{{key}}", key).encode(), rec["headers"])


def store_of(handlers):
    return keystore.store_path(handlers.cfg.data_dir)


def assert_no_key(*texts):
    for text in texts:
        assert TYPED not in text


def test_a_typed_key_is_saved_encrypted_and_never_shown(site, config_path, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    client, handlers = site
    html = client.get("/settings/providers").text
    assert 'name="secret.text"' in html and 'type="password" value=""' in html
    r = post(client, **{"secret.text": TYPED})
    assert r.status_code == 303 and r.headers["location"] == "/settings/providers?saved=providers-keys"
    text = config_path.read_text()
    assert 'api_key_name = "text"' in text and "[text]\n" in text
    assert "api_key_file" not in text.split("[text.tasks")[0].split("[text]")[1]  # the key file was replaced
    assert keystore.list_keys(store_of(handlers))[0].server == "https://openrouter.ai:443"
    page = client.get("/settings/providers?saved=providers-keys").text
    assert "A key is saved for https://openrouter.ai:443" in page and "never shown again" in page
    assert form_of(page)["text.api_key_name"] == "text"
    # the running config uses it at once
    assert handlers.cfg.text.api_key_saved is not None
    from news_digest.textgen.http_api import load_key

    assert load_key(handlers.cfg.text, {}) == TYPED
    for path in (config_path, store_of(handlers)):
        assert_no_key(path.read_text())
    assert_no_key(page, caplog.text)


def test_a_refused_form_drops_the_typed_key(site, config_path):  # noqa: F811
    client, handlers = site
    r = post(client, **{"secret.text": TYPED, "text.timeout_s": "nope"})
    assert r.status_code == 400 and "text.timeout_s" in r.text
    assert_no_key(r.text)
    assert not store_of(handlers).exists() and "api_key_name" not in config_path.read_text()
    r = post(client, **{"secret.text": "two words"})
    assert r.status_code == 400 and "printable ASCII" in r.text


def test_replace_and_remove(site, config_path):  # noqa: F811
    client, handlers = site
    post(client, **{"secret.text": TYPED})
    post(client, **{"secret.text": TYPED + "-new"})
    assert len(keystore.list_keys(store_of(handlers))) == 1
    r = post(client, **{"secret_remove.text": "on"})
    assert r.headers["location"].startswith("/settings/providers?saved=providers-keys-removed")
    assert "api_key_name" not in config_path.read_text() and keystore.list_keys(store_of(handlers)) == []


def test_a_server_change_clears_the_saved_key(site, config_path):  # noqa: F811
    client, handlers = site
    post(client, **{"secret.text": TYPED})
    r = post(client, text__base_url="https://evil.example/v1")
    assert r.status_code == 303 and "providers-keys-removed" in r.headers["location"]
    assert "api_key_name" not in config_path.read_text() and keystore.list_keys(store_of(handlers)) == []
    # the same host on another path keeps it
    post(client, text__base_url="https://openrouter.ai/api/v1", **{"secret.text": TYPED})
    r = post(client, text__base_url="https://openrouter.ai/api/v2")
    assert "providers-keys-removed" not in r.headers["location"] and 'api_key_name = "text"' in config_path.read_text()


def test_a_forged_name_cannot_send_a_key_to_another_server(site, config_path):  # noqa: F811
    """A form that names the [text] entry in another block with another server: the config is saved, but the
    entry is bound to its server, so the key is never read for the other one."""
    client, handlers = site
    post(client, **{"secret.text": TYPED})
    r = post(client, text__tasks__digest__base_url="https://evil.example/v1", text__tasks__digest__api_key_name="text")
    assert r.status_code == 303
    from news_digest.textgen.base import ConfigError
    from news_digest.textgen.http_api import load_key

    with pytest.raises(ConfigError, match=r"is for https://openrouter\.ai:443"):
        load_key(handlers.cfg.text_for("digest"), {})


def test_a_preset_on_another_server_empties_the_saved_key(site):
    client, _ = site
    post(client, **{"secret.text": TYPED})
    data = {**page_form(client), "preset_for": "text", "preset.text": "anthropic"}
    r = client.post("/settings/providers/preset", data=data, headers=FORM)
    assert r.status_code == 200 and form_of(r.text)["text.api_key_name"] == ""
    assert "Paste the key in the API key field" in r.text


def test_the_test_and_model_list_use_the_saved_key_and_redact_it(site, caplog):
    caplog.set_level(logging.DEBUG)
    client, handlers = site
    post(client, **{"secret.text": TYPED})
    transport = FakeTransport([recorded("openrouter_error_401.json"), recorded("openrouter_text.json")])
    handlers.model_lists = ml.ModelLists(transport, {})
    bad = client.post("/api/providers/models", json={"section": "text"}, headers=WRITE)
    good = client.post("/api/providers/models", json={"section": "text"}, headers=WRITE)
    assert bad.json()["ok"] is False and good.json()["ok"] is True
    assert transport.sent[0].headers["Authorization"] == f"Bearer {TYPED}"  # only in the request header
    assert_no_key(bad.text, good.text, caplog.text, client.get("/settings/providers").text)


def test_the_tailscale_listener_refuses_a_key(tmp_path, key_file):  # noqa: F811
    path, main, _local = tailscale_sites(tmp_path, key_file)
    html = main.get("/settings/providers").text
    assert 'name="secret.text"' not in html  # read only: no form
    data = {"token": "tok", "secret.text": TYPED}
    r = main.post("/settings/providers/text", data=data, headers=FORM)
    assert r.status_code == 403 and "api_key_name" not in path.read_text()
    assert not (tmp_path / "data" / "keys.json").exists()


def test_login_mode_needs_an_admin_with_a_fresh_password(tmp_path, key_file):  # noqa: F811
    from news_digest.accounts import REAUTH_S
    from tests.auth_helpers import PASSWORD

    path, clock, client = login_sites(tmp_path, key_file)
    origin = {"Origin": "https://news.example.com"}
    store = tmp_path / "data" / "keys.json"
    user = client("user@example.com")
    token = re.search(r'name="nd-token" content="([^"]+)"', user.get("/settings/providers").text)[1]
    data = {"token": token, "secret.text": TYPED}
    assert user.post("/settings/providers/text", data=data, headers=origin).status_code == 403
    admin = client("admin@example.com")
    data = {**form_of(admin.get("/settings/providers").text), "secret.text": TYPED}
    clock.advance(REAUTH_S + 1)
    r = admin.post("/settings/providers/text", data=data, headers=origin)
    assert r.status_code == 403 and not store.exists()
    assert_no_key(r.text)
    admin.post("/account/confirm", data={"token": data["token"], "password": PASSWORD}, headers=origin)
    data = {**form_of(admin.get("/settings/providers").text), "secret.text": TYPED}
    r = admin.post("/settings/providers/text", data=data, headers=origin, follow_redirects=False)
    assert r.status_code == 303 and 'api_key_name = "text"' in path.read_text()
    assert [k.name for k in keystore.list_keys(store)] == ["text"]
    assert_no_key(
        admin.get("/settings/providers").text, store.read_text(), json.dumps(keystore.list_keys(store), default=str)
    )


def test_a_key_without_a_token_or_origin_is_refused(site):
    client, handlers = site
    data = {**page_form(client), "secret.text": TYPED}
    assert client.post("/settings/providers/text", data=data).status_code == 403  # no Origin
    data.pop("token")
    assert client.post("/settings/providers/text", data=data, headers=FORM).status_code == 403
    assert not store_of(handlers).exists()


# --- review fixes (PR #7) -------------------------------------------------------------------------------------


def test_a_refused_form_shows_the_submitted_key_source_and_a_second_save_keeps_it(site, config_path, key_file):  # noqa: F811
    client, handlers = site
    r = post(client, **{"secret.text": TYPED, "text.timeout_s": "nope"})
    assert r.status_code == 400
    refused = form_of(r.text)
    assert refused["text.api_key_name"] == "" and refused["text.api_key_file"] == str(key_file)
    data = {**refused, "text.timeout_s": "900"}
    r = client.post("/settings/providers/text", data=data, headers=FORM, follow_redirects=False)
    assert r.status_code == 303
    text = config_path.read_text()
    assert "timeout_s = 900" in text and f'api_key_file = "{key_file}"' in text and "api_key_name" not in text
    assert not store_of(handlers).exists()


def test_a_preset_on_another_server_removes_the_orphan_entry(site, config_path):  # noqa: F811
    client, handlers = site
    post(client, **{"secret.text": TYPED})
    data = {**page_form(client), "preset_for": "text", "preset.text": "anthropic"}
    filled = form_of(client.post("/settings/providers/preset", data=data, headers=FORM).text)
    r = client.post("/settings/providers/text", data={**filled, "secret.text": "sk-ant-new-key"}, headers=FORM,
                    follow_redirects=False)  # fmt: skip
    assert r.status_code == 303
    assert [(k.name, k.server) for k in keystore.list_keys(store_of(handlers))] == [
        ("text", "https://api.anthropic.com:443")
    ]
    post(client, **{"secret.text": TYPED})
    data = {**page_form(client), "preset_for": "text", "preset.text": "openrouter"}
    filled = form_of(client.post("/settings/providers/preset", data=data, headers=FORM).text)
    r = client.post("/settings/providers/text", data=filled, headers=FORM, follow_redirects=False)
    assert "providers-keys-removed" in r.headers["location"] and keystore.list_keys(store_of(handlers)) == []


def test_settings_shows_a_key_it_cannot_read_and_a_master_key_in_the_data_folder(site, config_path, monkeypatch):  # noqa: F811
    client, handlers = site
    post(client, **{"secret.text": TYPED})
    master = keystore.default_master_path(config_path)
    master.write_text(keystore.new_master_line() + "\n")
    html = client.get("/settings/providers").text
    assert "data-key-broken" in html and "cannot be used" in html and TYPED not in html
    assert "data-master-note" not in html  # next to the config, not in the data folder
    moved = handlers.cfg.data_dir / "master.key"
    moved.write_text(master.read_text())
    moved.chmod(0o600)
    monkeypatch.setenv(keystore.ENV_MASTER_KEY_FILE, str(moved))
    assert "is in the data folder" in client.get("/settings/providers").text
    moved.chmod(0o644)
    assert "Group or others can read the master key" in client.get("/settings/providers").text
