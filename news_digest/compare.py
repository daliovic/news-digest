"""Compare two digest runs: tokens and cost per model stage, story count, and overlap of the chosen stories.

`news-digest compare-runs <run A> <run B>` prints `compare_runs()`. It is made to compare one run of each
`[digest] pipeline` ("single" and "two_stage"). It reads only the run folders (`digest.json`, `raw.json`,
`articles.json`): no model call, no network.

Two "For you" stories match when they link the same article (the canonical URL of a linked item or article, as
in `pipeline.understand.canonical_url`) or share a slug. Runs made at different times fetch different news, so
compare runs made close together.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from news_digest.pipeline.understand import canonical_url
from news_digest.store.runs import run_dir

STAGE_ORDER = ("shortlist", "understand", "digest")


class CompareError(Exception):
    """A run cannot be read (no folder, no digest.json)."""


@dataclass(frozen=True)
class Story:
    slug: str
    headline: str
    urls: frozenset[str]


@dataclass
class RunSummary:
    run_id: str
    pipeline: str
    model: str
    usage: dict[str, Any]
    stages: dict[str, dict[str, Any]]
    understand: dict[str, int] | None
    stories: list[Story] = field(default_factory=list)


def load_run(data_dir: Path, run_id: str) -> RunSummary:
    folder = run_dir(data_dir, run_id)
    digest = _read(folder / "digest.json")
    if not isinstance(digest, dict):
        raise CompareError(f"run {run_id}: no readable digest.json in {folder}")
    urls = _ref_urls(_read(folder / "raw.json"), _read(folder / "articles.json"))
    stories = []
    for s in digest.get("for_you") or []:
        refs = [str(link.get("ref")) for link in s.get("links") or [] if isinstance(link, dict)]
        found = frozenset(u for ref in refs for u in urls.get(ref, ()))
        stories.append(Story(str(s.get("slug") or ""), str(s.get("headline") or ""), found))
    method = digest.get("method") if isinstance(digest.get("method"), dict) else {}
    stages = digest.get("usage_by_stage") if isinstance(digest.get("usage_by_stage"), dict) else {}
    understand = digest.get("understand") if isinstance(digest.get("understand"), dict) else None
    return RunSummary(
        run_id,
        str(digest.get("pipeline") or "older run"),
        str(method.get("model") or "?"),
        digest.get("usage") if isinstance(digest.get("usage"), dict) else {},
        stages,
        understand,
        stories,
    )


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _ref_urls(raw: Any, articles: Any) -> dict[str, set[str]]:
    """Each ref of the run to the canonical URLs it stands for. An article (`aN`) stands for its final URL and the
    URL of the item it was read from."""
    out: dict[str, set[str]] = {}
    items = raw.get("items", []) if isinstance(raw, dict) else []
    for item in items:
        if isinstance(item, dict) and item.get("url"):
            out.setdefault(str(item.get("ref")), set()).add(canonical_url(str(item["url"])))
    for a in articles.get("articles", []) if isinstance(articles, dict) else []:
        if not isinstance(a, dict):
            continue
        found = set(out.get(str(a.get("source_ref")), set()))
        if a.get("url"):
            found.add(canonical_url(str(a["url"])))
        out[str(a.get("ref"))] = found
    return out


def matches(a: Story, b: Story) -> bool:
    return bool(a.urls & b.urls) or (bool(a.slug) and a.slug == b.slug)


def compare_runs(data_dir: Path, run_a: str, run_b: str) -> str:
    """The comparison as text lines."""
    a, b = load_run(data_dir, run_a), load_run(data_dir, run_b)
    lines = [f"{'':<22}{_head(a):>28}{_head(b):>28}"]
    lines.append(f"{'model':<22}{a.model:>28}{b.model:>28}")
    for stage in [s for s in STAGE_ORDER if s in a.stages or s in b.stages]:
        for key, label in (("input_tokens", "in"), ("output_tokens", "out"), ("cost_usd", "cost")):
            lines.append(f"{stage + ' ' + label:<22}{_num(a.stages, stage, key):>28}{_num(b.stages, stage, key):>28}")
    for key, label in (("input_tokens", "in"), ("output_tokens", "out"), ("cost_usd", "cost")):
        lines.append(f"{'total ' + label:<22}{_value(a.usage.get(key), key):>28}{_value(b.usage.get(key), key):>28}")
    if a.understand or b.understand:
        for key in ("articles", "cached", "new", "private", "calls"):
            lines.append(f"{'understand ' + key:<22}{_count(a.understand, key):>28}{_count(b.understand, key):>28}")
    lines.append(f"{'for you stories':<22}{len(a.stories):>28}{len(b.stories):>28}")
    in_both = [s for s in a.stories if any(matches(s, t) for t in b.stories)]
    lines.append("")
    lines.append(
        f"Stories in both runs: {len(in_both)} of {len(a.stories)} ({a.run_id}) and {len(b.stories)} ({b.run_id})"
    )
    for s in in_both:
        lines.append(f"  = {s.headline}")
    for s in a.stories:
        if s not in in_both:
            lines.append(f"  only {a.run_id}: {s.headline}")
    for t in b.stories:
        if not any(matches(s, t) for s in a.stories):
            lines.append(f"  only {b.run_id}: {t.headline}")
    return "\n".join(lines)


def _head(run: RunSummary) -> str:
    return f"{run.run_id} ({run.pipeline})"


def _num(stages: dict[str, dict[str, Any]], stage: str, key: str) -> str:
    u = stages.get(stage)
    if not isinstance(u, dict):
        return "-"
    return _value(u.get(key), key)


def _value(value: Any, key: str) -> str:
    if key == "cost_usd":
        return f"${value:.4f}" if isinstance(value, int | float) else "unknown"
    return f"{value:,}" if isinstance(value, int) else "-"


def _count(stats: dict[str, int] | None, key: str) -> str:
    return str(stats.get(key, "-")) if stats else "-"
