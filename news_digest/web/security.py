"""Security layer of the web app (architecture section 7).

Every request goes through `SecurityMiddleware`, one instance per listener:

- Host allowlist on every request (GET included), against DNS rebinding. Any other `Host` gets 403.
- `remote_access = "off"`: one listener on 127.0.0.1:<port>. A request that carries Tailscale headers is refused.
- `remote_access = "tailscale"`: the main listener (the port `tailscale serve` points to) needs
  `Tailscale-User-Login` with an allowed login on every request. A second listener on 127.0.0.1:<local_port>
  serves the browser on the same machine without the header, and refuses Tailscale headers.
- `remote_access = "login"`: one listener on `[server] bind`:<port> (behind a reverse proxy). Every request but
  the public paths (`/login`, `/healthz`, `/manifest.webmanifest`, `/static/`) needs a valid session cookie
  (`web/auth.py`): a page without one is sent to /login, anything else gets 401. Tailscale headers are ignored
  there (nothing trusts them).
- Writes (every method other than GET and HEAD) need an `Origin` that is present and matches the request's
  allowed `Host`, and the write token (`X-ND-Token` header or `token` form field): the per-start token in "off"
  and "tailscale" modes, the session's own token in login mode. `POST /login` has no session yet, so it needs
  only the Origin.
- Every response gets the security headers (CSP without inline scripts or styles, no framing, same-origin
  referrer, no MIME sniffing). In login mode a request that came over HTTPS (the request scheme, or
  `X-Forwarded-Proto` from a trusted proxy) also gets `Strict-Transport-Security`; plain HTTP never does.
- Path parameters are checked against strict patterns (`check_run_id`, `check_slug`, `check_job_id`,
  `check_feedback_id`) before any file or database access.
"""

import json
import re
import secrets
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

from starlette.exceptions import HTTPException

from news_digest.accounts import csrf_token
from news_digest.config import ServerConfig
from news_digest.radio import SECTION_ID
from news_digest.web.auth import (
    COOKIE_SCOPE_KEY,
    CSRF_SCOPE_KEY,
    SESSION_SCOPE_KEY,
    Gate,
    is_https,
    is_public,
    login_redirect,
)

RUN_ID = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{4}$")
SLUG = re.compile(r"^[a-z0-9-]{1,80}$")
JOB_ID = re.compile(r"^[1-9][0-9]{0,17}$")

TOKEN_HEADER = "x-nd-token"
TOKEN_FIELD = "token"
LOGIN_HEADER = "tailscale-user-login"
TAILSCALE_HEADER_PREFIX = "tailscale-"
SAFE_METHODS = frozenset({"GET", "HEAD"})
MAX_FORM_BODY = 2 * 1024 * 1024  # the sources editor is the largest form

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
    "connect-src 'self'; media-src 'self'; manifest-src 'self'; form-action 'self'; frame-ancestors 'none'; "
    "base-uri 'none'"
)
SECURITY_HEADERS = (
    ("content-security-policy", CSP),
    ("x-frame-options", "DENY"),
    ("referrer-policy", "same-origin"),
    ("x-content-type-options", "nosniff"),
    ("cross-origin-opener-policy", "same-origin"),
)
HSTS = ("strict-transport-security", "max-age=31536000")  # login mode over HTTPS only (one year)


class StartupError(Exception):
    """The app cannot start with this config (for example tailscale mode with no login to allow)."""


def new_token() -> str:
    return secrets.token_urlsafe(32)


# --- path parameters ---------------------------------------------------------------------------------


def check_section_id(value: str, status: int = 404) -> str:
    """A radio section id like `intro` or `work+security`, else an HTTP error with `status`."""
    if not SECTION_ID.fullmatch(value):
        raise HTTPException(status, "Bad section id")
    return value


def check_run_id(value: str) -> str:
    """The run id when it matches YYYY-MM-DD-HHMM, else a 404 (before any file access)."""
    return _check(RUN_ID, value)


def check_slug(value: str) -> str:
    return _check(SLUG, value)


def check_job_id(value: str) -> int:
    return int(_check(JOB_ID, value))


def check_feedback_id(value: str) -> int:
    """A feedback event id (a positive integer, same pattern as a job id)."""
    return int(_check(JOB_ID, value))


def check_proposal_id(value: str) -> int:
    """A source proposal id (a positive integer, same pattern as a job id)."""
    return int(_check(JOB_ID, value))


def _check(pattern: re.Pattern, value: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise HTTPException(404, "Not found")
    return value


# --- Tailscale ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TailscaleInfo:
    """What `tailscale status --json` and `tailscale serve status --json` say about this machine."""

    owner: str | None = None  # login of the tailnet user who owns this machine
    serve_hosts: tuple[str, ...] = ()  # Host values that `tailscale serve` uses for our port


Runner = Callable[[list[str]], str | None]


def _run_tailscale(args: list[str]) -> str | None:
    try:
        out = subprocess.run(["tailscale", *args], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def detect_tailscale(port: int, run: Runner = _run_tailscale) -> TailscaleInfo:
    """Find the owner login and the MagicDNS host names that `tailscale serve` points at 127.0.0.1:<port>."""
    return TailscaleInfo(owner=_owner(run(["status", "--json"])), serve_hosts=_serve_hosts(run, port))


def _owner(status_json: str | None) -> str | None:
    try:
        data = json.loads(status_json or "")
        login = data["User"][str(data["Self"]["UserID"])]["LoginName"]
    except (ValueError, KeyError, TypeError):
        return None
    return login if isinstance(login, str) and login else None


def _serve_hosts(run: Runner, port: int) -> tuple[str, ...]:
    try:
        data = json.loads(run(["serve", "status", "--json"]) or "")
        web = data.get("Web") or {}
    except (ValueError, AttributeError):
        return ()
    hosts: list[str] = []
    for host_port, entry in web.items() if isinstance(web, dict) else ():
        handlers = entry.get("Handlers") if isinstance(entry, dict) else None
        if not isinstance(handlers, dict) or not isinstance(host_port, str):
            continue
        if not any(_proxies_to(h, port) for h in handlers.values()):
            continue
        name, _, served_port = host_port.rpartition(":")
        if not name:
            continue
        hosts.append(host_port.lower())
        if served_port == "443":  # browsers leave the default HTTPS port out of the Host header
            hosts.append(name.lower())
    return tuple(dict.fromkeys(hosts))


def _proxies_to(handler: Any, port: int) -> bool:
    target = handler.get("Proxy") if isinstance(handler, dict) else None
    if not isinstance(target, str):
        return False
    netloc = urlsplit(target if "://" in target else f"http://{target}").netloc.lower()
    return netloc in {f"127.0.0.1:{port}", f"localhost:{port}"}


# --- listeners -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Listener:
    """One address the app listens on and the rules for requests that reach it. Only login mode listens on
    another address than 127.0.0.1 (`[server] bind`)."""

    name: str  # "main" or "local"
    port: int
    hosts: frozenset[str]
    require_login: bool = False  # Tailscale login header
    allowed_logins: frozenset[str] = field(default_factory=frozenset)
    require_session: bool = False  # login mode: the app's own login
    bind: str = "127.0.0.1"

    @property
    def refuse_tailscale_headers(self) -> bool:
        return not self.require_login and not self.require_session


def build_listeners(server: ServerConfig, tailscale: TailscaleInfo | None = None) -> list[Listener]:
    """The listeners for `[server]`. Tailscale mode needs `tailscale` (from `detect_tailscale`)."""
    extra = tuple(h.lower() for h in server.hosts)
    if server.remote_access == "off":
        return [Listener("main", server.port, _local_hosts(server.port, extra))]
    if server.remote_access == "login":
        hosts = _local_hosts(server.port, extra)
        return [Listener("main", server.port, hosts, require_session=True, bind=server.bind)]
    info = tailscale or TailscaleInfo()
    logins = frozenset(server.allowed_logins) or (frozenset({info.owner}) if info.owner else frozenset())
    if not logins:
        raise StartupError(
            'remote_access is "tailscale" but [server] allowed_logins is empty and the tailnet owner could not '
            "be detected (is Tailscale running?). Set allowed_logins in config.toml, or start Tailscale."
        )
    main_hosts = _local_hosts(server.port, extra) | frozenset(info.serve_hosts)
    return [
        Listener("main", server.port, main_hosts, require_login=True, allowed_logins=logins),
        Listener("local", server.local_port, _local_hosts(server.local_port, extra)),
    ]


def _local_hosts(port: int, extra: Iterable[str]) -> frozenset[str]:
    return frozenset({f"127.0.0.1:{port}", f"localhost:{port}", *extra})


# --- middleware ----------------------------------------------------------------------------------------


LISTENER_SCOPE_KEY = "news_digest.listener"  # the Listener a request came in on, for the handlers


def is_remote(scope: dict) -> bool:
    """Did the request come in on the Tailscale listener, the login listener (or on no known listener)? Such
    requests may read the provider form but not save it, except an admin who confirmed the password in login mode
    (architecture section 7)."""
    listener = scope.get(LISTENER_SCOPE_KEY)
    return not isinstance(listener, Listener) or listener.require_login or listener.require_session


def is_login_mode(scope: dict) -> bool:
    listener = scope.get(LISTENER_SCOPE_KEY)
    return isinstance(listener, Listener) and listener.require_session


class SecurityMiddleware:
    """Pure ASGI middleware: refuses requests that break a rule and adds the security headers. A listener that
    requires a session needs `gate` (login mode)."""

    def __init__(
        self,
        app: Any,
        listener: Listener,
        token: str,
        max_form_body: int = MAX_FORM_BODY,
        gate: Gate | None = None,
    ):
        if listener.require_session and gate is None:
            raise ValueError("a login-mode listener needs a Gate")
        self.app = app
        self.listener = listener
        self.token = token
        self.max_form_body = max_form_body
        self.gate = gate if listener.require_session else None

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":  # no websockets in this app
            await send({"type": "websocket.close", "code": 1008})
            return
        scope[LISTENER_SCOPE_KEY] = self.listener
        headers = _headers(scope)
        path = scope.get("path", "")
        hsts = self.gate is not None and is_https(scope, headers, self.gate.trusted_proxies)
        problem = self._check_request(scope, headers)
        if problem:
            await _refuse(send, path, *problem, hsts=hsts)
            return
        token_ok: Callable[[str | None], bool] = lambda given: _token_ok(given, self.token)  # noqa: E731
        cookie: str | None = None
        if self.gate is not None:
            found = await self.gate.session(headers)
            session = found[0] if found else None
            if found:
                scope[SESSION_SCOPE_KEY] = session
                scope[CSRF_SCOPE_KEY] = csrf_token(found[2])
                scope[COOKIE_SCOPE_KEY] = found[2]
                if found[1]:  # the session end moved forward: send the cookie again (rolling 30 days)
                    cookie = self.gate.set_cookie(found[2])
            if session is None and not is_public(path):
                await _unauthenticated(send, scope, path, hsts)
                return
            token_ok = session.csrf_ok if session is not None else (lambda given: False)
            if path == "/login":  # no session yet: the Origin check is the guard
                token_ok = None
        if scope["method"] not in SAFE_METHODS:
            result = await self._check_write(scope, headers, receive, token_ok)
            if isinstance(result, tuple):
                await _refuse(send, path, *result, hsts=hsts)
                return
            receive = result
        await self.app(scope, receive, _with_headers(send, path, cookie, hsts))

    def _check_request(self, scope: dict, headers: dict[str, str]) -> tuple[int, str] | None:
        host = headers.get("host", "").lower()
        if host not in self.listener.hosts:
            return 403, "Host not allowed"
        has_tailscale = any(name.startswith(TAILSCALE_HEADER_PREFIX) for name in headers)
        if self.listener.refuse_tailscale_headers and has_tailscale:
            return 403, "Tailscale headers are not accepted on this port"
        if self.listener.require_login:
            login = headers.get(LOGIN_HEADER, "")
            if not login:
                return 403, "Tailscale login required (tagged devices have no login and are refused)"
            if login not in self.listener.allowed_logins:
                return 403, "This Tailscale login is not allowed"
        return None

    async def _check_write(
        self, scope: dict, headers: dict[str, str], receive: Callable, token_ok: Callable[[str | None], bool] | None
    ) -> Any:
        """`receive` (or a replay of the read body) when the write may pass, else (status, message). `token_ok`
        None: no token is needed (only `POST /login`)."""
        origin = headers.get("origin", "")
        if not origin:
            return 403, "Origin header required"
        parts = urlsplit(origin)
        if parts.scheme not in ("http", "https") or parts.netloc.lower() != headers.get("host", "").lower():
            return 403, "Cross-origin request"
        if token_ok is None or token_ok(headers.get(TOKEN_HEADER)):
            return receive
        content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            return 403, "Missing or stale token, reload the page"
        body = await _read_body(receive, self.max_form_body)
        if body is None:
            return 413, "Request body too large"
        values = parse_qs(body.decode("latin-1"), keep_blank_values=True).get(TOKEN_FIELD, [])
        if len(values) != 1 or not token_ok(values[0]):
            return 403, "Missing or stale token, reload the page"
        return _replay(body)


def _token_ok(given: str | None, token: str) -> bool:
    return bool(given) and secrets.compare_digest(given.encode(), token.encode())


def _headers(scope: dict) -> dict[str, str]:
    """Request headers by lowercase name. A repeated Host or Origin keeps the first value."""
    out: dict[str, str] = {}
    for name, value in scope.get("headers", []):
        out.setdefault(name.decode("latin-1").lower(), value.decode("latin-1"))
    return out


async def _read_body(receive: Callable, limit: int) -> bytes | None:
    chunks, size = [], 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            break
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


def _replay(body: bytes) -> Callable:
    sent = False

    async def receive() -> dict:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


def _extra_headers(path: str, hsts: bool = False) -> list[tuple[bytes, bytes]]:
    pairs = list(SECURITY_HEADERS)
    if hsts:
        pairs.append(HSTS)
    if not path.startswith("/static/"):
        pairs.append(("cache-control", "no-store"))
    return [(k.encode(), v.encode()) for k, v in pairs]


def _with_headers(send: Callable, path: str, cookie: str | None = None, hsts: bool = False) -> Callable:
    """Adds the security headers (with HSTS when `hsts`), and `cookie` (a refreshed session cookie) when the
    response sets none."""

    async def wrapped(message: dict) -> None:
        if message["type"] == "http.response.start":
            present = {k.lower() for k, _ in message.get("headers", [])}
            extra = [(k, v) for k, v in _extra_headers(path, hsts) if k not in present]
            if cookie is not None and b"set-cookie" not in present:
                extra.append((b"set-cookie", cookie.encode("latin-1")))
            message = {**message, "headers": [*message.get("headers", []), *extra]}
        await send(message)

    return wrapped


async def _unauthenticated(send: Callable, scope: dict, path: str, hsts: bool = False) -> None:
    """No valid session: a page (GET or HEAD outside /api/) goes to /login, anything else gets 401."""
    if scope["method"] in SAFE_METHODS and not path.startswith("/api/"):
        query = scope.get("query_string", b"").decode("latin-1")
        location = login_redirect(path, query)
        headers = [(b"location", location.encode("latin-1")), (b"content-length", b"0"), *_extra_headers(path, hsts)]
        await send({"type": "http.response.start", "status": 303, "headers": headers})
        await send({"type": "http.response.body", "body": b""})
        return
    await _refuse(send, path, 401, "Log in first", hsts=hsts)


async def _refuse(send: Callable, path: str, status: int, message: str, *, hsts: bool = False) -> None:
    if path.startswith("/api/"):
        body, ctype = json.dumps({"error": message}).encode(), b"application/json"
    else:
        body, ctype = (message + "\n").encode(), b"text/plain; charset=utf-8"
    headers = [(b"content-type", ctype), (b"content-length", str(len(body)).encode()), *_extra_headers(path, hsts)]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
