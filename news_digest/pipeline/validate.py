"""App rules on model output, on top of the JSON schema (spec section 4.2).

Each check returns a list of errors (empty when the data is valid). The errors are sent back to the model on
the retry, so they name the field and say what is wrong in plain words.

Rules for `digest`:
- every ref exists in this run: a feed or Reddit item the model saw in the brief, or an `aN` article;
- `area` is a configured area; section ids are configured areas plus `forums` and `also`, each at most once;
- status is `act`, `watch` or `know` (null is allowed in sections);
- `for_you` has 0 to `for_you_max` stories with unique slugs;
- a story's refs never appear in the sections, where an `aN` ref counts as its `source_ref`; a story ref
  appears at most once in all the sections, and two stories never share a ref;
- a thread link (`"thread": true`) needs an item that has a discussion thread;
- at most 8 items per area section, 6 per forum source and 8 in `also`;
- `slug` matches `^[a-z0-9-]{1,80}$`; `previous` names a story of the last `history_runs` runs;
- no web addresses (`http:`, `https:`, `://`, `www.`, `mailto:`, or a host with a path like `a.example/x`,
  checked after NFKC normalization) and no em dashes in text fields, which are not empty and stay
  under their length caps.

A digest answer accepted on the retry that has no items in a section the rejected answer had with items is
not an error (the prompt allows a missing or empty section), but `dropped_sections` gives a warning for it.

Rules for `shortlist`: 0 to `for_you_max` refs, each a brief item (not an article), no repeats, and a short
reason with the same text rules.

Rules for `understand` (stage A of the two-stage digest): exactly one note per article ref of the input, a
language code, a summary, and at most UNDERSTAND_MAX_FACTS key facts, UNDERSTAND_MAX_ENTITIES entities and
UNDERSTAND_MAX_TOPICS topics, all with the same text rules.
"""

import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

STATUSES = ("act", "watch", "know")
FORUMS = "forums"
ALSO = "also"
SLUG = re.compile(r"^[a-z0-9-]{1,80}$")
# Web addresses in text (owner decision, 2026-11-28: the stricter check). Text is NFKC-normalized first, so full-width
# letters, colons and slashes match too. HOST_WITH_PATH needs a dot, a last label that starts with a letter
# and a "/" right after it, so "Node.js", "9.1", "9.1/10", "v4.2.1" and "TCP/IP" are not hit.
URL_IN_TEXT = re.compile(r"(?i)https?:|://|www\.|mailto:")
HOST_WITH_PATH = re.compile(r"(?i)\b[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z][a-z0-9-]*/\S")
EM_DASH = "\u2014"
ARTICLE_REF = re.compile(r"^a[1-9][0-9]*$")

AREA_SECTION_MAX = 8
FORUM_SOURCE_MAX = 6
ALSO_MAX = 8

# Length caps per text field (characters).
TEXT_LIMITS = {
    "overview": 600,
    "headline": 140,
    "summary": 900,
    "impact": 400,
    "action": 300,
    "basis": 200,
    "note": 300,
    "label": 60,
    "reason": 200,
    # understand (stage A)
    "article_summary": 600,
    "key_fact": 200,
    "entity": 80,
    "topic": 40,
}
UNDERSTAND_MAX_FACTS = 6
UNDERSTAND_MAX_ENTITIES = 8
UNDERSTAND_MAX_TOPICS = 5
LANGUAGE_CODE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")


@dataclass(frozen=True)
class Item:
    """A feed or Reddit item of this run, as far as the rules need it."""

    source: str
    has_thread: bool = False


@dataclass(frozen=True)
class RunContext:
    """What the rules check refs and names against.

    `items`: the feed and Reddit refs the model saw in the brief (and that exist in raw.json).
    `articles`: `aN` ref to the `source_ref` it was read from.
    `history`: (run, slug) of every story in the last `history_runs` runs.
    """

    run_id: str
    area_ids: tuple[str, ...]
    for_you_max: int
    items: Mapping[str, Item] = field(default_factory=dict)
    articles: Mapping[str, str] = field(default_factory=dict)
    history: frozenset[tuple[str, str]] = frozenset()

    def story_ref(self, ref: str) -> str:
        """The feed item a ref stands for: an `aN` ref counts as its `source_ref` (spec 4.2)."""
        return self.articles.get(ref, ref)

    def source_of(self, ref: str) -> str | None:
        item = self.items.get(self.story_ref(ref))
        return item.source if item else None


def load_context(
    run_dir: Path,
    run_id: str,
    area_ids: Iterable[str],
    for_you_max: int,
    history: Iterable[tuple[str, str]] = (),
) -> RunContext:
    """Build the context from `raw.json`, `brief.txt` and, when it exists, `articles.json` of a run folder."""
    raw = json.loads((run_dir / "raw.json").read_text(encoding="utf-8"))
    raw_items = {str(i["ref"]): i for i in raw.get("items", [])}
    items = {
        ref: Item(str(raw_items[ref].get("source", "")), bool(raw_items[ref].get("discussion_url")))
        for ref in brief_refs((run_dir / "brief.txt").read_text(encoding="utf-8"))
        if ref in raw_items
    }
    articles: dict[str, str] = {}
    articles_path = run_dir / "articles.json"
    if articles_path.exists():
        for a in json.loads(articles_path.read_text(encoding="utf-8")).get("articles", []):
            if ARTICLE_REF.fullmatch(str(a.get("ref", ""))) and str(a.get("source_ref", "")) in items:
                articles[str(a["ref"])] = str(a["source_ref"])
    return RunContext(run_id, tuple(area_ids), for_you_max, items, articles, frozenset(history))


def brief_refs(brief: str) -> list[str]:
    """The refs of the item lines of a brief (`ref | source | ...`), in order."""
    refs = []
    for line in brief.splitlines():
        if line and not line.startswith("#"):
            refs.append(line.split(" | ", 1)[0].strip())
    return refs


# --- shortlist ------------------------------------------------------------------------------------------


def check_shortlist(data: Mapping[str, Any], ctx: RunContext) -> list[str]:
    errors: list[str] = []
    picks = data.get("for_you", [])
    if len(picks) > ctx.for_you_max:
        errors.append(f"for_you: has {len(picks)} refs, the most allowed is {ctx.for_you_max}")
    seen: set[str] = set()
    for i, pick in enumerate(picks):
        p = f"for_you[{i}]"
        ref = pick["ref"]
        if ref not in ctx.items:
            errors.append(f"{p}.ref: unknown ref {_q(ref)} (use only refs of brief items)")
        elif ref in seen:
            errors.append(f"{p}.ref: ref {_q(ref)} is repeated")
        seen.add(ref)
        errors += text_errors(f"{p}.reason", "reason", pick["reason"])
    return errors


# --- understand -----------------------------------------------------------------------------------------


def check_understand(data: Mapping[str, Any], refs: Iterable[str]) -> list[str]:
    """App rules for the notes of stage A: one note per ref of `refs` (the article refs of the input), no other
    ref, and the text rules on every field."""
    errors: list[str] = []
    expected = list(refs)
    seen: set[str] = set()
    lists = (
        ("key_facts", "key_fact", UNDERSTAND_MAX_FACTS),
        ("entities", "entity", UNDERSTAND_MAX_ENTITIES),
        ("topics", "topic", UNDERSTAND_MAX_TOPICS),
    )
    for i, note in enumerate(data.get("articles", [])):
        p = f"articles[{i}]"
        ref = note["ref"]
        if ref not in expected:
            errors.append(f"{p}.ref: unknown ref {_q(ref)} (use only the refs of the article lines)")
        elif ref in seen:
            errors.append(f"{p}.ref: ref {_q(ref)} is repeated")
        seen.add(ref)
        if not LANGUAGE_CODE.fullmatch(note["language"]):
            errors.append(f"{p}.language: {_q(note['language'])} is not a language code (like en, fr, ar)")
        errors += text_errors(f"{p}.summary", "article_summary", note["summary"])
        for key, kind, most in lists:
            values = note[key]
            if len(values) > most:
                errors.append(f"{p}.{key}: has {len(values)} entries, the most allowed is {most}")
            for j, value in enumerate(values):
                errors += text_errors(f"{p}.{key}[{j}]", kind, value)
    missing = [ref for ref in expected if ref not in seen]
    if missing:
        errors.append(f"articles: no note for {', '.join(_q(r) for r in missing)} (write one note per article)")
    return errors


# --- digest ---------------------------------------------------------------------------------------------


def check_digest(data: Mapping[str, Any], ctx: RunContext) -> list[str]:
    """App rules for the content fields of a digest (the model's part of digest.json)."""
    errors = text_errors("overview", "overview", data.get("overview"))
    stories = data.get("for_you", [])
    if len(stories) > ctx.for_you_max:
        errors.append(f"for_you: has {len(stories)} stories, the most allowed is {ctx.for_you_max}")
    story_refs: dict[str, str] = {}  # story ref -> path of the story that uses it
    slugs: set[str] = set()
    for i, story in enumerate(stories):
        p = f"for_you[{i}]"
        errors += _check_story(p, story, ctx, story_refs, slugs)
    errors += _check_sections(data.get("sections", []), ctx, story_refs)
    return errors


def _check_story(p: str, story: Mapping[str, Any], ctx: RunContext, story_refs: dict[str, str], slugs: set) -> list:
    errors = _slug_errors(f"{p}.slug", story.get("slug"))
    slug = story.get("slug")
    if slug in slugs:
        errors.append(f"{p}.slug: slug {_q(slug)} is used by another story")
    slugs.add(slug)
    if story.get("area") not in ctx.area_ids:
        errors.append(f"{p}.area: {_q(story.get('area'))} is not an area (use one of: {', '.join(ctx.area_ids)})")
    errors += _status_errors(f"{p}.status", story.get("status"), allow_null=False)
    for key in ("headline", "summary", "impact", "basis"):
        errors += text_errors(f"{p}.{key}", key, story.get(key))
    if story.get("action") is not None:
        errors += text_errors(f"{p}.action", "action", story.get("action"))
    own: set[str] = set()
    seen_links: set[tuple[str, bool]] = set()
    for j, link in enumerate(story.get("links", [])):
        lp = f"{p}.links[{j}]"
        errors += text_errors(f"{lp}.label", "label", link.get("label"))
        ref, thread = link.get("ref"), bool(link.get("thread"))
        if not _known(ref, ctx):
            errors.append(f"{lp}.ref: unknown ref {_q(ref)} (use only refs of this run)")
            continue
        if (ref, thread) in seen_links:
            errors.append(f"{lp}: link to ref {_q(ref)} is repeated")
        seen_links.add((ref, thread))
        if thread and (ref in ctx.articles or not ctx.items[ref].has_thread):
            errors.append(f"{lp}.thread: ref {_q(ref)} has no discussion thread")
        key = ctx.story_ref(ref)
        other = story_refs.get(key)
        if other is not None and other != p:
            errors.append(f"{lp}.ref: ref {_q(ref)} is already used by {other}")
        own.add(key)
    for key in own:
        story_refs.setdefault(key, p)
    errors += _previous_errors(f"{p}.previous", story.get("previous"), ctx)
    return errors


def _check_sections(sections: list, ctx: RunContext, story_refs: Mapping[str, str]) -> list[str]:
    errors: list[str] = []
    allowed = (*ctx.area_ids, FORUMS, ALSO)
    seen_ids: set[str] = set()
    used: dict[str, str] = {}  # story ref -> path of the section item that uses it
    for i, section in enumerate(sections):
        p = f"sections[{i}]"
        sid = section.get("id")
        if sid not in allowed:
            errors.append(f"{p}.id: {_q(sid)} is not a section id (use one of: {', '.join(allowed)})")
        elif sid in seen_ids:
            errors.append(f"{p}.id: section {_q(sid)} is repeated")
        seen_ids.add(sid)
        items = section.get("items", [])
        if sid == ALSO and len(items) > ALSO_MAX:
            errors.append(f"{p}.items: 'also' has {len(items)} items, the most allowed is {ALSO_MAX}")
        elif sid in ctx.area_ids and len(items) > AREA_SECTION_MAX:
            errors.append(f"{p}.items: has {len(items)} items, the most allowed is {AREA_SECTION_MAX}")
        per_source: dict[str, int] = {}
        for j, item in enumerate(items):
            ip = f"{p}.items[{j}]"
            errors += text_errors(f"{ip}.headline", "headline", item.get("headline"))
            if item.get("note") is not None:
                errors += text_errors(f"{ip}.note", "note", item.get("note"))
            errors += _status_errors(f"{ip}.status", item.get("status"), allow_null=True)
            if item.get("slug") is not None:
                errors += _slug_errors(f"{ip}.slug", item.get("slug"))
            ref = item.get("ref")
            if not _known(ref, ctx):
                errors.append(f"{ip}.ref: unknown ref {_q(ref)} (use only refs of this run)")
                continue
            key = ctx.story_ref(ref)
            if key in story_refs:
                errors.append(f"{ip}.ref: ref {_q(ref)} is already a 'For you' story ({story_refs[key]})")
            elif key in used:
                errors.append(f"{ip}.ref: ref {_q(ref)} is repeated (also in {used[key]})")
            used.setdefault(key, ip)
            if sid == FORUMS:
                source = ctx.source_of(ref) or ""
                per_source[source] = per_source.get(source, 0) + 1
        for source, count in per_source.items():
            if count > FORUM_SOURCE_MAX:
                errors.append(
                    f"{p}.items: {count} forum items from {_q(source)}, the most allowed is {FORUM_SOURCE_MAX}"
                )
    return errors


def dropped_sections(previous: Any, data: Mapping[str, Any], ctx: RunContext) -> list[str]:
    """Warnings for the sections that a digest answer accepted on the retry left out (or left empty), while the
    rejected answer before it had them with items.

    Not a rule: the prompt allows a missing or empty section (a quiet day, nothing very big for `also`), so a
    digest without a section is valid. But a retry that fixes errors in a section by dropping it would lose
    content without a word, so the run log and digest.json say it. `previous` may be any parsed JSON (it failed
    the checks), so it is read with care. A section of `previous` whose id is not a section id (an area of `ctx`,
    `forums` or `also`) is not counted: the retry had to rename or drop it.
    """
    allowed = (*ctx.area_ids, FORUMS, ALSO)
    before = [sid for sid in _filled_section_ids(previous) if sid in allowed]
    after = set(_filled_section_ids(data))
    missing = [sid for sid in before if sid not in after]
    if not missing:
        return []
    names = ", ".join(_q(sid) for sid in missing)
    return [
        f"digest: the answer accepted on the retry has no items in section(s) {names}, which the rejected answer "
        "had with items; the retry may have dropped them"
    ]


def _filled_section_ids(data: Any) -> list[str]:
    """The ids of the sections that have at least one item, in order, without repeats."""
    sections = data.get("sections") if isinstance(data, Mapping) else None
    ids: list[str] = []
    for section in sections if isinstance(sections, list) else []:
        if not isinstance(section, Mapping):
            continue
        sid, items = section.get("id"), section.get("items")
        if isinstance(sid, str) and isinstance(items, list) and items and sid not in ids:
            ids.append(sid)
    return ids


# --- shared rules ---------------------------------------------------------------------------------------


def text_errors(path: str, kind: str, value: Any) -> list[str]:
    """A text field: a non-empty string, under its cap, with no URL and no em dash."""
    if not isinstance(value, str):
        return [f"{path}: must be text"]
    errors = []
    if not value.strip():
        errors.append(f"{path}: must not be empty")
    limit = TEXT_LIMITS[kind]
    if len(value) > limit:
        errors.append(f"{path}: is {len(value)} characters long, the most allowed is {limit}")
    match = has_web_address(value)
    if match is not None:
        errors.append(
            f"{path}: must not contain a web address ({_q(match)}); write names without '/' between them and put "
            "links in refs"
        )
    if EM_DASH in value:
        errors.append(f"{path}: must not contain an em dash; use a comma, a colon or two sentences")
    return errors


def has_web_address(text: str) -> str | None:
    """The first web address pattern found in the text (after NFKC normalization), or None."""
    normal = unicodedata.normalize("NFKC", text)
    found = URL_IN_TEXT.search(normal) or HOST_WITH_PATH.search(normal)
    return found[0] if found else None


def _slug_errors(path: str, slug: Any) -> list[str]:
    if isinstance(slug, str) and SLUG.fullmatch(slug):
        return []
    return [f"{path}: {_q(slug)} is not a valid slug (lowercase a to z, 0 to 9 and -, at most 80 characters)"]


def _status_errors(path: str, status: Any, *, allow_null: bool) -> list[str]:
    if status in STATUSES or (allow_null and status is None):
        return []
    return [f"{path}: {_q(status)} is not a status (use act, watch or know)"]


def _previous_errors(path: str, previous: Any, ctx: RunContext) -> list[str]:
    if previous is None:
        return []
    run, slug = previous.get("run"), previous.get("slug")
    if run == ctx.run_id:
        return [f"{path}: must point to an earlier run, not this one"]
    if (run, slug) not in ctx.history:
        return [f"{path}: no story {_q(slug)} in run {_q(run)} of the recent history"]
    return []


def _known(ref: Any, ctx: RunContext) -> bool:
    return isinstance(ref, str) and (ref in ctx.items or ref in ctx.articles)


def _q(value: Any, limit: int = 60) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 4] + "...'"


__all__ = [
    "ALSO_MAX",
    "AREA_SECTION_MAX",
    "FORUM_SOURCE_MAX",
    "TEXT_LIMITS",
    "Item",
    "RunContext",
    "brief_refs",
    "check_digest",
    "check_shortlist",
    "check_understand",
    "dropped_sections",
    "has_web_address",
    "load_context",
    "text_errors",
]
