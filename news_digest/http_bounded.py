"""One HTTP request with a total deadline and a response size cap, shared by the text and TTS clients.

The request runs in a helper thread, so the caller stops waiting at the deadline (or at once on cancel) even when
the server sends a byte now and then (a per-socket timeout alone never ends that); the socket is then shut down,
which ends the helper thread too. The body is read up to `max_bytes`, for every status (an error body too).
Redirects are never followed (`http.client` does not follow them), so a key header never goes to another host.

Errors are neutral here; each client maps them to its own (textgen errors, TTS `TransportError`):
- `DeadlineExceeded`: no full answer before the deadline (also a socket timeout).
- `Stopped`: `cancel` was set.
- `TooLarge`: the body is larger than `max_bytes`.
- `UnsupportedScheme`: not an http or https URL.
- any other exception of the request (OSError for a network error, ValueError when `http.client` refuses a header
  or URL, `http.client.HTTPException` for a broken answer such as a body cut before its Content-Length) is raised
  as is. Its text may quote a header (the key): the clients redact it or drop it.
"""

import contextlib
import http.client
import socket
import ssl
import threading
import time
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

POLL_S = 0.2  # how often a waiting request looks at the deadline and the cancel flag


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes
    headers: dict[str, str]  # names in lower case


class DeadlineExceeded(Exception):
    pass


class Stopped(Exception):
    pass


class TooLarge(Exception):
    pass


class UnsupportedScheme(ValueError):
    pass


def send(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
    *,
    timeout_s: float,
    max_bytes: int,
    cancel: threading.Event | None = None,
) -> Response:
    """Send one request and read the whole answer within `timeout_s` in total, at most `max_bytes` of body."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            host, parts.port, timeout=timeout_s, context=ssl.create_default_context()
        )
    elif parts.scheme == "http":
        conn = http.client.HTTPConnection(host, parts.port, timeout=timeout_s)
    else:
        raise UnsupportedScheme(f"unsupported URL scheme: {parts.scheme!r}")
    # Never open a new socket by itself: after the deadline or a cancel `_abort` drops the socket, and a request
    # sent after that must fail (NotConnected), not reconnect and send the key on a socket nothing can stop.
    conn.auto_open = 0
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    outcome: dict[str, Any] = {}
    done = threading.Event()
    stopped = threading.Event()  # set by the caller on cancel or at the deadline

    def run() -> None:
        try:
            # Connect first: a cancel or the deadline during DNS, TCP or TLS cannot shut a socket that does not
            # exist yet, so the request is only sent when the caller is still waiting.
            conn.connect()
            if stopped.is_set():
                conn.close()
                return
            conn.request(method, target, body=body, headers=dict(headers))
            resp = conn.getresponse()
            data = resp.read(max_bytes + 1)
            if len(data) <= max_bytes and resp.length:
                # read(amt) returns a short body when the server closes before its Content-Length: a cut answer
                # (a cut audio section would pass as a good one), so it is an error like any broken answer
                raise http.client.IncompleteRead(data, resp.length)
            outcome["response"] = Response(resp.status, data, {k.lower(): v for k, v in resp.getheaders()})
        except BaseException as e:  # passed to the caller below
            outcome["error"] = e
        finally:
            done.set()

    if cancel is not None and cancel.is_set():
        raise Stopped()
    worker = threading.Thread(target=run, name="http-bounded", daemon=True)
    deadline = time.monotonic() + timeout_s
    worker.start()
    try:
        while not done.wait(POLL_S):
            if cancel is not None and cancel.is_set():
                raise Stopped()
            if time.monotonic() >= deadline:
                raise DeadlineExceeded()
    finally:
        if not done.is_set():
            stopped.set()
            _abort(conn)
        else:
            conn.close()
    error = outcome.get("error")
    if error is not None:
        if isinstance(error, TimeoutError):
            raise DeadlineExceeded() from None
        raise error
    response: Response = outcome["response"]
    if len(response.body) > max_bytes:
        raise TooLarge()
    return response


def _abort(conn: http.client.HTTPConnection) -> None:
    """Wake the helper thread: a blocked recv() returns once the socket is shut down."""
    sock = conn.sock
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
    conn.close()
