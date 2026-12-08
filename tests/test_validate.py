"""The app rules on model output (pipeline/validate.py): the rank rules and the text rules, and how an answer is
read (code fences, schema)."""

import copy
import json

import pytest

from news_digest.pipeline import validate as v
from news_digest.pipeline.cluster import cluster_items
from news_digest.pipeline.context import FeedbackSummary
from news_digest.pipeline.digest import rank_inputs
from news_digest.pipeline.validate import check_rank
from news_digest.textgen.base import parse_and_check
from news_digest.textgen.tasks import RANK
from tests.digest_helpers import FIXTURE_RANK_ANSWER, FIXTURES, example_config, load

AREAS = ["money", "security", "work", "life"]
IDS = [f"c{n}" for n in range(1, 14)]


@pytest.fixture
def answer():
    return copy.deepcopy(FIXTURE_RANK_ANSWER)


@pytest.fixture
def inputs():
    lines = [c.line() for c in cluster_items(load(FIXTURES / "raw.json")["items"], AREAS)]
    return rank_inputs(example_config(), "", FeedbackSummary(), lines)


def errors_of(answer):
    return check_rank(answer, IDS, AREAS)


def assert_one_error(errors, *parts):
    assert len(errors) == 1, errors
    for part in parts:
        assert part in errors[0], errors


def _json(data) -> str:
    return json.dumps(data, ensure_ascii=False)


def test_fixture_answer_is_valid(answer, inputs):
    assert errors_of(answer) == []
    assert parse_and_check(RANK, _json(answer), inputs) == (answer, [])


# --- rank rules -------------------------------------------------------------------------------------------


def test_unknown_and_repeated_ids(answer):
    answer["keep"][0]["id"] = "c99"
    assert_one_error(errors_of(answer), "keep[0].id", "unknown id 'c99'")
    answer["keep"][0]["id"] = answer["keep"][1]["id"]
    assert_one_error(errors_of(answer), "keep[1].id", "is repeated")


def test_unknown_area(answer):
    answer["keep"][0]["area"] = "forums"
    assert_one_error(errors_of(answer), "keep[0].area", "'forums' is not one of money, security, work, life")


def test_same_as_is_never_an_error(answer):
    answer["keep"][0]["same_as"] = ["c99", "c2", "c3", "c4", "c5", "c6"]
    assert errors_of(answer) == []  # rank.ranked_stories ignores what it cannot use, with a warning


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
def test_url_in_text(answer, text):
    answer["keep"][0]["note"] = text
    assert_one_error(errors_of(answer), "keep[0].note", "must not contain a web address")


def test_web_address_error_names_the_match(answer):
    answer["keep"][0]["note"] = "Works with Node.js/Deno today."
    assert_one_error(
        errors_of(answer),
        "keep[0].note: must not contain a web address ('Node.js/D'); write names without '/' between them",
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
def test_normal_text_is_not_a_web_address(answer, text):
    answer["keep"][0]["note"] = text
    assert errors_of(answer) == []


@pytest.mark.parametrize("field", ["headline", "note"])
def test_url_in_every_text_field(answer, field):
    answer["keep"][1][field] = "Read www.example.org"
    assert_one_error(errors_of(answer), f"keep[1].{field}", "web address")


def test_em_dash_in_text(answer):
    answer["keep"][0]["note"] = "Your card may be copied — check it."
    assert_one_error(errors_of(answer), "keep[0].note", "em dash")


@pytest.mark.parametrize(("field", "kind"), [("headline", "rank_headline"), ("note", "rank_note")])
def test_too_long_text_field(answer, field, kind):
    limit = v.TEXT_LIMITS[kind]
    answer["keep"][0][field] = "a" * (limit + 1)
    assert_one_error(errors_of(answer), f"keep[0].{field}", f"is {limit + 1} characters long")
    answer["keep"][0][field] = "a" * limit
    assert errors_of(answer) == []


def test_empty_text_field(answer):
    answer["keep"][0]["headline"] = "  "
    assert_one_error(errors_of(answer), "keep[0].headline", "must not be empty")


def test_text_errors_need_text():
    assert v.text_errors("x", "rank_note", None) == ["x: must be text"]


# --- reading the answer -----------------------------------------------------------------------------------


@pytest.mark.parametrize("fence", ["```json\n{}\n```", "```\n{}\n```\n", "\n```JSON \n{}\n  ```  "])
def test_answer_in_one_code_block_is_read_without_the_fence(answer, inputs, fence):
    # Seen live: a Gemini model behind 9router (structured = "none") wrapped the whole answer in ```json.
    text = fence.replace("{}", _json(answer))
    assert parse_and_check(RANK, text, inputs) == (answer, [])


@pytest.mark.parametrize(
    "text",
    [
        "Here is the answer:\n```json\n{}\n```",  # text before the block
        "```json\n{}\n```\nDone.",  # text after it
        "```json\n{}",  # no closing fence
        "```json\n{}\n```\n```json\n{}\n```",  # two blocks
    ],
)
def test_text_around_a_code_block_is_still_invalid_json(answer, inputs, text):
    _, errors = parse_and_check(RANK, text.replace("{}", _json(answer)), inputs)
    assert errors and errors[0].startswith("output is not valid JSON")


def test_fenced_answer_still_gets_the_schema_check(answer, inputs):
    answer["keep"][0]["score"] = 9
    _, errors = parse_and_check(RANK, "```json\n" + _json(answer) + "\n```", inputs)
    assert any("keep[0].score" in e for e in errors)


def test_schema_refuses_extra_fields_like_url(answer, inputs):
    answer["keep"][0]["url"] = "https://evil.example"
    _, errors = parse_and_check(RANK, _json(answer), inputs)
    assert len(errors) == 1 and errors[0].startswith(
        "keep[0]: Additional properties are not allowed ('url' was unexpected)"
    )


def test_schema_needs_every_field(answer, inputs):
    del answer["keep"][2]["note"]
    _, errors = parse_and_check(RANK, _json(answer), inputs)
    assert errors == ["keep[2]: 'note' is a required property"]


def test_not_json(inputs):
    data, errors = parse_and_check(RANK, "Here is the answer: {", inputs)
    assert data is None and errors[0].startswith("output is not valid JSON")
