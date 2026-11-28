from pathlib import Path

import pytest

from news_digest.config import parse_config
from news_digest.tts import create_provider
from news_digest.tts.base import ConfigError, read_api_key
from news_digest.tts.gemini import GeminiTts
from news_digest.tts.openai_compat import OpenAICompatTts


def config(tmp_path, tts):
    return parse_config({"data_dir": str(tmp_path / "data"), "timezone": "UTC", "tts": tts}, tmp_path / "c.toml")


def key_file(tmp_path):
    p = tmp_path / "api-key"
    p.write_text("test-key-not-real\n")
    p.chmod(0o600)
    return p


def test_default_is_gemini_flash(tmp_path, conn):
    cfg = config(tmp_path, {"api_key_file": str(key_file(tmp_path))})
    tts = create_provider(cfg, conn)
    assert isinstance(tts, GeminiTts)
    assert tts.model == "gemini-3.8-flash-tts"
    assert tts.cache.folder == Path(tmp_path / "data" / "cache" / "tts")
    assert tts.quota_status().cap == 10


def test_openai_compat(tmp_path, conn):
    cfg = config(
        tmp_path,
        {
            "provider": "openai_compat",
            "base_url": "https://openrouter.ai/api/v1",
            "model": "google/gemini-3.8-flash-tts",
            "api_key_file": str(key_file(tmp_path)),
        },
    )
    tts = create_provider(cfg, conn)
    assert isinstance(tts, OpenAICompatTts)
    assert tts.quota_reset == "UTC"


def test_missing_key_is_a_config_error(tmp_path, conn):
    with pytest.raises(ConfigError, match="not found"):
        create_provider(config(tmp_path, {"api_key_file": str(tmp_path / "nope")}), conn)
    with pytest.raises(ConfigError, match="no TTS key"):
        create_provider(config(tmp_path, {}), conn)


def test_env_overrides_the_key_file(tmp_path):
    assert read_api_key(tmp_path / "nope", "GEMINI_KEY", {"GEMINI_KEY": " from-env "}) == "from-env"
    p = key_file(tmp_path)
    assert read_api_key(p, "GEMINI_KEY", {}) == "test-key-not-real"
    empty = tmp_path / "empty"
    empty.write_text("\n")
    with pytest.raises(ConfigError, match="empty"):
        read_api_key(empty, None, {})


@pytest.mark.parametrize("bad", ["abc\nSECRET", "abc SECRET", "abc\x00SECRET", "abcSECRÉT"])
def test_key_with_space_or_control_character_is_refused_without_the_value(tmp_path, bad):
    p = tmp_path / "api-key"
    p.write_text(bad, encoding="utf-8")
    with pytest.raises(ConfigError) as caught:
        read_api_key(p, None, {})
    assert str(p) in str(caught.value) and "SECRET" not in str(caught.value)
    with pytest.raises(ConfigError) as caught:
        read_api_key(None, "GEMINI_KEY", {"GEMINI_KEY": bad})
    assert "GEMINI_KEY" in str(caught.value) and "SECRET" not in str(caught.value)
