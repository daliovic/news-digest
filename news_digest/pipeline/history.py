"""History of recent runs: the stories with a slug in the last digests (architecture 3.4, step 2).

A run counts when its folder `<data_dir>/runs/<run_id>/` has a readable `digest.json` (version 1 or 2), as in
the old `history.py`. A run that is still going (no `digest.json` yet) or a broken file is skipped. Stories are
the `for_you` stories and the section items that have a valid slug; a section item's area is its section id.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from news_digest.pipeline.context import HistoryEntry
from news_digest.pipeline.validate import SLUG
from news_digest.store.runs import RUN_ID


def recent_history(data_dir: Path, limit: int, *, before: str | None = None) -> list[HistoryEntry]:
    """The stories of the last `limit` runs with a digest, newest run first.

    `before` (a run id) leaves out that run and every later one, so a run never sees itself.
    """
    if limit <= 0:
        return []
    out: list[HistoryEntry] = []
    taken = 0
    for run_id in _run_ids(data_dir / "runs"):
        if before is not None and run_id >= before:
            continue
        digest = _read_digest(data_dir / "runs" / run_id / "digest.json")
        if digest is None:
            continue
        out += _stories(run_id, digest)
        taken += 1
        if taken == limit:
            break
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
