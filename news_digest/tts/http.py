"""A small HTTP client for the TTS adapters, so tests can replace it with recorded responses.

The real client (`BoundedClient`) sends one request with `http_bounded.send`, like the text client: a total
deadline (the `timeout` of a call is for the whole answer, not per socket read) and at most `MAX_RESPONSE_BYTES`
of body, error bodies too. It never follows redirects (a redirect could send the key header to another host) and
it returns every HTTP status as a response: the adapters map statuses to errors. Only a network failure, the
deadline or a body over the cap raises (TransportError).
"""

import http.client
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from news_digest import http_bounded

# The largest answer: Gemini sends a section as base64 PCM in JSON (24 kHz, 16 bit, mono: 48 KB per second, 64 KB
# once in base64). Its output limit is about 11 minutes of audio, about 42 MB in base64. /audio/speech takes at
# most 4096 characters, about 5 minutes (a WAV of about 15 MB, less as MP3). 64 MiB leaves room for both.
MAX_RESPONSE_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)  # names in lower case


class TransportError(Exception):
    """No usable HTTP response: the connection failed, the deadline passed or the answer was too large. The request
    may still have reached the server."""

    def __init__(self, message: str, *, timeout: bool = False):
        super().__init__(message)
        self.timeout = timeout


class HttpClient(Protocol):
    def post(self, url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> HttpResponse: ...

    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> HttpResponse: ...  # the "Test" checks


class BoundedClient:
    """The real client. Error text never includes request headers (the key is in a header)."""

    def post(self, url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> HttpResponse:
        return self._send("POST", url, headers, body, timeout)

    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> HttpResponse:
        """A GET without a body, for the "Test" checks (they never call a model)."""
        return self._send("GET", url, headers, None, timeout)

    def _send(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
    ) -> HttpResponse:
        try:
            r = http_bounded.send(method, url, headers, body, timeout_s=timeout, max_bytes=MAX_RESPONSE_BYTES)
        except http_bounded.DeadlineExceeded:
            raise TransportError(f"no full answer after {timeout:g} s", timeout=True) from None
        except http_bounded.TooLarge:
            raise TransportError(f"the answer is larger than {MAX_RESPONSE_BYTES} bytes") from None
        except ValueError:
            # An unsupported scheme, or http.client refuses a header or URL with a newline or control character
            # before it connects. Its message may quote the bad value (it may be the key), so it is dropped.
            raise TransportError("request refused (bad header or URL)") from None
        except OSError as e:
            raise TransportError(f"connection failed ({e.strerror or e.__class__.__name__})") from None
        # a broken answer: a body cut before its Content-Length (`http_bounded.send` checks it) or a bad status line
        except http.client.HTTPException as e:
            raise TransportError(f"bad answer ({e.__class__.__name__})") from None
        return HttpResponse(r.status, r.body, r.headers)
