"""Shared code of the API text methods (`openai_compat`, `anthropic_compat`, task T2.3).

- `Transport`: one HTTP request with a total timeout and a cancel flag. `HttpTransport` is the real one (standard
  library `http.client`); tests give a fake transport with recorded responses, so tests never use the network.
- `load_key()`: the API key from the environment variable named in `api_key_env`, else the saved key named by
  `api_key_name` (keystore.py), else `api_key_file`.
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
SAMPLE_BYTES = 64 * 1024  # body bytes redacted before a message is cut to MAX_MESSAGE_CHARS
CHECK_TIMEOUT_S = 30  # the "Test" checks never wait longer than this
POLL_S = 0.2  # how often a waiting request looks at the cancel flag
RETRYABLE_4XX = {408, 409, 425, 429}  # every status from 500 up is retryable too (529: Anthropic "overloaded")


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
        redact: "Redactor",
    ) -> HttpResponse:
        """Send one request. Raises Timeout, Cancelled, or ProviderError (retryable on a network error, not
        retryable on a request that http.client refuses). Every error text goes through `redact`."""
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
        redact: "Redactor",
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
        stopped = threading.Event()  # set by the caller on cancel or timeout

        def run() -> None:
            try:
                # Connect first: a cancel or timeout during DNS, TCP or TLS cannot shut a socket that does not
                # exist yet, so the request is only sent when the caller is still waiting.
                conn.connect()
                if stopped.is_set():
                    conn.close()
                    return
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
                stopped.set()
                _abort(conn)
            else:
                conn.close()
        error = outcome.get("error")
        if error is not None:
            if isinstance(error, TimeoutError):
                raise Timeout(f"{host}: no answer after {timeout_s:g} s") from None
            text = redact(f"{type(error).__name__}: {error}")
            if isinstance(error, ValueError):  # http.client refused the request (bad header or URL)
                raise ProviderError(f"{host}: the request is not valid ({text})", retryable=False) from None
            raise ProviderError(f"{host}: network error ({text})", retryable=True) from None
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

    The variable named in `api_key_env` wins when it is set and not empty. Otherwise the key comes from the saved
    key (`api_key_name`), else from `api_key_file`. Errors name the variable, the entry or the file, never the
    value.
    """
    if cfg.api_key_typed:  # the Settings "Test" of the form values: in memory only (config.TextConfig)
        return _checked_key(cfg.api_key_typed.strip(), "the API key typed in the form")
    env = os.environ if environ is None else environ
    if cfg.api_key_env:
        value = env.get(cfg.api_key_env, "").strip()
        if value:
            return _checked_key(value, f"the environment variable {cfg.api_key_env} (api_key_env)")
        if cfg.api_key_file is None and cfg.api_key_saved is None:
            raise ConfigError(f"the environment variable {cfg.api_key_env} (api_key_env) is not set")
    if cfg.api_key_saved is not None:
        from news_digest import keystore

        try:
            return keystore.read_key(cfg.api_key_saved, env)
        except keystore.KeyStoreError as e:
            raise ConfigError(str(e)) from None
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
    return _checked_key(value, f"the key file {path} (api_key_file)")


def _checked_key(value: str, source: str) -> str:
    """A key may only hold printable ASCII without spaces, so it can never break or leak through a header."""
    if not all("!" <= c <= "~" for c in value):
        raise ConfigError(f"{source} must hold only the key, on one line, in printable ASCII without spaces")
    return value


class Redactor:
    """Removes the key from a provider message, and cuts long messages."""

    def __init__(self, key: str | None):
        # The key as is, and as Python escapes it in a repr (http.client shows a bad header as bytes).
        forms = {key, repr(key)[1:-1], repr(key.encode("utf-8"))[2:-1]} if key else set()
        self._forms = sorted(forms, key=len, reverse=True)

    def __call__(self, text: str) -> str:
        for form in self._forms:
            text = text.replace(form, "[key]")
        text = " ".join(text.split())
        return text if len(text) <= MAX_MESSAGE_CHARS else text[: MAX_MESSAGE_CHARS - 3] + "..."


def json_body(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def body_sample(response: HttpResponse, redact: Redactor) -> str:
    """The start of a body for a message. Redact first, then cut (the Redactor cuts), so a key that crosses the
    cut is still removed."""
    return redact(response.body[:SAMPLE_BYTES].decode("utf-8", "replace"))


def parse_json(response: HttpResponse, where: str, redact: Redactor) -> Any:
    try:
        return json.loads(response.body.decode("utf-8"))
    except (UnicodeError, ValueError):
        sample = body_sample(response, redact)
        raise ProviderError(
            f"{where}: the answer is not JSON (HTTP {response.status}): {sample}", retryable=False
        ) from None


def error_text(response: HttpResponse, redact: Redactor) -> str:
    """The provider's error message: `error.message` (OpenAI and Anthropic shape), else the start of the body."""
    try:
        data = json.loads(response.body.decode("utf-8"))
    except (UnicodeError, ValueError):
        return body_sample(response, redact)
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        kind = error.get("type")
        prefix = f"{kind}: " if isinstance(kind, str) and kind else ""
        return redact(prefix + error["message"])
    if isinstance(error, str):
        return redact(error)
    return body_sample(response, redact)


def raise_for_status(response: HttpResponse, where: str, redact: Redactor, hint_400: str = "") -> None:
    status = response.status
    if 200 <= status < 300:
        return
    message = f"{where}: HTTP {status}: {error_text(response, redact)}"
    if status in (401, 403):
        raise AuthError(message + " (check the API key)")
    if status >= 500 or status in RETRYABLE_4XX:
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


def answered_model(data: Any, redact: "Redactor") -> str | None:
    """The `model` field of an API answer, cut to one short line, or None. A router may name another model than
    the one asked for (a combo fallback), so the run log shows it."""
    model = data.get("model") if isinstance(data, dict) else None
    if not isinstance(model, str) or not model.strip():
        return None
    return redact(" ".join(model.split()))[:200]


def answered_detail(model: str | None, asked: str, usage: Any) -> str:
    """The "model answered" detail line, with the model the answer named."""
    who = ""
    if model:
        who = f" by {model}" + ("" if model == asked else f" (asked for {asked})")
    return f"model answered{who} ({usage.input_tokens} input tokens, {usage.output_tokens} output tokens)"


def host_of(url: str) -> str:
    return urllib.parse.urlsplit(url).hostname or url


def int_or_zero(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


@dataclass(frozen=True)
class CheckResult:
    """The answer of a "Test" check. `key_checked` is False when the server answered but may ignore keys."""

    message: str
    key_checked: bool


def stop_warning(
    task: str, reason: str | None, max_tokens: int, length_reason: str, normal: tuple, field: str = "max_tokens"
) -> str | None:
    """A warning when the model did not end normally (cut at the token limit, refusal, content filter)."""
    if reason in normal:
        return None
    if reason == length_reason:
        return f"{task}: the answer stopped at {field} ({max_tokens}); raise max_output_tokens if this happens again"
    return f"{task}: the model ended with stop reason {reason!r}"


def no_room_message(where: str, field: str, max_tokens: int) -> str:
    """An empty answer cut at the token limit: a reasoning model used every token before it wrote the answer."""
    return f"{where}: the model used all {field} ({max_tokens}) before writing an answer; raise max_output_tokens"
