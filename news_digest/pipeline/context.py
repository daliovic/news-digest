"""Types of the run context that the digest step reads: history entries and the feedback summary.

They live here, not in `digest.py`, so `history.py` and `feedback.py` can build them while `digest.py` uses
those modules for its default steps. `digest.py` exports them too.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class HistoryEntry:
    run: str
    slug: str
    area: str
    status: str
    headline: str


@dataclass(frozen=True)
class FeedbackSummary:
    muted_topics: tuple[str, ...] = ()
    more_like: tuple[str, ...] = ()  # feedback lines of stories the reader liked
    less_like: tuple[str, ...] = ()  # feedback lines of stories the reader disliked
