"""Screenshots of the main pages on the synthetic fixtures (for review; not part of the test suite).

Run from the repo root (Playwright is not a project dependency; uv puts it in its cache):

    uv run --with playwright python scripts/screenshots.py <output folder>

Playwright needs its Chromium build (`uv run --with playwright playwright install chromium`, which installs
into ~/.cache/ms-playwright, not system wide). The script copies the fixtures to a temporary data folder,
starts `news-digest serve` on a free port (never 8765), takes full-page screenshots of Home, a digest and the
archive at desktop (1280 px) and phone (390 px) width in light and dark mode, and stops the app.
"""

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

PAGES = {"home": "/", "digest": f"/r/{V2_RUN}", "archive": "/runs"}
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


def main(out_dir: Path) -> None:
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
                for scheme in SCHEMES:
                    for width_name, (width, height) in WIDTHS.items():
                        context = browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme)
                        page = context.new_page()
                        for name, path in PAGES.items():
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
    if len(sys.argv) != 2:
        raise SystemExit("usage: screenshots.py <output folder>")
    main(Path(sys.argv[1]))
