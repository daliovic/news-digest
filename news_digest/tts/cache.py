"""TTS cache: one WAV per section in `<data_dir>/cache/tts/<key>.wav` (spec section 7).

The key is the SHA-256 of everything that changes the audio: provider, model, voice, style, language, the exact
section text, the output format and a recipe version. Bump RECIPE_VERSION when the way audio is made changes, so
old entries are no longer used.
"""

import hashlib
import json
import os
import time
from pathlib import Path

RECIPE_VERSION = 1


def cache_key(
    *,
    provider: str,
    model: str,
    voice: str,
    style: str,
    language: str,
    text: str,
    output_format: str,
    recipe_version: int = RECIPE_VERSION,
) -> str:
    # A JSON list keeps the fields apart: ("ab", "c") and ("a", "bc") give different keys.
    parts = [recipe_version, provider, model, voice, style, language, output_format, text]
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class TtsCache:
    def __init__(self, folder: Path):
        self.folder = folder

    def path(self, key: str) -> Path:
        if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError("a cache key is 64 lower-case hex characters")
        return self.folder / f"{key}.wav"

    def get(self, key: str) -> Path | None:
        p = self.path(key)
        return p if p.is_file() else None

    def put(self, key: str, wav: bytes) -> Path:
        """Write atomically (temporary file, then rename), so a crash never leaves half a file under the key."""
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        final = self.path(key)
        tmp = final.with_name(f".{key}.{os.getpid()}.tmp")
        tmp.write_bytes(wav)
        os.replace(tmp, final)
        return final

    def prune(self, days: int, now: float | None = None) -> int:
        """Delete entries older than `days` days. Returns how many were deleted."""
        if not self.folder.is_dir():
            return 0
        limit = (time.time() if now is None else now) - days * 86400
        removed = 0
        for p in self.folder.glob("*.wav"):
            if p.stat().st_mtime < limit:
                p.unlink(missing_ok=True)
                removed += 1
        return removed


def link_into(source: Path, dest: Path) -> None:
    """Make `dest` a hard link to the cache file (spec 4.6: section WAVs are linked from the cache)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    os.link(source, tmp)
    os.replace(tmp, dest)
