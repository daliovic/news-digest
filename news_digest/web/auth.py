"""The login of `remote_access = "login"` (architecture section 7): session cookie, login rate limit, client IP,
and the login, logout, account and confirm pages.

`SecurityMiddleware` uses a `Gate` to find the session of every request (and refuses a request without one,
except the public paths). The handlers here use the same `Gate`.

Rules:
- The session cookie is HttpOnly, SameSite=Lax, Path=/, and Secure unless `[server] secure_cookies = false`
  (local HTTP tests only; doctor warns). With Secure it is named `__Host-nd_session`, so a browser keeps it only
  for this exact host over HTTPS.
- Login failures are counted per client IP and per submitted email (5 in 15 minutes). Past the limit every try
  is refused for a while, whether the password is right or not. The error never says whether the email exists.
- The client IP is the socket peer. `X-Forwarded-For` is read only when the peer is in `[server] trusted_proxies`,
  and then the client is the last address in it that is not a trusted proxy.
"""

import ipaddress
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, quote

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request, cookie_parser
from starlette.responses import RedirectResponse, Response

from news_digest import __version__
from news_digest.accounts import (
    MAX_EMAIL,
    MAX_PASSWORD,
    SESSION_S,
    AccountError,
    Accounts,
    Session,
    csrf_token,
)
from news_digest.web.sessions_view import device_label, short_time

SECURE_COOKIE = "__Host-nd_session"
PLAIN_COOKIE = "nd_session"
SESSION_SCOPE_KEY = "news_digest.session"  # the Session of a request (login mode), for the handlers
CSRF_SCOPE_KEY = "news_digest.csrf"  # the write token of that session, for the pages
COOKIE_SCOPE_KEY = "news_digest.cookie"  # the raw session cookie value (to end it at logout or a new login)
PUBLIC_PATHS = frozenset({"/login", "/healthz", "/manifest.webmanifest"})
PUBLIC_PREFIXES = ("/static/",)
MAX_FAILURES = 5
FAILURE_WINDOW_S = 15 * 60
MAX_LIMIT_KEYS = 10_000
MAX_AUTH_FORM = 8 * 1024
GENERIC_LOGIN_ERROR = "Wrong email or password."
TOO_MANY = "Too many failed tries. Wait a few minutes, then try again."

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def is_public(path: str) -> bool:
    """Paths that need no session: the login page, the health check, the manifest and static files."""
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


# --- rate limit ------------------------------------------------------------------------------------------


class RateLimiter:
    """Failures per key in a sliding window, in memory (one process serves the app). Old keys are dropped
    first when there are too many.

    A password check takes time (argon2 in a thread), so a try is counted when it starts (`reserve`), not when it
    fails: parallel tries cannot all pass the check before any of them is counted. A good password then clears
    the keys."""

    def __init__(
        self,
        max_failures: int = MAX_FAILURES,
        window_s: float = FAILURE_WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = MAX_LIMIT_KEYS,
    ) -> None:
        self.max_failures = max_failures
        self.window_s = window_s
        self.clock = clock
        self.max_keys = max_keys
        self._failures: OrderedDict[str, list[float]] = OrderedDict()
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        times = [t for t in self._failures.get(key, ()) if now - t < self.window_s]
        if times:
            self._failures[key] = times
        else:
            self._failures.pop(key, None)
        return times

    def reserve(self, keys: Iterable[str]) -> int:
        """Start a try: 0 when it is allowed (and it is counted now, as a failure until `clear`), else the seconds
        to wait (nothing is counted). The check and the count are one step."""
        keys = tuple(keys)
        with self._lock:
            wait = self._wait_s(keys)
            if not wait:
                self._fail(keys)
            return wait

    def wait_s(self, keys: Iterable[str]) -> int:
        """Seconds until a try is allowed again for every key (0: allowed now)."""
        with self._lock:
            return self._wait_s(tuple(keys))

    def _wait_s(self, keys: tuple[str, ...]) -> int:
        now = self.clock()
        wait = 0.0
        for key in keys:
            times = self._recent(key, now)
            if len(times) >= self.max_failures:
                wait = max(wait, times[-self.max_failures] + self.window_s - now)
        return int(wait) + 1 if wait > 0 else 0

    def fail(self, keys: Iterable[str]) -> None:
        with self._lock:
            self._fail(tuple(keys))

    def _fail(self, keys: tuple[str, ...]) -> None:
        now = self.clock()
        for key in keys:
            times = self._recent(key, now)
            times.append(now)
            self._failures[key] = times
            self._failures.move_to_end(key)
        while len(self._failures) > self.max_keys:
            self._failures.popitem(last=False)

    def clear(self, keys: Iterable[str]) -> None:
        with self._lock:
            for key in keys:
                self._failures.pop(key, None)


def limit_keys(ip: str, email: str) -> tuple[str, ...]:
    return (f"ip:{ip}", f"email:{email.strip().lower()[:MAX_EMAIL]}")


# --- client IP -------------------------------------------------------------------------------------------


def parse_networks(values: Iterable[str]) -> tuple[Network, ...]:
    return tuple(ipaddress.ip_network(v, strict=False) for v in values)


def _in(address: str, networks: tuple[Network, ...]) -> bool:
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        return False
    return any(ip in net for net in networks)


def client_ip(scope: dict, headers: dict[str, str], trusted: tuple[Network, ...]) -> str:
    """The client address: the socket peer, or from `X-Forwarded-For` when the peer is a trusted proxy."""
    client = scope.get("client")
    peer = str(client[0]) if client else ""
    if not trusted or not _in(peer, trusted):
        return peer
    forwarded = [part.strip() for part in headers.get("x-forwarded-for", "").split(",") if part.strip()]
    for address in reversed(forwarded):
        if not _in(address, trusted):
            try:
                return str(ipaddress.ip_address(address))
            except ValueError:
                return peer  # a malformed entry: do not trust anything before it
    return peer


def is_https(scope: dict, headers: dict[str, str], trusted: tuple[Network, ...]) -> bool:
    """Did the browser use HTTPS? The request scheme is https, or the socket peer is a trusted proxy that sent
    `X-Forwarded-Proto: https` (its first value when a chain of proxies sent several)."""
    if scope.get("scheme") == "https":
        return True
    client = scope.get("client")
    if not trusted or not client or not _in(str(client[0]), trusted):
        return False
    return headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower() == "https"


# --- gate --------------------------------------------------------------------------------------------------


@dataclass
class Gate:
    """What login mode needs at run time: the accounts store, cookie settings, the rate limit and the proxies."""

    accounts: Accounts
    secure_cookies: bool = True
    trusted_proxies: tuple[Network, ...] = ()
    limiter: RateLimiter = field(default_factory=RateLimiter)

    @property
    def cookie_name(self) -> str:
        return SECURE_COOKIE if self.secure_cookies else PLAIN_COOKIE

    def cookie_value(self, headers: dict[str, str]) -> str | None:
        return cookie_parser(headers.get("cookie", "")).get(self.cookie_name) or None

    def set_cookie(self, token: str, max_age: int = SESSION_S) -> str:
        parts = [f"{self.cookie_name}={token}", "Path=/", f"Max-Age={max_age}", "HttpOnly", "SameSite=Lax"]
        if self.secure_cookies:
            parts.append("Secure")
        return "; ".join(parts)

    def clear_cookie(self) -> str:
        return self.set_cookie("", max_age=0)

    async def session(self, headers: dict[str, str]) -> tuple[Session, bool, str] | None:
        token = self.cookie_value(headers)
        if not token:
            return None
        found = await run_in_threadpool(self.accounts.lookup, token)
        if found is None:
            return None
        return found[0], found[1], token


def request_session(request: Request) -> Session | None:
    session = request.scope.get(SESSION_SCOPE_KEY)
    return session if isinstance(session, Session) else None


# --- forms -------------------------------------------------------------------------------------------------


async def _small_form(request: Request) -> dict[str, list[str]]:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Content-Type must be application/x-www-form-urlencoded")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_AUTH_FORM:
            raise HTTPException(413, "Request body too large")
        chunks.append(chunk)
    try:
        return parse_qs(b"".join(chunks).decode("ascii"), keep_blank_values=True, encoding="utf-8", errors="strict")
    except UnicodeError:
        raise HTTPException(400, "The form is not valid UTF-8") from None


def _one(form: dict[str, list[str]], name: str, limit: int = MAX_PASSWORD) -> str:
    values = form.get(name) or [""]
    value = values[0] if len(values) == 1 else ""
    return value[: limit + 1]


def safe_next(value: str | None, default: str = "/") -> str:
    """A local path to go to after login (never another site)."""
    if not value or not value.startswith("/") or value.startswith("//") or len(value) > 500:
        return default
    if any(c in value for c in "\\\r\n\t") or any(ord(c) < 32 for c in value):
        return default
    return value


# --- pages -------------------------------------------------------------------------------------------------


ACCOUNT_NOTES = {
    "password": "Password changed. Your other sessions were signed out.",
    "revoked": "Other sessions signed out.",
}


class AuthPages:
    """Login, logout, account and confirm handlers. `pages` is the `App` (for templates and `render`)."""

    def __init__(self, pages: Any, gate: Gate) -> None:
        self.pages = pages
        self.gate = gate

    def _ip(self, request: Request) -> str:
        headers = {k.lower(): v for k, v in request.headers.items()}
        return client_ip(request.scope, headers, self.gate.trusted_proxies)

    def _login_page(
        self, request: Request, *, error: str | None = None, email: str = "", status: int = 200, nxt: str = "/"
    ) -> Response:
        response = self.pages.templates.TemplateResponse(
            request,
            "login.html",
            {
                "error": error,
                "email": email,
                "next": nxt,
                "version": __version__,
                "lang": self.pages.cfg.language,
            },
            status_code=status,
        )
        return response

    async def login_form(self, request: Request) -> Response:
        nxt = safe_next(request.query_params.get("next"))
        if request_session(request) is not None:
            return RedirectResponse(nxt, status_code=303)
        return self._login_page(request, nxt=nxt)

    async def login(self, request: Request) -> Response:
        form = await _small_form(request)
        email = _one(form, "email", MAX_EMAIL).strip()
        password = _one(form, "password")
        nxt = safe_next(_one(form, "next", 500))
        keys = limit_keys(self._ip(request), email)
        wait = self.gate.limiter.reserve(keys)  # counted before the password check (parallel tries)
        if wait:
            response = self._login_page(request, error=TOO_MANY, email=email, status=429, nxt=nxt)
            response.headers["retry-after"] = str(wait)
            return response
        user = await run_in_threadpool(self.gate.accounts.authenticate, email, password)
        if user is None:  # the try was counted by reserve()
            return self._login_page(request, error=GENERIC_LOGIN_ERROR, email=email, status=401, nxt=nxt)
        self.gate.limiter.clear(keys)
        old = request_session(request)
        if old is not None:  # a new login never keeps the old session token (no session fixation)
            await run_in_threadpool(self.gate.accounts.revoke, old.id)
        new = await run_in_threadpool(self.gate.accounts.create_session, user.id, request.headers.get("user-agent", ""))
        response = RedirectResponse(nxt, status_code=303)
        response.headers.append("set-cookie", self.gate.set_cookie(new.token))
        return response

    async def logout(self, request: Request) -> Response:
        session = request_session(request)
        if session is not None:
            await run_in_threadpool(self.gate.accounts.revoke, session.id)
        response = RedirectResponse("/login", status_code=303)
        response.headers.append("set-cookie", self.gate.clear_cookie())
        return response

    # --- account

    def _account_page(
        self, request: Request, *, status: int = 200, errors: tuple[str, ...] = (), saved: str | None = None
    ) -> Response:
        session = request_session(request)
        if session is None:  # the middleware lets no request without a session reach this page
            raise HTTPException(401, "Log in first")
        tz = self.pages.tz
        sessions = [
            {
                "id": s.id,
                "device": device_label(s.user_agent),
                "user_agent": s.user_agent,
                "started": short_time(s.created_at, tz),
                "last_used": short_time(s.last_seen, tz),
                "ends": short_time(s.expires_at, tz),
            }
            for s in self.gate.accounts.sessions_for(session.user_id)
        ]
        return self.pages.render(
            request,
            "account.html",
            "account",
            "Account",
            status=status,
            account=session,
            sessions=sessions,
            current_session=session.id,
            confirmed=self.gate.accounts.recently_confirmed(session),
            errors=errors,
            saved=saved,
        )

    async def account(self, request: Request) -> Response:
        return self._account_page(request, saved=ACCOUNT_NOTES.get(request.query_params.get("saved") or ""))

    async def _check_current(self, request: Request, session: Session, password: str) -> str | None:
        """None when `password` is the session user's password, else the error to show (rate limited like
        login)."""
        keys = limit_keys(self._ip(request), session.email)
        if self.gate.limiter.reserve(keys):  # counted before the password check (parallel tries)
            return TOO_MANY
        ok = await run_in_threadpool(self.gate.accounts.check_password, session.user_id, password)
        if not ok:
            return "The current password is wrong."
        self.gate.limiter.clear(keys)
        return None

    async def change_password(self, request: Request) -> Response:
        session = request_session(request)
        if session is None:
            raise HTTPException(401, "Log in first")
        form = await _small_form(request)
        current, new, again = _one(form, "current"), _one(form, "new"), _one(form, "again")
        if new != again:
            return self._account_page(request, status=400, errors=("The two new passwords are not the same.",))
        problem = await self._check_current(request, session, current)
        if problem:
            return self._account_page(request, status=429 if problem == TOO_MANY else 400, errors=(problem,))
        try:
            await run_in_threadpool(self.gate.accounts.change_password, session.user_id, new, session.id)
        except AccountError as e:
            return self._account_page(request, status=400, errors=(f"Not changed: {e}.",))
        await run_in_threadpool(self.gate.accounts.mark_confirmed, session.id)
        return RedirectResponse("/account?saved=password", status_code=303)

    async def revoke_others(self, request: Request) -> Response:
        session = request_session(request)
        if session is None:
            raise HTTPException(401, "Log in first")
        await run_in_threadpool(self.gate.accounts.revoke_user_sessions, session.user_id, session.id)
        return RedirectResponse("/account?saved=revoked", status_code=303)

    # --- confirm (the provider form needs the password entered in the last 10 minutes)

    def _confirm_page(self, request: Request, nxt: str, *, status: int = 200, error: str | None = None) -> Response:
        return self.pages.render(
            request, "confirm.html", "account", "Confirm password", status=status, next=nxt, error=error
        )

    async def confirm_form(self, request: Request) -> Response:
        return self._confirm_page(request, safe_next(request.query_params.get("next"), "/settings/providers"))

    async def confirm(self, request: Request) -> Response:
        session = request_session(request)
        if session is None:
            raise HTTPException(401, "Log in first")
        form = await _small_form(request)
        nxt = safe_next(_one(form, "next", 500), "/settings/providers")
        problem = await self._check_current(request, session, _one(form, "password"))
        if problem:
            status = 429 if problem == TOO_MANY else 400
            return self._confirm_page(request, nxt, status=status, error=problem.replace("current ", ""))
        await run_in_threadpool(self.gate.accounts.mark_confirmed, session.id)
        return RedirectResponse(nxt, status_code=303)


def login_redirect(path: str, query: str) -> str:
    target = path + (f"?{query}" if query else "")
    return "/login" if target == "/" else "/login?next=" + quote(target, safe="/")


__all__ = [
    "CSRF_SCOPE_KEY",
    "SESSION_SCOPE_KEY",
    "AuthPages",
    "Gate",
    "RateLimiter",
    "client_ip",
    "csrf_token",
    "is_public",
]
