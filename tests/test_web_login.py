"""Login mode of the web app (remote_access = "login"; architecture section 7)."""

import pytest
from starlette.testclient import TestClient

from news_digest.accounts import REAUTH_S, SESSION_S, TOUCH_EVERY_S
from news_digest.config import ServerConfig
from news_digest.web import app as web_app
from news_digest.web.auth import (
    PLAIN_COOKIE,
    SECURE_COOKIE,
    RateLimiter,
    client_ip,
    limit_keys,
    parse_networks,
    safe_next,
)
from news_digest.web.security import Listener, SecurityMiddleware, build_listeners
from tests.auth_helpers import (
    ADMIN,
    PASSWORD,
    PUBLIC,
    TOKEN,
    USER,
    Clock,
    log_in,
    login_config,
    login_site,
    page_token,
)

ORIGIN = {"Origin": PUBLIC}


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def site(tmp_path, clock):
    client, accounts, gate = login_site(tmp_path, clock=clock)
    return client, accounts, gate


@pytest.fixture
def logged_in(site):
    client, accounts, gate = site
    r = log_in(client)
    assert r.status_code == 303
    return client, accounts, gate


# --- listeners and the bind rule ----------------------------------------------------------------------------


def test_login_mode_has_one_listener_on_bind_with_its_hosts():
    server = ServerConfig(
        port=8790, local_port=8791, remote_access="login", hosts=("news.example.com",), bind="0.0.0.0"
    )
    [listener] = build_listeners(server)
    assert listener.require_session and not listener.require_login and listener.bind == "0.0.0.0"
    assert listener.port == 8790
    assert listener.hosts == {"127.0.0.1:8790", "localhost:8790", "news.example.com"}


def test_off_and_tailscale_listeners_stay_on_loopback():
    [listener] = build_listeners(ServerConfig(port=8790))
    assert listener.bind == "127.0.0.1" and not listener.require_session


def test_a_login_listener_needs_a_gate():
    listener = Listener("main", 8790, frozenset({"x"}), require_session=True)
    with pytest.raises(ValueError):
        SecurityMiddleware(lambda *a: None, listener, TOKEN)


# --- no session ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/", "/settings", "/archive", "/r/2026-11-28-0800", "/account", "/run"])
def test_pages_without_a_session_go_to_login(site, path):
    client, _, _ = site
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == ("/login" if path == "/" else f"/login?next={path}")
    assert r.text == ""


def test_query_is_kept_in_next(site):
    client, _, _ = site
    r = client.get("/search?q=bank", follow_redirects=False)
    assert r.headers["location"] == "/login?next=/search%3Fq%3Dbank"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/jobs/1"),
        ("GET", "/api/radio/estimate"),
        ("GET", "/media/2026-11-28-0800/episode.mp3"),  # not under /api/, but still no data without a session
        ("POST", "/api/feedback"),
        ("POST", "/settings/prefs"),
        ("POST", "/logout"),
    ],
)
def test_api_and_writes_without_a_session_get_401(site, method, path):
    client, _, _ = site
    r = client.request(method, path, headers={**ORIGIN, "X-ND-Token": TOKEN}, follow_redirects=False)
    if method == "GET" and not path.startswith("/api/"):
        assert r.status_code == 303  # a page-like GET goes to the login page
    else:
        assert r.status_code == 401


def test_public_paths_need_no_session(site):
    client, _, _ = site
    assert client.get("/healthz").text == "ok\n"
    assert client.get("/login").status_code == 200
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/manifest.webmanifest").status_code == 200


def test_login_page_and_errors_show_nothing_of_the_app(site):
    client, _, _ = site
    html = client.get("/login").text
    assert "Areas" not in html and 'href="/archive"' not in html and "nd-token" not in html
    r = client.get("/static/missing.css")
    assert r.status_code == 404 and r.headers["content-type"].startswith("text/plain")
    assert "Archive" not in r.text


def test_healthz_reveals_nothing(tmp_path):
    from tests.web_data import make_config, make_data_dir

    [(_, app)] = web_app.listener_apps(make_config(make_data_dir(tmp_path)), TOKEN)
    r = TestClient(app, base_url="http://127.0.0.1:8790").get("/healthz")
    assert r.status_code == 200 and r.text == "ok\n"


# --- Host and Origin stay as they are ------------------------------------------------------------------------


def test_wrong_host_is_refused_before_login(site):
    client, _, _ = site
    for path in ("/login", "/healthz", "/"):
        r = client.get(path, headers={"Host": "evil.example"})
        assert r.status_code == 403 and r.text.startswith("Host not allowed")


def test_login_post_needs_a_same_origin(site):
    client, _, _ = site
    data = {"email": ADMIN, "password": PASSWORD}
    assert client.post("/login", data=data, follow_redirects=False).status_code == 403
    r = client.post("/login", data=data, headers={"Origin": "https://evil.example"}, follow_redirects=False)
    assert r.status_code == 403
    assert "set-cookie" not in r.headers


def test_writes_need_origin_with_a_session(logged_in):
    client, _, _ = logged_in
    token = page_token(client)
    r = client.post("/api/prefs/mute", json={"kind": "topic", "value": "x"}, headers={"X-ND-Token": token})
    assert r.status_code == 403 and r.json() == {"error": "Origin header required"}


# --- login, cookie, logout ------------------------------------------------------------------------------------


def test_login_sets_a_secure_host_cookie(logged_in, site):
    client, _, _ = site
    r = log_in(client)
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"{SECURE_COOKIE}=")
    for part in ("HttpOnly", "Secure", "SameSite=Lax", "Path=/", f"Max-Age={SESSION_S}"):
        assert part in cookie
    assert "Domain" not in cookie


def test_insecure_cookie_only_when_configured(tmp_path):
    client, _, _ = login_site(tmp_path, secure_cookies=False)
    cookie = log_in(client).headers["set-cookie"]
    assert cookie.startswith(f"{PLAIN_COOKIE}=") and "Secure" not in cookie


def test_login_goes_to_next_but_never_off_site(site):
    client, _, _ = site
    assert log_in(client, next="/settings").headers["location"] == "/settings"
    for bad in ("https://evil.example/", "//evil.example/", "/\\evil.example", "settings"):
        assert log_in(client, next=bad).headers["location"] == "/"


def test_safe_next():
    assert safe_next("/r/x?y=1#a") == "/r/x?y=1#a"
    assert safe_next("/x\r\nSet-Cookie: a") == "/"
    assert safe_next(None, "/settings") == "/settings"


def test_logged_in_pages_work_and_show_account_links(logged_in):
    client, _, _ = logged_in
    html = client.get("/").text
    assert 'href="/account"' in html and 'action="/logout"' in html
    assert client.get("/account").status_code == 200
    assert client.get("/login", follow_redirects=False).headers["location"] == "/"


def test_wrong_password_unknown_email_and_disabled_user_look_the_same(site):
    client, accounts, _ = site
    accounts.set_status(USER, "disabled")
    answers = set()
    for email, password in ((ADMIN, "wrong password!"), ("nobody@example.com", PASSWORD), (USER, PASSWORD)):
        r = log_in(client, email, password)
        assert r.status_code == 401 and "set-cookie" not in r.headers
        answers.add(r.text.replace(email, "EMAIL"))
    assert len(answers) == 1
    assert "Wrong email or password." in answers.pop()


def test_logout_ends_the_session(logged_in):
    client, accounts, _ = logged_in
    token = page_token(client)
    old_cookie = client.cookies.get(SECURE_COOKIE)
    r = client.post("/logout", data={"token": token}, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303 and "Max-Age=0" in r.headers["set-cookie"]
    assert accounts.lookup(old_cookie) is None
    client.cookies.set(SECURE_COOKIE, old_cookie)
    assert client.get("/", follow_redirects=False).status_code == 303


def test_logout_needs_the_session_token(logged_in):
    client, _, _ = logged_in
    r = client.post("/logout", data={"token": TOKEN}, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 403
    assert client.get("/").status_code == 200


def test_a_new_login_replaces_the_old_session(logged_in):
    client, accounts, _ = logged_in
    first = client.cookies.get(SECURE_COOKIE)
    log_in(client)
    assert client.cookies.get(SECURE_COOKIE) != first
    assert accounts.lookup(first) is None


def test_forged_cookie_is_refused(site):
    client, _, _ = site
    client.cookies.set(SECURE_COOKIE, "made-up-session-token")
    assert client.get("/", follow_redirects=False).status_code == 303


def test_disabled_user_is_signed_out(logged_in):
    client, accounts, _ = logged_in
    accounts.set_status(ADMIN, "disabled")
    assert client.get("/", follow_redirects=False).status_code == 303


def test_expired_session_is_refused(logged_in, clock):
    client, _, _ = logged_in
    clock.advance(SESSION_S + 1)
    assert client.get("/", follow_redirects=False).status_code == 303


def test_a_used_session_rolls_its_cookie(logged_in, clock):
    client, _, _ = logged_in
    r = client.get("/")
    assert "set-cookie" not in r.headers  # used a moment ago: nothing to move
    clock.advance(TOUCH_EVERY_S + 1)
    r = client.get("/")
    assert f"Max-Age={SESSION_S}" in r.headers["set-cookie"]
    clock.advance(SESSION_S - 60)  # past the first end, inside the moved one
    assert client.get("/", follow_redirects=False).status_code == 200


# --- the write token is per session -----------------------------------------------------------------------------


def test_the_start_token_is_not_accepted_in_login_mode(logged_in):
    client, _, _ = logged_in
    r = client.post("/api/prefs/mute", json={"kind": "topic", "value": "x"}, headers={**ORIGIN, "X-ND-Token": TOKEN})
    assert r.status_code == 403
    token = page_token(client)
    assert token != TOKEN
    r = client.post("/api/prefs/mute", json={"kind": "topic", "value": "x"}, headers={**ORIGIN, "X-ND-Token": token})
    assert r.status_code == 200


def test_a_token_works_only_with_its_own_session(tmp_path):
    client, _, _ = login_site(tmp_path)
    other = TestClient(client.app, base_url=PUBLIC)
    log_in(client)
    log_in(other, USER)
    mine, theirs = page_token(client), page_token(other)
    assert mine != theirs
    body = {"kind": "topic", "value": "x"}
    r = other.post("/api/prefs/mute", json=body, headers={**ORIGIN, "X-ND-Token": mine})
    assert r.status_code == 403
    r = other.post("/settings/prefs", data={"token": mine}, headers=ORIGIN)
    assert r.status_code == 403


def test_form_token_field_works(logged_in):
    client, _, _ = logged_in
    token = page_token(client)
    r = client.post("/account/sessions/revoke-others", data={"token": token}, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303


# --- rate limit -------------------------------------------------------------------------------------------------


def test_login_rate_limit_per_account(site, clock):
    client, _, _ = site
    for _ in range(5):
        assert log_in(client, ADMIN, "wrong password!").status_code == 401
    r = log_in(client)  # the right password is refused too while blocked
    assert r.status_code == 429 and "Too many failed tries" in r.text and int(r.headers["retry-after"]) > 0
    assert "set-cookie" not in r.headers
    clock.advance(15 * 60 + 1)
    assert log_in(client).status_code == 303


def test_unknown_email_is_limited_the_same_way(site):
    client, _, _ = site
    for _ in range(5):
        log_in(client, "nobody@example.com", "wrong password!")
    assert log_in(client, "nobody@example.com", "wrong password!").status_code == 429


def test_rate_limit_per_ip_covers_other_emails(site):
    client, _, _ = site
    for i in range(5):
        log_in(client, f"guess{i}@example.com", "wrong password!")
    assert log_in(client, USER).status_code == 429


def test_rate_limiter_unit():
    clock = Clock()
    limiter = RateLimiter(max_failures=2, window_s=100, clock=clock, max_keys=3)
    keys = limit_keys("10.0.0.1", "A@B.c")
    assert keys == ("ip:10.0.0.1", "email:a@b.c")
    limiter.fail(keys)
    assert limiter.wait_s(keys) == 0
    limiter.fail(keys)
    assert 0 < limiter.wait_s(keys) <= 101
    clock.advance(101)
    assert limiter.wait_s(keys) == 0
    limiter.fail(["k1", "k2", "k3", "k4"])
    assert len(limiter._failures) == 3  # oldest keys dropped first


def test_password_change_and_confirm_are_rate_limited(logged_in):
    client, _, _ = logged_in
    token = page_token(client, "/account")
    for _ in range(5):
        r = client.post("/account/confirm", data={"token": token, "password": "wrong password!"}, headers=ORIGIN)
        assert r.status_code == 400
    r = client.post("/account/confirm", data={"token": token, "password": PASSWORD}, headers=ORIGIN)
    assert r.status_code == 429


# --- client IP behind a proxy -------------------------------------------------------------------------------------


def test_client_ip_ignores_forwarded_for_from_an_untrusted_peer():
    headers = {"x-forwarded-for": "1.2.3.4"}
    assert client_ip({"client": ("203.0.113.9", 1)}, headers, ()) == "203.0.113.9"
    trusted = parse_networks(["10.0.0.5"])
    assert client_ip({"client": ("203.0.113.9", 1)}, headers, trusted) == "203.0.113.9"


def test_client_ip_from_a_trusted_proxy():
    trusted = parse_networks(["10.0.0.0/8"])
    scope = {"client": ("10.0.0.5", 1)}
    assert client_ip(scope, {"x-forwarded-for": "1.2.3.4"}, trusted) == "1.2.3.4"
    # a client cannot hide behind a fake entry: the last address that is not a trusted proxy wins
    assert client_ip(scope, {"x-forwarded-for": "9.9.9.9, 1.2.3.4, 10.0.0.7"}, trusted) == "1.2.3.4"
    assert client_ip(scope, {"x-forwarded-for": "junk"}, trusted) == "10.0.0.5"
    assert client_ip(scope, {}, trusted) == "10.0.0.5"


def _wrong_tries(client, forwarded: str, email: str, count: int = 5) -> None:
    for _ in range(count):
        client.post(
            "/login",
            data={"email": email, "password": "wrong password!"},
            headers={**ORIGIN, "X-Forwarded-For": forwarded},
        )


def test_rate_limit_per_ip_reads_forwarded_for_only_from_a_trusted_proxy(tmp_path):
    def proxied(trusted, root):
        client, _, _ = login_site(root, trusted_proxies=trusted)
        return TestClient(client.app, base_url=PUBLIC, client=("10.0.0.5", 4000))

    # trusted proxy: each forwarded client has its own IP count
    client = proxied(["10.0.0.5"], tmp_path / "a")
    _wrong_tries(client, "198.51.100.1", "guess1@example.com")
    r = client.post(
        "/login",
        data={"email": ADMIN, "password": PASSWORD},
        headers={**ORIGIN, "X-Forwarded-For": "198.51.100.2"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    r = client.post(
        "/login",
        data={"email": ADMIN, "password": PASSWORD},
        headers={**ORIGIN, "X-Forwarded-For": "198.51.100.1"},
        follow_redirects=False,
    )
    assert r.status_code == 429

    # no trusted proxy: X-Forwarded-For is ignored, so a client cannot dodge the IP count by changing it
    client = proxied([], tmp_path / "b")
    _wrong_tries(client, "198.51.100.1", "guess1@example.com")
    r = client.post(
        "/login",
        data={"email": ADMIN, "password": PASSWORD},
        headers={**ORIGIN, "X-Forwarded-For": "198.51.100.2"},
        follow_redirects=False,
    )
    assert r.status_code == 429


# --- account page ---------------------------------------------------------------------------------------------------


def test_change_password(logged_in, tmp_path):
    client, accounts, _ = logged_in
    other = TestClient(client.app, base_url=PUBLIC)
    log_in(other)
    token = page_token(client, "/account")
    form = {"token": token, "current": PASSWORD, "new": "a new password 1", "again": "a new password 2"}
    assert client.post("/account/password", data=form, headers=ORIGIN).status_code == 400
    form["again"] = form["new"]
    form["current"] = "wrong password!"
    r = client.post("/account/password", data=form, headers=ORIGIN)
    assert r.status_code == 400 and "current password is wrong" in r.text
    form["current"] = PASSWORD
    r = client.post("/account/password", data=form, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303
    assert client.get("/").status_code == 200  # this session stays
    assert other.get("/", follow_redirects=False).status_code == 303  # the other one ended
    assert accounts.authenticate(ADMIN, "a new password 1") is not None


def test_sign_out_other_sessions(logged_in):
    client, _, _ = logged_in
    other = TestClient(client.app, base_url=PUBLIC)
    log_in(other)
    html = client.get("/account").text
    assert "(this session)" in html
    token = page_token(client, "/account")
    client.post("/account/sessions/revoke-others", data={"token": token}, headers=ORIGIN)
    assert other.get("/", follow_redirects=False).status_code == 303
    assert client.get("/").status_code == 200


def test_account_sessions_show_a_device_name_and_local_times(logged_in):
    client, _, _ = logged_in
    ua = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile"
    other = TestClient(client.app, base_url=PUBLIC, headers={"User-Agent": ua})
    log_in(other)
    html = client.get("/account").text
    assert f'<span title="{ua}">Chrome on Android</span>' in html
    # The test clock is 2027-01-15 08:00 UTC; the app time zone is Africa/Tunis (UTC+1).
    assert "Started Fri 15 Jan, 09:00" in html and "+00:00" not in html


# --- provider saves need an admin and a fresh password -------------------------------------------------------------


def test_providers_read_only_for_a_user(tmp_path):
    client, _, _ = login_site(tmp_path)
    log_in(client, USER)
    html = client.get("/settings/providers").text
    assert "Only an admin can change AI providers" in html and "data-job-edit" not in html
    token = page_token(client)
    r = client.post("/settings/providers/text", data={"token": token}, headers=ORIGIN)
    assert r.status_code == 403 and "Only an admin" in r.text


def test_providers_need_a_recent_password(logged_in, clock):
    client, _, _ = logged_in
    assert "data-providers-read-only" not in client.get("/settings/providers").text  # just logged in
    clock.advance(REAUTH_S + 1)
    html = client.get("/settings/providers").text
    assert "data-providers-read-only" in html and "/account/confirm" in html
    token = page_token(client)
    r = client.post("/settings/providers/text", data={"token": token}, headers=ORIGIN)
    assert r.status_code == 403 and "Confirm your password" in r.text
    r = client.post(
        "/account/confirm",
        data={"token": token, "password": PASSWORD, "next": "/settings/providers"},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/settings/providers"
    assert "data-providers-read-only" not in client.get("/settings/providers").text


def test_login_mode_requires_a_gate_or_makes_one(tmp_path):
    cfg = login_config(tmp_path)
    [(listener, app)] = web_app.listener_apps(cfg, TOKEN)
    assert listener.require_session and app.gate is not None
    assert app.gate.accounts.path == tmp_path / "accounts.db"


def test_off_mode_has_no_login_routes(tmp_path):
    from tests.web_data import make_config, make_data_dir

    [(_, app)] = web_app.listener_apps(make_config(make_data_dir(tmp_path)), TOKEN)
    client = TestClient(app, base_url="http://127.0.0.1:8790")
    assert client.get("/login").status_code == 404
    assert client.get("/account").status_code == 404
    assert 'action="/logout"' not in client.get("/").text


# --- parallel tries: a try is counted before the password check ------------------------------------------------


async def _raw_post(app, path: str, body: str, cookie: str = "") -> int:
    """One POST straight to the ASGI app (no client), so many can run at the same time in one event loop."""
    headers = [
        (b"host", b"news.example.com"),
        (b"origin", PUBLIC.encode()),
        (b"content-type", b"application/x-www-form-urlencoded"),
    ]
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("198.51.100.7", 4000),
        "server": ("news.example.com", 443),
    }
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body.encode(), "more_body": False}

    status = 0

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]

    await app(scope, receive, send)
    return status


def _parallel(app, path: str, body: str, cookie: str = "", count: int = 30) -> list[int]:
    import asyncio

    async def run():
        return await asyncio.gather(*(_raw_post(app, path, body, cookie) for _ in range(count)))

    return asyncio.run(run())


def test_parallel_bad_logins_are_limited_after_five(site):
    client, _, _ = site
    statuses = _parallel(client.app, "/login", f"email={ADMIN}&password=wrong+password%21")
    assert statuses.count(401) == 5 and statuses.count(429) == 25, statuses
    assert log_in(client).status_code == 429


def test_parallel_bad_confirms_are_limited_after_five(logged_in):
    client, _, _ = logged_in
    token = page_token(client, "/account")
    cookie = f"{SECURE_COOKIE}={client.cookies.get(SECURE_COOKIE)}"
    statuses = _parallel(client.app, "/account/confirm", f"token={token}&password=wrong+password%21", cookie)
    assert statuses.count(400) == 5 and statuses.count(429) == 25, statuses
    body = f"token={token}&current=wrong+password%21&new=a+new+password+1&again=a+new+password+1"
    assert set(_parallel(client.app, "/account/password", body, cookie, count=3)) == {429}


# --- Strict-Transport-Security --------------------------------------------------------------------------------


def test_hsts_only_in_login_mode_over_https(tmp_path):
    https, _, _ = login_site(tmp_path)
    for path in ("/login", "/healthz", "/"):  # public, health and a redirect to /login
        r = https.get(path, follow_redirects=False)
        assert r.headers["strict-transport-security"] == "max-age=31536000"
    assert https.get("/", headers={"Host": "evil.example"}).headers["strict-transport-security"]  # a refusal too
    plain = TestClient(https.app, base_url="http://news.example.com")
    assert "strict-transport-security" not in plain.get("/login").headers


def test_hsts_from_a_trusted_proxy_with_x_forwarded_proto(tmp_path):
    """Behind a proxy the app sees plain HTTP: only a trusted proxy's X-Forwarded-Proto says the browser used
    HTTPS. The test client's peer is "testclient", so a peer address is set by a small wrapper."""
    app = login_site(tmp_path, trusted_proxies=["10.0.0.0/8"])[0].app

    def from_peer(peer):
        async def wrapped(scope, receive, send):
            if scope["type"] == "http":
                scope = {**scope, "client": (peer, 1234)}
            await app(scope, receive, send)

        return TestClient(wrapped, base_url="http://news.example.com")

    https = {"X-Forwarded-Proto": "https"}
    assert from_peer("10.0.0.5").get("/login", headers=https).headers["strict-transport-security"]
    assert "strict-transport-security" not in from_peer("10.0.0.5").get("/login").headers
    assert "strict-transport-security" not in from_peer("203.0.113.9").get("/login", headers=https).headers
    assert (
        "strict-transport-security"
        not in from_peer("10.0.0.5").get("/login", headers={"X-Forwarded-Proto": "http"}).headers
    )


def test_no_hsts_outside_login_mode(tmp_path):
    from tests.web_data import make_config, make_data_dir

    [(_, app)] = web_app.listener_apps(make_config(make_data_dir(tmp_path)), TOKEN)
    r = TestClient(app, base_url="https://127.0.0.1:8790").get("/healthz")
    assert r.status_code == 200 and "strict-transport-security" not in r.headers
