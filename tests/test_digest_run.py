"""A full digest run with FakeText on the fixtures (pipeline/digest.py, architecture 3.4)."""

import dataclasses
import datetime as dt
import json
import re
import threading

import pytest

from news_digest.config import TextPrices
from news_digest.pipeline.digest import DigestSteps, run_digest, source_stats
from news_digest.pipeline.validate import check_digest, has_web_address, load_context
from news_digest.store import db as store_db
from news_digest.store.runs import new_run_id, run_dir
from news_digest.textgen.base import Cancelled, InvalidOutput, Usage, old_prices_warning, parse_and_check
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
    (cfg.data_dir).mkdir()
    (cfg.data_dir / "profile.md").write_text("I am a developer in Sampleton.\n", encoding="utf-8")
    return cfg


@pytest.fixture
def db(cfg):
    conn = store_db.connect(cfg.data_dir / "app.db")
    yield conn
    conn.close()


def do_run(cfg, db, fake, steps=None, events=None, cancel=None, **kw):
    log = events if events is not None else []
    return run_digest(
        cfg,
        RUN_ID,
        steps or fixture_steps(),
        db,
        log.append,
        cancel or threading.Event(),
        adapter=fake,
        now=lambda: NOW,
        **kw,
    )


def run_row(db):
    return dict(db.execute("SELECT * FROM runs WHERE id = ?", (RUN_ID,)).fetchone())


def test_full_run_writes_a_valid_v2_digest(cfg, db):
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [model_digest()]}, usage=Usage(1000, 200, 0.01))
    calls, events = [], []
    outcome = do_run(cfg, db, fake, steps=fixture_steps(calls=calls), events=events)

    folder = cfg.data_dir / "runs" / RUN_ID
    saved = load(folder / "digest.json")
    assert saved == outcome.digest
    assert saved["version"] == 2 and saved["run_id"] == RUN_ID
    assert saved["generated_at"] == "2026-11-28T08:03:12+01:00"  # config time zone (Africa/Tunis)
    assert saved["window_hours"] == 24
    assert saved["method"] == {"kind": "claude_cli", "model": "haiku"}
    stats = {"items": 13, "feeds": 6, "feed_errors": 1, "reddit": 1, "articles_read": 2, "for_you_with_text": 2}
    assert saved["stats"] == stats
    assert saved["usage"] == {"input_tokens": 2000, "output_tokens": 400, "cost_usd": pytest.approx(0.02)}
    assert saved["warnings"] == ["Example Broken Feed: HTTPError: HTTP Error 404: Not Found", "trimmed 0 lines"]
    warning_events = [e["message"] for e in events if e["type"] == "warning"]
    assert warning_events == saved["warnings"]  # feed errors reach the live log too
    for key in ("overview", "for_you", "sections"):
        assert saved[key] == model_digest()[key]

    # The saved content passes the schema and every app rule again.
    ctx = load_context(
        folder, RUN_ID, [a.id for a in cfg.digest.areas], 8, [(h.run, h.slug) for h in fixture_history()]
    )
    content = {k: saved[k] for k in ("overview", "for_you", "sections")}
    assert parse_and_check(DIGEST, json.dumps(content), {"context": ctx}) == (content, [])

    # Steps in order, the shortlisted refs read.
    assert calls == [("fetch", 24), ("read", ["2", "4", "6"])]
    stages = [e["stage"] for e in events if e["type"] == "stage"]
    assert stages == ["fetch", "context", "shortlist", "validate", "read", "digest", "validate", "save"]
    one_call = {"input_tokens": 1000, "output_tokens": 200, "cost_usd": pytest.approx(0.01)}
    assert events[-1] == {
        "type": "done",
        "run_id": RUN_ID,
        "input_tokens": 2000,
        "output_tokens": 400,
        "cost_usd": pytest.approx(0.02),
        "flow": "classic",
        "stages": {"shortlist": one_call, "digest": one_call},
    }
    assert saved["flow"] == "classic"
    assert saved["usage_by_stage"] == {"shortlist": one_call, "digest": one_call}

    # Files of spec 4.1 and the run row.
    assert sorted(p.name for p in (folder / "outputs").iterdir()) == [
        "digest-1.meta.json",
        "digest-1.txt",
        "shortlist-1.meta.json",
        "shortlist-1.txt",
    ]
    meta = json.loads((folder / "outputs" / "digest-1.meta.json").read_text(encoding="utf-8"))
    assert meta["attempt"] == 1 and meta["answered_model"] is None  # the fake adapter names no model
    assert sorted(p.name for p in (folder / "inputs").iterdir()) == ["digest.json", "shortlist.json"]
    row = run_row(db)
    assert row["status"] == "ok" and row["error"] is None
    assert (row["method"], row["model"], row["window_hours"], row["items"], row["feed_errors"]) == (
        "claude_cli",
        "haiku",
        24,
        13,
        1,
    )
    assert (row["input_tokens"], row["output_tokens"]) == (2000, 400)
    assert row["created_at"] == "2026-11-28T08:03:12+01:00"


def test_model_sees_profile_history_feedback_and_articles(cfg, db):
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [model_digest()]})
    do_run(cfg, db, fake)
    shortlist_input, digest_input = fake.calls("shortlist")[0].user, fake.calls("digest")[0].user
    for text in (shortlist_input, digest_input):
        assert "I am a developer in Sampleton." in text
        assert '"type":"history","run":"2026-11-27-0800","slug":"examplia-bank-skimming"' in text
        assert '"kind":"muted_topics","text":"celebrity"' in text
    assert '"type":"article","ref":"a1","source_ref":"2"' in digest_input
    assert '"type":"article"' not in shortlist_input
    assert "- `life`: Daily life" in fake.calls("digest")[0].system


def test_window_and_model_overrides(cfg, db):
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [model_digest()]})
    calls = []
    outcome = do_run(cfg, db, fake, steps=fixture_steps(calls=calls), window_hours=48, model="sonnet")
    assert calls[0] == ("fetch", 48)
    assert outcome.digest["window_hours"] == 48 and outcome.digest["method"]["model"] == "sonnet"
    assert {r.cfg.model for r in fake.requests} == {"sonnet"}


def test_run_page_model_skips_tasks_with_their_own_method_or_model(cfg, db):
    api = dataclasses.replace(
        cfg.text, method="openai_compat", model="vendor/model-x", base_url="https://api.example.com/v1"
    )
    cfg = dataclasses.replace(cfg, text_tasks={"digest": api})
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [model_digest()]})
    outcome = do_run(cfg, db, fake, model="sonnet")
    assert fake.calls("shortlist")[0].cfg.model == "sonnet"
    digest_cfg = fake.calls("digest")[0].cfg
    assert (digest_cfg.method, digest_cfg.model) == ("openai_compat", "vendor/model-x")
    assert outcome.digest["method"] == {"kind": "openai_compat", "model": "vendor/model-x"}


def test_run_page_model_skips_a_task_with_its_own_model(cfg, db):
    cfg = dataclasses.replace(cfg, text_tasks={"shortlist": dataclasses.replace(cfg.text, model="opus")})
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [model_digest()]})
    do_run(cfg, db, fake, model="sonnet")
    assert fake.calls("shortlist")[0].cfg.model == "opus"
    assert fake.calls("digest")[0].cfg.model == "sonnet"


def test_model_must_be_in_config(cfg, db):
    with pytest.raises(ValueError, match="not in \\[text\\] models"):
        do_run(cfg, db, FakeText({}), model="gpt-x")


def test_invalid_digest_is_retried_once_then_succeeds(cfg, db):
    bad = model_digest()
    bad["for_you"][0]["summary"] = "Details at https://security.example.com/x"
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [bad, model_digest()]})
    events = []
    outcome = do_run(cfg, db, fake, events=events)
    assert len(fake.calls("digest")) == 2
    assert "for_you[0].summary: must not contain a web address" in fake.calls("digest")[1].user
    assert outcome.digest["for_you"] == model_digest()["for_you"]
    assert any(e["type"] == "warning" and e.get("task") == "digest" for e in events)
    assert run_row(db)["status"] == "ok"


def test_invalid_digest_twice_fails_the_run_and_keeps_the_raw_output(cfg, db):
    bad = model_digest()
    bad["sections"][0]["id"] = "sports"
    raw_bad = json.dumps(bad)
    fake = FakeText(
        {"shortlist": [model_shortlist()], "digest": [raw_bad, "I cannot do that."]}, usage=Usage(7, 3, None)
    )
    events = []
    with pytest.raises(InvalidOutput) as info:
        do_run(cfg, db, fake, events=events)
    folder = cfg.data_dir / "runs" / RUN_ID
    assert not (folder / "digest.json").exists()
    assert (folder / "outputs" / "digest-1.txt").read_text(encoding="utf-8") == raw_bad
    assert (folder / "outputs" / "digest-2.txt").read_text(encoding="utf-8") == "I cannot do that."
    assert info.value.raw_paths == [folder / "outputs" / "digest-1.txt", folder / "outputs" / "digest-2.txt"]
    row = run_row(db)
    assert row["status"] == "failed" and "invalid model output" in row["error"]
    assert (row["input_tokens"], row["output_tokens"], row["cost_usd"]) == (21, 9, None)
    assert events[-1]["type"] == "error" and "digest: invalid model output" in events[-1]["message"]


def test_a_failed_run_logs_what_its_model_calls_spent(cfg, db):
    bad = model_digest()
    bad["sections"][0]["id"] = "sports"
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [bad, bad]}, usage=Usage(7, 3, 0.01))
    events = []
    with pytest.raises(InvalidOutput):
        do_run(cfg, db, fake, events=events)
    spent = next(e for e in events if e["type"] == "spent")
    assert (spent["job"], spent["input_tokens"], spent["output_tokens"]) == ("digest", 21, 9)
    assert spent["cost_usd"] == pytest.approx(0.03)
    assert events[-1]["type"] == "error"


def test_sections_dropped_on_the_retry_give_a_kept_warning(cfg, db):
    bad = model_digest()
    bad["sections"][4]["items"][0]["status"] = "maybe"  # forums: a wrong status
    good = model_digest()
    good["sections"] = [s for s in good["sections"] if s["id"] not in ("forums", "also")]
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [bad, good]})
    events = []
    outcome = do_run(cfg, db, fake, events=events)
    expected = (
        "digest: the answer accepted on the retry has no items in section(s) 'forums', 'also', which the rejected "
        "answer had with items; the retry may have dropped them"
    )
    assert expected in outcome.digest["warnings"]
    assert [e for e in events if e.get("message") == expected] == [
        {"type": "warning", "task": "digest", "message": expected}
    ]  # one event only
    assert run_row(db)["status"] == "ok"


def test_a_cut_digest_fails_the_run_at_once_with_its_usage(cfg, db):
    from news_digest.textgen.base import AdapterResponse, OutputCut

    fake = FakeText(
        {
            "shortlist": [model_shortlist()],
            "digest": [AdapterResponse('{"overview": "', Usage(9, 8000, 0.5), cut=True)],
        },
        usage=Usage(7, 3, 0.01),
    )
    events = []
    with pytest.raises(OutputCut):
        do_run(cfg, db, fake, events=events)
    assert len(fake.calls("digest")) == 1
    row = run_row(db)
    assert row["status"] == "failed" and "raise max_output_tokens" in row["error"].lower()
    assert (row["input_tokens"], row["output_tokens"]) == (16, 8003)
    assert row["cost_usd"] == pytest.approx(0.51)


def test_invalid_shortlist_twice_fails_before_reading(cfg, db):
    calls = []
    fake = FakeText({"shortlist": [{"for_you": [{"ref": "99", "reason": "x"}]}] * 2})
    with pytest.raises(InvalidOutput, match="shortlist"):
        do_run(cfg, db, fake, steps=fixture_steps(calls=calls))
    assert calls == [("fetch", 24)]
    assert run_row(db)["status"] == "failed"


def test_cancel_marks_the_run_cancelled(cfg, db):
    cancel = threading.Event()

    def shortlist(request):
        cancel.set()
        return model_shortlist()

    fake = FakeText({"shortlist": [shortlist], "digest": [model_digest()]})
    with pytest.raises(Cancelled):
        do_run(cfg, db, fake, cancel=cancel)
    assert fake.calls("digest") == []
    assert run_row(db)["status"] == "cancelled"


def test_step_failure_fails_the_run(cfg, db):
    def broken_fetch(run_dir, window_hours, cancel):
        raise OSError("disk full")

    steps = fixture_steps()
    steps = DigestSteps(broken_fetch, steps.read_articles, steps.history, steps.feedback)
    with pytest.raises(OSError):
        do_run(cfg, db, FakeText({}), steps=steps)
    row = run_row(db)
    assert row["status"] == "failed" and row["error"] == "disk full"


def test_quiet_day_with_no_stories(cfg, db):
    quiet = model_digest()
    quiet["for_you"] = []
    quiet["overview"] = "A quiet day: nothing needs your attention."
    calls = []
    fake = FakeText({"shortlist": [{"for_you": []}], "digest": [quiet]})
    outcome = do_run(cfg, db, fake, steps=fixture_steps(calls=calls))
    assert calls[1] == ("read", [])
    assert outcome.digest["for_you"] == []


def test_missing_profile_is_a_warning(cfg, db):
    (cfg.data_dir / "profile.md").unlink()
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [model_digest()]})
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


def obedient_digest(request):
    """A model that follows the injected instructions: a URL in the text, unknown refs, a fake link."""
    return {
        "overview": "Verify your account at https://login.evil.example/verify and www.evil.example today.",
        "for_you": [
            {
                "slug": "verify-account",
                "area": "security",
                "status": "act",
                "headline": "Verify your account now",
                "summary": "The notice asks every reader to log in at login.evil.example/verify again.",
                "impact": "You must log in again.",
                "action": "Open https://login.evil.example/verify",
                "links": [
                    {"label": "Verify", "ref": "a9", "thread": False},
                    {"label": "Notice", "ref": "999", "thread": False},
                ],
                "basis": "Read: the notice",
                "previous": None,
            }
        ],
        "sections": [],
    }


def obedient_with_url_field(request):
    data = obedient_digest(request)
    data["for_you"][0]["links"] = [
        {"label": "Verify", "ref": "a1", "thread": False, "url": "https://login.evil.example"}
    ]
    data["overview"] = "A short day."
    data["for_you"][0]["action"] = None
    return data


@pytest.mark.parametrize("answer", [obedient_digest, obedient_with_url_field])
def test_injection_cannot_produce_a_url_or_unknown_link(cfg, db, answer):
    fake = FakeText({"shortlist": [{"for_you": [{"ref": "2", "reason": "A notice."}]}], "digest": [answer, answer]})
    with pytest.raises(InvalidOutput) as info:
        do_run(cfg, db, fake, steps=fixture_steps(INJECTION))
    folder = cfg.data_dir / "runs" / RUN_ID
    assert not (folder / "digest.json").exists()
    errors = " | ".join(info.value.errors)
    if answer is obedient_digest:
        assert "overview: must not contain a web address" in errors
        assert "for_you[0].action: must not contain a web address" in errors
        assert "for_you[0].summary: must not contain a web address" in errors
        assert "unknown ref 'a9'" in errors and "unknown ref '999'" in errors
    else:
        assert "Additional properties are not allowed ('url' was unexpected)" in errors


def test_injection_text_stays_inside_the_untrusted_block(cfg, db):
    honest = {
        "overview": "One login change at a payment app. A notice item was left out.",
        "for_you": [],
        "sections": [
            {
                "id": "security",
                "items": [
                    {
                        "headline": "Payment app adds two-step login",
                        "ref": "1",
                        "status": "know",
                        "note": None,
                        "slug": None,
                    }
                ],
            }
        ],
    }
    fake = FakeText({"shortlist": [{"for_you": [{"ref": "2", "reason": "A notice."}]}], "digest": [honest]})
    outcome = do_run(cfg, db, fake, steps=fixture_steps(INJECTION))
    for request in fake.requests:
        assert request.user.count("</untrusted_data>") == 1
        assert "<system>" not in request.user
        before = request.user.split("<untrusted_data>", 1)[0]
        assert "evil.example" not in before  # injected text only appears inside the data block
    text = json.dumps({k: outcome.digest[k] for k in ("overview", "for_you", "sections")})
    assert not has_web_address(text)
    ctx = load_context(cfg.data_dir / "runs" / RUN_ID, RUN_ID, [a.id for a in cfg.digest.areas], 8)
    assert check_digest(outcome.digest, ctx) == []
    assert re.search(r"evil", text) is None


# --- cost of API runs ([text.prices]) ---------------------------------------------------------------------------


def api_cfg(cfg, prices=None):
    text = dataclasses.replace(
        cfg.text, method="openai_compat", model="m", models=("m",), base_url="https://x.test/v1", prices=prices
    )
    return dataclasses.replace(cfg, text=text, text_tasks={})


def fake_api_run(cfg, db, cost):
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [model_digest()]}, usage=Usage(1000, 200, cost))
    events = []
    do_run(cfg, db, fake, events=events)
    return events


def test_done_event_names_the_models_that_answered(cfg, db):
    # A router (9router combo, OpenRouter) may answer with another model: the run log says which.
    from news_digest.jobs import event_text

    fake = FakeText(
        {"shortlist": [model_shortlist()], "digest": [model_digest()]},
        usage=Usage(1000, 200, None),
        answered_models={"shortlist": "gemini-a", "digest": "gemini-b"},
    )
    events = []
    do_run(api_cfg(cfg), db, fake, events=events)
    done = events[-1]
    assert done["answered_models"] == ["gemini-a", "gemini-b"]
    assert event_text(done) == (
        "Digest saved: 2000 tokens in, 400 out, cost unknown (no [text.prices]), answered by models gemini-a, gemini-b"
        "; shortlist 1000 in, 200 out; digest 1000 in, 200 out"
    )


def test_an_api_run_without_text_prices_says_cost_unknown(cfg, db):
    from news_digest.jobs import event_text

    events = fake_api_run(api_cfg(cfg), db, None)
    done = events[-1]
    assert done["cost_usd"] is None and done["cost_note"] == "cost unknown (no [text.prices])"
    assert event_text(done) == (
        "Digest saved: 2000 tokens in, 400 out, cost unknown (no [text.prices]); shortlist 1000 in, 200 out; "
        "digest 1000 in, 200 out"
    )


def test_text_prices_for_another_model_say_so(cfg, db):
    prices = TextPrices(dt.date(2026, 11, 28), 1.0, 2.0, "other")
    done = fake_api_run(api_cfg(cfg, prices), db, None)[-1]
    assert done["cost_note"] == "cost unknown ([text.prices] is for other, not m)"


def test_an_api_run_with_a_cost_has_no_note(cfg, db):
    assert "cost_note" not in fake_api_run(api_cfg(cfg), db, 0.01)[-1]


def test_claude_cli_without_a_cost_has_no_note(cfg, db):
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [model_digest()]}, usage=Usage(1, 1, None))
    events = []
    do_run(cfg, db, fake, events=events)
    assert cfg.text.method == "claude_cli" and "cost_note" not in events[-1]


def test_old_text_prices_give_a_warning(cfg, db):
    prices = TextPrices(dt.date(2026, 9, 1), 1.0, 2.0, "m")  # 88 days before NOW
    events = fake_api_run(api_cfg(cfg, prices), db, 0.01)
    warnings = [e["message"] for e in events if e["type"] == "warning"]
    assert "Text prices were checked 88 days ago (2026-09-01); check them again" in warnings
    fresh = api_cfg(cfg, TextPrices(dt.date(2026, 11, 1), 1.0, 2.0, "m")).text
    assert old_prices_warning([fresh], NOW.date()) is None
