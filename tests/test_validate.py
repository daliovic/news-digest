"""One test per rule of spec 4.2 (pipeline/validate.py), for the digest and shortlist tasks."""

import json

import pytest

from news_digest.pipeline import validate as v
from news_digest.pipeline.validate import brief_refs, check_digest, check_shortlist, load_context
from news_digest.textgen.base import parse_and_check
from news_digest.textgen.tasks import DIGEST, SHORTLIST
from tests.digest_helpers import (
    FIXTURES,
    RUN_ID,
    fixture_context,
    fixture_history,
    load,
    model_digest,
    model_shortlist,
)

AREAS = ["money", "security", "work", "life"]


@pytest.fixture
def ctx():
    return fixture_context()


@pytest.fixture
def digest():
    return model_digest()


def errors_of(data, ctx):
    return check_digest(data, ctx)


def assert_one_error(errors, *parts):
    assert len(errors) == 1, errors
    for part in parts:
        assert part in errors[0], errors


def section(digest, sid):
    return next(s for s in digest["sections"] if s["id"] == sid)


def item(headline="A headline", ref="1", status=None, note=None, slug=None):
    return {"headline": headline, "ref": ref, "status": status, "note": note, "slug": slug}


# --- context ----------------------------------------------------------------------------------------------


def test_context_reads_refs_from_brief_raw_and_articles(ctx):
    assert set(ctx.items) == {"1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "r1", "r2", "r3"}
    assert ctx.articles == {"a1": "2", "a2": "3", "a3": "4", "a4": "10", "a5": "6"}
    assert ctx.items["6"].has_thread and not ctx.items["1"].has_thread
    assert ctx.items["r1"].source == "r/examplehomelab"
    assert ctx.story_ref("a1") == "2" and ctx.story_ref("7") == "7"


def test_context_drops_refs_trimmed_from_the_brief(tmp_path):
    for name in ("raw.json", "articles.json"):
        (tmp_path / name).write_text((FIXTURES / name).read_text(encoding="utf-8"), encoding="utf-8")
    lines = (FIXTURES / "brief.txt").read_text(encoding="utf-8").splitlines()
    (tmp_path / "brief.txt").write_text("\n".join(x for x in lines if not x.startswith("2 |")), encoding="utf-8")
    ctx = load_context(tmp_path, RUN_ID, ["security"], 8)
    assert "2" not in ctx.items
    assert "a1" not in ctx.articles  # its source item is not in the brief either


def test_brief_refs_skips_comments_and_groups():
    assert brief_refs("# head\n\n## security\n1 | X | 28 06:10 | - | T\nr2 | Y | 28 06:10 | - | U\n") == ["1", "r2"]


# --- the valid fixture ------------------------------------------------------------------------------------


def test_fixture_digest_is_valid(digest, ctx):
    assert parse_and_check(DIGEST, _json(digest), {"context": ctx}) == (digest, [])


@pytest.mark.parametrize("fence", ["```json\n{}\n```", "```\n{}\n```\n", "\n```JSON \n{}\n  ```  "])
def test_answer_in_one_code_block_is_read_without_the_fence(digest, ctx, fence):
    # Seen live: a Gemini model behind 9router (structured = "none") wrapped the whole digest in ```json.
    text = fence.replace("{}", _json(digest))
    assert parse_and_check(DIGEST, text, {"context": ctx}) == (digest, [])


@pytest.mark.parametrize(
    "text",
    [
        "Here is the digest:\n```json\n{}\n```",  # text before the block
        "```json\n{}\n```\nDone.",  # text after it
        "```json\n{}",  # no closing fence
        "```json\n{}\n```\n```json\n{}\n```",  # two blocks
    ],
)
def test_text_around_a_code_block_is_still_invalid_json(digest, ctx, text):
    _, errors = parse_and_check(DIGEST, text.replace("{}", _json(digest)), {"context": ctx})
    assert errors and errors[0].startswith("output is not valid JSON")


def test_fenced_answer_still_gets_the_schema_check(digest, ctx):
    digest["for_you"][0]["slug"] = 5
    _, errors = parse_and_check(DIGEST, "```json\n" + _json(digest) + "\n```", {"context": ctx})
    assert any("slug" in e for e in errors)


def test_fixture_digest_file_passes_app_rules(ctx):
    # The committed fixture omits null fields; the app rules accept that (the schema does not).
    assert check_digest(load(FIXTURES / "digest.v2.json"), ctx) == []


def test_empty_for_you_is_valid_on_a_quiet_day(digest, ctx):
    digest["for_you"] = []
    assert errors_of(digest, ctx) == []


# --- refs -------------------------------------------------------------------------------------------------


def test_unknown_ref_in_a_story_link(digest, ctx):
    digest["for_you"][0]["links"][0]["ref"] = "99"
    assert_one_error(errors_of(digest, ctx), "for_you[0].links[0].ref", "unknown ref '99'")


def test_unknown_article_ref(digest, ctx):
    digest["for_you"][0]["links"][0]["ref"] = "a9"
    assert_one_error(errors_of(digest, ctx), "unknown ref 'a9'")


def test_unknown_ref_in_a_section(digest, ctx):
    section(digest, "also")["items"][0]["ref"] = "r99"
    assert_one_error(errors_of(digest, ctx), "sections[5].items[0].ref", "unknown ref 'r99'")


def test_number_ref_is_refused_by_the_schema(digest, ctx):
    digest["for_you"][0]["links"][0]["ref"] = 2
    _, errors = parse_and_check(DIGEST, _json(digest), {"context": ctx})
    assert errors == ["for_you[0].links[0].ref: 2 is not of type 'string'"]


def test_for_you_ref_repeated_in_a_section(digest, ctx):
    section(digest, "also")["items"].append(item(ref="5"))  # "5" is a link of the runtime story
    assert_one_error(errors_of(digest, ctx), "sections[5].items[1].ref", "already a 'For you' story (for_you[1])")


def test_for_you_article_ref_maps_to_its_source_ref(digest, ctx):
    # The skimming story links a1, read from item 2: item 2 may not appear in a section.
    section(digest, "money")["items"].append(item(ref="2", status="know"))
    assert_one_error(errors_of(digest, ctx), "ref '2' is already a 'For you' story (for_you[0])")


def test_section_article_ref_maps_to_a_for_you_feed_ref(digest, ctx):
    # The editor story links item 6; a5 was read from item 6, so a5 may not appear in a section.
    section(digest, "also")["items"].append(item(ref="a5"))
    assert_one_error(errors_of(digest, ctx), "ref 'a5' is already a 'For you' story (for_you[2])")


def test_repeated_ref_across_sections(digest, ctx):
    section(digest, "also")["items"].append(item(ref="7"))  # already in forums
    assert_one_error(errors_of(digest, ctx), "sections[5].items[1].ref", "repeated (also in sections[4].items[0])")


def test_repeated_ref_through_an_article_in_sections(digest, ctx):
    section(digest, "also")["items"].append(item(ref="a2"))  # a2 was read from item 3, used in security
    assert_one_error(errors_of(digest, ctx), "ref 'a2' is repeated")


def test_two_stories_share_a_ref(digest, ctx):
    digest["for_you"][2]["links"].append({"label": "Bank", "ref": "2", "thread": False})
    assert_one_error(errors_of(digest, ctx), "for_you[2].links[2].ref", "already used by for_you[0]")


def test_repeated_link_in_one_story(digest, ctx):
    digest["for_you"][1]["links"].append({"label": "Again", "ref": "a3", "thread": False})
    assert_one_error(errors_of(digest, ctx), "for_you[1].links[2]", "repeated")


def test_thread_link_needs_a_thread(digest, ctx):
    digest["for_you"][1]["links"][1]["thread"] = True  # item 5 has no discussion_url
    assert_one_error(errors_of(digest, ctx), "for_you[1].links[1].thread", "no discussion thread")


def test_thread_link_on_an_article_ref(digest, ctx):
    digest["for_you"][0]["links"][0]["thread"] = True
    assert_one_error(errors_of(digest, ctx), "ref 'a1' has no discussion thread")


def test_story_needs_a_link(digest, ctx):
    digest["for_you"][0]["links"] = []
    _, errors = parse_and_check(DIGEST, _json(digest), {"context": ctx})
    assert len(errors) == 1 and errors[0].startswith("for_you[0].links:"), errors


# --- enums and counts -------------------------------------------------------------------------------------


def test_unknown_area(digest, ctx):
    digest["for_you"][0]["area"] = "tunisia"
    assert_one_error(errors_of(digest, ctx), "for_you[0].area", "'tunisia' is not an area")


def test_reserved_section_id_is_not_an_area(digest, ctx):
    digest["for_you"][0]["area"] = "forums"
    assert_one_error(errors_of(digest, ctx), "'forums' is not an area")


def test_unknown_section_id(digest, ctx):
    digest["sections"][0]["id"] = "sports"
    assert_one_error(errors_of(digest, ctx), "sections[0].id", "'sports' is not a section id")


def test_repeated_section_id(digest, ctx):
    digest["sections"].append({"id": "money", "items": []})
    assert_one_error(errors_of(digest, ctx), "sections[6].id", "repeated")


def test_areas_come_from_config(digest):
    ctx = load_context(FIXTURES, RUN_ID, ["health"], 8)
    errors = errors_of(digest, ctx)
    assert any("for_you[0].area: 'security' is not an area (use one of: health)" in e for e in errors)
    assert any("sections[0].id: 'money' is not a section id (use one of: health, forums, also)" in e for e in errors)


def test_bad_status_in_a_story(digest, ctx):
    digest["for_you"][0]["status"] = "urgent"
    assert_one_error(errors_of(digest, ctx), "for_you[0].status", "not a status")
    _, schema_errors = parse_and_check(DIGEST, _json(digest), {"context": ctx})
    assert schema_errors and schema_errors[0].startswith("for_you[0].status:")


def test_null_status_is_allowed_only_in_sections(digest, ctx):
    digest["for_you"][0]["status"] = None
    assert_one_error(errors_of(digest, ctx), "for_you[0].status")


def test_bad_status_in_a_section(digest, ctx):
    section(digest, "security")["items"][0]["status"] = "later"
    assert_one_error(errors_of(digest, ctx), "sections[1].items[0].status", "'later' is not a status")


def test_too_many_for_you_stories(digest):
    ctx = load_context(FIXTURES, RUN_ID, AREAS, 2, [(h.run, h.slug) for h in fixture_history()])
    assert_one_error(errors_of(digest, ctx), "for_you: has 3 stories, the most allowed is 2")


def many_items_context():
    return v.RunContext(RUN_ID, ("work",), 8, items={str(n): v.Item(f"Feed {n}") for n in range(1, 10)})


def test_too_many_items_in_an_area_section():
    data = {
        "overview": "A day.",
        "for_you": [],
        "sections": [{"id": "work", "items": [item(ref=str(n)) for n in range(1, 10)]}],
    }
    assert_one_error(check_digest(data, many_items_context()), "sections[0].items: has 9 items, the most allowed is 8")
    data["sections"][0]["items"].pop()
    assert check_digest(data, many_items_context()) == []


def test_too_many_items_in_also():
    data = {
        "overview": "A day.",
        "for_you": [],
        "sections": [{"id": "also", "items": [item(ref=str(n)) for n in range(1, 10)]}],
    }
    assert_one_error(check_digest(data, many_items_context()), "'also' has 9 items, the most allowed is 8")


def test_too_many_forum_items_from_one_source():
    ctx = v.RunContext(
        RUN_ID,
        ("work",),
        8,
        items={str(n): v.Item("Hacker News") for n in range(1, 8)} | {"8": v.Item("Lobste.rs")},
    )
    data = {
        "overview": "A day.",
        "for_you": [],
        "sections": [{"id": "forums", "items": [item(ref=str(n)) for n in range(1, 9)]}],
    }
    assert_one_error(check_digest(data, ctx), "7 forum items from 'Hacker News', the most allowed is 6")


# --- slugs and previous -----------------------------------------------------------------------------------


@pytest.mark.parametrize("slug", ["Bank-Card", "bank card", "", "x" * 81, "bank_card", "bank-é"])
def test_bad_slug(digest, ctx, slug):
    digest["for_you"][1]["slug"] = slug
    assert_one_error(errors_of(digest, ctx), "for_you[1].slug", "not a valid slug")


def test_bad_slug_in_a_section(digest, ctx):
    section(digest, "security")["items"][0]["slug"] = "Router Flaw"
    assert_one_error(errors_of(digest, ctx), "sections[1].items[0].slug")


def test_repeated_story_slug(digest, ctx):
    digest["for_you"][2]["slug"] = digest["for_you"][1]["slug"]
    assert_one_error(errors_of(digest, ctx), "for_you[2].slug", "used by another story")


def test_previous_must_be_in_history(digest, ctx):
    digest["for_you"][0]["previous"] = {"run": "2026-11-27-0800", "slug": "made-up-story"}
    assert_one_error(errors_of(digest, ctx), "for_you[0].previous", "no story 'made-up-story'")


def test_previous_run_outside_the_history_window(digest):
    ctx = load_context(FIXTURES, RUN_ID, AREAS, 8, history=[])
    assert_one_error(errors_of(digest, ctx), "for_you[0].previous", "of the recent history")


def test_previous_cannot_be_this_run(digest, ctx):
    digest["for_you"][0]["previous"] = {"run": RUN_ID, "slug": "sample-runtime-9-1"}
    assert_one_error(errors_of(digest, ctx), "for_you[0].previous", "earlier run")


# --- text fields ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "See https://example.com/x for more.",
        "See http://example.com.",
        "Go to www.example.com now.",
        "Open HTTPS://EXAMPLE.COM",
        "ftp://files.example.com",
        "Open login.evil.example/verify now",
        "Write to mailto:x@evil.example",
        "\uff48\uff54\uff54\uff50\uff53\uff1a\uff0f\uff0fevil.example",
        "See EVIL.Example/Path",
    ],
)
def test_url_in_text(digest, ctx, text):
    digest["for_you"][0]["summary"] = text
    assert_one_error(errors_of(digest, ctx), "for_you[0].summary", "must not contain a web address")


def test_web_address_error_names_the_match(digest, ctx):
    digest["for_you"][0]["summary"] = "Works with Node.js/Deno today."
    assert_one_error(
        errors_of(digest, ctx),
        "for_you[0].summary: must not contain a web address ('Node.js/D'); write names without '/' between them",
    )
    assert v.has_web_address("See \uff57\uff57\uff57.example") == "www."
    assert v.has_web_address("Plain text.") is None


@pytest.mark.parametrize(
    "text",
    [
        "Node.js 24 is out.",
        "Version 9.1 starts faster.",
        "Rated 9.1/10 by users.",
        "Firmware v4.2.1 fixes it.",
        "A TCP/IP stack in Rust.",
        "Input/output errors and and/or rules.",
    ],
)
def test_normal_text_is_not_a_web_address(digest, ctx, text):
    digest["for_you"][0]["summary"] = text
    assert errors_of(digest, ctx) == []


@pytest.mark.parametrize(
    ("where", "path"),
    [
        (lambda d: d, "overview"),
        (lambda d: d["for_you"][0], "for_you[0].headline"),
        (lambda d: d["for_you"][0], "for_you[0].impact"),
        (lambda d: d["for_you"][0], "for_you[0].action"),
        (lambda d: d["for_you"][0], "for_you[0].basis"),
        (lambda d: d["for_you"][0]["links"][0], "for_you[0].links[0].label"),
        (lambda d: section(d, "security")["items"][0], "sections[1].items[0].headline"),
        (lambda d: section(d, "security")["items"][0], "sections[1].items[0].note"),
    ],
)
def test_url_in_every_text_field(digest, ctx, where, path):
    where(digest)[path.rsplit(".", 1)[-1]] = "Read www.example.org"
    assert_one_error(errors_of(digest, ctx), path, "web address")


def test_em_dash_in_text(digest, ctx):
    digest["for_you"][0]["impact"] = "Your card may be copied \u2014 check it."
    assert_one_error(errors_of(digest, ctx), "for_you[0].impact", "em dash")


def test_em_dash_in_a_note(digest, ctx):
    section(digest, "forums")["items"][0]["note"] = "Many answers \u2014 some good."
    assert_one_error(errors_of(digest, ctx), "sections[4].items[0].note", "em dash")


@pytest.mark.parametrize(("field", "limit"), [("headline", 140), ("summary", 900), ("impact", 400), ("basis", 200)])
def test_too_long_story_field(digest, ctx, field, limit):
    digest["for_you"][0][field] = "a" * (limit + 1)
    assert_one_error(errors_of(digest, ctx), f"for_you[0].{field}", f"is {limit + 1} characters long")
    digest["for_you"][0][field] = "a" * limit
    assert errors_of(digest, ctx) == []


def test_too_long_overview_and_note(digest, ctx):
    digest["overview"] = "a" * 601
    section(digest, "security")["items"][0]["note"] = "b" * 301
    errors = errors_of(digest, ctx)
    assert len(errors) == 2 and "overview" in errors[0] and "sections[1].items[0].note" in errors[1]


def test_empty_text_field(digest, ctx):
    digest["for_you"][0]["headline"] = "  "
    assert_one_error(errors_of(digest, ctx), "for_you[0].headline", "must not be empty")


def test_null_action_and_note_are_allowed(digest, ctx):
    digest["for_you"][0]["action"] = None
    section(digest, "security")["items"][0]["note"] = None
    assert errors_of(digest, ctx) == []


# --- schema -----------------------------------------------------------------------------------------------


def test_schema_refuses_extra_fields_like_url(digest, ctx):
    digest["for_you"][0]["links"][0]["url"] = "https://evil.example"
    _, errors = parse_and_check(DIGEST, _json(digest), {"context": ctx})
    assert errors == [
        "for_you[0].links[0]: Additional properties are not allowed ('url' was unexpected); remove it only from "
        "this object (it needs the keys label, ref, thread) and keep the keys other objects need"
    ]


def test_schema_needs_every_field(digest, ctx):
    del section(digest, "also")["items"][0]["note"]
    _, errors = parse_and_check(DIGEST, _json(digest), {"context": ctx})
    assert errors == ["sections[5].items[0]: 'note' is a required property"]


def test_not_json(ctx):
    data, errors = parse_and_check(DIGEST, "Here is the digest: {", {"context": ctx})
    assert data is None and errors[0].startswith("output is not valid JSON")


# --- shortlist --------------------------------------------------------------------------------------------


def test_valid_shortlist(ctx):
    assert parse_and_check(SHORTLIST, _json(model_shortlist()), {"context": ctx})[1] == []


def test_empty_shortlist_is_valid(ctx):
    assert check_shortlist({"for_you": []}, ctx) == []


def test_shortlist_unknown_ref(ctx):
    data = {"for_you": [{"ref": "77", "reason": "Why."}]}
    assert_one_error(check_shortlist(data, ctx), "for_you[0].ref", "unknown ref '77'")


def test_shortlist_refuses_article_refs(ctx):
    data = {"for_you": [{"ref": "a1", "reason": "Why."}]}
    assert_one_error(check_shortlist(data, ctx), "unknown ref 'a1'")


def test_shortlist_repeated_ref(ctx):
    data = {"for_you": [{"ref": "2", "reason": "Why."}, {"ref": "2", "reason": "Again."}]}
    assert_one_error(check_shortlist(data, ctx), "for_you[1].ref", "repeated")


def test_shortlist_too_many(ctx):
    refs = ["1", "2", "3", "4", "5", "6", "7", "8", "9"]
    data = {"for_you": [{"ref": r, "reason": "Why."} for r in refs]}
    assert_one_error(check_shortlist(data, ctx), "has 9 refs, the most allowed is 8")


def test_shortlist_reason_text_rules(ctx):
    data = {"for_you": [{"ref": "2", "reason": "See www.example.com \u2014 now" + "x" * 200}]}
    errors = check_shortlist(data, ctx)
    assert len(errors) == 3, errors
    for part, error in zip(("characters long", "web address", "em dash"), errors, strict=True):
        assert part in error


def _json(data):
    return json.dumps(data)


# --- sections left out by the retry (a warning, not a rule) ------------------------------------------------


def sections(**counts):
    return {"sections": [{"id": sid, "items": [{"ref": str(i)} for i in range(n)]} for sid, n in counts.items()]}


def test_no_warning_when_the_retry_keeps_every_filled_section(ctx):
    assert v.dropped_sections(sections(security=2, forums=1), sections(forums=3, security=1), ctx) == []


def test_warning_names_the_sections_the_retry_left_out_or_emptied(ctx):
    [warning] = v.dropped_sections(sections(security=2, forums=1, also=2), sections(security=2, forums=0), ctx)
    assert warning == (
        "digest: the answer accepted on the retry has no items in section(s) 'forums', 'also', which the rejected "
        "answer had with items; the retry may have dropped them"
    )


def test_sections_that_were_already_empty_give_no_warning(ctx):
    assert v.dropped_sections(sections(security=2, work=0), sections(security=1), ctx) == []


@pytest.mark.parametrize(
    "previous",
    [None, [], "text", {"sections": "x"}, {"sections": [None, {"id": 3, "items": [1]}, {"id": "also", "items": 2}]}],
)
def test_a_malformed_rejected_answer_gives_no_warning(previous, ctx):
    assert v.dropped_sections(previous, sections(security=1), ctx) == []


def test_a_section_with_an_id_that_is_not_a_section_id_is_not_counted(ctx):
    # The rejected answer used "tech" (not a section id); the retry moved its items to an area section.
    assert v.dropped_sections(sections(tech=2, forums=1), sections(security=2, forums=1), ctx) == []


def test_a_digest_without_forums_or_also_is_still_valid():
    data = model_digest()
    data["sections"] = [s for s in data["sections"] if s["id"] not in ("forums", "also")]
    assert check_digest(data, fixture_context()) == []
