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
from news_digest.pipeline.cluster import (
    ShownStory,
    cluster_items,
    drop_shown,
    merge_clusters,
    near_shown,
    similar,
    title_words,
)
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
    good = {
        "keep": [
            {
                "id": "c2",
                "same_as": [],
                "headline": "Headline.",
                "score": 5,
                "area": "money",
                "note": "Check your card statements this week.",
            }
        ]
    }
    assert parse_and_check(RANK, json.dumps(good), inputs) == (good, [])
    _, errors = parse_and_check(
        RANK,
        json.dumps(
            {"keep": [{"id": "c2", "same_as": [], "headline": "Headline.", "score": 7, "area": "money", "note": "x"}]}
        ),
        inputs,
    )
    assert errors and "score" in errors[0]
    bad = {
        "keep": [
            {"id": "c99", "same_as": [], "headline": "Headline.", "score": 3, "area": "money", "note": "Fine."},
            {"id": "c2", "same_as": [], "headline": "Headline.", "score": 3, "area": "money", "note": "Fine."},
            {
                "id": "c2",
                "same_as": [],
                "headline": "Headline.",
                "score": 3,
                "area": "sports",
                "note": "See https://x.example — now",
            },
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
        {"id": "c4", "same_as": [], "headline": "Headline.", "score": 3, "area": "work", "note": "Runtime."},
        {"id": "c1", "same_as": [], "headline": "Headline.", "score": 4, "area": "security", "note": "Login."},
        # c3 has two sources: before c1
        {"id": "c3", "same_as": [], "headline": "Router flaw fixed", "score": 4, "area": "security", "note": "Router."},
        {"id": "c2", "same_as": [], "headline": "Headline.", "score": 5, "area": "money", "note": "Skimmers."},
        {"id": "c5", "same_as": [], "headline": "Headline.", "score": 2, "area": "work", "note": "Flags."},
        {"id": "c12", "same_as": [], "headline": "Headline.", "score": 4, "area": "work", "note": "NAS."},
    ]
    ranked, warnings = ranked_for(answer)
    assert warnings == []
    assert [r.cluster.id for r in ranked] == ["c2", "c3", "c1", "c12", "c4", "c5"]
    sections = flow_v2.build_sections(ranked, example_config().digest.areas, per_area=2)
    assert [s["id"] for s in sections] == ["money", "security", "work"]  # life has no story: left out
    assert [i["cluster"] for i in sections[2]["items"]] == ["c12", "c4"]  # top 2 of work, c5 left out
    assert sections[1]["items"][0] == {
        "cluster": "c3",
        "ref": "3",
        "refs": ["3"],
        "headline": "Router flaw fixed",  # the rank headline; the source title stays in `title`
        "title": "Made-up router firmware patch fixes a remote login flaw",
        "sources": ["Example Security Wire", "Hacker News"],
        "slug": "made-up-router-firmware-patch-fixes-a-remote-login-flaw",
        "note": "Router.",
        "score": 4,
    }
    top = flow_v2.top_stories(ranked, sections, read_top=3)
    assert [r.cluster.id for r in top] == ["c2", "c3", "c1"]
    assert [r.cluster.id for r in flow_v2.top_stories(ranked, sections, read_top=10)] == ["c2", "c3", "c1", "c12", "c4"]


def test_more_stories_than_asked_keeps_the_best_with_a_warning():
    answer = [
        {"id": f"c{n}", "same_as": [], "headline": "Headline.", "score": 1 + n % 5, "area": "work", "note": "N."}
        for n in range(1, 8)
    ]
    ranked, warnings = ranked_for(answer, keep_max=3)
    assert [r.score for r in ranked] == [5, 4, 3] and "more than the 3 asked" in warnings[0]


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
        {
            "id": "c2",
            "same_as": [],
            "headline": "Headline.",
            "score": 5,
            "area": "money",
            "note": "Check your card statements this week.",
        },
        {
            "id": "c3",
            "same_as": [],
            "headline": "Headline.",
            "score": 4,
            "area": "security",
            "note": "Update the router firmware.",
        },
        {
            "id": "c12",
            "same_as": [],
            "headline": "Headline.",
            "score": 4,
            "area": "work",
            "note": "Plan a replacement for older NAS boxes.",
        },
        {
            "id": "c10",
            "same_as": [],
            "headline": "Headline.",
            "score": 3,
            "area": "life",
            "note": "New buses in your city.",
        },
        {
            "id": "c4",
            "same_as": [],
            "headline": "Headline.",
            "score": 2,
            "area": "work",
            "note": "Faster startup for the runtime you use.",
        },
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
        "13 items in 13 stories; 0 with a link or a title shown in the last 5 runs left out; 0 with a title close to "
        "an earlier story marked shown; 13 sent to rank"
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
    bad = {
        "keep": [{"id": "c99", "same_as": [], "headline": "Headline.", "score": 4, "area": "money", "note": "Unknown."}]
    }
    fake = FakeText({"rank": [bad, RANK_ANSWER]}, usage=Usage(3000, 300, 0.002))
    outcome = do_run(cfg, db, fake)
    first, retry = fake.calls("rank")
    assert "<previous_answer_errors>" in retry.user and "unknown id" in retry.user
    # the retry repeats only the small rank input (cluster lines), no brief and no article
    assert len(retry.user) - len(first.user) < 1000 and len(first.user) < 6000
    assert outcome.digest["usage_by_stage"]["rank"]["input_tokens"] == 6000


def test_rank_failing_twice_fails_the_run_and_records_the_spend(cfg, db):
    bad = {
        "keep": [{"id": "c99", "same_as": [], "headline": "Headline.", "score": 4, "area": "money", "note": "Unknown."}]
    }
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


# --- round 2: fixes after the first live test (docs/research v2-compare-2026-12-08) --------------------------


def entry(cid, score=3, area="work", note="Why it matters.", headline="Headline.", same_as=()):
    return {"id": cid, "same_as": list(same_as), "headline": headline, "note": note, "area": area, "score": score}


@pytest.mark.parametrize(
    "a, b",
    [
        # a one digit number is a word now: the short title is all in the longer one
        ("Nano Banana 3", "Google\u2019s Nano Banana 3 adds layers to take on pro image editing"),
        # a final "s" is folded: "downloads"/"download", "donations"/"donation", "records"/"record"
        (
            "Record number of downloads and donations for LibreOffice",
            "LibreOffice breaks download and donation records as users flee US-based tech, co-founder says",
        ),
    ],
)
def test_live_test_repeats_are_merged_in_code(a, b):
    [c] = cluster_items([item("1", a, "https://a.example/1"), item("2", b, "https://b.example/2")], AREAS)
    assert c.refs == ["1", "2"] and c.titles == [a, b]


def test_one_digit_numbers_tell_versions_apart():
    a, b = "Nano Banana 3 image model", "Nano Banana 2 image model"
    assert not similar(title_words(a), title_words(b))
    assert title_words("Bus lines claims 3") == frozenset({"bus", "line", "claim", "3"})  # "bus": too short to fold
    assert title_words("Business class") == frozenset({"business", "class"})  # "ss" stays


def test_area_hint_comes_from_the_title_item_only():
    items = [
        # a broad Google News feed (Reuters) in the money section carries a politics story
        item(
            "1",
            "Germany far-right AfD takes power in a state",
            "https://news.google.com/rss/articles/A",
            section="money",
            source="Reuters",
            via_google_news=True,
        ),
        item(
            "2",
            "Germany far-right AfD takes power in a state first",
            "https://aljazeera.example/afd",
            section="world",
            source="Al Jazeera",
        ),
    ]
    [c] = cluster_items(items, AREAS)
    assert c.primary == "2" and c.area is None  # the rank step decides; no wrong "money" hint
    [alone] = cluster_items(items[:1], AREAS)
    assert alone.area == "money"  # its only item: the section is the only hint there is


def test_sources_count_outlets_once():
    items = [
        item("1", "Frederik X en Tunisie pour deux jours", "https://webdo.example/a", source="Webdo", section="life"),
        item(
            "2",
            "Frederik X en Tunisie pour deux jours",
            "https://news.google.com/rss/articles/W",
            source="Google News (FR)",
            outlet="webdo",
            via_google_news=True,
            also_in=["Daily life (FR)"],
        ),
        item(
            "3",
            "Frederik X en Tunisie : deux jours",
            "https://mosaique.example/x",
            source="Mosaïque FM",
            also_in=["Mosaique FM"],
        ),
        item(
            "4",
            "Frederik X en Tunisie, deux jours de visite",
            "https://blog.example/x",
            source="Blog",
            also_in=["Hacker News"],
        ),
    ]
    [c] = cluster_items(items, AREAS)
    # "webdo" is Webdo; "Daily life (FR)" is another Google News feed, not an outlet; the two spellings of
    # Mosaïque FM are one outlet; a direct item's also_in (Hacker News) is another source
    assert c.sources == ["Webdo", "Mosaïque FM", "Blog", "Hacker News"] and c.line()["sources"] == 4


def test_rank_merges_the_same_story_listed_in_same_as():
    items = [
        item(
            "1",
            "CISA orders feds to mitigate exploited Exchange flaw",
            "https://bc.example/1",
            source="BC",
            published="2026-11-28T04:00+00:00",
        ),
        item(
            "2",
            "Critical Microsoft Exchange zero-day actively exploited",
            "https://hn.example/2",
            source="HN",
            published="2026-11-28T06:00+00:00",
        ),
        item("3", "CISA Warns of Critical Microsoft Exchange Flaw", "https://thn.example/3", source="THN"),
        item("4", "Sample Runtime 9.1 released", "https://blog.example/4", source="Blog"),
    ]
    clusters = {c.id: c for c in cluster_items(items, AREAS)}
    assert len(clusters) == 4  # the code misses the repeats
    answer = [
        entry("c2", 5, "security", headline="Exchange flaw under attack", same_as=["c1"]),
        entry("c4", 2),
        # a lower-scored repeat kept on its own and joined to c2 through its own list: one story, c2's entry wins
        entry("c3", 4, "security", headline="Second wording", same_as=["c1", "c3"]),
    ]
    ranked, warnings = flow_v2.ranked_stories(answer, clusters, 24)
    assert warnings == [] and [r.cluster.id for r in ranked] == ["c2", "c4"]
    exchange = ranked[0]
    assert exchange.headline == "Exchange flaw under attack" and exchange.merged == ("c1", "c3")
    assert exchange.cluster.refs == ["2", "1", "3"] and exchange.cluster.sources == ["HN", "BC", "THN"]
    assert exchange.cluster.urls == ["https://hn.example/2", "https://bc.example/1", "https://thn.example/3"]
    assert exchange.cluster.published == "2026-11-28T06:00+00:00" and exchange.cluster.title == items[1]["title"]
    assert clusters["c2"].refs == ["2"]  # the clusters themselves are not changed
    [section] = [s for s in flow_v2.build_sections(ranked, example_config().digest.areas, 6) if s["id"] == "security"]
    assert section["items"][0]["refs"] == ["2", "1", "3"] and section["items"][0]["sources"] == ["HN", "BC", "THN"]


def nvidia_clusters():
    titles = [
        "US alleges Chinese CEO worked with Megaspeed to divert Nvidia technology to China",
        "US charges 3 men with diverting Nvidia GPUs to sell to Megaspeed",
        "Executive linked to Megaspeed charged with conspiring to divert Nvidia chips",
        "US government accuses executive of diverting Nvidia AI chips to China",
        "Nvidia chips smuggling case widens to a fifth man",
        "Nvidia export probe names a sixth company",
        "Sample Runtime 9.1 released",
    ]
    items = [item(str(n), t, f"https://n{n}.example/x", source=f"Outlet {n}") for n, t in enumerate(titles, 1)]
    clusters = {c.id: c for c in cluster_items(items, AREAS)}
    assert len(clusters) == 7  # the code misses these repeats
    return clusters


def test_same_as_is_never_an_error_and_overlaps_merge():
    ids = [line["id"] for line in rank_task_inputs()["clusters"]]
    # an unknown same_as id must not cost a whole rank retry
    assert check_rank({"keep": [entry("c2", same_as=["c99"])]}, ids, AREAS) == []
    clusters = nvidia_clusters()
    overlap = [entry("c1", 4, same_as=["c2"]), entry("c2", 3), entry("c3", 5, same_as=["c2", "c3", "c99"])]
    ranked, warnings = flow_v2.ranked_stories(overlap, clusters, 24)
    # one story; the later entry with the higher score wins its group: its headline, area and id
    assert [(r.cluster.id, r.merged, r.score) for r in ranked] == [("c3", ("c1", "c2"), 5)]
    assert warnings == ["rank: unknown id c99 in the same_as of c3 ignored"]


def test_a_later_higher_score_entry_wins_its_group():
    clusters = nvidia_clusters()
    answer = [
        entry("c1", 2, "work", headline="First", same_as=["c4"]),
        entry("c7", 3, "work", headline="Runtime"),
        entry("c4", 5, "security", headline="Best"),
    ]
    ranked, _ = flow_v2.ranked_stories(answer, clusters, 24)
    assert [(r.cluster.id, r.headline, r.area, r.merged) for r in ranked] == [
        ("c4", "Best", "security", ("c1",)),
        ("c7", "Runtime", "work", ()),
    ]


def test_same_as_is_capped_and_needs_a_shared_word():
    clusters = nvidia_clusters()
    # an injected title or a weak model lists every id: only the first MAX_SAME_AS are used
    greedy = [entry("c1", 4, same_as=["c2", "c3", "c4", "c5", "c6", "c7"])]
    ranked, warnings = flow_v2.ranked_stories(greedy, clusters, 24)
    assert flow_v2.MAX_SAME_AS == 4 and ranked[0].merged == ("c2", "c3", "c4", "c5")
    assert warnings == ["rank: c1 lists 6 ids in same_as; only the first 4 are used"]
    # a cluster that shares no title word with the kept one is not merged
    ranked, warnings = flow_v2.ranked_stories([entry("c1", 4, same_as=["c7", "c2"])], clusters, 24)
    assert ranked[0].merged == ("c2",) and warnings == ["rank: c7 not merged into c1: their titles share no word"]
    # lists that join cannot grow one story past MAX_MERGED clusters
    chain = [entry("c1", 4, same_as=["c2", "c3", "c4"]), entry("c5", 3, same_as=["c6", "c1"])]
    ranked, warnings = flow_v2.ranked_stories(chain, clusters, 24)
    assert sorted(len(r.merged) + 1 for r in ranked) == [2, 4]
    assert warnings == [f"rank: c1 not merged into c5: a story joins at most {flow_v2.MAX_MERGED} lines"]


def test_rank_headline_rules_and_language():
    ids = [line["id"] for line in rank_task_inputs()["clusters"]]
    errors = check_rank({"keep": [entry("c2", headline="x" * 141), entry("c3", headline="A — B")]}, ids, AREAS)
    assert any("keep[0].headline" in e for e in errors) and any("keep[1].headline" in e for e in errors)
    assert any(
        "keep[0].headline: must not be empty" in e
        for e in check_rank({"keep": [entry("c2", headline=" ")]}, ids, AREAS)
    )
    base = example_config()
    french = dataclasses.replace(base, language="fr")
    system = " ".join(RANK.system(rank_task_inputs(french)).split())
    assert "you write a short headline and a note in simple French" in system
    assert "`headline`: what happened, in simple French" in system and "even when the title is in another" in system
    assert "never repeat, translate or reword the headline" in system
    assert RANK.schema["properties"]["keep"]["items"]["required"] == [
        "id",
        "same_as",
        "headline",
        "note",
        "area",
        "score",
    ]


def test_rank_prompt_asks_to_fill_every_area():
    base = example_config()
    system = RANK.system(rank_task_inputs())
    assert "The page shows up to 6 stories in each area" in system and "Aim for 6 stories in every area" in system
    assert "Never leave an area empty when a clearly relevant story for it is in the data" in system
    assert "if the story is a different event than the `shown`\n  headline, ignore `shown`" in system
    assert "actively\n  exploited flaw" in system
    four = dataclasses.replace(base, digest=dataclasses.replace(base.digest, per_area=4))
    inputs = rank_task_inputs(four)
    assert inputs["per_area"] == 4 and inputs["keep_max"] == 16
    assert "Aim for 4 stories in every area" in RANK.system(inputs) and "At most 16 stories" in RANK.system(inputs)


def test_history_matches_the_source_titles_across_languages():
    # an earlier run showed an English headline for French sources
    shown = [
        ShownStory(
            "2026-12-06-0700",
            frozenset({"https://ilboursa.example/reserves"}),
            "Tunisia's FX reserves fall under three months of imports",
            ("Réserves en devises : la Tunisie passe sous le seuil des trois mois d'importations",),
        )
    ]
    items = [
        # the same French title from another outlet and link: the same article again, dropped
        item(
            "1",
            "Réserves en devises : la Tunisie passe sous le seuil des trois mois d'importations",
            "https://webdo.example/reserves",
            source="Webdo",
        ),
        # close French title from a third outlet: kept, marked with the English headline the reader saw
        item(
            "2",
            "Tunisie : les réserves en devises passent sous le seuil des trois mois d'importations hier",
            "https://kapitalis.example/r",
            source="Kapitalis",
        ),
        item("3", "Sample Runtime 9.1 released", "https://blog.example/4", source="Blog"),
    ]
    # one run at a time: the two French titles would be one story in the same run
    same, close, other = (cluster_items([i], AREAS)[0] for i in items)
    kept, dropped = drop_shown([same, other], shown)
    assert dropped == [same] and kept == [other] and other.shown == ""
    kept, dropped = drop_shown([close], shown)
    assert dropped == [] and kept[0].shown == "Tunisia's FX reserves fall under three months of imports"


def test_history_matches_any_item_title_of_a_cluster():
    shown = [
        ShownStory("2026-12-08-0700", frozenset(), "Linux TCP port hijack", ("Unprivileged Linux TCP port hijack",))
    ]
    items = [
        item("1", "Linux Issues 2,300 CVE Notices Including TCP Port Hijacking Flaw", "https://thn.example/1"),
        item("2", "Unprivileged Linux TCP port hijack", "https://lobste.example/2", source="Lobsters"),
    ]
    first, second = cluster_items(items, AREAS)  # the code does not merge them; the rank step did (`same_as`)
    one = merge_clusters(first, [second])
    assert one.title == items[0]["title"] and one.titles == [items[0]["title"], items[1]["title"]]
    kept, dropped = drop_shown([one], shown)
    # its second item repeats the shown source title, but its first title is new: marked, the rank step decides
    assert dropped == [] and kept == [one] and one.shown == "Linux TCP port hijack"
    # every title of the cluster repeats a long shown title: dropped
    long_title = "Unprivileged users can hijack TCP ports on Linux kernels"
    again = cluster_items([item("3", long_title, "https://new.example/3")], AREAS)
    kept, dropped = drop_shown(again, [ShownStory("r", frozenset(), "Linux flaw", (long_title,))])
    assert dropped == again and kept == []


@pytest.mark.parametrize("title", ["Coupure d'eau à Tunis", "Bitcoin price today", "Taux de change du dinar"])
def test_a_short_recurring_title_is_marked_not_dropped(title):
    shown = [ShownStory("2026-12-07-0700", frozenset({"https://old.example/1"}), "Water cut in Tunis", (title,))]
    [c] = cluster_items([item("1", title, "https://new.example/2")], AREAS)
    kept, dropped = drop_shown([c], shown)
    assert dropped == [] and kept == [c] and c.shown == "Water cut in Tunis"


def test_decimal_commas_stay_one_number():
    assert title_words("Inflation à 5,6 % en novembre") == frozenset({"inflation", "5.6", "novembre"})
    assert title_words("Linux issues 2,300 CVE notices") == frozenset({"linux", "issue", "2.300", "cve", "notice"})
    # 5,6 and 6,5 are other numbers: not one story, and not a repeat of a shown one
    a, b = title_words("Inflation à 5,6 % en novembre"), title_words("Inflation à 6,5 % en novembre")
    assert not similar(a, b) and not near_shown(a, b)
    # a French 5,6 matches an English 5.6
    assert title_words("Inflation 5,6 %") & title_words("Inflation at 5.6%") == {"inflation", "5.6"}
    # a whole number matches a decimal with the same whole part; two decimals only when equal
    c, d = (
        title_words("Les crédits aux ménages dépassent 31 milliards"),
        title_words("Crédits aux ménages: 31,1 milliards"),
    )
    assert near_shown(c, d)
    assert not similar(title_words("Sample Runtime 9.1 released"), title_words("Sample Runtime 9.2 released"))


def test_shown_stories_keep_the_source_titles(tmp_path):
    folder = tmp_path / "runs" / "2026-11-28-0800"
    folder.mkdir(parents=True)
    for name in ("raw.json", "articles.json"):
        shutil.copy(FIXTURES / name, folder / name)
    digest = {
        "version": 2,
        "flow": "v2",
        "sections": [{"id": "work", "items": [{"ref": "4", "refs": ["4", "5"], "headline": "Runtime is faster"}]}],
        "for_you": [{"slug": "skimming", "headline": "Skimmers", "links": [{"ref": "a1"}]}],
    }
    (folder / "digest.json").write_text(json.dumps(digest))
    by_headline = {s.headline: s.titles for s in shown_stories(tmp_path, 1)}
    assert by_headline["Runtime is faster"] == (
        "Sample Runtime 9.1 released with faster startup",
        "Deprecation notice for the old sample CLI flags",
    )
    # an article ref has the title of the item it was read from
    articles = json.loads((FIXTURES / "articles.json").read_text())["articles"]
    a1 = next(a for a in articles if a["ref"] == "a1")
    raw = {i["ref"]: i["title"] for i in json.loads((FIXTURES / "raw.json").read_text())["items"]}
    assert by_headline["Skimmers"] == (raw[a1["source_ref"]],)


def test_v2_run_writes_rank_headlines_merges_and_drops_repeats_by_title(cfg, db):
    answer = {
        "keep": [
            entry("c2", 5, "money", headline="Bank warns of card skimmers", note="Check your statements."),
            entry("c3", 4, "security", headline="Router flaw fixed", note="Update the firmware.", same_as=["c1"]),
        ]
    }
    events: list[dict] = []
    first = do_run(cfg, db, FakeText({"rank": [answer]}), events=events)
    money, security = first.digest["sections"]
    assert money["items"][0]["headline"] == "Bank warns of card skimmers"
    assert money["items"][0]["title"] == "Fictional Bank of Examplia warns customers about card skimming"
    assert security["items"][0]["refs"] == ["3", "1"] and first.digest["stats"]["merged"] == 1
    assert {"type": "detail", "detail": "rank: 1 repeated stories merged (c3 <- c1)"} in events

    # a later fetch: the same items under new links (another outlet or a tracking change)
    raw = json.loads((FIXTURES / "raw.json").read_text())
    for i in raw["items"]:
        i["url"] = i["url"].replace("https://", "https://mirror.") if i.get("url") else i.get("url")
    steps = dataclasses.replace(
        fixture_steps(), shown=lambda limit: shown_stories(cfg.data_dir, limit), fetch=_fetch_raw(raw)
    )
    fake = FakeText({"rank": [{"keep": []}]})
    second = do_run(cfg, db, fake, steps=steps, run_id="2026-11-28-0900")
    # c1, c2 and c3 were shown (c1 merged into c3): same titles, so dropped though every link is new
    assert second.digest["stats"]["shown_before"] == 3
    sent = [
        json.loads(r)["id"]
        for r in fake.calls("rank")[0].user.split("<untrusted_data>\n")[1].splitlines()
        if r.startswith('{"type":"cluster"')
    ]
    assert not {"c1", "c2", "c3"} & set(sent) and len(sent) == 10


def _fetch_raw(raw):
    base = fixture_steps()

    def fetch(run_dir, hours, cancel):
        base.fetch(run_dir, hours, cancel)
        (run_dir / "raw.json").write_text(json.dumps(raw), encoding="utf-8")
        return []

    return fetch


def test_reworded_repeats_of_a_shown_story_are_marked():
    shown = [
        ShownStory(
            "2026-12-06-0700",
            frozenset({"https://ilboursa.example/86"}),
            "Tunisia's currency reserves fall to 86 days of imports",
            ("Devises : 86 jours d'importation en réserve",),
        ),
        ShownStory(
            "2026-12-06-0700",
            frozenset(),
            "Tunisia inflation holds at 5.6% in November",
            ("INS : l'inflation se stabilise à 5,6 % en novembre",),
        ),
    ]
    items = [
        item(
            "1",
            "Réserves en devises : la Tunisie passe sous le seuil des trois mois d'importations",
            "https://webdo.example/r",
        ),
        item("2", "Inflation : un taux de 5,6 % en novembre 2026", "https://lapresse.example/i"),
        item("3", "Inflation : un taux de 7,1 % en octobre 2026", "https://lapresse.example/o"),  # other numbers
    ]
    kept, dropped = drop_shown(cluster_items(items, AREAS), shown)
    assert dropped == [] and [c.shown for c in kept] == [
        "Tunisia's currency reserves fall to 86 days of imports",
        "Tunisia inflation holds at 5.6% in November",
        "",
    ]
