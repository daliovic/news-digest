"""Run the app on a copy of the synthetic fixtures with FakeText, for a manual check of the run page (test only).

FakeText never calls a model, and this script is the only way to use it in a running app: the installed
`news-digest` command has no setting, flag or variable that selects it. The script is not part of the package.

    uv run python scripts/fake_run.py serve [--port N]
        Serve the fixture copy until Ctrl-C. Open the printed address, go to Run and press "Run now": the stages
        and the log update live. The digest job copies the fixture feeds (no network) and FakeText answers
        with the fixture shortlist and digest, with pauses so each stage can be seen.

    uv run --with playwright python scripts/fake_run.py screenshots <output folder>
        Start one FakeText run and save screenshots of the run page during it (at the "Write the digest" stage)
        and after it, at desktop (1280 px) and phone (390 px) width, light and dark.

    uv run --with playwright python scripts/fake_run.py radio-screenshots <output folder>
        Make one radio episode of the fixture digest from its player page (FakeText writes the script, FakeTTS
        reads sine-wave sections, the real join and mix make the MP3; ffmpeg is needed), with section 3 cut
        short so the dropped text warning shows. Saves the player page before and after, the run page after the
        job and Home with its radio card, at desktop and phone width, light and dark.

Radio jobs in `serve` work the same way: FakeTTS never calls a provider and spends no quota (the local count in
the temporary database still counts its requests).

The port is free and never 8765 (the live app). Data goes to a temporary folder that is removed at the end.
"""

import argparse
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from news_digest.config import load_config_file  # noqa: E402
from news_digest.jobs import JobRunner  # noqa: E402
from news_digest.pipeline.digest import DigestSteps, run_digest  # noqa: E402
from news_digest.radio.episode import run_radio  # noqa: E402
from news_digest.textgen.fake import FakeText  # noqa: E402
from news_digest.tts.cache import TtsCache  # noqa: E402
from news_digest.tts.fake import FakeTTS  # noqa: E402
from news_digest.web.app import serve  # noqa: E402
from tests.digest_helpers import fixture_steps, model_digest, model_shortlist  # noqa: E402
from tests.radio_helpers import script_answer  # noqa: E402
from tests.web_data import make_data_dir  # noqa: E402

RESERVED_PORT = 8765  # the live app
PAUSE_S = {"fetch": 3.0, "shortlist": 3.0, "read": 2.0, "digest": 8.0}
WIDTHS = {"desktop": (1280, 900), "phone": (390, 844)}
SCHEMES = ("light", "dark")


def pause(seconds: float, cancel: threading.Event) -> None:
    cancel.wait(seconds)


def slow_answer(data: dict, seconds: float):
    def answer(request):
        time.sleep(seconds)
        return data

    return answer


def fake_digest_job(cfg, run_id, conn, on_event, cancel, *, window_hours, model):
    """The real pipeline with the fixture data steps and FakeText, slowed down so every stage shows."""
    steps = fixture_steps()

    def fetch(run_dir, hours, cancel_):
        on_event({"type": "detail", "detail": "FakeText demo: copying the fixture feeds (no network)"})
        pause(PAUSE_S["fetch"], cancel_)
        return steps.fetch(run_dir, hours, cancel_)

    def read_articles(run_dir, refs, cancel_):
        pause(PAUSE_S["read"], cancel_)
        return steps.read_articles(run_dir, refs, cancel_)

    fake = FakeText(
        {
            "shortlist": [slow_answer(model_shortlist(), PAUSE_S["shortlist"])],
            "digest": [slow_answer(model_digest(), PAUSE_S["digest"])],
        }
    )
    slow = DigestSteps(fetch=fetch, read_articles=read_articles, history=steps.history, feedback=steps.feedback)
    run_digest(cfg, run_id, slow, conn, on_event, cancel, window_hours=window_hours, model=model, adapter=fake)


class FakeVoice:
    """FakeTTS for the demo. The first request for section 3 is cut short (the dropped text warning shows);
    later ones (Regenerate section) read it whole. Providers made for the page's estimates send nothing."""

    def __init__(self):
        self.cut_done = False

    def __call__(self, cfg, conn):
        voice = self
        t = cfg.tts

        class DemoTTS(FakeTTS):
            def _send(self, prepared, model):
                cut = prepared.index == 2 and not voice.cut_done
                voice.cut_done = voice.cut_done or cut
                self.cut_short = {2: 0.5} if cut else {}
                return super()._send(prepared, model)

        return DemoTTS(
            conn=conn,
            cache=TtsCache(cfg.data_dir / "cache" / "tts"),
            daily_request_cap=t.daily_request_cap,
            quota_reset=t.quota_reset,
            min_interval_s=t.min_interval_s,
            prices=t.prices,
        )


def fake_radio_job(cfg, run_id, conn, on_event, cancel, *, provider, job_id, rewrite_script, section):
    """The real radio job with FakeText for the script (FakeTTS comes from FakeVoice)."""
    fake = FakeText({"radio_script": [slow_answer(script_answer(cfg, run_id), 2.0)]})
    run_radio(
        cfg,
        run_id,
        conn,
        on_event,
        cancel,
        provider=provider,
        job_id=job_id,
        rewrite_script=rewrite_script,
        section=section,
        adapter=fake,
    )


def free_port() -> int:
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port != RESERVED_PORT:
            return port


def write_config(folder: Path, port: int) -> Path:
    data_dir = make_data_dir(folder / "data")
    config = folder / "config.toml"
    config.write_text(
        f'data_dir = "{data_dir}"\ntimezone = "Africa/Tunis"\n\n[server]\nport = {port}\n\n'
        '[text]\nmodel = "sonnet"\nmodels = ["haiku", "sonnet", "opus"]\n\n'
        "[radio]\nenabled = true\n\n"
        "[tts]\nmin_interval_s = 1.0\n\n[tts.prices]\nchecked = 2026-11-28\ninput = 0.50\noutput = 9.00\n",
        encoding="utf-8",
    )
    return config


def cmd_serve(port: int, config: Path | None) -> None:
    if port == RESERVED_PORT:
        raise SystemExit("port 8765 is the live app; pick another")
    with tempfile.TemporaryDirectory() as tmp:
        path = config or write_config(Path(tmp), port)
        cfg = load_config_file(path)
        print(f"FakeText demo (no model is called), data in {cfg.data_dir}", flush=True)
        runner = JobRunner(cfg, digest_job=fake_digest_job, radio_job=fake_radio_job, tts_provider=FakeVoice())
        serve(cfg, runner=runner)


def wait_until_up(url: str, timeout_s: float = 30) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2):
                return
        except OSError:
            time.sleep(0.3)
    raise SystemExit(f"the app did not answer on {url}")


def shot(page, path: Path, height: int) -> None:
    # A viewport as tall as the page, so the fixed sidebar spans the whole image.
    full = page.evaluate("document.documentElement.scrollHeight")
    width = page.viewport_size["width"]
    page.set_viewport_size({"width": width, "height": max(height, full)})
    page.screenshot(path=str(path))
    page.set_viewport_size({"width": width, "height": height})
    print(path, flush=True)


def cmd_screenshots(out_dir: Path) -> None:
    from playwright.sync_api import sync_playwright

    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        port = free_port()
        config = write_config(Path(tmp), port)
        base = f"http://127.0.0.1:{port}"
        app = subprocess.Popen(
            [sys.executable, __file__, "serve", "--port", str(port), "--config", str(config)],
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            wait_until_up(base + "/")
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                pages = {}
                for scheme in SCHEMES:
                    for width_name, (width, height) in WIDTHS.items():
                        ctx = browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme)
                        pages[(width_name, scheme)] = (ctx.new_page(), height)
                first, _ = pages[("desktop", "light")]
                first.goto(base + "/jobs", wait_until="networkidle")
                first.click("[data-run-now]")
                first.wait_for_url("**/jobs?job=*")
                job_url = first.url
                for page, _ in pages.values():
                    if page is not first:
                        page.goto(job_url)
                live = '.stage.is-current[data-stage="digest"]'
                for page, _ in pages.values():
                    page.wait_for_selector(live, timeout=30_000)
                for (width_name, scheme), (page, height) in pages.items():
                    shot(page, out_dir / f"run-during-{width_name}-{scheme}.png", height)
                for page, _ in pages.values():
                    page.wait_for_selector('[data-job][data-status="ok"]', timeout=60_000)
                for (width_name, scheme), (page, height) in pages.items():
                    shot(page, out_dir / f"run-after-{width_name}-{scheme}.png", height)
                browser.close()
        finally:
            app.terminate()
            try:
                app.wait(timeout=30)
            except subprocess.TimeoutExpired:
                app.kill()
                app.wait()


def cmd_radio_screenshots(out_dir: Path) -> None:
    from playwright.sync_api import sync_playwright

    from tests.web_data import V2_RUN

    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        port = free_port()
        config = write_config(Path(tmp), port)
        base = f"http://127.0.0.1:{port}"
        app = subprocess.Popen(
            [sys.executable, __file__, "serve", "--port", str(port), "--config", str(config)],
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            wait_until_up(base + "/")
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                pages = {}
                for scheme in SCHEMES:
                    for width_name, (width, height) in WIDTHS.items():
                        ctx = browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme)
                        pages[(width_name, scheme)] = (ctx.new_page(), height)
                player = f"{base}/r/{V2_RUN}/radio"
                for (width_name, scheme), (page, height) in pages.items():
                    page.goto(player, wait_until="networkidle")
                    shot(page, out_dir / f"radio-before-{width_name}-{scheme}.png", height)
                first, _ = pages[("desktop", "light")]
                first.click("form[action='/api/jobs'] button[type=submit]")
                first.wait_for_url("**/jobs?job=*")
                first.wait_for_selector('[data-job][data-status="ok"]', timeout=120_000)
                job_url = first.url
                for (width_name, scheme), (page, height) in pages.items():
                    page.goto(job_url, wait_until="networkidle")
                    shot(page, out_dir / f"radio-job-{width_name}-{scheme}.png", height)
                for (width_name, scheme), (page, height) in pages.items():
                    page.goto(player, wait_until="networkidle")
                    page.evaluate("document.querySelector('[data-audio]').currentTime = 19")
                    page.wait_for_timeout(300)
                    shot(page, out_dir / f"radio-player-{width_name}-{scheme}.png", height)
                for (width_name, scheme), (page, height) in pages.items():
                    page.goto(base + "/", wait_until="networkidle")
                    shot(page, out_dir / f"radio-home-{width_name}-{scheme}.png", height)
                browser.close()
        finally:
            app.terminate()
            try:
                app.wait(timeout=30)
            except subprocess.TimeoutExpired:
                app.kill()
                app.wait()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=0)
    s.add_argument("--config", type=Path, help=argparse.SUPPRESS)  # used by `screenshots`
    shots = sub.add_parser("screenshots")
    shots.add_argument("out_dir", type=Path)
    radio_shots = sub.add_parser("radio-screenshots")
    radio_shots.add_argument("out_dir", type=Path)
    args = parser.parse_args()
    if args.command == "serve":
        cmd_serve(args.port or free_port(), args.config)
    elif args.command == "radio-screenshots":
        cmd_radio_screenshots(args.out_dir)
    else:
        cmd_screenshots(args.out_dir)


if __name__ == "__main__":
    main()
