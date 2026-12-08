"""anthropic_compat adapter: request body, answer parsing, error mapping and the "Test" check (recorded responses)."""

import json
import threading

import pytest

from news_digest.textgen.anthropic_compat import AnthropicCompat, check_connection, request_body
from news_digest.textgen.base import AdapterRequest, AuthError, ConfigError, ProviderError, Usage, WebSearch
from news_digest.textgen.http_api import HttpResponse
from tests.textgen_http import FAKE_KEY, SCHEMA, FakeTransport, adapter_request, prices_for, recorded, text_cfg

ENV = {"TEST_API_KEY": FAKE_KEY}


def call(responses, cfg=None, events=None):
    transport = FakeTransport(list(responses))
    adapter = AnthropicCompat(transport, ENV)
    log = events if events is not None else []
    result = adapter.complete(adapter_request(cfg or text_cfg("anthropic_compat")), log.append, threading.Event())
    return result, transport.sent[0], log


def test_json_schema_body_and_headers():
    result, sent, _ = call([recorded("anthropic_messages_ok.json")])
    assert sent.method == "POST"
    assert sent.url == "https://anthropic.example.test/v1/messages"
    assert sent.headers["x-api-key"] == FAKE_KEY
    assert sent.headers["anthropic-version"] == "2023-06-01"
    assert "Authorization" not in sent.headers
    assert sent.json() == {
        "model": "test-model",
        "max_tokens": 8000,
        "system": "system prompt",
        "messages": [{"role": "user", "content": "user input"}],
        "output_config": {"format": {"type": "json_schema", "schema": SCHEMA}},
    }
    assert json.loads(result.text)["for_you"][0]["ref"] == "12"
    assert result.usage == Usage(1100, 75, None)


def test_none_mode_has_no_output_config():
    _, sent, _ = call([recorded("anthropic_messages_ok.json")], text_cfg("anthropic_compat", structured="none"))
    assert "output_config" not in sent.json()


@pytest.mark.parametrize("level", ["low", "medium", "high"])
def test_reasoning_sends_the_effort_next_to_the_format(level):
    _, sent, events = call([recorded("anthropic_messages_ok.json")], text_cfg("anthropic_compat", reasoning=level))
    assert sent.json()["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}, "effort": level}
    assert any(e["type"] == "detail" and f"effort {level})" in e["detail"] for e in events)


def test_reasoning_without_structured_output_sends_the_effort_alone():
    cfg = text_cfg("anthropic_compat", structured="none", reasoning="low")
    _, sent, _ = call([recorded("anthropic_messages_ok.json")], cfg)
    assert sent.json()["output_config"] == {"effort": "low"}


def test_no_reasoning_sends_no_effort():
    _, sent, _ = call([recorded("anthropic_messages_ok.json")])
    assert "effort" not in sent.json()["output_config"]


@pytest.mark.parametrize("level", ["none", "minimal"])
def test_a_level_without_an_anthropic_effort_is_a_config_error(level):
    with pytest.raises(ConfigError, match="use low, medium or high"):
        call([], text_cfg("anthropic_compat", reasoning=level))


def test_json_object_mode_is_a_config_error():
    with pytest.raises(ConfigError, match="json_object"):
        call([], text_cfg("anthropic_compat", structured="json_object"))


@pytest.mark.parametrize("structured", ["json_schema", "none"])
def test_body_never_has_tools_and_always_max_tokens(structured):
    cfg = text_cfg("anthropic_compat", structured=structured, max_output_tokens=16000)
    body = request_body(adapter_request(cfg))
    assert body["max_tokens"] == 16000
    assert set(body) <= {"model", "max_tokens", "system", "messages", "output_config"}
    assert "tools" not in json.dumps(body)


def test_text_prices_give_the_cost():
    """The Messages API reports no cost: anthropic_messages_ok.json has 1100 input and 75 output tokens."""
    cfg = text_cfg("anthropic_compat", prices=prices_for("test-model", 1.0, 5.0))
    result, _, _ = call([recorded("anthropic_messages_ok.json")], cfg)
    assert result.usage.cost_usd == pytest.approx((1100 * 1.0 + 75 * 5.0) / 1e6)


def test_cache_tokens_count_as_input():
    from news_digest.textgen.http_api import HttpResponse

    body = {
        "content": [{"type": "text", "text": "{}"}],
        "stop_reason": "end_turn",
        "usage": {
            "input_tokens": 10,
            "cache_creation_input_tokens": 5,
            "cache_read_input_tokens": 3,
            "output_tokens": 2,
        },
    }
    result, _, _ = call([HttpResponse(200, json.dumps(body).encode(), {})])
    assert result.usage == Usage(18, 2, None)


def test_max_tokens_stop_gives_a_warning():
    result, _, events = call([recorded("anthropic_messages_max_tokens.json")])
    assert result.text.startswith('{"for_you"')
    warnings = [e["message"] for e in events if e["type"] == "warning"]
    assert warnings == [
        "shortlist: the answer stopped at max_tokens (8000); raise max_output_tokens if this happens again"
    ]
    assert result.cut is True


def test_end_turn_is_not_cut():
    result, _, _ = call([recorded("anthropic_messages_ok.json")])
    assert result.cut is False


def test_empty_answer_at_the_limit_says_to_raise_max_output_tokens():
    with pytest.raises(ProviderError) as info:
        call([recorded("anthropic_messages_max_tokens_empty.json")])
    assert "used all max_tokens (8000) before writing an answer; raise max_output_tokens" in str(info.value)


def test_token_param_is_ignored_and_max_tokens_always_sent():
    body = request_body(adapter_request(text_cfg("anthropic_compat", token_param="max_completion_tokens")))
    assert body["max_tokens"] == 8000 and "max_completion_tokens" not in body


def test_refusal_without_text_is_a_provider_error():
    with pytest.raises(ProviderError, match="stop_reason refusal") as info:
        call([recorded("anthropic_messages_refusal.json")])
    assert info.value.retryable is False


@pytest.mark.parametrize(
    ("fixture", "error", "retryable", "words"),
    [
        ("anthropic_error_401.json", AuthError, None, "authentication_error: invalid x-api-key"),
        ("anthropic_error_429.json", ProviderError, True, "retry after 30 s"),
        ("anthropic_error_529.json", ProviderError, True, "overloaded_error"),
        ("anthropic_error_500.json", ProviderError, True, "api_error"),
        ("anthropic_error_400.json", ProviderError, False, "set structured to none"),
    ],
)
def test_error_mapping(fixture, error, retryable, words):
    with pytest.raises(error) as info:
        call([recorded(fixture)])
    assert words in str(info.value)
    if retryable is not None:
        assert info.value.retryable is retryable


def test_check_anthropic_checks_the_key():
    cfg = text_cfg("anthropic_compat", base_url="https://api.anthropic.com")
    transport = FakeTransport([recorded("anthropic_models.json")])
    result = check_connection(cfg, transport, ENV)
    sent = transport.sent[0]
    assert (sent.method, sent.url, sent.body) == ("GET", "https://api.anthropic.com/v1/models", None)
    assert sent.headers["x-api-key"] == FAKE_KEY
    assert result.key_checked is True
    assert result.message == "Anthropic accepted the key, 2 models listed"


def test_check_anthropic_refused_key():
    cfg = text_cfg("anthropic_compat", base_url="https://api.anthropic.com")
    with pytest.raises(AuthError):
        check_connection(cfg, FakeTransport([recorded("anthropic_error_401.json")]), ENV)


def test_check_anthropic_without_key_is_a_config_error():
    cfg = text_cfg("anthropic_compat", base_url="https://api.anthropic.com", api_key_env=None)
    with pytest.raises(ConfigError):
        check_connection(cfg, FakeTransport([]), {})


def test_check_other_server_says_key_not_checked():
    result = check_connection(text_cfg("anthropic_compat"), FakeTransport([recorded("anthropic_models.json")]), ENV)
    assert result.key_checked is False
    assert result.message.endswith("(key not checked)")


# web search (the source finder only, spec section 10)

SEARCH = WebSearch(max_uses=4, max_results=5)
ANSWER = '{"for_you": ["x"]}'


def search_request(cfg=None):
    return AdapterRequest("source_finder", "system prompt", "user input", SCHEMA, cfg or text_cfg("anthropic_compat"),
                          1, SEARCH)  # fmt: skip


def answer(content, stop="end_turn", searches=1):
    body = {
        "id": "msg_fake",
        "type": "message",
        "role": "assistant",
        "content": content,
        "stop_reason": stop,
        "usage": {"input_tokens": 500, "output_tokens": 50, "server_tool_use": {"web_search_requests": searches}},
    }
    return HttpResponse(200, json.dumps(body).encode(), {"content-type": "application/json"})


SEARCH_BLOCKS = [
    {"type": "text", "text": "I will search for feeds."},
    {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "news feeds"}},
    {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": [
        {"type": "web_search_result", "url": "https://news.example/", "title": "Example", "encrypted_content": "x"}]},
]  # fmt: skip


def test_web_search_body_has_only_the_basic_web_search_tool():
    body = request_body(search_request())
    assert body["tools"] == [{"type": "web_search_20250305", "name": "web_search", "max_uses": 4}]
    assert set(body) <= {"model", "max_tokens", "system", "messages", "output_config", "tools"}
    text = json.dumps(body)
    for word in ("code_execution", "web_fetch", "bash", "text_editor", "computer"):
        assert word not in text


def test_web_search_answer_is_the_text_after_the_last_search():
    transport = FakeTransport([answer([*SEARCH_BLOCKS, {"type": "text", "text": ANSWER}], searches=2)])
    response = AnthropicCompat(transport, ENV).complete(search_request(), lambda e: None, threading.Event())
    assert response.text == ANSWER
    assert response.usage.web_searches == 2


def test_pause_turn_is_continued_with_the_content_sent_back():
    first = [*SEARCH_BLOCKS]
    transport = FakeTransport([answer(first, stop="pause_turn"), answer([{"type": "text", "text": ANSWER}])])
    events = []
    response = AnthropicCompat(transport, ENV).complete(search_request(), events.append, threading.Event())
    assert response.text == ANSWER
    assert response.usage.input_tokens == 1000 and response.usage.web_searches == 2
    second = transport.sent[1].json()
    assert second["messages"][-1] == {"role": "assistant", "content": first}
    # the continuation may use only the searches left: 4 minus the 1 already made
    assert second["tools"] == [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}]
    assert any("paused" in e.get("detail", "") for e in events)


def test_pause_turn_stops_after_the_limit():
    transport = FakeTransport([answer(SEARCH_BLOCKS, stop="pause_turn") for _ in range(4)])
    with pytest.raises(ProviderError, match="still paused"):
        AnthropicCompat(transport, ENV).complete(search_request(), lambda e: None, threading.Event())
    assert len(transport.sent) == 4


def test_a_failed_continuation_keeps_the_usage_of_the_billed_requests():
    """The first request was billed; the continuation then fails with a 503. The error carries the first usage,
    priced with [text.prices] when they belong to the model."""
    failed = HttpResponse(503, b'{"error": {"message": "overloaded"}}', {})
    transport = FakeTransport([answer(SEARCH_BLOCKS, stop="pause_turn"), failed])
    request = search_request(text_cfg("anthropic_compat", prices=prices_for("test-model", 1.0, 5.0)))
    with pytest.raises(ProviderError, match="HTTP 503") as info:
        AnthropicCompat(transport, ENV).complete(request, lambda e: None, threading.Event())
    assert info.value.retryable is True
    assert info.value.usage == Usage(500, 50, pytest.approx((500 * 1.0 + 50 * 5.0) / 1e6), 1)


def test_pause_limit_error_keeps_the_usage():
    transport = FakeTransport([answer(SEARCH_BLOCKS, stop="pause_turn") for _ in range(4)])
    with pytest.raises(ProviderError, match="still paused") as info:
        AnthropicCompat(transport, ENV).complete(search_request(), lambda e: None, threading.Event())
    assert (info.value.usage.input_tokens, info.value.usage.output_tokens) == (2000, 200)


def test_without_web_search_pause_turn_is_not_continued():
    transport = FakeTransport([answer([{"type": "text", "text": ANSWER}], stop="pause_turn")])
    AnthropicCompat(transport, ENV).complete(adapter_request(text_cfg("anthropic_compat")), lambda e: None,
                                             threading.Event())  # fmt: skip
    assert len(transport.sent) == 1 and "tools" not in transport.sent[0].json()


def test_pause_turn_with_no_searches_left_stops():
    transport = FakeTransport([answer(SEARCH_BLOCKS, stop="pause_turn", searches=4)])
    with pytest.raises(ProviderError, match="using all 4 searches"):
        AnthropicCompat(transport, ENV).complete(search_request(), lambda e: None, threading.Event())
    assert len(transport.sent) == 1


def test_answer_model_is_returned_and_logged():
    transport = FakeTransport([recorded("anthropic_messages_ok.json")])
    events: list[dict] = []
    cfg = text_cfg("anthropic_compat")
    result = AnthropicCompat(transport, ENV).complete(adapter_request(cfg), events.append, threading.Event())
    assert result.model == "claude-haiku-5-5"
    assert events[-1]["answered_model"] == "claude-haiku-5-5"
    assert "model answered by claude-haiku-5-5" in events[-1]["detail"]
