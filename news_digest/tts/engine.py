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

With a fallback (`[tts.fallback]`, given as `fallback=Fallback(...)`; spec section 7, step 5):
- The cache is looked up with the main key first, then the fallback key (each key has its provider and model).
- The main local count takes the first sections it has room for; the rest use the fallback, whose own count must
  have room for them. Each section is checked by the provider that will send it.
- A QuotaExceeded or ProviderError of the main provider (in the check or the send) moves that section and every
  later one to the fallback. The failed section is then sent once to the fallback, never again to the main one.
  RequestRejected, ConfigError, BadAudio and Cancelled never switch. A failure of the fallback stops the job.
- Each attempt counts on its own provider's counter, and each section records the provider and model that made it.
"""

import dataclasses
import functools
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import PRICES_MAX_AGE_DAYS, TtsPrices
from . import audio
from .base import (
    BadAudio,
    Cancelled,
    Clock,
    Estimate,
    FallbackEstimate,
    ProviderError,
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


# Errors of the main provider that move the section, and the rest of the job, to the fallback (spec section 7,
# step 5): the provider is out of quota or not working. RequestRejected, ConfigError and BadAudio never switch.
SWITCH_ERRORS = (QuotaExceeded, ProviderError)


@dataclass(frozen=True)
class Fallback:
    """[tts.fallback]: the adapter used when the main one fails, and the voice and style it reads with."""

    tts: "SectionTts"
    voice: str
    style: str


@dataclass(frozen=True)
class Sent:
    """What one successful request returned."""

    wav: bytes  # checked 24 kHz mono 16-bit WAV
    request_id: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    answered_model: str | None = None  # the model the answer names (Gemini modelVersion); None when it names none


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
        fallback: "Fallback | None" = None,
    ):
        self.model = model
        self.conn = conn
        self.cache = cache
        self.daily_request_cap = daily_request_cap
        self.quota_reset = quota_reset
        self.min_interval_s = min_interval_s
        self.prices = prices
        self.clock = clock or Clock()
        self.fallback = fallback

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
        """Requests, minutes, cost and quota left. Local only: no network call, no quota.

        With a fallback, `Estimate.fallback` gives its worst case: the cost if every section that needs a request
        had to use it, and its own quota left.
        """
        routes = self._routes(req)
        main = routes[0]
        texts = self._texts(req)
        needed = [i for i in range(len(texts)) if i in skip_cache or _cache_hit(routes, i) is None]
        chars_needed = sum(len(texts[i]) for i in needed)
        audio_needed = chars_needed * AUDIO_S_PER_CHAR
        input_tokens = round(chars_needed * INPUT_TOKENS_PER_CHAR)
        output_tokens = round(audio_needed * AUDIO_TOKENS_PER_S)
        warnings = _price_warnings(self, "[tts.prices]", "TTS")
        status = main.quota.status()
        fallback = None
        if len(routes) > 1:
            fb = routes[1]
            fb_status = fb.quota.status()
            fallback = FallbackEstimate(fb.tts.provider, fb.model, fb.tts._cost(input_tokens, output_tokens), fb_status)
            warnings += _price_warnings(fb.tts, "[tts.fallback.prices]", "TTS fallback")
            if len(needed) > status.left + fb_status.left:
                warnings.append(
                    f"{len(needed)} request(s) needed but only {status.left} left today on {main.name} and "
                    f"{fb_status.left} on the fallback {fb.name} (local counts)"
                )
            elif len(needed) > status.left:
                warnings.append(
                    f"{status.left} request(s) left today on {main.name} (local count), so "
                    f"{len(needed) - status.left} section(s) will use the fallback {fb.name}"
                )
        elif len(needed) > status.left:
            warnings.append(f"{len(needed)} request(s) needed but only {status.left} left today (local count)")
        return Estimate(
            requests=len(needed),
            cached=len(texts) - len(needed),
            audio_s=sum(len(t) for t in texts) * AUDIO_S_PER_CHAR,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=self._cost(input_tokens, output_tokens),
            quota=status,
            warnings=tuple(warnings),
            provider=self.provider,
            model=main.model,
            fallback=fallback,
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
        return _Job(self, req, out_dir, cancel, job_id, skip_cache, on_progress).run()

    # --- helpers ---------------------------------------------------------------------------------------------

    def _model(self, req: TtsRequest) -> str:
        return req.model or self.model

    def _routes(self, req: TtsRequest) -> list["_Route"]:
        """The main provider, then the fallback (with its own voice, style and model) when there is one."""
        routes = [_Route(self, req, self._model(req))]
        if self.fallback is not None:
            fb = self.fallback
            fb_req = dataclasses.replace(req, voice=fb.voice, style=fb.style, model="")
            routes.append(_Route(fb.tts, fb_req, fb.tts.model))
        return routes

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


# --- one synthesize() call ------------------------------------------------------------------------------------


@dataclass
class _Route:
    """One provider as a job uses it: the adapter, the request it reads (voice and style) and its model."""

    tts: SectionTts
    req: TtsRequest
    model: str

    @property
    def name(self) -> str:
        return f"{self.tts.provider} {self.model}"

    @functools.cached_property
    def quota(self) -> QuotaCounter:
        return self.tts.quota(self.model)

    def cache_key(self, i: int) -> str:
        return self.tts._cache_key(self.req, self.model, i)

    def cached(self, i: int) -> Path | None:
        return self.tts.cache.get(self.cache_key(i))

    def prepare(self, i: int) -> Any:
        return self.tts._prepare(i, self.req.sections[i], self.req, self.model)


def _cache_hit(routes: list[_Route], i: int) -> tuple[_Route, Path] | None:
    """The cached audio of section `i`: the main provider's entry first, then the fallback's."""
    for route in routes:
        hit = route.cached(i)
        if hit is not None:
            return route, hit
    return None


def _price_warnings(tts: SectionTts, table: str, label: str) -> list[str]:
    if tts.prices is None:
        return [f"no {label} prices in config ({table}), so the cost is not known"]
    age = (tts.clock.now().date() - tts.prices.checked).days
    if age > PRICES_MAX_AGE_DAYS:
        return [f"{label} prices were checked {age} days ago ({tts.prices.checked}); check them again"]
    return []


class _Job:
    """synthesize() for one request: the steps of the module docstring, with the fallback switch.

    `switch` is the position in `to_send` where the fallback takes over (len(to_send): never). Sections before it
    go to the main provider, the others to the fallback. It only moves earlier, once, and never back.
    """

    def __init__(self, tts, req, out_dir, cancel, job_id, skip_cache, on_progress):
        self.tts: SectionTts = tts
        self.out_dir: Path = out_dir
        self.cancel: threading.Event | None = cancel
        self.job_id: int | None = job_id
        self.progress: Callable[[str], None] = on_progress or (lambda message: None)
        self.texts = tts._texts(req)
        self.names = tts._file_names(req)
        self.routes = tts._routes(req)
        self.main = self.routes[0]
        self.fallback = self.routes[1] if len(self.routes) > 1 else None
        self.cached: dict[int, tuple[_Route, Path]] = {}
        for i in range(len(self.texts)):
            hit = None if i in skip_cache else _cache_hit(self.routes, i)
            if hit is not None:
                self.cached[i] = hit
        self.to_send = [i for i in range(len(self.texts)) if i not in self.cached]
        self.position = {i: n for n, i in enumerate(self.to_send)}
        self.switch = len(self.to_send)
        self.prepared: dict[int, Any] = {}
        self.input_tokens: dict[int, int | None] = {}

    def run(self) -> TtsResult:
        self._plan()
        results: list[SectionResult] = []
        for i in range(len(self.texts)):
            where = f"section {i + 1} of {len(self.texts)}"
            dest = self.out_dir / self.names[i]
            if i in self.cached:
                route, path = self.cached[i]
                link_into(path, dest)
                results.append(self._result(route, i, dest, cached=True))
                self.progress(f"{where}: from the cache{self._by(route)}, no request")
                continue
            route = self._route(i)
            try:
                results.append(self._send(route, i, where, dest))
            except SWITCH_ERRORS as e:
                if route is not self.main or self.fallback is None:
                    raise
                self._switch(self.position[i], f"{where}: {self.main.name} failed ({e})")
                results.append(self._send(self.fallback, i, where, dest))
        dropped = find_dropped_text([r.chars for r in results], [r.speech_s for r in results])
        return TtsResult(tuple(results), tuple(dropped))

    def _plan(self) -> None:
        """Steps 2 and 3: check the local counts (first, they are local) and every request before one is sent."""
        if self.fallback is None:
            self.main.quota.ensure(len(self.to_send))
        else:
            left = self.main.quota.status().left
            if left < len(self.to_send):
                self.switch = left
                first = self.to_send[left] + 1
                self.progress(
                    f"{self.main.name}: {left} request(s) left today (local count), so section {first} and later "
                    f"use the fallback {self.fallback.name}"
                )
        for n, i in enumerate(self.to_send[: self.switch]):
            try:
                self._prepare(self.main, i)
            except SWITCH_ERRORS as e:
                if self.fallback is None:
                    raise
                self._switch(n, f"section {i + 1}: the check on {self.main.name} failed ({e})")
                return
        if self.switch < len(self.to_send):
            self._take_over(self.switch)

    def _switch(self, position: int, why: str) -> None:
        """The main provider failed the section at `position` of `to_send`: it and the later ones use the fallback."""
        assert self.fallback is not None
        later = len(self.to_send) - position - 1
        self.progress(f"{why}; this section and {later} later one(s) use the fallback {self.fallback.name}")
        self.switch = position
        self._take_over(position)

    def _take_over(self, position: int) -> None:
        """Check the fallback's count and every one of its sections before its first request."""
        assert self.fallback is not None
        sections = self.to_send[position:]
        self.fallback.quota.ensure(len(sections))
        for i in sections:
            self._prepare(self.fallback, i)

    def _prepare(self, route: _Route, i: int) -> None:
        self.prepared[i] = route.prepare(i)
        self.input_tokens[i] = route.tts._check(self.prepared[i], route.model)

    def _route(self, i: int) -> _Route:
        if self.position[i] < self.switch:
            return self.main
        assert self.fallback is not None
        return self.fallback

    def _by(self, route: _Route) -> str:
        return f" of the fallback {route.name}" if route is self.fallback else ""

    def _send(self, route: _Route, i: int, where: str, dest: Path) -> SectionResult:
        tts, quota, text = route.tts, route.quota, self.texts[i]
        # Spacing uses the last attempt in tts_usage, so "Try again" right after a job also waits.
        pause = quota.seconds_until_next(tts.min_interval_s)
        if pause > 0:
            what = "tts.fallback.min_interval_s" if route is self.fallback else "tts.min_interval_s"
            self.progress(f"{where}: waiting {pause:.0f} s ({what})")
        tts.clock.wait(pause, self.cancel)
        if self.cancel is not None and self.cancel.is_set():
            raise Cancelled(f"cancelled before section {i + 1} of {len(self.texts)}")
        to = f" to the fallback {route.name}" if route is self.fallback else ""
        self.progress(f"{where}: sending one request{to} ({len(text)} characters)")
        attempt = quota.record_attempt(self.job_id)
        try:
            sent = tts._send(self.prepared[i], route.model)
        except QuotaExceeded as e:
            quota.finish(attempt, ok=False)
            if e.scope == "day":
                quota.mark_day_exhausted(self.job_id)
            raise
        except BaseException:
            quota.finish(attempt, ok=False)
            raise
        tokens_in = sent.input_tokens if sent.input_tokens is not None else self.input_tokens[i]
        cost = tts._cost(tokens_in, sent.output_tokens)
        quota.finish(attempt, ok=True, input_tokens=tokens_in, output_tokens=sent.output_tokens, cost_usd=cost)
        link_into(tts.cache.put(route.cache_key(i), sent.wav), dest)
        result = self._result(
            route,
            i,
            dest,
            cached=False,
            request_id=sent.request_id,
            input_tokens=tokens_in,
            output_tokens=sent.output_tokens,
            cost_usd=cost,
            answered_model=sent.answered_model,
        )
        self.progress(f"{where}: done, {result.duration_s:.1f} s of audio")
        return result

    def _result(self, route: _Route, i: int, dest: Path, *, cached: bool, **extra: Any) -> SectionResult:
        return self.tts._result(
            i, dest, self.texts[i], cached=cached, provider=route.tts.provider, model=route.model, **extra
        )
