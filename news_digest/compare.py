"""Compare two digest runs: tokens and cost per model step, story counts, and overlap of the chosen stories.

`news-digest compare-runs <run A> <run B>` prints `compare_runs()`. It is made to compare a classic run with a v2
run (`[digest] flow`), made close together. It reads only the run folders (`digest.json`, `raw.json`,
`articles.json` and `radio/script.json`): no model call, no network.

- Steps: `shortlist` and `digest` (classic), `rank` (v2), from `usage_by_stage`, and `radio_script` from the
  `usage` of `radio/script.json` when the run has a radio script written by this version. "digest job" is the
  usage of the digest run; "with radio" adds the radio script (the TTS is the same for both flows, so it is left
  out).
- Top stories: the "For you" stories of a classic run, the `top` stories of a v2 run (the ones whose articles
  were read; the radio script tells them in full). Two stories match when they link the same article (the
  canonical URL of a linked item or article, `pipeline.urls.canonical_url`) or share a slug.
- Section items: every item of the sections (area lists, and for classic also forums and "Also happening"),
  matched by URL the same way.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from news_digest.pipeline.history import ref_urls
from news_digest.store.runs import run_dir

STAGE_ORDER = ("shortlist", "digest", "rank", "radio_script")
USAGE_KEYS = (("input_tokens", "in"), ("output_tokens", "out"), ("cost_usd", "cost"))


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
    flow: str
    model: str
    usage: dict[str, Any]
    stages: dict[str, dict[str, Any]]
    radio_model: str = ""
    top: list[Story] = field(default_factory=list)
    items: list[Story] = field(default_factory=list)

    def with_radio(self) -> dict[str, Any]:
        """The usage of the digest run plus the radio script, when the run has one."""
        radio = self.stages.get("radio_script")
        if not isinstance(radio, dict):
            return self.usage
        out: dict[str, Any] = {}
        for key, _ in USAGE_KEYS:
            a, b = self.usage.get(key), radio.get(key)
            out[key] = a + b if isinstance(a, int | float) and isinstance(b, int | float) else None
        return out


def load_run(data_dir: Path, run_id: str) -> RunSummary:
    folder = run_dir(data_dir, run_id)
    digest = _read(folder / "digest.json")
    if not isinstance(digest, dict):
        raise CompareError(f"run {run_id}: no readable digest.json in {folder}")
    urls = ref_urls(_read(folder / "raw.json"), _read(folder / "articles.json"))
    flow = "v2" if digest.get("flow") == "v2" else "classic"

    def story(obj: dict, refs: list[str]) -> Story:
        found = frozenset(u for ref in refs for u in urls.get(ref, ()))
        return Story(str(obj.get("slug") or ""), str(obj.get("headline") or ""), found)

    items: list[tuple[dict, list[str]]] = []
    for section in _dicts(digest.get("sections")):
        for item in _dicts(section.get("items")) + [
            i for g in _dicts(section.get("groups")) for i in _dicts(g.get("items"))
        ]:
            refs = [str(r) for r in item.get("refs") or []] or ([str(item["ref"])] if item.get("ref") else [])
            items.append((item, refs))
    if flow == "v2":
        by_cluster = {str(i.get("cluster")): (i, refs) for i, refs in items}
        top = [story(*by_cluster[c]) for c in digest.get("top") or [] if c in by_cluster]
    else:
        top = [
            story(s, [str(link.get("ref")) for link in _dicts(s.get("links"))]) for s in _dicts(digest.get("for_you"))
        ]
    method = digest.get("method") if isinstance(digest.get("method"), dict) else {}
    stages = dict(digest.get("usage_by_stage")) if isinstance(digest.get("usage_by_stage"), dict) else {}
    script = _read(folder / "radio" / "script.json")
    radio_model = ""
    if isinstance(script, dict) and isinstance(script.get("usage"), dict):
        stages["radio_script"] = script["usage"]
        radio_model = str(script.get("model") or "")
    return RunSummary(
        run_id,
        flow,
        str(method.get("model") or "?"),
        digest.get("usage") if isinstance(digest.get("usage"), dict) else {},
        stages,
        radio_model,
        top,
        [story(i, refs) for i, refs in items],
    )


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _dicts(value: Any) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def matches(a: Story, b: Story) -> bool:
    return bool(a.urls & b.urls) or (bool(a.slug) and a.slug == b.slug)


def compare_runs(data_dir: Path, run_a: str, run_b: str) -> str:
    """The comparison as text lines."""
    a, b = load_run(data_dir, run_a), load_run(data_dir, run_b)
    rows = [("", _head(a), _head(b))]
    rows.append(("model", a.model, b.model))
    if a.radio_model or b.radio_model:
        rows.append(("radio script model", a.radio_model or "-", b.radio_model or "-"))
    for stage in [s for s in STAGE_ORDER if s in a.stages or s in b.stages]:
        for key, label in USAGE_KEYS:
            rows.append((f"{stage} {label}", _num(a.stages, stage, key), _num(b.stages, stage, key)))
    for key, label in USAGE_KEYS:
        rows.append((f"digest job {label}", _value(a.usage.get(key), key), _value(b.usage.get(key), key)))
    if "radio_script" in a.stages or "radio_script" in b.stages:
        ra, rb = a.with_radio(), b.with_radio()
        for key, label in USAGE_KEYS:
            rows.append((f"with radio {label}", _value(ra.get(key), key), _value(rb.get(key), key)))
    rows.append(("top stories", str(len(a.top)), str(len(b.top))))
    rows.append(("section items", str(len(a.items)), str(len(b.items))))

    lines = _table(rows)

    in_both = [s for s in a.top if any(matches(s, t) for t in b.top)]
    lines.append("")
    lines.append(f"Top stories in both runs: {len(in_both)} of {len(a.top)} ({a.run_id}) and {len(b.top)} ({b.run_id})")
    for s in in_both:
        lines.append(f"  = {s.headline}")
    for s in a.top:
        if s not in in_both:
            lines.append(f"  only {a.run_id}: {s.headline}")
    for t in b.top:
        if not any(matches(s, t) for s in a.top):
            lines.append(f"  only {b.run_id}: {t.headline}")
    shared = sum(1 for s in a.items if any(s.urls & t.urls for t in b.items))
    lines.append(
        f"Section items in both runs (same link): {shared} of {len(a.items)} ({a.run_id}) and "
        f"{len(b.items)} ({b.run_id})"
    )
    return "\n".join(lines)


def _table(rows: list[tuple[str, str, str]]) -> list[str]:
    """The rows as text: the label column on the left, the two run columns on the right, each as wide as its
    longest cell plus two spaces, so long model ids never touch."""
    widths = [max(len(r[n]) for r in rows) + 2 for n in range(3)]
    return [f"{label:<{widths[0]}}{a:>{widths[1]}}{b:>{widths[2]}}" for label, a, b in rows]


def _head(run: RunSummary) -> str:
    return f"{run.run_id} ({run.flow})"


def _num(stages: dict[str, dict[str, Any]], stage: str, key: str) -> str:
    u = stages.get(stage)
    if not isinstance(u, dict):
        return "-"
    return _value(u.get(key), key)


def _value(value: Any, key: str) -> str:
    if key == "cost_usd":
        return f"${value:.4f}" if isinstance(value, int | float) else "unknown"
    return f"{value:,}" if isinstance(value, int) else "-"
