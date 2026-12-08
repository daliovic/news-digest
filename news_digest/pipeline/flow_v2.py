"""The parts of the v2 flow that need no model (architecture 3.4, "Flow v2"): the rank input, the ranked list, the
area sections and the stories to read. `pipeline.digest` runs the flow; this module only computes.

- `rank_lines`: the compact cluster lines of the rank task, within the token budget of the task. When they do not
  fit, the stories with the fewest sources (then the oldest) are left out first, and a warning says how many.
- `ranked_stories`: the rank answer joined to its clusters, best first: score, then number of sources, then the
  newest time, then the cluster order. Over `keep_max` entries, the best `keep_max` are kept (a warning, not a
  retry: the answer is valid, only longer than asked).
- `build_sections`: one section per configured area with stories, in config order, each with the best `per_area`
  stories of its area. An item has the cluster id, the ref of its title (`ref`), all its refs (`refs`), the title
  (`headline`), the note and the score. The page takes the link, source and time from the refs.
- `top_stories`: the best `read_top` stories of all sections, whose articles the read step fetches (`read_ref`).
"""

import datetime as dt
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from news_digest.config import Area
from news_digest.pipeline.cluster import Cluster


@dataclass(frozen=True)
class Ranked:
    cluster: Cluster
    score: int
    area: str
    note: str


def rank_lines(clusters: Sequence[Cluster], budget: int, cost: Callable[[list[dict]], int]) -> tuple[list[dict], int]:
    """(lines in cluster order, stories left out). `cost(lines)` is the tokens the lines take in the task input."""
    lines = [c.line() for c in clusters]
    if cost(lines) <= budget:
        return lines, 0
    order = sorted(clusters, key=lambda c: (c.items, _time(c.published), -_num(c.id)), reverse=True)
    low, high = 0, len(order)  # the most stories that fit, by bisection on the priority order
    while low < high:
        mid = (low + high + 1) // 2
        keep = {c.id for c in order[:mid]}
        if cost([c.line() for c in clusters if c.id in keep]) <= budget:
            low = mid
        else:
            high = mid - 1
    keep = {c.id for c in order[:low]}
    return [c.line() for c in clusters if c.id in keep], len(clusters) - low


def ranked_stories(
    answer: Sequence[Mapping], clusters: Mapping[str, Cluster], keep_max: int
) -> tuple[list[Ranked], str | None]:
    """(stories best first, warning or None). The answer passed `check_rank`, so every id is known and unique."""
    out = [Ranked(clusters[e["id"]], int(e["score"]), str(e["area"]), str(e["note"]).strip()) for e in answer]
    out.sort(key=_order)
    if len(out) <= keep_max:
        return out, None
    warning = f"rank: the model kept {len(out)} stories, more than the {keep_max} asked; the best {keep_max} are used"
    return out[:keep_max], warning


def build_sections(ranked: Sequence[Ranked], areas: Sequence[Area], per_area: int) -> list[dict]:
    """The area sections of digest.json, in config order; areas without stories are left out."""
    sections = []
    for area in areas:
        stories = [r for r in ranked if r.area == area.id][:per_area]  # `ranked` is already best first
        if stories:
            sections.append({"id": area.id, "items": [_item(r) for r in stories]})
    return sections


def top_stories(ranked: Sequence[Ranked], sections: Sequence[Mapping], read_top: int) -> list[Ranked]:
    """The best `read_top` stories that are in a section, best first."""
    shown = {item["cluster"] for s in sections for item in s["items"]}
    return [r for r in ranked if r.cluster.id in shown][:read_top]


def read_ref(cluster: Cluster) -> str:
    """The ref whose article is read for a story: the ref of its title (`Cluster.primary`, which avoids Reddit
    posts and Google News items when the story has another source)."""
    return cluster.primary


def _item(r: Ranked) -> dict:
    c = r.cluster
    return {
        "cluster": c.id,
        "ref": c.primary,
        "refs": list(c.refs),
        "headline": c.title,
        "note": r.note,
        "score": r.score,
    }


def _order(r: Ranked) -> tuple:
    return (-r.score, -r.cluster.items, -_time(r.cluster.published), _num(r.cluster.id))


def _time(iso: str) -> float:
    try:
        return dt.datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return 0.0


def _num(cluster_id: str) -> int:
    return int(cluster_id[1:]) if cluster_id[1:].isdigit() else 0
