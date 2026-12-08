"""The parts of a digest run around the rank step that need no model (architecture 3.4): the rank input, the
ranked list, the area sections and the stories to read. `pipeline.digest` runs the steps; this module only
computes.

- `rank_lines`: the compact cluster lines of the rank task, within the token budget of the task. When they do not
  fit, the stories with the fewest sources (then the oldest) are left out first, and a warning says how many.
- `ranked_stories`: the rank answer joined to its clusters, with the clusters the model says are the same story
  merged (`same_as`, see below), best first: score, then number of sources, then the newest time, then the
  cluster order. Over `per_area` stories in an area, the best `per_area` of that area are kept (a warning, not a
  retry: the answer is valid, only longer than asked). The cut is per area, not over all areas, so a crowded area
  never takes the slots of a quiet one.
- Merging: every kept id and the ids of its `same_as` list are one story, and lists that share an id join (a
  `same_as` id that the model also kept on its own, or put in two lists, is not an error). `same_as` is
  untrusted (a title can ask the model to merge other stories, and a weak model can merge two events), so the
  merges have limits that need no shared words, because outlets word one story differently and in other
  languages ("Windows 11 updates" and "Patch Tuesday"; a French and an Arabic title):
  - `same_as_links` ignores, with a warning, unknown ids (no retry for them) and ids past the first MAX_SAME_AS
    of a list; a story never joins more than MAX_MERGED clusters;
  - the story's main cluster (its link, title, primary item and area hint) is the merged cluster with the most
    sources (on a tie, the best entry's own cluster), not the line the model kept: one item cannot take over the
    link of a story that more outlets carry. The other clusters show as "Also" links, so a wrong merge is
    visible;
  - the headline and the note must belong to that main cluster, so a headline written for one line is never
    shown with the link and source of another (a one-source line with an injected title, or a weak model that
    joins two events). They come from the best entry when its own cluster is the main one, else from the main
    cluster's own entry when the model kept it too, else the headline is the main cluster's source title, with
    no note.
  The story takes the area and score of its best entry (highest score, then the first in the answer); the refs,
  titles, sources and URLs of the other clusters are added (`cluster.merge_clusters`).
- Repeats of shown stories (`shown_repeat`): a story is left out, with a warning, when every cluster of it has
  `shown` (an earlier digest had a close story) and no entry of it names something `new`. A story with a cluster
  that was not shown stays (a follow-up the model listed in the `same_as` of the old line), and when no entry
  names something new, that cluster is its main one.
- `build_sections`: one section per configured area with stories, in config order, each with the best `per_area`
  stories of its area. An item has the cluster id, the ref of its title (`ref`), all its refs (`refs`), the
  `headline` the rank step wrote (in the configured language), the source `title` (the page shows it as the
  link's tooltip), the source names (`sources`), a `slug` made from the source title in code (`story_slug`,
  unique in the run, so the "developing" list and the story pages find a story again), the note and the score.
  The page takes the link, source and time from the refs.
- `top_stories`: the best `read_top` stories of all sections, whose articles the read step fetches (`read_ref`).
"""

import datetime as dt
import hashlib
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from news_digest.config import Area
from news_digest.pipeline.cluster import Cluster, merge_clusters

MAX_SAME_AS = 4  # ids used from one `same_as` list
MAX_MERGED = 5  # clusters in one merged story
SLUG_CHARS = 60
SLUG_MIN_CHARS = 12  # a shorter slug gets the title hash, as does one that keeps under half of the title's letters
NOT_SLUG = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class Ranked:
    cluster: Cluster
    score: int
    area: str
    note: str
    headline: str
    merged: tuple[str, ...] = ()  # the ids of the clusters merged into this one (`same_as`)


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
    answer: Sequence[Mapping], clusters: Mapping[str, Cluster], per_area: int
) -> tuple[list[Ranked], list[str]]:
    """(stories best first, warnings). The answer passed `check_rank`, so every kept id is known and not repeated.
    The `same_as` ids are checked here (`same_as_links`): the ones that cannot be used are ignored, with a warning,
    never a retry. Repeats of shown stories are left out (`shown_repeat`)."""
    links, warnings = same_as_links(answer, clusters)
    parent: dict[str, str] = {}

    def find(cid: str) -> str:
        while parent.setdefault(cid, cid) != cid:
            cid = parent[cid]
        return cid

    size: dict[str, int] = {}
    for main, other in links:
        a, b = find(main), find(other)
        if a == b:
            continue
        if size.get(a, 1) + size.get(b, 1) > MAX_MERGED:
            warnings.append(f"rank: {other} not merged into {main}: a story joins at most {MAX_MERGED} lines")
            continue
        parent[b] = a
        size[a] = size.get(a, 1) + size.get(b, 1)
    best: dict[str, tuple[int, Mapping]] = {}  # group root -> (answer position, entry)
    for n, e in enumerate(answer):
        root = find(str(e["id"]))
        if root not in best or int(e["score"]) > int(best[root][1]["score"]):
            best[root] = (n, e)
    members: dict[str, list[str]] = {}
    for cid in [*parent, *(str(e["id"]) for e in answer)]:
        group = members.setdefault(find(cid), [])
        if cid not in group:
            group.append(cid)
    entries = {str(e["id"]): e for e in answer}
    out = []
    for root, (_, e) in sorted(best.items(), key=lambda kv: kv[1][0]):
        group = members[root]
        group_entries = [entries[c] for c in group if c in entries]
        if shown_repeat(group, group_entries, clusters):
            ids = ", ".join(sorted(group, key=_num))
            warnings.append(f"rank: {ids} left out: shown before, and the answer names nothing new")
            continue
        named_new = any(_new(x) for x in group_entries)
        entry_id = str(e["id"])
        main = max(
            group,
            key=lambda c: (named_new or not clusters[c].shown, len(clusters[c].sources), c == entry_id, -_num(c)),
        )
        others = sorted((c for c in group if c != main), key=_num)
        cluster = merge_clusters(clusters[main], [clusters[c] for c in others]) if others else clusters[main]
        own = e if main == entry_id else entries.get(main)
        if own is not None:
            headline, note = str(own["headline"]).strip(), str(own["note"]).strip()
        else:
            headline, note = clusters[main].title.strip(), ""
        out.append(Ranked(cluster, int(e["score"]), str(e["area"]), note, headline, tuple(others)))
    out.sort(key=_order)
    counts: dict[str, int] = {}
    kept: list[Ranked] = []
    for r in out:  # best first, so the first `per_area` of each area are its best
        counts[r.area] = counts.get(r.area, 0) + 1
        if counts[r.area] <= per_area:
            kept.append(r)
    over = {area: n for area, n in counts.items() if n > per_area}
    if over:
        areas = ", ".join(f"{area} {n}" for area, n in over.items())
        warnings.append(
            f"rank: the model kept more than the {per_area} stories asked per area ({areas}); "
            f"the best {per_area} of each area are used"
        )
    return kept, warnings


def shown_repeat(group: Sequence[str], entries: Sequence[Mapping], clusters: Mapping[str, Cluster]) -> bool:
    """A merged story repeats a shown one: every cluster of it had `shown` and none of its entries wrote what is
    new (`new`, what the story adds to the earlier headline)."""
    return all(clusters[c].shown for c in group) and not any(_new(e) for e in entries)


def _new(entry: Mapping) -> bool:
    return bool(str(entry.get("new") or "").strip())


def same_as_links(
    answer: Sequence[Mapping], clusters: Mapping[str, Cluster]
) -> tuple[list[tuple[str, str]], list[str]]:
    """The (kept id, other id) pairs of the `same_as` lists that may be merged, and a warning for each id that is
    ignored: an unknown id, the entry's own id, and ids past the first MAX_SAME_AS of a list (module docstring)."""
    pairs: list[tuple[str, str]] = []
    warnings: list[str] = []
    for e in answer:
        main = str(e["id"])
        others = [str(o) for o in e["same_as"] if str(o) != main]
        if len(others) > MAX_SAME_AS:
            warnings.append(f"rank: {main} lists {len(others)} ids in same_as; only the first {MAX_SAME_AS} are used")
            others = others[:MAX_SAME_AS]
        for other in others:
            if other not in clusters:
                warnings.append(f"rank: unknown id {other} in the same_as of {main} ignored")
            else:
                pairs.append((main, other))
    return pairs, warnings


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
        "headline": r.headline or c.title,
        "title": c.title,
        "sources": list(c.sources),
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
