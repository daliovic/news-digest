"""History of recent runs (pipeline/history.py) over v1 and v2 run folders."""

import json
import shutil

import pytest

from news_digest.pipeline.digest import HistoryEntry
from news_digest.pipeline.history import history_step, recent_history
from tests.digest_helpers import FIXTURES

V1 = FIXTURES / "v1" / "archive"


@pytest.fixture
def data_dir(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    for run_id in ("2026-11-22-0800", "2026-11-23-0800"):
        shutil.copytree(V1 / run_id, runs / run_id)
    shutil.copytree(FIXTURES / "runs" / "2026-11-27-0800", runs / "2026-11-27-0800")
    return tmp_path


def write_digest(data_dir, run_id, digest):
    folder = data_dir / "runs" / run_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "digest.json").write_text(json.dumps(digest), encoding="utf-8")


def test_lists_the_stories_of_the_newest_runs_first(data_dir):
    entries = recent_history(data_dir, 5)
    runs = [e.run for e in entries]
    assert runs == sorted(runs, reverse=True)
    v2 = json.loads((FIXTURES / "runs" / "2026-11-27-0800" / "digest.json").read_text(encoding="utf-8"))
    expected_v2 = [
        HistoryEntry("2026-11-27-0800", s["slug"], s["area"], s["status"], s["headline"]) for s in v2["for_you"]
    ]
    assert entries[: len(expected_v2)] == expected_v2
    assert (
        HistoryEntry(
            "2026-11-23-0800",
            "examplia-bank-skimming",
            "security",
            "act",
            "Fictional Bank of Examplia finds card skimmers on 12 machines",
        )
        in entries
    )
    assert {e.run for e in entries} == {"2026-11-27-0800", "2026-11-23-0800", "2026-11-22-0800"}


def test_limit_counts_runs_not_stories(data_dir):
    assert {e.run for e in recent_history(data_dir, 1)} == {"2026-11-27-0800"}
    assert {e.run for e in recent_history(data_dir, 2)} == {"2026-11-27-0800", "2026-11-23-0800"}
    assert recent_history(data_dir, 0) == []


def test_before_leaves_out_that_run_and_later_ones(data_dir):
    assert {e.run for e in recent_history(data_dir, 5, before="2026-11-27-0800")} == {
        "2026-11-23-0800",
        "2026-11-22-0800",
    }


def test_runs_without_a_readable_digest_do_not_count(data_dir):
    (data_dir / "runs" / "2026-11-28-0800").mkdir()  # a run that is still going
    write_digest(data_dir, "2026-11-28-0900", {})
    (data_dir / "runs" / "2026-11-28-0900" / "digest.json").write_text("{broken", encoding="utf-8")
    (data_dir / "runs" / "not-a-run").mkdir()
    (data_dir / "runs" / "not-a-run" / "digest.json").write_text("{}", encoding="utf-8")
    assert {e.run for e in recent_history(data_dir, 1)} == {"2026-11-27-0800"}


def test_section_items_with_a_slug_count_and_bad_slugs_do_not(data_dir):
    write_digest(
        data_dir,
        "2026-11-29-0800",
        {
            "for_you": [
                {"slug": "Bad Slug", "area": "money", "status": "act", "headline": "skipped"},
                {"slug": None, "headline": "no slug"},
                "not an object",
            ],
            "sections": [
                {"id": "money", "items": [{"slug": "dinar-rate", "status": "watch", "headline": "Dinar rate"}]},
                {"id": "forums", "groups": [{"items": [{"slug": "old-forum", "headline": "Old forum item"}]}]},
                {"id": "also", "items": [{"slug": None, "headline": "no slug"}]},
            ],
        },
    )
    assert recent_history(data_dir, 1) == [
        HistoryEntry("2026-11-29-0800", "dinar-rate", "money", "watch", "Dinar rate"),
        HistoryEntry("2026-11-29-0800", "old-forum", "forums", "", "Old forum item"),
    ]


def test_no_runs_folder_gives_no_history(tmp_path):
    assert recent_history(tmp_path, 5) == []


def test_history_step_reads_the_data_folder(data_dir):
    assert history_step(data_dir)(5) == recent_history(data_dir, 5)
