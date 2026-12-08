"""History of recent runs: the stories with a slug in the last digests (architecture 3.4, step 2).

A run counts when its folder `<data_dir>/runs/<run_id>/` has a readable `digest.json` (version 1 or 2), as in
the old `history.py`. A run that is still going (no `digest.json` yet) or a broken file is skipped. Stories are
the `for_you` stories and the section items that have a valid slug; a section item's area is its section id.

`shown_stories` is the history of the v2 flow, which drops stories already shown (`cluster.drop_shown`): every
"For you" story and section item of the last runs (both flows), with the canonical URLs of the refs it links
(from that run's `raw.json` and `articles.json`), its headline and the source titles of those refs (the item
titles in `raw.json`; an article ref `aN` has the title of the item it was read from). The titles let a later run
find the story again when the headline is in another language than its sources.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from news_digest.pipeline.cluster import ShownStory
from news_digest.pipeline.context import HistoryEntry
from news_digest.pipeline.urls import canonical_url
from news_digest.pipeline.validate import SLUG
from news_digest.store.runs import RUN_ID


def recent_history(data_dir: Path, limit: int) -> list[HistoryEntry]:
    """The stories of the last `limit` runs with a digest, newest run first.

    The run that asks has no `digest.json` yet, so it is never in its own history.
    """
    if limit <= 0:
        return []
    out: list[HistoryEntry] = []
    taken = 0
    for run_id in _run_ids(data_dir / "runs"):
        digest = _read_digest(data_dir / "runs" / run_id / "digest.json")
        if digest is None:
            continue
        out += _stories(run_id, digest)
        taken += 1
        if taken == limit:
            break
    return out


def shown_stories(data_dir: Path, limit: int) -> list[ShownStory]:
    """The stories and items shown in the last `limit` runs with a digest, newest run first."""
    if limit <= 0:
        return []
    out: list[ShownStory] = []
    taken = 0
    for run_id in _run_ids(data_dir / "runs"):
        folder = data_dir / "runs" / run_id
        digest = _read_digest(folder / "digest.json")
        if digest is None:
            continue
        raw, articles = _read_digest(folder / "raw.json"), _read_digest(folder / "articles.json")
        urls, titles = ref_urls(raw, articles), ref_titles(raw, articles)
        for obj, refs in _shown(digest):
            found = frozenset(u for ref in refs for u in urls.get(ref, ()))
            names = tuple(dict.fromkeys(titles[ref] for ref in refs if titles.get(ref)))
            out.append(ShownStory(run_id, found, _text(obj.get("headline")), names))
        taken += 1
        if taken == limit:
            break
    return out


def _shown(digest: dict) -> list[tuple[dict, list[str]]]:
    """Each shown story or item with the refs it links: `links[].ref` of a story, `ref` and `refs` of an item."""
    out = []
    for story in _dicts(digest.get("for_you")):
        out.append((story, [str(link.get("ref")) for link in _dicts(story.get("links"))]))
    for section in _dicts(digest.get("sections")):
        for item in _section_items(section):
            refs = [str(r) for r in item.get("refs") or [] if isinstance(r, str)]
            if isinstance(item.get("ref"), str) and item["ref"] not in refs:
                refs.insert(0, item["ref"])
            out.append((item, refs))
    return out


def ref_urls(raw: Any, articles: Any) -> dict[str, set[str]]:
    """Each ref of a run to the canonical URLs it stands for. An article (`aN`) stands for its final URL and the
    URL of the item it was read from."""
    out: dict[str, set[str]] = {}
    for item in _dicts(raw.get("items") if isinstance(raw, dict) else None):
        if item.get("url"):
            out.setdefault(str(item.get("ref")), set()).add(canonical_url(str(item["url"])))
    for a in _dicts(articles.get("articles") if isinstance(articles, dict) else None):
        found = set(out.get(str(a.get("source_ref")), set()))
        if a.get("url"):
            found.add(canonical_url(str(a["url"])))
        out[str(a.get("ref"))] = found
    return out


def ref_titles(raw: Any, articles: Any) -> dict[str, str]:
    """Each ref of a run to its source title: the item title, and for an article the title of its item."""
    out = {
        str(item.get("ref")): item["title"]
        for item in _dicts(raw.get("items") if isinstance(raw, dict) else None)
        if isinstance(item.get("title"), str) and item["title"].strip()
    }
    for a in _dicts(articles.get("articles") if isinstance(articles, dict) else None):
        title = out.get(str(a.get("source_ref")))
        if title:
            out[str(a.get("ref"))] = title
    return out


def history_step(data_dir: Path) -> Callable[[int], list[HistoryEntry]]:
    """The `history(limit)` step of `DigestSteps`."""

    def history(limit: int) -> list[HistoryEntry]:
        return recent_history(data_dir, limit)

    return history


def _run_ids(runs_dir: Path) -> list[str]:
    try:
        names = [p.name for p in runs_dir.iterdir() if p.is_dir()]
    except OSError:
        return []
    return sorted((n for n in names if RUN_ID.match(n)), reverse=True)


def _read_digest(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _stories(run_id: str, digest: dict) -> list[HistoryEntry]:
    out = []
    for story in _dicts(digest.get("for_you")):
        entry = _entry(run_id, story, story.get("area"))
        if entry:
            out.append(entry)
    for section in _dicts(digest.get("sections")):
        for item in _section_items(section):
            entry = _entry(run_id, item, section.get("id"))
            if entry:
                out.append(entry)
    return out


def _section_items(section: dict) -> list[dict]:
    """Items of a section; version 1 forum sections keep them in `groups`."""
    items = _dicts(section.get("items"))
    for group in _dicts(section.get("groups")):
        items += _dicts(group.get("items"))
    return items


def _entry(run_id: str, obj: dict, area: Any) -> HistoryEntry | None:
    slug = obj.get("slug")
    if not isinstance(slug, str) or not SLUG.fullmatch(slug):
        return None
    return HistoryEntry(run_id, slug, _text(area), _text(obj.get("status")), _text(obj.get("headline")))


def _dicts(value: Any) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""
