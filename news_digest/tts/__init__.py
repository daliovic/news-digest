"""Text to speech: one interface for every TTS provider (architecture section 3.7)."""

import sqlite3
from collections.abc import Mapping
from pathlib import Path

from ..config import Config, TtsConfig
from .base import Clock, ConfigError, TtsProvider, read_api_key
from .cache import TtsCache
from .engine import Fallback, SectionTts
from .http import HttpClient


def create_provider(
    cfg: Config,
    conn: sqlite3.Connection,
    *,
    http: HttpClient | None = None,
    clock: Clock | None = None,
    environ: Mapping[str, str] | None = None,
) -> TtsProvider:
    """The provider named in `[tts] provider`, with its key, quota counter and cache, and the `[tts.fallback]`
    provider when there is one (with its own key, counter and prices). Sends nothing."""
    fallback = None
    if cfg.tts.fallback is not None:
        fb = cfg.tts.fallback
        adapter = _adapter(cfg, fb, "tts.fallback", conn, http, clock, environ, None)
        fallback = Fallback(adapter, fb.voice, fb.style)
    return _adapter(cfg, cfg.tts, "tts", conn, http, clock, environ, fallback)


def _adapter(
    cfg: Config,
    t: TtsConfig,
    table: str,
    conn: sqlite3.Connection,
    http: HttpClient | None,
    clock: Clock | None,
    environ: Mapping[str, str] | None,
    fallback: Fallback | None,
) -> SectionTts:
    common = {
        "model": t.model,
        "conn": conn,
        "cache": TtsCache(Path(cfg.data_dir) / "cache" / "tts"),
        "daily_request_cap": t.daily_request_cap,
        "quota_reset": t.quota_reset,
        "min_interval_s": t.min_interval_s,
        "prices": t.prices,
        "clock": clock,
        "fallback": fallback,
    }
    key = read_api_key(t.api_key_file, t.api_key_env, environ, table, t.api_key_saved)
    if t.provider == "gemini":
        from .gemini import GeminiTts

        return GeminiTts(api_key=key, base_url=t.base_url, http=http, **common)
    if t.provider == "openai_compat":
        from .openai_compat import OpenAICompatTts

        if not t.base_url:
            raise ConfigError(f"{table}.base_url is required for openai_compat")
        return OpenAICompatTts(api_key=key, base_url=t.base_url, http=http, **common)
    raise ConfigError(f"unknown TTS provider: {t.provider}")
