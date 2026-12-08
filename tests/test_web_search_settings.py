"""Settings > AI providers > Web search: the [search] card (spec section 11). No network: the Test checks use a fake
transport."""

import tomllib

import pytest

from news_digest import keystore
from news_digest.config import load_config_file
from news_digest.textgen.http_api import HttpResponse
from tests.test_web_providers import CONFIG, FORM, form_of, make_site, page_form, save
from tests.textgen_http import FAKE_KEY

EXA_KEY = "exa-key-for-tests-DO-NOT-LEAK-55aa"
WRITE = {**FORM, "X-ND-Token": "tok"}


@pytest.fixture
def config_path(tmp_path):
    key = tmp_path / "keys" / "api-key"
    key.parent.mkdir()
    key.write_text(FAKE_KEY + "\n")
    key.chmod(0o600)
    path = tmp_path / "conf" / "config.toml"
    path.parent.mkdir()
    path.write_text(CONFIG.format(data_dir=tmp_path / "data", key_file=key))
    path.chmod(0o600)
    return path


@pytest.fixture
def site(config_path):
    return make_site(config_path)


def search_table(config_path) -> dict:
    return tomllib.loads(config_path.read_text()).get("search", {})


def test_the_card_starts_off_and_shows_no_other_field(site):
    client, _ = site
    html = client.get("/settings/providers").text
    assert 'id="job-search"' in html and "Web search" in html
    data = form_of(html, "search")
    assert data["service.search"] == "off"
    # the fields of a backend are in the page but hidden for "off" (no JS: Apply shows them)
    block = html[html.index('data-provider-block-fields="search"') :]
    assert 'data-show-for="anthropic exa openrouter"' in block


def test_saving_exa_with_a_typed_key_saves_it_for_exa_only(site, config_path):
    client, _ = site
    r = save(client, "search", **{"service.search": "exa", "secret.search": EXA_KEY, "search.max_searches": "6"})
    assert r.status_code == 303, r.text
    table = search_table(config_path)
    assert table == {"backend": "exa", "api_key_name": "search", "max_searches": 6}
    assert EXA_KEY not in config_path.read_text()
    store = keystore.store_path(load_config_file(config_path).data_dir)
    assert [(k.name, k.server) for k in keystore.list_keys(store)] == [("search", "https://api.exa.ai:443")]
    html = client.get("/settings/providers").text
    assert EXA_KEY not in html and "Up to <b>6</b> searches per run, at most <b>$0.042</b>" in html


def test_anthropic_needs_a_model_and_a_new_key(site, config_path):
    client, _ = site
    assert save(client, "search", **{"service.search": "exa", "secret.search": EXA_KEY}).status_code == 303
    refused = save(client, "search", **{"service.search": "anthropic"})
    assert refused.status_code == 400 and "choose a model of Anthropic" in refused.text
    r = save(client, "search", **{"service.search": "anthropic", "search.model": "claude-haiku-5-5"})
    assert r.status_code == 303, r.text
    # another server: the Exa key is never sent to Anthropic, it is removed
    assert search_table(config_path) == {"backend": "anthropic", "model": "claude-haiku-5-5"}
    # no [search.prices]: the model tokens are not counted, so there is no upper limit to show
    assert "searches per run, cost unknown" in client.get("/settings/providers").text
    store = keystore.store_path(load_config_file(config_path).data_dir)
    assert keystore.list_keys(store) == []


def test_turning_it_off_clears_the_backend_fields(site, config_path):
    client, _ = site
    save(client, "search", **{"service.search": "exa", "secret.search": EXA_KEY, "search.max_searches": "6"})
    assert save(client, "search", **{"service.search": "off"}).status_code == 303
    assert search_table(config_path) == {"backend": "off"}


def test_the_search_card_never_changes_another_card(site, config_path):
    client, _ = site
    before = tomllib.loads(config_path.read_text())
    data = {**page_form(client, "search"), "service.search": "exa", "secret.search": EXA_KEY, "text.timeout_s": "5"}
    assert client.post("/settings/providers/search", data=data, headers=FORM).status_code in (200, 303)
    after = tomllib.loads(config_path.read_text())
    assert after["text"] == before["text"]


class Transport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.sent = []

    def request(self, method, url, headers, body, timeout_s, cancel, redact):
        self.sent.append((method, url))
        return self.responses.pop(0)


def test_free_test_of_each_backend(config_path, tmp_path):
    client, handlers = make_site(config_path)
    assert client.post("/api/providers/test", json={"kind": "search"}, headers=WRITE).json()["message"] == (
        "Web search is off"
    )
    key = tmp_path / "keys" / "search"
    key.write_text(EXA_KEY + "\n")
    key.chmod(0o600)
    text = config_path.read_text() + f'\n[search]\nbackend = "exa"\napi_key_file = "{key}"\n'
    config_path.write_text(text)
    client, handlers = make_site(config_path)
    result = client.post("/api/providers/test", json={"kind": "search"}, headers=WRITE).json()
    assert result["ok"] and "not checked" in result["message"] and EXA_KEY not in str(result)
    config_path.write_text(text.replace('backend = "exa"', 'backend = "anthropic"\nmodel = "claude-haiku-5-5"'))
    client, handlers = make_site(config_path)
    transport = Transport(HttpResponse(200, b'{"data": [{"id": "claude-haiku-5-5"}]}', {}))
    handlers.checks.text_transport = transport
    result = client.post("/api/providers/test", json={"kind": "search"}, headers=WRITE).json()
    assert result["ok"] and transport.sent == [("GET", "https://api.anthropic.com/v1/models")]
