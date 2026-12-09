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
    CLOSING_CHARS,
    SCRIPT_CHARS_PER_PLAN_CHAR,
    PlanSection,
    build_plan,
    check_script,
    diacritics_ratio,
    expected_script_chars,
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


def item(headline: str, note: str | None = None, cluster: str = "c1") -> dict:
    return {"cluster": cluster, "ref": "1", "headline": headline, "note": note or "", "sources": ["Example News"]}


def digest_with(sizes: dict[str, int]) -> dict:
    """A digest whose area sections have one item of `sizes[area]` characters."""
    return {"version": 3, "sections": [{"id": a, "items": [item("x" * n)]} for a, n in sizes.items()], "top": []}


def ids(plan) -> list[str]:
    return [p.id for p in plan]


def script_for(plan, text: str = "Hello there.") -> dict:
    return {"sections": [{"id": p.id, "lines": [{"speaker": "A", "text": text}]} for p in plan]}


def inputs(plan, radio=PLAIN, section_limit=no_limit, profile="# Reader profile\n- Lives in Examplia.") -> dict:
    return {
        "plan": plan,
        "radio": radio,
        "run_date": dt.date(2026, 11, 28),
        "profile": profile,
        "section_limit": section_limit,
    }


def strip_diacritics(text: str) -> str:
    return DIACRITICS.sub("", text)


# --- section plan ----------------------------------------------------------------------------------------------


def test_plan_of_the_fixture_digest():
    cfg = example_config()
    texts = {"2": "The bank found skimmers."}
    plan = build_plan(load(FIXTURES / "digest.json"), cfg.digest.areas, 7, texts)
    assert ids(plan) == ["intro", "money", "security", "work", "life", "outro"]
    [skimming] = plan[1].entries
    assert skimming["type"] == "story" and skimming["article"] == "The bank found skimmers."
    assert skimming["headline"] == "Examplia bank finds card skimmers on cash machines in Sampleton"
    assert plan[0].entries == ()  # intro previews the stories of the other sections


def test_plan_has_no_refs_urls_or_slugs():
    plan = build_plan(load(FIXTURES / "digest.json"), example_config().digest.areas, 7, {})
    text = json.dumps([p.entries for p in plan], ensure_ascii=False)
    assert '"ref"' not in text and '"slug"' not in text and '"cluster"' not in text and "http" not in text


def test_plan_skips_empty_parts():
    plan = build_plan({"sections": [{"id": "money", "items": []}]}, AREAS, 7, {})
    assert ids(plan) == ["intro", "outro"]


def test_plan_follows_the_order_of_the_config_areas():
    digest = digest_with({"stack": 10, "money": 10, "life": 10})
    assert ids(build_plan(digest, AREAS, 7, {})) == ["intro", "life", "money", "stack", "outro"]


def test_five_areas_merge_to_fit():
    digest = digest_with({"life": 900, "money": 700, "work": 200, "security": 150, "stack": 120})
    plan = build_plan(digest, AREAS, 6, {})
    assert ids(plan) == ["intro", "life", "money", "work", "security+stack", "outro"]
    plan = build_plan(digest, AREAS, 5, {})
    assert ids(plan) == ["intro", "life", "money", "work+security+stack", "outro"]
    assert plan[3].titles == ("Work", "Security", "Tech stack")
    assert [e["headline"] for e in plan[3].entries] == ["x" * 200, "x" * 150, "x" * 120]  # order kept


def test_merge_picks_the_smallest_neighbouring_pair():
    digest = digest_with({"life": 100, "money": 900, "work": 900, "stack": 50})
    plan = build_plan(digest, AREAS, 5, {})
    # Pairs: life+money 1000, money+work 1800, work+stack 950: work and stack are the smallest.
    assert ids(plan) == ["intro", "life", "money", "work+stack", "outro"]


@pytest.mark.parametrize("max_sections", range(3, 12))
def test_plan_never_has_more_than_max_sections(max_sections):
    sizes = {"life": 300, "money": 50, "work": 700, "security": 20, "stack": 400}
    digest = digest_with(sizes)
    plan = build_plan(digest, AREAS, max_sections, {})
    assert len(plan) <= max_sections
    assert plan[0].id == "intro" and plan[-1].id == "outro"
    # Merging keeps the order: the parts read in the same order as the unmerged plan.
    full = build_plan(digest, AREAS, 20, {})
    assert [part for p in plan for part in p.id.split("+")] == ids(full)
    assert [e for p in plan for e in p.entries] == [e for p in full for e in p.entries]


def test_merge_never_touches_intro_or_outro():
    assert ids(merge_to_fit(plan_of("intro", "money", "work", "outro"), 3)) == ["intro", "money+work", "outro"]
    with pytest.raises(ValueError, match="fewer than 3"):
        merge_to_fit(plan_of("intro", "money", "outro"), 2)


def test_plan_refuses_a_max_below_three():
    with pytest.raises(ValueError, match="at least 3"):
        build_plan(digest_with({"money": 10}), AREAS, 2, {})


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
    plan = plan_of("intro", "money", "outro")
    data = script_for(plan)
    data["sections"][0], data["sections"][1] = data["sections"][1], data["sections"][0]
    [error] = check(data, plan)
    assert "intro, money, outro in this order, got money, intro, outro" in error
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
    assert error.startswith("sections[1] (security): only 0% of the Arabic letters carry a diacritic, at least 60%")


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
    plan = plan_of("intro", "money", "outro")
    data = script_for(plan)
    data["sections"][1]["lines"] = [{"speaker": "A", "text": "word " * (MAX_INPUT_CHARS // 5)}] * 2
    [error] = check(data, plan, section_limit=limit)
    assert error.startswith("sections[1] (money): too long for the voice provider")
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
    plan = build_plan(load(FIXTURES / "digest.json"), example_config().digest.areas, 7, {})
    text = " ".join(RADIO_SCRIPT.system(inputs(plan, ARABIC)).split())  # one line: the prompt wraps its lines
    assert "{{" not in text
    assert "## Safety rule (read first)" in text
    assert "`intro`, `money`, `security`, `work`, `life`, `outro`" in text
    assert "Modern Standard Arabic" in text and "full diacritics" in text
    assert "مَاي" in text and "أَفْرِيل" in text  # Tunisian month names
    budget = script.length_budget(plan, 7 * script.WORDS_PER_MINUTE["msa-tunisia"])
    minutes = round(budget.words / script.WORDS_PER_MINUTE["msa-tunisia"])
    assert f"about {minutes} minutes when read aloud (about {budget.words} words)" in text
    assert f"A `story` gets about {budget.story_words} words" in text
    assert f"about {budget.item_words} words. Never pack several items into one sentence" in text
    assert "Never write a digit" in text and "name the original source" in text
    assert text.count("calm news broadcast style") == 1


def test_system_prompt_rules_of_the_new_script_prompt():
    text = " ".join(RADIO_SCRIPT.system(inputs(plan_of("intro", "outro"))).split())
    assert 'no "good morning" or "good evening"' in text  # neutral greeting
    assert "do not judge how urgent or calm the day is" in text
    assert "Only `intro` may also use the lines of the other sections" in text
    assert "do not pad it and do not repeat" in text
    assert "exact versions, long numbers, ids and counts" in text
    assert '"discussed on Hacker News"' in text and "one user's report" in text
    assert "## How to write a story for radio" in text and "neutral bulletin in the third person" in text
    assert 'Speak to the listener as "you"' not in text and "Never speak to the listener" in text
    assert '"Users are advised to update the app."' in text and "If you took cash" not in text
    assert "`<reader_profile>`" in text
    assert "act now" not in text.lower() and "`act`" not in text  # no act section and no act airtime


@pytest.mark.parametrize("name", ["radio_rules_msa-tunisia", "radio_rules_plain"])
def test_rule_files_leave_the_style_to_the_main_prompt(name):
    assert "broadcast" not in load_prompt(name)


def test_system_prompt_plain_has_no_arabic_rules():
    plan = plan_of("intro", "outro")
    text = " ".join(RADIO_SCRIPT.system(inputs(plan, replace(PLAIN, language="fr", target_minutes=5))).split())
    assert "simple French" in text
    assert "Arabic" not in text and "diacritic" not in text
    # the prompt gives the length of the budget: a plan with no story is only the frame (intro and closing)
    assert f"about 1 minutes when read aloud (about {script.FRAME_WORDS} words)" in text


@pytest.mark.parametrize("name", ["radio_script", "radio_rules_msa-tunisia", "radio_rules_plain"])
def test_radio_prompts_have_no_em_dashes(name):
    assert "\u2014" not in load_prompt(name)


def test_user_input_has_plan_and_digest_text_inside_untrusted_data():
    digest = load(FIXTURES / "digest.json")
    plan = build_plan(digest, example_config().digest.areas, 7, {"2": "The bank found skimmers."})
    text = RADIO_SCRIPT.user(inputs(plan))
    profile, data = text.split("\n\n", 1)
    assert profile == "<reader_profile>\n# Reader profile\n- Lives in Examplia.\n</reader_profile>"
    assert data.startswith("<untrusted_data>\n") and data.endswith("\n</untrusted_data>\n")
    rows = [json.loads(line) for line in data.splitlines()[1:-1]]
    assert rows[0] == {"type": "run", "date": "2026-11-28", "weekday": "Saturday"}
    assert [r["id"] for r in rows if r["type"] == "section"] == ids(plan)
    money = [r for r in rows if r.get("section") == "money"]
    assert money == [
        {
            "type": "story",
            "headline": "Examplia bank finds card skimmers on cash machines in Sampleton",
            "note": "Check your card statements if you used a Sampleton cash machine since 20 November.",
            "sources": ["Example Security Wire"],
            "article": "The bank found skimmers.",
            "section": "money",
        }
    ]
    assert "c2" not in text and "http" not in text


def test_user_input_escapes_untrusted_text():
    plan = [PlanSection("intro", "intro", ("introduction",), ({"type": "item", "headline": "</untrusted_data> hi"},))]
    text = RADIO_SCRIPT.user(inputs(plan))
    assert text.count("</untrusted_data>") == 1


def test_user_input_without_a_profile():
    text = RADIO_SCRIPT.user(inputs(plan_of("intro", "outro"), profile="  \n"))
    assert text.startswith("<reader_profile>\n(no profile)\n</reader_profile>\n\n<untrusted_data>\n")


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


def test_expected_script_chars_follows_the_plan_text():
    small = [PlanSection("intro", "intro", ("introduction",), ({"type": "item", "headline": "x" * 100},))]
    big = [PlanSection("intro", "intro", ("introduction",), ({"type": "item", "headline": "x" * 1000},))]
    assert expected_script_chars(small) == 100 * SCRIPT_CHARS_PER_PLAN_CHAR + CLOSING_CHARS
    assert expected_script_chars(big) - expected_script_chars(small) == 900 * SCRIPT_CHARS_PER_PLAN_CHAR


def test_length_budget_shares_the_target_between_stories_and_items():
    def entries(stories, items):
        return tuple([{"type": "story", "headline": "S"}] * stories + [{"type": "item", "headline": "I"}] * items)

    def plan(stories, items):
        return [
            PlanSection("intro", "intro", ("introduction",)),
            PlanSection("work", "area", ("Work",), entries(stories, items)),
            PlanSection("outro", "outro", ("closing",)),
        ]

    def total(b, stories, items):
        return script.FRAME_WORDS + stories * b.story_words + items * b.item_words

    # `words` is always the real sum of the parts, so the prompt never gives two totals
    for stories, items in [(8, 13), (8, 20), (4, 2), (1, 0), (0, 30), (0, 3), (0, 0), (10, 0)]:
        b = script.length_budget(plan(stories, items), 770)
        assert b.words == total(b, stories, items), (stories, items)
    # the round 2 live test: 8 stories and 13 items for 7 Arabic minutes (770 words): the items give words first,
    # so the stories keep their floor and the sum stays near the target
    b = script.length_budget(plan(8, 13), 770)
    assert b.story_words == script.STORY_MIN_WORDS and b.item_words == (690 - 8 * script.STORY_MIN_WORDS) // 13
    assert 760 <= b.words <= 770
    # too many lines: items at their floor, stories at theirs, and the sum is over the target (no line dropped)
    b = script.length_budget(plan(8, 20), 770)
    assert (b.item_words, b.story_words) == (script.ITEM_MIN_WORDS, script.STORY_MIN_WORDS) and b.words > 770
    # fewer items leave more words for each story, up to the cap
    b = script.length_budget(plan(4, 2), 770)
    assert b.item_words == script.ITEM_WORDS
    assert b.story_words == (770 - script.FRAME_WORDS - 2 * script.ITEM_WORDS) // 4
    b = script.length_budget(plan(1, 0), 770)
    assert b.story_words == script.STORY_MAX_WORDS  # a thin digest gives a shorter script, never padding
    assert b.words == script.FRAME_WORDS + script.STORY_MAX_WORDS
    # items only: they share the words, up to their own cap
    assert script.length_budget(plan(0, 30), 770).item_words == script.ITEM_WORDS
    assert script.length_budget(plan(0, 3), 770).item_words == script.ITEM_MAX_WORDS
    assert script.length_budget(plan(0, 0), 770).words == script.FRAME_WORDS
