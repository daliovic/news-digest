"""A small HTTP client for the TTS adapters, so tests can replace it with recorded responses.

The real client uses urllib from the standard library. It never follows redirects (a redirect could send the key
header to another host) and it returns every HTTP status as a response: the adapters map statuses to errors.
Only a network failure or a timeout raises (TransportError).
"""

import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)  # names in lower case


class TransportError(Exception):
    """No HTTP response: the connection failed or timed out. The request may still have reached the server."""

    def __init__(self, message: str, *, timeout: bool = False):
        super().__init__(message)
        self.timeout = timeout


class HttpClient(Protocol):
    def post(self, url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> HttpResponse: ...

    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> HttpResponse: ...  # the "Test" checks


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError with the 3xx status, which _open() returns as a response


class UrllibClient:
    """The real client. Error text never includes request headers (the key is in a header)."""

    def __init__(self) -> None:
        self._opener = urllib.request.build_opener(_NoRedirect)

    def post(self, url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> HttpResponse:
        return self._open(urllib.request.Request(url, data=body, headers=dict(headers), method="POST"), timeout)

    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> HttpResponse:
        """A GET without a body, for the "Test" checks (they never call a model)."""
        return self._open(urllib.request.Request(url, headers=dict(headers), method="GET"), timeout)

    def _open(self, req: urllib.request.Request, timeout: float) -> HttpResponse:
        try:
            with self._opener.open(req, timeout=timeout) as r:
                return HttpResponse(r.status, r.read(), _lower(r.headers.items()))
        except urllib.error.HTTPError as e:
            try:
                data = e.read()
            except OSError:
                data = b""
            return HttpResponse(e.code, data, _lower(e.headers.items() if e.headers else []))
        except TimeoutError as e:
            raise TransportError(f"request timed out after {timeout:g} s", timeout=True) from e
        except urllib.error.URLError as e:
            is_timeout = isinstance(e.reason, TimeoutError)
            raise TransportError(f"connection failed ({e.reason})", timeout=is_timeout) from e
        except OSError as e:
            raise TransportError(f"connection failed ({e.__class__.__name__})") from e
        except ValueError:
            # http.client refuses a header or URL with a newline or control character before it connects. Its
            # message quotes the bad value (it may be the key), so it is dropped and not chained.
            raise TransportError("request refused (bad header or URL)") from None


def _lower(items) -> dict[str, str]:
    return {k.lower(): v for k, v in items}
