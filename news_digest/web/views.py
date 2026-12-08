"""Turn a digest.json into one display shape for the templates.

The digest (spec 4.2, `store.runs.is_current`) has only area sections, built by the app: each item is one story
with the ref of its title (`ref`), all its refs (`refs`, shown as "Also: <source>" links) and the headline and
note of the rank step (the source `title` is the link's tooltip). Links, times, sources, points and comments come
from `pipeline/refs.py`. An older digest is not shown here (the app shows a short page for it).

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
from news_digest.web.security import SLUG

AREA_ICONS = {
    "money": "landmark",
    "security": "shield",
    "work": "briefcase",
    "life": "map-pin",
}
DEFAULT_AREA_ICON = "file-text"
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


@dataclass(frozen=True)
class Item:
    """One story in an area section."""

    headline: str
    url: str | None
    note: str
    slug: str | None
    source: str
    time: str
    score: int | None
    comments: int | None
    discussion_url: str | None
    feed_text_only: bool
    feedback_key: str
    also: tuple[Link, ...] = ()  # the other sources of the story (label: the source name)
    source_title: str = ""  # the title of the source when the rank step wrote another headline (tooltip)


@dataclass(frozen=True)
class Section:
    id: str
    anchor: str
    title: str
    icon: str
    items: tuple[Item, ...] = ()

    @property
    def count(self) -> int:
        return len(self.items)


@dataclass(frozen=True)
class Digest:
    run_id: str
    title: str  # browser tab title
    eyebrow: str
    heading: str
    time: str  # "08:03"
    window: str  # "last 24 hours"
    stats: tuple[Stat, ...]
    sections: tuple[Section, ...]
    warnings: tuple[str, ...]
    footer: tuple[str, ...]
    method: str  # "claude_cli · sonnet"
    cost: str  # "$0.12"
    has_radio: bool
    area_counts: dict[str, int] = field(default_factory=dict)
    top: tuple["TopStory", ...] = ()  # the stories whose articles were read, best first


@dataclass(frozen=True)
class TopStory:
    """A story in the "Top stories" list of the home page: its item and the section it is in."""

    item: Item
    area: Area
    anchor: str


@dataclass(frozen=True)
class Mention:
    """One appearance of a story slug, or one search hit, in some run."""

    run_id: str
    date: str  # "Sat 28 Nov"
    area: Area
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

    def area(self, area_id: Any) -> Area:
        key = area_id if isinstance(area_id, str) else ""
        if key in self.areas:
            return self.areas[key]
        title = key.replace("-", " ").capitalize() if key else "Other"
        return Area(key or "other", title, AREA_ICONS.get(key, DEFAULT_AREA_ICON))

    def digest(self, files: RunFiles) -> Digest:
        d = files.digest or {}
        run_date = run_datetime(files.run_id, self.tz)
        refs = files.refs
        sections = tuple(
            sec for sec in (self._section(s, refs, run_date.date()) for s in _dicts(d.get("sections"))) if sec.count
        )
        generated = parse_time(d.get("generated_at"))
        time = (generated.astimezone(self.tz) if generated else run_date).strftime("%H:%M")
        window = window_label(d.get("window_hours"))
        method, cost = self._method_and_cost(d)
        heading = day_heading(run_date)
        return Digest(
            run_id=files.run_id,
            title=f"{heading} · News Digest",
            eyebrow=f"Digest · run {files.run_id}" + (f" · {window}" if window else ""),
            heading=heading,
            time=time,
            window=window,
            stats=self._stats(files.run_id, d, method, cost),
            sections=sections,
            warnings=tuple(_texts(d.get("warnings"))),
            footer=self._footer(time, method, d, window),
            method=method,
            cost=cost,
            has_radio=files.episode is not None,
            area_counts={sec.id: sec.count for sec in sections},
            top=self._top(d, refs, run_date.date()),
        )

    def _top(self, d: dict, refs: RefIndex, today: dt.date) -> tuple[TopStory, ...]:
        """The section items of the cluster ids in `top`, in that order, with their area."""
        found: dict[str, TopStory] = {}
        for sec in _dicts(d.get("sections")):
            area = self.area(sec.get("id"))
            for i in _dicts(sec.get("items")):
                cid = _text(i.get("cluster"))
                if cid and cid not in found:
                    found[cid] = TopStory(self._item(i, refs, today), area, f"area-{area.id}")
        return tuple(found[c] for c in _texts(d.get("top")) if c in found)

    # --- sections

    def _section(self, s: dict, refs: RefIndex, today: dt.date) -> Section:
        area = self.area(s.get("id"))
        items = tuple(self._item(i, refs, today) for i in _dicts(s.get("items")))
        return Section(area.id, f"area-{area.id}", area.title, area.icon, items)

    def _item(self, i: dict, refs: RefIndex, today: dt.date) -> Item:
        ref_key = normalize_ref(i.get("ref"))
        r = refs.get(ref_key) if ref_key is not None else None
        # Only refs the app fetched are linked (architecture 7).
        url = r.url if r else None
        discussion = r.discussion_url if r else None
        slug = clean_slug(i.get("slug")) if i.get("slug") else None
        headline = _text(i.get("headline"))
        source_title = _text(i.get("title"))
        return Item(
            headline=headline,
            url=url,
            note=_text(i.get("note")),
            slug=slug,
            source=(r.source or "") if r else "",
            time=format_time(r.published, self.tz, today) if r else "",
            score=r.score if r else None,
            comments=r.comments if r else None,
            discussion_url=discussion if discussion and discussion != url else None,
            feed_text_only=feed_text_only([r] if r else []),
            feedback_key=slug or ref_key or clean_slug(headline) or "item",
            also=self._also(i, ref_key, refs),
            source_title=source_title if source_title != headline else "",
        )

    def _also(self, i: dict, main_ref: str | None, refs: RefIndex) -> tuple[Link, ...]:
        """The other sources of a story (`refs` without its main `ref`): one link per source, first ref wins."""
        out: list[Link] = []
        seen = {(refs.get(main_ref).source or "") if main_ref and refs.get(main_ref) else ""}
        values = i.get("refs")
        for value in values if isinstance(values, list) else []:
            key = normalize_ref(value)
            r = refs.get(key) if key is not None and key != main_ref else None
            if r is None or not r.url or (r.source or "") in seen:
                continue
            seen.add(r.source or "")
            out.append(Link(r.source or "Source", r.url))
        return tuple(out)

    # --- header and footer

    def _method_and_cost(self, d: dict) -> tuple[str, str]:
        m = d.get("method") if isinstance(d.get("method"), dict) else {}
        method = " · ".join(x for x in (_text(m.get("kind")), _text(m.get("model"))) if x)
        usage = d.get("usage") if isinstance(d.get("usage"), dict) else {}
        return method, money(usage.get("cost_usd"))

    def _stats(self, run_id: str, d: dict, method: str, cost: str) -> tuple[Stat, ...]:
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

    def _footer(self, time: str, method: str, d: dict, window: str) -> tuple[str, ...]:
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
        """Every appearance of a story slug, oldest run first."""
        out = []
        for run_id, d in reversed(self.store.digests()):
            for item, area_id in _entries(d):
                if clean_slug(item.get("slug")) == slug:
                    out.append(self._mention(run_id, item, area_id))
        return out

    def search(self, terms: list[str], limit: int = 200) -> list[Mention]:
        """Stories whose headline or note has every term (case-insensitive), newest run first."""
        hits = []
        for run_id, d in self.store.digests():
            for item, area_id in _entries(d):
                text = " ".join(_text(item.get(k)) for k in ("headline", "note")).casefold()
                if all(t in text for t in terms):
                    hits.append(self._mention(run_id, item, area_id))
                    if len(hits) >= limit:
                        return hits
        return hits

    def developing(self) -> list[tuple[str, Mention, int]]:
        """Stories seen in more than one run: (slug, latest mention, number of runs), latest first."""
        seen: dict[str, tuple[Mention, set[str]]] = {}
        for run_id, d in self.store.digests():  # newest first, so the first mention of a story is its latest
            for item, area_id in _entries(d):
                slug = clean_slug(item.get("slug"))
                if not slug:
                    continue
                if slug not in seen:
                    seen[slug] = (self._mention(run_id, item, area_id), set())
                seen[slug][1].add(run_id)
        rows = [(slug, m, len(runs)) for slug, (m, runs) in seen.items() if len(runs) > 1]
        return sorted(rows, key=lambda r: (r[1].run_id, r[2]), reverse=True)

    def _mention(self, run_id: str, item: dict, area_id: str) -> Mention:
        slug = clean_slug(item.get("slug")) or None
        area = self.area(area_id)
        return Mention(
            run_id=run_id,
            date=run_label(run_id, self.tz),
            area=area,
            headline=_text(item.get("headline")),
            text=tuple(x for x in (_text(item.get("note")),) if x),
            href=f"/r/{run_id}#area-{area.id}",
            slug=slug if slug and SLUG.fullmatch(slug) else None,
        )


def _entries(d: dict) -> Iterator[tuple[dict, str]]:
    """Each section item of a digest with its area id."""
    for sec in _dicts(d.get("sections")):
        area_id = _text(sec.get("id"))
        for item in _dicts(sec.get("items")):
            yield item, area_id


def feed_text_only(refs: list[Ref]) -> bool:
    """The "Feed text only" badge (spec 6).

    Shown when none of the refs has article text (status ok) and the read step tried at least one of them, or
    could not try it (Google News). Items the read step never tried get no badge: it reads only the top stories.
    """
    return not any(r.article_status == "ok" for r in refs) and any(r.feed_text_only for r in refs)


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
