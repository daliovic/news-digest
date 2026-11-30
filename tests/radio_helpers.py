"""Shared helpers for the radio tests: a config, a FakeText answer for radio_script and a FakeTTS factory.

Nothing here calls a model or a TTS provider: FakeText answers the script task and FakeTTS makes sine-wave
sections (tts/fake.py), through the real TTS rules (cache, quota counter, no retry, dropped text check).
"""

import dataclasses
import json
import shutil
from pathlib import Path

from news_digest.config import TtsConfig
from news_digest.radio.script import build_plan
from news_digest.textgen.fake import FakeText
from news_digest.tts.cache import TtsCache
from news_digest.tts.engine import Fallback
from news_digest.tts.fake import FakeTTS
from tests.digest_helpers import example_config
from tests.web_data import FIXTURES, V2_RUN, make_data_dir

RUN = V2_RUN
# Short English lines (no digits), a different length per section so the chapter times differ.
LINES = (
    "Good morning, here is the news of the day.",
    "Act now: a bank card breach needs a new card today.",
    "Security news: two updates are worth a look this week, both small.",
    "Work news: a framework release changes how builds run.",
    "Daily life: the city changes the bus timetable next month.",
    "Also happening around the world, in short.",
    "That was the news. Thank you for listening.",
)


def radio_config(tmp_path: Path, **radio):
    """The example config on a copy of the fixtures, with plain English radio rules and no request spacing."""
    data_dir = make_data_dir(tmp_path / "data")
    cfg = example_config(data_dir)
    r = dataclasses.replace(cfg.radio, enabled=True, language="en", script_rules="plain", **radio)
    t = dataclasses.replace(cfg.tts, min_interval_s=0.0)
    return dataclasses.replace(cfg, radio=r, tts=t)


def digest(cfg, run_id: str = RUN) -> dict:
    return json.loads((cfg.data_dir / "runs" / run_id / "digest.json").read_text(encoding="utf-8"))


def plan_ids(cfg, run_id: str = RUN) -> list[str]:
    return [p.id for p in build_plan(digest(cfg, run_id), cfg.digest.areas, cfg.radio.max_sections)]


def script_answer(cfg, run_id: str = RUN, lines: tuple[str, ...] = LINES) -> dict:
    """A valid radio_script answer for the run's plan."""
    ids = plan_ids(cfg, run_id)
    return {
        "sections": [
            {"id": sid, "lines": [{"speaker": "A", "text": lines[n % len(lines)]}]} for n, sid in enumerate(ids)
        ]
    }


def fake_text(cfg, run_id: str = RUN, count: int = 3) -> FakeText:
    return FakeText({"radio_script": [script_answer(cfg, run_id) for _ in range(count)]})


def with_fallback(cfg, **fallback):
    """`cfg` with a [tts.fallback] (FakeTTS "fake_fb", model "fake-fb-tts", no spacing) and its options."""
    fb = TtsConfig(provider="openai_compat", model="fake-fb-tts", min_interval_s=0.0, quota_reset="UTC")
    return dataclasses.replace(cfg, tts=dataclasses.replace(cfg.tts, fallback=dataclasses.replace(fb, **fallback)))


class TtsFactory:
    """Makes one FakeTTS per job (like `tts.create_provider`), with the options of the next job. With a
    [tts.fallback] in the config, the main FakeTTS gets a fallback FakeTTS named "fake_fb" (`fallback` options)."""

    def __init__(self, fallback=None, **options):
        self.options = options
        self.fallback_options = fallback or {}
        self.made: list[FakeTTS] = []
        self.fallbacks: list[FakeTTS] = []

    def __call__(self, cfg, conn) -> FakeTTS:
        fallback = None
        fb = cfg.tts.fallback
        if fb is not None:
            fb_tts = self._fake(cfg, conn, fb, provider="fake_fb", model=fb.model, **self.fallback_options)
            self.fallbacks.append(fb_tts)
            fallback = Fallback(fb_tts, fb.voice, fb.style)
        provider = self._fake(cfg, conn, cfg.tts, fallback=fallback, **self.options)
        self.made.append(provider)
        return provider

    @staticmethod
    def _fake(cfg, conn, t, **options) -> FakeTTS:
        return FakeTTS(
            conn=conn,
            cache=TtsCache(cfg.data_dir / "cache" / "tts"),
            daily_request_cap=t.daily_request_cap,
            quota_reset=t.quota_reset,
            min_interval_s=t.min_interval_s,
            prices=t.prices,
            **options,
        )

    @property
    def sent(self) -> list[str]:
        return [text for p in self.made for text in p.sent]

    @property
    def fallback_sent(self) -> list[str]:
        return [text for p in self.fallbacks for text in p.sent]


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def probe(path: Path) -> dict:
    import subprocess

    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_chapters",
            "-show_entries",
            "format=duration:format_tags",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        check=True,
    ).stdout
    return json.loads(out)


__all__ = ["FIXTURES"]
