"""The first-run setup page (A2): the redirect rule, the example copy, the provider and key, the model from the
provider's list, the profile, and the same write rules as Settings > AI providers. No network: fake transports."""

import json
import logging
import re
from html import unescape
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from news_digest import init, keystore
from news_digest import model_lists as ml
from news_digest.config import ENV_IN_CONTAINER, load_config_file
from news_digest.resources import examples_dir
from news_digest.textgen.http_api import HttpResponse
from news_digest.web import app as web_app
from news_digest.web import setup as su
from news_digest.web.security import TailscaleInfo
from tests.test_model_lists import RECORDED as LIST_FIXTURES
from tests.textgen_http import RECORDED as TEXT_FIXTURES
from tests.textgen_http import FakeTransport

BASE = "http://127.0.0.1:18795"
FORM = {"Origin": BASE}
KEY = "sk-or-v1-setup-page-DO-NOT-LEAK-3c9d"
NEW_ROUTES = ("/setup/example", "/setup/profile", "/setup/provider", "/setup/check", "/setup/model")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # the preset key files (~/.config/...) do not exist
    names = (keystore.ENV_MASTER_KEY, keystore.ENV_MASTER_KEY_FILE, keystore.ENV_MASTER_KEY_DIR, ENV_IN_CONTAINER)
    for var in (*names, "OPENROUTER_API_KEY"):
        monkeypatch.delenv(var, raising=False)


def example_config(tmp_path: Path, server: str = "port = 18795") -> Path:
    """The example config of `init` (OpenRouter, no model yet), with a data folder in tmp_path."""
    text = (examples_dir() / "config.example.toml").read_text()
    text = text.replace('data_dir = "~/.local/share/news-digest"', f'data_dir = "{tmp_path / "data"}"')
    start, end = text.index("[server]\n"), text.index("[digest]")
    text = text[:start] + f"[server]\n{server}\n\n" + text[end:]
    path = tmp_path / "conf" / "config.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    path.chmod(0o600)
    return path


def site(path: Path, *, claude: bool = False, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(su.shutil, "which", lambda name: "/usr/bin/claude" if claude else None)
    cfg = load_config_file(path)
    [(_, app)] = web_app.listener_apps(cfg, "tok")
    return TestClient(app, base_url=BASE), app.app.state.handlers


def recorded(folder: Path, name: str, key: str = KEY) -> HttpResponse:
    rec = json.loads((folder / name).read_text(encoding="utf-8"))
    return HttpResponse(rec["status"], json.dumps(rec["body"]).replace("{{key}}", key).encode(), rec["headers"])


def sha_of(html: str) -> str:
    return re.search(r'name="config_sha" value="([^"]*)"', html)[1]


def provider(client, preset="openrouter", key="", **extra):
    """Post step 2 with the Provider `preset` (a `service.text` choice) and `extra` fields (`text__base_url`)."""
    data = {"token": "tok", "config_sha": sha_of(client.get("/setup").text), "service.text": preset,
            "secret.text": key, **{k.replace("__", "."): v for k, v in extra.items()}}  # fmt: skip
    return client.post("/setup/provider", data=data, headers=FORM, follow_redirects=False)


# --- the rule: when is the app set up -------------------------------------------------------------------------


def test_home_sends_a_new_install_to_setup_and_a_ready_one_home(tmp_path, monkeypatch):
    path = example_config(tmp_path)
    client, _ = site(path, monkeypatch=monkeypatch)
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/setup"  # no profile, no sources
    init.copy_examples(tmp_path / "data", "generic", examples_dir())
    assert client.get("/", follow_redirects=False).headers["location"] == "/setup"  # no key file yet
    key = tmp_path / "home" / ".config" / "openrouter" / "api-key"
    key.parent.mkdir(parents=True)
    key.write_text("not-a-real-key\n")
    assert client.get("/", follow_redirects=False).headers["location"] == "/setup"  # no model yet
    path.write_text(path.read_text().replace('# model = "provider/model-id"', 'model = "some/model"', 1))
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 200 and "No digest yet" in r.text and 'href="/setup"' in r.text


def test_home_never_redirects_once_a_digest_exists(tmp_path):
    from tests.web_data import make_config, make_data_dir

    cfg = make_config(make_data_dir(tmp_path / "data"))
    (tmp_path / "data" / "profile.md").unlink()  # not set up, but a digest exists
    [(_, app)] = web_app.listener_apps(cfg, "tok")
    r = TestClient(app, base_url="http://127.0.0.1:8790").get("/", follow_redirects=False)
    assert r.status_code == 200


def test_setup_state_rules(tmp_path, monkeypatch):
    path = example_config(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    cfg = load_config_file(path)
    state = su.setup_state(cfg, {}, lambda name: None)
    assert state.profile and state.sources and state.provider.startswith("No key file at ")
    (data / "profile.md").write_text("  \n")
    (data / "sources.json").write_text("{}")
    key = tmp_path / "home" / ".config" / "openrouter" / "api-key"
    key.parent.mkdir(parents=True)
    key.write_text("not-a-real-key\n")
    state = su.setup_state(cfg, {})
    assert state.profile == "profile.md is empty" and state.sources is None
    assert state.provider == "Pick a model from the provider's list (step 3)"

    cli = path.parent / "cli.toml"
    cli.write_text(f'data_dir = "{data}"\n[text]\nmethod = "claude_cli"\n')
    cli.chmod(0o600)
    cli_cfg = load_config_file(cli)
    assert "claude command is not installed" in su.setup_state(cli_cfg, {}, lambda name: None).provider
    assert su.setup_state(cli_cfg, {}, lambda name: "/usr/bin/claude").provider is None  # a CLI needs no model
    assert "Docker image has no claude" in su.setup_state(cli_cfg, {ENV_IN_CONTAINER: "1"}, lambda n: "/x").provider

    api = path.read_text().replace('# model = "provider/model-id"', 'model = "some/model"', 1)
    api = api.replace('api_key_file = "~/.config/openrouter/api-key"', 'api_key_name = "text"', 1)
    path.write_text(api.replace("[text]\n", '[text]\napi_key_env = "MY_KEY"\n', 1))
    cfg = load_config_file(path)
    assert su.setup_state(cfg, {}).provider == "No API key saved yet"
    assert su.setup_state(cfg, {"MY_KEY": "x"}).provider is None  # the variable wins
    keystore.save_key(data / "keys.json", path.parent / "master.key", "text", "https://other.example:443", KEY, {})
    assert "for another server" in su.setup_state(cfg, {}).provider
    keystore.save_key(data / "keys.json", path.parent / "master.key", "text", "https://openrouter.ai:443", KEY, {})
    assert su.setup_state(cfg, {}).provider is None
    (path.parent / "master.key").write_text(keystore.new_master_line() + "\n")  # another master key
    assert "cannot be used" in su.setup_state(cfg, {}).provider


# --- example copy -----------------------------------------------------------------------------------------------


def test_example_copy_reuses_init_and_keeps_files(tmp_path, monkeypatch):
    client, _ = site(example_config(tmp_path), monkeypatch=monkeypatch)
    html = client.get("/setup").text
    assert "Generic example" in html and "Tunisia example" in html
    assert "This is the example text" in html  # the profile box shows the example before any copy
    r = client.post("/setup/example", data={"token": "tok", "example": "tunisia"}, headers=FORM)
    assert r.status_code == 200 and "Copied profile.md" in r.text and "Copied sources.json" in r.text
    data = tmp_path / "data"
    assert (data / "profile.md").read_bytes() == (examples_dir() / "profile.tunisia.md").read_bytes()
    assert oct((data / "profile.md").stat().st_mode & 0o777) == "0o600"
    (data / "profile.md").write_text("mine")
    r = client.post("/setup/example", data={"token": "tok", "example": "generic"}, headers=FORM)
    assert "Kept profile.md" in r.text and (data / "profile.md").read_text() == "mine"
    assert client.post("/setup/example", data={"token": "tok", "example": "../x"}, headers=FORM).status_code == 400


def test_profile_save_checks_and_writes(tmp_path, monkeypatch):
    client, _ = site(example_config(tmp_path), monkeypatch=monkeypatch)
    r = client.post("/setup/profile", data={"token": "tok", "profile": "  "}, headers=FORM)
    assert r.status_code == 400 and "Not saved" in r.text
    r = client.post(
        "/setup/profile", data={"token": "tok", "profile": "I read news."}, headers=FORM, follow_redirects=False
    )
    assert r.status_code == 303 and (tmp_path / "data" / "profile.md").read_text() == "I read news."


# --- provider, key, test and model ------------------------------------------------------------------------------


def test_provider_with_a_typed_key_is_saved_encrypted_and_never_shown(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    path = example_config(tmp_path)
    client, handlers = site(path, monkeypatch=monkeypatch)
    r = provider(client)
    assert r.status_code == 400 and "Writing: API key: paste the API key of OpenRouter" in unescape(r.text)
    r = provider(client, key=KEY)
    assert r.status_code == 303 and r.headers["location"] == "/setup?saved=provider#model-h"
    text = path.read_text()
    assert 'method = "openai_compat"' in text and 'api_key_name = "text"' in text and KEY not in text
    assert [k.server for k in keystore.list_keys(tmp_path / "data" / "keys.json")] == ["https://openrouter.ai:443"]
    assert (path.parent / "master.key").is_file()  # next to the config, outside the data folder
    page = client.get("/setup").text
    assert "A key is saved for https://openrouter.ai:443" in page and 'value=""' in page
    # setup is not done until step 3 saves a model
    assert not re.search(r"^model =", path.read_text().split("[text]\n")[1].split("\n[")[0], re.MULTILINE)
    assert su.setup_state(handlers.cfg, {}).provider == "Pick a model from the provider's list (step 3)"
    assert "data-run-link" not in page and client.get("/", follow_redirects=False).status_code == 303
    for text in (page, caplog.text, (tmp_path / "data" / "keys.json").read_text()):
        assert KEY not in text


def test_test_lists_models_and_the_model_must_come_from_the_list(tmp_path, monkeypatch):
    from news_digest.web.settings import ProviderChecks

    path = example_config(tmp_path)
    client, handlers = site(path, monkeypatch=monkeypatch)
    provider(client, key=KEY)
    check = FakeTransport(
        [recorded(TEXT_FIXTURES, "openrouter_key.json"), recorded(LIST_FIXTURES, "openrouter_text.json")]
    )
    handlers.checks = ProviderChecks(handlers.cfg, text_transport=check, environ={})
    lists = FakeTransport([recorded(LIST_FIXTURES, "openrouter_text.json")])
    handlers.model_lists = ml.ModelLists(lists, {})
    r = client.post("/setup/check", data={"token": "tok"}, headers=FORM)
    assert r.status_code == 200 and "data-check-result" in r.text
    assert "<option>google/gemini-3.8-flash</option>" in r.text
    assert all(s.headers["Authorization"] == f"Bearer {KEY}" for s in check.sent + lists.sent)
    assert KEY not in r.text
    data = {"token": "tok", "config_sha": sha_of(r.text), "model": "made/up-model"}
    r = client.post("/setup/model", data=data, headers=FORM)
    assert r.status_code == 400 and "not in the provider&#39;s list" in r.text
    data["model"] = "google/gemini-3.8-flash"
    r = client.post("/setup/model", data=data, headers=FORM, follow_redirects=False)
    assert r.status_code == 303
    text = path.read_text()
    assert 'model = "google/gemini-3.8-flash"' in text and 'models = ["google/gemini-3.8-flash"]' in text
    assert len(lists.sent) == 1  # the save used the cached list


def test_a_failed_list_allows_a_typed_model(tmp_path, monkeypatch):
    path = example_config(tmp_path)
    client, handlers = site(path, monkeypatch=monkeypatch)
    provider(client, key=KEY)
    handlers.model_lists = ml.ModelLists(FakeTransport([recorded(LIST_FIXTURES, "openrouter_error_401.json")] * 2), {})
    r = client.post("/setup/check", data={"token": "tok"}, headers=FORM)
    assert "could not be fetched" in r.text and 'name="model" type="text"' in r.text and KEY not in r.text
    data = {"token": "tok", "config_sha": sha_of(r.text), "model": "my/model"}
    assert client.post("/setup/model", data=data, headers=FORM, follow_redirects=False).status_code == 303
    assert 'model = "my/model"' in path.read_text()


def test_a_refused_model_on_step_3_is_labelled(tmp_path, monkeypatch):
    # F26: the model step names the field label, not the config key
    path = example_config(tmp_path)
    client, handlers = site(path, monkeypatch=monkeypatch)
    provider(client, key=KEY)
    handlers.model_lists = ml.ModelLists(FakeTransport([recorded(LIST_FIXTURES, "openrouter_error_401.json")] * 2), {})
    r = client.post("/setup/check", data={"token": "tok"}, headers=FORM)
    data = {"token": "tok", "config_sha": sha_of(r.text), "model": KEY}
    r = client.post("/setup/model", data=data, headers=FORM)
    assert r.status_code == 400 and KEY not in r.text
    assert "Writing: Model: key values are not allowed in config" in unescape(r.text)
    assert "text.model:" not in r.text


def test_the_provider_step_shows_every_error_in_one_round(tmp_path, monkeypatch):
    # a bad server URL does not hide the check of the typed key
    path = example_config(tmp_path)
    client, _ = site(path, monkeypatch=monkeypatch)
    before = path.read_bytes()
    r = provider(client, "openai_compat", key="two words", text__base_url="ftp://x.example.test")
    assert r.status_code == 400 and path.read_bytes() == before
    html = unescape(r.text)
    assert "Writing: Server URL: must be an http(s) URL" in html and "Writing: API key: " in html
    assert "two words" not in html


def test_key_file_path_is_the_advanced_path_and_replaces_a_saved_key(tmp_path, monkeypatch):
    path = example_config(tmp_path)
    client, _ = site(path, monkeypatch=monkeypatch)
    provider(client, key=KEY)
    r = provider(client, text__api_key_file="/run/secrets/openrouter-api-key")
    assert r.status_code == 303
    text = path.read_text()
    assert 'api_key_file = "/run/secrets/openrouter-api-key"' in text and "api_key_name" not in text
    assert keystore.list_keys(tmp_path / "data" / "keys.json") == []


def test_a_local_server_needs_no_key(tmp_path, monkeypatch):
    path = example_config(tmp_path)
    client, _ = site(path, monkeypatch=monkeypatch)
    r = provider(client, preset="openai_compat", text__base_url="http://localhost:11434/v1")
    assert r.status_code == 303 and 'base_url = "http://localhost:11434/v1"' in path.read_text()


def test_step_2_is_the_provider_block_of_settings(tmp_path, monkeypatch):
    """The same macro and field names as Settings > AI providers, with only the provider, its server and its key."""
    path = example_config(tmp_path)
    client, _ = site(path, monkeypatch=monkeypatch)
    html = client.get("/setup").text
    step = html[html.index("data-setup-provider") : html.index('id="model-h"')]
    assert 'name="service.text"' in step and 'name="secret.text"' in step and 'name="text.api_key_file"' in step
    assert '<option value="openrouter" selected>OpenRouter</option>' in step
    assert 'name="text.model"' not in step and 'name="text.timeout_s"' not in step  # the model is step 3
    assert 'name="action" value="apply"' in step


def test_apply_on_the_setup_page_shows_the_fields_and_writes_nothing(tmp_path, monkeypatch):
    path = example_config(tmp_path)
    client, _ = site(path, monkeypatch=monkeypatch)
    before = path.read_bytes()
    r = provider(client, preset="openai_compat", action="apply")
    assert r.status_code == 200 and path.read_bytes() == before
    step = r.text[r.text.index("data-setup-provider") : r.text.index('id="model-h"')]
    assert '<option value="openai_compat" selected>' in step
    assert re.search(r'data-show-for="9router anthropic_compat openai_compat">\s*<label for="p-text-base_url">', step)
    assert "Not saved" not in step  # Apply is not a save: no errors yet


def test_claude_code_needs_no_key_on_the_setup_page(tmp_path, monkeypatch):
    path = example_config(tmp_path)
    client, _ = site(path, monkeypatch=monkeypatch, claude=True)
    r = provider(client, preset="claude_cli")
    assert r.status_code == 303
    text = path.read_text().split("[text]\n")[1].split("\n[")[0]
    keys = [line.split("=")[0].strip() for line in text.splitlines() if "=" in line and not line.startswith("#")]
    assert 'method = "claude_cli"' in text and "base_url" not in keys and "api_key_file" not in keys


# --- write rules ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("route", NEW_ROUTES)
def test_every_setup_write_needs_the_token_and_origin(tmp_path, monkeypatch, route):
    client, _ = site(example_config(tmp_path), monkeypatch=monkeypatch)
    before = sorted(p.name for p in (tmp_path / "conf").iterdir())
    assert client.post(route, data={"token": "bad"}, headers=FORM).status_code == 403
    assert client.post(route, data={"token": "tok"}).status_code == 403  # no Origin
    assert sorted(p.name for p in (tmp_path / "conf").iterdir()) == before
    assert not (tmp_path / "data" / "profile.md").exists()


def test_the_tailscale_listener_cannot_set_the_provider(tmp_path, monkeypatch):
    path = example_config(
        tmp_path, 'port = 18795\nlocal_port = 18796\nremote_access = "tailscale"\nallowed_logins = ["me@example.com"]'
    )
    monkeypatch.setattr(su.shutil, "which", lambda name: None)
    cfg = load_config_file(path)
    apps = {lis.name: app for lis, app in web_app.listener_apps(cfg, "tok", TailscaleInfo())}
    main = TestClient(apps["main"], base_url=BASE, headers={"Tailscale-User-Login": "me@example.com"})
    html = main.get("/setup").text
    assert "Read only through Tailscale" in html and "Save provider" not in html
    data = {"token": "tok", "config_sha": sha_of(html), "service.text": "openrouter", "secret.text": KEY}
    before = path.read_bytes()
    assert main.post("/setup/provider", data=data, headers=FORM).status_code == 403
    assert main.post("/setup/model", data={**data, "model": "x"}, headers=FORM).status_code == 403
    assert path.read_bytes() == before and not (tmp_path / "data" / "keys.json").exists()


def test_login_mode_provider_needs_an_admin_with_a_fresh_password(tmp_path, monkeypatch):
    from news_digest.accounts import REAUTH_S, Accounts
    from news_digest.web.auth import Gate, RateLimiter
    from tests.auth_helpers import PASSWORD, Clock, cheap_hasher

    path = example_config(tmp_path, 'port = 18795\nremote_access = "login"\nhosts = ["news.example.com"]')
    monkeypatch.setattr(su.shutil, "which", lambda name: None)
    cfg = load_config_file(path)
    clock = Clock()
    accounts = Accounts(cfg.data_dir / "accounts.db", clock=clock, hasher=cheap_hasher())
    accounts.add_user("admin@example.com", PASSWORD, "admin")
    accounts.add_user("user@example.com", PASSWORD, "user")
    [(_, app)] = web_app.listener_apps(cfg, "tok", gate=Gate(accounts, limiter=RateLimiter(clock=clock)))
    origin = {"Origin": "https://news.example.com"}

    anonymous = TestClient(app, base_url="https://news.example.com")
    assert anonymous.get("/setup", follow_redirects=False).headers["location"].startswith("/login")
    assert anonymous.post("/setup/example", data={"example": "generic"}, headers=origin).status_code == 401

    def logged_in(email):
        c = TestClient(app, base_url="https://news.example.com")
        c.post("/login", data={"email": email, "password": PASSWORD}, headers=origin, follow_redirects=False)
        return c

    def form(c):
        html = c.get("/setup").text
        token = re.search(r'name="token" value="([^"]+)"', html)[1]
        return html, {"token": token, "config_sha": sha_of(html), "service.text": "openrouter", "secret.text": KEY}

    user = logged_in("user@example.com")
    html, data = form(user)
    assert "only an admin can set the provider" in html
    assert user.post("/setup/provider", data=data, headers=origin).status_code == 403
    admin = logged_in("admin@example.com")
    clock.advance(REAUTH_S + 1)
    html, data = form(admin)
    assert "confirm your password" in html
    r = admin.post("/setup/provider", data=data, headers=origin)
    assert r.status_code == 403 and KEY not in r.text and not (cfg.data_dir / "keys.json").exists()
    admin.post("/account/confirm", data={"token": data["token"], "password": PASSWORD}, headers=origin)
    _, data = form(admin)
    r = admin.post("/setup/provider", data=data, headers=origin, follow_redirects=False)
    assert r.status_code == 303 and 'api_key_name = "text"' in path.read_text()


def test_docker_layout_with_init_docker(tmp_path, monkeypatch):
    """`init --docker`: config and data in one folder, like /data in the image, and the master key in its own
    folder (`NEWS_DIGEST_MASTER_KEY_DIR`, /keys in the image)."""
    monkeypatch.setenv(ENV_IN_CONTAINER, "1")
    monkeypatch.setenv(keystore.ENV_MASTER_KEY_DIR, str(tmp_path / "keys"))
    monkeypatch.setenv("TZ", "UTC")
    data = tmp_path / "data"
    report = init.init_files(data / "config.toml", "generic", examples_dir(), timezone="UTC", docker=True)
    cfg = report.config
    assert cfg.data_dir == data and (data / "profile.md").is_file()
    state = su.setup_state(cfg)
    assert state.profile is None and state.provider.startswith("No key file at ")
    text = (data / "config.toml").read_text().replace("hosts = []", 'hosts = ["news.example.com"]')
    (data / "config.toml").write_text(text)
    from news_digest.accounts import Accounts
    from news_digest.web.auth import Gate
    from tests.auth_helpers import PASSWORD, cheap_hasher

    cfg = load_config_file(data / "config.toml")
    accounts = Accounts(data / "accounts.db", hasher=cheap_hasher())
    accounts.add_user("admin@example.com", PASSWORD, "admin")
    [(_, app)] = web_app.listener_apps(cfg, "tok", gate=Gate(accounts))
    c = TestClient(app, base_url="https://news.example.com")
    origin = {"Origin": "https://news.example.com"}
    c.post("/login", data={"email": "admin@example.com", "password": PASSWORD}, headers=origin)
    assert c.get("/", follow_redirects=False).headers["location"] == "/setup"
    html = c.get("/setup").text
    token = re.search(r'name="token" value="([^"]+)"', html)[1]
    r = c.post("/setup/example", data={"token": token, "example": "tunisia"}, headers=origin)
    assert "Kept profile.md" in r.text  # init already copied the generic example
    data_form = {"token": token, "config_sha": sha_of(html), "service.text": "openrouter", "secret.text": KEY}
    assert c.post("/setup/provider", data=data_form, headers=origin, follow_redirects=False).status_code == 303
    assert (data / "keys.json").is_file() and (tmp_path / "keys" / "master.key").is_file()
    assert not (data / "master.key").exists()  # a backup of the data folder never holds it
    assert c.get("/", follow_redirects=False).headers["location"] == "/setup"  # no model picked yet
    handlers = app.app.state.handlers
    handlers.model_lists = ml.ModelLists(FakeTransport([recorded(LIST_FIXTURES, "openrouter_text.json")]), {})
    sha = sha_of(c.get("/setup").text)
    model = {"token": token, "config_sha": sha, "model": "google/gemini-3.8-flash"}
    assert c.post("/setup/model", data=model, headers=origin, follow_redirects=False).status_code == 303
    assert c.get("/", follow_redirects=False).status_code == 200


def test_home_checks_the_saved_key_without_the_master_key(tmp_path, monkeypatch):
    path = example_config(tmp_path)
    client, handlers = site(path, monkeypatch=monkeypatch)
    init.copy_examples(tmp_path / "data", "generic", examples_dir())
    provider(client, key=KEY)
    handlers.model_lists = ml.ModelLists(FakeTransport([recorded(LIST_FIXTURES, "openrouter_text.json")]), {})
    data = {"token": "tok", "config_sha": sha_of(client.get("/setup").text), "model": "google/gemini-3.8-flash"}
    client.post("/setup/model", data=data, headers=FORM)

    def no_master(*args, **kwargs):
        raise AssertionError("Home read the master key")

    monkeypatch.setattr(keystore, "load_master", no_master)
    assert client.get("/", follow_redirects=False).status_code == 200
    assert su.setup_state(handlers.cfg, decrypt=False).done


def test_same_provider_keeps_the_model_and_a_failed_list_keeps_the_other_models(tmp_path, monkeypatch):
    path = example_config(tmp_path)
    client, handlers = site(path, monkeypatch=monkeypatch)
    provider(client, preset="openai_compat", text__base_url="http://localhost:11434/v1")
    handlers.model_lists = ml.ModelLists(FakeTransport([recorded(LIST_FIXTURES, "openrouter_error_401.json")] * 3), {})
    text = path.read_text().replace("[text]\n", '[text]\nmodel = "a"\nmodels = ["a", " b ", "c"]\n', 1)
    path.write_text(text)
    handlers.apply_config(load_config_file(path))
    data = {"token": "tok", "config_sha": sha_of(client.get("/setup").text), "model": "my/model"}
    assert client.post("/setup/model", data=data, headers=FORM, follow_redirects=False).status_code == 303
    assert 'models = ["my/model", "a", "b", "c"]' in path.read_text()
    r = provider(client, preset="openai_compat", text__base_url="http://localhost:11434/v1")  # same server: model kept
    assert r.status_code == 303 and 'model = "my/model"' in path.read_text()


# --- pages and lists without a [text] model ---------------------------------------------------------------------

FINDER_NO_MODEL = '\n[source_finder]\nmethod = "openai_compat"\nbase_url = "https://openrouter.ai/api/v1"\n'


def test_pages_say_not_set_when_there_is_no_model(tmp_path, monkeypatch):
    path = example_config(tmp_path)  # OpenRouter, no model
    path.write_text(path.read_text() + FINDER_NO_MODEL)
    client, handlers = site(path, monkeypatch=monkeypatch)
    init.copy_examples(tmp_path / "data", "generic", examples_dir())
    assert handlers.cfg.text.model is None and handlers.cfg.source_finder.text.model is None
    pages = {
        "/settings/providers": "Model <b>not set</b>",
        "/setup": "model <b>not set</b>",
        "/settings/sources/find": "model <strong>not set</strong>",
    }
    for url, shown in pages.items():
        html = client.get(url).text
        assert shown in html, url
        assert ">None<" not in html and 'value="None"' not in html, url
    assert client.get("/settings/providers").text.count("Model <b>not set</b>") == 2  # [text] and the finder


def test_model_lists_name_no_model_for_a_block_without_one(tmp_path):
    path = example_config(tmp_path)
    path.write_text(path.read_text() + FINDER_NO_MODEL)
    cfg = load_config_file(path)
    for section in ("text", "text.tasks.radio_script", "source_finder"):
        target, models = ml.section_target(cfg, section)
        assert models == (), section
        assert target.method == "openai_compat"
