"""Security rules of the web app (spec section 9, Web; architecture section 7)."""

import json
from typing import ClassVar

import pytest
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from news_digest.config import ServerConfig
from news_digest.web import app as web_app
from news_digest.web.security import (
    CSP,
    Listener,
    SecurityMiddleware,
    StartupError,
    TailscaleInfo,
    build_listeners,
    check_job_id,
    check_run_id,
    check_slug,
    detect_tailscale,
)
from tests.web_data import make_config, make_data_dir

TOKEN = "test-token-123"
LOCAL = "http://127.0.0.1:8790"
MAGIC = "box.tailnet-example.ts.net"


async def echo(request: Request) -> JSONResponse:
    body = await request.body()
    return JSONResponse({"method": request.method, "body": body.decode()})


def echo_client(listener: Listener, base_url: str = LOCAL) -> TestClient:
    inner = Starlette(routes=[Route("/api/echo", echo, methods=["GET", "POST", "PUT", "DELETE"])])
    return TestClient(SecurityMiddleware(inner, listener, TOKEN), base_url=base_url)


def off_listener() -> Listener:
    [listener] = build_listeners(ServerConfig(port=8790, local_port=8791, hosts=("mybox:8790",)))
    return listener


def tailscale_listeners(**info) -> list[Listener]:
    server = ServerConfig(port=8790, local_port=8791, remote_access="tailscale", allowed_logins=("me@example.com",))
    return build_listeners(server, TailscaleInfo(**info))


@pytest.fixture
def site(tmp_path):
    cfg = make_config(make_data_dir(tmp_path))
    [(_, app)] = web_app.listener_apps(cfg, TOKEN)
    return TestClient(app, base_url=LOCAL)


def good_post_headers(**extra):
    return {"Origin": LOCAL, "X-ND-Token": TOKEN, **extra}


# --- Host allowlist -----------------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1:9999", "localhost", "127.0.0.1", ""])
def test_bad_host_is_refused_on_get(site, host):
    r = site.get("/", headers={"Host": host})
    assert r.status_code == 403
    assert r.text.startswith("Host not allowed")


def test_bad_host_is_refused_on_post():
    client = echo_client(off_listener())
    r = client.post("/api/echo", headers={**good_post_headers(), "Host": "rebind.example:8790"})
    assert r.status_code == 403
    assert r.json() == {"error": "Host not allowed"}


@pytest.mark.parametrize("host", ["127.0.0.1:8790", "localhost:8790", "LOCALHOST:8790", "mybox:8790"])
def test_allowed_hosts_pass(host):
    r = echo_client(off_listener()).get("/api/echo", headers={"Host": host})
    assert r.status_code == 200


# --- writes: Origin and token ------------------------------------------------------------------------


def test_post_with_origin_and_token_header_passes():
    r = echo_client(off_listener()).post("/api/echo", headers=good_post_headers(), json={"a": 1})
    assert r.status_code == 200
    assert json.loads(r.json()["body"]) == {"a": 1}


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_missing_origin_is_refused_on_every_write(method):
    r = echo_client(off_listener()).request(method, "/api/echo", headers={"X-ND-Token": TOKEN})
    assert r.status_code == 403
    assert r.json() == {"error": "Origin header required"}


@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.example",
        "http://127.0.0.1:9999",
        "http://localhost:8790",
        "null",
        "file://",
        "ftp://127.0.0.1:8790",
    ],
)
def test_wrong_origin_is_refused(origin):
    r = echo_client(off_listener()).post("/api/echo", headers={"Origin": origin, "X-ND-Token": TOKEN})
    assert r.status_code == 403
    assert r.json() == {"error": "Cross-origin request"}


@pytest.mark.parametrize("token", [None, "", "wrong", TOKEN + "x"])
def test_token_header_is_checked_on_every_post(token):
    headers = {"Origin": LOCAL}
    if token is not None:
        headers["X-ND-Token"] = token
    r = echo_client(off_listener()).post("/api/echo", headers=headers, json={})
    assert r.status_code == 403
    assert "token" in r.json()["error"]


def test_form_token_passes_and_the_body_reaches_the_route():
    r = echo_client(off_listener()).post("/api/echo", headers={"Origin": LOCAL}, data={"token": TOKEN, "window": "24h"})
    assert r.status_code == 200
    assert "window=24h" in r.json()["body"]


@pytest.mark.parametrize("form", [{"window": "24h"}, {"token": "wrong"}, {"token": [TOKEN, TOKEN]}])
def test_form_without_a_single_good_token_is_refused(form):
    r = echo_client(off_listener()).post("/api/echo", headers={"Origin": LOCAL}, data=form)
    assert r.status_code == 403


def test_token_in_a_json_body_does_not_count():
    r = echo_client(off_listener()).post("/api/echo", headers={"Origin": LOCAL}, json={"token": TOKEN})
    assert r.status_code == 403


def test_huge_form_body_is_refused():
    inner = Starlette(routes=[Route("/api/echo", echo, methods=["POST"])])
    client = TestClient(SecurityMiddleware(inner, off_listener(), TOKEN, max_form_body=100), base_url=LOCAL)
    r = client.post("/api/echo", headers={"Origin": LOCAL}, data={"token": TOKEN, "x": "a" * 200})
    assert r.status_code == 413


def test_page_carries_the_token_for_writes(site):
    assert f'<meta name="nd-token" content="{TOKEN}">' in site.get("/").text


# --- remote access modes ---------------------------------------------------------------------------------


def test_off_mode_has_one_listener():
    assert [lis.name for lis in build_listeners(ServerConfig(port=8790))] == ["main"]


@pytest.mark.parametrize("header", ["Tailscale-User-Login", "Tailscale-User-Name", "Tailscale-User-Profile-Pic"])
def test_off_mode_refuses_tailscale_headers(site, header):
    r = site.get("/", headers={header: "me@example.com"})
    assert r.status_code == 403
    assert "Tailscale" in r.text


def test_tailscale_mode_has_main_and_local_listeners():
    main, local = tailscale_listeners(serve_hosts=(MAGIC, f"{MAGIC}:443"))
    assert (main.name, main.port, main.require_login) == ("main", 8790, True)
    assert (local.name, local.port, local.require_login) == ("local", 8791, False)
    assert MAGIC in main.hosts and MAGIC not in local.hosts
    assert local.hosts == {"127.0.0.1:8791", "localhost:8791"}


def test_tailscale_main_port_refuses_a_missing_login():
    main, _ = tailscale_listeners(serve_hosts=(MAGIC,))
    r = echo_client(main, f"https://{MAGIC}").get("/api/echo")
    assert r.status_code == 403
    assert "login required" in r.json()["error"]


def test_tailscale_main_port_refuses_an_unknown_login():
    main, _ = tailscale_listeners(serve_hosts=(MAGIC,))
    r = echo_client(main, f"https://{MAGIC}").get("/api/echo", headers={"Tailscale-User-Login": "other@example.com"})
    assert r.status_code == 403
    assert r.json() == {"error": "This Tailscale login is not allowed"}


def test_tailscale_main_port_serves_an_allowed_login():
    main, _ = tailscale_listeners(serve_hosts=(MAGIC,))
    client = echo_client(main, f"https://{MAGIC}")
    login = {"Tailscale-User-Login": "me@example.com"}
    assert client.get("/api/echo", headers=login).status_code == 200
    post = client.post("/api/echo", headers={**login, "Origin": f"https://{MAGIC}", "X-ND-Token": TOKEN})
    assert post.status_code == 200


def test_tailscale_main_port_refuses_a_host_that_serve_does_not_use():
    main, _ = tailscale_listeners(serve_hosts=(MAGIC,))
    r = echo_client(main, "https://other.tailnet-example.ts.net").get(
        "/api/echo", headers={"Tailscale-User-Login": "me@example.com"}
    )
    assert r.status_code == 403


def test_tailscale_local_port_serves_without_login_and_refuses_tailscale_headers():
    _, local = tailscale_listeners(serve_hosts=(MAGIC,))
    client = echo_client(local, "http://127.0.0.1:8791")
    assert client.get("/api/echo").status_code == 200
    r = client.get("/api/echo", headers={"Tailscale-User-Login": "me@example.com"})
    assert r.status_code == 403
    assert client.get("/api/echo", headers={"Host": "127.0.0.1:8790"}).status_code == 403


def test_owner_is_allowed_when_allowed_logins_is_empty():
    server = ServerConfig(port=8790, local_port=8791, remote_access="tailscale")
    main, _ = build_listeners(server, TailscaleInfo(owner="owner@example.com"))
    assert main.allowed_logins == {"owner@example.com"}


def test_start_fails_in_tailscale_mode_without_owner_or_allowlist():
    server = ServerConfig(port=8790, local_port=8791, remote_access="tailscale")
    with pytest.raises(StartupError, match="allowed_logins"):
        build_listeners(server, TailscaleInfo(owner=None))


def test_serve_fails_before_writing_anything_without_owner_or_allowlist(tmp_path, monkeypatch):
    cfg = make_config(tmp_path / "data", remote_access="tailscale")
    monkeypatch.setattr(web_app, "detect_tailscale", lambda port: TailscaleInfo())
    with pytest.raises(StartupError):
        web_app.serve(cfg)
    assert not (tmp_path / "data").exists()


def fake_tailscale(status=None, serve=None):
    def run(args):
        if args[0] == "status":
            return json.dumps(status) if status is not None else None
        return json.dumps(serve) if serve is not None else None

    return run


def test_detect_tailscale_reads_owner_and_serve_hosts():
    status = {"Self": {"UserID": 7}, "User": {"7": {"LoginName": "owner@example.com"}}}
    serve = {
        "TCP": {"443": {"HTTPS": True}, "10000": {"HTTPS": True}},
        "Web": {
            f"{MAGIC}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8790"}}},
            f"{MAGIC}:10000": {"Handlers": {"/": {"Proxy": "http://localhost:8790"}}},
            f"{MAGIC}:8443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}},
        },
    }
    info = detect_tailscale(8790, run=fake_tailscale(status, serve))
    assert info.owner == "owner@example.com"
    assert set(info.serve_hosts) == {f"{MAGIC}:443", MAGIC, f"{MAGIC}:10000"}


def test_detect_tailscale_without_tailscale():
    assert detect_tailscale(8790, run=fake_tailscale()) == TailscaleInfo()
    assert detect_tailscale(8790, run=fake_tailscale({"Self": {}}, {"Web": "bad"})) == TailscaleInfo()


# --- path parameters --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/r/..%2F..%2Fetc",
        "/r/...",
        "/r/2026-11-28-08000",
        "/r/2026-11-28",
        "/r/2026-11-28-0800%2F..%2F..",
        "/r/2026-11-28-0800x",
        "/story/..%2Fsecret",
        "/story/Bad_Slug",
        "/story/" + "a" * 81,
    ],
)
def test_bad_path_parameters_are_refused(site, path):
    r = site.get(path)
    assert r.status_code == 404


@pytest.mark.parametrize("value", ["..", "../2026-11-28-0800", "2026-11-28-0800/..", "", "2026-11-28-0800\n"])
def test_path_patterns_refuse_dot_dot_and_bad_values(value):
    for check in (check_run_id, check_slug, check_job_id):
        with pytest.raises(HTTPException) as exc:
            check(value)
        assert exc.value.status_code == 404


def test_path_patterns_accept_good_values():
    assert check_run_id("2026-11-28-0800") == "2026-11-28-0800"
    assert check_slug("bank-x-card-breach") == "bank-x-card-breach"
    assert check_job_id("42") == 42


def test_unknown_but_valid_run_id_is_404(site):
    assert site.get("/r/2020-01-01-0000").status_code == 404


def test_static_files_cannot_leave_the_static_folder(site):
    assert site.get("/static/..%2F..%2Fsecurity.py").status_code == 404
    assert site.get("/static/../app.py").status_code == 404


# --- headers ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/", "/r/2026-11-28-0800", "/archive", "/nope", "/static/app.css"])
def test_security_headers_are_present(site, path):
    r = site.get(path)
    assert r.headers["content-security-policy"] == CSP
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["referrer-policy"] == "same-origin"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_security_headers_are_on_refusals_too(site):
    r = site.get("/", headers={"Host": "evil.example"})
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["content-security-policy"] == CSP


def test_csp_has_no_inline_scripts_or_styles():
    assert "unsafe-inline" not in CSP and "unsafe-eval" not in CSP
    assert "frame-ancestors 'none'" in CSP


@pytest.mark.parametrize("path", ["/", "/r/2026-11-28-0800", "/r/2026-11-23-0800", "/archive", "/settings", "/about"])
def test_pages_have_no_inline_script_or_style(site, path):
    html = site.get(path).text
    assert "<script>" not in html and "style=" not in html and "<style" not in html
    assert "onclick" not in html.lower()


def test_pages_are_not_cached_but_static_files_may_be(site):
    assert site.get("/").headers["cache-control"] == "no-store"
    assert "no-store" not in site.get("/static/app.css").headers.get("cache-control", "")


class _FakeServer:
    started: ClassVar[list["_FakeServer"]] = []

    def __init__(self, config):
        self.config = config
        self.should_exit = False
        self.force_exit = False

    async def serve(self):
        _FakeServer.started.append(self)


def _serve_with_fakes(monkeypatch, cfg, tailscale=None):
    configs = []

    def fake_config(app, **kwargs):
        configs.append({"app": app, **kwargs})
        return configs[-1]

    _FakeServer.started = []
    monkeypatch.setattr(web_app.uvicorn, "Config", fake_config)
    monkeypatch.setattr(web_app, "_ListenerServer", _FakeServer)
    web_app.serve(cfg, tailscale=tailscale)
    assert len(_FakeServer.started) == len(configs)
    return configs


def test_serve_off_mode_starts_one_listener_on_loopback(tmp_path, monkeypatch):
    cfg = make_config(tmp_path / "data", port=8790, local_port=8791)
    [main] = _serve_with_fakes(monkeypatch, cfg)
    assert (main["host"], main["port"]) == ("127.0.0.1", 8790)
    assert main["proxy_headers"] is False and main["workers"] == 1
    assert isinstance(main["app"], SecurityMiddleware) and main["app"].listener.name == "main"
    assert (tmp_path / "data" / "app.db").is_file()  # migrations ran before serving


def test_serve_tailscale_mode_starts_main_and_local_listeners_on_loopback(tmp_path, monkeypatch):
    cfg = make_config(tmp_path / "data", port=8790, local_port=8791, remote_access="tailscale")
    configs = _serve_with_fakes(monkeypatch, cfg, TailscaleInfo(owner="me@example.com", serve_hosts=(MAGIC,)))
    assert [(c["host"], c["port"]) for c in configs] == [("127.0.0.1", 8790), ("127.0.0.1", 8791)]
    main, local = (c["app"].listener for c in configs)
    assert main.require_login and MAGIC in main.hosts
    assert not local.require_login and local.hosts == {"127.0.0.1:8791", "localhost:8791"}


def test_tailscale_mode_never_sends_hsts():
    main, local = tailscale_listeners(serve_hosts=(MAGIC,))
    r = echo_client(main, f"https://{MAGIC}").get("/api/echo", headers={"Tailscale-User-Login": "me@example.com"})
    assert r.status_code == 200 and "strict-transport-security" not in r.headers
    assert "strict-transport-security" not in echo_client(local).get("/api/echo").headers
