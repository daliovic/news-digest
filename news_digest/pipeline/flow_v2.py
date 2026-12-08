"""The parts of the v2 flow that need no model (architecture 3.4, "Flow v2"): the rank input, the ranked list, the
area sections and the stories to read. `pipeline.digest` runs the flow; this module only computes.

- `rank_lines`: the compact cluster lines of the rank task, within the token budget of the task. When they do not
  fit, the stories with the fewest sources (then the oldest) are left out first, and a warning says how many.
- `ranked_stories`: the rank answer joined to its clusters, best first: score, then number of sources, then the
  newest time, then the cluster order. Over `keep_max` entries, the best `keep_max` are kept (a warning, not a
  retry: the answer is valid, only longer than asked).
- `build_sections`: one section per configured area with stories, in config order, each with the best `per_area`
  stories of its area. An item has the cluster id, the ref of its title (`ref`), all its refs (`refs`), the title
  (`headline`), a `slug` made from the title in code (`story_slug`, unique in the run, so the classic history and
  the "developing" list see v2 stories too), the note and the score. The page takes the link, source and time
  from the refs.
- `top_stories`: the best `read_top` stories of all sections, whose articles the read step fetches (`read_ref`).
"""

import datetime as dt
import hashlib
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from news_digest.config import Area
from news_digest.pipeline.cluster import Cluster

SLUG_CHARS = 60
SLUG_MIN_CHARS = 12  # a shorter slug gets the title hash, as does one that keeps under half of the title's letters
NOT_SLUG = re.compile(r"[^a-z0-9]+")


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
    order = sorted(clusters, key=lambda c: (len(c.sources), _time(c.published), -_num(c.id)), reverse=True)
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
    sections: list[dict] = []
    slugs: set[str] = set()
    for area in areas:
        stories = [r for r in ranked if r.area == area.id][:per_area]  # `ranked` is already best first
        if stories:
            sections.append({"id": area.id, "items": [_item(r, slugs) for r in stories]})
    return sections


def story_slug(title: str) -> str:
    """A slug (`^[a-z0-9-]{1,80}$`) from a title: its ASCII letters and digits, at most SLUG_CHARS, cut at a word.
    A title without them (Arabic) gets "story-" and a hash of the title. When the slug keeps little of the title
    (under SLUG_MIN_CHARS, or under half of its letters and digits: a mixed Arabic and Latin title, or a long word
    cut off), "-" and 6 characters of the hash are added, so two titles that share only a brand name do not get
    the same slug in different runs. The same title always gives the same slug."""
    digest = hashlib.sha256(title.encode("utf-8")).hexdigest()
    ascii_text = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii").lower()
    slug = NOT_SLUG.sub("-", ascii_text).strip("-")
    if len(slug) > SLUG_CHARS:
        slug = slug[:SLUG_CHARS].rsplit("-", 1)[0]
    if not slug:
        return "story-" + digest[:10]
    kept = sum(ch.isalnum() for ch in slug)
    if len(slug) < SLUG_MIN_CHARS or kept * 2 < sum(ch.isalnum() for ch in title):
        slug = f"{slug}-{digest[:6]}"
    return slug


def top_stories(ranked: Sequence[Ranked], sections: Sequence[Mapping], read_top: int) -> list[Ranked]:
    """The best `read_top` stories that are in a section, best first."""
    shown = {item["cluster"] for s in sections for item in s["items"]}
    return [r for r in ranked if r.cluster.id in shown][:read_top]


def read_ref(cluster: Cluster) -> str:
    """The ref whose article is read for a story: the ref of its title (`Cluster.primary`, which avoids Reddit
    posts and Google News items when the story has another source)."""
    return cluster.primary


def _item(r: Ranked, slugs: set[str]) -> dict:
    c = r.cluster
    base = story_slug(c.title)
    slug, n = base, 2
    while slug in slugs:  # two stories with the same title words in one run
        slug, n = f"{base}-{n}", n + 1
    slugs.add(slug)
    return {
        "cluster": c.id,
        "ref": c.primary,
        "refs": list(c.refs),
        "headline": c.title,
        "slug": slug,
        "note": r.note,
        "score": r.score,
    }


def _order(r: Ranked) -> tuple:
    return (-r.score, -len(r.cluster.sources), -_time(r.cluster.published), _num(r.cluster.id))


def _time(iso: str) -> float:
    try:
        return dt.datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return 0.0


def _num(cluster_id: str) -> int:
    return int(cluster_id[1:]) if cluster_id[1:].isdigit() else 0
