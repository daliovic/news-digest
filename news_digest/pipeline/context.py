"""The feedback summary that the digest run reads.

It lives here, not in `digest.py`, so `feedback.py` can build it while `digest.py` uses that module for its
default steps. `digest.py` exports it too.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class FeedbackSummary:
    muted_topics: tuple[str, ...] = ()
    more_like: tuple[str, ...] = ()  # feedback lines of stories the reader liked
    less_like: tuple[str, ...] = ()  # feedback lines of stories the reader disliked
