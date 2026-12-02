"""claude_cli adapter (textgen/claude_cli.py) with a fake `claude` script on PATH. No real claude call."""

import dataclasses
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

from news_digest.textgen.base import (
    AdapterRequest,
    AuthError,
    Cancelled,
    ConfigError,
    InvalidOutput,
    ProviderError,
    Task,
    Timeout,
    Usage,
    WebSearch,
    adapter_for,
    generate,
)
from news_digest.textgen.claude_cli import MAX_TURNS, ClaudeCli, build_argv, child_env
from tests.digest_helpers import example_config

FAKE = Path(__file__).with_name("fake_claude.py")
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["n"],
    "properties": {"n": {"type": "integer"}},
}
TOY = Task(
    name="shortlist",
    schema=SCHEMA,
    system=lambda inputs: "system prompt <rules>",
    user=lambda inputs: "user input with ünïcode",
    check=lambda data, inputs: [] if data["n"] > 0 else ["n: must be more than 0"],
)


@pytest.fixture
def cfg():
    return dataclasses.replace(example_config().text, model="haiku", max_budget_usd=0.25, timeout_s=30)


@pytest.fixture
def log(tmp_path, monkeypatch):
    """Install the fake as `claude` on PATH and return the folder it logs to."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text(f"#!{sys.executable}\n" + FAKE.read_text())
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    folder = tmp_path / "log"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(folder))
    monkeypatch.delenv("FAKE_CLAUDE_MODE", raising=False)
    return folder


def mode(monkeypatch, name, **env):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", name)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def request(cfg, user="user input with ünïcode"):
    return AdapterRequest("shortlist", "system prompt <rules>", user, SCHEMA, cfg, 1)


def call(log_dir: Path) -> dict:
    return json.loads((log_dir / "call.json").read_text())


def complete(cfg, events=None, cancel=None, adapter=None):
    events = events if events is not None else []
    return (adapter or ClaudeCli()).complete(request(cfg), events.append, cancel or threading.Event())


# argv and isolation


def test_argv_has_every_isolation_flag(cfg, tmp_path):
    argv = build_argv("/bin/claude", cfg, SCHEMA, tmp_path / "p.md")
    pairs = {argv[i]: argv[i + 1] for i in range(1, len(argv) - 1)}
    assert argv[0] == "/bin/claude"
    for flag in ("-p", "--verbose", "--strict-mcp-config", "--no-session-persistence"):
        assert flag in argv
    assert pairs["--output-format"] == "stream-json"
    assert json.loads(pairs["--json-schema"]) == SCHEMA
    assert pairs["--tools"] == ""
    assert pairs["--disallowedTools"] == "mcp__*"
    assert pairs["--permission-mode"] == "dontAsk"
    assert pairs["--setting-sources"] == ""
    assert pairs["--max-turns"] == str(MAX_TURNS)
    assert pairs["--max-budget-usd"] == "0.25"
    assert pairs["--model"] == "haiku"
    assert pairs["--system-prompt-file"] == str(tmp_path / "p.md")
    assert "--bare" not in argv
    assert "--safe-mode" not in argv  # the fallback; --setting-sources "" is used


def test_call_runs_in_empty_temp_folder_with_input_on_stdin(cfg, log):
    complete(cfg)
    seen = call(log)
    assert seen["cwd_files"] == []
    assert not seen["prompt_file_in_cwd"]
    assert seen["stdin"] == "user input with ünïcode"
    assert seen["system_prompt"] == "system prompt <rules>"
    assert seen["pgid_is_own"]
    assert "user input" not in " ".join(seen["argv"])
    assert seen["argv"][seen["argv"].index("--setting-sources") + 1] == ""
    assert not Path(seen["cwd"]).exists()  # the temp folder is removed after the call


def test_large_input_does_not_block(cfg, log):
    big = "x" * 2_000_000
    ClaudeCli().complete(request(cfg, user=big), lambda e: None, threading.Event())
    assert len(call(log)["stdin"]) == len(big)


# results


def test_success_returns_structured_output_and_usage(cfg, log, monkeypatch):
    mode(monkeypatch, "success", FAKE_CLAUDE_OUTPUT='{"n": 7, "note": "café"}')
    events = []
    response = complete(cfg, events)
    assert json.loads(response.text) == {"n": 7, "note": "café"}
    assert response.usage == Usage(125, 40, 0.0123)
    kinds = [(e["event"], e.get("subtype")) for e in events if e.get("source") == "claude_cli"]
    assert kinds == [("system", "init"), ("assistant", None), ("user", None), ("result", "success")]
    assert all(e["type"] == "detail" and e["task"] == "shortlist" for e in events)
    assert events[0]["detail"] == "claude started (model claude-haiku-fake)"
    assert events[0]["api_key_source"] == "none"
    assert events[1]["detail"] == "model: text (15 characters), tool StructuredOutput"
    assert events[-1]["input_tokens"] == 125 and events[-1]["cost_usd"] == 0.0123


def test_events_never_copy_model_text(cfg, log, monkeypatch):
    marker = "MARKER-7f3a9c"
    output = json.dumps({"n": 1, "note": marker})
    mode(monkeypatch, "success", FAKE_CLAUDE_OUTPUT=output, FAKE_CLAUDE_MARKER=marker)
    events = []
    response = complete(cfg, events)
    assert marker in response.text
    assert marker not in json.dumps(events)


def test_events_never_copy_result_text(cfg, log, monkeypatch):
    mode(monkeypatch, "missing")
    events = []
    complete(cfg, events)
    assert "plain text" not in json.dumps(events)


# environment and login


def test_anthropic_api_variables_are_removed(cfg, log, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        monkeypatch.setenv(name, "sk-ant-fake-value")
    monkeypatch.setenv("NEWS_DIGEST_KEEP_ME", "1")
    complete(cfg)
    assert call(log)["anthropic_vars"] == []
    assert "NEWS_DIGEST_KEEP_ME" in child_env()


def test_api_key_source_other_than_none_gives_a_warning(cfg, log, monkeypatch):
    mode(monkeypatch, "success", FAKE_CLAUDE_API_KEY_SOURCE="ANTHROPIC_API_KEY")
    events = []
    complete(cfg, events)
    assert events[0]["api_key_source"] == "ANTHROPIC_API_KEY"
    warnings = [e for e in events if e["type"] == "warning"]
    assert len(warnings) == 1
    assert "API key (ANTHROPIC_API_KEY)" in warnings[0]["message"]


def test_subscription_login_gives_no_warning(cfg, log):
    events = []
    complete(cfg, events)
    assert not [e for e in events if e["type"] == "warning"]


def test_missing_structured_output_gives_invalid_output_after_retry(cfg, log, monkeypatch, tmp_path):
    mode(monkeypatch, "missing")
    events = []
    with pytest.raises(InvalidOutput) as info:
        generate(TOY, {}, cfg, events.append, threading.Event(), adapter=ClaudeCli(), run_dir=tmp_path / "run")
    assert len(info.value.raw_paths) == 2
    assert info.value.raw_paths[0].read_text() == "Here is the answer as plain text."
    assert any("not valid JSON" in e for e in info.value.errors)
    assert info.value.usage == Usage(250, 80, 0.0246)
    warnings = [e for e in events if e["type"] == "warning" and "no structured_output" in e["message"]]
    assert len(warnings) == 2


def test_adapter_for_claude_cli(cfg):
    assert isinstance(adapter_for(dataclasses.replace(cfg, method="claude_cli")), ClaudeCli)


def test_generate_uses_claude_cli_without_an_explicit_adapter(cfg, log, monkeypatch):
    mode(monkeypatch, "success", FAKE_CLAUDE_OUTPUT='{"n": 4}')
    result = generate(TOY, {}, dataclasses.replace(cfg, method="claude_cli"), lambda e: None, threading.Event())
    assert result.data == {"n": 4}
    assert call(log)["stdin"] == "user input with ünïcode"


def test_generate_passes_with_fake_claude(cfg, log, monkeypatch, tmp_path):
    mode(monkeypatch, "success", FAKE_CLAUDE_OUTPUT='{"n": 2}')
    result = generate(TOY, {}, cfg, lambda e: None, threading.Event(), adapter=ClaudeCli(), run_dir=tmp_path)
    assert result.data == {"n": 2}
    assert result.attempts == 1


# errors


@pytest.mark.parametrize("name", ["logged_out", "logged_out_stderr"])
def test_logged_out_gives_auth_error(cfg, log, monkeypatch, name):
    mode(monkeypatch, name)
    with pytest.raises(AuthError, match="not logged in"):
        complete(cfg)


def test_budget_cap_is_not_retryable(cfg, log, monkeypatch):
    mode(monkeypatch, "budget")
    with pytest.raises(ProviderError, match=r"budget cap of 0\.25 USD") as info:
        complete(cfg)
    assert info.value.retryable is False
    assert info.value.usage == Usage(125, 40, 0.0123)  # the turns before the cap were billed


def test_api_error_is_retryable(cfg, log, monkeypatch):
    mode(monkeypatch, "api_error")
    with pytest.raises(ProviderError, match="529 Overloaded") as info:
        complete(cfg)
    assert info.value.retryable is True
    assert info.value.usage == Usage(125, 40, 0.0123)


def test_retried_failed_runs_count_their_usage(cfg, log, monkeypatch):
    """Each failed run was billed: the task's usage holds all 3 (the first try and 2 provider retries)."""
    from news_digest.textgen import base

    mode(monkeypatch, "api_error")
    monkeypatch.setattr(base, "_wait_before_retry", lambda cancel, seconds: False)
    with pytest.raises(ProviderError) as info:
        generate(TOY, {}, cfg, lambda e: None, threading.Event(), adapter=ClaudeCli())
    assert info.value.usage == Usage(375, 120, pytest.approx(0.0369))


def test_usage_limit_is_not_retryable(cfg, log, monkeypatch):
    mode(monkeypatch, "usage_limit")
    with pytest.raises(ProviderError, match="usage limit") as info:
        complete(cfg)
    assert info.value.retryable is False


def test_exit_without_result_gives_provider_error_with_stderr(cfg, log, monkeypatch):
    mode(monkeypatch, "crash")
    with pytest.raises(ProviderError, match="code 2 and no result: something broke"):
        complete(cfg)


def test_missing_binary_gives_config_error(cfg, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ConfigError, match="not found on PATH"):
        complete(cfg)


def test_extra_tools_in_init_stop_the_call(cfg, log, monkeypatch):
    mode(monkeypatch, "extra_tools")
    start = time.monotonic()
    with pytest.raises(ConfigError, match="Bash"):
        complete(cfg, adapter=ClaudeCli(grace_s=2))
    assert time.monotonic() - start < 10


# cancel and timeout


def wait_for(path: Path, timeout_s: float = 10) -> None:
    end = time.monotonic() + timeout_s
    while not path.exists():
        assert time.monotonic() < end, f"{path} never appeared"
        time.sleep(0.05)


def pid_gone(pid: int, timeout_s: float = 5) -> bool:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def cancel_on_first_model_message(cancel):
    def on_event(event):
        if event.get("event") == "assistant":
            cancel.set()

    return on_event


def test_cancel_sends_sigint_to_the_group(cfg, log, monkeypatch):
    mode(monkeypatch, "hang")
    cancel = threading.Event()
    with pytest.raises(Cancelled):
        ClaudeCli(grace_s=5).complete(request(cfg), cancel_on_first_model_message(cancel), cancel)
    assert (log / "signals.txt").read_text().split() == ["SIGINT"]
    assert pid_gone(int((log / "child.pid").read_text()))  # the child in the same group got SIGINT too


def test_cancel_sends_sigterm_when_sigint_is_ignored(cfg, log, monkeypatch):
    mode(monkeypatch, "hang", FAKE_CLAUDE_IGNORE_SIGINT="1")
    cancel = threading.Event()
    start = time.monotonic()
    with pytest.raises(Cancelled):
        ClaudeCli(grace_s=0.5).complete(request(cfg), cancel_on_first_model_message(cancel), cancel)
    assert (log / "signals.txt").read_text().split() == ["SIGINT", "SIGTERM"]
    assert time.monotonic() - start >= 0.5
    assert pid_gone(int((log / "child.pid").read_text()))


def test_cancel_kills_a_child_that_ignores_sigint(cfg, log, monkeypatch):
    mode(monkeypatch, "hang", FAKE_CLAUDE_STUBBORN_CHILD="1")
    cancel = threading.Event()
    start = time.monotonic()
    with pytest.raises(Cancelled):
        ClaudeCli(grace_s=5).complete(request(cfg), cancel_on_first_model_message(cancel), cancel)
    assert (log / "signals.txt").read_text().split() == ["SIGINT"]
    assert pid_gone(int((log / "child.pid").read_text()))
    assert time.monotonic() - start < 4  # no 5 second wait on a thread join


def test_cancel_sends_sigkill_when_sigterm_is_ignored(cfg, log, monkeypatch):
    mode(monkeypatch, "hang", FAKE_CLAUDE_IGNORE_SIGINT="1", FAKE_CLAUDE_IGNORE_SIGTERM="1")
    cancel = threading.Event()
    with pytest.raises(Cancelled):
        ClaudeCli(grace_s=0.2, kill_after_s=0.2).complete(request(cfg), cancel_on_first_model_message(cancel), cancel)
    assert (log / "signals.txt").read_text().split() == ["SIGINT", "SIGTERM"]
    assert pid_gone(call(log)["pid"])
    assert pid_gone(int((log / "child.pid").read_text()))


def test_normal_end_kills_a_child_that_keeps_stdout_open(cfg, log, monkeypatch):
    mode(monkeypatch, "success", FAKE_CLAUDE_STUBBORN_CHILD="1")
    start = time.monotonic()
    response = complete(dataclasses.replace(cfg, timeout_s=20))
    assert json.loads(response.text) == {"n": 3}
    assert time.monotonic() - start < 4
    assert pid_gone(int((log / "child.pid").read_text()))


def test_cancel_before_start_runs_nothing(cfg, log):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(Cancelled):
        complete(cfg, cancel=cancel)
    assert not (log / "call.json").exists()


def test_timeout_stops_the_call(cfg, log, monkeypatch):
    mode(monkeypatch, "hang")
    start = time.monotonic()
    with pytest.raises(Timeout, match="1 seconds"):
        complete(dataclasses.replace(cfg, timeout_s=1), adapter=ClaudeCli(grace_s=5))
    assert 1 <= time.monotonic() - start < 8
    assert (log / "signals.txt").read_text().split() == ["SIGINT"]
    assert pid_gone(int((log / "child.pid").read_text()))


# auth status ("Test" button)


def test_auth_status_logged_in(log):
    status = ClaudeCli().auth_status()
    assert status.ok
    assert status.auth_method == "claude.ai"
    assert status.subscription_type == "max"
    assert "x@y.z" not in repr(status)  # the email is never kept
    seen = json.loads((log / "auth.json").read_text())
    assert seen["argv"] == ["auth", "status", "--json"]


def test_auth_status_runs_without_anthropic_api_variables(log, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        monkeypatch.setenv(name, "sk-ant-fake-value")
    assert ClaudeCli().auth_status().ok
    assert json.loads((log / "auth.json").read_text())["anthropic_vars"] == []


def test_auth_status_logged_out(log, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_AUTH", "out")
    status = ClaudeCli().auth_status()
    assert not status.ok
    assert "not logged in" in status.detail


def test_auth_status_missing_binary(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ConfigError):
        ClaudeCli().auth_status()


# web search (the source finder only, spec section 10)

SEARCH = WebSearch(max_uses=4, max_results=5)


def test_argv_with_web_search_allows_only_web_search(cfg, tmp_path):
    argv = build_argv("/bin/claude", cfg, SCHEMA, tmp_path / "p.md", SEARCH)
    pairs = {argv[i]: argv[i + 1] for i in range(1, len(argv) - 1)}
    assert pairs["--tools"] == "WebSearch"
    assert pairs["--allowedTools"] == "WebSearch"
    assert pairs["--max-turns"] == str(MAX_TURNS + 4)
    assert argv.count("--tools") == 1 and argv.count("--allowedTools") == 1
    # the isolation of every call stays
    assert pairs["--setting-sources"] == "" and pairs["--disallowedTools"] == "mcp__*"
    assert pairs["--permission-mode"] == "dontAsk" and "--strict-mcp-config" in argv
    for tool in ("WebFetch", "Bash", "Read", "Write", "Edit", "Glob", "Grep"):
        assert tool not in argv


def test_argv_without_web_search_has_no_tools(cfg, tmp_path):
    argv = build_argv("/bin/claude", cfg, SCHEMA, tmp_path / "p.md")
    assert "WebSearch" not in argv and "--allowedTools" not in argv


def search_request(cfg):
    return AdapterRequest("source_finder", "system prompt", "user input", SCHEMA, cfg, 1, SEARCH)


def test_web_search_call_accepts_the_web_search_tool(cfg, log, monkeypatch):
    mode(monkeypatch, "success", FAKE_CLAUDE_TOOLS="StructuredOutput,WebSearch", FAKE_CLAUDE_WEB_SEARCHES="3")
    response = ClaudeCli().complete(search_request(cfg), lambda e: None, threading.Event())
    assert response.usage.web_searches == 3
    seen = call(log)
    assert seen["cwd_files"] == []  # the same empty folder as every call
    assert seen["argv"][seen["argv"].index("--tools") + 1] == "WebSearch"


def test_web_search_call_stops_on_any_other_tool(cfg, log, monkeypatch):
    mode(monkeypatch, "success", FAKE_CLAUDE_TOOLS="StructuredOutput,WebSearch,WebFetch")
    with pytest.raises(ConfigError, match="WebFetch"):
        ClaudeCli().complete(search_request(cfg), lambda e: None, threading.Event())


def test_call_without_web_search_stops_on_web_search_tool(cfg, log, monkeypatch):
    mode(monkeypatch, "success", FAKE_CLAUDE_TOOLS="StructuredOutput,WebSearch")
    with pytest.raises(ConfigError, match="WebSearch"):
        complete(cfg)
