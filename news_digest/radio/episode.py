"""The radio job (spec section 7, architecture 3.6): script, TTS per section, join, mix, save.

`run_radio` makes `runs/<run_id>/radio/episode.mp3` and `episode.json` from the run's `digest.json` (a
current one, `store.runs.is_current`):

1. **Script**: `radio/script.json` is reused when it exists, so a new radio job on the same run ("Try again")
   never runs the `radio_script` task again. Only `rewrite_script` runs it again (its estimate warns that every
   section is then synthesized again, because the cache is keyed by the text). The plan holds the area stories
   and the text of the articles read for the top stories (`plan_for_run`). A new script.json keeps the usage and
   the model of its `radio_script` call (`usage`, `model`), which `compare-runs` reads.
2. **TTS**: one request per section through the TTS layer (`tts.engine.SectionTts`): sections already in the
   cache cost nothing, the local daily cap is checked for all sections before the first request, and nothing
   is retried. A per-day 429 sets the day's count to the cap (the TTS layer does it). After a failure, the
   finished sections are in the cache, so the next job sends only the missing ones.
   `section` regenerates one section: one request that skips the cache for that section only, then the episode
   is joined and mixed again.
   With `[tts.fallback]`, the TTS layer moves a section and the rest of the job to the fallback when the main
   provider answers a 429 or a server error; each section in `episode.json` names its provider and model.
   The dropped text check (`tts/check.py`) flags sections that are far too short for their text. The job still
   finishes; the warning goes into `episode.json` and the player, which offers "Regenerate section".
3. **Join** (`assemble.py`) with `[radio] section_break_s` of silence; the section starts are known.
4. **Mix** (`mix.py`) with the music of the prefs (or `[radio] music`), ID3 tags and chapters.
5. **Save**: `episode.json`, `runs.has_radio`, then retention (`retention.py`).

`estimate` gives the numbers the UI shows before a job (requests, minutes, cost, quota left). It is local: no
network call and no quota.
"""

import dataclasses
import datetime as dt
import json
import os
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from news_digest.config import Config
from news_digest.radio import SECTION_ID, RadioError, retention
from news_digest.radio import music as music_lib
from news_digest.radio.assemble import join_sections
from news_digest.radio.script import (
    INTRO,
    MERGE_JOIN,
    OUTRO,
    RADIO_ARTICLE_CHARS,
    WORDS_PER_MINUTE,
    PlanSection,
    build_plan,
    expected_script_chars,
    length_budget,
    provider_section_limit,
    section_text,
)
from news_digest.store import runs
from news_digest.textgen.base import (
    ZERO_USAGE,
    Adapter,
    Cancelled,
    OnEvent,
    TextGenError,
    Usage,
    generate,
    unknown_cost_note,
)
from news_digest.tts.base import QuotaExceeded, TtsRequest
from news_digest.tts.engine import AUDIO_S_PER_CHAR, AUDIO_TOKENS_PER_S, INPUT_TOKENS_PER_CHAR, SectionTts

RADIO_STAGES = (
    ("script", "Radio script"),
    ("tts", "Read the sections"),
    ("join", "Join the sections"),
    ("mix", "Mix with the music"),
    ("save", "Save the episode"),
)
RADIO_OFF = "radio is off in config ([radio] enabled)"
FIXED_TITLES = {INTRO: "Introduction", OUTRO: "Closing"}

TtsFactory = Callable[[Config, sqlite3.Connection], SectionTts]


@dataclass(frozen=True)
class FallbackLine:
    """The [tts.fallback] line of an estimate: its worst case, every section that needs a request sent to it."""

    provider: str
    model: str
    cost_usd: float | None  # None without [tts.fallback.prices]
    quota_used: int
    quota_cap: int
    quota_left: int
    resets_at: str


@dataclass(frozen=True)
class RadioEstimate:
    """What a radio job would cost, before it starts (spec section 7, step 4). Local only."""

    run_id: str
    script: str  # "reuse" (script.json exists), "write" (none yet) or "rewrite"
    section: str | None  # the section to regenerate, or None for the whole episode
    sections: int
    requests: int
    cached: int
    audio_s: float
    cost_usd: float | None
    quota_used: int
    quota_cap: int
    quota_left: int
    resets_at: str
    warnings: tuple[str, ...]
    provider: str = ""  # the main [tts] provider and model
    model: str = ""
    fallback: FallbackLine | None = None

    @property
    def fits(self) -> bool:
        """The requests fit in the local counts: the main provider's, plus the fallback's when there is one."""
        return self.requests <= self.quota_left + (self.fallback.quota_left if self.fallback else 0)

    def as_dict(self) -> dict[str, Any]:
        return {**dataclasses.asdict(self), "warnings": list(self.warnings), "fits": self.fits}


def radio_dir(cfg: Config, run_id: str) -> Path:
    return runs.run_dir(cfg.data_dir, run_id) / "radio"


def load_digest(cfg: Config, run_id: str) -> dict:
    """The run's digest.json, which must be current (an older digest has no radio)."""
    path = runs.run_dir(cfg.data_dir, run_id) / "digest.json"
    try:
        digest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RadioError(f"run {run_id} has no digest") from None
    except (OSError, ValueError) as e:
        raise RadioError(f"cannot read the digest of run {run_id} ({e.__class__.__name__})") from None
    if not runs.is_current(digest):
        raise RadioError(f"run {run_id} has a digest of an older app version; it cannot get a radio episode")
    return digest


def plan_for_run(cfg: Config, run_id: str, digest: dict) -> list:
    """The section plan of the run (`build_plan`) with the article text of each story (`article_brief`, by the
    ref of the item it was read from). The source names of each story are in its digest item (`sources`)."""
    folder = runs.run_dir(cfg.data_dir, run_id)
    articles = _read_json(folder / "articles.json").get("articles") or []
    texts = {str(a.get("source_ref")): article_brief(a) for a in articles if isinstance(a, dict)}
    return build_plan(digest, cfg.digest.areas, cfg.radio.max_sections, {k: v for k, v in texts.items() if v})


def article_brief(article: dict) -> str:
    """What the radio script gets for one story (spec section 11): the article text when the page was read, then
    the key facts of the pages other outlets give (`more`: a fallback page for an article not read, context pages),
    one line per outlet. Facts are only added: they never replace the text of a page that was read (its own facts
    come from that text). No text when the extract step said the page is about another story. Empty when there is
    nothing to tell.

    The brief fits in RADIO_ARTICLE_CHARS (the cap of `build_plan`), so nothing is cut in the middle of a fact: the
    outlet lines keep whole facts while they fit in the room the text leaves (the text keeps at least half), an
    outlet with no fact that fits is left out, and the text gets the rest."""
    text = ""
    if article.get("status") == "ok" and article.get("same_story") is not False:
        text = str(article.get("text") or "")
    room = RADIO_ARTICLE_CHARS - (min(len(text), RADIO_ARTICLE_CHARS // 2) + 1 if text else 0)
    others: list[str] = []
    used = 0  # characters of the outlet lines, each with its newline
    for page in article.get("more") or []:
        if not (isinstance(page, dict) and isinstance(page.get("facts"), list)):
            continue
        line = f"{page.get('outlet') or 'another outlet'}:"
        facts = 0
        for fact in page["facts"]:
            if used + len(line) + len(str(fact)) + 2 > room:  # the space before the fact and the line's newline
                break
            line += " " + str(fact)
            facts += 1
        if facts:
            others.append(line)
            used += len(line) + 1
    if not text:
        return "\n".join(others)
    return "\n".join([text[: RADIO_ARTICLE_CHARS - used], *others])


def _read_json(path: Path) -> dict:
    """A run file as a dict, or an empty dict when it is missing or broken (the plan then has less text)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_script(folder: Path) -> dict | None:
    """`script.json` when it exists. A broken one is an error (only "Rewrite script" replaces it)."""
    path = folder / "script.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        sections = data["sections"]
        language = data["language"]
        ok = isinstance(language, str) and isinstance(sections, list) and sections
        for s in sections if ok else ():
            ok = ok and isinstance(s.get("id"), str) and SECTION_ID.fullmatch(s["id"]) is not None
            ok = ok and isinstance(s.get("lines"), list) and bool(s["lines"])
            ok = ok and all(isinstance(line.get("text"), str) for line in s["lines"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        ok = False
    if not ok:
        raise RadioError("radio/script.json is broken; use Rewrite script to write a new one")
    if len({s["id"] for s in sections}) != len(sections):
        raise RadioError("radio/script.json has a section id twice; use Rewrite script")
    return data


def script_chars_guess(cfg: Config, plan: list[PlanSection]) -> float:
    """The characters of a script not written yet: the larger of the guess from the plan's digest text and the
    length the prompt asks for (`length_budget`, in words, read at WORDS_PER_MINUTE), as audio characters."""
    wpm = WORDS_PER_MINUTE[cfg.radio.script_rules]
    words = length_budget(plan, cfg.radio.target_minutes * wpm).words
    return max(expected_script_chars(plan), words / wpm * 60 / AUDIO_S_PER_CHAR)


def section_title(section_id: str, cfg: Config) -> str:
    """A title for a section id: the fixed titles, the area titles from config, merged parts joined by " + "."""
    areas = {a.id: a.title for a in cfg.digest.areas}
    return " + ".join(FIXED_TITLES.get(p) or areas.get(p) or p for p in section_id.split(MERGE_JOIN))


def tts_request(cfg: Config, script: dict) -> TtsRequest:
    sections = script["sections"]
    return TtsRequest(
        sections=[section_text(s) for s in sections],
        language=script["language"],
        voice=cfg.tts.voice,
        style=cfg.tts.style,
        section_ids=[s["id"] for s in sections],
    )


def section_index(script: dict, section: str) -> int:
    ids = [s["id"] for s in script["sections"]]
    if section not in ids:
        raise RadioError(f"the script has no section {section!r}")
    return ids.index(section)


# --- estimate --------------------------------------------------------------------------------------------


def estimate(
    cfg: Config,
    run_id: str,
    provider: SectionTts,
    *,
    rewrite_script: bool = False,
    section: str | None = None,
    now: dt.datetime | None = None,
) -> RadioEstimate:
    """Requests, minutes, cost and quota left for a radio job on this run (no network call, no quota)."""
    if rewrite_script and section:
        raise RadioError("Rewrite script and Regenerate section cannot be combined")
    digest = load_digest(cfg, run_id)
    folder = radio_dir(cfg, run_id)
    script = None if rewrite_script else read_script(folder)
    warnings: list[str] = []
    if script is not None:
        req = tts_request(cfg, script)
        skip = frozenset({section_index(script, section)}) if section else frozenset()
        est = provider.estimate(req, skip_cache=skip)
        if section and est.requests > 1:  # only that section should be read again; the others are cached
            warnings.append(f"{est.requests - 1} other section(s) are no longer in the cache and are read again too")
        warnings += list(est.warnings)
        status = est.quota
        fallback = None
        if est.fallback is not None:
            fallback = _fallback_line(
                est.fallback.provider, est.fallback.model, est.fallback.cost_usd, est.fallback.quota, cfg
            )
        return RadioEstimate(
            run_id,
            "reuse",
            section,
            len(req.sections),
            est.requests,
            est.cached,
            est.audio_s,
            est.cost_usd,
            status.used,
            status.cap,
            status.left,
            _when(status.resets_at, cfg),
            tuple(warnings),
            est.provider,
            est.model,
            fallback,
        )
    if section:
        raise RadioError("this run has no radio script yet, so there is no section to regenerate")
    # No script yet (or a rewrite): every section of the plan is new text, so none can be in the cache. The
    # length is a guess; the job log gives the real one once the script exists.
    plan = plan_for_run(cfg, run_id, digest)
    chars = script_chars_guess(cfg, plan)
    audio_s = chars * AUDIO_S_PER_CHAR
    cost = _plan_cost(provider.prices, chars, audio_s)
    if cost is None:
        warnings.append("no TTS prices in config ([tts.prices]), so the cost is not known")
    fallback = None
    if provider.fallback is not None:
        fb = provider.fallback.tts
        fb_cost = _plan_cost(fb.prices, chars, audio_s)
        if fb_cost is None:
            warnings.append("no TTS fallback prices in config ([tts.fallback.prices]), so its cost is not known")
        fallback = _fallback_line(fb.provider, fb.model, fb_cost, fb.quota_status(), cfg)
    if rewrite_script:
        warnings.append(
            f"Rewrite script runs the radio_script text task again, and all {len(plan)} sections are read "
            "again (new text is never in the cache)"
        )
    else:
        warnings.append("the radio_script text task writes the script first (one text model call)")
    status = provider.quota_status()
    if fallback is None and len(plan) > status.left:
        warnings.append(f"{len(plan)} request(s) needed but only {status.left} left today (local count)")
    elif fallback is not None and len(plan) > status.left + fallback.quota_left:
        warnings.append(
            f"{len(plan)} request(s) needed but only {status.left} left today on {provider.provider} and "
            f"{fallback.quota_left} on the fallback {fallback.provider} (local counts)"
        )
    elif fallback is not None and len(plan) > status.left:
        warnings.append(
            f"{status.left} request(s) left today on {provider.provider} (local count), so "
            f"{len(plan) - status.left} section(s) will use the fallback {fallback.provider}"
        )
    return RadioEstimate(
        run_id,
        "rewrite" if rewrite_script else "write",
        None,
        len(plan),
        len(plan),
        0,
        audio_s,
        cost,
        status.used,
        status.cap,
        status.left,
        _when(status.resets_at, cfg),
        tuple(warnings),
        provider.provider,
        provider.model,
        fallback,
    )


def _plan_cost(prices, chars: float, audio_s: float) -> float | None:
    if prices is None:
        return None
    return (chars * INPUT_TOKENS_PER_CHAR * prices.input + audio_s * AUDIO_TOKENS_PER_S * prices.output) / 1e6


def _fallback_line(provider: str, model: str, cost: float | None, status, cfg: Config) -> FallbackLine:
    return FallbackLine(provider, model, cost, status.used, status.cap, status.left, _when(status.resets_at, cfg))


# --- the job ---------------------------------------------------------------------------------------------


def run_radio(
    cfg: Config,
    run_id: str,
    conn: sqlite3.Connection,
    on_event: OnEvent,
    cancel: threading.Event,
    *,
    provider: SectionTts,
    job_id: int | None = None,
    rewrite_script: bool = False,
    section: str | None = None,
    music: str | None = None,
    adapter: Adapter | None = None,
    now: Callable[[], dt.datetime] | None = None,
) -> dict:
    """Make the episode of `run_id`. Returns episode.json's content. `adapter` replaces the text method (tests)."""
    clock = now or (lambda: dt.datetime.now(dt.UTC))
    radio: _Radio | None = None
    try:
        radio = _Radio(cfg, run_id, conn, on_event, cancel, provider, job_id, adapter, clock)
        return radio.run(rewrite_script, section, music or cfg.radio.music)
    except BaseException as e:
        _log_spent(cfg, run_id, on_event, e, radio.usage if radio is not None else {})
        on_event({"type": "error", "run_id": run_id, "message": str(e) or type(e).__name__})
        raise


def _log_spent(cfg: Config, run_id: str, on_event: OnEvent, error: BaseException, script_usage: dict) -> None:
    """A `spent` event for a radio job that fails or is cancelled after its radio_script call used tokens: the
    usage on the error when that call failed, plus the usage of the script this job wrote when a later step failed
    (TTS, quota, mix, a cancel). TTS requests are counted in tts_usage, not here."""
    spent = ZERO_USAGE
    if isinstance(error, TextGenError):
        spent = spent + error.usage  # zero for a cancel (textgen Cancelled) after the script was written
    if script_usage:
        spent = spent + Usage(
            script_usage.get("input_tokens") or 0, script_usage.get("output_tokens") or 0, script_usage.get("cost_usd")
        )
    if not (spent.input_tokens or spent.output_tokens or spent.cost_usd):
        return
    event = {"type": "spent", "job": "radio", "run_id": run_id, **spent.as_dict()}
    note = unknown_cost_note([cfg.text_for("radio_script")]) if spent.cost_usd is None else None
    if note:
        event["cost_note"] = note
    on_event(event)


class _Radio:
    def __init__(self, cfg, run_id, conn, on_event, cancel, provider, job_id, adapter, clock):
        self.cfg = cfg
        self.run_id = run_id
        self.conn = conn
        self.emit = on_event
        self.cancel = cancel
        self.provider = provider
        self.job_id = job_id
        self.adapter = adapter
        self.clock = clock
        self.folder = radio_dir(cfg, run_id)
        self.usage: dict[str, Any] = {}

    def run(self, rewrite_script: bool, section: str | None, music_value: str) -> dict:
        if rewrite_script and section:
            raise RadioError("Rewrite script and Regenerate section cannot be combined")
        digest = load_digest(self.cfg, self.run_id)
        track = music_lib.track_for(music_value)
        music_path = music_lib.resolve(music_value)
        if not music_path.is_file():
            raise RadioError(f"the music file is missing: {music_path}")
        try:
            from news_digest.radio import mix
        except ImportError as e:
            raise RadioError(f"the radio mix needs numpy: install the radio extra ({e.name} is missing)") from None
        mix.ffmpeg_path()  # fail before any request when ffmpeg is missing

        self._stage("script")
        script = self._script(digest, rewrite_script)
        skip = frozenset({section_index(script, section)}) if section else frozenset()  # checks the id first
        self._check_cancel()

        self._stage("tts")
        req = tts_request(self.cfg, script)
        est = self.provider.estimate(req, skip_cache=skip)
        self._detail(
            f"{est.requests} request(s), {est.cached} section(s) from the cache, about "
            f"{est.audio_s / 60:.1f} min of voice; {est.quota.left} of {est.quota.cap} requests left today on "
            f"{est.provider} {est.model} (local count)"
        )
        if est.fallback is not None:
            fb = est.fallback
            self._detail(
                f"fallback {fb.provider} {fb.model}: {fb.quota.left} of {fb.quota.cap} requests left today "
                "(local count); used only when the main provider fails a section"
            )
        if section:
            self._detail(f"regenerating section {section} (the cache is skipped for it)")
        sections_dir = self.folder / "sections"
        for old in sections_dir.glob("*.wav") if sections_dir.is_dir() else []:
            old.unlink()  # links into the cache; the TTS layer links every section again
        result = self.provider.synthesize(
            req, sections_dir, self.cancel, job_id=self.job_id, skip_cache=skip, on_progress=self._detail
        )
        ids = req.section_ids
        dropped = []
        for d in result.dropped:
            item = {"index": d.index, "id": ids[d.index], "ratio": round(d.ratio, 3)}
            dropped.append(item)
            self.emit(
                {
                    "type": "warning",
                    "message": f"section {d.index + 1} ({ids[d.index]}): the speech is short for its text "
                    f"({d.ratio:.0%} of the median pace of the episode), so part of the text may be missing; "
                    "listen to it and use Regenerate section if it is cut",
                }
            )
        self._check_cancel()

        self._stage("join")
        joined = join_sections(result.wav_paths, self.folder / "voice.wav", self.cfg.radio.section_break_s)
        self._detail(f"voice.wav: {joined.duration_s:.1f} s, {len(ids)} sections")
        self._check_cancel()

        self._stage("mix")
        offset = mix.INTRO
        total = offset + joined.duration_s + mix.OUTRO_FULL + mix.OUTRO_FADE
        starts = [0.0] + [offset + s for s in joined.starts_s[1:]]
        titles = [section_title(i, self.cfg) for i in ids]
        chapters = [
            mix.Chapter(titles[n], starts[n], starts[n + 1] if n + 1 < len(starts) else total)
            for n in range(len(starts))
        ]
        day = _run_date(self.run_id)
        tags = {
            "title": f"News Digest radio, {day.strftime('%d %B %Y')}",
            "artist": "News Digest",
            "album": "News Digest radio",
            "date": day.isoformat(),
            "comment": track.credit(),
        }
        mixed = mix.mix(
            joined.path,
            music_path,
            self.folder / "episode.mp3",
            breaks_s=joined.breaks_s,
            tags=tags,
            chapters=chapters,
            cancel=self.cancel,
        )
        self._detail(f"episode.mp3: {mixed.duration_s:.1f} s, {mixed.pauses} pause swells, {mixed.breaks} breaks")

        self._stage("save")
        requests, cost = self._tts_totals(result)
        warnings = [f"section {d['index'] + 1} ({d['id']}) may be missing part of its text" for d in dropped]
        episode = {
            "run_id": self.run_id,
            "language": script["language"],
            "duration_s": round(mixed.duration_s, 3),
            "sections": [
                {
                    "id": sid,
                    "title": titles[n],
                    "start_s": round(starts[n], 3),
                    "duration_s": round(result.sections[n].duration_s, 3),
                    "dropped": any(d["index"] == n for d in dropped),
                    "provider": result.sections[n].provider,
                    "model": result.sections[n].model,
                }
                for n, sid in enumerate(ids)
            ],
            "tts": {
                "provider": self.provider.provider,
                "model": req.model or self.provider.model,
                "voice": req.voice,
                "style": req.style,
                "fallback": self._fallback_info(),
                "requests": requests,
                "cost_usd": cost,
            },
            "music": track.as_episode(),
            "dropped": dropped,
            "warnings": warnings,
            "wave": list(mixed.wave),
            "created_at": _iso(self.clock(), self.cfg),
        }
        _write_json(self.folder / "episode.json", episode)
        self.conn.execute("UPDATE runs SET has_radio = 1 WHERE id = ?", (self.run_id,))
        pruned = retention.prune(self.cfg, self.clock())
        if pruned.wav_files or pruned.cache_entries:
            self._detail(
                f"retention: removed {pruned.wav_files} WAV file(s) of {pruned.wav_runs} older episode(s) and "
                f"{pruned.cache_entries} old cache entr{'y' if pruned.cache_entries == 1 else 'ies'}"
            )
        self.emit(
            {
                "type": "done",
                "job": "radio",
                "run_id": self.run_id,
                "duration_s": episode["duration_s"],
                "requests": result.requests,
                "cached": len(result.sections) - result.requests,
                "dropped": len(dropped),
                "tts_cost_usd": result.cost_usd,
                "tts_cost_note": self._cost_note(result),
                **_tts_models(result),
                **self.usage,
            }
        )
        return episode

    def _script(self, digest: dict, rewrite: bool) -> dict:
        if not rewrite:
            script = read_script(self.folder)
            if script is not None:
                self._detail("reusing radio/script.json (Rewrite script writes a new one)")
                return script
        plan = plan_for_run(self.cfg, self.run_id, digest)
        self._detail(f"section plan: {', '.join(p.id for p in plan)}")
        # A new script is new text, so every section needs a request: check the cap before the model writes it.
        status = self.provider.quota_status()
        fb = self.provider.fallback
        room = status.left + (fb.tts.quota_status().left if fb is not None else 0)
        if len(plan) > room:
            where = f"{status.left} of {status.cap}" if fb is None else f"{room} (main provider and fallback)"
            raise QuotaExceeded(
                f"{len(plan)} TTS request(s) needed but only {where} left today (local "
                f"count), so the script is not written; the count resets at {_when(status.resets_at, self.cfg)}",
                scope="local",
                resets_at=status.resets_at,
            )
        voice, style = self.cfg.tts.voice, self.cfg.tts.style
        inputs = {
            "plan": plan,
            "radio": self.cfg.radio,
            "run_date": _run_date(self.run_id),
            "profile": _read_profile(self.cfg.data_dir / "profile.md"),
            "section_limit": provider_section_limit(
                self.provider, language=self.cfg.radio.language, voice=voice, style=style
            ),
        }
        text_cfg = self.cfg.text_for("radio_script")
        result = generate(
            "radio_script",
            inputs,
            text_cfg,
            self.emit,
            self.cancel,
            adapter=self.adapter,
            run_dir=runs.run_dir(self.cfg.data_dir, self.run_id),
        )
        self.usage = result.usage.as_dict()
        script = {
            "language": self.cfg.radio.language,
            "sections": result.data["sections"],
            "usage": self.usage,
            "model": (result.answered_models or (text_cfg.model,))[-1],
        }
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_json(self.folder / "script.json", script)
        self._detail("radio/script.json written")
        return script

    def _fallback_info(self) -> dict | None:
        fb = self.provider.fallback
        if fb is None:
            return None
        return {"provider": fb.tts.provider, "model": fb.tts.model, "voice": fb.voice, "style": fb.style}

    def _cost_note(self, result) -> str | None:
        """Why this job's TTS cost is not known, for the job log ("cost unknown (no [tts.prices])"), else None."""
        if result.cost_usd is not None:
            return None
        main, fb = self.provider, self.provider.fallback
        for s in result.sections:
            if s.cached or s.cost_usd is not None:
                continue
            if fb is not None and (s.provider, s.model) != (main.provider, main.model):
                tts, table = fb.tts, "[tts.fallback.prices]"
            else:
                tts, table = main, "[tts.prices]"
            if tts.prices is None:
                return f"cost unknown (no {table})"
            return f"cost unknown ({s.provider} sends no token counts)"
        return None

    def _tts_totals(self, result) -> tuple[int, float | None]:
        """Requests (failed ones too) and cost of every radio job on this run, from `tts_usage`."""
        if self.job_id is None:
            return result.requests, result.cost_usd
        row = self.conn.execute(
            "SELECT COUNT(*), SUM(u.cost_usd), SUM(u.cost_usd IS NULL AND u.ok = 1) FROM tts_usage u "
            "JOIN jobs j ON j.id = u.job_id WHERE j.run_id = ? AND j.kind = 'radio' AND u.kind = 'request'",
            (self.run_id,),
        ).fetchone()
        requests, cost, unknown = int(row[0] or 0), row[1], int(row[2] or 0)
        return requests, (None if unknown or cost is None else round(float(cost), 6))

    def _stage(self, name: str) -> None:
        self.emit({"type": "stage", "stage": name})

    def _detail(self, text: str) -> None:
        self.emit({"type": "detail", "detail": text})

    def _check_cancel(self) -> None:
        if self.cancel.is_set():
            raise Cancelled("radio: cancelled")


def _tts_models(result) -> dict[str, list[str]]:
    """The TTS models of the sections sent in this job, for the job log: the ones the answers named, and the ones
    asked for when an answer named none (OpenAI-compatible /audio/speech names none). Never a guess."""
    answered: list[str] = []
    asked: list[str] = []
    for s in result.sections:
        if s.cached:
            continue
        if s.answered_model:
            if s.answered_model not in answered:
                answered.append(s.answered_model)
        elif s.model not in asked:
            asked.append(s.model)
    return {"tts_answered_models": answered, "tts_asked_models": asked}


def _run_date(run_id: str) -> dt.date:
    return dt.date(int(run_id[:4]), int(run_id[5:7]), int(run_id[8:10]))


def _iso(moment: dt.datetime, cfg: Config) -> str:
    return moment.astimezone(ZoneInfo(cfg.timezone)).isoformat(timespec="seconds")


def _read_profile(path: Path) -> str:
    """The reader profile for the script (who the listener is). Without one, the script is still written."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _when(moment: dt.datetime, cfg: Config) -> str:
    return moment.astimezone(ZoneInfo(cfg.timezone)).strftime("%Y-%m-%d %H:%M")


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
