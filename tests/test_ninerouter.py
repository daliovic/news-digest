"""9router support: the model list marks combos, and doctor warns when a 9router block does not use structured
"none" (docs/9router.md). Fakes only, no network."""

import json

from news_digest import model_lists as ml
from news_digest.config import TextConfig
from news_digest.doctor import WARN, run_doctor
from news_digest.model_lists import ModelList
from news_digest.textgen.http_api import HttpResponse
from tests.test_doctor import Calls, by_name, key_file, probes, write_config
from tests.textgen_http import FAKE_KEY, FakeTransport

# The shape of 9router v0.5.40's GET /v1/models (docs: research 9router test): a provider prefix, and combos with
# owned_by "combo".
MODELS = {
    "object": "list",
    "data": [
        {"id": "gemini/gemini-x-flash", "object": "model", "owned_by": "gemini", "capabilities": {}},
        {"id": "news-digest-digest", "object": "model", "owned_by": "combo"},
    ],
}


def text_body(base_url: str, structured: str, key: str) -> str:
    return (
        f'[text]\nmethod = "openai_compat"\nbase_url = "{base_url}"\nmodel = "news-digest-digest"\n'
        f'models = ["news-digest-digest"]\nstructured = "{structured}"\napi_key_file = "{key}"\n'
    )


def test_model_list_marks_combos():
    cfg = TextConfig(method="openai_compat", base_url="https://router.example.test/v1", api_key_env="K")
    transport = FakeTransport([HttpResponse(200, json.dumps(MODELS).encode(), {})])
    result = ml.fetch(ml.text_target(cfg, "text"), transport, {"K": FAKE_KEY})
    assert result.ids == ("gemini/gemini-x-flash", "news-digest-digest")
    assert result.combos == ("news-digest-digest",)


def test_doctor_warns_for_9router_port_without_structured_none(tmp_path):
    body = text_body("http://localhost:20128/v1", "json_schema", key_file(tmp_path, "9r"))
    checks = run_doctor(str(write_config(tmp_path, body)), probes(Calls()))
    [check] = by_name(checks, "text structured")
    assert check.status == WARN
    assert "looks like 9router (port 20128)" in check.detail
    assert 'structured = "none"' in check.detail


def test_doctor_warns_for_a_remote_9router_found_by_its_combos(tmp_path):
    body = text_body("https://router.example.test/v1", "json_object", key_file(tmp_path, "9r"))
    combos = ModelList(("news-digest-digest",), "router.example.test", listed=True, combos=("news-digest-digest",))
    checks = run_doctor(str(write_config(tmp_path, body)), probes(Calls(), model_list=lambda target: combos))
    [check] = by_name(checks, "text structured")
    assert check.status == WARN and "its model list has combos (news-digest-digest)" in check.detail


def test_doctor_is_quiet_with_structured_none_or_another_server(tmp_path):
    body = text_body("http://localhost:20128/v1", "none", key_file(tmp_path, "9r"))
    checks = run_doctor(str(write_config(tmp_path, body)), probes(Calls()))
    assert not [c for c in checks if c.name.endswith("structured")]
    other = tmp_path / "other"
    other.mkdir()
    body = text_body("https://api.example.test/v1", "json_schema", key_file(other, "k"))
    checks = run_doctor(str(write_config(other, body)), probes(Calls()))
    assert not [c for c in checks if c.name.endswith("structured")]
