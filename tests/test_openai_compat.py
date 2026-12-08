"""openai_compat adapter: request body, answer parsing, error mapping and the "Test" check (recorded responses)."""

import json
import threading

import pytest

from news_digest.textgen.base import AdapterRequest, AuthError, ConfigError, ProviderError, Timeout, Usage, WebSearch
from news_digest.textgen.http_api import HttpResponse, json_body
from news_digest.textgen.openai_compat import OpenAICompat, check_connection, model_turns, request_body
from tests.textgen_http import FAKE_KEY, SCHEMA, FakeTransport, adapter_request, prices_for, recorded, text_cfg

ENV = {"TEST_API_KEY": FAKE_KEY}


def call(responses, cfg=None, events=None):
    transport = FakeTransport(list(responses))
    adapter = OpenAICompat(transport, ENV)
    log = events if events is not None else []
    result = adapter.complete(adapter_request(cfg or text_cfg("openai_compat")), log.append, threading.Event())
    return result, transport.sent[0], log


def test_json_schema_body_and_headers():
    result, sent, events = call([recorded("openai_chat_ok.json")])
    assert sent.method == "POST"
    assert sent.url == "https://api.example.test/v1/chat/completions"
    assert sent.headers["Authorization"] == f"Bearer {FAKE_KEY}"
    assert sent.headers["Content-Type"] == "application/json"
    assert sent.timeout_s == 120
    assert sent.json() == {
        "model": "test-model",
        "messages": [{"role": "system", "content": "system prompt"}, {"role": "user", "content": "user input"}],
        "max_tokens": 8000,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "shortlist", "strict": True, "schema": SCHEMA},
        },
    }
    assert json.loads(result.text) == {"for_you": [{"ref": "12", "reason": "Bank fee change for the reader"}]}
    assert result.usage == Usage(1200, 80, None)
    assert [e["type"] for e in events] == ["detail", "detail"]


def test_json_object_and_none_modes():
    _, sent, _ = call([recorded("openai_chat_ok.json")], text_cfg("openai_compat", structured="json_object"))
    assert sent.json()["response_format"] == {"type": "json_object"}
    _, sent, _ = call([recorded("openai_chat_ok.json")], text_cfg("openai_compat", structured="none"))
    assert "response_format" not in sent.json()


@pytest.mark.parametrize("token_param", ["max_tokens", "max_completion_tokens"])
@pytest.mark.parametrize("structured", ["json_schema", "json_object", "none"])
def test_body_never_has_tools_and_always_the_token_limit(structured, token_param):
    cfg = text_cfg("openai_compat", structured=structured, max_output_tokens=1234, token_param=token_param)
    body = request_body(adapter_request(cfg))
    assert body[token_param] == 1234
    other = {"max_tokens", "max_completion_tokens"} - {token_param}
    assert not other & set(body)
    assert set(body) <= {"model", "messages", token_param, "response_format"}
    assert "tools" not in json.dumps(body)


def test_no_key_configured_sends_no_authorization():
    cfg = text_cfg("openai_compat", api_key_env=None, base_url="http://127.0.0.1:11434/v1")
    transport = FakeTransport([recorded("openai_chat_ok.json")])
    OpenAICompat(transport, {}).complete(adapter_request(cfg), lambda e: None, threading.Event())
    assert "Authorization" not in transport.sent[0].headers
    assert transport.sent[0].url == "http://127.0.0.1:11434/v1/chat/completions"


def test_openrouter_cost_is_kept():
    result, _, _ = call([recorded("openai_chat_openrouter_cost.json")])
    assert result.usage == Usage(1500, 90, 0.00042)


def test_text_prices_give_the_cost_when_the_provider_reports_none():
    """openai_chat_ok.json has 1200 input and 80 output tokens and no cost."""
    cfg = text_cfg("openai_compat", prices=prices_for("test-model", 0.30, 2.50))
    result, _, _ = call([recorded("openai_chat_ok.json")], cfg)
    assert result.usage.cost_usd == pytest.approx((1200 * 0.30 + 80 * 2.50) / 1e6)


def test_a_reported_cost_wins_over_text_prices():
    cfg = text_cfg("openai_compat", prices=prices_for("test-model", 100.0, 100.0))
    result, _, _ = call([recorded("openai_chat_openrouter_cost.json")], cfg)
    assert result.usage == Usage(1500, 90, 0.00042)


def test_text_prices_of_another_model_are_not_used():
    cfg = text_cfg("openai_compat", prices=prices_for("other-model", 0.30, 2.50))
    result, _, _ = call([recorded("openai_chat_ok.json")], cfg)
    assert result.usage == Usage(1200, 80, None)


def test_length_stop_gives_a_warning_and_keeps_the_text():
    result, _, events = call([recorded("openai_chat_length.json")])
    assert result.text.startswith('{"for_you"')
    warnings = [e for e in events if e["type"] == "warning"]
    assert len(warnings) == 1 and "max_tokens (8000)" in warnings[0]["message"]
    assert result.cut is True  # generate() does not retry it when it is not valid


def test_normal_stop_is_not_cut():
    result, _, _ = call([recorded("openai_chat_ok.json")])
    assert result.cut is False


def test_cut_answer_fails_at_once_in_generate():
    from news_digest.textgen.base import OutputCut, Task, generate

    task = Task("shortlist", SCHEMA, lambda i: "system prompt", lambda i: "user input", lambda d, i: [])
    transport = FakeTransport([recorded("openai_chat_length.json")])
    with pytest.raises(OutputCut) as info:
        generate(
            task, {}, text_cfg("openai_compat"), [].append, threading.Event(), adapter=OpenAICompat(transport, ENV)
        )
    assert len(transport.sent) == 1
    assert info.value.usage == Usage(1200, 16, None)
    assert "max_output_tokens = 8000" in str(info.value)


def test_empty_answer_at_the_limit_says_to_raise_max_output_tokens():
    cfg = text_cfg("openai_compat", token_param="max_completion_tokens")
    with pytest.raises(ProviderError) as info:
        call([recorded("openai_chat_length_empty.json")], cfg)
    assert str(info.value) == (
        "shortlist: api.example.test: the model used all max_completion_tokens (8000) before writing an answer; "
        "raise max_output_tokens"
    )
    assert info.value.retryable is False
    assert info.value.usage == Usage(1200, 8000)  # the call was billed: the job log shows what it spent


def test_length_warning_names_the_configured_field():
    cfg = text_cfg("openai_compat", token_param="max_completion_tokens")
    _, sent, events = call([recorded("openai_chat_length.json")], cfg)
    assert sent.json()["max_completion_tokens"] == 8000
    assert any("max_completion_tokens (8000)" in e.get("message", "") for e in events)


def test_unknown_token_param_is_a_config_error():
    with pytest.raises(ConfigError, match="token_param"):
        request_body(adapter_request(text_cfg("openai_compat", token_param="tokens")))


def test_refusal_text_is_returned_as_the_answer():
    result, _, _ = call([recorded("openai_chat_refusal.json")])
    assert result.text == "I cannot help with that request."


@pytest.mark.parametrize(
    ("fixture", "error", "retryable", "words"),
    [
        ("openai_error_401.json", AuthError, None, "HTTP 401"),
        ("openai_error_429.json", ProviderError, True, "retry after 20 s"),
        ("openai_error_500.json", ProviderError, True, "HTTP 500"),
        ("gateway_502.html.json", ProviderError, True, "502 Bad Gateway"),
        ("openai_error_400_schema.json", ProviderError, False, "set structured to json_object or none"),
        ("openai_error_404_model.json", ProviderError, False, "gpt-unknown"),
    ],
)
def test_error_mapping(fixture, error, retryable, words):
    with pytest.raises(error) as info:
        call([recorded(fixture)])
    assert words in str(info.value)
    assert str(info.value).startswith("shortlist: api.example.test: ")
    if retryable is not None:
        assert info.value.retryable is retryable


def test_not_json_200_is_a_provider_error():
    from news_digest.textgen.http_api import HttpResponse

    with pytest.raises(ProviderError, match="not JSON"):
        call([HttpResponse(200, b"<html>login page</html>", {})])


def test_missing_choices_is_a_provider_error():
    from news_digest.textgen.http_api import HttpResponse

    with pytest.raises(ProviderError, match="no choices"):
        call([HttpResponse(200, b'{"choices": []}', {})])


def test_transport_errors_pass_through():
    with pytest.raises(Timeout):
        call([Timeout("api.example.test: no answer after 120 s")])


def test_unknown_structured_mode_is_a_config_error():
    with pytest.raises(ConfigError):
        request_body(adapter_request(text_cfg("openai_compat", structured="xml")))


def test_check_openrouter_checks_the_key():
    cfg = text_cfg("openai_compat", base_url="https://openrouter.ai/api/v1")
    transport = FakeTransport([recorded("openrouter_key.json")])
    result = check_connection(cfg, transport, ENV)
    assert transport.sent[0].method == "GET"
    assert transport.sent[0].url == "https://openrouter.ai/api/v1/key"
    assert transport.sent[0].body is None
    assert result.key_checked is True
    assert result.message == "OpenRouter accepted the key (credit left: 7.5 USD)"
    assert "sk-or" not in result.message  # the key label is never shown


def test_check_openrouter_refused_key():
    cfg = text_cfg("openai_compat", base_url="https://openrouter.ai/api/v1")
    with pytest.raises(AuthError):
        check_connection(cfg, FakeTransport([recorded("openrouter_error_401.json")]), ENV)


def test_check_openrouter_without_key_is_a_config_error():
    cfg = text_cfg("openai_compat", base_url="https://openrouter.ai/api/v1", api_key_env=None)
    with pytest.raises(ConfigError):
        check_connection(cfg, FakeTransport([]), {})


def test_check_other_server_lists_models_and_says_key_not_checked():
    # The server answers without a key too, so it may ignore keys.
    transport = FakeTransport([recorded("openai_models.json"), recorded("openai_models.json")])
    result = check_connection(text_cfg("openai_compat"), transport, ENV)
    assert transport.sent[0].url == "https://api.example.test/v1/models"
    assert transport.sent[0].timeout_s == 30
    assert "Authorization" in transport.sent[0].headers
    assert transport.sent[1].url == "https://api.example.test/v1/models"
    assert "Authorization" not in transport.sent[1].headers
    assert result.key_checked is False
    assert result.message == "api.example.test answered GET /models, 2 models listed (key not checked)"


def test_check_server_that_refuses_without_a_key_says_key_accepted():
    # 9router with REQUIRE_API_KEY: 200 with the key, 401 without it (docs/research 9router test).
    refused = HttpResponse(401, b'{"error":"API key required for remote API access"}', {})
    transport = FakeTransport([recorded("openai_models.json"), refused])
    cfg = text_cfg("openai_compat", base_url="http://localhost:20128/v1")
    result = check_connection(cfg, transport, ENV)
    assert len(transport.sent) == 2
    assert result.key_checked is True
    assert result.message == "localhost accepted the key: GET /models, 2 models listed"
    assert "key not checked" not in result.message


def test_check_without_a_key_sends_one_request():
    transport = FakeTransport([recorded("openai_models.json")])
    result = check_connection(text_cfg("openai_compat", api_key_env=None), transport, {})
    assert len(transport.sent) == 1
    assert result.key_checked is False
    assert result.message == "api.example.test answered GET /models, 2 models listed (no key set)"


def test_check_key_probe_failure_falls_back_to_key_not_checked():
    transport = FakeTransport([recorded("openai_models.json"), ProviderError("network error", retryable=True)])
    result = check_connection(text_cfg("openai_compat"), transport, ENV)
    assert result.key_checked is False
    assert result.message.endswith("(key not checked)")


# web search (the source finder only, spec section 10)

SEARCH = WebSearch(max_uses=4, max_results=6)
OPENROUTER = "https://openrouter.ai/api/v1"


def search_request(cfg):
    return AdapterRequest("source_finder", "system prompt", "user input", SCHEMA, cfg, 1, SEARCH)


def test_web_search_body_has_only_the_openrouter_server_tool():
    body = request_body(search_request(text_cfg("openai_compat", base_url=OPENROUTER)))
    assert body["tools"] == [
        {"type": "openrouter:web_search", "parameters": {"engine": "exa", "max_results": 6, "max_uses": 4}}
    ]
    assert "plugins" not in body and ":online" not in body["model"]
    text = json.dumps(body)
    for word in ("function", "code_interpreter", "file_search", "web_fetch"):
        assert word not in text


def test_web_search_needs_openrouter():
    with pytest.raises(ConfigError, match="OpenRouter"):
        request_body(search_request(text_cfg("openai_compat")))


def test_web_search_usage_counts_searches():
    data = {
        "choices": [{"message": {"role": "assistant", "content": '{"for_you": []}'}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 900, "completion_tokens": 30, "cost": 0.021,
                  "server_tool_use_details": {"web_search_requests": 3}},
    }  # fmt: skip
    transport = FakeTransport([HttpResponse(200, json.dumps(data).encode(), {})])
    cfg = text_cfg("openai_compat", base_url=OPENROUTER)
    response = OpenAICompat(transport, ENV).complete(search_request(cfg), lambda e: None, threading.Event())
    assert response.usage == Usage(900, 30, 0.021, 3)


def test_web_search_caps_are_the_ones_openrouter_enforces():
    """Native search (engine auto or native) ignores max_uses for every provider but Anthropic: a Gemini model made
    37 searches with max_uses 3. Exa searches run in OpenRouter's own loop, which enforces max_uses, and the stop
    condition ends that loop after max_uses steps, so a call makes at most max_uses + 1 model turns."""
    body = request_body(search_request(text_cfg("openai_compat", base_url=OPENROUTER)))
    assert body["tools"][0]["parameters"]["engine"] not in ("auto", "native")
    assert body["stop_server_tools_when"] == [{"type": "step_count_is", "step_count": 4}]
    assert "reasoning" not in body
    assert model_turns(SEARCH.max_uses) == 5


def test_body_without_web_search_has_no_tool_loop_fields():
    body = request_body(adapter_request(text_cfg("openai_compat", base_url=OPENROUTER)))
    assert "tools" not in body and "stop_server_tools_when" not in body


def test_recorded_exa_search_answer_keeps_tokens_searches_and_cost():
    """Reasoning tokens are part of completion_tokens, so they are counted as output (and priced as output)."""
    transport = FakeTransport([recorded("openrouter_web_search_exa.json")])
    cfg = text_cfg("openai_compat", base_url=OPENROUTER)
    response = OpenAICompat(transport, ENV).complete(search_request(cfg), lambda e: None, threading.Event())
    assert response.usage == Usage(14_200, 3_100, 0.0458, 3)
    assert transport.sent[0].json()["stop_server_tools_when"][0]["step_count"] == 4


# the model the answer names (a 9router combo or an OpenRouter route may answer with another model)


def test_answer_model_is_returned_and_logged():
    result, _, events = call([recorded("openai_chat_ok.json")])
    assert result.model == "gpt-test-mini"
    answered = events[-1]
    assert answered["answered_model"] == "gpt-test-mini"
    assert answered["detail"] == (
        "model answered by gpt-test-mini (asked for test-model) (1200 input tokens, 80 output tokens)"
    )


def test_answer_without_model_logs_no_model():
    body = {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}], "usage": {}}
    result, _, events = call([HttpResponse(200, json.dumps(body).encode(), {})])
    assert result.model is None
    assert events[-1]["answered_model"] is None
    assert events[-1]["detail"] == "model answered (0 input tokens, 0 output tokens)"


def test_answer_model_same_as_asked_and_cut_to_one_line():
    body = {"model": "test-model", "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}
    _, _, events = call([HttpResponse(200, json.dumps(body).encode(), {})])
    assert events[-1]["detail"].startswith("model answered by test-model (0 input")
    body["model"] = "a\nb  " + "x" * 300
    result, _, _ = call([HttpResponse(200, json.dumps(body).encode(), {})])
    assert result.model.startswith("a b x") and len(result.model) == 200


# --- reasoning (the optional per-step effort) ------------------------------------------------------------------

OPENAI = "https://api.openai.com/v1"
GEMINI = "https://generativelanguage.googleapis.com/v1beta/openai"


@pytest.mark.parametrize("level", ["none", "minimal", "low", "medium", "high"])
@pytest.mark.parametrize(
    ("base_url", "field"),
    [(OPENROUTER, "openrouter"), (OPENAI, "reasoning_effort"), (GEMINI, "reasoning_effort")],
)
def test_reasoning_is_sent_in_the_format_of_the_server(base_url, field, level):
    without = request_body(adapter_request(text_cfg("openai_compat", base_url=base_url)))
    body = request_body(adapter_request(text_cfg("openai_compat", base_url=base_url, reasoning=level)))
    if field == "openrouter":
        assert body.pop("reasoning") == {"effort": level}
    else:
        assert body.pop("reasoning_effort") == level
    assert body == without  # nothing else changes


@pytest.mark.parametrize("base_url", [OPENROUTER, OPENAI, GEMINI, "https://api.example.test/v1"])
def test_no_reasoning_line_sends_the_same_body_as_before(base_url):
    cfg = text_cfg("openai_compat", base_url=base_url, structured="none")
    _, sent, events = call([recorded("openai_chat_ok.json")], cfg)
    expected = {
        "model": "test-model",
        "messages": [{"role": "system", "content": "system prompt"}, {"role": "user", "content": "user input"}],
        "max_tokens": 8000,
    }
    assert sent.body == json_body(expected)  # byte for byte
    assert "reasoning" not in events[0]["detail"]


def test_reasoning_is_in_the_job_log_detail():
    _, sent, events = call(
        [recorded("openai_chat_ok.json")], text_cfg("openai_compat", base_url=OPENAI, reasoning="low")
    )
    assert sent.json()["reasoning_effort"] == "low"
    assert events[0]["detail"].endswith("max_tokens 8000, reasoning low)")


@pytest.mark.parametrize("base_url", ["https://api.example.test/v1", "http://localhost:20128/v1"])
def test_reasoning_for_an_unknown_server_is_refused_not_guessed(base_url):
    """The config check refuses it first; the adapter refuses it too rather than send a guess."""
    with pytest.raises(ConfigError, match="reasoning is not supported"):
        request_body(adapter_request(text_cfg("openai_compat", base_url=base_url, reasoning="low")))
