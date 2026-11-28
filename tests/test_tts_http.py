"""The real TTS HTTP client against a local test server on 127.0.0.1 (no network)."""

import http.server
import threading
from typing import ClassVar

import pytest

from news_digest.tts.http import UrllibClient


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

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    Handler.seen = []
    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_get_sends_a_get_without_body(server):
    r = UrllibClient().get(f"{server}/v1beta/models/m", {"x-goog-api-key": "k1"}, 5)
    assert r.status == 200 and r.body == b'{"name": "models/m"}'
    assert r.headers["content-type"] == "application/json"
    assert Handler.seen == [("GET", "/v1beta/models/m", "k1", 0)]


def test_get_does_not_follow_redirects(server):
    r = UrllibClient().get(f"{server}/redirect", {"x-goog-api-key": "k1"}, 5)
    assert r.status == 302
    assert len(Handler.seen) == 1  # the key header was not sent anywhere else


def test_bad_header_value_is_a_transport_error_without_the_value(server):
    from news_digest.tts.http import TransportError

    for call in (
        lambda c: c.get(f"{server}/m", {"x-goog-api-key": "abc\nSECRET"}, 5),
        lambda c: c.post(f"{server}/m", {"x-goog-api-key": "abc\nSECRET"}, b"{}", 5),
    ):
        with pytest.raises(TransportError) as caught:
            call(UrllibClient())
        assert "SECRET" not in str(caught.value) and caught.value.__cause__ is None
        assert "bad header or URL" in str(caught.value)
    assert Handler.seen == []  # refused before anything was sent
