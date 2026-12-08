"""The radio script of a v2 run ([digest] flow = "v2"): the plan from the area stories and the articles read for the
top stories, the v2 prompt, and the usage kept in script.json for compare-runs. FakeText, FakeTTS and a stub of the
mix: no network, no ffmpeg."""

import dataclasses
import json
import shutil
import threading

import pytest

from news_digest.radio import mix
from news_digest.radio.episode import estimate, plan_for_run, run_radio
from news_digest.radio.script import ARTICLE_PLAN_CHARS, RADIO_ARTICLE_CHARS, build_plan_v2
from news_digest.store import db
from news_digest.textgen.base import Usage
from news_digest.textgen.fake import FakeText
from news_digest.textgen.tasks import RADIO_SCRIPT
from tests.radio_helpers import FIXTURES, TtsFactory, radio_config
from tests.test_radio_episode import stub_mix

RUN = "2026-11-28-1000"
LONG = "Card skimmers were found on twelve cash machines of the bank. " * 60  # over RADIO_ARTICLE_CHARS


def v2_digest() -> dict:
    return {
        "version": 2,
        "flow": "v2",
        "run_id": RUN,
        "sections": [
            {
                "id": "money",
                "items": [
                    {
                        "cluster": "c2",
                        "ref": "2",
                        "refs": ["2"],
                        "sources": ["Example Security Wire"],
                        "headline": "Bank warns about skimmers",
                        "note": "Check your card statements.",
                        "score": 5,
                    },
                ],
            },
            {
                "id": "security",
                "items": [
                    {
                        "cluster": "c3",
                        "ref": "3",
                        "refs": ["3"],
                        "sources": ["Example Security Wire", "Hacker News"],
                        "headline": "Router patch fixes a login flaw",
                        "note": "Update the router.",
                        "score": 4,
                    },
                    {
                        "cluster": "c1",
                        "ref": "1",
                        "refs": ["1"],
                        "sources": ["Example Security Wire"],
                        "headline": "Payment app adds two-step login",
                        "note": "Turn it on.",
                        "score": 3,
                    },
                ],
            },
        ],
        "top": ["c2", "c3"],
    }


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(mix, "mix", stub_mix)
    monkeypatch.setattr(mix, "ffmpeg_path", lambda: "ffmpeg")
    cfg = radio_config(tmp_path)
    folder = cfg.data_dir / "runs" / RUN
    folder.mkdir()
    shutil.copy(FIXTURES / "raw.json", folder / "raw.json")
    articles = {
        "articles": [
            {"ref": "a1", "source_ref": "2", "status": "ok", "url": "https://x.example/a", "text": LONG},
            {"ref": "a2", "source_ref": "3", "status": "failed", "url": "https://x.example/b"},
        ]
    }
    (folder / "articles.json").write_text(json.dumps(articles), encoding="utf-8")
    (folder / "digest.json").write_text(json.dumps(v2_digest()), encoding="utf-8")
    return cfg


def test_v2_plan_has_area_stories_with_the_articles_of_the_top_stories(cfg):
    plan = plan_for_run(cfg, RUN, v2_digest())
    assert [p.id for p in plan] == ["intro", "money", "security", "outro"]  # no world, no overview
    assert plan[0].entries == ()
    [skimmers] = plan[1].entries
    assert skimmers["type"] == "story" and skimmers["sources"] == ["Example Security Wire"]
    assert skimmers["article"] == LONG[:RADIO_ARTICLE_CHARS] and skimmers["note"] == "Check your card statements."
    router, app = plan[2].entries
    # a top story whose article was not read has no article text; a story outside `top` is an item
    assert router["type"] == "story" and "article" not in router
    assert router["sources"] == ["Example Security Wire", "Hacker News"]
    assert app == {
        "type": "item",
        "headline": "Payment app adds two-step login",
        "note": "Turn it on.",
        "sources": ["Example Security Wire"],
    }
    # the article counts as a fixed amount in the size, not its length
    assert plan[1].size == len("Bank warns about skimmers") + len("Check your card statements.") + ARTICLE_PLAN_CHARS


def test_v2_plan_merges_to_fit_like_classic(cfg):
    plan = build_plan_v2(v2_digest(), cfg.digest.areas, 3, {})
    assert [p.id for p in plan] == ["intro", "money+security", "outro"]


def test_v2_prompt_and_input(cfg):
    import datetime as dt

    plan = plan_for_run(cfg, RUN, v2_digest())
    inputs = {"flow": "v2", "plan": plan, "radio": cfg.radio, "run_date": dt.date(2026, 11, 28), "profile": ""}
    system, user = RADIO_SCRIPT.system(inputs), RADIO_SCRIPT.user(inputs)
    assert "the `article` text: take the facts of the story from it" in system and "There is no `overview`" in system
    assert "a `summary`, the `impact`" not in system
    assert "Card skimmers were found on twelve cash machines" in user and '"sources":["Example Security Wire"]' in user
    classic = RADIO_SCRIPT.system({**inputs, "flow": "classic"})
    assert "a `summary`, the `impact` on the listener" in classic


def test_v2_radio_job_writes_the_script_with_its_usage(cfg):
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    conn.execute("INSERT INTO runs (id, created_at, status) VALUES (?, '2026-11-28T10:03:00+01:00', 'ok')", (RUN,))
    ids = [p.id for p in plan_for_run(cfg, RUN, v2_digest())]
    answer = {"sections": [{"id": i, "lines": [{"speaker": "A", "text": f"Section {i}."}]} for i in ids]}
    fake = FakeText({"radio_script": [answer]}, usage=Usage(9000, 2000, 0.03), answered_models={"radio_script": "m2"})
    factory = TtsFactory()
    est = estimate(cfg, RUN, factory(cfg, conn))
    assert est.script == "write" and est.sections == len(ids)
    run_radio(cfg, RUN, conn, [].append, threading.Event(), provider=factory(cfg, conn), adapter=fake)
    user = fake.calls("radio_script")[0].user
    assert "Card skimmers were found" in user
    script = json.loads((cfg.data_dir / "runs" / RUN / "radio" / "script.json").read_text())
    assert [s["id"] for s in script["sections"]] == ids
    assert script["usage"] == {"input_tokens": 9000, "output_tokens": 2000, "cost_usd": pytest.approx(0.03)}
    assert script["model"] == "m2"


def test_classic_runs_keep_the_classic_plan(cfg):
    classic = dataclasses.replace(cfg)
    digest = json.loads((FIXTURES / "digest.v2.json").read_text())
    plan = plan_for_run(classic, "2026-11-28-0800", digest)
    assert "world" in [p.id for p in plan] and plan[0].entries  # the overview goes to intro
