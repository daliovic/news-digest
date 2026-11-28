"""radio/assemble.py: join section WAVs with silence and record the section starts."""

import wave

import pytest

from news_digest.radio.assemble import join_sections
from news_digest.tts import audio
from news_digest.tts.base import BadAudio


def write(path, seconds):
    path.write_bytes(audio.sine_wav(seconds))
    return path


def test_join_puts_the_break_between_sections_and_records_starts(tmp_path):
    paths = [write(tmp_path / f"{n}.wav", s) for n, s in enumerate((1.0, 2.5, 0.5))]
    joined = join_sections(paths, tmp_path / "voice.wav", 2.0)
    assert joined.starts_s == (0.0, 3.0, 7.5)
    assert joined.ends_s == (1.0, 5.5, 8.0)
    assert joined.breaks_s == ((1.0, 3.0), (5.5, 7.5))
    assert joined.duration_s == pytest.approx(8.0)
    with wave.open(str(joined.path)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (24000, 1, 2)
        assert w.getnframes() == 8 * 24000
    samples = audio.read_samples(joined.path.read_bytes())
    assert not any(samples[24000 + 10 : 3 * 24000 - 10])  # the break is silence
    assert any(samples[3 * 24000 : 3 * 24000 + 200])  # the second section starts exactly there


def test_one_section_has_no_break(tmp_path):
    joined = join_sections([write(tmp_path / "a.wav", 1.2)], tmp_path / "voice.wav", 2.0)
    assert joined.starts_s == (0.0,) and joined.breaks_s == ()


def test_a_section_in_another_format_is_refused_and_leaves_no_file(tmp_path):
    good = write(tmp_path / "a.wav", 1.0)
    bad = tmp_path / "b.wav"
    with wave.open(str(bad), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\0\0\0\0" * 100)
    with pytest.raises(BadAudio):
        join_sections([good, bad], tmp_path / "voice.wav", 2.0)
    assert not (tmp_path / "voice.wav").exists()
    assert not list(tmp_path.glob(".voice.wav*"))


def test_no_sections_is_an_error(tmp_path):
    with pytest.raises(ValueError):
        join_sections([], tmp_path / "voice.wav", 2.0)
