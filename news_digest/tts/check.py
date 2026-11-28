"""Dropped text check (spec section 7, step 5).

A TTS model can skip part of the text and still report success (`finishReason: STOP`). In the M0.5 test,
`gemini-3.8-flash-lite-tts` skipped about 480 of 1,551 characters in section 5. So after each episode the app
compares the seconds of speech per character of every section with the median of the episode's sections, and flags
a section that is far below it.

Tuning (M0.5 numbers, speech span = first to last speech frame, characters = len(text)):
- Lite, per section: 0.0536 0.0544 0.0562 0.0535 0.0372 0.0589 0.0591 s/char, median 0.0544. Section 5 (text
  skipped) is at 0.68 of the median; the six complete sections are at 0.98 or more.
- Approved Flash episode, split at its breaks: 0.0570 0.0496 0.0521 0.0506 0.0512 0.0535 0.0558, median 0.0521.
  All complete; the lowest is at 0.95 of the median.
A threshold of 0.80 sits between 0.68 and 0.95 with room on both sides: it flags a section that lost about a fifth
of its text or more, and leaves the normal pace changes between sections (up to about 10%) alone.
"""

import statistics
from collections.abc import Sequence

from .base import DroppedText

# A section is flagged when its seconds of speech per character is below this share of the episode's median.
DROPPED_TEXT_RATIO = 0.80


def find_dropped_text(chars: Sequence[int], speech_s: Sequence[float]) -> list[DroppedText]:
    """The sections (0-based) whose speech per character is below DROPPED_TEXT_RATIO of the median."""
    if len(chars) != len(speech_s):
        raise ValueError("chars and speech_s must have the same length")
    rates = [(i, s / c) for i, (c, s) in enumerate(zip(chars, speech_s, strict=True)) if c > 0]
    if not rates:
        return []
    median = statistics.median(r for _, r in rates)
    if median <= 0:
        return []
    return [DroppedText(i, r, median) for i, r in rates if r < DROPPED_TEXT_RATIO * median]
