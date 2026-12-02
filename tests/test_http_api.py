"""Shared API code: key loading, key redaction, the per-task max_tokens, and the real HTTP transport.

The transport tests use a small HTTP server on 127.0.0.1 (an ephemeral port), never the network.
"""

import http.client
import json
import logging
import socket
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest

from news_digest.config import parse_config
from news_digest.textgen.anthropic_compat import AnthropicCompat
from news_digest.textgen.anthropic_compat import check_connection as anthropic_check
from news_digest.textgen.base import (
    AuthError,
    Cancelled,
    ConfigError,
    ProviderError,
    Task,
    TextGenError,
    Timeout,
    generate,
)
from news_digest.textgen.http_api import (
    HttpResponse,
    HttpTransport,
    Redactor,
    load_key,
    parse_json,
    raise_for_status,
)
from news_digest.textgen.openai_compat import OpenAICompat
from news_digest.textgen.openai_compat import check_connection as openai_check
from tests.textgen_http import FAKE_KEY, RECORDED, SCHEMA, FakeTransport, adapter_request, recorded, text_cfg

# load_key


def test_key_from_env_wins_over_file(tmp_path):
    key_file = tmp_path / "api-key"
    key_file.write_text("file-key\n")
    cfg = text_cfg("openai_compat", api_key_file=key_file)
    assert load_key(cfg, {"TEST_API_KEY": "env-key"}) == "env-key"
    assert load_key(cfg, {}) == "file-key"
    assert load_key(cfg, {"TEST_API_KEY": "  "}) == "file-key"


def test_no_key_configured_gives_none():
    assert load_key(text_cfg("openai_compat", api_key_env=None), {}) is None


@pytest.mark.parametrize(
    ("content", "words"),
    [
        (None, "does not exist"),
        ("", "is empty"),
        ("keypartone keyparttwo\n", "only the key"),
        ("keylineone\nkeylinetwo\n", "only the key"),
    ],
)
def test_bad_key_file_is_a_config_error_without_the_content(tmp_path, content, words):
    key_file = tmp_path / "api-key"
    if content is not None:
        key_file.write_text(content)
    with pytest.raises(ConfigError, match=words) as info:
        load_key(text_cfg("openai_compat", api_key_env=None, api_key_file=key_file), {})
    assert str(key_file) in str(info.value)
    if content:
        assert content.split()[0] not in str(info.value).replace(str(key_file), "")


def test_unset_env_without_file_is_a_config_error():
    with pytest.raises(ConfigError, match="TEST_API_KEY"):
        load_key(text_cfg("openai_compat"), {})


def test_redactor_removes_the_key_and_cuts_long_text():
    redact = Redactor(FAKE_KEY)
    assert redact(f"bad key {FAKE_KEY} given") == "bad key [key] given"
    assert len(redact("x" * 2000)) == 500
    assert Redactor(None)("plain\n text") == "plain text"


# per-task max_output_tokens


def test_per_task_max_output_tokens_is_sent_as_max_tokens(tmp_path):
    cfg = parse_config(
        {
            "data_dir": str(tmp_path),
            "timezone": "UTC",
            "text": {
                "method": "openai_compat",
                "model": "m",
                "base_url": "https://api.example.test/v1",
                "api_key_env": "TEST_API_KEY",
                "max_output_tokens": 4000,
                "tasks": {"digest": {"max_output_tokens": 12000}},
            },
        },
        tmp_path / "config.toml",
    )
    sent = {}
    for task in ("shortlist", "digest"):
        transport = FakeTransport([recorded("openai_chat_ok.json")])
        adapter = OpenAICompat(transport, {"TEST_API_KEY": FAKE_KEY})
        adapter.complete(adapter_request(cfg.text_for(task), task), lambda e: None, threading.Event())
        sent[task] = transport.sent[0].json()["max_tokens"]
    assert sent == {"shortlist": 4000, "digest": 12000}


# keys never appear in events, exceptions, logs or run files

ADAPTERS = {"openai_compat": OpenAICompat, "anthropic_compat": AnthropicCompat}
CHECKS = {"openai_compat": openai_check, "anthropic_compat": anthropic_check}
FIXTURES_BY_METHOD = {
    "openai_compat": [*sorted(p.name for p in RECORDED.glob("openai_*.json")), "gateway_502.html.json"],
    "anthropic_compat": [*sorted(p.name for p in RECORDED.glob("anthropic_*.json")), "gateway_502.html.json"],
}


def _exception_text(e: BaseException) -> str:
    return "".join(traceback.format_exception(e)) + repr(e) + repr(getattr(e, "__dict__", {}))


@pytest.mark.parametrize("method", list(ADAPTERS))
@pytest.mark.parametrize("key_source", ["env", "file"])
def test_key_never_in_events_exceptions_or_logs(method, key_source, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    key_file = tmp_path / "api-key"
    key_file.write_text(FAKE_KEY + "\n")
    if key_source == "env":
        cfg, env = text_cfg(method), {"TEST_API_KEY": FAKE_KEY}
    else:
        cfg, env = text_cfg(method, api_key_env=None, api_key_file=key_file), {}
    seen: list[str] = []
    for name in FIXTURES_BY_METHOD[method]:
        transport = FakeTransport([recorded(name)])
        events: list[dict] = []
        try:
            response = ADAPTERS[method](transport, env).complete(adapter_request(cfg), events.append, threading.Event())
            seen.append(response.text)
        except TextGenError as e:
            seen.append(_exception_text(e))
        seen.append(json.dumps(events))
        try:
            seen.append(repr(CHECKS[method](cfg, FakeTransport([recorded(name), recorded(name)]), env)))
        except TextGenError as e:
            seen.append(_exception_text(e))
    seen.append(caplog.text)
    # The provider echoed the key in the 401 fixture; it must be gone everywhere.
    assert all(FAKE_KEY not in text for text in seen)
    assert any("[key]" in text for text in seen) or method == "anthropic_compat"


def test_key_never_in_run_files(tmp_path):
    task = Task("shortlist", SCHEMA, lambda i: "system", lambda i: "user", lambda d, i: [])
    answer = {"choices": [{"message": {"content": '{"for_you": ["12"]}'}, "finish_reason": "stop"}]}
    transport = FakeTransport([HttpResponse(200, json.dumps(answer).encode(), {})])
    events: list[dict] = []
    result = generate(
        task,
        {},
        text_cfg("openai_compat"),
        events.append,
        threading.Event(),
        adapter=OpenAICompat(transport, {"TEST_API_KEY": FAKE_KEY}),
        run_dir=tmp_path,
    )
    assert result.data == {"for_you": ["12"]}
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert files
    assert all(FAKE_KEY not in p.read_text() for p in files)
    assert FAKE_KEY not in json.dumps(events)
    assert FAKE_KEY not in transport.sent[0].url
    assert FAKE_KEY.encode() not in (transport.sent[0].body or b"")


# HttpTransport against a local server


class _Handler(BaseHTTPRequestHandler):
    release = threading.Event()
    seen: ClassVar[list[dict]] = []

    def log_message(self, *args):  # keep test output quiet
        pass

    def _answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        _Handler.seen.append({"path": self.path, "headers": dict(self.headers), "body": body})
        if self.path == "/slow":
            _Handler.release.wait(10)
            return
        if self.path == "/cut":  # closes after 10 of the 1000 bytes it announced
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"x" * 10)
            self.close_connection = True
            return
        data = json.dumps({"ok": True}).encode()
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Test", "yes")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = _answer
    do_POST = _answer


@pytest.fixture
def server():
    _Handler.release.clear()
    _Handler.seen.clear()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    _Handler.release.set()
    srv.shutdown()
    srv.server_close()


def test_transport_sends_and_reads(server):
    response = HttpTransport().request(
        "POST",
        f"{server}/v1/chat?x=1",
        {"X-Key": "k", "Content-Type": "application/json"},
        b'{"a":1}',
        5,
        threading.Event(),
        Redactor(None),
    )
    assert response.status == 201
    assert json.loads(response.body) == {"ok": True}
    assert response.headers["x-test"] == "yes"
    seen = _Handler.seen[0]
    assert seen["path"] == "/v1/chat?x=1"
    assert seen["headers"]["X-Key"] == "k"
    assert seen["body"] == b'{"a":1}'


def test_transport_total_timeout(server):
    start = time.monotonic()
    with pytest.raises(Timeout, match=r"no answer after 0\.5 s"):
        HttpTransport().request("GET", f"{server}/slow", {}, None, 0.5, threading.Event(), Redactor(None))
    assert time.monotonic() - start < 3


def test_transport_cancel_stops_waiting(server):
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    start = time.monotonic()
    with pytest.raises(Cancelled):
        HttpTransport().request("GET", f"{server}/slow", {}, None, 60, cancel, Redactor(None))
    assert time.monotonic() - start < 3


def test_transport_cancel_before_start_sends_nothing(server):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(Cancelled):
        HttpTransport().request("GET", f"{server}/ok", {}, None, 5, cancel, Redactor(None))
    assert _Handler.seen == []


def test_transport_connection_refused_is_retryable():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(ProviderError, match="network error") as info:
        HttpTransport().request("GET", f"http://127.0.0.1:{port}/", {}, None, 5, threading.Event(), Redactor(None))
    assert info.value.retryable is True


# adapter_for wiring


def test_adapter_for_openai_compat():
    from news_digest.textgen.base import adapter_for

    assert isinstance(adapter_for(text_cfg("openai_compat")), OpenAICompat)


def test_adapter_for_anthropic_compat():
    from news_digest.textgen.base import adapter_for

    assert isinstance(adapter_for(text_cfg("anthropic_compat")), AnthropicCompat)


def test_adapter_for_unknown_method_is_still_a_config_error():
    from news_digest.textgen.base import adapter_for

    with pytest.raises(ConfigError):
        adapter_for(text_cfg("codex_cli"))


# keys through the real transport (local test server)

BROKEN_KEY = FAKE_KEY[:10] + "\r\n" + FAKE_KEY[10:]


@pytest.mark.parametrize("method", list(ADAPTERS))
@pytest.mark.parametrize("bad_key", [BROKEN_KEY, FAKE_KEY[:10] + " " + FAKE_KEY[10:], FAKE_KEY + "\u00e9"])
def test_bad_env_key_is_a_config_error_before_any_request(method, bad_key, server, caplog):
    caplog.set_level(logging.DEBUG)
    cfg = text_cfg(method, base_url=f"{server}/v1" if method == "openai_compat" else server)
    events: list[dict] = []
    with pytest.raises(ConfigError, match="TEST_API_KEY") as info:
        ADAPTERS[method](HttpTransport(), {"TEST_API_KEY": bad_key}).complete(
            adapter_request(cfg), events.append, threading.Event()
        )
    seen = _exception_text(info.value) + json.dumps(events) + caplog.text
    for part in (FAKE_KEY[:10], FAKE_KEY[10:]):
        assert part not in seen
    assert _Handler.seen == []


def test_transport_refused_header_is_redacted_and_not_retryable(server, caplog):
    caplog.set_level(logging.DEBUG)
    headers = {"Authorization": f"Bearer {BROKEN_KEY}"}
    with pytest.raises(ProviderError, match="not valid") as info:
        HttpTransport().request("GET", f"{server}/ok", headers, None, 5, threading.Event(), Redactor(BROKEN_KEY))
    assert info.value.retryable is False
    seen = _exception_text(info.value) + caplog.text
    assert BROKEN_KEY not in seen and repr(BROKEN_KEY.encode())[2:-1] not in seen
    assert _Handler.seen == []


@pytest.mark.parametrize("method", list(ADAPTERS))
def test_key_never_in_events_or_errors_with_the_real_transport(method, server, caplog):
    caplog.set_level(logging.DEBUG)
    cfg = text_cfg(method, base_url=f"{server}/v1" if method == "openai_compat" else server, timeout_s=1)
    events: list[dict] = []
    # The local server answers {"ok": true}, which is not a model answer: the adapter gives a ProviderError.
    with pytest.raises(ProviderError) as info:
        ADAPTERS[method](HttpTransport(), {"TEST_API_KEY": FAKE_KEY}).complete(
            adapter_request(cfg), events.append, threading.Event()
        )
    sent = _Handler.seen[0]["headers"]
    assert FAKE_KEY in (sent.get("Authorization", "") + sent.get("x-api-key", ""))
    assert FAKE_KEY not in _exception_text(info.value) + json.dumps(events) + caplog.text


def test_cancel_during_connect_sends_nothing(server, monkeypatch):
    connecting = threading.Event()
    release = threading.Event()
    original = http.client.HTTPConnection.connect

    def slow_connect(self):
        connecting.set()
        release.wait(5)
        original(self)

    monkeypatch.setattr(http.client.HTTPConnection, "connect", slow_connect)
    cancel = threading.Event()
    threading.Thread(target=lambda: connecting.wait(5) and cancel.set(), daemon=True).start()
    with pytest.raises(Cancelled):
        HttpTransport().request("POST", f"{server}/ok", {}, b"{}", 30, cancel, Redactor(None))
    release.set()
    time.sleep(0.5)  # the helper thread connects now; it must not send the request
    assert _Handler.seen == []


def test_a_body_cut_before_its_length_is_a_retryable_network_error(server):
    with pytest.raises(ProviderError, match="IncompleteRead") as caught:
        HttpTransport().request("GET", f"{server}/cut", {}, None, 5, threading.Event(), Redactor(None))
    assert caught.value.retryable


def test_a_request_after_a_cancel_never_reconnects(server, monkeypatch):
    # The window between "still waiting?" and sending: the socket is gone, and the request must not open a new one
    sending, release, finished = threading.Event(), threading.Event(), threading.Event()
    raised: list[BaseException] = []
    original = http.client.HTTPConnection.request

    def late_request(self, *args, **kwargs):
        sending.set()
        release.wait(5)
        try:
            return original(self, *args, **kwargs)
        except BaseException as e:
            raised.append(e)
            raise
        finally:
            finished.set()

    monkeypatch.setattr(http.client.HTTPConnection, "request", late_request)
    cancel = threading.Event()
    threading.Thread(target=lambda: sending.wait(5) and cancel.set(), daemon=True).start()
    with pytest.raises(Cancelled):
        HttpTransport().request(
            "POST", f"{server}/ok", {"Authorization": "Bearer k"}, b"{}", 30, cancel, Redactor(None)
        )
    release.set()
    assert finished.wait(5)
    assert len(raised) == 1 and isinstance(raised[0], http.client.NotConnected)
    assert _Handler.seen == []


# status mapping


@pytest.mark.parametrize(
    ("status", "error", "retryable"),
    [
        (403, AuthError, None),
        (408, ProviderError, True),
        (503, ProviderError, True),
        (524, ProviderError, True),
        (529, ProviderError, True),
        (422, ProviderError, False),
    ],
)
def test_status_mapping(status, error, retryable):
    with pytest.raises(error) as info:
        raise_for_status(HttpResponse(status, b'{"error": {"message": "x"}}', {}), "t", Redactor(None))
    if retryable is not None:
        assert info.value.retryable is retryable


def test_429_carries_its_status_and_retry_after():
    response = HttpResponse(429, b'{"error": {"message": "slow down"}}', {"retry-after": " 12 "})
    with pytest.raises(ProviderError) as info:
        raise_for_status(response, "t", Redactor(None))
    assert (info.value.retryable, info.value.status, info.value.retry_after_s) == (True, 429, 12.0)
    assert str(info.value).endswith("(retry after 12 s)")
    dated = HttpResponse(429, b"{}", {"retry-after": "Wed, 02 Dec 2026 10:00:00 GMT"})
    with pytest.raises(ProviderError) as info:  # an HTTP date is not read
        raise_for_status(dated, "t", Redactor(None))
    assert info.value.retry_after_s is None


@pytest.mark.parametrize("status", [200, 401, 502])
def test_key_across_the_old_cut_is_redacted(status):
    # The key starts at byte 290, so a cut at 200 or 300 bytes before redaction would keep its first part.
    body = ("x" * 290 + FAKE_KEY + " end").encode()
    assert body.index(FAKE_KEY.encode()) == 290
    redact = Redactor(FAKE_KEY)
    response = HttpResponse(status, body, {"content-type": "text/plain"})
    with pytest.raises(TextGenError) as info:
        if status == 200:
            parse_json(response, "t", redact)
        else:
            raise_for_status(response, "t", redact)
    text = _exception_text(info.value)
    assert FAKE_KEY[:8] not in text
    assert "[key]" in text
