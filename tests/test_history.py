"""The stories shown in recent runs (pipeline/history.py), which a run drops or marks."""

import json
import shutil

import pytest

from news_digest.pipeline.history import shown_stories
from tests.digest_helpers import FIXTURES

V1 = FIXTURES / "v1" / "archive"


@pytest.fixture
def data_dir(tmp_path):
    """Three runs with an older digest (two imported, one classic) and one current run."""
    runs = tmp_path / "runs"
    runs.mkdir()
    for run_id in ("2026-11-22-0800", "2026-11-23-0800"):
        shutil.copytree(V1 / run_id, runs / run_id)
    shutil.copytree(FIXTURES / "runs" / "2026-11-27-0800", runs / "2026-11-27-0800")
    current = runs / "2026-11-28-0800"
    current.mkdir()
    for name in ("raw.json", "articles.json", "digest.json"):
        shutil.copy(FIXTURES / name, current / name)
    return tmp_path


def write_digest(data_dir, run_id, digest):
    folder = data_dir / "runs" / run_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "digest.json").write_text(json.dumps(digest), encoding="utf-8")


def test_lists_the_items_of_current_digests_only(data_dir):
    shown = shown_stories(data_dir, 5)
    assert {s.run_id for s in shown} == {"2026-11-28-0800"}  # older digests are not read
    fixture = json.loads((FIXTURES / "digest.json").read_text(encoding="utf-8"))
    assert [s.headline for s in shown] == [i["headline"] for sec in fixture["sections"] for i in sec["items"]]
    skimming = shown[0]
    assert skimming.titles == ("Fictional Bank of Examplia warns customers about card skimming",)
    # item 2 and the article read from it (a1) have one canonical URL
    assert skimming.urls == {"https://security.example.com/2026/11/examplia-bank-skimming"}


def test_limit_counts_runs_not_stories(data_dir):
    write_digest(data_dir, "2026-11-29-0800", {"version": 3, "sections": [{"id": "money", "items": []}]})
    assert shown_stories(data_dir, 1) == []  # the newest run showed nothing
    assert {s.run_id for s in shown_stories(data_dir, 2)} == {"2026-11-28-0800"}
    assert shown_stories(data_dir, 0) == []


def test_runs_without_a_readable_digest_do_not_count(data_dir):
    (data_dir / "runs" / "2026-11-29-0800").mkdir()  # a run that is still going
    write_digest(data_dir, "2026-11-29-0900", {})
    (data_dir / "runs" / "2026-11-29-0900" / "digest.json").write_text("{broken", encoding="utf-8")
    (data_dir / "runs" / "not-a-run").mkdir()
    (data_dir / "runs" / "not-a-run" / "digest.json").write_text('{"version": 3}', encoding="utf-8")
    assert {s.run_id for s in shown_stories(data_dir, 1)} == {"2026-11-28-0800"}


def test_bad_items_are_skipped(data_dir):
    write_digest(
        data_dir,
        "2026-11-29-0800",
        {"version": 3, "sections": [{"id": "money", "items": ["not an object", {"headline": "No refs", "refs": [5]}]}]},
    )
    [entry] = shown_stories(data_dir, 1)
    assert (entry.headline, entry.urls, entry.titles) == ("No refs", frozenset(), ())


def test_no_runs_folder_gives_no_history(tmp_path):
    assert shown_stories(tmp_path, 5) == []
