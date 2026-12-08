"""generate(): call, validate, retry once with the error list, errors and files (textgen/base.py)."""

import dataclasses
import json
import threading

import pytest

from news_digest.textgen import base
from news_digest.textgen.base import (
    AuthError,
    Cancelled,
    ConfigError,
    InvalidOutput,
    ProviderError,
    Task,
    Usage,
    generate,
)
from news_digest.textgen.fake import FakeText
from tests.digest_helpers import example_config

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["n"],
    "properties": {"n": {"type": "integer"}},
}


def check_positive(data, inputs):
    return [] if data["n"] > 0 else ["n: must be more than 0"]


TOY = Task(
    name="shortlist",
    schema=SCHEMA,
    system=lambda inputs: f"system for {inputs['who']}",
    user=lambda inputs: f"input for {inputs['who']}",
    check=check_positive,
)


@pytest.fixture
def cfg():
    return example_config().text


def run(fake, cfg, run_dir=None, cancel=None, events=None):
    log = events if events is not None else []
    return generate(TOY, {"who": "reader"}, cfg, log.append, cancel or threading.Event(), adapter=fake, run_dir=run_dir)


def test_valid_first_answer(cfg, tmp_path):
    fake = FakeText({"shortlist": [{"n": 3}]}, usage=Usage(10, 2, 0.5))
    result = run(fake, cfg, tmp_path)
    assert result.data == {"n": 3}
    assert result.attempts == 1
    assert result.usage == Usage(10, 2, 0.5)
    assert result.raw_path == tmp_path / "outputs" / "shortlist-1.txt"
    request = fake.requests[0]
    assert (request.system, request.user, request.schema, request.attempt) == (
        "system for reader",
        "input for reader",
        SCHEMA,
        1,
    )


def test_invalid_answer_is_retried_once_with_the_errors(cfg, tmp_path):
    fake = FakeText({"shortlist": [{"n": -1}, {"n": 2}]}, usage=Usage(10, 2, 0.5))
    events = []
    result = run(fake, cfg, tmp_path, events=events)
    assert result.data == {"n": 2} and result.attempts == 2
    assert result.usage == Usage(20, 4, 1.0)
    retry = fake.requests[1]
    assert retry.attempt == 2 and retry.system == "system for reader"
    assert retry.user.startswith("input for reader\n")
    assert "<previous_answer_errors>" in retry.user and "- n: must be more than 0" in retry.user
    assert [e["type"] for e in events if e["type"] == "warning"] == ["warning"]
    assert result.raw_paths == (tmp_path / "outputs" / "shortlist-1.txt", tmp_path / "outputs" / "shortlist-2.txt")


def test_schema_errors_are_retried(cfg):
    fake = FakeText({"shortlist": [{"n": "three"}, {"n": 3}]})
    assert run(fake, cfg).attempts == 2
    assert "- n: 'three' is not of type 'integer'" in fake.requests[1].user


def test_not_json_is_retried(cfg):
    fake = FakeText({"shortlist": ['Here it is:\n```json\n{"n": 1}\n```', '{"n": 1}']})
    assert run(fake, cfg).attempts == 2
    assert "output is not valid JSON" in fake.requests[1].user


def test_answer_in_one_code_block_needs_no_retry(cfg):
    fake = FakeText({"shortlist": ['```json\n{"n": 1}\n```']})
    assert run(fake, cfg).attempts == 1


def test_still_invalid_after_the_retry_fails_and_keeps_the_raw_output(cfg, tmp_path):
    fake = FakeText({"shortlist": ['{"n": 0}', "not json at all"]}, usage=Usage(5, 1, None))
    with pytest.raises(InvalidOutput) as info:
        run(fake, cfg, tmp_path)
    err = info.value
    assert len(fake.requests) == 2  # exactly one retry
    assert err.task == "shortlist" and err.errors[0].startswith("output is not valid JSON")
    assert err.usage == Usage(10, 2, None)
    assert [p.read_text(encoding="utf-8") for p in err.raw_paths] == ['{"n": 0}', "not json at all"]
    assert "invalid model output after 2 attempts" in str(err)


def test_inputs_file_has_the_exact_prompts(cfg, tmp_path):
    fake = FakeText({"shortlist": [{"n": 0}, {"n": 1}]})
    run(fake, cfg, tmp_path)
    saved = json.loads((tmp_path / "inputs" / "shortlist.json").read_text(encoding="utf-8"))
    assert saved["system"] == "system for reader"
    assert saved["user_inputs"] == [r.user for r in fake.requests]
    assert saved["method"] == cfg.method and saved["model"] == cfg.model


def test_no_files_without_a_run_dir(cfg, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = run(FakeText({"shortlist": [{"n": 1}]}), cfg)
    assert result.raw_path is None and list(tmp_path.iterdir()) == []


def test_cancel_before_the_call(cfg):
    fake = FakeText({"shortlist": [{"n": 1}]})
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(Cancelled):
        run(fake, cfg, cancel=cancel)
    assert fake.requests == []


def test_cancel_before_the_retry(cfg):
    cancel = threading.Event()

    def answer(request):
        cancel.set()
        return {"n": 0}

    fake = FakeText({"shortlist": [answer, {"n": 1}]})
    with pytest.raises(Cancelled):
        run(fake, cfg, cancel=cancel)
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "error", [AuthError("logged out"), ProviderError("bad request", retryable=False), base.Timeout("slow")]
)
def test_adapter_errors_are_not_retried(cfg, error):
    class Failing:
        calls = 0

        def complete(self, request, on_event, cancel):
            Failing.calls += 1
            raise error

    with pytest.raises(type(error)):
        run(Failing(), cfg)
    assert Failing.calls == 1


def test_error_on_the_retry_keeps_the_usage_of_the_first_attempt(cfg):
    class InvalidThenTimeout:
        calls = 0

        def complete(self, request, on_event, cancel):
            InvalidThenTimeout.calls += 1
            if InvalidThenTimeout.calls == 1:
                return base.AdapterResponse('{"n": 0}', Usage(10, 2, 0.5))
            raise base.Timeout("slow")

    with pytest.raises(base.Timeout) as info:
        run(InvalidThenTimeout(), cfg)
    assert info.value.usage == Usage(10, 2, 0.5)


def test_error_before_any_call_has_zero_usage(cfg):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(Cancelled) as info:
        run(FakeText({}), cfg, cancel=cancel)
    assert info.value.usage == Usage(0, 0, 0.0)


class Scripted:
    """An adapter that raises or answers from a list, one item per call."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = 0

    def complete(self, request, on_event, cancel):
        self.calls += 1
        step = self.steps.pop(0)
        if callable(step):
            step = step()
        if isinstance(step, Exception):
            raise step
        return base.AdapterResponse(json.dumps(step), Usage(10, 2, 0.5))


@pytest.fixture
def waits(monkeypatch):
    """The waits before provider retries, recorded instead of waited."""
    seen = []

    def fake_wait(cancel, seconds):
        seen.append(seconds)
        return cancel.is_set()

    monkeypatch.setattr(base, "_wait_before_retry", fake_wait)
    return seen


def rate_limited(retry_after=None, status=429):
    return ProviderError(f"HTTP {status}: Provider returned error", retryable=True, status=status,
                         retry_after_s=retry_after)  # fmt: skip


def test_retryable_provider_error_is_retried_then_succeeds(cfg, waits):
    adapter = Scripted(rate_limited(), ProviderError("network error", retryable=True), {"n": 2})
    events = []
    result = run(adapter, cfg, events=events)
    assert result.data == {"n": 2} and adapter.calls == 3
    assert result.attempts == 1  # provider retries are not invalid output attempts
    assert waits == list(base.RETRY_WAIT_S)
    retries = [e["message"] for e in events if e["type"] == "warning"]
    assert retries == [
        "HTTP 429: Provider returned error; retrying in 5 s (retry 1 of 2)",
        "network error; retrying in 15 s (retry 2 of 2)",
    ]


def test_provider_retries_are_exhausted(cfg, waits):
    adapter = Scripted(rate_limited(), rate_limited(), rate_limited(), {"n": 2})
    with pytest.raises(ProviderError) as info:
        run(adapter, cfg)
    assert adapter.calls == 1 + base.PROVIDER_RETRIES and len(waits) == base.PROVIDER_RETRIES
    assert "free models" not in str(info.value)  # not a ":free" model


def test_provider_retries_are_shared_by_the_whole_task(cfg, waits):
    """Invalid output then two 429s: the task makes at most MAX_CALLS calls."""
    adapter = Scripted({"n": 0}, rate_limited(), rate_limited(), rate_limited())
    with pytest.raises(ProviderError):
        run(adapter, cfg)
    assert adapter.calls == base.MAX_CALLS == 4


def test_retry_after_is_honored_and_capped(cfg, waits):
    adapter = Scripted(rate_limited(retry_after=7), rate_limited(retry_after=600), {"n": 1})
    run(adapter, cfg)
    assert waits == [7, base.RETRY_WAIT_MAX_S]


def test_non_retryable_provider_error_is_not_retried(cfg, waits):
    adapter = Scripted(ProviderError("HTTP 400: bad", retryable=False, status=400), {"n": 1})
    with pytest.raises(ProviderError, match="HTTP 400"):
        run(adapter, cfg)
    assert adapter.calls == 1 and waits == []


def test_cancel_during_the_wait_stops_the_task(cfg):
    """The real wait: cancel is set while the call fails, so the wait ends at once with Cancelled."""
    cancel = threading.Event()

    def fail_and_cancel():
        cancel.set()
        return rate_limited(retry_after=30)

    adapter = Scripted(fail_and_cancel, {"n": 1})
    with pytest.raises(Cancelled):
        run(adapter, cfg, cancel=cancel)
    assert adapter.calls == 1


def test_rate_limit_on_a_free_model_gives_a_hint(cfg, waits):
    free = dataclasses.replace(cfg, model="google/gemma-4-31b-it:free")
    adapter = Scripted(rate_limited(), rate_limited(), rate_limited())
    with pytest.raises(ProviderError) as info:
        run(adapter, free)
    assert str(info.value).endswith(f"({base.FREE_MODEL_HINT})")
    assert info.value.status == 429
    # a 5xx on a free model gets no hint
    adapter = Scripted(*(rate_limited(status=503) for _ in range(3)))
    with pytest.raises(ProviderError) as info:
        run(adapter, free)
    assert "free models" not in str(info.value)


def test_provider_retry_keeps_usage_on_the_error(cfg, waits):
    error = rate_limited()
    error.usage = Usage(3, 0, 0.1)
    adapter = Scripted(error, {"n": 1})
    assert run(adapter, cfg).usage == Usage(13, 2, 0.6)


def test_provider_error_keeps_retryable():
    assert ProviderError("x", retryable=False).retryable is False


def test_codex_cli_is_not_built_yet(cfg):
    codex_cfg = dataclasses.replace(cfg, method="codex_cli")
    with pytest.raises(ConfigError, match="codex_cli"):
        generate("shortlist", {}, codex_cfg, lambda e: None, threading.Event())


def test_no_model_is_a_config_error_before_any_call(cfg):
    no_model = dataclasses.replace(cfg, method="openai_compat", model=None, models=())
    with pytest.raises(ConfigError, match=r"no model is set for the shortlist task \(openai_compat\).*Settings"):
        generate("shortlist", {}, no_model, lambda e: None, threading.Event(), adapter=FakeText({}))


def test_unknown_task(cfg):
    with pytest.raises(ValueError, match="unknown text task"):
        generate("poem", {}, cfg, lambda e: None, threading.Event(), adapter=FakeText({}))


def test_usage_cost_is_unknown_when_one_part_is_unknown():
    assert (Usage(1, 1, 0.1) + Usage(1, 1, None)).cost_usd is None
    assert (Usage(1, 1, 0.1) + Usage(2, 3, 0.2)).as_dict() == {
        "input_tokens": 3,
        "output_tokens": 4,
        "cost_usd": pytest.approx(0.3),
    }


def test_schema_error_paths():
    errors = base.schema_errors(SCHEMA, {"n": 1, "x": 2})
    assert errors == [
        "(top level): Additional properties are not allowed ('x' was unexpected); remove it only from this object "
        "(it needs the keys n) and keep the keys other objects need"
    ]
    assert base.json_path(["for_you", 0, "links", 1, "ref"]) == "for_you[0].links[1].ref"


def test_retry_input_caps_the_error_list():
    text = base.retry_input("in", [f"e{i}" for i in range(40)])
    assert "- e29" in text and "- e30" not in text and "and 10 more errors" in text


def test_fake_text_without_answers_fails_loudly(cfg):
    with pytest.raises(AssertionError, match="no answer left"):
        run(FakeText({}), cfg)


def test_answered_models_and_meta_files(tmp_path):
    fake = FakeText({"shortlist": [{"n": 0}, {"n": 2}]}, usage=Usage(10, 2, None), answered_models={"shortlist": "m-b"})
    result = generate(TOY, {"who": "me"}, example_config().text, lambda e: None, threading.Event(), adapter=fake,
                      run_dir=tmp_path)  # fmt: skip
    assert result.answered_models == ("m-b",)  # two attempts, one model, no repeat
    for attempt in (1, 2):
        meta = json.loads((tmp_path / "outputs" / f"shortlist-{attempt}.meta.json").read_text(encoding="utf-8"))
        assert meta == {
            "task": "shortlist",
            "attempt": attempt,
            "method": example_config().text.method,
            "requested_model": example_config().text.model,
            "answered_model": "m-b",
            "input_tokens": 10,
            "output_tokens": 2,
            "cost_usd": None,
        }


def test_no_answered_model_gives_an_empty_tuple():
    result = generate(TOY, {"who": "me"}, example_config().text, lambda e: None, threading.Event(),
                      adapter=FakeText({"shortlist": [{"n": 1}]}))  # fmt: skip
    assert result.answered_models == ()


# --- an answer cut at the output token limit (no retry) --------------------------------------------------


def cut_answer(text, usage=None):
    return base.AdapterResponse(text, usage or Usage(900, 8000, 0.04), cut=True)


def test_invalid_cut_answer_is_not_retried(cfg, tmp_path):
    fake = FakeText({"shortlist": [cut_answer('{"n": ')]})
    with pytest.raises(base.OutputCut) as info:
        run(fake, cfg, tmp_path)
    err = info.value
    assert len(fake.requests) == 1  # the same limit would cut the retry too
    assert isinstance(err, InvalidOutput) and err.task == "shortlist" and err.attempt == 1
    assert err.usage == Usage(900, 8000, 0.04)  # the billed call stays in the cost lines
    assert err.raw_paths == [tmp_path / "outputs" / "shortlist-1.txt"]
    message = str(err)
    assert message.startswith("shortlist: the answer stopped at the output token limit (max_output_tokens = ")
    assert "Raise max_output_tokens in [text] or [text.tasks.shortlist]" in message
    assert "reasoning model also spends output tokens on its reasoning" in message


def test_cut_answer_on_the_retry_names_the_attempt_and_keeps_both_usages(cfg):
    fake = FakeText({"shortlist": [{"n": 0}, cut_answer('{"n": 1', Usage(5, 7, 0.5))]}, usage=Usage(10, 2, 0.5))
    with pytest.raises(base.OutputCut) as info:
        run(fake, cfg)
    assert info.value.attempt == 2 and "on attempt 2" in str(info.value)
    assert info.value.usage == Usage(15, 9, 1.0)


def test_valid_cut_answer_is_kept(cfg):
    fake = FakeText({"shortlist": [cut_answer('{"n": 4}')]})
    assert run(fake, cfg).data == {"n": 4}


def test_cut_answer_that_breaks_an_app_rule_is_not_retried(cfg):
    fake = FakeText({"shortlist": [cut_answer('{"n": 0}')]})
    events = []
    with pytest.raises(base.OutputCut) as info:
        run(fake, cfg, events=events)
    assert info.value.errors == ["n: must be more than 0"]
    assert str(info.value).endswith(". Errors: n: must be more than 0")
    warnings = [e for e in events if e["type"] == "warning"]
    assert warnings == [
        {
            "type": "warning",
            "task": "shortlist",
            "message": "shortlist: attempt 1 gave invalid output (1 errors)",
            "errors": ["n: must be more than 0"],
        }
    ]


def test_cut_error_shows_the_first_two_errors():
    err = base.OutputCut("digest", 1, 100, ["e1", "e2", "e3", "e4"], [], Usage())
    assert str(err).endswith(". Errors: e1; e2 (and 2 more)")


# --- missing keys that allow null (structured = "none") ---------------------------------------------------

NULLABLE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items"],
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "slug", "extra"],
                "properties": {
                    "name": {"type": "string"},
                    "slug": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    "extra": {
                        "anyOf": [
                            {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["note"],
                                "properties": {"note": {"type": ["string", "null"]}},
                            },
                            {"type": "null"},
                        ]
                    },
                },
            },
        }
    },
}

NULLABLE = Task(
    name="shortlist",
    schema=NULLABLE_SCHEMA,
    system=lambda inputs: "system",
    user=lambda inputs: "input",
    check=lambda data, inputs: [],
)


def run_nullable(fake, cfg, events):
    return generate(NULLABLE, {}, cfg, events.append, threading.Event(), adapter=fake)


def test_missing_nullable_keys_are_filled_with_null_when_structured_is_none(cfg):
    cfg = dataclasses.replace(cfg, structured="none")
    answer = {"items": [{"name": "a", "extra": None}, {"name": "b", "slug": "b", "extra": {}}]}
    events = []
    result = run_nullable(FakeText({"shortlist": [answer]}), cfg, events)
    assert result.attempts == 1
    assert result.data == {
        "items": [{"name": "a", "extra": None, "slug": None}, {"name": "b", "slug": "b", "extra": {"note": None}}]
    }
    details = [e["detail"] for e in events if e["type"] == "detail" and "filled" in e["detail"]]
    assert details == [
        "attempt 1: filled 2 missing keys that allow null with null (items[0].slug, items[1].extra.note)"
    ]


def test_missing_key_that_does_not_allow_null_stays_an_error(cfg):
    cfg = dataclasses.replace(cfg, structured="none")
    fake = FakeText({"shortlist": [{"items": [{"slug": None}]}, {"items": []}]})
    run_nullable(fake, cfg, [])
    errors = fake.requests[1].user
    assert "items[0]: 'name' is a required property" in errors
    assert "'extra' is a required property" not in errors  # filled: it allows null


def test_missing_nullable_keys_are_errors_with_structured_output(cfg):
    assert cfg.structured != "none"
    fake = FakeText({"shortlist": [{"items": [{"name": "a", "extra": None}]}, {"items": []}]})
    run_nullable(fake, cfg, [])
    assert "items[0]: 'slug' is a required property" in fake.requests[1].user


def test_fill_nullable_leaves_a_complete_answer_alone():
    data = {"items": [{"name": "a", "slug": None, "extra": {"note": "x"}}]}
    before = json.loads(json.dumps(data))
    assert base.fill_nullable(NULLABLE_SCHEMA, data) == []
    assert data == before


# --- retry error list ------------------------------------------------------------------------------------


def test_unexpected_key_error_names_the_keys_the_object_needs(cfg):
    fake = FakeText({"shortlist": [{"items": [{"name": "a", "slug": None, "extra": None, "x": 1}]}, {"items": []}]})
    run_nullable(fake, cfg, [])
    assert (
        "- items[0]: Additional properties are not allowed ('x' was unexpected); remove it only from this object "
        "(it needs the keys name, slug, extra) and keep the keys other objects need\n"
    ) in fake.requests[1].user


def test_unexpected_key_error_with_its_hint_stays_short():
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": [f"key_number_{i}" for i in range(40)],
        "properties": {f"key_number_{i}": {} for i in range(40)},
    }
    data = {**{f"key_number_{i}": 1 for i in range(40)}, "x": 1}
    [error] = base.schema_errors(schema, data)
    assert len(error) <= len("(top level): ") + base.HINTED_ERROR_CHARS and error.endswith("...")


# --- warnings about what a retry changed -----------------------------------------------------------------


def test_retry_warnings_are_sent_and_kept_on_the_result(cfg):
    seen = []

    def warn(previous, data, inputs):
        seen.append((previous, data))
        return [f"went from {previous['n']} to {data['n']}"]

    task = dataclasses.replace(TOY, retry_warnings=warn)
    events = []
    result = generate(
        task, {"who": "r"}, cfg, events.append, threading.Event(), adapter=FakeText({"shortlist": [{"n": 0}, {"n": 2}]})
    )
    assert seen == [({"n": 0}, {"n": 2})]
    assert result.warnings == ("went from 0 to 2",)
    assert {"type": "warning", "task": "shortlist", "message": "went from 0 to 2"} in events


def test_retry_warnings_are_not_asked_on_a_first_answer_or_after_unparsable_json(cfg):
    task = dataclasses.replace(TOY, retry_warnings=lambda previous, data, inputs: ["called"])
    one = generate(task, {"who": "r"}, cfg, [].append, threading.Event(), adapter=FakeText({"shortlist": [{"n": 1}]}))
    assert one.warnings == ()
    fake = FakeText({"shortlist": ["not json", {"n": 1}]})
    two = generate(task, {"who": "r"}, cfg, [].append, threading.Event(), adapter=fake)
    assert two.attempts == 2 and two.warnings == ()
