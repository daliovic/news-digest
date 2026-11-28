"""Build raw.json and brief.txt from fetched items (task T1.1, spec 4.1).

- Feed items get refs "1", "2", ... in source order; Reddit posts get "r1", "r2", ... after them.
- The same story (same URL without tracking parameters) is kept once, with `also_in` naming the other sources.
  Reddit posts are deduped among themselves only, so a post keeps its own thread and comments.
- Muted sources (prefs `muted_sources`, matched on the source name or the Google News outlet) are skipped.
- brief.txt has one line per item. When it is over `max_input_tokens` (an estimate), the lowest ranked lines
  of the largest source groups are left out first, whole lines only, and a warning is recorded. raw.json
  always keeps every item, so every ref stays valid.
"""

import json
import math
import os
import sqlite3
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from news_digest.config import Config, RedditConfig
from news_digest.pipeline import reddit
from news_digest.pipeline.fetch import (
    FEED_TYPES,
    Source,
    Sources,
    Transport,
    clean,
    fetch_feeds,
    iso_minutes,
    load_sources,
    normalize_url,
    urllib_transport,
)
from news_digest.store.prefs import muted_sources
from news_digest.store.runs import create_run_dir, run_id_for

RAW_VERSION = 2
BRIEF_DESC_CHARS = 140
BYTES_PER_TOKEN = 4  # a rough estimate: about 4 characters of English per token, 2 of Arabic (2 bytes each)
SOURCES_FILE = "sources.json"


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text.encode("utf-8")) / BYTES_PER_TOKEN)


# --- collect -----------------------------------------------------------------------------------------------


def collect(
    sources: Sources,
    *,
    now: datetime,
    window_hours: int,
    timezone: str,
    muted: set[str],
    reddit_cfg: RedditConfig | None,
    transport: Transport,
    reddit_options: Mapping | None = None,
) -> dict:
    """Fetch every source and return the raw.json document (without brief warnings)."""
    now = now.astimezone(UTC)
    since = now - timedelta(hours=window_hours)
    active = [s for s in sources.sources if s.name.lower() not in muted]
    feeds = [s for s in active if s.type in FEED_TYPES]
    subs = [s for s in active if s.type == "reddit"]

    feed_results = fetch_feeds(feeds, since, now, transport)
    reddit_result = reddit.fetch_reddit(subs, since, reddit_cfg, transport, **(reddit_options or {}))

    counts: dict[str, int] = {}
    errors: list[str] = []
    feed_items = _merge([(s, items) for s, items, _ in feed_results], muted, counts)
    errors += [error for _, _, error in feed_results if error]
    reddit_items = _merge(reddit_result.results, muted, counts)
    for n, item in enumerate(feed_items, 1):
        item["ref"] = str(n)
    for n, item in enumerate(reddit_items, 1):
        item["ref"] = f"r{n}"
    items = [_tidy(i) for i in feed_items + reddit_items]
    return {
        "version": RAW_VERSION,
        "generated_at": iso_minutes(now),
        "timezone": timezone,
        "window_hours": window_hours,
        "since": iso_minutes(since),
        "sections": dict(sources.sections),
        "counts": {s.name: counts.get(s.name, 0) for s in active},
        "errors": errors,
        "warnings": list(reddit_result.warnings),
        "items": items,
    }


def _merge(results: list[tuple[Source, list[dict]]], muted: set[str], counts: dict[str, int]) -> list[dict]:
    seen: dict[str, dict] = {}
    out = []
    for source, found in results:
        counts.setdefault(source.name, 0)
        for item in found:
            if (item.get("outlet") or "").lower() in muted:
                continue
            key = normalize_url(item["url"])
            if key in seen:
                first = seen[key]
                if source.name != first["source"]:
                    first["also_in"] = sorted(set(first.get("also_in", [])) | {source.name})
                continue
            seen[key] = item
            out.append(item)
            counts[source.name] += 1
    return out


def _tidy(item: dict) -> dict:
    """Ref first, empty fields dropped, the outlet dropped when it is the source name."""
    out = {"ref": item["ref"]}
    out.update((k, v) for k, v in item.items() if k != "ref" and v not in (None, "", False, []))
    if out.get("outlet") == out["source"]:
        del out["outlet"]
    return out


# --- brief -------------------------------------------------------------------------------------------------


def brief_line(item: dict, zone: ZoneInfo) -> str:
    """`ref | source[/outlet][+also_in] | DD HH:MM | points/comments | title | description`."""
    src = item["source"] + (f"/{item['outlet']}" if item.get("outlet") else "")
    if item.get("also_in"):
        src += "+" + "+".join(item["also_in"])
    when = datetime.fromisoformat(item["published"]).astimezone(zone).strftime("%d %H:%M")
    score = f"{item['score']}p/{item.get('comments', 0)}c" if item.get("score") is not None else "-"
    desc = clean(item.get("desc", ""), BRIEF_DESC_CHARS)
    return f"{item['ref']} | {src} | {when} | {score} | {item['title']}" + (f" | {desc}" if desc else "")


def render_brief(raw: Mapping, items: list[dict], warnings: list[str]) -> str:
    zone = ZoneInfo(raw["timezone"])
    lines = [
        f"# brief generated {raw['generated_at']} UTC, window {raw['window_hours']:g}h, "
        f"times are {raw['timezone']} 'DD HH:MM'",
        "# ref | source[/outlet][+also_in] | time | points/comments | title | description",
    ]
    if raw["errors"]:
        lines.append("# feed errors: " + " ; ".join(raw["errors"]))
    if warnings:
        lines.append("# warnings: " + " ; ".join(warnings))
    current = None
    for item in items:
        if item["section"] != current:
            current = item["section"]
            lines.append(f"\n## {current}")
        lines.append(brief_line(item, zone))
    return "\n".join(lines) + "\n"


def build_brief(raw: Mapping, max_tokens: int) -> tuple[str, str | None]:
    """(brief text, trim warning or None). The text fits `max_tokens` (estimated) unless no line is left."""
    items = list(raw["items"])
    warnings = list(raw.get("warnings", []))
    text = render_brief(raw, items, warnings)
    if estimate_tokens(text) <= max_tokens:
        return text, None
    groups: dict[str, list[dict]] = {}
    for item in items:
        groups.setdefault(item["source"], []).append(item)
    order = list(groups)
    dropped: set[str] = set()
    warning = ""
    while True:
        biggest = max(order, key=lambda name: (len(groups[name]), order.index(name)), default=None)
        if biggest is None or not groups[biggest]:
            break
        dropped.add(groups[biggest].pop()["ref"])  # the lowest ranked line of the largest group
        kept = [i for i in items if i["ref"] not in dropped]
        warning = (
            f"brief trimmed to fit max_input_tokens ({max_tokens}, estimated): {len(dropped)} of {len(items)} "
            "items left out, the lowest ranked of the largest sources first"
        )
        text = render_brief(raw, kept, [*warnings, warning])
        if estimate_tokens(text) <= max_tokens:
            break
    return text, warning


# --- write -------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FetchOutput:
    run_id: str
    run_dir: Path
    raw: dict
    brief: str


def write_run_files(run_dir: Path, raw: dict, max_tokens: int) -> tuple[dict, str]:
    """Write raw.json and brief.txt. A trim warning is added to raw["warnings"] too."""
    brief, trim_warning = build_brief(raw, max_tokens)
    if trim_warning:
        raw = {**raw, "warnings": [*raw["warnings"], trim_warning]}
    _write_atomic(run_dir / "raw.json", json.dumps(raw, ensure_ascii=False, indent=2) + "\n")
    _write_atomic(run_dir / "brief.txt", brief)
    return raw, brief


def run_fetch(
    cfg: Config,
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    window_hours: int | None = None,
    transport: Transport = urllib_transport,
    environ: Mapping[str, str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> FetchOutput:
    """The fetch step of a run: read sources and muted sources, create the run folder, fetch, write files."""
    now = now or datetime.now(UTC)
    sources = load_sources(cfg.data_dir / SOURCES_FILE)
    raw = collect(
        sources,
        now=now,
        window_hours=window_hours or cfg.digest.window_hours,
        timezone=cfg.timezone,
        muted=muted_sources(conn),
        reddit_cfg=cfg.reddit,
        transport=transport,
        reddit_options={"environ": environ, "sleep": sleep},
    )
    run_id = run_id_for(now, cfg.timezone)
    run_dir = create_run_dir(cfg.data_dir, run_id)
    raw, brief = write_run_files(run_dir, raw, cfg.text_for("shortlist").max_input_tokens)
    return FetchOutput(run_id, run_dir, raw, brief)


def _write_atomic(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
