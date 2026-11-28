"""SectionTts: the shared TTS logic every adapter builds on (one request per section).

An adapter only says how to build one request (`_prepare`), how to check it without spending quota (`_check`) and
how to send it (`_send`). Everything else is here, so every provider follows the same rules:

synthesize():
1. Sections already in the cache are reused (unless listed in `skip_cache`, for "Regenerate section").
2. The local daily counter must have room for every section that needs a request, or the job stops before
   anything is sent.
3. Each of those sections is built once and checked (Gemini: countTokens on that exact body). A failed check stops
   the job before anything is sent.
4. The sections are sent in order, spaced by `min_interval_s` from the last attempt in `tts_usage` (also one from an
   earlier job). Each attempt is written to `tts_usage` before it is
   sent. The first failure stops the job; nothing is retried. Finished sections are already in the cache, so
   "Try again" only sends the missing ones.
5. The dropped text check runs on the finished episode (check.py).
"""

import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import TtsPrices
from . import audio
from .base import (
    BadAudio,
    Cancelled,
    Clock,
    Estimate,
    QuotaExceeded,
    QuotaStatus,
    RequestRejected,
    SectionResult,
    TtsRequest,
    TtsResult,
)
from .cache import TtsCache, cache_key, link_into
from .check import find_dropped_text
from .quota import QuotaCounter

# Estimate factors, measured on the approved Arabic episode (gemini-3.8-flash-tts, 7,553 characters, 398.8 s of
# voice, 4,112 input tokens). Other languages read at a different speed, so for them this is a rough guess.
AUDIO_S_PER_CHAR = 0.053
INPUT_TOKENS_PER_CHAR = 0.55
AUDIO_TOKENS_PER_S = 25  # Gemini audio tokens (also served by OpenRouter)
PRICES_MAX_AGE_DAYS = 60


@dataclass(frozen=True)
class Sent:
    """What one successful request returned."""

    wav: bytes  # checked 24 kHz mono 16-bit WAV
    request_id: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None


class SectionTts:
    provider = ""  # set by each adapter, for example "gemini"
    output_format = audio.FORMAT_ID

    def __init__(
        self,
        *,
        model: str,
        conn: sqlite3.Connection,
        cache: TtsCache,
        daily_request_cap: int,
        quota_reset: str,
        min_interval_s: float = 0.0,
        prices: TtsPrices | None = None,
        clock: Clock | None = None,
    ):
        self.model = model
        self.conn = conn
        self.cache = cache
        self.daily_request_cap = daily_request_cap
        self.quota_reset = quota_reset
        self.min_interval_s = min_interval_s
        self.prices = prices
        self.clock = clock or Clock()

    # --- adapter hooks ---------------------------------------------------------------------------------------

    def _prepare(self, index: int, text: str, req: TtsRequest, model: str) -> Any:
        """Build the request for one section, once. The same object is checked and then sent."""
        raise NotImplementedError

    def _check(self, prepared: Any, model: str) -> int | None:
        """Check one prepared request without spending quota. Returns its input tokens when known."""
        raise NotImplementedError

    def _send(self, prepared: Any, model: str) -> Sent:
        """Send one request. Raises a TtsError. Never retries."""
        raise NotImplementedError

    # --- interface -------------------------------------------------------------------------------------------

    def quota(self, model: str | None = None) -> QuotaCounter:
        return QuotaCounter(
            self.conn,
            provider=self.provider,
            model=model or self.model,
            cap=self.daily_request_cap,
            reset_zone=self.quota_reset,
            clock=self.clock,
        )

    def quota_status(self, model: str | None = None) -> QuotaStatus:
        return self.quota(model).status()

    def validate(self, req: TtsRequest) -> None:
        """Check every section without spending quota (Gemini: one countTokens call per section)."""
        model = self._model(req)
        for i, text in enumerate(self._texts(req)):
            self._check(self._prepare(i, text, req, model), model)

    def estimate(self, req: TtsRequest, skip_cache: frozenset[int] = frozenset()) -> Estimate:
        """Requests, minutes, cost and quota left. Local only: no network call, no quota."""
        model = self._model(req)
        texts = self._texts(req)
        needed = [i for i in range(len(texts)) if i in skip_cache or self._cached(req, model, i) is None]
        chars_needed = sum(len(texts[i]) for i in needed)
        audio_needed = chars_needed * AUDIO_S_PER_CHAR
        input_tokens = round(chars_needed * INPUT_TOKENS_PER_CHAR)
        output_tokens = round(audio_needed * AUDIO_TOKENS_PER_S)
        warnings = []
        cost = self._cost(input_tokens, output_tokens)
        if self.prices is None:
            warnings.append("no TTS prices in config ([tts.prices]), so the cost is not known")
        else:
            age = (self.clock.now().date() - self.prices.checked).days
            if age > PRICES_MAX_AGE_DAYS:
                warnings.append(f"TTS prices were checked {age} days ago ({self.prices.checked}); check them again")
        status = self.quota(model).status()
        if len(needed) > status.left:
            warnings.append(f"{len(needed)} request(s) needed but only {status.left} left today (local count)")
        return Estimate(
            requests=len(needed),
            cached=len(texts) - len(needed),
            audio_s=sum(len(t) for t in texts) * AUDIO_S_PER_CHAR,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
            quota=status,
            warnings=tuple(warnings),
        )

    def synthesize(
        self,
        req: TtsRequest,
        out_dir: Path,
        cancel: threading.Event | None = None,
        *,
        job_id: int | None = None,
        skip_cache: frozenset[int] = frozenset(),
        on_progress: Callable[[str], None] | None = None,
    ) -> TtsResult:
        """`on_progress` gets one short line per step (a wait, a request sent, a section done), for the job log."""
        model = self._model(req)
        progress = on_progress or (lambda message: None)
        texts = self._texts(req)
        names = self._file_names(req)
        quota = self.quota(model)

        cached = {}
        for i in range(len(texts)):
            if i not in skip_cache:
                hit = self._cached(req, model, i)
                if hit is not None:
                    cached[i] = hit
        to_send = [i for i in range(len(texts)) if i not in cached]

        # Steps 2 and 3: check the quota (local, so first) and every request before the first one is sent.
        quota.ensure(len(to_send))
        prepared = {}
        input_tokens = {}
        for i in to_send:
            prepared[i] = self._prepare(i, texts[i], req, model)
            input_tokens[i] = self._check(prepared[i], model)

        results: list[SectionResult] = []
        for i, text in enumerate(texts):
            dest = out_dir / names[i]
            where = f"section {i + 1} of {len(texts)}"
            if i in cached:
                link_into(cached[i], dest)
                results.append(self._result(i, dest, text, cached=True))
                progress(f"{where}: from the cache, no request")
                continue
            # Spacing uses the last attempt in tts_usage, so "Try again" right after a job also waits.
            pause = quota.seconds_until_next(self.min_interval_s)
            if pause > 0:
                progress(f"{where}: waiting {pause:.0f} s (tts.min_interval_s)")
            self.clock.wait(pause, cancel)
            if cancel is not None and cancel.is_set():
                raise Cancelled(f"cancelled before section {i + 1} of {len(texts)}")
            progress(f"{where}: sending one request ({len(text)} characters)")
            attempt = quota.record_attempt(job_id)
            try:
                sent = self._send(prepared[i], model)
            except QuotaExceeded as e:
                quota.finish(attempt, ok=False)
                if e.scope == "day":
                    quota.mark_day_exhausted(job_id)
                raise
            except BaseException:
                quota.finish(attempt, ok=False)
                raise
            tokens_in = sent.input_tokens if sent.input_tokens is not None else input_tokens[i]
            cost = self._cost(tokens_in, sent.output_tokens)
            quota.finish(attempt, ok=True, input_tokens=tokens_in, output_tokens=sent.output_tokens, cost_usd=cost)
            link_into(self.cache.put(self._cache_key(req, model, i), sent.wav), dest)
            results.append(
                self._result(
                    i,
                    dest,
                    text,
                    cached=False,
                    request_id=sent.request_id,
                    input_tokens=tokens_in,
                    output_tokens=sent.output_tokens,
                    cost_usd=cost,
                )
            )
            progress(f"{where}: done, {results[-1].duration_s:.1f} s of audio")

        dropped = find_dropped_text([r.chars for r in results], [r.speech_s for r in results])
        return TtsResult(tuple(results), tuple(dropped))

    # --- helpers ---------------------------------------------------------------------------------------------

    def _model(self, req: TtsRequest) -> str:
        return req.model or self.model

    def _texts(self, req: TtsRequest) -> list[str]:
        if not req.sections:
            raise RequestRejected("the TTS request has no sections")
        for n, text in enumerate(req.sections, 1):
            if not text.strip():
                raise RequestRejected(f"section {n} has no text")
        return list(req.sections)

    def _file_names(self, req: TtsRequest) -> list[str]:
        if req.section_ids and len(req.section_ids) != len(req.sections):
            raise ValueError("section_ids must have one id per section")
        if req.section_ids:
            return [f"{n}-{sid}.wav" for n, sid in enumerate(req.section_ids, 1)]
        return [f"{n}.wav" for n in range(1, len(req.sections) + 1)]

    def _cache_key(self, req: TtsRequest, model: str, i: int) -> str:
        return cache_key(
            provider=self.provider,
            model=model,
            voice=req.voice,
            style=req.style,
            language=req.language,
            text=req.sections[i],
            output_format=self.output_format,
        )

    def _cached(self, req: TtsRequest, model: str, i: int) -> Path | None:
        return self.cache.get(self._cache_key(req, model, i))

    def _result(self, i: int, path: Path, text: str, *, cached: bool, **extra: Any) -> SectionResult:
        data = path.read_bytes()
        try:
            info = audio.wav_info(data)
        except BadAudio as e:
            raise BadAudio(f"section {i + 1}: {e}") from e
        return SectionResult(
            index=i,
            path=path,
            duration_s=info.duration_s,
            speech_s=audio.speech_span_s(data),
            chars=len(text),
            cached=cached,
            **extra,
        )

    def _cost(self, input_tokens: int | None, output_tokens: int | None) -> float | None:
        if self.prices is None or input_tokens is None or output_tokens is None:
            return None
        return (input_tokens * self.prices.input + output_tokens * self.prices.output) / 1_000_000
