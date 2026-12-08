"""Shared helpers for the text generation and digest pipeline tests."""

import dataclasses
import datetime as dt
import json
import shutil
import threading
import tomllib
from pathlib import Path

from news_digest.config import parse_config
from news_digest.pipeline.digest import DigestSteps, FeedbackSummary, run_digest
from news_digest.store import db as store_db
from news_digest.textgen.fake import FakeText

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
RUN_ID = "2026-11-28-0800"
EARLIER_RUN = "2026-11-27-0800"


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


# The rank answer behind `fixtures/digest.json`: what a model could answer for the clusters of `fixtures/raw.json`
# (c1 to c13, one per item). `tests/test_fixtures.py` checks that a run with it writes exactly that file.
FIXTURE_RANK_ANSWER = {
    "keep": [
        {
            "id": "c2",
            "same_as": [],
            "new": "",
            "headline": "Examplia bank finds card skimmers on cash machines in Sampleton",
            "score": 5,
            "area": "money",
            "note": "Check your card statements if you used a Sampleton cash machine since 20 November.",
        },
        {
            "id": "c3",
            "same_as": [],
            "new": "",
            "headline": "Router firmware patch fixes a remote login flaw",
            "score": 4,
            "area": "security",
            "note": "Update the firmware of your router this week.",
        },
        {
            "id": "c1",
            "same_as": [],
            "new": "",
            "headline": "Payment app turns on two-step login for every user",
            "score": 3,
            "area": "security",
            "note": "Expect a code by text message the next time you log in.",
        },
        {
            "id": "c12",
            "same_as": [],
            "new": "",
            "headline": "NAS vendor ends updates for older models",
            "score": 4,
            "area": "work",
            "note": "Plan a replacement if your home server is one of the older models.",
        },
        {
            "id": "c4",
            "same_as": [],
            "new": "",
            "headline": "Sample Runtime 9.1 starts twice as fast and drops two flags",
            "score": 3,
            "area": "work",
            "note": "Remove the old flags from your scripts before you upgrade.",
        },
        {
            "id": "c10",
            "same_as": [],
            "new": "",
            "headline": "Sampleton plans three new bus lines",
            "score": 3,
            "area": "life",
            "note": "New routes may shorten your trips across the city.",
        },
    ]
}


def extract_answer(request) -> dict:
    """An `extract` answer for every page of the request: the same story, and its first words as one fact."""
    pages = [json.loads(line) for line in request.user.split("\n") if line.startswith('{"type":"page"')]
    return {"pages": [{"id": p["id"], "same_story": True, "facts": [p["text"][:80]]} for p in pages]}


def fixture_steps(source: Path = FIXTURES, calls: list | None = None) -> DigestSteps:
    """Steps that copy the fixture files into the run folder instead of fetching anything."""
    log = calls if calls is not None else []

    def fetch(run_dir, window_hours, cancel):
        log.append(("fetch", window_hours))
        shutil.copy(source / "raw.json", run_dir / "raw.json")
        return ["a fetch warning"]

    def read_articles(run_dir, refs, cancel):
        log.append(("read", list(refs)))
        shutil.copy(source / "articles.json", run_dir / "articles.json")
        return []

    return DigestSteps(
        fetch=fetch,
        read_articles=read_articles,
        feedback=lambda: FeedbackSummary(muted_topics=("celebrity",), more_like=("Router patch",), less_like=()),
    )


FIXTURE_NOW = dt.datetime(2026, 11, 28, 7, 3, 12, tzinfo=dt.UTC)


def run_fixture_digest(data_dir: Path, run_id: str = RUN_ID) -> dict:
    """The digest a run over the fixture files writes with FIXTURE_RANK_ANSWER and `extract_answer` (FakeText, its
    default usage)."""
    cfg = example_config(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURES / "v1" / "profile.md", data_dir / "profile.md")
    conn = store_db.connect(data_dir / "app.db")
    try:
        fake = FakeText({"rank": [FIXTURE_RANK_ANSWER], "extract": [extract_answer]})
        events: list = []
        outcome = run_digest(
            cfg, run_id, fixture_steps(), conn, events.append, threading.Event(), adapter=fake, now=lambda: FIXTURE_NOW
        )
    finally:
        conn.close()
    return outcome.digest
