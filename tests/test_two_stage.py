"""The two-stage digest (pipeline/understand.py, `[digest] pipeline`): cache keys and hits, privacy, lifetime,
prompt versions, the default switch, stage B output and the cost per stage. FakeText only: no model call."""

import dataclasses
import datetime as dt
import json
import shutil
import threading

import pytest

from news_digest.compare import compare_runs
from news_digest.config import ConfigError, parse_config
from news_digest.jobs import event_text, stage_states
from news_digest.pipeline import understand as u
from news_digest.pipeline.digest import run_digest
from news_digest.pipeline.validate import check_digest, check_understand, load_context
from news_digest.store import db as store_db
from news_digest.textgen import tasks
from news_digest.textgen.base import InvalidOutput, TextResult, Usage, parse_and_check
from news_digest.textgen.fake import FakeText
from news_digest.textgen.tasks import DIGEST, UNDERSTAND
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
PROFILE = "I am a developer in Sampleton. SECRET-PROFILE-MARKER\n"
OK_REFS = ["a1", "a3"]  # the `ok` articles of tests/fixtures/articles.json


def note(ref: str, summary: str = "A short note.") -> dict:
    return {
        "ref": ref,
        "language": "en",
        "summary": summary,
        "key_facts": ["Card skimmers on 12 machines"],
        "entities": ["Fictional Bank of Examplia"],
        "topics": ["bank cards"],
    }


def notes_answer(request) -> dict:
    """An understand answer with one note per article of the request."""
    refs = [json.loads(line)["ref"] for line in _data_lines(request.user)]
    return {"articles": [note(ref, f"Note for {ref}.") for ref in refs]}


def _data_lines(user: str) -> list[str]:
    body = user.split("<untrusted_data>\n", 1)[1].split("\n</untrusted_data>", 1)[0]
    return [line for line in body.splitlines() if line]


@pytest.fixture
def cfg(tmp_path):
    base = example_config(tmp_path / "data")
    cfg = dataclasses.replace(base, digest=dataclasses.replace(base.digest, pipeline="two_stage"))
    cfg.data_dir.mkdir()
    (cfg.data_dir / "profile.md").write_text(PROFILE, encoding="utf-8")
    shutil.copy(FIXTURES / "sources.json", cfg.data_dir / "sources.json")
    return cfg


@pytest.fixture
def db(cfg):
    conn = store_db.connect(cfg.data_dir / "app.db")
    yield conn
    conn.close()


CALL_USAGE = Usage(1000, 200, 0.01)


def two_stage_fake(understand_answers=None, usage=CALL_USAGE) -> FakeText:
    answers = {
        "shortlist": [model_shortlist()],
        "understand": understand_answers if understand_answers is not None else [notes_answer],
        "digest": [model_digest()],
    }
    return FakeText(answers, usage=usage)


def do_run(cfg, db, fake, run_id=RUN_ID, now=NOW, events=None):
    log = events if events is not None else []
    return run_digest(cfg, run_id, fixture_steps(), db, log.append, threading.Event(), adapter=fake, now=lambda: now)


def rows(db) -> list[dict]:
    return [dict(r) for r in db.execute("SELECT * FROM article_understandings ORDER BY url")]


# --- keys -------------------------------------------------------------------------------------------------


def test_canonical_url_drops_tracking_fragment_port_and_sorts_the_query():
    a = u.canonical_url("HTTPS://Example.COM:443/news/item/?b=2&utm_source=rss&a=1&fbclid=x&mc_cid=9#top")
    assert a == "https://example.com/news/item?a=1&b=2"
    assert u.canonical_url("http://example.com:8080/x") == "http://example.com:8080/x"
    assert u.canonical_url("https://user:pw@example.com/x") == "https://example.com/x"


def test_cache_key_parts():
    base = u.cache_key("https://example.com/a?utm_source=x", "text", "en", "1-abc")
    assert base == u.cache_key("https://example.com/a/", "text", "en", "1-abc")  # same article
    assert base.id == u.cache_key("https://example.com/a", "text", "en", "1-abc").id
    others = [
        u.cache_key("https://example.com/b", "text", "en", "1-abc"),
        u.cache_key("https://example.com/a", "new text", "en", "1-abc"),
        u.cache_key("https://example.com/a", "text", "fr", "1-abc"),
        u.cache_key("https://example.com/a", "text", "en", "2-abc"),
    ]
    assert len({k.id for k in [base, *others]}) == 5
    assert base.content_hash == u.content_hash("text") and len(base.id) == 64


def test_prompt_version_changes_with_the_prompt(monkeypatch):
    version = tasks.understand_prompt_version()
    assert version.startswith(f"{tasks.UNDERSTAND_VERSION}-")
    real = tasks.load_prompt
    monkeypatch.setattr(tasks, "load_prompt", lambda name: real(name) + ("\nmore" if name == "understand" else ""))
    assert tasks.understand_prompt_version.__wrapped__() != version


# --- privacy ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://example.com/feed.xml", False),
        ("https://example.com/feed?page=2&q=bank", False),
        ("https://example.com/feed?token=abc", True),
        ("https://example.com/feed?api_key=abc", True),
        ("https://example.com/feed?auth=abc", True),
        ("https://example.com/feed?X-Amz-Signature=abc", True),
        ("https://me:pw@example.com/feed", True),
        ("https://www.reddit.com/.rss?feed=abc&user=me", True),  # Reddit private RSS
        ("https://www.reddit.com/.rss?feed=8f1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c", True),  # random value
        ("https://example.com/feed/9f8a7b6c5d4e3f2a1b0c9d8e", True),  # hex path token
        ("https://example.com/private/aB3dE5gH7jK9mN1pQ/rss", True),  # base62 path token
        ("https://example.com/rss?k2=Zx9_Qw8vRt7uYp6oL5", False),  # name and parts too short: not seen
        ("https://example.com/?feed=rss2", False),  # WordPress feed
        ("https://example.com/2026/11/28/examplia-bank-skimming-on-12-machines", False),  # slug
        ("https://news.example.com/a/a1b2c3d4-e5f6-7890-abcd-ef1234567890", False),  # UUID parts are short
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", False),
        (None, False),
    ],
)
def test_has_token(url, expected):
    assert u.has_token(url) is expected


def test_privacy_rule():
    from news_digest.pipeline.fetch import load_sources

    sources = load_sources(FIXTURES / "sources.json")
    tokened = dataclasses.replace(sources.sources[1], url="https://blog.example.org/atom.xml?token=abc")
    rule = u.PrivacyRule.from_sources(dataclasses.replace(sources, sources=(sources.sources[0], tokened)))
    public = {"source": "Example Security Wire", "url": "https://security.example.com/a"}
    assert not rule.is_private(public, "https://security.example.com/a")
    assert rule.is_private({**public, "source": "Sample Dev Blog"}, "https://blog.example.org/x")  # token feed
    assert rule.is_private({**public, "also_in": ["Sample Dev Blog"]}, "https://security.example.com/a")
    assert rule.is_private({**public, "source": "Removed Feed"}, "https://security.example.com/a")  # unknown
    assert rule.is_private(public, "https://security.example.com/a?session=1")  # article URL with a token
    assert rule.is_private(None, "https://security.example.com/a")
    assert u.PrivacyRule.from_file(FIXTURES / "no-such-sources.json").public_sources == frozenset()


# --- the step on its own ----------------------------------------------------------------------------------


STEP_USAGE = Usage(500, 100, 0.004)


class Calls:
    """A `call` for understand_articles that answers with notes_answer and counts the calls."""

    def __init__(self, usage=STEP_USAGE):
        self.inputs: list[dict] = []
        self.usage = usage

    def __call__(self, inputs):
        self.inputs.append(inputs)
        data = {"articles": [note(a["ref"], f"Note for {a['ref']}.") for a in inputs["articles"]]}
        return TextResult(data, self.usage, 1, None, answered_models=("model-x",)), "openai_compat", "model-a"


def articles(n: int, source_ref: str = "2") -> list[dict]:
    return [
        {"ref": f"a{i}", "source_ref": source_ref, "status": "ok", "url": f"https://security.example.com/{i}",
         "text": f"Article text {i}."}
        for i in range(1, n + 1)
    ]  # fmt: skip


ITEMS = {"2": {"ref": "2", "source": "Example Security Wire", "url": "https://security.example.com/x", "title": "T"}}
PUBLIC = u.PrivacyRule(frozenset({"Example Security Wire"}))


def test_cache_hit_on_the_second_run_and_provenance(db):
    cache = u.NoteCache(db, lambda: NOW)
    call = Calls()
    first = u.understand_articles(articles(2), ITEMS, "en", cache, PUBLIC, call, 100_000)
    assert first.stats == {"articles": 2, "cached": 0, "new": 2, "private": 0, "calls": 1}
    assert first.usage == Usage(500, 100, 0.004)
    saved = rows(db)
    assert len(saved) == 2
    assert saved[0]["model"] == "model-a" and saved[0]["answered_model"] == "model-x"
    assert saved[0]["method"] == "openai_compat" and saved[0]["batch_size"] == 2
    assert (saved[0]["input_tokens"], saved[0]["output_tokens"], saved[0]["cost_usd"]) == (500, 100, 0.004)
    assert saved[0]["prompt_version"] == tasks.understand_prompt_version() and saved[0]["language"] == "en"
    assert saved[0]["created_at"] == "2026-11-28T07:03:12+00:00"
    assert json.loads(saved[0]["note"])["summary"] == "Note for a1."

    second = u.understand_articles(articles(2), ITEMS, "en", cache, PUBLIC, call, 100_000)
    assert len(call.inputs) == 1  # no new call
    assert second.stats["cached"] == 2 and second.stats["calls"] == 0 and second.usage == Usage(0, 0, 0.0)
    assert second.notes == first.notes
    # another output language is another note
    u.understand_articles(articles(2), ITEMS, "fr", cache, PUBLIC, call, 100_000)
    assert len(call.inputs) == 2 and len(rows(db)) == 4


def test_only_ok_articles_with_text_get_notes(db):
    cache = u.NoteCache(db, lambda: NOW)
    paywall = {"ref": "a2", "source_ref": "2", "status": "paywall", "url": "https://x.example/p", "text": ""}
    arts = [*articles(1), paywall]
    out = u.understand_articles(arts, ITEMS, "en", cache, PUBLIC, Calls(), 100_000)
    assert list(out.notes) == ["a1"] and out.stats["articles"] == 1


def test_private_source_notes_are_used_but_never_cached(db):
    cache = u.NoteCache(db, lambda: NOW)
    call = Calls()
    out = u.understand_articles(articles(2), ITEMS, "en", cache, u.PrivacyRule(), call, 100_000)
    assert set(out.notes) == {"a1", "a2"} and out.stats["private"] == 2
    assert rows(db) == []
    u.understand_articles(articles(2), ITEMS, "en", cache, u.PrivacyRule(), call, 100_000)
    assert len(call.inputs) == 2  # nothing was cached, so it is understood again


def test_private_articles_never_share_a_call_with_public_ones(db):
    items = {**ITEMS, "9": {"ref": "9", "source": "Tokened Feed", "url": "https://p.example/x", "title": "P"}}
    arts = [*articles(1), {**articles(1, "9")[0], "ref": "a2", "url": "https://p.example/2", "text": "Private."}]
    call = Calls()
    out = u.understand_articles(arts, items, "en", u.NoteCache(db, lambda: NOW), PUBLIC, call, 100_000)
    assert [[a["ref"] for a in i["articles"]] for i in call.inputs] == [["a1"], ["a2"]]
    assert out.stats["calls"] == 2 and out.stats["private"] == 1
    assert [r["url"] for r in rows(db)] == ["https://security.example.com/1"]  # only the public note
    assert rows(db)[0]["batch_size"] == 1


def test_notes_expire_after_the_lifetime(db):
    old = NOW - dt.timedelta(days=u.CACHE_DAYS, seconds=1)
    u.understand_articles(articles(1), ITEMS, "en", u.NoteCache(db, lambda: old), PUBLIC, Calls(), 100_000)
    assert len(rows(db)) == 1
    recent = NOW - dt.timedelta(days=u.CACHE_DAYS - 1)
    u.understand_articles(articles(1, "2")[:0], ITEMS, "en", u.NoteCache(db, lambda: recent), PUBLIC, Calls(), 0)
    assert len(rows(db)) == 1  # 29 days later it is still there
    call = Calls()
    out = u.understand_articles(articles(1), ITEMS, "en", u.NoteCache(db, lambda: NOW), PUBLIC, call, 100_000)
    assert out.stats["cached"] == 0 and len(call.inputs) == 1  # expired: understood again
    assert [r["created_at"] for r in rows(db)] == ["2026-11-28T07:03:12+00:00"]  # the old row was purged


def test_a_new_prompt_version_does_not_use_old_notes(db, monkeypatch):
    cache = u.NoteCache(db, lambda: NOW)
    u.understand_articles(articles(1), ITEMS, "en", cache, PUBLIC, Calls(), 100_000)
    monkeypatch.setattr(u, "understand_prompt_version", lambda: "99-newprompt")
    call = Calls()
    out = u.understand_articles(articles(1), ITEMS, "en", cache, PUBLIC, call, 100_000)
    assert out.stats["cached"] == 0 and len(call.inputs) == 1
    assert sorted(r["prompt_version"] for r in rows(db)) == sorted([tasks.understand_prompt_version(), "99-newprompt"])


def test_batches_of_at_most_batch_max_articles(db):
    call = Calls()
    out = u.understand_articles(articles(u.BATCH_MAX + 2), ITEMS, "en", u.NoteCache(db, lambda: NOW), PUBLIC, call,
                                100_000)  # fmt: skip
    assert [len(i["articles"]) for i in call.inputs] == [u.BATCH_MAX, 2]
    assert out.stats["calls"] == 2 and out.usage == Usage(1000, 200, 0.008)
    assert {r["batch_size"] for r in rows(db)} == {u.BATCH_MAX, 2}


def test_check_understand_rules():
    good = {"articles": [note("a1"), note("a3")]}
    assert check_understand(good, OK_REFS) == []
    bad = {"articles": [{**note("a1"), "language": "English", "summary": "See https://x.example/a — now",
                         "topics": ["t"] * 6}, note("a9")]}  # fmt: skip
    errors = check_understand(bad, OK_REFS)
    assert any("articles[0].language" in e for e in errors)
    assert any("articles[0].summary: must not contain a web address" in e for e in errors)
    assert any("articles[0].summary: must not contain an em dash" in e for e in errors)
    assert any("articles[0].topics: has 6 entries" in e for e in errors)
    assert any("articles[1].ref: unknown ref 'a9'" in e for e in errors)
    assert any("no note for 'a3'" in e for e in errors)


# --- the switch -------------------------------------------------------------------------------------------


def test_the_switch_is_off_by_default(tmp_path):
    cfg = example_config(tmp_path / "data")
    assert cfg.digest.pipeline == "single"
    data = {"timezone": "Africa/Tunis", "digest": {"pipeline": "both"}}
    with pytest.raises(ConfigError, match=r"digest\.pipeline.*must be one of: single, two_stage"):
        parse_config(data, tmp_path / "config.toml")


def test_a_default_run_makes_no_understand_call_and_writes_no_note(cfg, db):
    single = dataclasses.replace(cfg, digest=dataclasses.replace(cfg.digest, pipeline="single"))
    fake = FakeText({"shortlist": [model_shortlist()], "digest": [model_digest()]})  # no understand answer
    events: list[dict] = []
    outcome = do_run(single, db, fake, events=events)
    assert fake.calls("understand") == [] and rows(db) == []
    assert not any(e["type"] == "pipeline" for e in events)
    assert "understand" not in [sid for sid, _, _ in stage_states("digest", "ok", events)]
    # the digest task still reads the article text
    assert "card skimmers were found on 12" in fake.calls("digest")[0].user
    assert outcome.digest["pipeline"] == "single"


# --- a whole two-stage run --------------------------------------------------------------------------------


def test_two_stage_run_writes_the_same_digest_format(cfg, db):
    fake = two_stage_fake()
    events: list[dict] = []
    outcome = do_run(cfg, db, fake, events=events)
    saved = load(cfg.data_dir / "runs" / RUN_ID / "digest.json")
    assert saved == outcome.digest and saved["version"] == 2 and saved["pipeline"] == "two_stage"
    pairs = [(h.run, h.slug) for h in fixture_history()]
    ctx = load_context(cfg.data_dir / "runs" / RUN_ID, RUN_ID, [a.id for a in cfg.digest.areas], 8, pairs)
    content = {k: saved[k] for k in ("overview", "for_you", "sections")}
    assert check_digest(content, ctx) == []
    assert parse_and_check(DIGEST, json.dumps(content), {"context": ctx}) == (content, [])
    assert saved["understand"] == {"articles": 2, "cached": 0, "new": 2, "private": 0, "calls": 1}

    stages = [e["stage"] for e in events if e["type"] == "stage" and e["stage"] != "validate"]
    assert stages == ["fetch", "context", "shortlist", "read", "understand", "digest", "save"]
    assert events[0]["type"] == "pipeline"
    assert [sid for sid, _, state in stage_states("digest", "ok", events)][4] == "understand"


def test_stage_a_sees_no_profile_and_stage_b_sees_notes_not_text(cfg, db):
    fake = two_stage_fake()
    do_run(cfg, db, fake)
    [understand] = fake.calls("understand")
    assert "SECRET-PROFILE-MARKER" not in understand.system + understand.user
    assert "<reader_profile>" not in understand.user and "history" not in understand.user
    sent = [json.loads(line) for line in _data_lines(understand.user)]
    assert [r["ref"] for r in sent] == OK_REFS and set(sent[0]) == {"type", "ref", "title", "text"}
    assert sent[0]["title"].startswith("Fictional Bank of Examplia")

    [digest] = fake.calls("digest")
    assert "card skimmers were found on 12" not in digest.user  # no article text
    assert "Note for a1." in digest.user and "Note for a3." in digest.user
    assert "look in the article's key facts" in digest.system and "An `ok` article has a note" in digest.system
    rows_ = [json.loads(line) for line in _data_lines(digest.user)]
    paywalled = next(r for r in rows_ if r.get("ref") == "a2")
    assert paywalled == {"type": "article", "ref": "a2", "source_ref": "3", "status": "paywall"}
    # nothing about the reader in the cache
    assert rows(db) and all("SECRET-PROFILE-MARKER" not in json.dumps(r) for r in rows(db))


def test_second_two_stage_run_uses_the_cache(cfg, db):
    do_run(cfg, db, two_stage_fake())
    fake = two_stage_fake(understand_answers=[])  # an understand call would fail the run
    outcome = do_run(cfg, db, fake, run_id="2026-11-28-0900", now=NOW + dt.timedelta(hours=1))
    assert fake.calls("understand") == []
    assert outcome.digest["understand"]["cached"] == 2
    assert "understand" not in outcome.digest["usage_by_stage"]  # no model call in that stage
    assert "Note for a1." in fake.calls("digest")[0].user


def test_cost_is_recorded_per_stage(cfg, db):
    events: list[dict] = []
    outcome = do_run(cfg, db, two_stage_fake(usage=Usage(1000, 200, 0.01)), events=events)
    one = {"input_tokens": 1000, "output_tokens": 200, "cost_usd": pytest.approx(0.01)}
    by_stage = {"shortlist": one, "understand": one, "digest": one}
    assert list(outcome.digest["usage_by_stage"]) == ["shortlist", "understand", "digest"]
    assert outcome.digest["usage_by_stage"] == by_stage
    assert outcome.digest["usage"] == {"input_tokens": 3000, "output_tokens": 600, "cost_usd": pytest.approx(0.03)}
    done = events[-1]
    assert done["type"] == "done" and done["stages"] == by_stage and done["pipeline"] == "two_stage"
    assert event_text(done) == (
        "Digest saved: 3000 tokens in, 600 out, $0.03; shortlist 1000 in, 200 out, $0.010; understand 1000 in, "
        "200 out, $0.010; digest 1000 in, 200 out, $0.010"
    )
    row = dict(db.execute("SELECT input_tokens, cost_usd FROM runs WHERE id = ?", (RUN_ID,)).fetchone())
    assert row["input_tokens"] == 3000 and row["cost_usd"] == pytest.approx(0.03)


def test_a_failed_stage_a_records_what_it_spent(cfg, db):
    events: list[dict] = []
    fake = two_stage_fake(understand_answers=[{"articles": []}, {"articles": []}])  # no notes: invalid twice
    with pytest.raises(InvalidOutput):
        do_run(cfg, db, fake, events=events)
    spent = next(e for e in events if e["type"] == "spent")
    assert list(spent["stages"]) == ["shortlist", "understand"]
    assert spent["stages"]["understand"]["input_tokens"] == 2000  # both attempts
    assert "understand 2000 in, 400 out" in event_text(spent)
    assert rows(db) == []


def test_stage_a_task_has_its_own_config(cfg, db):
    tasks_ = {**cfg.text_tasks, "understand": dataclasses.replace(cfg.text, model="sonnet")}
    cheap = dataclasses.replace(cfg, text_tasks=tasks_)
    fake = two_stage_fake()
    do_run(cheap, db, fake)
    assert fake.calls("understand")[0].cfg.model == "sonnet"
    assert fake.calls("digest")[0].cfg.model == "haiku"
    assert rows(db)[0]["model"] == "sonnet"


def test_understand_task_is_registered():
    assert tasks.TASKS["understand"] is UNDERSTAND
    assert "{{" not in UNDERSTAND.system({"language": "ar"}) and "Arabic" in UNDERSTAND.system({"language": "ar"})


# --- compare-runs -----------------------------------------------------------------------------------------


def test_compare_runs_prints_stages_counts_and_overlap(cfg, db):
    single = dataclasses.replace(cfg, digest=dataclasses.replace(cfg.digest, pipeline="single"))
    do_run(single, db, FakeText({"shortlist": [model_shortlist()], "digest": [model_digest()]}))
    other = model_digest()
    other["for_you"] = other["for_you"][:1]
    other["for_you"][0]["slug"] = "renamed-slug"  # still the same article, so it matches by URL
    fake = two_stage_fake()
    fake._answers["digest"] = [other]
    later = "2026-11-28-0900"
    do_run(cfg, db, fake, run_id=later, now=NOW + dt.timedelta(hours=1))
    text = compare_runs(cfg.data_dir, RUN_ID, later)
    assert f"{RUN_ID} (single)" in text and f"{later} (two_stage)" in text
    lines = {line.split("  ")[0]: line.split() for line in text.splitlines() if line.strip()}
    assert lines["understand in"][-2:] == ["-", "1,000"]
    assert lines["shortlist in"][-2:] == ["1,000", "1,000"]
    assert lines["total cost"][-2:] == ["$0.0020", "$0.0300"]  # FakeText default usage, then 0.01 per call
    stories = len(model_digest()["for_you"])
    assert lines["for you stories"][-2:] == [str(stories), "1"]
    assert f"Stories in both runs: 1 of {stories} ({RUN_ID}) and 1 ({later})" in text
    assert text.count(f"only {RUN_ID}:") == stories - 1


def test_compare_runs_cli_errors(cfg, capsys, tmp_path):
    from news_digest.cli import main

    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{cfg.data_dir}"\ntimezone = "Africa/Tunis"\n', encoding="utf-8")
    assert main(["--config", str(config), "compare-runs", RUN_ID, "2026-11-28-0900"]) == 1
    assert "no readable digest.json" in capsys.readouterr().err
    assert main(["--config", str(config), "compare-runs", "../x", RUN_ID]) == 1


def test_worst_case_calls_follow_the_batching_rule():
    assert u.worst_case_calls(1, "en", 100_000) == 1
    assert u.worst_case_calls(8, "en", 100_000) == 2  # 8 fit one call, but private ones are batched apart
    assert u.worst_case_calls(20, "en", 100_000) == 4  # 8 + 8 + 4, or a split such as 7 + 13 (1 + 2)
    small = u.worst_case_calls(8, "en", 4000)  # no two long articles fit one call
    assert small == 8
    assert u.worst_case_calls(0, "en", 100_000) == 0


def test_single_mode_prompts_and_inputs_match_main():
    """The shortlist and digest prompts and inputs of a default run, byte for byte as rendered by main before the
    two-stage digest (tests/fixtures/textgen/single_prompts.golden.txt). The digest.md placeholders and
    `_article_row` must keep them."""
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
