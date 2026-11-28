"""Text to speech: one interface for every TTS provider (architecture section 3.7)."""

import sqlite3
from collections.abc import Mapping
from pathlib import Path

from ..config import Config
from .base import Clock, ConfigError, TtsProvider, read_api_key
from .cache import TtsCache
from .http import HttpClient


def create_provider(
    cfg: Config,
    conn: sqlite3.Connection,
    *,
    http: HttpClient | None = None,
    clock: Clock | None = None,
    environ: Mapping[str, str] | None = None,
) -> TtsProvider:
    """The provider named in `[tts] provider`, with its key, quota counter and cache. Sends nothing."""
    t = cfg.tts
    common = {
        "model": t.model,
        "conn": conn,
        "cache": TtsCache(Path(cfg.data_dir) / "cache" / "tts"),
        "daily_request_cap": t.daily_request_cap,
        "quota_reset": t.quota_reset,
        "min_interval_s": t.min_interval_s,
        "prices": t.prices,
        "clock": clock,
    }
    key = read_api_key(t.api_key_file, t.api_key_env, environ)
    if t.provider == "gemini":
        from .gemini import GeminiTts

        return GeminiTts(api_key=key, base_url=t.base_url, http=http, **common)
    if t.provider == "openai_compat":
        from .openai_compat import OpenAICompatTts

        if not t.base_url:
            raise ConfigError("tts.base_url is required for openai_compat")
        return OpenAICompatTts(api_key=key, base_url=t.base_url, http=http, **common)
    raise ConfigError(f"unknown TTS provider: {t.provider}")
