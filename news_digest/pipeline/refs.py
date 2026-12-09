"""Resolve refs ("12", "rN", "sN", "aN") to display data (spec 4.2).

A digest names its sources only by ref. This module reads a run's `raw.json` (and `articles.json` when it
exists) and turns each ref into what a page shows: the link, the source name, the time, points and comments.

Both formats are read:
- version 2 `raw.json`: every item has a string `ref` ("12" for a feed item, "rN" for a Reddit post).
- version 1 `raw.json` (today's archive): every item has an int `id`, used here as the ref "<id>".

`articles.json` adds `aN` refs. An article ref shows the article's final URL and takes its source, time,
points and comments from the feed item it was read from (`source_ref`).

Only http and https links are ever returned: anything else (javascript:, data:, relative paths) becomes None,
so text from feeds can never add a script link to a page.
"""

import datetime as dt
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

REF = re.compile(r"^[rsa]?[0-9]{1,7}$")
ARTICLE_STATUSES = ("ok", "paywall", "failed", "feed_only")


@dataclass(frozen=True)
class Ref:
    """Display data of one ref. Any field may be missing: the page shows only what exists."""

    ref: str
    url: str | None = None
    discussion_url: str | None = None
    source: str | None = None  # the outlet for a Google News item, else the feed or forum name
    feed: str | None = None  # the source entry the item came from (for "Mute this source")
    published: dt.datetime | None = None
    day_only: bool = False  # `published` is a date with no time (a web search hit dated only to the day)
    score: int | None = None
    comments: int | None = None
    title: str | None = None
    via_google_news: bool = False
    article_status: str | None = None  # for "aN" refs, or for an item that has an article

    @property
    def is_article(self) -> bool:
        return self.ref.startswith("a")

    @property
    def is_reddit(self) -> bool:
        return self.ref.startswith("r")

    @property
    def feed_text_only(self) -> bool:
        """True when the read step tried this ref and got no article text (paywall, failed or `feed_only`),
        or could not try it (a Google News item, whose link is never fetched)."""
        return self.via_google_news or self.article_status in ("paywall", "failed", "feed_only")


class RefIndex:
    """All refs of one run."""

    def __init__(self, refs: dict[str, Ref] | None = None):
        self._refs = dict(refs or {})

    def __contains__(self, ref: object) -> bool:
        return isinstance(ref, str) and ref in self._refs

    def __len__(self) -> int:
        return len(self._refs)

    def get(self, ref: Any) -> Ref | None:
        """The Ref for a string or int ref, or None when it is unknown."""
        key = normalize_ref(ref)
        return self._refs.get(key) if key is not None else None


def normalize_ref(ref: Any) -> str | None:
    """A ref ("12", 12, "r3", "a1") as a string; None for anything else (bools, floats, bad strings)."""
    if isinstance(ref, bool):
        return None
    if isinstance(ref, int):
        return str(ref) if ref >= 0 else None
    if isinstance(ref, str) and REF.match(ref):
        return ref
    return None


def safe_url(value: Any) -> str | None:
    """The URL when it is an absolute http or https URL without spaces or control characters, else None."""
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url.lower().startswith(("https://", "http://")) or len(url) > 4000:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return None
    if len(url.split("://", 1)[1].split("/", 1)[0]) == 0:  # "https:///path" has no host
        return None
    return url


def parse_time(value: Any) -> dt.datetime | None:
    """An ISO 8601 time with an offset (as in raw.json), or None. A time without an offset is taken as UTC."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.UTC)


def load_refs(run_dir: Path) -> RefIndex:
    """Read `raw.json` and `articles.json` of a run folder. Missing or broken files give an empty index."""
    raw = _read_json(run_dir / "raw.json")
    articles = _read_json(run_dir / "articles.json")
    return build_refs(raw, articles)


def build_refs(raw: Any, articles: Any = None) -> RefIndex:
    """Build the index from parsed `raw.json` and `articles.json` data (either may be None)."""
    refs: dict[str, Ref] = {}
    items = raw.get("items") if isinstance(raw, dict) else None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        key = normalize_ref(item.get("ref")) if "ref" in item else normalize_ref(item.get("id"))
        if key is None or key.startswith("a"):
            continue
        refs[key] = _item_ref(key, item)

    entries = articles.get("articles") if isinstance(articles, dict) else None
    for art in entries if isinstance(entries, list) else []:
        if not isinstance(art, dict):
            continue
        key = normalize_ref(art.get("ref"))
        if key is None or not key.startswith("a"):
            continue
        status = art.get("status") if art.get("status") in ARTICLE_STATUSES else None
        source = refs.get(normalize_ref(art.get("source_ref")) or "")
        if source is not None:
            refs[source.ref] = _replace(source, article_status=status)
            source = refs[source.ref]
        refs[key] = Ref(
            ref=key,
            url=safe_url(art.get("url")) or (source.url if source else None),
            discussion_url=source.discussion_url if source else None,
            source=source.source if source else None,
            feed=source.feed if source else None,
            published=source.published if source else None,
            day_only=source.day_only if source else False,
            score=source.score if source else None,
            comments=source.comments if source else None,
            title=source.title if source else None,
            via_google_news=source.via_google_news if source else False,
            article_status=status,
        )
    return RefIndex(refs)


def is_day_only(value: Any) -> bool:
    """True for a date with no time, like "2026-12-08" (raw.json writes a time known only to the day so)."""
    return isinstance(value, str) and len(value) == 10 and parse_time(value) is not None


def format_time(when: dt.datetime | None, tz: ZoneInfo, today: dt.date, day_only: bool = False) -> str:
    """Short time for an item: "07:12" on the run's day, "Fri 18:40" within a week before, else "21 Nov 18:40".
    A time known only to the day shows its date alone ("8 Dec"), never a time of day."""
    if when is None:
        return ""
    if day_only:
        return f"{when.day} {when.strftime('%b')}"
    local = when.astimezone(tz)
    days = (today - local.date()).days
    if days == 0:
        return local.strftime("%H:%M")
    if 0 < days < 7:
        return local.strftime("%a %H:%M")
    return f"{local.day} {local.strftime('%b %H:%M')}"


def _item_ref(key: str, item: dict) -> Ref:
    outlet = _text(item.get("outlet"))
    feed = _text(item.get("source"))
    return Ref(
        ref=key,
        url=safe_url(item.get("url")),
        discussion_url=safe_url(item.get("discussion_url")),
        source=outlet or feed,
        feed=feed,
        published=parse_time(item.get("published")),
        day_only=is_day_only(item.get("published")),
        score=_count(item.get("score")),
        comments=_count(item.get("comments")),
        title=_text(item.get("title")),
        via_google_news=item.get("via_google_news") is True,
    )


def _replace(ref: Ref, **changes: Any) -> Ref:
    values = {name: getattr(ref, name) for name in Ref.__dataclass_fields__}
    values.update(changes)
    return Ref(**values)


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value) if value >= 0 else None


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
