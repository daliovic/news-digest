"""`news-digest compare-runs` (compare.py), the canonical URLs it matches stories with (pipeline/urls.py), and the
shortlist and digest prompts byte for byte. FakeText only: no model call."""

import datetime as dt
import shutil
import threading

import pytest

from news_digest.compare import compare_runs
from news_digest.pipeline.digest import run_digest
from news_digest.pipeline.urls import canonical_url
from news_digest.store import db as store_db
from news_digest.textgen.base import Usage
from news_digest.textgen.fake import FakeText
from news_digest.textgen.tasks import DIGEST
from tests.digest_helpers import (
    FIXTURES,
    RUN_ID,
    example_config,
    fixture_history,
    fixture_steps,
    load,
    model_digest,
    model_shortlist,
)

NOW = dt.datetime(2026, 11, 28, 7, 3, 12, tzinfo=dt.UTC)


@pytest.fixture
def cfg(tmp_path):
    cfg = example_config(tmp_path / "data")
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


def test_compare_runs_prints_stages_counts_and_overlap(cfg, db):
    do_run(cfg, db, FakeText({"shortlist": [model_shortlist()], "digest": [model_digest()]}))
    other = model_digest()
    other["for_you"] = other["for_you"][:1]
    other["for_you"][0]["slug"] = "renamed-slug"  # still the same article, so it matches by URL
    later = "2026-11-28-0900"
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [other]}, usage=Usage(1000, 200, 0.01))
    do_run(cfg, db, fake, run_id=later, now=NOW + dt.timedelta(hours=1))
    text = compare_runs(cfg.data_dir, RUN_ID, later)
    assert text.splitlines()[0].split() == [RUN_ID, "(classic)", later, "(classic)"]
    lines = {line.split("  ")[0]: line.split() for line in text.splitlines() if line.strip()}
    assert lines["shortlist in"][-2:] == ["1,000", "1,000"]
    assert lines["digest job cost"][-2:] == ["$0.0020", "$0.0200"]  # FakeText default usage, then 0.01 per call
    stories = len(model_digest()["for_you"])
    assert lines["top stories"][-2:] == [str(stories), "1"]
    assert "rank in" not in lines and "with radio in" not in lines
    assert f"Top stories in both runs: 1 of {stories} ({RUN_ID}) and 1 ({later})" in text
    assert text.count(f"only {RUN_ID}:") == stories - 1


def test_compare_a_classic_run_with_a_v2_run_and_its_radio_script(cfg, db):
    import dataclasses
    import json

    do_run(cfg, db, FakeText({"shortlist": [model_shortlist()], "digest": [model_digest()]}))
    v2_cfg = dataclasses.replace(cfg, digest=dataclasses.replace(cfg.digest, flow="v2", read_top=2))
    answer = {
        "keep": [
            {
                "id": "c2",
                "same_as": [],
                "headline": "Headline.",
                "score": 5,
                "area": "money",
                "note": "Check your card statements.",
            },
            {"id": "c4", "same_as": [], "headline": "Headline.", "score": 4, "area": "work", "note": "Faster startup."},
        ]
    }
    later = "2026-11-28-0900"
    do_run(v2_cfg, db, FakeText({"rank": [answer]}, usage=Usage(3000, 300, 0.002)), run_id=later)
    script = {
        "language": "en",
        "sections": [],
        "usage": {"input_tokens": 9000, "output_tokens": 2000, "cost_usd": 0.03},
        "model": "better/model",
    }
    (cfg.data_dir / "runs" / later / "radio").mkdir()
    (cfg.data_dir / "runs" / later / "radio" / "script.json").write_text(json.dumps(script))
    text = compare_runs(cfg.data_dir, RUN_ID, later)
    lines = {line.split("  ")[0]: line.split() for line in text.splitlines() if line.strip()}
    assert text.splitlines()[0].split() == [RUN_ID, "(classic)", later, "(v2)"]
    assert lines["shortlist in"][-2:] == ["1,000", "-"] and lines["rank in"][-2:] == ["-", "3,000"]
    assert lines["radio_script in"][-2:] == ["-", "9,000"] and lines["radio script model"][-2:] == ["-", "better/model"]
    assert lines["digest job in"][-2:] == ["2,000", "3,000"]
    assert lines["with radio in"][-2:] == ["2,000", "12,000"] and lines["with radio cost"][-1] == "$0.0320"
    # the fixture "For you" stories link the skimming and runtime items: both are v2 top stories too
    assert lines["top stories"][-2:] == [str(len(model_digest()["for_you"])), "2"]
    assert "Top stories in both runs: 2 of" in text
    assert "Section items in both runs (same link):" in text


def test_compare_runs_cli_errors(cfg, capsys, tmp_path):
    from news_digest.cli import main

    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{cfg.data_dir}"\ntimezone = "Africa/Tunis"\n', encoding="utf-8")
    assert main(["--config", str(config), "compare-runs", RUN_ID, "2026-11-28-0900"]) == 1
    assert "no readable digest.json" in capsys.readouterr().err
    assert main(["--config", str(config), "compare-runs", "../x", RUN_ID]) == 1


def test_digest_prompts_and_inputs_match_the_golden_file():
    """The shortlist and digest prompts and inputs of a run, byte for byte
    (tests/fixtures/textgen/single_prompts.golden.txt)."""
    from news_digest.pipeline.context import FeedbackSummary
    from news_digest.pipeline.digest import task_inputs
    from news_digest.textgen.tasks import SHORTLIST

    cfg = example_config()
    brief = (FIXTURES / "brief.txt").read_text(encoding="utf-8")
    feedback = FeedbackSummary(muted_topics=("celebrity",), more_like=("Router patch",), less_like=())
    inputs = task_inputs(cfg, "I am a developer in Sampleton.\n", brief, fixture_history(), feedback)
    inputs["shortlist"] = model_shortlist()["for_you"]
    keys = ("ref", "source_ref", "status", "text")
    inputs["articles"] = [{k: a.get(k, "") for k in keys} for a in load(FIXTURES / "articles.json")["articles"]]
    out = ""
    for name, task in (("shortlist", SHORTLIST), ("digest", DIGEST)):
        out += f"===== {name} system\n{task.system(inputs)}\n===== {name} user\n{task.user(inputs)}\n"
    golden = (FIXTURES / "textgen" / "single_prompts.golden.txt").read_text(encoding="utf-8")
    assert out == golden


def test_long_model_ids_never_touch():
    from news_digest.compare import _table

    lines = _table(
        [("", "run a (classic)", "run b (v2)"), ("model", "google/gemini-3.8-flash", "google/gemini-3.5-flash-lite")]
    )
    assert lines[1].split() == ["model", "google/gemini-3.8-flash", "google/gemini-3.5-flash-lite"]
    assert len({len(line) for line in lines}) == 1  # the columns line up
