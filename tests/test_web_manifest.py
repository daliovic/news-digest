"""Web app manifest and icons (add to home screen, spec section 6): route, content type, layout links, icons,
security layer and CSP. There is no service worker and no offline cache (owner decision)."""

import json
import re
import struct

import pytest
from starlette.testclient import TestClient

from news_digest.web import app as web_app
from news_digest.web.security import CSP, TailscaleInfo
from tests.web_data import make_config, make_data_dir

TOKEN = "test-token-123"
LOCAL = "http://127.0.0.1:8790"
MAGIC = "box.tailnet-example.ts.net"
LOGIN = {"Tailscale-User-Login": "me@example.com"}
ICONS = {
    "/static/icons/icon-192.png": 192,
    "/static/icons/icon-512.png": 512,
    "/static/icons/icon-maskable-512.png": 512,
    "/static/icons/apple-touch-icon.png": 180,
    "/static/icons/favicon-32.png": 32,
}
PAGES = ["/", "/archive", "/stories", "/search", "/settings", "/about", "/run", "/radio", "/nope"]


@pytest.fixture
def site(tmp_path):
    cfg = make_config(make_data_dir(tmp_path))
    [(_, app)] = web_app.listener_apps(cfg, TOKEN)
    return TestClient(app, base_url=LOCAL)


@pytest.fixture
def tailscale_main(tmp_path):
    cfg = make_config(make_data_dir(tmp_path), remote_access="tailscale", allowed_logins=["me@example.com"])
    (_, main), _ = web_app.listener_apps(cfg, TOKEN, TailscaleInfo(serve_hosts=(MAGIC,)))
    return TestClient(main, base_url=f"https://{MAGIC}")


def png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


def test_manifest_route_and_content_type(site):
    r = site.get("/manifest.webmanifest")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/manifest+json"
    assert r.headers["content-security-policy"] == CSP
    data = json.loads(r.content)
    assert data["name"] == "News Digest" and data["short_name"]
    assert (data["start_url"], data["scope"], data["display"]) == ("/", "/", "standalone")
    assert re.fullmatch(r"#[0-9a-f]{6}", data["theme_color"])
    assert re.fullmatch(r"#[0-9a-f]{6}", data["background_color"])


def test_manifest_colors_are_the_dark_background_of_the_css(site):
    css = site.get("/static/app.css").text
    dark = re.search(r"prefers-color-scheme: dark\)\s*\{[^{]*\{[^}]*?--bg: (#[0-9a-f]{6});", css).group(1)
    data = json.loads(site.get("/manifest.webmanifest").content)
    assert data["theme_color"] == data["background_color"] == dark == "#0e0e0f"


def test_manifest_icons_are_served_with_their_sizes(site):
    icons = json.loads(site.get("/manifest.webmanifest").content)["icons"]
    purposes = {}
    for icon in icons:
        r = site.get(icon["src"])
        assert r.status_code == 200, icon["src"]
        assert r.headers["content-type"] == icon["type"] == "image/png"
        width, height = png_size(r.content)
        assert icon["sizes"] == f"{width}x{height}"
        purposes.setdefault(icon["purpose"], set()).add(icon["sizes"])
    assert purposes == {"any": {"192x192", "512x512"}, "maskable": {"512x512"}}


@pytest.mark.parametrize(("path", "size"), ICONS.items())
def test_icon_files_have_the_right_size(site, path, size):
    r = site.get(path)
    assert r.status_code == 200
    assert png_size(r.content) == (size, size)


def test_icon_svg_source_is_served(site):
    r = site.get("/static/icons/icon.svg")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/svg+xml")


@pytest.mark.parametrize("path", PAGES)
def test_layout_links_the_manifest_and_icons(site, path):
    html = site.get(path).text
    head = html.split("</head>", 1)[0]
    assert '<link rel="manifest" href="/manifest.webmanifest">' in head
    assert '<meta name="theme-color" content="#ffffff" media="(prefers-color-scheme: light)">' in head
    assert '<meta name="theme-color" content="#0e0e0f" media="(prefers-color-scheme: dark)">' in head
    assert '<link rel="apple-touch-icon" href="/static/icons/apple-touch-icon.png">' in head
    assert 'href="/static/icons/icon.svg" type="image/svg+xml"' in head
    for href in re.findall(r'<link rel="(?:manifest|icon|apple-touch-icon)"[^>]* href="([^"]+)"', head):
        assert site.get(href).status_code == 200, href
    # No credentials mode: identity comes from Tailscale serve headers, not cookies (see the README).
    assert "crossorigin" not in head


def test_csp_allows_the_manifest_from_this_origin_only():
    assert "default-src 'none'" in CSP
    assert "manifest-src 'self'" in CSP
    assert "img-src 'self' data:" in CSP  # the icons


@pytest.mark.parametrize("path", ["/manifest.webmanifest", "/static/icons/icon-192.png"])
def test_manifest_and_icons_pass_the_host_allowlist(site, path):
    assert site.get(path, headers={"Host": "evil.example"}).status_code == 403


@pytest.mark.parametrize("path", ["/manifest.webmanifest", *ICONS])
def test_manifest_and_icons_need_an_allowed_tailscale_login(tailscale_main, path):
    assert tailscale_main.get(path).status_code == 403
    assert tailscale_main.get(path, headers={"Tailscale-User-Login": "other@example.com"}).status_code == 403
    assert tailscale_main.get(path, headers=LOGIN).status_code == 200


def test_no_service_worker(site):
    static = web_app.static_dir()
    names = {p.name for p in static.rglob("*")}
    assert not any(re.search(r"(^sw\.|service.?worker)", n, re.I) for n in names)
    assert "serviceWorker" not in (static / "app.js").read_text(encoding="utf-8")
    manifest = json.loads(site.get("/manifest.webmanifest").content)
    assert "serviceworker" not in manifest
    for path in PAGES:
        assert "serviceWorker" not in site.get(path).text


def test_theme_color_metas_come_before_app_js(site):
    # app.js runs in <head> and reads the theme-color metas at once, to follow a manual light or dark choice.
    head = site.get("/").text.split("</head>", 1)[0]
    assert head.rindex('name="theme-color"') < head.index('<script src="/static/app.js')
    assert 'meta[name="theme-color"]' in (web_app.static_dir() / "app.js").read_text(encoding="utf-8")
