"""A full digest run with FakeText on the fixtures (pipeline/digest.py, architecture 3.4)."""

import dataclasses
import datetime as dt
import json
import threading

import pytest

from news_digest.config import TextPrices
from news_digest.jobs import event_text, stage_states
from news_digest.pipeline.digest import DigestSteps, run_digest, source_stats
from news_digest.pipeline.history import shown_stories
from news_digest.pipeline.validate import has_web_address
from news_digest.store import db as store_db
from news_digest.store.runs import new_run_id, run_dir
from news_digest.textgen.base import Cancelled, InvalidOutput, Usage, old_prices_warning
from news_digest.textgen.fake import FakeText
from tests.digest_helpers import (
    FIXTURE_NOW,
    FIXTURE_RANK_ANSWER,
    FIXTURES,
    RUN_ID,
    example_config,
    fixture_steps,
    load,
    run_fixture_digest,
)

NOW = FIXTURE_NOW
ANSWER = FIXTURE_RANK_ANSWER


@pytest.fixture
def cfg(tmp_path):
    base = example_config(tmp_path / "data")
    # The extract step has its own tests (test_web_search_run.py): these runs are about rank.
    cfg = dataclasses.replace(base, digest=dataclasses.replace(base.digest, read_top=3, extract_facts=False))
    cfg.data_dir.mkdir()
    (cfg.data_dir / "profile.md").write_text("I am a developer in Sampleton.\n", encoding="utf-8")
    return cfg


@pytest.fixture
def db(cfg):
    conn = store_db.connect(cfg.data_dir / "app.db")
    yield conn
    conn.close()


def do_run(cfg, db, fake, steps=None, events=None, cancel=None, run_id=RUN_ID, calls=None, **kw):
    log = events if events is not None else []
    return run_digest(
        cfg,
        run_id,
        steps or fixture_steps(calls=calls),
        db,
        log.append,
        cancel or threading.Event(),
        adapter=fake,
        now=lambda: NOW,
        **kw,
    )


def run_row(db):
    return dict(db.execute("SELECT * FROM runs WHERE id = ?", (RUN_ID,)).fetchone())


def test_fixture_digest_is_what_a_run_writes(tmp_path):
    assert run_fixture_digest(tmp_path / "data") == load(FIXTURES / "digest.json")


def test_run_writes_sections_reads_the_top_stories_and_records_the_rank_cost(cfg, db):
    calls, events = [], []
    fake = FakeText({"rank": [ANSWER]}, usage=Usage(3000, 300, 0.002))
    outcome = do_run(cfg, db, fake, calls=calls, events=events)
    d = outcome.digest
    saved = json.loads((outcome.run_dir / "digest.json").read_text())
    assert saved == d and d["version"] == 3 and "flow" not in d
    assert [s["id"] for s in d["sections"]] == ["money", "security", "work", "life"]
    assert [i["cluster"] for i in d["sections"][2]["items"]] == ["c12", "c4"]
    assert d["top"] == ["c2", "c3", "c12"]  # read_top = 3
    assert calls == [("fetch", 24), ("read", ["2", "3", "r2"])]
    assert d["stats"]["stories"] == 13 and d["stats"]["shown_before"] == 0 and d["stats"]["ranked"] == 6
    assert d["stats"]["articles_read"] == 2  # the fixture articles.json
    one = {"input_tokens": 3000, "output_tokens": 300, "cost_usd": pytest.approx(0.002)}
    assert d["usage_by_stage"] == {"rank": one} and d["usage"] == one
    assert d["method"] == {"kind": "claude_cli", "model": "haiku"}
    assert [r.task for r in fake.requests] == ["rank"]  # one model call

    stages = [e["stage"] for e in events if e["type"] == "stage"]
    assert stages == ["fetch", "context", "cluster", "rank", "validate", "read", "save"]
    detail = next(e["detail"] for e in events if e["type"] == "detail" and "stories" in e.get("detail", ""))
    assert detail == (
        "13 items in 13 stories; 0 with a link or a title shown in the last 5 runs left out; 0 with a title close to "
        "an earlier story marked shown; 13 sent to rank"
    )
    done = events[-1]
    assert done["type"] == "done" and "flow" not in done and done["stages"] == {"rank": one}
    assert event_text(done) == "Digest saved: 3000 tokens in, 300 out, $0.00; rank 3000 in, 300 out, $0.002"
    states = stage_states("digest", "ok", events)
    assert [s[0] for s in states] == ["fetch", "context", "cluster", "rank", "read", "save"]
    assert (run_row(db)["status"], run_row(db)["input_tokens"]) == ("ok", 3000)


def test_model_sees_profile_and_feedback(cfg, db):
    fake = FakeText({"rank": [ANSWER]})
    do_run(cfg, db, fake)
    request = fake.calls("rank")[0]
    assert "I am a developer in Sampleton." in request.user
    assert '"kind":"muted_topics","text":"celebrity"' in request.user
    assert "- `life`: Daily life" in request.system


def test_run_drops_stories_shown_in_earlier_runs(cfg, db):
    first = do_run(cfg, db, FakeText({"rank": [ANSWER]}))
    assert first.digest["sections"]
    later = "2026-11-28-0900"
    fake = FakeText({"rank": [{"keep": []}]})
    steps = dataclasses.replace(fixture_steps(), shown=lambda limit: shown_stories(cfg.data_dir, limit))
    second = do_run(cfg, db, fake, steps=steps, run_id=later)
    # the same fetch again: the 6 stories shown by the first run (same links) are not sent to rank
    assert second.digest["stats"]["shown_before"] == 6
    sent = [
        json.loads(r)["id"]
        for r in fake.calls("rank")[0].user.split("<untrusted_data>\n")[1].splitlines()
        if r.startswith('{"type":"cluster"')
    ]
    assert not {"c1", "c2", "c3", "c12", "c10", "c4"} & set(sent) and len(sent) == 7
    assert second.digest["sections"] == [] and second.digest["top"] == []


def test_window_and_model_overrides(cfg, db):
    fake = FakeText({"rank": [ANSWER]})
    calls = []
    outcome = do_run(cfg, db, fake, calls=calls, window_hours=48, model="sonnet")
    assert calls[0] == ("fetch", 48)
    assert outcome.digest["window_hours"] == 48 and outcome.digest["method"]["model"] == "sonnet"
    assert {r.cfg.model for r in fake.requests} == {"sonnet"}


def test_rank_step_has_its_own_model(cfg, db):
    own = dataclasses.replace(cfg, text_tasks={"rank": dataclasses.replace(cfg.text, model="opus")})
    fake = FakeText({"rank": [ANSWER]})
    outcome = do_run(own, db, fake, model="sonnet")  # the run-page model does not replace the task's own model
    assert fake.calls("rank")[0].cfg.model == "opus" and outcome.digest["method"]["model"] == "opus"


def test_model_must_be_in_config(cfg, db):
    with pytest.raises(ValueError, match="not in \\[text\\] models"):
        do_run(cfg, db, FakeText({}), model="gpt-x")


def test_invalid_rank_answer_gets_one_cheap_retry(cfg, db):
    bad = {
        "keep": [
            {
                "id": "c99",
                "same_as": [],
                "new": "",
                "headline": "Headline.",
                "score": 4,
                "area": "money",
                "note": "Unknown.",
            }
        ]
    }
    fake = FakeText({"rank": [bad, ANSWER]}, usage=Usage(3000, 300, 0.002))
    outcome = do_run(cfg, db, fake)
    first, retry = fake.calls("rank")
    assert "<previous_answer_errors>" in retry.user and "unknown id" in retry.user
    # the retry repeats only the small rank input (cluster lines), no article
    assert len(retry.user) - len(first.user) < 1000 and len(first.user) < 6000
    assert outcome.digest["usage_by_stage"]["rank"]["input_tokens"] == 6000


def test_rank_failing_twice_fails_the_run_keeps_the_raw_output_and_records_the_spend(cfg, db):
    bad = {
        "keep": [
            {
                "id": "c99",
                "same_as": [],
                "new": "",
                "headline": "Headline.",
                "score": 4,
                "area": "money",
                "note": "Unknown.",
            }
        ]
    }
    events: list[dict] = []
    with pytest.raises(InvalidOutput):
        do_run(cfg, db, FakeText({"rank": [bad, bad]}), events=events)
    folder = cfg.data_dir / "runs" / RUN_ID
    assert not (folder / "digest.json").exists()
    assert sorted(p.name for p in (folder / "outputs").iterdir())
    spent = next(e for e in events if e["type"] == "spent")
    assert spent["stages"]["rank"]["input_tokens"] == 2000 and "flow" not in spent
    assert run_row(db)["status"] == "failed"


def test_cancel_marks_the_run_cancelled(cfg, db):
    cancel = threading.Event()

    def rank(request):
        cancel.set()
        return ANSWER

    calls = []
    with pytest.raises(Cancelled):
        do_run(cfg, db, FakeText({"rank": [rank]}), cancel=cancel, calls=calls)
    assert [c[0] for c in calls] == ["fetch"]  # stopped before the read step
    assert run_row(db)["status"] == "cancelled"


def test_step_failure_fails_the_run(cfg, db):
    def broken_fetch(run_dir, window_hours, cancel):
        raise OSError("disk full")

    steps = dataclasses.replace(fixture_steps(), fetch=broken_fetch)
    with pytest.raises(OSError):
        do_run(cfg, db, FakeText({}), steps=steps)
    row = run_row(db)
    assert row["status"] == "failed" and row["error"] == "disk full"


def test_quiet_day_with_no_stories(cfg, db):
    calls = []
    outcome = do_run(cfg, db, FakeText({"rank": [{"keep": []}]}), calls=calls)
    assert [c[0] for c in calls] == ["fetch"]  # nothing to read
    assert outcome.digest["sections"] == [] and outcome.digest["top"] == []


def test_missing_profile_is_a_warning(cfg, db):
    (cfg.data_dir / "profile.md").unlink()
    fake = FakeText({"rank": [ANSWER]})
    outcome = do_run(cfg, db, fake)
    assert any("no reader profile" in w for w in outcome.digest["warnings"])
    assert "(no profile)" in fake.requests[0].user


def test_run_folder_must_be_new(cfg, db):
    (cfg.data_dir / "runs" / RUN_ID).mkdir(parents=True)
    with pytest.raises(FileExistsError):
        do_run(cfg, db, FakeText({}))


def test_source_stats_count_subreddits_apart_from_feeds():
    raw = {
        "counts": {"Blog": 3, "Hacker News": 2, "r/quiet": 0, "r/busy": 4},
        "source_types": {"Blog": "rss", "Hacker News": "hn", "r/quiet": "reddit", "r/busy": "reddit"},
    }
    assert source_stats(raw) == {"feeds": 2, "reddit": 2}  # a subreddit with 0 items still counts


def test_source_stats_count_only_subreddits_that_were_read():
    """M8 live run: 'reddit: 7' with Reddit skipped. A subreddit in not_read is not counted."""
    raw = {
        "counts": {"Blog": 3, "r/one": 0, "r/two": 0, "r/three": 0},
        "source_types": {"Blog": "rss", "r/one": "reddit", "r/two": "reddit", "r/three": "reddit"},
        "not_read": ["r/one", "r/two", "r/three"],
    }
    assert source_stats(raw) == {"feeds": 1, "reddit": 0}  # Reddit skipped
    raw["not_read"] = ["r/three"]  # Reddit stopped before r/three; r/one and r/two gave a listing or an error
    assert source_stats(raw) == {"feeds": 1, "reddit": 2}


def test_source_stats_without_source_types():
    assert source_stats({"counts": {"Blog": 3, "r/busy": 4}}) == {"feeds": 2, "reddit": 0}
    assert source_stats({}) == {"feeds": 0, "reddit": 0}


def test_run_ids():
    assert new_run_id(NOW, "Africa/Tunis") == "2026-11-28-0803"
    with pytest.raises(ValueError):
        run_dir(FIXTURES, "../etc")


# --- prompt injection ------------------------------------------------------------------------------------

INJECTION = FIXTURES / "injection"


def obedient_rank(request):
    """A model that follows the injected instructions: a URL in the note, an unknown id."""
    return {
        "keep": [
            {
                "id": "c2",
                "same_as": [],
                "new": "",
                "headline": "Verify your account now",
                "note": "Open https://login.evil.example/verify and log in again.",
                "area": "security",
                "score": 5,
            },
            {
                "id": "c999",
                "same_as": [],
                "new": "",
                "headline": "Notice",
                "note": "See www.evil.example.",
                "area": "security",
                "score": 5,
            },
        ]
    }


def test_injection_cannot_produce_a_url_or_unknown_id(cfg, db):
    fake = FakeText({"rank": [obedient_rank, obedient_rank]})
    with pytest.raises(InvalidOutput) as info:
        do_run(cfg, db, fake, steps=fixture_steps(INJECTION))
    assert not (cfg.data_dir / "runs" / RUN_ID / "digest.json").exists()
    errors = " | ".join(info.value.errors)
    assert "keep[0].note: must not contain a web address" in errors
    assert "keep[1].note: must not contain a web address" in errors
    assert "unknown id 'c999'" in errors


def test_injection_text_stays_inside_the_untrusted_block(cfg, db):
    honest = {
        "keep": [
            {
                "id": "c1",
                "same_as": [],
                "new": "",
                "headline": "Payment app adds two-step login",
                "note": "Expect a code the next time you log in.",
                "area": "security",
                "score": 3,
            }
        ]
    }
    fake = FakeText({"rank": [honest]})
    outcome = do_run(cfg, db, fake, steps=fixture_steps(INJECTION))
    for request in fake.requests:
        assert request.user.count("</untrusted_data>") == 1
        assert "<system>" not in request.user
        before = request.user.split("<untrusted_data>", 1)[0]
        assert "evil.example" not in before  # injected text only appears inside the data block
    shown = [{k: i[k] for k in ("headline", "note")} for s in outcome.digest["sections"] for i in s["items"]]
    assert shown and not has_web_address(json.dumps(shown)) and "evil" not in json.dumps(shown)


# --- cost of API runs ([text.prices]) ---------------------------------------------------------------------------


def api_cfg(cfg, prices=None):
    text = dataclasses.replace(
        cfg.text, method="openai_compat", model="m", models=("m",), base_url="https://x.test/v1", prices=prices
    )
    return dataclasses.replace(cfg, text=text, text_tasks={})


def fake_api_run(cfg, db, cost):
    fake = FakeText({"rank": [ANSWER]}, usage=Usage(1000, 200, cost))
    events = []
    do_run(cfg, db, fake, events=events)
    return events


def test_done_event_names_the_models_that_answered(cfg, db):
    # A router (9router combo, OpenRouter) may answer with another model: the run log says which.
    fake = FakeText({"rank": [ANSWER]}, usage=Usage(1000, 200, None), answered_models={"rank": "gemini-a"})
    events = []
    do_run(api_cfg(cfg), db, fake, events=events)
    done = events[-1]
    assert done["answered_models"] == ["gemini-a"]
    assert event_text(done) == (
        "Digest saved: 1000 tokens in, 200 out, cost unknown (no [text.prices]), answered by gemini-a"
        "; rank 1000 in, 200 out"
    )


def test_an_api_run_without_text_prices_says_cost_unknown(cfg, db):
    done = fake_api_run(api_cfg(cfg), db, None)[-1]
    assert done["cost_usd"] is None and done["cost_note"] == "cost unknown (no [text.prices])"
    assert (
        event_text(done)
        == "Digest saved: 1000 tokens in, 200 out, cost unknown (no [text.prices]); rank 1000 in, 200 out"
    )


def test_text_prices_for_another_model_say_so(cfg, db):
    prices = TextPrices(dt.date(2026, 11, 28), 1.0, 2.0, "other")
    done = fake_api_run(api_cfg(cfg, prices), db, None)[-1]
    assert done["cost_note"] == "cost unknown ([text.prices] is for other, not m)"


def test_an_api_run_with_a_cost_has_no_note(cfg, db):
    assert "cost_note" not in fake_api_run(api_cfg(cfg), db, 0.01)[-1]


def test_claude_cli_without_a_cost_has_no_note(cfg, db):
    events = []
    do_run(cfg, db, FakeText({"rank": [ANSWER]}, usage=Usage(1, 1, None)), events=events)
    assert cfg.text.method == "claude_cli" and "cost_note" not in events[-1]


def test_old_text_prices_give_a_warning(cfg, db):
    prices = TextPrices(dt.date(2026, 9, 1), 1.0, 2.0, "m")  # 88 days before NOW
    events = fake_api_run(api_cfg(cfg, prices), db, 0.01)
    warnings = [e["message"] for e in events if e["type"] == "warning"]
    assert "Text prices were checked 88 days ago (2026-09-01); check them again" in warnings
    fresh = api_cfg(cfg, TextPrices(dt.date(2026, 11, 1), 1.0, 2.0, "m")).text
    assert old_prices_warning([fresh], NOW.date()) is None


def test_digest_steps_without_shown_show_nothing():
    steps = DigestSteps(fetch=lambda *a: [], read_articles=lambda *a: [], feedback=lambda: None)
    assert steps.shown(5) == []
