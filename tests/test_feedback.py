"""Feedback summary from SQLite (pipeline/feedback.py)."""

import datetime as dt

import pytest

from news_digest.pipeline.digest import FeedbackSummary
from news_digest.pipeline.feedback import feedback_step, feedback_summary
from news_digest.store import db as store_db
from news_digest.store.prefs import set_pref

NOW = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.UTC)


@pytest.fixture
def conn(tmp_path):
    c = store_db.connect(tmp_path / "app.db")
    yield c
    c.close()


def add(
    conn, key, kind, headline, *, days_ago=1.0, run="2026-11-27-0800", area="security", source="Wire", undone=False
):
    when = (NOW - dt.timedelta(days=days_ago)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO feedback (run_id, item_key, kind, area, headline, source, created_at, undone_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (run, key, kind, area, headline, source, when, when if undone else None),
    )


def test_empty_database_gives_an_empty_summary(conn):
    assert feedback_summary(conn, now=NOW) == FeedbackSummary()


def test_up_and_down_events_become_lines_newest_first(conn):
    add(conn, "a", "up", "Older liked story", days_ago=3)
    add(conn, "b", "up", "Newer liked story", days_ago=1, area=None, source=None)
    add(conn, "c", "down", "Disliked story", days_ago=2, area="forums", source="Hacker News")
    add(conn, "d", "done", "Done story")
    summary = feedback_summary(conn, now=NOW)
    assert summary.more_like == ("Newer liked story", "[security] Older liked story (Wire)")
    assert summary.less_like == ("[forums] Disliked story (Hacker News)",)


def test_old_and_undone_events_are_left_out(conn):
    add(conn, "a", "up", "Too old", days_ago=61)
    add(conn, "b", "up", "Undone", undone=True)
    add(conn, "c", "down", "In the window", days_ago=59)
    summary = feedback_summary(conn, now=NOW)
    assert summary.more_like == ()
    assert summary.less_like == ("[security] In the window (Wire)",)
    assert feedback_summary(conn, now=NOW, days=10).less_like == ()


def test_only_the_newest_of_up_and_down_counts_for_one_item(conn):
    add(conn, "a", "up", "Changed mind", days_ago=2)
    add(conn, "a", "down", "Changed mind", days_ago=1)
    add(conn, "a", "up", "Same key in another run", run="2026-11-26-0800", days_ago=3)
    summary = feedback_summary(conn, now=NOW)
    assert summary.less_like == ("[security] Changed mind (Wire)",)
    assert summary.more_like == ("[security] Same key in another run (Wire)",)


def test_limit_and_repeated_lines(conn):
    for i in range(25):
        add(conn, f"k{i}", "up", f"Story {i}", days_ago=1 + i / 100)
    add(conn, "again", "up", "story 0", days_ago=0.5, area="security", source="Wire")
    summary = feedback_summary(conn, now=NOW)
    assert len(summary.more_like) == 20
    assert summary.more_like[0] == "[security] story 0 (Wire)"
    assert "[security] Story 0 (Wire)" not in summary.more_like  # the same line in other case counts once


def test_bad_times_are_skipped(conn):
    conn.execute(
        "INSERT INTO feedback (run_id, item_key, kind, headline, created_at) VALUES (?, ?, ?, ?, ?)",
        ("2026-11-27-0800", "x", "up", "Bad time", "yesterday"),
    )
    assert feedback_summary(conn, now=NOW).more_like == ()


def test_muted_topics_come_from_prefs(conn):
    set_pref(conn, "muted_topics", ["celebrity gossip", " ", 3, "Celebrity Gossip", "sports"])
    assert feedback_summary(conn, now=NOW).muted_topics == ("celebrity gossip", "sports")
    set_pref(conn, "muted_topics", "not a list")
    assert feedback_summary(conn, now=NOW).muted_topics == ()


def test_feedback_step_uses_the_clock(conn):
    add(conn, "a", "up", "Liked", days_ago=1)
    assert feedback_step(conn, now=lambda: NOW)().more_like == ("[security] Liked (Wire)",)
    later = NOW + dt.timedelta(days=90)
    assert feedback_step(conn, now=lambda: later)().more_like == ()
