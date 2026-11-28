"""Retention of radio files (spec 4.6): section WAVs and voice.wav go `keep_wav_days` after a good mix, and
`cache/tts` entries go after `cache_days`.

`episode.mp3`, `episode.json` and `script.json` are always kept. A run without `episode.json` (a radio job that
failed) keeps its section WAVs, so "Try again" can link them again; they are small hard links into the cache.
"""

import datetime as dt
import json
from dataclasses import dataclass
from pathlib import Path

from news_digest.config import Config
from news_digest.store.runs import RUN_ID
from news_digest.tts.cache import TtsCache


@dataclass(frozen=True)
class Pruned:
    wav_runs: int  # runs whose section WAVs and voice.wav were deleted
    wav_files: int
    cache_entries: int


def prune(cfg: Config, now: dt.datetime) -> Pruned:
    limit = now - dt.timedelta(days=cfg.radio.keep_wav_days)
    runs_dir = cfg.data_dir / "runs"
    wav_runs = wav_files = 0
    folders = sorted(runs_dir.iterdir()) if runs_dir.is_dir() else []
    for run in folders:
        if not RUN_ID.match(run.name):
            continue
        radio = run / "radio"
        mixed = _mixed_at(radio / "episode.json")
        if mixed is None or mixed > limit:
            continue
        removed = _remove_wavs(radio)
        if removed:
            wav_runs += 1
            wav_files += removed
    cache = TtsCache(cfg.data_dir / "cache" / "tts").prune(cfg.radio.cache_days, now.timestamp())
    return Pruned(wav_runs, wav_files, cache)


def _mixed_at(path: Path) -> dt.datetime | None:
    try:
        created = json.loads(path.read_text(encoding="utf-8")).get("created_at")
        moment = dt.datetime.fromisoformat(created)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return moment if moment.tzinfo is not None else None


def _remove_wavs(radio: Path) -> int:
    removed = 0
    sections = radio / "sections"
    for wav in sorted(sections.glob("*.wav")) if sections.is_dir() else []:
        wav.unlink(missing_ok=True)
        removed += 1
    voice = radio / "voice.wav"
    if voice.is_file():
        voice.unlink()
        removed += 1
    if sections.is_dir() and not any(sections.iterdir()):
        sections.rmdir()
    return removed
