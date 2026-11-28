"""radio/mix.py: the gain curve against the approved prototype, ID3 tags and chapters, and the episode length."""

import numpy as np
import pytest

from news_digest.radio import mix
from news_digest.radio.assemble import join_sections
from news_digest.radio.music import resolve
from news_digest.tts import audio
from tests.prototype_mix import prototype_gain
from tests.radio_helpers import has_ffmpeg, probe

needs_ffmpeg = pytest.mark.skipif(not has_ffmpeg(), reason="ffmpeg and ffprobe are needed for the mix")
MUSIC = "music/nastelbom-breaking-news-news-629327.mp3"


def tone(seconds, freq=220.0):
    n = round(seconds * mix.SR)
    return (0.5 * np.sin(2 * np.pi * freq * np.arange(n) / mix.SR)).astype(np.float32)


def silence(seconds):
    return np.zeros(round(seconds * mix.SR), dtype=np.float32)


def voice_of(parts):
    """A 48 kHz voice from ("t", s) tone and ("s", s) silence parts, as mix.load gives it."""
    return np.concatenate([tone(s) if kind == "t" else silence(s) for kind, s in parts])


# Three sections: word gaps (0.2 s and 0.3 s, too short to count), one 0.8 s pause (a swell), 2 s breaks.
SECTIONS = [
    [("t", 1.5), ("s", 0.2), ("t", 2.0)],
    [("t", 1.0), ("s", 0.8), ("t", 2.5), ("s", 0.3), ("t", 1.0)],
    [("t", 3.0)],
]


def joined_voice(sections, break_s=2.0):
    parts, breaks, at = [], [], 0.0
    for n, sec in enumerate(sections):
        if n:
            parts.append(("s", break_s))
            breaks.append((at, at + break_s))
            at += break_s
        parts += sec
        at += sum(s for _, s in sec)
    return voice_of(parts), breaks


def test_gain_curve_matches_the_prototype_within_half_a_db():
    voice, breaks = joined_voice(SECTIONS)
    target, gain_db = prototype_gain(voice)
    curve = mix.gain_curve(voice, breaks)
    assert curve.total == round(mix.INTRO * mix.SR) + len(voice) + round(7 * mix.SR)
    assert np.array_equal(curve.target_db, target)
    assert np.max(np.abs(curve.gain_db - gain_db)) < 0.5
    assert (curve.breaks, curve.pauses) == (2, 1)
    # the levels of the recipe: full intro, -20 dB under speech, -11 dB pauses, -4 dB breaks, full at the end
    assert set(np.unique(target)) == {0.0, -20.0, -11.0, -4.0}
    assert target[0] == 0.0 and target[-1] == 0.0


def test_a_long_pause_inside_a_section_is_not_a_break():
    """The prototype took any silence of 1.5 s or more as a section break; the port uses the known breaks."""
    voice, breaks = joined_voice([[("t", 2.0), ("s", 2.0), ("t", 2.0)], [("t", 2.0)]])
    target, _ = prototype_gain(voice)
    curve = mix.gain_curve(voice, breaks)
    assert (curve.breaks, curve.pauses) == (1, 1)
    assert int(np.sum(np.diff((target == mix.BREAK_DB).astype(int)) == 1)) == 2  # the prototype: 2 breaks
    differ = np.flatnonzero(curve.target_db != target)
    in_pause = (differ / mix.FPS - mix.INTRO >= 2.0) & (differ / mix.FPS - mix.INTRO <= 4.0)
    assert differ.size and in_pause.all()  # they differ only in that pause, which is -11 dB instead of -4 dB
    assert set(curve.target_db[differ]) == {mix.PAUSE_DB}


def test_silent_voice_is_an_error():
    with pytest.raises(mix.MixError):
        mix.gain_curve(silence(2.0))


def test_music_is_looped_with_a_crossfade():
    music = np.ones((3 * mix.SR, 2), dtype=np.float32)
    looped = mix.loop_music(music, 10 * mix.SR)
    assert looped.shape == (10 * mix.SR, 2)
    assert np.allclose(looped, 1.0)  # a crossfade of a constant is the constant


def test_ffmetadata_escapes_special_characters():
    text = mix.ffmetadata({"comment": 'Music: "A=B; #1" \\ x'}, [mix.Chapter("Money; banks", 0.0, 1.5)])
    assert r'comment=Music: "A\=B\; \#1" \\ x' in text
    assert "START=0\nEND=1500\ntitle=Money\\; banks" in text


@needs_ffmpeg
def test_mix_writes_an_mp3_with_the_expected_length_tags_and_chapters(tmp_path):
    paths = []
    for n, seconds in enumerate((2.0, 3.0, 1.5)):
        p = tmp_path / f"{n}.wav"
        p.write_bytes(audio.sine_wav(seconds, lead_s=0.2, trail_s=0.2))
        paths.append(p)
    joined = join_sections(paths, tmp_path / "voice.wav", 2.0)
    total = mix.INTRO + joined.duration_s + mix.OUTRO_FULL + mix.OUTRO_FADE
    starts = [0.0] + [mix.INTRO + s for s in joined.starts_s[1:]]
    ends = [*starts[1:], total]
    chapters = [mix.Chapter(t, s, e) for t, s, e in zip(("Intro", "Money", "Closing"), starts, ends, strict=True)]
    result = mix.mix(
        joined.path,
        resolve(MUSIC),
        tmp_path / "episode.mp3",
        breaks_s=joined.breaks_s,
        tags={"title": "Test episode", "comment": 'Music: "Breaking News" by nastelbom (Pixabay Content License)'},
        chapters=chapters,
    )
    assert result.duration_s == pytest.approx(total, abs=0.01)
    assert result.breaks == 2 and len(result.wave) == mix.WAVE_BARS
    assert all(1 <= v <= mix.WAVE_LEVELS for v in result.wave)
    info = probe(tmp_path / "episode.mp3")
    assert float(info["format"]["duration"]) == pytest.approx(total, abs=0.1)
    assert info["format"]["tags"]["comment"].startswith('Music: "Breaking News" by nastelbom')
    assert [c["tags"]["title"] for c in info["chapters"]] == ["Intro", "Money", "Closing"]
    assert [float(c["start_time"]) for c in info["chapters"]] == pytest.approx(starts, abs=0.001)
    assert not list(tmp_path.glob(".episode*"))


@needs_ffmpeg
def test_cancel_stops_the_mix_and_leaves_no_file(tmp_path):
    import threading

    p = tmp_path / "a.wav"
    p.write_bytes(audio.sine_wav(2.0))
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(mix.MixError, match="cancelled"):
        mix.mix(p, resolve(MUSIC), tmp_path / "episode.mp3", cancel=cancel)
    assert not (tmp_path / "episode.mp3").exists() and not list(tmp_path.glob(".episode*"))
