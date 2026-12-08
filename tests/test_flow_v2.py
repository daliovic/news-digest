"""The v2 flow ([digest] flow = "v2"): clustering in code, the history drop, the rank task (schema, rules, cheap
retry), the code-built area sections, the read of the top stories, the run files, events and costs, and the
digest page. Fixtures and FakeText only: no model call, no network."""

import dataclasses
import datetime as dt
import json
import shutil
import threading

import pytest

from news_digest.config import ConfigError, parse_config
from news_digest.jobs import event_text, stage_states
from news_digest.pipeline import flow_v2
from news_digest.pipeline.cluster import ShownStory, cluster_items, drop_shown, similar, title_words
from news_digest.pipeline.digest import rank_inputs, run_digest
from news_digest.pipeline.history import shown_stories
from news_digest.pipeline.validate import check_rank
from news_digest.store import db as store_db
from news_digest.textgen.base import InvalidOutput, Usage, parse_and_check
from news_digest.textgen.fake import FakeText
from news_digest.textgen.tasks import RANK, TASKS
from tests.digest_helpers import FIXTURES, RUN_ID, example_config, fixture_steps

NOW = dt.datetime(2026, 11, 28, 7, 3, 12, tzinfo=dt.UTC)
AREAS = ["money", "security", "work", "life"]


def item(ref, title, url, section="security", source="Wire", published="2026-11-28T05:00+00:00", **extra):
    return {
        "ref": ref,
        "section": section,
        "source": source,
        "title": title,
        "url": url,
        "published": published,
    } | extra


# --- clustering -------------------------------------------------------------------------------------------


def test_same_canonical_url_is_one_story_across_sources():
    items = [
        item("1", "Bank warns about card skimmers", "https://news.example.com/a/skimmers?utm_source=rss"),
        item("2", "Unrelated title from a forum", "https://news.example.com/a/skimmers/", source="Other"),
        item("r1", "Card skimmers found", "https://news.example.com/a/skimmers#c", section="tech", source="r/x"),
    ]
    [c] = cluster_items(items, AREAS)
    assert c.refs == ["1", "2", "r1"] and c.primary == "1"
    assert c.sources == ["Wire", "Other", "r/x"] and c.urls == ["https://news.example.com/a/skimmers"]
    assert c.area == "security" and c.line()["sources"] == 3


def test_similar_titles_are_one_story():
    items = [
        item("1", "Fictional Bank of Examplia warns customers about card skimming", "https://a.example/1"),
        item("2", "Bank of Examplia warns its customers about card skimming at ATMs", "https://b.example/2"),
    ]
    [c] = cluster_items(items, AREAS)
    assert c.refs == ["1", "2"]


def test_different_stories_are_not_merged():
    items = [
        item("1", "Example payment app adds two-step login for all users", "https://a.example/1"),
        item("2", "Made-up router firmware patch fixes a remote login flaw", "https://a.example/2"),
        item("3", "Sample Runtime 9.1 released", "https://a.example/3"),
        item("4", "Sample Runtime 9.2 released", "https://a.example/4"),  # other numbers: another story
    ]
    assert [c.refs for c in cluster_items(items, AREAS)] == [["1"], ["2"], ["3"], ["4"]]
    assert not similar(title_words("Sample Runtime 9.1 released"), title_words("Sample Runtime 9.2 released"))


def test_cluster_title_area_sources_and_time():
    items = [
        item(
            "r1",
            "Sample NAS vendor ends updates for older models",
            "https://n.example/nas",
            section="tech",
            source="r/homelab",
            published="2026-11-28T06:00+00:00",
        ),
        item(
            "4",
            "Sample NAS vendor ends updates for older models today",
            "https://blog.example/nas",
            section="stack",
            source="Dev Blog",
            published="2026-11-27T20:00+00:00",
            also_in=["Hacker News"],
        ),
        item(
            "5",
            "City plans new bus lines",
            "https://news.google.com/rss/articles/X",
            section="life",
            source="Google News",
            outlet="Sampleton Times",
        ),
    ]
    first, second = cluster_items(items, AREAS)
    # the title comes from the first item that is not a Reddit post or a Google News item
    assert first.primary == "4" and first.title.endswith("today")
    assert first.sources == ["Dev Blog", "Hacker News", "r/homelab"]
    assert first.area is None  # neither "tech" nor "stack" is a configured area: rank decides
    assert first.published == "2026-11-28T06:00+00:00"
    assert second.sources == ["Sampleton Times"] and second.area == "life"
    assert first.line() == {"id": "c1", "title": first.title, "area": None, "source": "Dev Blog", "sources": 3}


def test_fixture_items_give_one_story_each():
    raw = json.loads((FIXTURES / "raw.json").read_text())
    clusters = cluster_items(raw["items"], AREAS)
    assert len(clusters) == 13 and [c.id for c in clusters[:3]] == ["c1", "c2", "c3"]
    assert clusters[2].sources == ["Example Security Wire", "Hacker News"]


# --- history drop -----------------------------------------------------------------------------------------


def test_drop_shown_by_url_and_mark_close_titles():
    items = [
        item("1", "Bank warns about card skimmers", "https://a.example/skim"),
        item("2", "Router firmware patch fixes remote login flaw", "https://b.example/router"),
        item("3", "City plans three new bus lines", "https://c.example/bus"),
    ]
    clusters = cluster_items(items, AREAS)
    shown = [
        ShownStory("2026-11-27-0800", frozenset({"https://a.example/skim"}), "Something else"),
        ShownStory("2026-11-27-0800", frozenset(), "Router firmware patch fixes remote login flaw today"),
    ]
    kept, dropped = drop_shown(clusters, shown)
    # only a shown link drops a story; a close title is kept and marked, the rank step decides
    assert [c.refs for c in dropped] == [["1"]] and [c.refs for c in kept] == [["2"], ["3"]]
    # the line carries the earlier headline, so the model can see what is new
    assert [c.shown for c in kept] == ["Router firmware patch fixes remote login flaw today", ""]
    assert kept[0].line()["shown"] == "Router firmware patch fixes remote login flaw today"
    assert "shown" not in kept[1].line()


def test_a_follow_up_with_a_new_link_is_not_dropped():
    [follow_up] = cluster_items(
        [item("1", "Sam Altman returns to OpenAI after board reversal", "https://n.example/return")], AREAS
    )
    shown = [ShownStory("2026-11-27-0800", frozenset({"https://n.example/fired"}), "OpenAI board fires Sam Altman")]
    kept, dropped = drop_shown([follow_up], shown)
    assert kept == [follow_up] and dropped == []


def test_items_without_a_url_are_not_one_story():
    items = [
        {"ref": "1", "section": "money", "source": "Bank feed", "title": "Bank of Tunisia raises rates"},
        {"ref": "2", "section": "tech", "source": "Dev feed", "title": "Linux kernel 6.20 released", "url": ""},
    ]
    clusters = cluster_items(items, AREAS)
    assert [c.refs for c in clusters] == [["1"], ["2"]] and clusters[0].urls == [] and clusters[1].urls == []


@pytest.mark.parametrize(
    "a, b",
    [
        ("Apple releases iOS update", "Apple releases macOS update"),
        ("Ask HN: What are you working on? (December 2026)", "Ask HN: Who is hiring? (December 2026)"),
        ("La BCT relève son taux", "La BCT maintient son taux"),
        ("زيادة في أسعار الخبز من وزارة التجارة", "تراجع في أسعار النفط من وزارة الطاقة"),
    ],
)
def test_close_but_different_titles_are_not_merged(a, b):
    assert len(cluster_items([item("1", a, "https://a.example/1"), item("2", b, "https://b.example/2")], AREAS)) == 2


@pytest.mark.parametrize(
    "a, b",
    [
        ("Tunisia central bank cuts key rate to 7%", "Tunisia's central bank lowers key interest rate to 7%"),
        ("Linux 6.20 released", "Linux 6.20 released with new scheduler"),
        # two same-day headlines on one rate decision ("raises" and "keeps"): one event, so one story
        ("البنك المركزي التونسي يرفع نسبة الفائدة", "البنك المركزي التونسي يبقي على نسبة الفائدة"),
        ("La BCT relève son taux directeur en décembre", "La BCT maintient son taux directeur en décembre"),
    ],
)
def test_cross_outlet_titles_of_one_story_are_merged(a, b):
    [c] = cluster_items([item("1", a, "https://a.example/1"), item("2", b, "https://b.example/2")], AREAS)
    assert c.refs == ["1", "2"]


def test_titles_do_not_chain_into_one_story():
    a = "alpha bravo charlie delta echo foxtrot golf hotel"
    b = a + " india juliet"  # all of a: the same story
    c = "echo foxtrot golf hotel india juliet kilo lima"  # close to b (Jaccard 0.5), not to a
    assert similar(title_words(b), title_words(c)) and not similar(title_words(a), title_words(c))
    items = [item(str(n), t, f"https://x.example/{n}") for n, t in enumerate((a, b, c), 1)]
    assert [cl.refs for cl in cluster_items(items, AREAS)] == [["1", "2"], ["3"]]


def test_shown_stories_read_both_flows(tmp_path):
    runs = tmp_path / "runs"
    classic = runs / "2026-11-27-0800"
    classic.mkdir(parents=True)
    shutil.copy(FIXTURES / "digest.v2.json", classic / "digest.json")
    for name in ("raw.json", "articles.json"):
        shutil.copy(FIXTURES / name, classic / name)
    v2 = runs / "2026-11-28-0800"
    v2.mkdir()
    shutil.copy(FIXTURES / "raw.json", v2 / "raw.json")
    digest = {
        "version": 2,
        "flow": "v2",
        "sections": [{"id": "work", "items": [{"ref": "4", "refs": ["4", "5"], "headline": "Runtime"}]}],
    }
    (v2 / "digest.json").write_text(json.dumps(digest))
    newest_only = shown_stories(tmp_path, 1)
    assert [(s.run_id, s.headline) for s in newest_only] == [("2026-11-28-0800", "Runtime")]
    assert newest_only[0].urls == {"https://blog.example.org/runtime-9-1", "https://blog.example.org/cli-flags"}
    both = shown_stories(tmp_path, 5)
    skimming = [s for s in both if "skimm" in s.headline.lower()]
    # a classic "For you" story links an article (a1): its final URL and the URL of its item
    assert skimming and "https://security.example.com/2026/11/examplia-bank-skimming" in skimming[0].urls
    assert shown_stories(tmp_path, 0) == []


def test_story_slugs_are_made_in_code_and_unique():
    assert flow_v2.story_slug("Sample Runtime 9.1: faster startup!") == "sample-runtime-9-1-faster-startup"
    assert flow_v2.story_slug("Café à Tunis") == "cafe-a-tunis"
    arabic = flow_v2.story_slug("البنك المركزي التونسي")
    assert arabic.startswith("story-") and arabic == flow_v2.story_slug("البنك المركزي التونسي")
    long_word = flow_v2.story_slug("Show HN: " + "x" * 90)
    assert long_word.startswith("show-hn-") and len(long_word) == len("show-hn-") + 6  # little kept: hash added
    assert len(flow_v2.story_slug("word " * 40)) <= 80
    # mixed Arabic and Latin titles that share a product name get different slugs, stable for the same title
    one, two = flow_v2.story_slug("آبل تطلق iPhone 17 في تونس"), flow_v2.story_slug("آبل تطلق iPhone 17 بسعر جديد")
    assert one.startswith("iphone-17-") and two.startswith("iphone-17-") and one != two
    assert one == flow_v2.story_slug("آبل تطلق iPhone 17 في تونس")
    from news_digest.pipeline.validate import SLUG

    assert all(SLUG.fullmatch(x) for x in (one, two, long_word, arabic))


def test_a_classic_run_after_a_v2_run_sees_its_stories_in_history(cfg, db):
    from news_digest.pipeline.history import recent_history

    do_run(cfg, db, FakeText({"rank": [RANK_ANSWER]}))
    entries = recent_history(cfg.data_dir, 5)
    title = "Fictional Bank of Examplia warns customers about card skimming"
    assert flow_v2.story_slug(title) in {e.slug for e in entries}
    assert all(e.run == RUN_ID for e in entries) and len(entries) == 5


# --- rank task ------------------------------------------------------------------------------------------


def lines():
    raw = json.loads((FIXTURES / "raw.json").read_text())
    return [c.line() for c in cluster_items(raw["items"], AREAS)]


def rank_task_inputs(cfg=None):
    cfg = cfg or example_config()
    from news_digest.pipeline.context import FeedbackSummary

    return rank_inputs(cfg, "I live in Sampleton.\n", FeedbackSummary(muted_topics=("celebrity",)), lines())


def test_rank_task_prompt_and_input_are_small_and_complete():
    inputs = rank_task_inputs()
    system, user = RANK.system(inputs), RANK.user(inputs)
    assert TASKS["rank"] is RANK
    assert "{{" not in system and "`security`: Security & privacy" in system and "At most 24 stories" in system
    assert "<reader_profile>\nI live in Sampleton.\n</reader_profile>" in user
    rows = [json.loads(r) for r in user.split("<untrusted_data>\n")[1].split("\n</untrusted_data>")[0].splitlines()]
    assert rows[0] == {
        "type": "cluster",
        "id": "c1",
        "title": "Example payment app adds two-step login for all users",
        "area": "security",
        "source": "Example Security Wire",
        "sources": 1,
    }
    assert rows[-1] == {"type": "feedback", "kind": "muted_topics", "text": "celebrity"}
    # no URL, description or brief line goes to the model
    assert "http" not in user and "The change starts next week" not in user


def test_rank_schema_and_rules():
    inputs = rank_task_inputs()
    good = {"keep": [{"id": "c2", "score": 5, "area": "money", "note": "Check your card statements this week."}]}
    assert parse_and_check(RANK, json.dumps(good), inputs) == (good, [])
    _, errors = parse_and_check(
        RANK, json.dumps({"keep": [{"id": "c2", "score": 7, "area": "money", "note": "x"}]}), inputs
    )
    assert errors and "score" in errors[0]
    bad = {
        "keep": [
            {"id": "c99", "score": 3, "area": "money", "note": "Fine."},
            {"id": "c2", "score": 3, "area": "money", "note": "Fine."},
            {"id": "c2", "score": 3, "area": "sports", "note": "See https://x.example — now"},
        ]
    }
    errors = check_rank(bad, [line["id"] for line in inputs["clusters"]], AREAS)
    assert any("keep[0].id: unknown id" in e for e in errors)
    assert any("keep[2].id: id 'c2' is repeated" in e or 'keep[2].id: id "c2" is repeated' in e for e in errors)
    assert any("keep[2].area" in e for e in errors)
    assert any("web address" in e for e in errors) and any("em dash" in e for e in errors)


# --- sections and read ------------------------------------------------------------------------------------


def ranked_for(answer, keep_max=24):
    raw = json.loads((FIXTURES / "raw.json").read_text())
    by_id = {c.id: c for c in cluster_items(raw["items"], AREAS)}
    return flow_v2.ranked_stories(answer, by_id, keep_max)


def test_sections_keep_the_best_per_area_in_config_order():
    answer = [
        {"id": "c4", "score": 3, "area": "work", "note": "Runtime."},
        {"id": "c1", "score": 4, "area": "security", "note": "Login."},
        {"id": "c3", "score": 4, "area": "security", "note": "Router."},  # two sources: before c1
        {"id": "c2", "score": 5, "area": "money", "note": "Skimmers."},
        {"id": "c5", "score": 2, "area": "work", "note": "Flags."},
        {"id": "c12", "score": 4, "area": "work", "note": "NAS."},
    ]
    ranked, warning = ranked_for(answer)
    assert warning is None
    assert [r.cluster.id for r in ranked] == ["c2", "c3", "c1", "c12", "c4", "c5"]
    sections = flow_v2.build_sections(ranked, example_config().digest.areas, per_area=2)
    assert [s["id"] for s in sections] == ["money", "security", "work"]  # life has no story: left out
    assert [i["cluster"] for i in sections[2]["items"]] == ["c12", "c4"]  # top 2 of work, c5 left out
    assert sections[1]["items"][0] == {
        "cluster": "c3",
        "ref": "3",
        "refs": ["3"],
        "headline": "Made-up router firmware patch fixes a remote login flaw",
        "slug": "made-up-router-firmware-patch-fixes-a-remote-login-flaw",
        "note": "Router.",
        "score": 4,
    }
    top = flow_v2.top_stories(ranked, sections, read_top=3)
    assert [r.cluster.id for r in top] == ["c2", "c3", "c1"]
    assert [r.cluster.id for r in flow_v2.top_stories(ranked, sections, read_top=10)] == ["c2", "c3", "c1", "c12", "c4"]


def test_more_stories_than_asked_keeps_the_best_with_a_warning():
    answer = [{"id": f"c{n}", "score": 1 + n % 5, "area": "work", "note": "N."} for n in range(1, 8)]
    ranked, warning = ranked_for(answer, keep_max=3)
    assert [r.score for r in ranked] == [5, 4, 3] and "more than the 3 asked" in warning


def test_rank_lines_fit_the_budget_dropping_the_least_covered_first():
    raw = json.loads((FIXTURES / "raw.json").read_text())
    clusters = cluster_items(raw["items"], AREAS)
    count = len  # one token per line, for the test
    kept, left_out = flow_v2.rank_lines(clusters, 13, count)
    assert left_out == 0 and len(kept) == 13
    kept, left_out = flow_v2.rank_lines(clusters, 1, count)
    assert left_out == 12 and [line["id"] for line in kept] == ["c3"]  # the story with two sources


# --- a whole run ------------------------------------------------------------------------------------------

RANK_ANSWER = {
    "keep": [
        {"id": "c2", "score": 5, "area": "money", "note": "Check your card statements this week."},
        {"id": "c3", "score": 4, "area": "security", "note": "Update the router firmware."},
        {"id": "c12", "score": 4, "area": "work", "note": "Plan a replacement for older NAS boxes."},
        {"id": "c10", "score": 3, "area": "life", "note": "New buses in your city."},
        {"id": "c4", "score": 2, "area": "work", "note": "Faster startup for the runtime you use."},
    ]
}


@pytest.fixture
def cfg(tmp_path):
    base = example_config(tmp_path / "data")
    cfg = dataclasses.replace(base, digest=dataclasses.replace(base.digest, flow="v2", read_top=3))
    cfg.data_dir.mkdir()
    (cfg.data_dir / "profile.md").write_text("I live in Sampleton.\n", encoding="utf-8")
    shutil.copy(FIXTURES / "sources.json", cfg.data_dir / "sources.json")
    return cfg


@pytest.fixture
def db(cfg):
    conn = store_db.connect(cfg.data_dir / "app.db")
    yield conn
    conn.close()


def do_run(cfg, db, fake, *, calls=None, events=None, steps=None, run_id=RUN_ID):
    steps = steps or fixture_steps(calls=calls)
    log = events if events is not None else []
    return run_digest(cfg, run_id, steps, db, log.append, threading.Event(), adapter=fake, now=lambda: NOW)


def test_v2_run_writes_sections_reads_the_top_stories_and_records_the_rank_cost(cfg, db):
    calls, events = [], []
    fake = FakeText({"rank": [RANK_ANSWER]}, usage=Usage(3000, 300, 0.002))
    outcome = do_run(cfg, db, fake, calls=calls, events=events)
    d = outcome.digest
    saved = json.loads((outcome.run_dir / "digest.json").read_text())
    assert saved == d and d["version"] == 2 and d["flow"] == "v2"
    assert "for_you" not in d and "overview" not in d
    assert [s["id"] for s in d["sections"]] == ["money", "security", "work", "life"]
    assert [i["cluster"] for i in d["sections"][2]["items"]] == ["c12", "c4"]
    assert d["top"] == ["c2", "c3", "c12"]  # read_top = 3
    assert calls == [("fetch", 24), ("read", ["2", "3", "r2"])]
    assert d["stats"]["stories"] == 13 and d["stats"]["shown_before"] == 0 and d["stats"]["ranked"] == 5
    assert d["stats"]["articles_read"] == 2  # the fixture articles.json
    one = {"input_tokens": 3000, "output_tokens": 300, "cost_usd": pytest.approx(0.002)}
    assert d["usage_by_stage"] == {"rank": one} and d["usage"] == one
    assert d["method"] == {"kind": "claude_cli", "model": "haiku"}
    # only one model call, and it is the rank task
    assert [r.task for r in fake.requests] == ["rank"]

    assert events[0] == {"type": "flow", "flow": "v2", "run_id": RUN_ID}
    stages = [e["stage"] for e in events if e["type"] == "stage"]
    assert stages == ["fetch", "context", "cluster", "rank", "validate", "read", "save"]
    detail = next(e["detail"] for e in events if e["type"] == "detail" and "stories" in e.get("detail", ""))
    assert detail == (
        "13 items in 13 stories; 0 with a link shown in the last 5 runs left out; 0 with a title close to an earlier "
        "story marked shown; 13 sent to rank"
    )
    done = events[-1]
    assert done["type"] == "done" and done["flow"] == "v2" and done["stages"] == {"rank": one}
    assert event_text(done) == "Digest saved: 3000 tokens in, 300 out, $0.00; rank 3000 in, 300 out, $0.002"
    states = stage_states("digest", "ok", events)
    assert [s[0] for s in states] == ["fetch", "context", "cluster", "rank", "read", "save"]
    row = db.execute("SELECT status, input_tokens FROM runs WHERE id = ?", (RUN_ID,)).fetchone()
    assert tuple(row) == ("ok", 3000)


def test_v2_run_drops_stories_shown_in_earlier_runs(cfg, db):
    first = do_run(cfg, db, FakeText({"rank": [RANK_ANSWER]}))
    assert first.digest["sections"]
    later = "2026-11-28-0900"
    fake = FakeText({"rank": [{"keep": []}]})
    steps = dataclasses.replace(fixture_steps(), shown=lambda limit: shown_stories(cfg.data_dir, limit))
    second = do_run(cfg, db, fake, steps=steps, run_id=later)
    # the same fetch again: the 5 stories shown by the first run (same links) are not sent to rank
    assert second.digest["stats"]["shown_before"] == 5
    sent = [
        json.loads(r)["id"]
        for r in fake.calls("rank")[0].user.split("<untrusted_data>\n")[1].splitlines()
        if r.startswith('{"type":"cluster"')
    ]
    assert not {"c2", "c3", "c12", "c10", "c4"} & set(sent) and len(sent) == 8
    assert second.digest["sections"] == [] and second.digest["top"] == []


def test_invalid_rank_answer_gets_one_cheap_retry(cfg, db):
    bad = {"keep": [{"id": "c99", "score": 4, "area": "money", "note": "Unknown."}]}
    fake = FakeText({"rank": [bad, RANK_ANSWER]}, usage=Usage(3000, 300, 0.002))
    outcome = do_run(cfg, db, fake)
    first, retry = fake.calls("rank")
    assert "<previous_answer_errors>" in retry.user and "unknown id" in retry.user
    # the retry repeats only the small rank input (cluster lines), no brief and no article
    assert len(retry.user) - len(first.user) < 1000 and len(first.user) < 6000
    assert outcome.digest["usage_by_stage"]["rank"]["input_tokens"] == 6000


def test_rank_failing_twice_fails_the_run_and_records_the_spend(cfg, db):
    bad = {"keep": [{"id": "c99", "score": 4, "area": "money", "note": "Unknown."}]}
    events: list[dict] = []
    with pytest.raises(InvalidOutput):
        do_run(cfg, db, FakeText({"rank": [bad, bad]}), events=events)
    spent = next(e for e in events if e["type"] == "spent")
    assert spent["flow"] == "v2" and spent["stages"]["rank"]["input_tokens"] == 2000
    assert db.execute("SELECT status FROM runs WHERE id = ?", (RUN_ID,)).fetchone()[0] == "failed"


def test_rank_step_has_its_own_model(cfg, db):
    cheap = dataclasses.replace(cfg, text_tasks={"rank": dataclasses.replace(cfg.text, model="sonnet")})
    fake = FakeText({"rank": [RANK_ANSWER]})
    outcome = do_run(cheap, db, fake)
    assert fake.calls("rank")[0].cfg.model == "sonnet" and outcome.digest["method"]["model"] == "sonnet"


def test_v2_brief_is_not_trimmed(cfg, db):
    from news_digest.pipeline.digest import NO_TRIM, default_steps

    seen = {}

    def fake_fetch_into(cfg_, conn, run_dir, hours, cancel, *, brief_tokens, **kw):
        seen["budget"] = brief_tokens
        return []

    import news_digest.pipeline.digest as digest_module

    original = digest_module.fetch_into
    digest_module.fetch_into = fake_fetch_into
    try:
        default_steps(cfg, db).fetch(cfg.data_dir, 24, threading.Event())
    finally:
        digest_module.fetch_into = original
    assert seen["budget"] == NO_TRIM


# --- config, settings, doctor -----------------------------------------------------------------------------


def test_flow_config(tmp_path):
    base = {"data_dir": str(tmp_path / "data"), "text": {"method": "claude_cli"}}
    path = tmp_path / "config.toml"
    cfg = parse_config(base, path)
    assert (cfg.digest.flow, cfg.digest.per_area, cfg.digest.read_top) == ("classic", 6, 8)
    cfg = parse_config({**base, "digest": {"flow": "v2", "per_area": 4, "read_top": 0}}, path)
    assert (cfg.digest.flow, cfg.digest.per_area, cfg.digest.read_top) == ("v2", 4, 0)
    with pytest.raises(ConfigError) as e:
        parse_config({**base, "digest": {"flow": "two_stage", "per_area": 0}}, path)
    text = "\n".join(e.value.errors)
    assert "digest.flow" in text and "digest.per_area" in text
