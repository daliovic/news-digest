"""The real TTS HTTP client against a local test server on 127.0.0.1 (no network)."""

import http.server
import threading
import time
from typing import ClassVar

import pytest

from news_digest.tts import http as tts_http
from news_digest.tts.http import BoundedClient, TransportError


class Handler(http.server.BaseHTTPRequestHandler):
    seen: ClassVar[list] = []

    def do_GET(self):
        length = int(self.headers.get("Content-Length") or 0)
        Handler.seen.append((self.command, self.path, self.headers.get("x-goog-api-key"), length))
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/elsewhere")
            self.end_headers()
            return
        body = b'{"name": "models/m"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        Handler.seen.append((self.command, self.path, self.headers.get("x-goog-api-key"), length))
        if self.path == "/drip":  # a byte every 0.1 s: each socket read is quick, the answer never ends
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass
            return
        if self.path == "/cut":  # audio that stops after 10 of the 1000 bytes it announced
            self.send_response(200)
            self.send_header("Content-Type", "audio/pcm")
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"x" * 10)
            self.close_connection = True
            return
        status = 500 if self.path.startswith("/error") else 200
        size = 2000 if self.path.endswith("/big") else 100
        body = b"e" * size if status == 500 else b"a" * size
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    Handler.seen = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_get_sends_a_get_without_body(server):
    r = BoundedClient().get(f"{server}/v1beta/models/m", {"x-goog-api-key": "k1"}, 5)
    assert r.status == 200 and r.body == b'{"name": "models/m"}'
    assert r.headers["content-type"] == "application/json"
    assert Handler.seen == [("GET", "/v1beta/models/m", "k1", 0)]


def test_get_does_not_follow_redirects(server):
    r = BoundedClient().get(f"{server}/redirect", {"x-goog-api-key": "k1"}, 5)
    assert r.status == 302
    assert len(Handler.seen) == 1  # the key header was not sent anywhere else


def test_bad_header_value_is_a_transport_error_without_the_value(server):
    from news_digest.tts.http import TransportError

    for call in (
        lambda c: c.get(f"{server}/m", {"x-goog-api-key": "abc\nSECRET"}, 5),
        lambda c: c.post(f"{server}/m", {"x-goog-api-key": "abc\nSECRET"}, b"{}", 5),
    ):
        with pytest.raises(TransportError) as caught:
            call(BoundedClient())
        assert "SECRET" not in str(caught.value) and caught.value.__cause__ is None
        assert "bad header or URL" in str(caught.value)
    assert Handler.seen == []  # refused before anything was sent


def test_a_body_over_the_cap_is_a_transport_error(server, monkeypatch):
    monkeypatch.setattr(tts_http, "MAX_RESPONSE_BYTES", 1000)
    assert BoundedClient().post(f"{server}/audio", {}, b"{}", 5).body == b"a" * 100
    with pytest.raises(TransportError) as caught:
        BoundedClient().post(f"{server}/audio/big", {}, b"{}", 5)
    assert "larger than 1000 bytes" in str(caught.value) and not caught.value.timeout


def test_an_error_body_has_the_cap_too(server, monkeypatch):
    monkeypatch.setattr(tts_http, "MAX_RESPONSE_BYTES", 1000)
    r = BoundedClient().post(f"{server}/error", {}, b"{}", 5)
    assert r.status == 500 and r.body == b"e" * 100  # an error status is still a response
    with pytest.raises(TransportError) as caught:
        BoundedClient().post(f"{server}/error/big", {}, b"{}", 5)
    assert "larger than 1000 bytes" in str(caught.value)


def test_a_slow_drip_ends_at_the_total_deadline(server):
    # every read gets a byte within the socket timeout, so only a total deadline stops the wait
    start = time.monotonic()
    with pytest.raises(TransportError) as caught:
        BoundedClient().post(f"{server}/drip", {}, b"{}", 0.6)
    assert caught.value.timeout and "no full answer after 0.6 s" in str(caught.value)
    assert time.monotonic() - start < 3


def test_a_body_cut_before_its_length_is_a_transport_error(server):
    # a cut section must never pass as good audio
    with pytest.raises(TransportError, match="IncompleteRead") as caught:
        BoundedClient().post(f"{server}/cut", {}, b"{}", 5)
    assert not caught.value.timeout
