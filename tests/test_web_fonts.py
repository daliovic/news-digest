"""The bundled Poppins font (self-hosted, SIL OFL 1.1): app.css loads only files that exist in static/fonts, every
weight it uses has a Latin and a Latin Extended file, and the files are served as fonts under the CSP
`font-src 'self'`, also to a visitor who is not logged in (the login page uses them)."""

import re

import pytest
from starlette.testclient import TestClient

from news_digest.web import app as web_app
from news_digest.web.security import CSP
from tests.web_data import make_config, make_data_dir

TOKEN = "test-token-123"
LOCAL = "http://127.0.0.1:8790"
WEIGHTS = ("400", "500", "600", "700")
SUBSETS = ("latin", "latin-ext")


def css() -> str:
    return (web_app.static_dir() / "app.css").read_text(encoding="utf-8")


def font_faces() -> list[str]:
    return re.findall(r"@font-face\s*\{(.*?)\}", css(), flags=re.S)


@pytest.fixture
def login_site(tmp_path):
    cfg = make_config(make_data_dir(tmp_path), remote_access="login")
    [(_, app)] = web_app.listener_apps(cfg, TOKEN)
    return TestClient(app, base_url=LOCAL)


def test_every_font_url_in_app_css_is_a_bundled_file():
    urls = re.findall(r'url\("?([^")]+)"?\)', css())
    assert urls and all(u.startswith("fonts/") for u in urls)  # same origin only, no font service
    for u in urls:
        assert (web_app.static_dir() / u).is_file(), u
    assert "@import" not in css()


def test_each_weight_has_latin_and_latin_extended_with_swap():
    faces = font_faces()
    assert len(faces) == len(WEIGHTS) * len(SUBSETS)
    for face in faces:
        assert 'font-family: "Poppins"' in face and "font-display: swap" in face and "unicode-range:" in face
    for weight in WEIGHTS:
        for subset in SUBSETS:
            name = f"poppins-{subset}-{weight}-normal.woff2"
            [face] = [f for f in faces if name in f]
            assert f"font-weight: {weight};" in face


def test_arabic_text_keeps_the_system_arabic_fonts():
    text = css()
    assert re.search(r"--font-ar: [^;]*Arabic", text) and "Poppins" not in text.split("--font-ar:", 1)[1].split(";")[0]
    assert ":lang(ar) { font-family: var(--font-ar); }" in text


def test_fonts_are_served_as_woff2_without_a_session(login_site):
    for weight in WEIGHTS:
        for subset in SUBSETS:
            r = login_site.get(f"/static/fonts/poppins-{subset}-{weight}-normal.woff2")
            assert r.status_code == 200, (subset, weight)
            assert r.headers["content-type"] == "font/woff2"
            assert r.content[:4] == b"wOF2"
    assert "font-src 'self'" in CSP


def test_the_font_license_ships_next_to_the_fonts():
    # OFL 1.1 condition 2: the copyright and license go with every copy of the fonts (wheel and Docker image
    # carry the static folder, not THIRD_PARTY.md).
    text = (web_app.static_dir() / "fonts" / "OFL.txt").read_text(encoding="utf-8")
    assert text.startswith("Copyright 2020 The Poppins Project Authors (https://github.com/itfoundry/Poppins)")
    assert "SIL OPEN FONT LICENSE Version 1.1 - 26 February 2007" in text
    assert all(part in text for part in ("PREAMBLE", "PERMISSION & CONDITIONS", "TERMINATION", "DISCLAIMER"))
