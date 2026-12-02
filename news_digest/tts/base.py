"""The TTS interface (architecture section 3.7): request, result, estimate, errors and the provider protocol.

Rules every provider follows (they live in engine.SectionTts, which every adapter builds on):
- One request per section. Nothing is retried automatically, whatever the error.
- validate() and estimate() never spend quota.
- The local daily counter is checked for all sections before the first request, and every attempt is written to
  `tts_usage` before it is sent (failed attempts count).
"""

import datetime as dt
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from news_digest.keystore import KeyRef


class TtsError(Exception):
    """Base class for TTS errors. Messages never contain a key."""


class ConfigError(TtsError):
    """The TTS settings cannot work: no key, a key the provider refuses, a bad voice or model."""


class RequestRejected(TtsError):
    """The provider refused the request (bad shape, too long, blocked). Do not retry: the same request fails again."""


class TooLong(RequestRejected):
    """A section is over the provider's size limit (input tokens, audio tokens or characters). Shorter text fixes it."""


class QuotaExceeded(TtsError):
    """A quota is used up: the local daily cap, or a 429 from the provider. Do not retry automatically.

    `scope` is "local" (the local cap), "day" (a per-day 429: the day's count was set to the cap), "minute" (a
    per-minute 429: try again in a minute), "credits" (no credits left with the provider) or "unknown" (a 429
    without details). `quota` names the limits the provider says were hit, one short line each (Gemini: quotaId,
    metric and limit from the google.rpc.QuotaFailure details), so the job log shows which limit it was.
    """

    def __init__(
        self,
        message: str,
        *,
        scope: str,
        resets_at: dt.datetime | None = None,
        quota: tuple[str, ...] = (),
    ):
        super().__init__(message)
        self.scope = scope
        self.resets_at = resets_at
        self.quota = quota


class ProviderError(TtsError):
    """A server error, a timeout or a broken connection. Not retried automatically: the attempt may have counted."""


class BadAudio(TtsError):
    """The provider answered, but the audio is missing, empty or in a format the app cannot use."""


class Cancelled(TtsError):
    """The job was cancelled before the next request was sent."""


@dataclass
class TtsRequest:
    sections: list[str]  # verbatim text per section
    language: str  # BCP 47, for example "ar"
    voice: str  # for example "Aoede"
    style: str = ""  # Gemini speechMetadata.style, OpenAI-compatible "instructions"
    model: str = ""  # empty: the provider's configured model
    section_ids: list[str] = field(default_factory=list)  # optional, used in file names: "<n>-<id>.wav"


@dataclass(frozen=True)
class QuotaStatus:
    day: str  # YYYY-MM-DD in the quota zone
    used: int  # local count: attempts today (failures too), or the cap after a per-day 429
    cap: int
    resets_at: dt.datetime  # next midnight in the quota zone

    @property
    def left(self) -> int:
        return max(0, self.cap - self.used)


@dataclass(frozen=True)
class FallbackEstimate:
    """The [tts.fallback] part of an estimate: the worst case, every section that needs a request sent to it."""

    provider: str
    model: str
    cost_usd: float | None  # None when [tts.fallback.prices] is not set
    quota: QuotaStatus  # its own local count


@dataclass(frozen=True)
class Estimate:
    requests: int  # sections that are not in the cache
    cached: int  # sections served from the cache (no request)
    audio_s: float  # about how long the whole episode's voice will be
    input_tokens: int  # estimated, for the sections that need a request
    output_tokens: int  # estimated audio tokens, same sections
    cost_usd: float | None  # None when no prices are configured (main provider, every request on it)
    quota: QuotaStatus  # the main provider's local count
    warnings: tuple[str, ...] = ()
    provider: str = ""  # the main provider and model
    model: str = ""
    fallback: FallbackEstimate | None = None

    @property
    def quota_left(self) -> int:
        """Requests left today on the main provider and the fallback together (local counts)."""
        return self.quota.left + (self.fallback.quota.left if self.fallback else 0)

    @property
    def fits_quota(self) -> bool:
        return self.requests <= self.quota_left


@dataclass(frozen=True)
class SectionResult:
    index: int  # 0-based
    path: Path
    duration_s: float
    speech_s: float  # first to last speech frame
    chars: int
    cached: bool
    provider: str = ""  # the provider and model that made the audio (for a cached section, the cache entry's)
    model: str = ""
    request_id: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    answered_model: str | None = None  # the model the answer named, when the provider names one

    @property
    def speech_s_per_char(self) -> float:
        return self.speech_s / self.chars if self.chars else 0.0


@dataclass(frozen=True)
class DroppedText:
    """A section whose speech is far too short for its text (see check.py)."""

    index: int  # 0-based
    s_per_char: float
    median_s_per_char: float

    @property
    def ratio(self) -> float:
        return self.s_per_char / self.median_s_per_char


@dataclass(frozen=True)
class TtsResult:
    sections: tuple[SectionResult, ...]
    dropped: tuple[DroppedText, ...]  # sections flagged by the dropped text check

    @property
    def wav_paths(self) -> list[Path]:
        return [s.path for s in self.sections]

    @property
    def durations_s(self) -> list[float]:
        return [s.duration_s for s in self.sections]

    @property
    def request_ids(self) -> list[str]:
        return [s.request_id for s in self.sections if s.request_id]

    @property
    def requests(self) -> int:
        return sum(1 for s in self.sections if not s.cached)

    @property
    def cost_usd(self) -> float | None:
        costs = [s.cost_usd for s in self.sections if not s.cached]
        if any(c is None for c in costs):
            return None
        return sum(costs)  # type: ignore[arg-type]

    @property
    def usage(self) -> dict[str, int]:
        sent = [s for s in self.sections if not s.cached]
        return {
            "requests": len(sent),
            "input_tokens": sum(s.input_tokens or 0 for s in sent),
            "output_tokens": sum(s.output_tokens or 0 for s in sent),
        }


class TtsProvider(Protocol):
    def validate(self, req: TtsRequest) -> None: ...  # never spends quota

    def estimate(self, req: TtsRequest, skip_cache: frozenset[int] = frozenset()) -> Estimate: ...  # no quota used

    def synthesize(
        self,
        req: TtsRequest,
        out_dir: Path,
        cancel: threading.Event | None = None,
        *,
        job_id: int | None = None,
        skip_cache: frozenset[int] = frozenset(),
        on_progress: Callable[[str], None] | None = None,
    ) -> TtsResult: ...


class Clock:
    """Wall time (for the quota day and the spacing) and a wait that a cancel can stop."""

    def now(self) -> dt.datetime:
        return dt.datetime.now(dt.UTC)

    def wait(self, seconds: float, cancel: threading.Event | None) -> None:
        if seconds <= 0:
            return
        if cancel is None:
            time.sleep(seconds)
        else:
            cancel.wait(seconds)


def read_api_key(
    key_file: Path | None,
    key_env: str | None,
    environ: Mapping[str, str] | None = None,
    table: str = "tts",
    saved: "KeyRef | None" = None,
    typed: str | None = None,
) -> str:
    """The key from the environment variable named in `api_key_env`, else the saved key `saved` (`api_key_name`,
    keystore.py), else `api_key_file`. `table` is the config table the keys come from ("tts" or "tts.fallback"),
    for the messages.

    `typed`: a key typed in Settings for one "Test" of the form values (config.TtsConfig.api_key_typed); it wins.

    The key is never logged or put in a message. Errors name only the file or the variable.
    """
    if typed:
        return _checked_key(typed.strip(), "the API key typed in the form")
    env = os.environ if environ is None else environ
    if key_env and env.get(key_env, "").strip():
        return _checked_key(env[key_env].strip(), f"the environment variable {key_env} ({table}.api_key_env)")
    if saved is not None:
        from news_digest import keystore

        try:
            return keystore.read_key(saved, env)
        except keystore.KeyStoreError as e:
            raise ConfigError(f"{table}: {e}") from None
    if key_file is None:
        raise ConfigError(
            f"no TTS key: save one in Settings > AI providers, or set {table}.api_key_file (or {table}.api_key_env)"
        )
    try:
        key = key_file.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise ConfigError(f"TTS key file not found: {key_file}") from None
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"cannot read the TTS key file {key_file} ({e.__class__.__name__})") from None
    if not key:
        raise ConfigError(f"the TTS key file is empty: {key_file}")
    return _checked_key(key, f"the TTS key file {key_file}")


def _checked_key(value: str, source: str) -> str:
    """A key may only hold printable ASCII without spaces, so it can never break or leak through a header."""
    if not all("!" <= c <= "~" for c in value):
        raise ConfigError(f"{source} must hold only the key, on one line, in printable ASCII without spaces")
    return value
