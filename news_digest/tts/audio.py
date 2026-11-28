"""WAV helpers for the TTS layer (standard library only, no numpy).

Every section the TTS layer returns is a WAV file with 24 kHz, mono, 16-bit samples. Providers send either a
complete WAV file or raw 16-bit PCM; both are turned into that one format here. Other formats are refused with
BadAudio (the layer does not resample).
"""

import array
import io
import math
import re
import sys
import wave
from dataclasses import dataclass

from .base import BadAudio

SAMPLE_RATE = 24_000
CHANNELS = 1
SAMPLE_WIDTH = 2  # bytes, 16-bit
FORMAT_ID = "wav-24000-mono-s16"  # part of the cache key

# Speech detection for the speech span, the same rule as the M0.5 analysis (news-digest-tts-test/analyze.py):
# 10 ms frames, a frame is speech when its RMS is over 10% of the 95th percentile of the non-silent frames.
FRAME_S = 0.01
SPEECH_LEVEL = 0.1
SPEECH_PERCENTILE = 95.0

_RATE = re.compile(r"rate=(\d+)")
_PCM_MIME = re.compile(r"^audio/(pcm|l16)\b|codec=pcm", re.IGNORECASE)


@dataclass(frozen=True)
class WavInfo:
    frames: int
    duration_s: float


def wav_info(data: bytes) -> WavInfo:
    """Check that `data` is a 24 kHz mono 16-bit WAV file with audio in it."""
    try:
        with wave.open(io.BytesIO(data)) as w:
            rate, channels, width, frames = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
            payload = w.readframes(frames)
    except (wave.Error, EOFError) as e:
        raise BadAudio(f"the audio is not a readable WAV file ({e})") from e
    if (rate, channels, width) != (SAMPLE_RATE, CHANNELS, SAMPLE_WIDTH):
        raise BadAudio(
            f"the audio is {rate} Hz, {channels} channel(s), {width * 8}-bit; expected 24000 Hz, mono, 16-bit"
        )
    if frames == 0 or len(payload) < frames * SAMPLE_WIDTH:
        raise BadAudio("the audio is empty or cut off")
    return WavInfo(frames, frames / SAMPLE_RATE)


def pcm_to_wav(pcm: bytes, mime_type: str = "") -> bytes:
    """Wrap raw 16-bit mono PCM in a WAV header. The rate comes from `rate=` in the MIME type (default 24 kHz)."""
    m = _RATE.search(mime_type)
    rate = int(m[1]) if m else SAMPLE_RATE
    if rate != SAMPLE_RATE:
        raise BadAudio(f"the audio is raw PCM at {rate} Hz; expected 24000 Hz")
    if not pcm or len(pcm) % SAMPLE_WIDTH:
        raise BadAudio("the raw PCM audio is empty or has an odd number of bytes")
    return samples_to_wav(pcm)


def to_wav(data: bytes, mime_type: str = "") -> tuple[bytes, WavInfo]:
    """A provider's audio as checked 24 kHz mono 16-bit WAV bytes.

    A RIFF header means a WAV file. Without one, the bytes are taken as raw PCM only when the MIME type says so
    (audio/pcm, audio/L16 or codec=pcm). Anything else (MP3, an unknown type) is BadAudio, so it is never cached.
    """
    if data[:4] == b"RIFF":
        wav = data
    elif _PCM_MIME.search(mime_type.strip()):
        wav = pcm_to_wav(data, mime_type)
    else:
        raise BadAudio(f"the audio is neither WAV nor raw PCM (type {mime_type.strip() or 'not given'})")
    return wav, wav_info(wav)


def samples_to_wav(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(CHANNELS)
        w.setsampwidth(SAMPLE_WIDTH)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return buf.getvalue()


def read_samples(data: bytes) -> array.array:
    """The 16-bit samples of a checked WAV file."""
    wav_info(data)
    with wave.open(io.BytesIO(data)) as w:
        samples = array.array("h", w.readframes(w.getnframes()))
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def speech_span_s(data: bytes) -> float:
    """Seconds from the first to the last speech frame (silence at the start and the end is left out)."""
    samples = read_samples(data)
    hop = int(SAMPLE_RATE * FRAME_S)
    count = len(samples) // hop
    rms = []
    for i in range(count):
        frame = samples[i * hop : (i + 1) * hop]
        rms.append(math.sqrt(math.sumprod(frame, frame) / hop) / 32768)
    loud = sorted(r for r in rms if r > 0)
    if not loud:
        return 0.0
    level = SPEECH_LEVEL * _percentile(loud, SPEECH_PERCENTILE)
    active = [i for i, r in enumerate(rms) if r > level]
    if not active:
        return 0.0
    return (active[-1] - active[0] + 1) * FRAME_S


def _percentile(ordered: list[float], pct: float) -> float:
    """Linear interpolation between the closest ranks (the numpy default)."""
    pos = (len(ordered) - 1) * pct / 100
    low = math.floor(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def sine_wav(seconds: float, *, freq: float = 220.0, lead_s: float = 0.0, trail_s: float = 0.0) -> bytes:
    """A test tone: `lead_s` of silence, `seconds` of a sine wave at half scale, then `trail_s` of silence."""
    tone = round(seconds * SAMPLE_RATE)
    step = 2 * math.pi * freq / SAMPLE_RATE
    samples = array.array("h", [0] * round(lead_s * SAMPLE_RATE))
    samples.extend(int(16384 * math.sin(step * i)) for i in range(tone))
    samples.extend([0] * round(trail_s * SAMPLE_RATE))
    if sys.byteorder == "big":
        samples.byteswap()
    return samples_to_wav(samples.tobytes())
