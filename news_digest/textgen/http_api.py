"""Shared code of the API text methods (`openai_compat`, `anthropic_compat`, task T2.3).

- `Transport`: one HTTP request with a total timeout and a cancel flag. `HttpTransport` is the real one (standard
  library `http.client`); tests give a fake transport with recorded responses, so tests never use the network.
- `load_key()`: the API key from the environment variable named in `api_key_env`, else from `api_key_file`.
- `raise_for_status()`: maps HTTP errors to the textgen errors (401/403 AuthError, 429 and 5xx retryable
  ProviderError, other 4xx ProviderError that is not retryable).
- `Redactor`: removes the key from every message that comes from a provider.

Keys go only in request headers. They never go in URLs, events, exceptions or log lines.
"""

import contextlib
import http.client
import json
import os
import socket
import ssl
import threading
import time
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from news_digest import __version__
from news_digest.config import TextConfig
from news_digest.textgen.base import AuthError, Cancelled, ConfigError, ProviderError, Timeout

USER_AGENT = f"news-digest/{__version__}"
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_MESSAGE_CHARS = 500  # provider error text kept in a message
CHECK_TIMEOUT_S = 30  # the "Test" checks never wait longer than this
POLL_S = 0.2  # how often a waiting request looks at the cancel flag
RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}  # 529: Anthropic "overloaded"


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes
    headers: Mapping[str, str]  # names in lower case


class Transport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout_s: float,
        cancel: threading.Event,
    ) -> HttpResponse:
        """Send one request. Raises Timeout, Cancelled, or a retryable ProviderError on a network error."""
        ...


class HttpTransport:
    """The real transport. The request runs in a helper thread, so the caller can stop waiting at once on cancel
    or at the total timeout; the socket is then shut down, which ends the helper thread too."""

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout_s: float,
        cancel: threading.Event,
    ) -> HttpResponse:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        if parts.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host, parts.port, timeout=timeout_s, context=ssl.create_default_context()
            )
        elif parts.scheme == "http":
            conn = http.client.HTTPConnection(host, parts.port, timeout=timeout_s)
        else:
            raise ConfigError(f"unsupported URL scheme: {parts.scheme!r}")
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        outcome: dict[str, Any] = {}
        done = threading.Event()

        def run() -> None:
            try:
                conn.request(method, target, body=body, headers=dict(headers))
                resp = conn.getresponse()
                data = resp.read(MAX_RESPONSE_BYTES + 1)
                outcome["response"] = HttpResponse(resp.status, data, {k.lower(): v for k, v in resp.getheaders()})
            except BaseException as e:  # passed to the caller below
                outcome["error"] = e
            finally:
                done.set()

        if cancel.is_set():
            raise Cancelled(f"{host}: cancelled")
        worker = threading.Thread(target=run, name="textgen-http", daemon=True)
        deadline = time.monotonic() + timeout_s
        worker.start()
        try:
            while not done.wait(POLL_S):
                if cancel.is_set():
                    raise Cancelled(f"{host}: cancelled")
                if time.monotonic() >= deadline:
                    raise Timeout(f"{host}: no answer after {timeout_s:g} s")
        finally:
            if not done.is_set():
                _abort(conn)
            else:
                conn.close()
        error = outcome.get("error")
        if error is not None:
            if isinstance(error, TimeoutError):
                raise Timeout(f"{host}: no answer after {timeout_s:g} s") from None
            raise ProviderError(f"{host}: network error ({type(error).__name__}: {error})", retryable=True) from None
        response: HttpResponse = outcome["response"]
        if len(response.body) > MAX_RESPONSE_BYTES:
            raise ProviderError(f"{host}: the answer is larger than {MAX_RESPONSE_BYTES} bytes", retryable=False)
        return response


def _abort(conn: http.client.HTTPConnection) -> None:
    """Wake the helper thread: a blocked recv() returns once the socket is shut down."""
    sock = conn.sock
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
    conn.close()


def load_key(cfg: TextConfig, environ: Mapping[str, str] | None = None) -> str | None:
    """The API key, or None when the config names no key (local servers such as Ollama need none).

    The variable named in `api_key_env` wins when it is set and not empty. Otherwise the key comes from
    `api_key_file`. Errors name the variable or the file, never the value.
    """
    env = os.environ if environ is None else environ
    if cfg.api_key_env:
        value = env.get(cfg.api_key_env, "").strip()
        if value:
            return value
        if cfg.api_key_file is None:
            raise ConfigError(f"the environment variable {cfg.api_key_env} (api_key_env) is not set")
    if cfg.api_key_file is None:
        return None
    path = Path(cfg.api_key_file)
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise ConfigError(f"the key file {path} (api_key_file) does not exist") from None
    except (OSError, UnicodeError) as e:
        raise ConfigError(f"the key file {path} (api_key_file) cannot be read ({type(e).__name__})") from None
    if not value:
        raise ConfigError(f"the key file {path} (api_key_file) is empty")
    if any(c.isspace() for c in value) or not value.isprintable():
        raise ConfigError(f"the key file {path} (api_key_file) must hold only the key, on one line")
    return value


class Redactor:
    """Removes the key from a provider message, and cuts long messages."""

    def __init__(self, key: str | None):
        self._key = key

    def __call__(self, text: str) -> str:
        if self._key:
            text = text.replace(self._key, "[key]")
        text = " ".join(text.split())
        return text if len(text) <= MAX_MESSAGE_CHARS else text[: MAX_MESSAGE_CHARS - 3] + "..."


def json_body(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def parse_json(response: HttpResponse, where: str, redact: Redactor) -> Any:
    try:
        return json.loads(response.body.decode("utf-8"))
    except (UnicodeError, ValueError):
        sample = redact(response.body[:200].decode("utf-8", "replace"))
        raise ProviderError(
            f"{where}: the answer is not JSON (HTTP {response.status}): {sample}", retryable=False
        ) from None


def error_text(response: HttpResponse, redact: Redactor) -> str:
    """The provider's error message: `error.message` (OpenAI and Anthropic shape), else the start of the body."""
    try:
        data = json.loads(response.body.decode("utf-8"))
    except (UnicodeError, ValueError):
        return redact(response.body[:300].decode("utf-8", "replace"))
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        kind = error.get("type")
        prefix = f"{kind}: " if isinstance(kind, str) and kind else ""
        return redact(prefix + error["message"])
    if isinstance(error, str):
        return redact(error)
    return redact(response.body[:300].decode("utf-8", "replace"))


def raise_for_status(response: HttpResponse, where: str, redact: Redactor, hint_400: str = "") -> None:
    status = response.status
    if 200 <= status < 300:
        return
    message = f"{where}: HTTP {status}: {error_text(response, redact)}"
    if status in (401, 403):
        raise AuthError(message + " (check the API key)")
    if status in RETRYABLE_STATUS:
        retry_after = response.headers.get("retry-after")
        if retry_after and retry_after.strip().isdigit():
            message += f" (retry after {retry_after.strip()} s)"
        raise ProviderError(message, retryable=True)
    if status == 400 and hint_400:
        message += f" ({hint_400})"
    raise ProviderError(message, retryable=False)


def base_headers(extra: Mapping[str, str]) -> dict[str, str]:
    return {"User-Agent": USER_AGENT, "Accept": "application/json", **extra}


def require_base_url(cfg: TextConfig) -> str:
    if not cfg.base_url:
        raise ConfigError(f"text method {cfg.method!r} needs base_url")
    return cfg.base_url.rstrip("/")


def host_of(url: str) -> str:
    return urllib.parse.urlsplit(url).hostname or url


def int_or_zero(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


@dataclass(frozen=True)
class CheckResult:
    """The answer of a "Test" check. `key_checked` is False when the server answered but may ignore keys."""

    message: str
    key_checked: bool


def stop_warning(task: str, reason: str | None, max_tokens: int, length_reason: str, normal: tuple) -> str | None:
    """A warning when the model did not end normally (cut at max_tokens, refusal, content filter)."""
    if reason in normal:
        return None
    if reason == length_reason:
        return f"{task}: the answer stopped at max_tokens ({max_tokens}); raise max_output_tokens if this happens again"
    return f"{task}: the model ended with stop reason {reason!r}"
