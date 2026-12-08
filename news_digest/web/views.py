"""Turn digest files (version 1 and 2) into one display shape for the templates.

Version 2 (spec 4.2) names sources only by ref; links, times, sources, points and comments come from
`pipeline/refs.py`. A version 2 digest of the v2 flow (`"flow": "v2"`) has only area sections, built by the app:
each item is one story with the ref of its title (`ref`), all its refs (`refs`, shown as "Also: <source>" links)
and the headline and note of the rank step (the source `title` is the link's tooltip); it has no "For you" stories
and no overview.

Version 1 (today's archive) has int refs, its own `title`, `heading`, `stats`, `meta` strings and Reddit items with
a `url`; those are shown as they are.

Nothing here writes files. Every string stays plain text: the templates escape it.
"""

import datetime as dt
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

from news_digest.config import Config
from news_digest.pipeline.refs import Ref, RefIndex, format_time, normalize_ref, parse_time, safe_url
from news_digest.web.runs import RunFiles, RunStore
from news_digest.web.security import RUN_ID, SLUG

STATUSES = {"act": "Act", "watch": "Watch", "know": "Know"}
FIXED_SECTIONS = {"forums": "Forums", "also": "Also happening"}
AREA_ICONS = {
    "money": "landmark",
    "security": "shield",
    "work": "briefcase",
    "life": "map-pin",
    "forums": "users",
    "also": "globe",
}
DEFAULT_AREA_ICON = "file-text"
MAX_TIMELINE = 20
NON_SLUG = re.compile(r"[^a-z0-9-]+")


@dataclass(frozen=True)
class Stat:
    """One stat of a digest head or one meta entry of a run row: `text`, then `note` in brackets when set. With
    `href`, the note is a link (or the text, when there is no note)."""

    text: str
    note: str = ""
    href: str = ""


def feed_errors_href(run_id: str) -> str:
    """The page that lists the feed errors of a run."""
    return f"/r/{run_id}/feed-errors"


@dataclass(frozen=True)
class Area:
    id: str
    title: str
    icon: str


@dataclass(frozen=True)
class Link:
    label: str
    url: str
    thread: bool = False
    extra: str = ""  # "412 · 168 comments" for a discussion link


@dataclass(frozen=True)
class TimelineEntry:
    run_id: str
    slug: str  # the story's slug in that run (a story may change its slug over time)
    date: str  # "22 Nov"
    text: str
    now: bool = False


@dataclass(frozen=True)
class Story:
    """A "For you" story card."""

    run_id: str
    slug: str
    anchor: str
    area: Area
    status: str | None
    headline: str
    summary: str
    impact: str
    action: str
    basis: str
    links: tuple[Link, ...]
    feed_text_only: bool
    developing: bool
    timeline: tuple[TimelineEntry, ...]  # earlier runs then this one (empty when not developing)
    feedback_key: str
    source: str  # source name for "Mute this source"


@dataclass(frozen=True)
class Item:
    """One line in an area section, the forums or "Also happening"."""

    headline: str
    url: str | None
    status: str | None
    note: str
    slug: str | None
    source: str
    time: str
    score: int | None
    comments: int | None
    discussion_url: str | None
    feed_text_only: bool
    meta_text: str  # version 1 `meta` string, shown when the ref is unknown
    feedback_key: str
    also: tuple[Link, ...] = ()  # v2 flow: the other sources of the story (label: the source name)
    source_title: str = ""  # v2 flow: the title of the source when the rank step wrote another headline (tooltip)


@dataclass(frozen=True)
class Group:
    title: str
    items: tuple[Item, ...]


@dataclass(frozen=True)
class Section:
    id: str
    anchor: str
    title: str
    icon: str
    items: tuple[Item, ...] = ()
    groups: tuple[Group, ...] = ()

    @property
    def count(self) -> int:
        return len(self.items) + sum(len(g.items) for g in self.groups)

    @property
    def kind(self) -> str:
        return self.id if self.id in FIXED_SECTIONS else "area"


@dataclass(frozen=True)
class Digest:
    run_id: str
    version: int
    flow: str  # "classic" (also older runs) or "v2"
    title: str  # browser tab title
    eyebrow: str
    heading: str
    time: str  # "08:03"
    window: str  # "last 24 hours"
    stats: tuple[Stat, ...]
    overview: str
    for_you: tuple[Story, ...]
    sections: tuple[Section, ...]
    warnings: tuple[str, ...]
    footer: tuple[str, ...]
    method: str  # "claude_cli · sonnet"
    cost: str  # "$0.12"
    has_radio: bool
    area_counts: dict[str, int] = field(default_factory=dict)
    top: tuple["TopStory", ...] = ()  # v2 flow: the stories whose articles were read, best first


@dataclass(frozen=True)
class TopStory:
    """A v2 story in the "Top stories" list of the home page: its item and the section it is in."""

    item: Item
    area: Area
    anchor: str


@dataclass(frozen=True)
class Mention:
    """One appearance of a story slug, or one search hit, in some run."""

    run_id: str
    date: str  # "Sat 28 Nov"
    for_you: bool
    area: Area
    status: str | None
    headline: str
    text: tuple[str, ...]
    href: str
    slug: str | None


# --- digest --------------------------------------------------------------------------------------------


class Builder:
    """Builds display data for one config (areas, time zone)."""

    def __init__(self, cfg: Config, store: RunStore):
        self.cfg = cfg
        self.store = store
        self.tz = ZoneInfo(cfg.timezone)
        self.areas = {a.id: Area(a.id, a.title, AREA_ICONS.get(a.id, DEFAULT_AREA_ICON)) for a in cfg.digest.areas}

    def area(self, area_id: Any, fallback_title: Any = None) -> Area:
        key = area_id if isinstance(area_id, str) else ""
        if key in self.areas:
            return self.areas[key]
        if key in FIXED_SECTIONS:
            return Area(key, _text(fallback_title) or FIXED_SECTIONS[key], AREA_ICONS[key])
        title = _text(fallback_title) or (key.replace("-", " ").capitalize() if key else "Other")
        return Area(key or "other", title, AREA_ICONS.get(key, DEFAULT_AREA_ICON))

    def digest(self, files: RunFiles) -> Digest:
        d = files.digest or {}
        version = 2 if d.get("version") == 2 else 1
        run_date = run_datetime(files.run_id, self.tz)
        refs = files.refs
        section_titles = {
            s.get("id"): s.get("title") for s in _dicts(d.get("sections")) if isinstance(s.get("id"), str)
        }
        stories = tuple(self._story(files.run_id, s, refs, version, section_titles) for s in _dicts(d.get("for_you")))
        sections = tuple(
            sec
            for sec in (self._section(s, refs, run_date.date(), version) for s in _dicts(d.get("sections")))
            if sec.count
        )
        counts: dict[str, int] = {}
        for story in stories:
            counts[story.area.id] = counts.get(story.area.id, 0) + 1
        for sec in sections:
            counts[sec.id] = counts.get(sec.id, 0) + sec.count

        generated = parse_time(d.get("generated_at")) if version == 2 else None
        time = (generated.astimezone(self.tz) if generated else run_date).strftime("%H:%M")
        hours = d.get("window_hours") if version == 2 else (files.raw or {}).get("window_hours")
        window = window_label(hours)
        method, cost = self._method_and_cost(d) if version == 2 else ("", "")
        flow = "v2" if version == 2 and d.get("flow") == "v2" else "classic"
        top = self._top(d, refs, run_date.date()) if flow == "v2" else ()
        if version == 2:
            heading = day_heading(run_date)
            eyebrow = f"Digest · run {files.run_id}" + (f" · {window}" if window else "")
            stats = self._stats_v2(files.run_id, d, method, cost)
            footer = self._footer_v2(time, method, d, window)
            title = f"{heading} · News Digest"
        else:
            heading = _text(d.get("heading")) or day_heading(run_date)
            eyebrow = _text(d.get("eyebrow")) or f"Digest · run {files.run_id}"
            stats = tuple(Stat(t) for t in _texts(d.get("stats")))
            footer = tuple(_texts(d.get("footer")))
            title = _text(d.get("title")) or f"{heading} · News Digest"
        return Digest(
            run_id=files.run_id,
            version=version,
            flow=flow,
            title=title,
            eyebrow=eyebrow,
            heading=heading,
            time=time,
            window=window,
            stats=stats,
            overview=_text(d.get("overview")),
            for_you=stories,
            sections=sections,
            warnings=tuple(_texts(d.get("warnings"))),
            footer=footer,
            method=method,
            cost=cost,
            has_radio=files.episode is not None,
            area_counts=counts,
            top=top,
        )

    def _top(self, d: dict, refs: RefIndex, today: dt.date) -> tuple[TopStory, ...]:
        """The section items of the cluster ids in `top`, in that order, with their area."""
        found: dict[str, TopStory] = {}
        for sec in _dicts(d.get("sections")):
            area = self.area(sec.get("id"), sec.get("title"))
            for i in _dicts(sec.get("items")):
                cid = _text(i.get("cluster"))
                if cid and cid not in found:
                    found[cid] = TopStory(self._item(i, refs, today, None, 2), area, f"area-{area.id}")
        return tuple(found[c] for c in _texts(d.get("top")) if c in found)

    # --- for you

    def _story(self, run_id: str, s: dict, refs: RefIndex, version: int, titles: dict) -> Story:
        slug = clean_slug(s.get("slug")) or clean_slug(s.get("headline")) or "story"
        area = self.area(s.get("area"), titles.get(_text(s.get("area"))))
        links, resolved = [], []
        for link in _dicts(s.get("links")):
            built = _link(link, refs, version)
            if built is not None:
                links.append(built[0])
                if built[1] is not None:
                    resolved.append(built[1])
        prev = s.get("previous")
        developing = _previous(prev) is not None
        timeline = self._timeline(run_id, slug, _text(s.get("headline")), prev) if developing else ()
        feed_only = feed_text_only(resolved)
        first = resolved[0] if resolved else None
        return Story(
            run_id=run_id,
            slug=slug,
            anchor=f"story-{slug}",
            area=area,
            status=_status(s.get("status")),
            headline=_text(s.get("headline")),
            summary=_text(s.get("summary")),
            impact=_text(s.get("impact")),
            action=_text(s.get("action")),
            basis=_text(s.get("basis")),
            links=tuple(links),
            feed_text_only=feed_only,
            developing=developing,
            timeline=timeline,
            feedback_key=slug,
            source=(first.feed or first.source or "") if first else "",
        )

    def _timeline(self, run_id: str, slug: str, headline: str, prev: Any) -> tuple[TimelineEntry, ...]:
        """Follow `previous` back through earlier runs. Stops at a missing run or story, or a loop."""
        earlier: list[TimelineEntry] = []
        seen = {run_id}
        target = _previous(prev)
        while target is not None and len(earlier) < MAX_TIMELINE:
            prev_run, prev_slug = target
            if prev_run in seen or prev_run >= run_id:
                break
            seen.add(prev_run)
            digest = self.store.digest(prev_run)
            found = _find_story(digest, prev_slug) if digest else None
            if found is None:
                break
            earlier.append(
                TimelineEntry(prev_run, prev_slug, short_date(prev_run, self.tz), _text(found.get("headline")))
            )
            target = _previous(found.get("previous"))
        if not earlier:
            return ()
        now = TimelineEntry(run_id, slug, short_date(run_id, self.tz), headline, now=True)
        return (*reversed(earlier), now)

    # --- sections

    def _section(self, s: dict, refs: RefIndex, today: dt.date, version: int) -> Section:
        area = self.area(s.get("id"), s.get("title"))
        anchor = f"area-{area.id}"
        default_status = "know" if area.id == "forums" else None
        items = tuple(self._item(i, refs, today, default_status, version) for i in _dicts(s.get("items")))
        groups: tuple[Group, ...] = ()
        if version == 1 and isinstance(s.get("groups"), list):
            groups = tuple(
                Group(
                    _text(g.get("title")) or "Other",
                    tuple(self._item(i, refs, today, default_status, version) for i in _dicts(g.get("items"))),
                )
                for g in _dicts(s.get("groups"))
            )
            groups = tuple(g for g in groups if g.items)
        elif area.id == "forums" and items:
            groups, items = _group_by_source(items), ()
        return Section(area.id, anchor, area.title, area.icon, items, groups)

    def _item(self, i: dict, refs: RefIndex, today: dt.date, default_status: str | None, version: int) -> Item:
        ref_key = normalize_ref(i.get("ref"))
        r = refs.get(ref_key) if ref_key is not None else None
        # Version 2 links only refs the app fetched (architecture 7). Only version 1 files carry written URLs.
        written = version == 1
        url = (safe_url(i.get("url")) if written else None) or (r.url if r else None)
        discussion = (safe_url(i.get("discussion_url")) if written else None) or (r.discussion_url if r else None)
        slug = clean_slug(i.get("slug")) if i.get("slug") else None
        headline = _text(i.get("headline"))
        also = self._also(i, ref_key, refs) if version == 2 else ()
        source_title = _text(i.get("title"))
        return Item(
            headline=headline,
            url=url,
            status=_status(i.get("status")) or default_status,
            note=_text(i.get("note")),
            slug=slug,
            source=(r.source or "") if r else "",
            time=format_time(r.published, self.tz, today) if r else "",
            score=r.score if r else None,
            comments=r.comments if r else None,
            discussion_url=discussion if discussion and discussion != url else None,
            feed_text_only=feed_text_only([r] if r else []),
            meta_text="" if r else _text(i.get("meta")),
            feedback_key=slug or ref_key or clean_slug(headline) or "item",
            also=also,
            source_title=source_title if source_title != headline else "",
        )

    def _also(self, i: dict, main_ref: str | None, refs: RefIndex) -> tuple[Link, ...]:
        """The other sources of a v2 story (`refs` without its main `ref`): one link per source, first ref wins."""
        out: list[Link] = []
        seen = {(refs.get(main_ref).source or "") if main_ref and refs.get(main_ref) else ""}
        for value in i.get("refs") or []:
            key = normalize_ref(value)
            r = refs.get(key) if key is not None and key != main_ref else None
            if r is None or not r.url or (r.source or "") in seen:
                continue
            seen.add(r.source or "")
            out.append(Link(r.source or "Source", r.url))
        return tuple(out)

    # --- header and footer (version 2)

    def _method_and_cost(self, d: dict) -> tuple[str, str]:
        m = d.get("method") if isinstance(d.get("method"), dict) else {}
        method = " · ".join(x for x in (_text(m.get("kind")), _text(m.get("model"))) if x)
        usage = d.get("usage") if isinstance(d.get("usage"), dict) else {}
        return method, money(usage.get("cost_usd"))

    def _stats_v2(self, run_id: str, d: dict, method: str, cost: str) -> tuple[Stat, ...]:
        st = d.get("stats") if isinstance(d.get("stats"), dict) else {}
        out = []
        if _num(st.get("items")) is not None:
            out.append(Stat(plural(st["items"], "item")))
        if _num(st.get("feeds")) is not None:
            errors = _num(st.get("feed_errors")) or 0
            note = plural(errors, "error") if errors else ""
            out.append(Stat(plural(st["feeds"], "feed"), note, feed_errors_href(run_id) if errors else ""))
        if _num(st.get("reddit")):
            out.append(Stat(plural(st["reddit"], "subreddit")))
        if _num(st.get("stories")) is not None:
            stories, shown = int(_num(st["stories"]) or 0), int(_num(st.get("shown_before")) or 0)
            text = f"{stories} {'story' if stories == 1 else 'stories'}"
            out.append(Stat(text, f"{shown} shown before" if shown else ""))
        if _num(st.get("articles_read")) is not None:
            out.append(Stat(plural(st["articles_read"], "article") + " read"))
        if method:
            out.append(Stat(method))
        usage = d.get("usage") if isinstance(d.get("usage"), dict) else {}
        tokens = (_num(usage.get("input_tokens")) or 0) + (_num(usage.get("output_tokens")) or 0)
        spend = " · ".join(x for x in (f"{short_number(tokens)} tokens" if tokens else "", cost) if x)
        if spend:
            out.append(Stat(spend))
        return tuple(out)

    def _footer_v2(self, time: str, method: str, d: dict, window: str) -> tuple[str, ...]:
        usage = d.get("usage") if isinstance(d.get("usage"), dict) else {}
        parts = [f"Generated {time} ({self.cfg.timezone})"]
        if method:
            parts.append(method)
        tokens_in, tokens_out = _num(usage.get("input_tokens")), _num(usage.get("output_tokens"))
        spend = []
        if tokens_in is not None:
            spend.append(f"{short_number(tokens_in)} in")
        if tokens_out is not None:
            spend.append(f"{short_number(tokens_out)} out")
        if money(usage.get("cost_usd")):
            spend.append(money(usage.get("cost_usd")))
        if spend:
            parts.append(" · ".join(spend))
        if window:
            parts.append(f"Window: {window.removeprefix('last ')}")
        return tuple(parts)

    # --- across runs

    def mentions(self, slug: str) -> list[Mention]:
        """Every appearance of a story (all slugs linked to this one by `previous`), oldest run first."""
        digests = list(reversed(self.store.digests()))
        story = _story_of(digests)
        key = story.get(slug, slug)
        out = []
        for run_id, d in digests:
            for entry in _entries(d):
                own = clean_slug(entry.data.get("slug"))
                if own and story.get(own, own) == key:
                    out.append(self._mention(run_id, entry))
        return out

    def search(self, terms: list[str], limit: int = 200) -> list[Mention]:
        """Stories and items whose text has every term (case-insensitive), newest run first."""
        hits = []
        for run_id, d in self.store.digests():
            for entry in _entries(d):
                fields = ("headline", "summary", "impact", "action", "note", "meta")
                text = " ".join(_text(entry.data.get(k)) for k in fields).casefold()
                if all(t in text for t in terms):
                    hits.append(self._mention(run_id, entry))
                    if len(hits) >= limit:
                        return hits
        return hits

    def developing(self) -> list[tuple[str, Mention, int]]:
        """Stories seen in more than one run: (latest slug, latest mention, number of runs), latest first.

        Slugs linked by `previous` count as one story, so a story whose slug changed is still listed.
        """
        digests = self.store.digests()
        story = _story_of(digests)
        seen: dict[str, tuple[Mention, set[str]]] = {}
        for run_id, d in digests:  # newest first, so the first mention of a story is its latest
            for entry in _entries(d):
                slug = clean_slug(entry.data.get("slug"))
                if not slug:
                    continue
                key = story.get(slug, slug)
                if key not in seen:
                    seen[key] = (self._mention(run_id, entry), set())
                seen[key][1].add(run_id)
        rows = [(m.slug or key, m, len(runs)) for key, (m, runs) in seen.items() if len(runs) > 1]
        return sorted(rows, key=lambda r: (r[1].run_id, r[2]), reverse=True)

    def _mention(self, run_id: str, entry: "_Entry") -> Mention:
        data = entry.data
        slug = clean_slug(data.get("slug")) or None
        area = self.area(entry.area, entry.area_title)
        if entry.for_you:
            anchor = f"story-{slug or clean_slug(data.get('headline')) or 'story'}"
            text = tuple(x for x in (_text(data.get("summary")), _text(data.get("impact"))) if x)
        else:
            anchor = f"area-{area.id}"
            text = tuple(x for x in (_text(data.get("note")),) if x)
        return Mention(
            run_id=run_id,
            date=run_label(run_id, self.tz),
            for_you=entry.for_you,
            area=area,
            status=_status(data.get("status")),
            headline=_text(data.get("headline")),
            text=text,
            href=f"/r/{run_id}#{anchor}",
            slug=slug if slug and SLUG.fullmatch(slug) else None,
        )


@dataclass(frozen=True)
class _Entry:
    data: dict
    area: str
    area_title: str
    for_you: bool


def _entries(d: dict) -> Iterator[_Entry]:
    for s in _dicts(d.get("for_you")):
        yield _Entry(s, _text(s.get("area")), "", True)
    for sec in _dicts(d.get("sections")):
        area_id, title = _text(sec.get("id")), _text(sec.get("title"))
        for item in _dicts(sec.get("items")):
            yield _Entry(item, area_id, title, False)
        for g in _dicts(sec.get("groups")):
            for item in _dicts(g.get("items")):
                yield _Entry(item, area_id, title, False)


def _story_of(digests: list[tuple[str, dict]]) -> dict[str, str]:
    """Map each slug to one key per story. Slugs linked by `previous` (in either direction) share a key.

    A story can change its slug from one run to the next; `previous` links the two.
    """
    links: dict[str, set[str]] = {}
    for _, d in digests:
        for entry in _entries(d):
            own, prev = clean_slug(entry.data.get("slug")), _previous(entry.data.get("previous"))
            if own and prev and prev[1] != own:
                links.setdefault(own, set()).add(prev[1])
                links.setdefault(prev[1], set()).add(own)
    key: dict[str, str] = {}
    for start in sorted(links):
        if start in key:
            continue
        group, todo = {start}, [start]
        while todo:
            for other in links.get(todo.pop(), ()):
                if other not in group:
                    group.add(other)
                    todo.append(other)
        root = min(group)
        for member in group:
            key[member] = root
    return key


def _find_story(d: dict, slug: str) -> dict | None:
    for entry in _entries(d):
        if clean_slug(entry.data.get("slug")) == slug:
            return entry.data
    return None


def _previous(prev: Any) -> tuple[str, str] | None:
    if not isinstance(prev, dict):
        return None
    run, slug = prev.get("run"), clean_slug(prev.get("slug"))
    if not isinstance(run, str) or not RUN_ID.fullmatch(run) or not slug:
        return None
    return run, slug


def _link(link: dict, refs: RefIndex, version: int) -> tuple[Link, Ref | None] | None:
    label = _text(link.get("label")) or "Source"
    thread = link.get("thread") is True
    r = refs.get(link["ref"]) if "ref" in link else None
    url = safe_url(link.get("url")) if version == 1 else None  # version 2: refs only (architecture 7)
    if url is None and r is not None:
        url = r.discussion_url if thread else r.url
    if url is None:
        return None
    extra = ""
    if thread and r is not None:
        bits = [str(r.score) if r.score is not None else "", plural(r.comments, "comment") if r.comments else ""]
        extra = " · ".join(b for b in bits if b)
    return Link(label, url, thread, extra), r


def feed_text_only(refs: list[Ref]) -> bool:
    """The "Feed text only" badge, the same rule for "For you" stories and section items (spec 6).

    Shown when none of the refs has article text (status ok) and the read step tried at least one of them, or
    could not try it (Google News). Section items the read step never tried get no badge: reading them is not
    part of a run.
    """
    return not any(r.article_status == "ok" for r in refs) and any(r.feed_text_only for r in refs)


def _group_by_source(items: tuple[Item, ...]) -> tuple[Group, ...]:
    groups: dict[str, list[Item]] = {}
    for item in items:
        groups.setdefault(item.source or "Other", []).append(item)
    return tuple(Group(title, tuple(rows)) for title, rows in groups.items())


# --- small formatting helpers ----------------------------------------------------------------------------


def run_datetime(run_id: str, tz: ZoneInfo) -> dt.datetime:
    """The start of a run from its id (YYYY-MM-DD-HHMM in the configured time zone)."""
    try:
        return dt.datetime.strptime(run_id, "%Y-%m-%d-%H%M").replace(tzinfo=tz)
    except ValueError:
        return dt.datetime(1970, 1, 1, tzinfo=tz)


def day_heading(when: dt.datetime) -> str:
    return f"{when.strftime('%A')}, {when.day} {when.strftime('%B')}"


def short_date(run_id: str, tz: ZoneInfo) -> str:
    when = run_datetime(run_id, tz)
    return f"{when.day} {when.strftime('%b')}"


def run_label(run_id: str, tz: ZoneInfo) -> str:
    when = run_datetime(run_id, tz)
    return f"{when.strftime('%a')} {when.day} {when.strftime('%b %Y')}"


def run_title(run_id: str, tz: ZoneInfo) -> str:
    """The title of a run row, like "Sat 28 Nov, 08:00"."""
    when = run_datetime(run_id, tz)
    return f"{when.strftime('%a')} {when.day} {when.strftime('%b')}, {when.strftime('%H:%M')}"


def window_label(hours: Any) -> str:
    n = _num(hours)
    if not n:
        return ""
    n = int(n)
    if n % 24 == 0 and n >= 72:
        return f"last {n // 24} days"
    return "last hour" if n == 1 else f"last {n} hours"


def plural(n: Any, word: str) -> str:
    value = int(_num(n) or 0)
    return f"{value} {word}" if value == 1 else f"{value} {word}s"


def short_number(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def money(value: Any) -> str:
    n = _num(value)
    return "" if n is None else f"${n:.2f}"


def clean_slug(value: Any) -> str:
    """A slug that matches ^[a-z0-9-]{1,80}$, made from any text (empty when nothing is left)."""
    if not isinstance(value, str):
        return ""
    return NON_SLUG.sub("-", value.lower()).strip("-")[:80].strip("-")


def _status(value: Any) -> str | None:
    return value if isinstance(value, str) and value in STATUSES else None


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _texts(values: Any) -> list[str]:
    return [v.strip() for v in values if isinstance(v, str) and v.strip()] if isinstance(values, list) else []


def _dicts(values: Any) -> list[dict]:
    return [v for v in values if isinstance(v, dict)] if isinstance(values, list) else []


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value


# Public names for the archive rows in app.py, which read the same untrusted files.
text = _text


def count(value: Any) -> int | None:
    """A non-negative whole number from a file, or None."""
    n = _num(value)
    return int(n) if n is not None and n >= 0 else None


# --- radio episode ---------------------------------------------------------------------------------------

LANGUAGE_LABELS = {"ar": "Arabic", "en": "English", "fr": "French", "de": "German", "es": "Spanish", "it": "Italian"}
RTL = frozenset({"ar", "fa", "he", "ur"})
WAVE_BARS = 72


@dataclass(frozen=True)
class Chapter:
    index: int
    id: str
    title: str
    start_s: float
    label: str  # "2:18"
    dropped: bool
    made_by: str = ""  # "provider · model" when another provider than the episode's main one made it (the fallback)


@dataclass(frozen=True)
class ScriptSection:
    id: str
    title: str
    lines: tuple[str, ...]


@dataclass(frozen=True)
class Episode:
    run_id: str
    title: str  # "Radio, Saturday 28 November"
    sub: str  # "Arabic · 7 min 12 s · 6 chapters"
    duration_s: float
    duration_label: str
    src: str
    lang: str
    dir: str
    chapters: tuple[Chapter, ...]
    wave: tuple[int, ...]  # levels 1 to 10
    foot: tuple[str, ...]  # voice and cost lines
    music_credit: str
    music_url: str  # empty when not known
    dropped: tuple[Chapter, ...]
    script: tuple[ScriptSection, ...]


def clock_label(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 60}:{s % 60:02d}"


def duration_text(seconds: float) -> str:
    s = max(0, round(seconds))
    return f"{s // 60} min {s % 60} s" if s >= 60 else f"{s} s"


def episode(run_id: str, data: dict, script: dict | None, tz: ZoneInfo) -> Episode:
    """Display data for one episode.json (and script.json, for the text). Unknown or broken fields are left out."""
    language = _text(data.get("language")) or "en"
    base = language.split("-")[0]
    duration = float(_num(data.get("duration_s")) or 0.0)
    tts = data.get("tts") if isinstance(data.get("tts"), dict) else {}
    main = (_text(tts.get("provider")), _text(tts.get("model")))
    chapters = []
    for n, s in enumerate(_dicts(data.get("sections"))):
        start = _num(s.get("start_s"))
        sid = _text(s.get("id"))
        if start is None or not sid:
            continue
        title = _text(s.get("title")) or sid
        made = (_text(s.get("provider")), _text(s.get("model")))
        made_by = " · ".join(x for x in made if x) if all(made) and made != main else ""
        chapters.append(Chapter(n, sid, title, float(start), clock_label(start), s.get("dropped") is True, made_by))
    wave = data.get("wave")
    levels = (
        tuple(
            int(v) if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 10 else 1
            for v in (wave if isinstance(wave, list) else [])
        )[:WAVE_BARS]
        or (3,) * WAVE_BARS
    )
    foot = []
    voice = " · ".join(x for x in (_text(tts.get("voice")), _text(tts.get("model"))) if x)
    if voice:
        foot.append(f"Voice: {voice}")
    by_other: dict[str, list[int]] = {}
    for c in chapters:
        if c.made_by:
            by_other.setdefault(c.made_by, []).append(c.index + 1)
    for made_by, numbers in by_other.items():
        foot.append(f"Fallback: {made_by}, {_section_numbers(numbers)}")
    requests = count(tts.get("requests"))
    spend = [plural(requests, "request")] if requests is not None else []
    if money(tts.get("cost_usd")):
        spend.append(money(tts.get("cost_usd")))
    if spend:
        foot.append(" · ".join(spend))
    music = data.get("music") if isinstance(data.get("music"), dict) else {}
    credit = _music_credit(music)
    url = safe_url(music.get("source_url")) if isinstance(music.get("source_url"), str) else None
    when = run_datetime(run_id, tz)
    sub = [LANGUAGE_LABELS.get(base, language), duration_text(duration), plural(len(chapters), "chapter")]
    titles = {c.id: c.title for c in chapters}
    sections = []
    for s in _dicts((script or {}).get("sections")):
        sid = _text(s.get("id"))
        lines = tuple(_text(line.get("text")) for line in _dicts(s.get("lines")) if _text(line.get("text")))
        if sid and lines:
            sections.append(ScriptSection(sid, titles.get(sid, sid), lines))
    return Episode(
        run_id=run_id,
        title=f"Radio, {when.strftime('%A')} {when.day} {when.strftime('%B')}",
        sub=" · ".join(sub),
        duration_s=duration,
        duration_label=clock_label(duration),
        src=f"/media/{run_id}/episode.mp3",
        lang=language,
        dir="rtl" if base in RTL else "ltr",
        chapters=tuple(chapters),
        wave=levels,
        foot=tuple(foot),
        music_credit=credit,
        music_url=url or "",
        dropped=tuple(c for c in chapters if c.dropped),
        script=tuple(sections),
    )


def _section_numbers(numbers: list[int]) -> str:
    """'section 3', 'sections 3 to 7' (one run) or 'sections 2, 5'."""
    if len(numbers) == 1:
        return f"section {numbers[0]}"
    if numbers == list(range(numbers[0], numbers[-1] + 1)):
        return f"sections {numbers[0]} to {numbers[-1]}"
    return "sections " + ", ".join(str(n) for n in numbers)


def _music_credit(music: dict) -> str:
    title, author, license_ = (_text(music.get(k)) for k in ("title", "author", "license"))
    if not title:
        return ""
    if not license_:
        return f"Music: {_text(music.get('file')) or title} (your own file)"
    return f'Music: "{title}"' + (f" by {author}" if author else "") + f" ({license_})"
