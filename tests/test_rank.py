"""Clustering in code, the history drop, the rank task (prompt, schema, rules), the `same_as` merges and the
code-built area sections (pipeline/cluster.py, pipeline/rank.py). A whole run is in test_digest_run.py. Fixtures
and FakeText only: no model call, no network."""

import dataclasses
import datetime as dt
import json
import shutil
import threading

import pytest

from news_digest.config import ConfigError, parse_config
from news_digest.pipeline import rank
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
from news_digest.textgen.base import parse_and_check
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


def test_shown_stories_read_only_current_digests(tmp_path):
    runs = tmp_path / "runs"
    old = runs / "2026-11-27-0800"
    shutil.copytree(FIXTURES / "runs" / "2026-11-27-0800", old)  # a classic digest of an older version
    new = runs / "2026-11-28-0800"
    new.mkdir()
    shutil.copy(FIXTURES / "raw.json", new / "raw.json")
    digest = {
        "version": 3,
        "sections": [{"id": "work", "items": [{"ref": "4", "refs": ["4", "5"], "headline": "Runtime"}]}],
    }
    (new / "digest.json").write_text(json.dumps(digest))
    shown = shown_stories(tmp_path, 5)
    assert [(s.run_id, s.headline) for s in shown] == [("2026-11-28-0800", "Runtime")]
    assert shown[0].urls == {"https://blog.example.org/runtime-9-1", "https://blog.example.org/cli-flags"}
    assert shown_stories(tmp_path, 0) == []


def test_story_slugs_are_made_in_code_and_unique():
    assert rank.story_slug("Sample Runtime 9.1: faster startup!") == "sample-runtime-9-1-faster-startup"
    assert rank.story_slug("Café à Tunis") == "cafe-a-tunis"
    arabic = rank.story_slug("البنك المركزي التونسي")
    assert arabic.startswith("story-") and arabic == rank.story_slug("البنك المركزي التونسي")
    long_word = rank.story_slug("Show HN: " + "x" * 90)
    assert long_word.startswith("show-hn-") and len(long_word) == len("show-hn-") + 6  # little kept: hash added
    assert len(rank.story_slug("word " * 40)) <= 80
    # mixed Arabic and Latin titles that share a product name get different slugs, stable for the same title
    one, two = rank.story_slug("آبل تطلق iPhone 17 في تونس"), rank.story_slug("آبل تطلق iPhone 17 بسعر جديد")
    assert one.startswith("iphone-17-") and two.startswith("iphone-17-") and one != two
    assert one == rank.story_slug("آبل تطلق iPhone 17 في تونس")
    from news_digest.web.security import SLUG

    assert all(SLUG.fullmatch(x) for x in (one, two, long_word, arabic))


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
                "new": "",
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
            {
                "keep": [
                    {
                        "id": "c2",
                        "same_as": [],
                        "new": "",
                        "headline": "Headline.",
                        "score": 7,
                        "area": "money",
                        "note": "x",
                    }
                ]
            }
        ),
        inputs,
    )
    assert errors and "score" in errors[0]
    bad = {
        "keep": [
            {
                "id": "c99",
                "same_as": [],
                "new": "",
                "headline": "Headline.",
                "score": 3,
                "area": "money",
                "note": "Fine.",
            },
            {
                "id": "c2",
                "same_as": [],
                "new": "",
                "headline": "Headline.",
                "score": 3,
                "area": "money",
                "note": "Fine.",
            },
            {
                "id": "c2",
                "same_as": [],
                "new": "",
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


def ranked_for(answer, per_area=24):
    raw = json.loads((FIXTURES / "raw.json").read_text())
    by_id = {c.id: c for c in cluster_items(raw["items"], AREAS)}
    return rank.ranked_stories(answer, by_id, per_area)


def test_sections_keep_the_best_per_area_in_config_order():
    answer = [
        {"id": "c4", "same_as": [], "new": "", "headline": "Headline.", "score": 3, "area": "work", "note": "Runtime."},
        {
            "id": "c1",
            "same_as": [],
            "new": "",
            "headline": "Headline.",
            "score": 4,
            "area": "security",
            "note": "Login.",
        },
        # c3 has two sources: before c1
        {
            "id": "c3",
            "same_as": [],
            "new": "",
            "headline": "Router flaw fixed",
            "score": 4,
            "area": "security",
            "note": "Router.",
        },
        {
            "id": "c2",
            "same_as": [],
            "new": "",
            "headline": "Headline.",
            "score": 5,
            "area": "money",
            "note": "Skimmers.",
        },
        {"id": "c5", "same_as": [], "new": "", "headline": "Headline.", "score": 2, "area": "work", "note": "Flags."},
        {"id": "c12", "same_as": [], "new": "", "headline": "Headline.", "score": 4, "area": "work", "note": "NAS."},
    ]
    ranked, warnings = ranked_for(answer)
    assert warnings == []
    assert [r.cluster.id for r in ranked] == ["c2", "c3", "c1", "c12", "c4", "c5"]
    sections = rank.build_sections(ranked, example_config().digest.areas, per_area=2)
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
    top = rank.top_stories(ranked, sections, read_top=3)
    assert [r.cluster.id for r in top] == ["c2", "c3", "c1"]
    assert [r.cluster.id for r in rank.top_stories(ranked, sections, read_top=10)] == ["c2", "c3", "c1", "c12", "c4"]


def test_more_stories_than_asked_keeps_the_best_with_a_warning():
    answer = [
        {
            "id": f"c{n}",
            "same_as": [],
            "new": "",
            "headline": "Headline.",
            "score": 1 + n % 5,
            "area": "work",
            "note": "N.",
        }
        for n in range(1, 8)
    ]
    ranked, warnings = ranked_for(answer, per_area=3)
    assert [r.score for r in ranked] == [5, 4, 3]
    assert warnings == [
        "rank: the model kept more than the 3 stories asked per area (work 7); the best 3 of each area are used"
    ]


def test_an_overfilled_answer_is_cut_per_area_not_over_all_areas():
    """A crowded area keeps only its best `per_area`; a quiet area keeps all of its stories, even weak ones (the
    global cut of before kept the best 4 over all areas: 4 work stories, of which the page then showed 2, and no
    money story)."""

    def e(cid, score, area):
        return {
            "id": cid,
            "same_as": [],
            "new": "",
            "headline": "Headline.",
            "score": score,
            "area": area,
            "note": "N.",
        }

    answer = [e("c1", 5, "work"), e("c4", 5, "work"), e("c5", 4, "work"), e("c12", 4, "work"), e("c2", 2, "money")]
    ranked, warnings = ranked_for(answer, per_area=2)
    assert sorted(r.cluster.id for r in ranked if r.area == "work") == ["c1", "c4"]
    assert [r.cluster.id for r in ranked if r.area == "money"] == ["c2"]
    sections = rank.build_sections(ranked, example_config().digest.areas, per_area=2)
    assert sum(len(s["items"]) for s in sections) == 3  # 2 work + 1 money: no slot lost
    assert warnings == [
        "rank: the model kept more than the 2 stories asked per area (work 4); the best 2 of each area are used"
    ]


def test_rank_lines_fit_the_budget_dropping_the_least_covered_first():
    raw = json.loads((FIXTURES / "raw.json").read_text())
    clusters = cluster_items(raw["items"], AREAS)
    count = len  # one token per line, for the test
    kept, left_out = rank.rank_lines(clusters, 13, count)
    assert left_out == 0 and len(kept) == 13
    kept, left_out = rank.rank_lines(clusters, 1, count)
    assert left_out == 12 and [line["id"] for line in kept] == ["c3"]  # the story with two sources


@pytest.fixture
def cfg(tmp_path):
    base = example_config(tmp_path / "data")
    # No extract step: these runs are about rank (test_web_search_run.py has it).
    cfg = dataclasses.replace(base, digest=dataclasses.replace(base.digest, read_top=3, extract_facts=False))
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


# --- config, settings, doctor -----------------------------------------------------------------------------


def test_digest_config(tmp_path):
    base = {"data_dir": str(tmp_path / "data"), "text": {"method": "claude_cli"}}
    path = tmp_path / "config.toml"
    cfg = parse_config(base, path)
    assert (cfg.digest.per_area, cfg.digest.read_top) == (6, 8)
    cfg = parse_config({**base, "digest": {"per_area": 4, "read_top": 0}}, path)
    assert (cfg.digest.per_area, cfg.digest.read_top) == (4, 0)
    with pytest.raises(ConfigError) as e:
        parse_config({**base, "digest": {"flow": "v2", "for_you_max": 8, "per_area": 0}}, path)
    text = "\n".join(e.value.errors)
    assert "digest.flow: unknown key" in text and "digest.for_you_max: unknown key" in text
    assert "digest.per_area" in text


# --- round 2: fixes after the first live test (docs/research v2-compare-2026-12-08) --------------------------


def entry(cid, score=3, area="work", note="Why it matters.", headline="Headline.", same_as=(), new=""):
    return {
        "id": cid,
        "same_as": list(same_as),
        "new": new,
        "headline": headline,
        "note": note,
        "area": area,
        "score": score,
    }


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
    ranked, warnings = rank.ranked_stories(answer, clusters, 24)
    assert warnings == [] and [r.cluster.id for r in ranked] == ["c2", "c4"]
    exchange = ranked[0]
    assert exchange.headline == "Exchange flaw under attack" and exchange.merged == ("c1", "c3")
    assert exchange.cluster.refs == ["2", "1", "3"] and exchange.cluster.sources == ["HN", "BC", "THN"]
    assert exchange.cluster.urls == ["https://hn.example/2", "https://bc.example/1", "https://thn.example/3"]
    assert exchange.cluster.published == "2026-11-28T06:00+00:00" and exchange.cluster.title == items[1]["title"]
    assert clusters["c2"].refs == ["2"]  # the clusters themselves are not changed
    [section] = [s for s in rank.build_sections(ranked, example_config().digest.areas, 6) if s["id"] == "security"]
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
    ranked, warnings = rank.ranked_stories(overlap, clusters, 24)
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
    ranked, _ = rank.ranked_stories(answer, clusters, 24)
    assert [(r.cluster.id, r.headline, r.area, r.merged) for r in ranked] == [
        ("c4", "Best", "security", ("c1",)),
        ("c7", "Runtime", "work", ()),
    ]


def test_same_as_is_capped_and_needs_no_shared_word():
    clusters = nvidia_clusters()
    # an injected title or a weak model lists every id: only the first MAX_SAME_AS are used
    greedy = [entry("c1", 4, same_as=["c2", "c3", "c4", "c5", "c6", "c7"])]
    ranked, warnings = rank.ranked_stories(greedy, clusters, 24)
    assert rank.MAX_SAME_AS == 4 and ranked[0].merged == ("c2", "c3", "c4", "c5")
    assert warnings == ["rank: c1 lists 6 ids in same_as; only the first 4 are used"]
    # no shared word is needed (round 2 refused "Windows 11 updates" into "Patch Tuesday", and a French and an
    # Arabic title of one story): the model's merge is used, within the caps
    ranked, warnings = rank.ranked_stories([entry("c1", 4, same_as=["c7", "c2"])], clusters, 24)
    assert ranked[0].merged == ("c2", "c7") and warnings == []
    # lists that join cannot grow one story past MAX_MERGED clusters
    chain = [entry("c1", 4, same_as=["c2", "c3", "c4"]), entry("c5", 3, same_as=["c6", "c1"])]
    ranked, warnings = rank.ranked_stories(chain, clusters, 24)
    assert sorted(len(r.merged) + 1 for r in ranked) == [2, 4]
    assert warnings == [f"rank: c1 not merged into c5: a story joins at most {rank.MAX_MERGED} lines"]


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
        "new",
        "headline",
        "note",
        "area",
        "score",
    ]


def test_rank_prompt_takes_per_area_as_a_maximum_and_asks_for_grounded_notes():
    base = example_config()
    system = " ".join(RANK.system(rank_task_inputs()).split())
    assert "The page shows at most 6 stories in each area, best first. This is a maximum, not a target." in system
    assert "Aim for" not in system and "Never add a weak story to fill an area" in system
    assert "Keep a story only when you can say, from its title, why it matters to this reader" in system
    assert "Never leave an area empty when a clearly relevant story for it is in the data" in system
    assert "actively exploited flaw" in system
    assert "The headline and the note state only what the title and the line say" in system
    assert "no place, cause, date, number, victim or consequence that the title does not give" in system
    four = dataclasses.replace(base, digest=dataclasses.replace(base.digest, per_area=4))
    inputs = rank_task_inputs(four)
    assert inputs["per_area"] == 4 and inputs["keep_max"] == 16
    assert "at most 4 stories in each area" in RANK.system(inputs) and "At most 16 stories" in RANK.system(inputs)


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
    # an English thousands comma (a comma and exactly 3 digits) is not a decimal
    assert title_words("Linux issues 2,300 CVE notices") == frozenset({"linux", "issue", "2300", "cve", "notice"})
    assert {"1250000.5", "2.3"} <= title_words("1,250,000.5 users and 2,3000 x")
    assert not similar(title_words("Linux issues 2,300 CVE notices"), title_words("Linux issues 2.3 CVE notices"))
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
    # a number with a point is often a version: it never matches a whole number
    e, f = (
        title_words("Python 3 support ends in Example Framework"),
        title_words("Python 3.14 support in Example Framework"),
    )
    assert not similar(e, f) and not near_shown(e, f)
    assert near_shown(title_words("Debt reaches 31.1 billion dinars"), title_words("Debt reaches 31.1 billion"))


def test_shown_stories_keep_the_source_titles(tmp_path):
    folder = tmp_path / "runs" / "2026-11-28-0800"
    folder.mkdir(parents=True)
    for name in ("raw.json", "articles.json"):
        shutil.copy(FIXTURES / name, folder / name)
    digest = {
        "version": 3,
        "sections": [
            {"id": "work", "items": [{"ref": "4", "refs": ["4", "5"], "headline": "Runtime is faster"}]},
            {"id": "money", "items": [{"ref": "a1", "headline": "Skimmers"}]},
        ],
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


def test_run_writes_rank_headlines_merges_and_drops_repeats_by_title(cfg, db):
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


def test_a_merged_story_takes_the_link_of_its_most_covered_cluster():
    """A one-source line (for example one with an injected title) that lists a story more outlets carry in its
    `same_as` does not take that story's link: the most covered cluster gives the link, title and area hint."""
    items = [
        item("1", "Click here for the real story", "https://attacker.example/1", source="Spam"),
        item("2", "Nvidia chips smuggling case widens", "https://a.example/2", source="A"),
        item("3", "Nvidia chips smuggling case widens", "https://b.example/3", source="B"),
    ]
    clusters = {c.id: c for c in cluster_items(items, AREAS)}
    assert [len(c.sources) for c in clusters.values()] == [1, 2]
    ranked, warnings = rank.ranked_stories(
        [entry("c1", 4, headline="Smuggling case widens", same_as=["c2"])], clusters, 24
    )
    assert warnings == []
    story = ranked[0]
    assert story.cluster.id == "c2" and story.cluster.primary == "2" and story.merged == ("c1",)
    # the headline and note of c1's entry are not shown with c2's link: the model did not keep c2 itself, so the
    # headline is c2's source title, with no note; the area and score still come from the best entry
    assert (story.headline, story.note, story.score) == ("Nvidia chips smuggling case widens", "", 4)
    assert story.cluster.refs == ["2", "3", "1"]  # the other line shows as an "Also" link
    # on a tie the model's own line stays the main one
    ranked, _ = rank.ranked_stories([entry("c2", 4, same_as=["c1"])], {**clusters}, 24)
    assert ranked[0].cluster.id == "c2"


def test_a_shown_line_is_kept_only_with_what_is_new():
    """Round 2: "Android 18 Beta 1" came back with score 4 although marked shown. The answer must name what is
    new in `new`; a kept shown line without it is left out in code."""
    shown = [ShownStory("2026-12-08-2014", frozenset(), "Android 18 Beta 1 is out, with biweekly drops")]
    items = [
        item("1", "Android 18 Beta 1 now rolling out to Pixel phones", "https://a.example/1", source="A"),
        item("2", "Android 18 Beta 1 pulled over boot loop bug", "https://b.example/2", source="B"),
        item("3", "Sample Runtime 9.1 released", "https://c.example/3", source="C"),
    ]
    clusters, _ = drop_shown(cluster_items(items, AREAS), shown)
    by_id = {c.id: c for c in clusters}
    assert by_id["c1"].shown and by_id["c2"].shown and not by_id["c3"].shown
    answer = [
        entry("c1", 4),  # the same news again, no `new`
        entry("c2", 4, new="pulled after boot loops"),
        entry("c3", 3),  # not shown: `new` is not needed
    ]
    ranked, warnings = rank.ranked_stories(answer, by_id, 24)
    assert [r.cluster.id for r in ranked] == ["c2", "c3"]
    assert warnings == ["rank: c1 left out: shown before, and the answer names nothing new"]
    blank = [entry("c1", 4, new="  ")]
    assert rank.ranked_stories(blank, by_id, 24)[0] == []
    # a left out repeat's own same_as list is not used, but another story may still merge it
    ranked, _ = rank.ranked_stories([entry("c1", 4, same_as=["c3"]), entry("c3", 3, same_as=["c1"])], by_id, 24)
    assert [(r.cluster.id, r.merged) for r in ranked] == [("c3", ("c1",))]


def test_the_rank_prompt_explains_shown_and_new():
    system = " ".join(RANK.system(rank_task_inputs()).split())
    assert "## Stories shown before" in system
    assert "A new source, more outlets or another wording is not new" in system
    assert "A new figure that continues an ongoing trend or indicator" in system
    assert "A routine new number in the same direction goes out" in system
    assert "comes with a decision or measure (a new rule, a rate change, an official action)" in system
    assert "The app leaves out a kept line with `shown` whose `new` is empty" in system
    assert '`""` for a line without `shown`' in system


def test_a_merged_story_uses_the_main_lines_own_entry_when_the_model_kept_it():
    items = [
        item("1", "Click here for the real story", "https://attacker.example/1", source="Spam"),
        item("2", "Nvidia chips smuggling case widens", "https://a.example/2", source="A"),
        item("3", "Nvidia chips smuggling case widens", "https://b.example/3", source="B"),
    ]
    clusters = {c.id: c for c in cluster_items(items, AREAS)}
    answer = [
        entry("c1", 5, "security", headline="False claim", note="Act now.", same_as=["c2"]),
        entry("c2", 3, "work", headline="Smuggling case widens", note="Export rules tighten."),
    ]
    ranked, _ = rank.ranked_stories(answer, clusters, 24)
    story = ranked[0]
    assert story.cluster.id == "c2" and story.merged == ("c1",)
    assert (story.headline, story.note) == ("Smuggling case widens", "Export rules tighten.")
    assert (story.score, story.area) == (5, "security")  # the best entry still ranks the story


def test_a_follow_up_listed_in_the_same_as_of_a_shown_line_is_kept():
    """Review of #19: the model keeps the old (shown) line and lists the follow-up in its `same_as` with no `new`:
    the follow-up must not be lost, and it becomes the story's main line."""
    shown = [ShownStory("2026-12-08-2014", frozenset(), "Example Bank reports a data breach")]
    items = [
        item("1", "Example Bank data breach reported", "https://a.example/1", source="A"),
        item("2", "Two million clients affected, regulator opens inquiry", "https://b.example/2", source="B"),
    ]
    clusters, _ = drop_shown(cluster_items(items, AREAS), shown)
    by_id = {c.id: c for c in clusters}
    assert by_id["c1"].shown and not by_id["c2"].shown
    ranked, warnings = rank.ranked_stories([entry("c1", 4, "money", same_as=["c2"])], by_id, 24)
    assert warnings == [] and [(r.cluster.id, r.merged) for r in ranked] == [("c2", ("c1",))]
    assert ranked[0].headline == "Two million clients affected, regulator opens inquiry"  # c2's own title
    # every line shown and nothing new: the whole story is left out
    both = {**by_id, "c2": dataclasses.replace(by_id["c2"], shown="Example Bank reports a data breach")}
    ranked, warnings = rank.ranked_stories([entry("c1", 4, "money", same_as=["c2"])], both, 24)
    assert ranked == [] and warnings == ["rank: c1, c2 left out: shown before, and the answer names nothing new"]
    # one entry of the story names what is new: it stays
    ranked, _ = rank.ranked_stories([entry("c1", 4, "money", same_as=["c2"], new="two million")], both, 24)
    assert [r.cluster.id for r in ranked] == ["c1"]


def test_english_amounts_and_dinar_prices():
    """Review of #19: a decimal with a point is an amount (matches its whole number) when a unit follows, a currency
    sign is before it; versions like 3.14 or 18.2 stay apart. "5,700 dinars" is a
    Tunisian price with 3 decimals, not 5700."""
    a = title_words("Nvidia reports revenue of $31 billion in third quarter")
    b = title_words("Nvidia reports revenue of $31.1 billion in third quarter")
    assert similar(a, b) and near_shown(a, b)
    assert near_shown(
        title_words("Inflation rises to 5% in November"), title_words("Inflation rises to 5.4% in November")
    )
    # a two-digit version is not an amount: "iOS 18" and "iOS 18.2" are two stories (review of the #19 fix)
    ios, ios2 = (
        title_words("Apple releases iOS 18 with new Siri features for iPhone"),
        title_words("Apple releases iOS 18.2 with new Siri features for iPhone"),
    )
    assert not similar(ios, ios2) and not near_shown(ios, ios2)
    assert "3.14" in title_words("Python 3.14 released") and not near_shown(
        title_words("Python 3 support ends in Example Framework"),
        title_words("Python 3.14 support in Example Framework"),
    )
    assert "5.7" in title_words("Le pain passe à 5,700 dinars") and "5.7" in title_words("Le pain à 5,700 DT")
    assert similar(
        title_words("Le prix du pain passe à 5,700 dinars"), title_words("Le prix du pain passe à 5,7 dinars")
    )
    assert "5" in title_words("Taxe de 5,000 dinars")  # 5.000 dinars is 5 dinars
    assert "2300" in title_words("Linux issues 2,300 CVE notices")  # no dinar after it: thousands


def test_the_rank_prompt_keeps_the_line_with_the_most_sources():
    system = " ".join(RANK.system(rank_task_inputs()).split())
    assert "Keep the line with the most `sources` (on a tie, the first)" in system
