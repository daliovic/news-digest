"""Screenshots of the main pages on the synthetic fixtures (for review; not part of the test suite).

Run from the repo root (Playwright is not a project dependency; uv puts it in its cache):

    uv run --with playwright python scripts/screenshots.py <output folder> [--pages home,digest,archive,settings]
        [--press-feedback]

Playwright needs its Chromium build (`uv run --with playwright playwright install chromium`, which installs
into ~/.cache/ms-playwright, not system wide). The script copies the fixtures to a temporary data folder,
starts `news-digest serve` on a free port (never 8765), takes full-page screenshots of Home, a digest and the
archive (or the pages named in --pages) at desktop (1280 px) and phone (390 px) width in light and dark mode,
and stops the app. --press-feedback first clicks feedback buttons in the browser (through static/app.js, so the
writes pass the real token and Origin checks): More and Done on "For you" stories, Less on an area item, and
"Mute this source" on one story. The digest page then shows pressed buttons and the settings page lists them.
"""

import argparse
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright  # noqa: E402

from tests.web_data import V2_RUN, make_data_dir  # noqa: E402

PAGES = {"home": "/", "digest": f"/r/{V2_RUN}", "archive": "/archive", "settings": "/settings"}
DEFAULT_PAGES = ("home", "digest", "archive")
WIDTHS = {"desktop": (1280, 900), "phone": (390, 844)}
SCHEMES = ("light", "dark")
RESERVED_PORT = 8765  # the live app


def free_port() -> int:
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port != RESERVED_PORT:
            return port


def wait_until_up(url: str, timeout_s: float = 30) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2):
                return
        except OSError:
            time.sleep(0.3)
    raise SystemExit(f"the app did not answer on {url}")


def press_feedback(browser, base: str) -> None:
    """Click feedback buttons like a reader would, and wait for each answer of the app."""
    page = browser.new_page()
    page.goto(base + f"/r/{V2_RUN}", wait_until="networkidle")
    stories = page.locator("article.story")
    clicks = [
        stories.nth(0).locator('button[data-kind="up"]'),
        stories.nth(1).locator('button[data-kind="done"]'),
        stories.nth(2).locator('button[data-kind="down"]'),
        page.locator('.fb.compact button[data-kind="down"]').first,
        page.locator('.fb.compact button[data-kind="up"]').nth(2),
        stories.nth(2).locator("button[data-mute-source]"),
    ]
    for button in clicks:
        with page.expect_response(lambda r: r.request.method == "POST") as answer:
            button.click()
        if not answer.value.ok:
            raise SystemExit(f"a feedback click failed: HTTP {answer.value.status} {answer.value.text()}")
    page.close()


def main(out_dir: Path, pages: tuple[str, ...], feedback: bool) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        data_dir = make_data_dir(Path(tmp) / "data")
        port = free_port()
        config = Path(tmp) / "config.toml"
        config.write_text(
            f'data_dir = "{data_dir}"\ntimezone = "Africa/Tunis"\n\n[server]\nport = {port}\n\n'
            '[text]\nmodel = "sonnet"\nmodels = ["haiku", "sonnet", "opus"]\n',
            encoding="utf-8",
        )
        base = f"http://127.0.0.1:{port}"
        app = subprocess.Popen(
            [sys.executable, "-m", "news_digest", "--config", str(config), "serve"],
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            wait_until_up(base + "/")
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                if feedback:
                    press_feedback(browser, base)
                for scheme in SCHEMES:
                    for width_name, (width, height) in WIDTHS.items():
                        context = browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme)
                        page = context.new_page()
                        for name in pages:
                            path = PAGES[name]
                            page.set_viewport_size({"width": width, "height": height})
                            page.goto(base + path, wait_until="networkidle")
                            # A viewport as tall as the page, so the fixed sidebar spans the whole image.
                            full = page.evaluate("document.documentElement.scrollHeight")
                            page.set_viewport_size({"width": width, "height": max(height, full)})
                            target = out_dir / f"{name}-{width_name}-{scheme}.png"
                            page.screenshot(path=str(target))
                            print(target)
                        context.close()
                browser.close()
        finally:
            app.terminate()
            try:
                app.wait(timeout=10)
            except subprocess.TimeoutExpired:
                app.kill()
                app.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out_dir", type=Path)
    parser.add_argument("--pages", default=",".join(DEFAULT_PAGES), help=f"comma list of: {', '.join(PAGES)}")
    parser.add_argument("--press-feedback", action="store_true")
    args = parser.parse_args()
    names = tuple(n for n in args.pages.split(",") if n)
    unknown = [n for n in names if n not in PAGES]
    if unknown:
        parser.error(f"unknown page: {', '.join(unknown)}")
    main(args.out_dir, names, args.press_feedback)
