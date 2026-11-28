"""Join the section WAVs into `voice.wav` with silence between them (spec section 7, step 6).

Standard library only (`wave`). Every section is a 24 kHz mono 16-bit WAV (the TTS layer's format), so the join
is a plain copy of samples with `break_s` of zero samples between two sections. The start of every section in
`voice.wav` is known exactly from the sample counts, so nothing has to be detected afterwards (no whisper).
"""

import os
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from news_digest.tts import audio


@dataclass(frozen=True)
class Joined:
    path: Path
    duration_s: float
    starts_s: tuple[float, ...]  # where each section starts in voice.wav
    ends_s: tuple[float, ...]  # where each section ends (its last sample) in voice.wav

    @property
    def breaks_s(self) -> tuple[tuple[float, float], ...]:
        """The inserted silences, as (start, end) in voice.wav: from the end of one section to the next start."""
        return tuple(zip(self.ends_s[:-1], self.starts_s[1:], strict=True))


def join_sections(paths: Sequence[Path], out: Path, break_s: float) -> Joined:
    """Write `out` (voice.wav): the sections in order with `break_s` seconds of silence between them."""
    if not paths:
        raise ValueError("no sections to join")
    if break_s < 0:
        raise ValueError("break_s must not be negative")
    gap = b"\x00" * (round(break_s * audio.SAMPLE_RATE) * audio.SAMPLE_WIDTH)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    starts, ends = [], []
    frames = 0
    try:
        with wave.open(str(tmp), "wb") as w:
            w.setnchannels(audio.CHANNELS)
            w.setsampwidth(audio.SAMPLE_WIDTH)
            w.setframerate(audio.SAMPLE_RATE)
            for n, path in enumerate(paths):
                data = path.read_bytes()
                info = audio.wav_info(data)  # raises BadAudio for another format
                if n:
                    w.writeframes(gap)
                    frames += len(gap) // audio.SAMPLE_WIDTH
                starts.append(frames / audio.SAMPLE_RATE)
                with wave.open(str(path), "rb") as r:
                    w.writeframes(r.readframes(info.frames))
                frames += info.frames
                ends.append(frames / audio.SAMPLE_RATE)
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    return Joined(out, frames / audio.SAMPLE_RATE, tuple(starts), tuple(ends))
