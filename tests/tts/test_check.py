"""Dropped text check, tuned on the real per-section numbers of the M0.5 test.

Source: ~/workspaces/misc/news-digest-tts-test/analysis.json (REPORT.md has the same values). Speech span
is the time from the first to the last speech frame; characters are len(text) of each section.
"""

import pytest

from news_digest.tts import audio
from news_digest.tts.base import TtsRequest
from news_digest.tts.check import DROPPED_TEXT_RATIO, find_dropped_text
from news_digest.tts.fake import FakeTTS

# gemini-3.8-flash-lite-tts, one request per section. Section 5 skipped about 480 characters (finishReason STOP).
M05_LITE_CHARS = [874, 1152, 1452, 1431, 1551, 822, 281]
M05_LITE_SPEECH_S = [46.89, 62.62, 81.63, 76.52, 57.77, 48.45, 16.60]

# The approved gemini-3.8-flash-tts episode (one request), split at its 2.0 s breaks. Every section is complete.
M05_APPROVED_CHARS = [874, 1152, 1452, 1431, 1551, 822, 281]
M05_APPROVED_SPEECH_S = [49.86, 57.09, 75.62, 72.37, 79.35, 43.96, 15.67]


def test_m05_lite_flags_only_section_5():
    dropped = find_dropped_text(M05_LITE_CHARS, M05_LITE_SPEECH_S)
    assert [d.index for d in dropped] == [4]
    assert dropped[0].ratio == pytest.approx(0.68, abs=0.01)


def test_m05_approved_episode_flags_nothing():
    assert find_dropped_text(M05_APPROVED_CHARS, M05_APPROVED_SPEECH_S) == []


def test_threshold_has_room_on_both_sides():
    """The six complete Lite sections and all approved sections sit well above the threshold; section 5 well below."""
    for chars, speech in ((M05_LITE_CHARS, M05_LITE_SPEECH_S), (M05_APPROVED_CHARS, M05_APPROVED_SPEECH_S)):
        rates = [s / c for c, s in zip(chars, speech, strict=True)]
        median = sorted(rates)[len(rates) // 2]
        for i, r in enumerate(rates):
            if (chars, i) != (M05_LITE_CHARS, 4):
                assert r / median >= DROPPED_TEXT_RATIO + 0.1
    lite_rates = [s / c for c, s in zip(M05_LITE_CHARS, M05_LITE_SPEECH_S, strict=True)]
    assert lite_rates[4] / sorted(lite_rates)[3] <= DROPPED_TEXT_RATIO - 0.1


def test_edge_cases():
    assert find_dropped_text([], []) == []
    assert find_dropped_text([100], [1.0]) == []  # one section is its own median
    assert find_dropped_text([0, 100], [0.0, 5.0]) == []  # a section without characters is left out
    with pytest.raises(ValueError):
        find_dropped_text([1], [])


def test_speech_span_leaves_out_edge_silence():
    wav = audio.sine_wav(2.0, lead_s=0.5, trail_s=0.7)
    assert audio.wav_info(wav).duration_s == pytest.approx(3.2)
    assert audio.speech_span_s(wav) == pytest.approx(2.0, abs=0.02)


def test_speech_span_of_silence_is_zero():
    assert audio.speech_span_s(audio.samples_to_wav(b"\x00\x00" * 2400)) == 0.0


SECTIONS = [
    "intro " * 40,
    "act now story " * 30,
    "money and banks " * 35,
    "work and security " * 40,
    "daily life and world " * 20,
    "outro " * 12,
]


def test_flags_a_fake_tts_section_that_is_cut_short(common, tmp_path):
    tts = FakeTTS(cut_short={3: 0.69}, **common)  # like M0.5 section 5: about 31% of the text skipped
    req = TtsRequest(sections=SECTIONS, language="en", voice="Aoede")
    result = tts.synthesize(req, tmp_path / "out")
    assert [d.index for d in result.dropped] == [3]
    assert result.dropped[0].ratio == pytest.approx(0.69, abs=0.03)


def test_does_not_flag_complete_fake_tts_sections(common, tmp_path):
    result = FakeTTS(**common).synthesize(TtsRequest(sections=SECTIONS, language="en", voice="Aoede"), tmp_path / "o")
    assert result.dropped == ()
    for s in result.sections:
        assert s.speech_s_per_char == pytest.approx(0.055, rel=0.02)
