"""`news-digest compare-runs` (compare.py), the canonical URLs it matches stories with (pipeline/urls.py), and the
rank prompt byte for byte. FakeText only: no model call."""

import dataclasses
import datetime as dt
import json
import shutil
import threading

import pytest

from news_digest.compare import compare_runs
from news_digest.pipeline.digest import run_digest
from news_digest.pipeline.urls import canonical_url
from news_digest.store import db as store_db
from news_digest.textgen.base import Usage
from news_digest.textgen.fake import FakeText
from tests.digest_helpers import FIXTURE_RANK_ANSWER, FIXTURES, RUN_ID, example_config, fixture_steps

NOW = dt.datetime(2026, 11, 28, 7, 3, 12, tzinfo=dt.UTC)


@pytest.fixture
def cfg(tmp_path):
    base = example_config(tmp_path / "data")
    cfg = dataclasses.replace(base, digest=dataclasses.replace(base.digest, read_top=2, extract_facts=False))
    cfg.data_dir.mkdir()
    (cfg.data_dir / "profile.md").write_text("I am a developer in Sampleton.\n", encoding="utf-8")
    shutil.copy(FIXTURES / "sources.json", cfg.data_dir / "sources.json")
    return cfg


@pytest.fixture
def db(cfg):
    conn = store_db.connect(cfg.data_dir / "app.db")
    yield conn
    conn.close()


def do_run(cfg, db, fake, run_id=RUN_ID, now=NOW):
    return run_digest(cfg, run_id, fixture_steps(), db, [].append, threading.Event(), adapter=fake, now=lambda: now)


def test_canonical_url_drops_tracking_fragment_port_and_sorts_the_query():
    a = canonical_url("HTTPS://Example.COM:443/news/item/?b=2&utm_source=rss&a=1&fbclid=x&mc_cid=9#top")
    assert a == "https://example.com/news/item?a=1&b=2"
    assert canonical_url("http://example.com:8080/x") == "http://example.com:8080/x"
    assert canonical_url("https://user:pw@example.com/x") == "https://example.com/x"


def test_compare_runs_prints_stages_counts_overlap_and_the_radio_script(cfg, db):
    do_run(cfg, db, FakeText({"rank": [FIXTURE_RANK_ANSWER]}))
    other = {"keep": [dict(FIXTURE_RANK_ANSWER["keep"][0], headline="Another headline")]}  # the same article
    later = "2026-11-28-0900"
    do_run(cfg, db, FakeText({"rank": [other]}, usage=Usage(3000, 300, 0.01)), run_id=later)
    script = {
        "language": "en",
        "sections": [],
        "usage": {"input_tokens": 9000, "output_tokens": 2000, "cost_usd": 0.03},
        "model": "better/model",
    }
    (cfg.data_dir / "runs" / later / "radio").mkdir()
    (cfg.data_dir / "runs" / later / "radio" / "script.json").write_text(json.dumps(script))
    text = compare_runs(cfg.data_dir, RUN_ID, later)
    assert text.splitlines()[0].split() == [RUN_ID, later]
    lines = {line.split("  ")[0]: line.split() for line in text.splitlines() if line.strip()}
    assert lines["rank in"][-2:] == ["1,000", "3,000"]
    assert lines["digest job cost"][-2:] == ["$0.0010", "$0.0100"]  # FakeText default usage, then 0.01
    assert lines["radio_script in"][-2:] == ["-", "9,000"] and lines["radio script model"][-2:] == ["-", "better/model"]
    assert lines["with radio in"][-2:] == ["1,000", "12,000"] and lines["with radio cost"][-1] == "$0.0400"
    assert lines["top stories"][-2:] == ["2", "1"]  # read_top = 2
    assert f"Top stories in both runs: 1 of 2 ({RUN_ID}) and 1 ({later})" in text
    assert text.count(f"only {RUN_ID}:") == 1
    assert "Section items in both runs (same link): 1 of 6" in text


def test_compare_refuses_an_older_digest(cfg, db):
    from news_digest.compare import CompareError

    do_run(cfg, db, FakeText({"rank": [FIXTURE_RANK_ANSWER]}))
    shutil.copytree(FIXTURES / "runs" / "2026-11-27-0800", cfg.data_dir / "runs" / "2026-11-27-0800")
    with pytest.raises(CompareError, match="older version"):
        compare_runs(cfg.data_dir, "2026-11-27-0800", RUN_ID)


def test_compare_runs_cli_errors(cfg, capsys, tmp_path):
    from news_digest.cli import main

    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{cfg.data_dir}"\ntimezone = "Africa/Tunis"\n', encoding="utf-8")
    assert main(["--config", str(config), "compare-runs", RUN_ID, "2026-11-28-0900"]) == 1
    assert "no readable digest.json" in capsys.readouterr().err
    assert main(["--config", str(config), "compare-runs", "../x", RUN_ID]) == 1


def test_rank_prompt_and_input_match_the_golden_file():
    """The rank prompt and input of the fixture run, byte for byte (tests/fixtures/textgen/rank_prompt.golden.txt).
    A prompt change shows in the diff of that file."""
    from news_digest.pipeline.cluster import cluster_items
    from news_digest.pipeline.context import FeedbackSummary
    from news_digest.pipeline.digest import rank_inputs
    from news_digest.textgen.tasks import RANK

    cfg = example_config()
    raw = json.loads((FIXTURES / "raw.json").read_text(encoding="utf-8"))
    lines = [c.line() for c in cluster_items(raw["items"], [a.id for a in cfg.digest.areas])]
    feedback = FeedbackSummary(muted_topics=("celebrity",), more_like=("Router patch",), less_like=())
    inputs = rank_inputs(cfg, "I am a developer in Sampleton.\n", feedback, lines)
    out = f"===== rank system\n{RANK.system(inputs)}\n===== rank user\n{RANK.user(inputs)}\n"
    golden = FIXTURES / "textgen" / "rank_prompt.golden.txt"
    assert out == golden.read_text(encoding="utf-8")


def test_long_model_ids_never_touch():
    from news_digest.compare import _table

    lines = _table([("", "run a", "run b"), ("model", "google/gemini-3.8-flash", "google/gemini-3.5-flash-lite")])
    assert lines[1].split() == ["model", "google/gemini-3.8-flash", "google/gemini-3.5-flash-lite"]
    assert len({len(line) for line in lines}) == 1  # the columns line up
