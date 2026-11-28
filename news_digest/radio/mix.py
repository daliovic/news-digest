"""Mix the voice over the music (spec section 7, step 7; architecture 3.6). Port of the prototype's mix_radio.py.

The recipe is the approved prototype's, with the same constants:
- both inputs are decoded by ffmpeg and loudness-normalized to -16 LUFS (true peak -1.5 dB), 48 kHz float;
- the music plays full for a 5 s intro and ducks just before the first word (0.15 s look-ahead);
- under speech it is at -20 dB, in pauses of 0.5 s or more at -11 dB, in section breaks at -4 dB;
- the gain is smoothed with one pole: 0.08 s going down, 0.30 s going up;
- after the last word the music is full again for 4 s, then fades out in 3 s;
- a track shorter than the episode is looped with a 2 s crossfade;
- the mix is normalized again to -16 LUFS and encoded as MP3 at 192 kbit/s.

What changed from the prototype:
- Section breaks are known (radio/assemble.py inserts them), so they are not detected: a silent run of the voice
  is a section break when it holds the middle of a known break. The prototype took every silence of 1.5 s or
  more as a break; on a voice whose only long silences are the inserted breaks both give the same curve.
- No soundfile: the mix is written to ffmpeg's stdin as raw float samples, in chunks, so the whole stereo mix
  is never held in memory at once.
- The MP3 gets ID3 tags (the music credit in the comment) and one ID3 chapter per section.

Needs numpy (the `radio` extra) and ffmpeg on PATH.
"""

import os
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from news_digest.radio import RadioError

SR, FPS = 48000, 100  # audio rate, gain frames per second
INTRO, OUTRO_FULL, OUTRO_FADE = 5.0, 4.0, 3.0
FULL_DB, UNDER_DB, PAUSE_DB, BREAK_DB = 0.0, -20.0, -11.0, -4.0
MIN_PAUSE, LOOKAHEAD, HOLD = 0.5, 0.15, 0.10  # seconds
ATTACK, RELEASE = 0.08, 0.30  # time constants: duck down fast, rise slowly
CROSSFADE = 2.0  # seconds, when the music is looped
LOUDNORM = "loudnorm=I=-16:TP=-1.5"
FINAL_LOUDNORM = "loudnorm=I=-16:TP=-1.5:LRA=11"
BITRATE = "192k"
CHUNK_S = 10.0  # seconds of mix sent to ffmpeg at a time
WAVE_BARS = 72  # bars of the player's waveform
WAVE_LEVELS = 10


class MixError(RadioError):
    """ffmpeg is missing or failed, or the voice has no speech."""


@dataclass(frozen=True)
class Chapter:
    title: str
    start_s: float  # in the episode
    end_s: float


@dataclass(frozen=True)
class GainCurve:
    total: int  # samples of the episode
    target_db: np.ndarray  # per gain frame (10 ms)
    gain_db: np.ndarray  # smoothed, per gain frame
    first: int  # first and last speech frame
    last: int

    @property
    def pauses(self) -> int:
        return int(np.sum(np.diff((self.target_db == PAUSE_DB).astype(int)) == 1))

    @property
    def breaks(self) -> int:
        return int(np.sum(np.diff((self.target_db == BREAK_DB).astype(int)) == 1))


@dataclass(frozen=True)
class MixResult:
    path: Path
    duration_s: float  # of the episode, from the sample count
    voice_offset_s: float  # where voice.wav starts in the episode (the music intro)
    pauses: int
    breaks: int
    wave: tuple[int, ...]  # WAVE_BARS levels from 1 to WAVE_LEVELS, for the player


def ffmpeg_path() -> str:
    path = shutil.which("ffmpeg")
    if path is None:
        raise MixError("ffmpeg is needed to mix the radio episode; install it (for example: apt install ffmpeg)")
    return path


def load(path: Path, channels: int, start: float = 0.0) -> np.ndarray:
    """Decode and loudness-normalize to -16 LUFS, 48 kHz float32, shape (samples, channels)."""
    cmd = [ffmpeg_path(), "-v", "error", "-ss", str(start), "-i", str(path), "-af", LOUDNORM]
    cmd += ["-ac", str(channels), "-ar", str(SR), "-f", "f32le", "-"]
    try:
        raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    except subprocess.CalledProcessError as e:
        message = e.stderr.decode("utf-8", "replace").strip().splitlines()
        raise MixError(f"ffmpeg cannot read {path.name}: {message[-1] if message else 'no details'}") from None
    samples = np.frombuffer(raw, dtype=np.float32)
    if samples.size < channels:
        raise MixError(f"{path.name} has no audio")
    return samples[: samples.size - samples.size % channels].reshape(-1, channels).copy()


def gain_curve(voice: np.ndarray, breaks_s: Sequence[tuple[float, float]] = ()) -> GainCurve:
    """The music gain for a mono voice at SR, placed after the INTRO. `breaks_s` are the known section breaks
    as (start, end) seconds in the voice."""
    v0 = int(INTRO * SR)
    total = v0 + len(voice) + int((OUTRO_FULL + OUTRO_FADE) * SR)
    hop = SR // FPS
    vt = np.zeros(total, dtype=np.float32)
    vt[v0 : v0 + len(voice)] = voice
    frames = len(vt) // hop
    rms = np.sqrt(np.mean(vt[: frames * hop].reshape(frames, hop) ** 2, axis=1))
    loud = rms[rms > 0]
    if loud.size == 0:
        raise MixError("the voice is silent")
    active = rms > 0.1 * np.percentile(loud, 95)
    idx = np.flatnonzero(active)
    if idx.size == 0:
        raise MixError("the voice has no speech")
    first, last = int(idx[0]), int(idx[-1])
    # close gaps shorter than MIN_PAUSE (pauses between words do not count)
    gap = 0
    for i in range(first, last + 1):
        if active[i]:
            if 0 < gap < MIN_PAUSE * FPS:
                active[i - gap : i] = True
            gap = 0
        else:
            gap += 1
    # look ahead (duck before the voice returns) and hold a little after it stops
    act = active.copy()
    for k in range(1, int(LOOKAHEAD * FPS) + 1):
        act[:-k] |= active[k:]
    for k in range(1, int(HOLD * FPS) + 1):
        act[k:] |= active[:-k]

    # the middle of each known break, as a gain frame on the episode timeline
    middles = [round((INTRO + (a + b) / 2) * FPS) for a, b in breaks_s]
    target = np.where(act, UNDER_DB, PAUSE_DB)
    run = 0
    for i in range(first, last + 2):  # silent runs inside the voice that hold a known break -> BREAK_DB
        if i <= last and not act[i]:
            run += 1
            continue
        if run and any(i - run <= m < i for m in middles):
            target[i - run : i] = BREAK_DB
        run = 0
    target[:first] = FULL_DB  # intro
    target[last + int(HOLD * FPS) + 1 :] = FULL_DB  # after the last word
    gain_db = np.empty(frames)
    g = FULL_DB
    a, r = np.exp(-1 / (ATTACK * FPS)), np.exp(-1 / (RELEASE * FPS))
    for i in range(frames):  # one-pole smoothing: fast going down, slow going up
        c = a if target[i] < g else r
        g = c * g + (1 - c) * target[i]
        gain_db[i] = g
    return GainCurve(total, target, gain_db, first, last)


def loop_music(music: np.ndarray, total: int) -> np.ndarray:
    """The music cut to `total` samples, looped with a crossfade when it is too short."""
    if len(music) < total:
        xf = int(CROSSFADE * SR)
        if len(music) <= xf:
            raise MixError("the music file is shorter than the crossfade")
        while len(music) < total:
            ramp = np.linspace(0, 1, xf)[:, None]
            music = np.concatenate([music[:-xf], music[-xf:] * (1 - ramp) + music[:xf] * ramp, music[xf:]])
    return music[:total]


def chunks(voice: np.ndarray, music: np.ndarray, curve: GainCurve) -> Iterator[np.ndarray]:
    """The stereo mix (float32), CHUNK_S seconds at a time."""
    v0 = int(INTRO * SR)
    hop = SR // FPS
    total = curve.total
    frame_pos = np.arange(len(curve.gain_db)) * hop
    frame_gain = 10 ** (curve.gain_db / 20)
    fade_at = total - int(OUTRO_FADE * SR)
    fade_len = total - fade_at
    step = int(CHUNK_S * SR)
    for start in range(0, total, step):
        end = min(start + step, total)
        n = np.arange(start, end)
        gain = np.interp(n, frame_pos, frame_gain).astype(np.float32)
        faded = n >= fade_at
        if faded.any():  # np.linspace(1, 0, fade_len) ** 2, for these samples
            j = n[faded] - fade_at
            gain[faded] *= ((1 - j / (fade_len - 1)) ** 2).astype(np.float32)
        vt = np.zeros(end - start, dtype=np.float32)
        a, b = max(start, v0), min(end, v0 + len(voice))
        if a < b:
            vt[a - start : b - start] = voice[a - v0 : b - v0]
        yield (music[start:end] * gain[:, None] + vt[:, None]).astype(np.float32)


def mix(
    voice_path: Path,
    music_path: Path,
    out_mp3: Path,
    *,
    breaks_s: Sequence[tuple[float, float]] = (),
    music_start: float = 0.0,
    tags: Mapping[str, str] | None = None,
    chapters: Sequence[Chapter] = (),
    cancel: threading.Event | None = None,
) -> MixResult:
    """Mix `voice_path` (voice.wav) over `music_path` into `out_mp3`, with ID3 tags and chapters."""
    voice = load(voice_path, 1)[:, 0]
    music = load(music_path, 2, music_start)
    curve = gain_curve(voice, breaks_s)
    music = loop_music(music, curve.total)
    bars = np.zeros(WAVE_BARS)
    bar_len = max(1, -(-curve.total // WAVE_BARS))
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_mp3.with_name(f".{out_mp3.stem}.{os.getpid()}.tmp.mp3")
    with tempfile.TemporaryDirectory(prefix="news-digest-mix-") as folder:
        meta = Path(folder) / "meta.txt"
        meta.write_text(ffmetadata(tags or {}, chapters), encoding="utf-8")
        cmd = [ffmpeg_path(), "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "-"]
        cmd += ["-f", "ffmetadata", "-i", str(meta), "-map", "0:a", "-map_metadata", "1", "-map_chapters", "1"]
        cmd += ["-af", FINAL_LOUDNORM, "-ar", str(SR), "-c:a", "libmp3lame", "-b:a", BITRATE]
        cmd += ["-id3v2_version", "3", "-f", "mp3", str(tmp)]
        errors = Path(folder) / "ffmpeg.log"
        with errors.open("wb") as log:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log)
            try:
                pos = 0
                for block in chunks(voice, music, curve):
                    if cancel is not None and cancel.is_set():
                        raise MixError("cancelled while mixing")
                    _add_bars(bars, block, pos, bar_len)
                    pos += len(block)
                    proc.stdin.write(block.tobytes())
                proc.stdin.close()
                code = proc.wait()
            except BaseException:
                proc.kill()
                proc.wait()
                tmp.unlink(missing_ok=True)
                raise
        if code != 0:
            tmp.unlink(missing_ok=True)
            lines = errors.read_text("utf-8", "replace").strip().splitlines()
            raise MixError(f"ffmpeg failed to encode the episode: {lines[-1] if lines else f'exit code {code}'}")
    os.replace(tmp, out_mp3)
    return MixResult(out_mp3, curve.total / SR, INTRO, curve.pauses, curve.breaks, _levels(bars))


def ffmetadata(tags: Mapping[str, str], chapters: Sequence[Chapter]) -> str:
    """An ffmpeg FFMETADATA1 file: global tags, then one [CHAPTER] per chapter (times in milliseconds)."""
    lines = [";FFMETADATA1"]
    lines += [f"{_escape(k)}={_escape(v)}" for k, v in tags.items()]
    for c in chapters:
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={round(c.start_s * 1000)}", f"END={round(c.end_s * 1000)}"]
        lines.append(f"title={_escape(c.title)}")
    return "\n".join(lines) + "\n"


def _escape(value: str) -> str:
    """FFMETADATA escapes '=', ';', '#', '\\' and newlines with a backslash."""
    out = []
    for ch in str(value):
        if ch in "=;#\\\n":
            out.append("\\")
        out.append(ch)
    return "".join(out)


def _add_bars(bars: np.ndarray, block: np.ndarray, pos: int, bar_len: int) -> None:
    mono = block.mean(axis=1)
    index = (np.arange(pos, pos + len(block)) // bar_len).clip(0, len(bars) - 1)
    bars += np.bincount(index, weights=mono.astype(np.float64) ** 2, minlength=len(bars))


def _levels(bars: np.ndarray) -> tuple[int, ...]:
    rms = np.sqrt(bars)
    top = rms.max()
    if top <= 0:
        return (1,) * len(bars)
    return tuple(int(x) for x in np.clip(np.ceil(rms / top * WAVE_LEVELS), 1, WAVE_LEVELS))
