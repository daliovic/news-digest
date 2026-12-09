"""pipeline/refs.py: ref resolution for display (spec 4.2)."""

import datetime as dt
import json
from zoneinfo import ZoneInfo

import pytest

from news_digest.pipeline.refs import build_refs, format_time, is_day_only, load_refs, normalize_ref, safe_url


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def v2(fixtures):
    return build_refs(load(fixtures / "raw.json"), load(fixtures / "articles.json"))


def test_v2_feed_item(v2):
    r = v2.get("3")
    assert r.url == "https://security.example.com/2026/11/router-patch"
    assert r.discussion_url.endswith("#comments")
    assert r.source == "Example Security Wire"
    assert r.published == dt.datetime(2026, 11, 27, 12, 5, tzinfo=dt.UTC)
    assert r.article_status == "paywall"


def test_reddit_item_has_score_and_comments(v2):
    r = v2.get("r2")
    assert (r.score, r.comments, r.source) == (640, 88, "r/examplehomelab")
    assert r.is_reddit and r.url == "https://news.example.com/2026/11/nas-updates-end"


def test_article_ref_takes_display_data_from_its_source_item(v2):
    a1 = v2.get("a1")
    assert a1.is_article
    assert a1.url == "https://security.example.com/2026/11/examplia-bank-skimming"
    assert a1.source == "Example Security Wire" and a1.article_status == "ok"
    assert a1.published == v2.get("2").published


def test_google_news_item_shows_the_outlet_and_is_feed_text_only(v2):
    r = v2.get("10")
    assert r.source == "Sampleton Times" and r.feed == "Sampleton news (Google News)"
    assert r.feed_text_only and v2.get("a4").feed_text_only


def test_unknown_refs(v2):
    assert v2.get("999") is None and v2.get("a99") is None and v2.get(None) is None


def test_v1_int_ids(fixtures):
    refs = load_refs(fixtures / "v1" / "archive" / "2026-11-23-0800")
    assert refs.get(1).source == "Example Security Wire"
    assert refs.get("1") is refs.get(1)
    assert refs.get(4).source == "Sampleton Times" and refs.get(4).via_google_news


def test_missing_files_give_an_empty_index(tmp_path):
    assert len(load_refs(tmp_path)) == 0
    (tmp_path / "raw.json").write_text("{broken", encoding="utf-8")
    assert len(load_refs(tmp_path)) == 0


@pytest.mark.parametrize(
    "url",
    ["javascript:alert(1)", "data:text/html,x", "/relative", "https://", "https:///x", "http://a b", "ftp://x", 5],
)
def test_unsafe_urls_are_dropped(url):
    assert safe_url(url) is None
    assert build_refs({"items": [{"ref": "1", "url": url}]}).get("1").url is None


def test_safe_urls_are_kept():
    assert safe_url(" https://example.com/a?b=1 ") == "https://example.com/a?b=1"


@pytest.mark.parametrize("value,expected", [("12", "12"), (12, "12"), ("r3", "r3"), ("a1", "a1")])
def test_normalize_ref(value, expected):
    assert normalize_ref(value) == expected


@pytest.mark.parametrize("value", [True, -1, 1.5, "x1", "1 ", "../1", ""])
def test_normalize_ref_refuses(value):
    assert normalize_ref(value) is None


def test_format_time_in_the_configured_zone():
    tz = ZoneInfo("Africa/Tunis")
    today = dt.date(2026, 11, 28)
    assert format_time(dt.datetime(2026, 11, 28, 5, 10, tzinfo=dt.UTC), tz, today) == "06:10"
    assert format_time(dt.datetime(2026, 11, 27, 17, 40, tzinfo=dt.UTC), tz, today) == "Fri 18:40"
    assert format_time(dt.datetime(2026, 11, 10, 8, 0, tzinfo=dt.UTC), tz, today) == "10 Nov 09:00"
    assert format_time(None, tz, today) == ""


def test_a_time_known_only_to_the_day_shows_the_date_alone():
    """A web search hit dated only to the day ("0 days ago") is written as a date: never a time like "01:00"."""
    tz = ZoneInfo("Africa/Tunis")
    today = dt.date(2026, 11, 28)
    when = dt.datetime(2026, 11, 28, tzinfo=dt.UTC)
    assert format_time(when, tz, today, day_only=True) == "28 Nov"
    assert format_time(when, ZoneInfo("America/New_York"), today, day_only=True) == "28 Nov"  # not the day before
    assert is_day_only("2026-11-28") and not is_day_only("2026-11-28T07:00+00:00") and not is_day_only(None)


def test_feed_text_only_means_tried_without_text(v2):
    assert v2.get("3").feed_text_only  # paywall
    assert v2.get("6").feed_text_only  # failed
    assert not v2.get("2").feed_text_only  # read, status ok
    assert not v2.get("1").feed_text_only  # never read
