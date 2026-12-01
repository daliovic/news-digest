"""Shared helpers for the text generation and digest pipeline tests."""

import copy
import dataclasses
import json
import shutil
import tomllib
from pathlib import Path

from news_digest.config import parse_config
from news_digest.pipeline.digest import DigestSteps, FeedbackSummary, HistoryEntry
from news_digest.pipeline.validate import load_context

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
RUN_ID = "2026-11-28-0800"
EARLIER_RUN = "2026-11-27-0800"
CONTENT_KEYS = ("overview", "for_you", "sections")


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


# What the fixtures need on top of examples/config.example.toml: their runs are dated in Africa/Tunis, and a run
# needs a [text] model (the example has none). The task overrides of the example inherit this [text].
FIXTURE_TIMEZONE = "Africa/Tunis"
FIXTURE_TEXT = {"method": "claude_cli", "model": "haiku", "models": ["haiku", "sonnet", "opus"]}


def example_config(data_dir: Path | None = None):
    """The example config with the fixtures' time zone and a claude_cli [text] (FIXTURE_TEXT)."""
    path = ROOT / "examples" / "config.example.toml"
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    data["timezone"] = FIXTURE_TIMEZONE
    data["text"] = {**FIXTURE_TEXT, "tasks": data["text"].get("tasks", {})}
    cfg = parse_config(data, path)
    return dataclasses.replace(cfg, data_dir=data_dir) if data_dir is not None else cfg


def fixture_history() -> list[HistoryEntry]:
    earlier = load(FIXTURES / "runs" / EARLIER_RUN / "digest.json")
    return [HistoryEntry(EARLIER_RUN, s["slug"], s["area"], s["status"], s["headline"]) for s in earlier["for_you"]]


def fixture_context(run_dir: Path = FIXTURES, run_id: str = RUN_ID):
    cfg = example_config()
    pairs = [(h.run, h.slug) for h in fixture_history()]
    return load_context(run_dir, run_id, [a.id for a in cfg.digest.areas], cfg.digest.for_you_max, pairs)


def model_digest() -> dict:
    """The content part of the v2 fixture, in the shape the model writes (every field present, nulls)."""
    d = load(FIXTURES / "digest.v2.json")
    out = {k: copy.deepcopy(d[k]) for k in CONTENT_KEYS}
    for story in out["for_you"]:
        for link in story["links"]:
            link.setdefault("thread", False)
    for section in out["sections"]:
        for item in section["items"]:
            for key in ("status", "note", "slug"):
                item.setdefault(key, None)
    return out


def model_shortlist() -> dict:
    return {
        "for_you": [
            {"ref": "2", "reason": "A bank card risk for the reader."},
            {"ref": "4", "reason": "Runtime upgrade removes flags the reader uses."},
            {"ref": "6", "reason": "A small editor with strong interest."},
        ]
    }


def fixture_steps(source: Path = FIXTURES, calls: list | None = None) -> DigestSteps:
    """Steps that copy the fixture files into the run folder instead of fetching anything."""
    log = calls if calls is not None else []

    def fetch(run_dir, window_hours, cancel):
        log.append(("fetch", window_hours))
        for name in ("raw.json", "brief.txt"):
            shutil.copy(source / name, run_dir / name)
        return ["trimmed 0 lines"]

    def read_articles(run_dir, refs, cancel):
        log.append(("read", list(refs)))
        shutil.copy(source / "articles.json", run_dir / "articles.json")
        return []

    return DigestSteps(
        fetch=fetch,
        read_articles=read_articles,
        history=lambda limit: fixture_history()[:limit] if limit else [],
        feedback=lambda: FeedbackSummary(muted_topics=("celebrity",), more_like=("Router patch",), less_like=()),
    )
