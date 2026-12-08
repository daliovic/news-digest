"""Build raw.json from fetched items (task T1.1, spec 4.1).

- Feed items get refs "1", "2", ... in source order; Reddit posts get "r1", "r2", ... after them.
- The same story (same URL without tracking parameters) is kept once, with `also_in` naming the other sources.
  Reddit posts are deduped among themselves only, so a post keeps its own thread and comments.
- Muted sources (prefs `muted_sources`, matched on the source name or the Google News outlet) are skipped.
- `fetch_into` is the fetch step of a run (architecture 3.4). It writes into a run folder made by the caller
  and never makes run folders or run ids.
"""

import json
import math
import os
import sqlite3
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from news_digest.config import Config, RedditConfig
from news_digest.pipeline import reddit
from news_digest.pipeline.fetch import (
    FEED_TYPES,
    Source,
    Sources,
    Transport,
    fetch_feeds,
    iso_minutes,
    load_sources,
    normalize_url,
    urllib_transport,
)
from news_digest.store.prefs import muted_sources

RAW_VERSION = 2
BYTES_PER_TOKEN = 4  # a rough estimate: about 4 characters of English per token, 2 of Arabic (2 bytes each)
SOURCES_FILE = "sources.json"


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text.encode("utf-8")) / BYTES_PER_TOKEN)


def input_budget(max_input_tokens: int, *other_inputs: str) -> int:
    """The tokens left for one input of a task: `max_input_tokens` minus the estimated size of every other input
    sent with it (prompt, profile, feedback summary, schema)."""
    return max(0, max_input_tokens - sum(estimate_tokens(t) for t in other_inputs))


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
    fetch_options: Mapping | None = None,
    cancel: threading.Event | None = None,
) -> dict:
    """Fetch every source and return the raw.json document. `fetch_options` go to
    `fetch_feeds` (`pacing`, and `sleep` and `clock` in tests), `reddit_options` to `reddit.fetch_reddit`."""
    now = now.astimezone(UTC)
    since = now - timedelta(hours=window_hours)
    active = [s for s in sources.sources if s.name.lower() not in muted]
    feeds = [s for s in active if s.type in FEED_TYPES]
    subs = [s for s in active if s.type == "reddit"]

    feed_results = fetch_feeds(feeds, since, now, transport, cancel, **(fetch_options or {}))
    reddit_result = reddit.fetch_reddit(subs, since, reddit_cfg, transport, cancel=cancel, **(reddit_options or {}))

    counts: dict[str, int] = {}
    feed_items = _merge([(s, items) for s, items, _ in feed_results], muted, counts)
    reddit_items = _merge([(s, items) for s, items, _ in reddit_result.results], muted, counts)
    errors = [error for _, _, error in [*feed_results, *reddit_result.results] if error]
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
        "source_types": {s.name: s.type for s in active},
        "not_read": list(reddit_result.not_read),
        "errors": errors,
        "warnings": list(reddit_result.warnings),
        "items": items,
    }


# --- errors per source -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FeedError:
    """One entry of raw["errors"]: the source it belongs to ("" when no source of the run matches) and the
    error text without the source name."""

    source: str
    message: str


def source_errors(raw: Mapping) -> list[FeedError]:
    """The entries of raw["errors"] with their source. Every error starts with "<source name>: " (feed errors,
    paced hosts that asked to wait, and subreddit errors are all built that way), so the source is the longest
    name among the run's sources (`counts` keys) that the error starts with. An error that starts with none
    keeps its whole text and the source "". Works on any raw.json (older and imported ones too)."""
    errors = raw.get("errors")
    counts = raw.get("counts")
    names = sorted((n for n in counts if isinstance(n, str)), key=len, reverse=True) if isinstance(counts, dict) else []
    out = []
    for error in errors if isinstance(errors, list) else []:
        if not isinstance(error, str):
            continue
        name = next((n for n in names if error.startswith(f"{n}: ")), "")
        out.append(FeedError(name, error[len(name) + 2 :] if name else error))
    return out


def source_outcomes(raw: Mapping) -> dict[str, str | None]:
    """Each source the run read (`counts` keys, without the subreddits in `not_read`): its error text, or None
    when it gave no error. A source with several errors keeps the last one."""
    counts = raw.get("counts")
    not_read = set(raw.get("not_read") or [])
    out: dict[str, str | None] = {
        n: None for n in (counts if isinstance(counts, dict) else {}) if isinstance(n, str) and n not in not_read
    }
    for e in source_errors(raw):
        if e.source in out:
            out[e.source] = e.message
    return out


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
    # `is not False` first: 0 == False, and a score or comment count of 0 must stay.
    out.update((k, v) for k, v in item.items() if k != "ref" and v is not False and v not in (None, "", []))
    if out.get("outlet") == out["source"]:
        del out["outlet"]
    return out


# --- write -------------------------------------------------------------------------------------------------


def write_raw(run_dir: Path, raw: dict) -> None:
    write_atomic(run_dir / "raw.json", json.dumps(raw, ensure_ascii=False, indent=2) + "\n")


def fetch_into(
    cfg: Config,
    conn: sqlite3.Connection,
    run_dir: Path,
    window_hours: int,
    cancel: threading.Event,
    *,
    transport: Transport = urllib_transport,
    now: datetime | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """The fetch step: read sources.json and the muted sources, fetch, write raw.json into `run_dir` (which must
    exist), and return raw["warnings"] (feed errors stay in raw["errors"]).

    A cancel skips the feeds not started yet and stops Reddit (waits end at once); the files are still
    written, and the pipeline stops at its next stage.
    """
    sources = load_sources(cfg.data_dir / SOURCES_FILE)
    raw = collect(
        sources,
        now=now or datetime.now(UTC),
        window_hours=window_hours,
        timezone=cfg.timezone,
        muted=muted_sources(conn),
        reddit_cfg=cfg.reddit,
        transport=transport,
        reddit_options={"environ": environ, "sleep": cancel.wait},
        fetch_options={"pacing": cfg.fetch},
        cancel=cancel,
    )
    write_raw(run_dir, raw)
    return list(raw["warnings"])


def write_atomic(path: Path, text: str) -> None:
    """Write a text file through a temp file in the same folder, so readers never see half a file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
