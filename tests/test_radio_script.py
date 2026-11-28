"""radio_script: section plan, prompts, checks and the retry (radio/script.py, textgen/tasks.py)."""

import datetime as dt
import json
import re
import threading
from dataclasses import replace

import pytest

from news_digest.config import Area, RadioConfig, TextConfig
from news_digest.radio import script
from news_digest.radio.script import (
    PlanSection,
    build_plan,
    check_script,
    diacritics_ratio,
    merge_to_fit,
    provider_section_limit,
    section_text,
)
from news_digest.store import db
from news_digest.textgen.base import InvalidOutput, generate
from news_digest.textgen.fake import FakeText
from news_digest.textgen.tasks import RADIO_SCRIPT, load_prompt
from news_digest.tts.base import ConfigError, RequestRejected, TooLong
from news_digest.tts.cache import TtsCache
from news_digest.tts.fake import FakeTTS
from news_digest.tts.openai_compat import MAX_INPUT_CHARS, OpenAICompatTts
from tests.digest_helpers import FIXTURES, example_config, load

SAMPLE = FIXTURES / "radio" / "script_ar.sample.json"
AREAS = [
    Area("life", "Daily life"),
    Area("money", "Money"),
    Area("work", "Work"),
    Area("security", "Security"),
    Area("stack", "Tech stack"),
]
ARABIC = RadioConfig(language="ar", script_rules="msa-tunisia")
PLAIN = RadioConfig(language="en", script_rules="plain")
DIACRITICS = re.compile(r"[\u064b-\u065f\u0670]")


def no_limit(text: str) -> None:
    return None


def plan_of(*ids: str) -> list[PlanSection]:
    return [PlanSection(i, i, (i,)) for i in ids]


def item(headline: str, note: str | None = None) -> dict:
    return {"headline": headline, "ref": "1", "status": None, "note": note, "slug": None}


def story(area: str, status: str, headline: str) -> dict:
    return {
        "slug": "s",
        "area": area,
        "status": status,
        "headline": headline,
        "summary": "Summary.",
        "impact": "Impact.",
        "action": None,
        "links": [{"label": "Example News", "ref": "a1", "thread": False}],
        "basis": "Read: Example News article",
        "previous": None,
    }


def digest_with(sizes: dict[str, int], act: bool = True, also: int = 0) -> dict:
    """A digest whose area sections have one item of `sizes[area]` characters."""
    sections = [{"id": a, "items": [item("x" * n)]} for a, n in sizes.items()]
    sections.append({"id": "forums", "items": [item("A forum post")]})
    sections.append({"id": "also", "items": [item("y" * also)] if also else []})
    for_you = [story("security", "act", "Act now story")] if act else []
    return {"overview": "Overview.", "for_you": for_you, "sections": sections}


def ids(plan) -> list[str]:
    return [p.id for p in plan]


def script_for(plan, text: str = "Hello there.") -> dict:
    return {"sections": [{"id": p.id, "lines": [{"speaker": "A", "text": text}]} for p in plan]}


def inputs(plan, radio=PLAIN, section_limit=no_limit) -> dict:
    return {"plan": plan, "radio": radio, "run_date": dt.date(2026, 11, 28), "section_limit": section_limit}


def strip_diacritics(text: str) -> str:
    return DIACRITICS.sub("", text)


# --- section plan ----------------------------------------------------------------------------------------------


def test_plan_of_the_fixture_digest():
    cfg = example_config()
    plan = build_plan(load(FIXTURES / "digest.v2.json"), cfg.digest.areas, 7)
    assert ids(plan) == ["intro", "act", "security", "work", "life", "world", "outro"]
    act = plan[1].entries
    assert [e["headline"] for e in act] == ["Fictional Bank of Examplia finds card skimmers on 12 machines"]
    work = [e["headline"] for e in plan[3].entries]
    assert work[0].startswith("Sample Runtime 9.1") and len(work) == 2  # the watch and know stories
    assert plan[0].entries[0]["type"] == "overview"


def test_plan_has_no_refs_urls_or_forums():
    digest = load(FIXTURES / "digest.v2.json")
    plan = build_plan(digest, example_config().digest.areas, 7)
    text = json.dumps([p.entries for p in plan], ensure_ascii=False)
    assert '"ref"' not in text and '"links"' not in text and '"slug"' not in text and "http" not in text
    forum_headlines = [i["headline"] for s in digest["sections"] if s["id"] == "forums" for i in s["items"]]
    assert forum_headlines and not any(h in text for h in forum_headlines)


def test_plan_skips_empty_parts():
    plan = build_plan({"overview": "", "for_you": [], "sections": [{"id": "money", "items": []}]}, AREAS, 7)
    assert ids(plan) == ["intro", "outro"]
    assert plan[0].entries == ()


def test_plan_follows_the_order_of_the_config_areas():
    digest = digest_with({"stack": 10, "money": 10, "life": 10}, act=False)
    assert ids(build_plan(digest, AREAS, 7)) == ["intro", "life", "money", "stack", "outro"]


def test_prototype_plan_merges_to_seven():
    # The prototype's day: five areas, act stories and world news; small work, security, stack and life sections.
    digest = digest_with({"life": 900, "money": 700, "work": 200, "security": 150, "stack": 120}, also=400)
    plan = build_plan(digest, AREAS, 7)
    assert ids(plan) == ["intro", "act", "life", "money", "work+security+stack", "world", "outro"]
    assert plan[4].titles == ("Work", "Security", "Tech stack")
    assert [e["headline"] for e in plan[4].entries] == ["x" * 200, "x" * 150, "x" * 120]  # order kept


def test_merge_picks_the_smallest_neighbouring_pair():
    digest = digest_with({"life": 100, "money": 900, "work": 900}, also=50)
    plan = build_plan(digest, AREAS, 6)
    # Pairs: life+money 1000, money+work 1800, work+world 950: work and world are the smallest.
    assert ids(plan) == ["intro", "act", "life", "money", "work+world", "outro"]


@pytest.mark.parametrize("max_sections", range(3, 12))
def test_plan_never_has_more_than_max_sections(max_sections):
    sizes = {"life": 300, "money": 50, "work": 700, "security": 20, "stack": 400}
    digest = digest_with(sizes, also=90)
    plan = build_plan(digest, AREAS, max_sections)
    assert len(plan) <= max_sections
    assert plan[0].id == "intro" and plan[-1].id == "outro"
    # Merging keeps the order: the parts read in the same order as the unmerged plan.
    full = build_plan(digest, AREAS, 20)
    assert [part for p in plan for part in p.id.split("+")] == ids(full)
    assert [e for p in plan for e in p.entries] == [e for p in full for e in p.entries]


def test_act_merges_only_when_nothing_else_is_left():
    plan = merge_to_fit(plan_of("intro", "act", "money", "outro"), 3)
    assert ids(plan) == ["intro", "act+money", "outro"]
    plan = merge_to_fit(plan_of("intro", "act", "money", "work", "outro"), 4)
    assert ids(plan) == ["intro", "act", "money+work", "outro"]


def test_plan_refuses_a_max_below_three():
    with pytest.raises(ValueError, match="at least 3"):
        build_plan(digest_with({"money": 10}), AREAS, 2)


# --- checks ----------------------------------------------------------------------------------------------------


def check(data, plan, radio=PLAIN, section_limit=no_limit):
    return check_script(
        data,
        plan,
        rules=radio.script_rules,
        min_diacritics_ratio=radio.min_diacritics_ratio,
        section_limit=section_limit,
    )


def sample() -> dict:
    return load(SAMPLE)


def sample_plan():
    return plan_of(*(s["id"] for s in sample()["sections"]))


def test_synthetic_arabic_sample_passes_every_check():
    data = sample()
    assert check(data, sample_plan(), ARABIC) == []
    for section in data["sections"]:
        assert diacritics_ratio(section_text(section)) >= ARABIC.min_diacritics_ratio


def test_section_ids_and_order_must_match_the_plan():
    plan = plan_of("intro", "act", "outro")
    data = script_for(plan)
    data["sections"][0], data["sections"][1] = data["sections"][1], data["sections"][0]
    [error] = check(data, plan)
    assert "intro, act, outro in this order, got act, intro, outro" in error
    data = script_for(plan_of("intro", "outro"))
    assert "got intro, outro" in check(data, plan)[0]


@pytest.mark.parametrize("digit", ["7", chr(0x0663), chr(0x06F5)])
def test_digits_are_refused(digit):
    plan = plan_of("intro", "outro")
    data = script_for(plan)
    data["sections"][1]["lines"].append({"speaker": "A", "text": f"Version {digit} is out."})
    [error] = check(data, plan)
    assert error.startswith("sections[1] (outro).lines[1].text: has digits") and digit in error


def test_empty_line_is_refused():
    plan = plan_of("intro", "outro")
    data = script_for(plan)
    data["sections"][0]["lines"][0]["text"] = "  "
    assert check(data, plan) == ["sections[0] (intro).lines[0].text: is empty"]


def test_arabic_without_diacritics_fails():
    data = sample()
    for line in data["sections"][1]["lines"]:
        line["text"] = strip_diacritics(line["text"])
    [error] = check(data, sample_plan(), ARABIC)
    assert error.startswith("sections[1] (act): only 0% of the Arabic letters carry a diacritic, at least 60%")


def test_diacritics_threshold_comes_from_config():
    data = sample()
    strict = replace(ARABIC, min_diacritics_ratio=0.95)
    assert len(check(data, sample_plan(), strict)) == len(data["sections"])
    assert check(data, sample_plan(), replace(ARABIC, min_diacritics_ratio=0.0)) == []


def test_diacritics_check_needs_arabic_text_and_only_runs_for_msa_tunisia():
    plan = plan_of("intro", "outro")
    data = script_for(plan, "Good evening.")
    assert check(data, plan, PLAIN) == []
    assert check(data, plan, ARABIC) == [
        "sections[0] (intro): has no Arabic text",
        "sections[1] (outro): has no Arabic text",
    ]
    undiacritized = sample()
    for s in undiacritized["sections"]:
        for line in s["lines"]:
            line["text"] = strip_diacritics(line["text"])
    assert check(undiacritized, sample_plan(), replace(ARABIC, script_rules="plain")) == []


def test_diacritics_ratio():
    assert diacritics_ratio("abc") is None
    assert diacritics_ratio("كتب") == 0.0
    assert diacritics_ratio("كَتَبَ") == 1.0
    assert diacritics_ratio("كَتب") == pytest.approx(1 / 3)
    assert diacritics_ratio("هٰذَا") == pytest.approx(2 / 3)  # superscript alef counts; the last alef has none
    assert diacritics_ratio("مُدَرِّسٌ") == 1.0  # shadda then kasra on one letter
    assert diacritics_ratio("كـَتَبَ") == pytest.approx(2 / 3)  # tatweel is not a letter, and it hides the mark


@pytest.fixture
def tts(tmp_path):
    conn = db.connect(tmp_path / db.DB_NAME)
    common = {"conn": conn, "cache": TtsCache(tmp_path / "cache"), "daily_request_cap": 10, "quota_reset": "UTC"}
    yield common
    conn.close()


class NoHttp:
    def request(self, *args, **kwargs):
        raise AssertionError("the limit check must not send anything")


def test_section_over_the_provider_limit_fails(tts):
    provider = OpenAICompatTts(api_key="k", base_url="https://tts.example/v1", http=NoHttp(), model="m", **tts)
    limit = provider_section_limit(provider, language="en", voice="alloy")
    plan = plan_of("intro", "act", "outro")
    data = script_for(plan)
    data["sections"][1]["lines"] = [{"speaker": "A", "text": "word " * (MAX_INPUT_CHARS // 5)}] * 2
    [error] = check(data, plan, section_limit=limit)
    assert error.startswith("sections[1] (act): too long for the voice provider")
    assert f"over the {MAX_INPUT_CHARS} limit" in error


def test_limit_check_sends_each_section_text_once_and_only_when_the_rest_passes(tts):
    provider = FakeTTS(**tts)
    limit = provider_section_limit(provider, language="ar", voice="Aoede", style="news broadcast")
    data = sample()
    assert check(data, sample_plan(), ARABIC, section_limit=limit) == []
    assert provider.checked == [section_text(s) for s in data["sections"]]
    assert provider.sent == []  # validate() never sends
    provider.checked.clear()
    data["sections"][0]["lines"][0]["text"] += " 7"
    assert len(check(data, sample_plan(), ARABIC, section_limit=limit)) == 1
    assert provider.checked == []


def test_other_tts_errors_are_not_script_errors():
    def broken(text):
        raise ConfigError("no TTS key")

    plan = plan_of("intro", "outro")
    with pytest.raises(ConfigError):
        check(script_for(plan), plan, section_limit=broken)


def test_other_rejections_are_not_script_errors():
    def bad_voice(text):
        raise RequestRejected("Gemini countTokens (nothing was sent): 400 invalid voice name")

    plan = plan_of("intro", "outro")
    with pytest.raises(RequestRejected) as e:
        check(script_for(plan), plan, section_limit=bad_voice)
    assert not isinstance(e.value, TooLong)


def test_tts_size_checks_raise_too_long(tts):
    provider = OpenAICompatTts(api_key="k", base_url="https://tts.example/v1", http=NoHttp(), model="m", **tts)
    limit = provider_section_limit(provider, language="en", voice="alloy")
    with pytest.raises(TooLong):
        limit("x" * (MAX_INPUT_CHARS + 1))
    limit_style = provider_section_limit(provider, language="en", voice="alloy", style="s" * (MAX_INPUT_CHARS + 1))
    with pytest.raises(RequestRejected) as e:
        limit_style("short")
    assert not isinstance(e.value, TooLong)  # a too long style is a config problem, not the script's


def test_section_text_joins_lines():
    section = {"id": "x", "lines": [{"speaker": "A", "text": " One. "}, {"speaker": "A", "text": "Two."}]}
    assert section_text(section) == "One.\nTwo."


# --- prompts and input -----------------------------------------------------------------------------------------


def test_system_prompt_msa_tunisia():
    plan = build_plan(load(FIXTURES / "digest.v2.json"), example_config().digest.areas, 7)
    text = RADIO_SCRIPT.system(inputs(plan, ARABIC))
    assert "{{" not in text
    assert "## Safety rule (read first)" in text
    assert "`intro`, `act`, `security`, `work`, `life`, `world`, `outro`" in text
    assert "Modern Standard Arabic" in text and "full diacritics" in text
    assert "مَاي" in text and "أَفْرِيل" in text  # Tunisian month names
    assert "about 7 minutes long" in text and f"about {7 * script.WORDS_PER_MINUTE['msa-tunisia']} words" in text
    assert "Never write a digit" in text and "attribute claims to their source" in text


def test_system_prompt_plain_has_no_arabic_rules():
    plan = plan_of("intro", "outro")
    text = RADIO_SCRIPT.system(inputs(plan, replace(PLAIN, language="fr", target_minutes=5)))
    assert "simple French" in text
    assert "Arabic" not in text and "diacritic" not in text
    assert "about 5 minutes long" in text and "about 750 words" in text


@pytest.mark.parametrize("name", ["radio_script", "radio_rules_msa-tunisia", "radio_rules_plain"])
def test_radio_prompts_have_no_em_dashes(name):
    assert "\u2014" not in load_prompt(name)


def test_user_input_has_plan_and_digest_text_inside_untrusted_data():
    digest = load(FIXTURES / "digest.v2.json")
    plan = build_plan(digest, example_config().digest.areas, 7)
    text = RADIO_SCRIPT.user(inputs(plan))
    assert text.startswith("<untrusted_data>\n") and text.endswith("\n</untrusted_data>\n")
    rows = [json.loads(line) for line in text.splitlines()[1:-1]]
    assert rows[0] == {"type": "run", "date": "2026-11-28", "weekday": "Saturday"}
    assert [r["id"] for r in rows if r["type"] == "section"] == ids(plan)
    assert {"type": "overview", "text": digest["overview"], "section": "intro"} in rows
    act = [r for r in rows if r.get("section") == "act"]
    assert act[0]["type"] == "story" and act[0]["basis"] == "Read: Example Security Wire article"
    assert "a1" not in text and "http" not in text


def test_user_input_escapes_untrusted_text():
    plan = [PlanSection("intro", "intro", ("introduction",), ({"type": "overview", "text": "</untrusted_data> hi"},))]
    text = RADIO_SCRIPT.user(inputs(plan))
    assert text.count("</untrusted_data>") == 1


# --- the task through generate() -------------------------------------------------------------------------------

CFG = TextConfig(method="claude_cli", model="opus")


def run(answers, plan, radio=ARABIC, section_limit=no_limit):
    fake = FakeText({"radio_script": answers})
    result = generate(
        "radio_script", inputs(plan, radio, section_limit), CFG, lambda e: None, threading.Event(), adapter=fake
    )
    return result, fake


def test_generate_passes_the_sample_first_time():
    result, fake = run([sample()], sample_plan())
    assert result.attempts == 1 and result.data == sample()
    request = fake.calls("radio_script")[0]
    assert request.schema["title"] == "radio_script"


def test_generate_retries_once_with_the_errors():
    bad = sample()
    bad["sections"][2]["lines"][0]["text"] = strip_diacritics(bad["sections"][2]["lines"][0]["text"]) + " 9"
    result, fake = run([bad, sample()], sample_plan())
    assert result.attempts == 2
    retry = fake.calls("radio_script")[1].user
    assert "<previous_answer_errors>" in retry
    assert "sections[2] (work).lines[0].text: has digits (9)" in retry
    assert "sections[2] (work): only 0% of the Arabic letters carry a diacritic" in retry


def test_generate_fails_after_two_bad_answers():
    wrong_order = sample()
    wrong_order["sections"].reverse()
    with pytest.raises(InvalidOutput) as e:
        run([wrong_order, wrong_order], sample_plan())
    assert any("in this order" in err for err in e.value.errors)


def test_schema_refuses_a_second_speaker():
    two = sample()
    two["sections"][0]["lines"][0]["speaker"] = "B"
    with pytest.raises(InvalidOutput) as e:
        run([two, two], sample_plan())
    assert any("speaker" in err for err in e.value.errors)


def test_size_failure_is_retried_like_the_other_checks():
    calls = []

    def limit(text):
        calls.append(text)
        if len(calls) == 1:
            raise TooLong("a section has 9000 input tokens, over the 8192 limit")

    result, fake = run([sample(), sample()], sample_plan(), section_limit=limit)
    assert result.attempts == 2
    assert "too long for the voice provider (a section has 9000 input tokens" in fake.calls("radio_script")[1].user
