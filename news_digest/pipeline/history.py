"""The stories shown in recent runs (architecture 3.4, the context step), which the run drops or marks
(`cluster.drop_shown`).

A run counts when its folder `<data_dir>/runs/<run_id>/` has a current `digest.json` (`store.runs.is_current`). A
run that is still going (no `digest.json` yet), a broken file or an older digest is skipped. `shown_stories` gives
every section item of the last runs, with the canonical URLs of the refs it links (from that run's `raw.json` and
`articles.json`), its headline and the source titles of those refs (the item titles in `raw.json`; an article ref
`aN` has the title of the item it was read from). The titles let a later run find the story again when the
headline is in another language than its sources.
"""

import json
from pathlib import Path
from typing import Any

from news_digest.pipeline.cluster import ShownStory
from news_digest.pipeline.urls import canonical_url
from news_digest.store.runs import RUN_ID, is_current


def shown_stories(data_dir: Path, limit: int) -> list[ShownStory]:
    """The items shown in the last `limit` runs with a current digest, newest run first."""
    if limit <= 0:
        return []
    out: list[ShownStory] = []
    taken = 0
    for run_id in _run_ids(data_dir / "runs"):
        folder = data_dir / "runs" / run_id
        digest = _read_json(folder / "digest.json")
        if not is_current(digest):
            continue
        raw, articles = _read_json(folder / "raw.json"), _read_json(folder / "articles.json")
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
    """Each section item with the refs it links (`ref` and `refs`)."""
    out = []
    for section in _dicts(digest.get("sections")):
        for item in _dicts(section.get("items")):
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


def _run_ids(runs_dir: Path) -> list[str]:
    try:
        names = [p.name for p in runs_dir.iterdir() if p.is_dir()]
    except OSError:
        return []
    return sorted((n for n in names if RUN_ID.match(n)), reverse=True)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _dicts(value: Any) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""
