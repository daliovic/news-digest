"""A fake `claude` command for the claude_cli adapter tests. It never calls a model.

The tests copy it to `<tmp>/bin/claude` and put that folder first on PATH. Environment variables:
- FAKE_CLAUDE_LOG: a folder. The fake writes `call.json` there (argv, cwd, files in cwd, stdin, system prompt)
  before it prints anything, and `signals.txt` with the signals it gets.
- FAKE_CLAUDE_MODE: success (default), missing, logged_out, logged_out_stderr, budget, api_error,
  usage_limit, crash, extra_tools, hang.
- FAKE_CLAUDE_OUTPUT: JSON text of `structured_output` in success mode.
- FAKE_CLAUDE_IGNORE_SIGINT: "1" in hang mode to ignore SIGINT, so only SIGTERM stops it.
- FAKE_CLAUDE_IGNORE_SIGTERM: "1" in hang mode to ignore SIGTERM too, so only SIGKILL stops it.
- FAKE_CLAUDE_STUBBORN_CHILD: "1" to start a child (in hang and success modes) that ignores SIGINT and SIGTERM
  and keeps stdout open. Its pid goes to `child.pid`.
- FAKE_CLAUDE_MARKER: a text put in an assistant text block and in the tool_use input (success mode).
- FAKE_CLAUDE_API_KEY_SOURCE: the `apiKeySource` of the init event ("none" by default).
- FAKE_CLAUDE_AUTH: "in" (default) or "out", the answer of `claude auth status --json`.
- FAKE_CLAUDE_TOOLS: the tools of the init event, comma separated ("StructuredOutput" by default).
- FAKE_CLAUDE_WEB_SEARCHES: a number put in the result's `usage.server_tool_use.web_search_requests`.
"""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ANTHROPIC_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
STUBBORN = (
    "import pathlib, signal, sys, time; signal.signal(signal.SIGINT, signal.SIG_IGN); "
    "signal.signal(signal.SIGTERM, signal.SIG_IGN); pathlib.Path(sys.argv[1]).write_text('ready'); time.sleep(120)"
)

LOG = Path(os.environ["FAKE_CLAUDE_LOG"])
MODE = os.environ.get("FAKE_CLAUDE_MODE", "success")


def emit(event):
    print(json.dumps(event), flush=True)


def init(tools=("StructuredOutput",)):
    emit(
        {
            "type": "system",
            "subtype": "init",
            "model": "claude-haiku-fake",
            "tools": list(tools),
            "mcp_servers": [],
            "apiKeySource": os.environ.get("FAKE_CLAUDE_API_KEY_SOURCE", "none"),
        }
    )


def result(**fields):
    base = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "",
        "total_cost_usd": 0.0123,
        "usage": {
            "input_tokens": 100,
            "cache_creation_input_tokens": 20,
            "cache_read_input_tokens": 5,
            "output_tokens": 40,
        },
    }
    searches = os.environ.get("FAKE_CLAUDE_WEB_SEARCHES")
    if searches:
        base["usage"]["server_tool_use"] = {"web_search_requests": int(searches)}
    base.update(fields)
    emit(base)


def record_signal(name):
    with (LOG / "signals.txt").open("a") as f:
        f.write(name + "\n")


def auth_status():
    if os.environ.get("FAKE_CLAUDE_AUTH", "in") == "in":
        print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max", "email": "x@y.z"}))
        return 0
    print(json.dumps({"loggedIn": False, "authMethod": "none"}))
    return 1


def main():
    args = sys.argv[1:]
    LOG.mkdir(parents=True, exist_ok=True)
    if args[:2] == ["auth", "status"]:
        present = sorted(k for k in ANTHROPIC_VARS if k in os.environ)
        seen = {"argv": args, "cwd": os.getcwd(), "anthropic_vars": present}
        (LOG / "auth.json").write_text(json.dumps(seen))
        return auth_status()
    stdin = sys.stdin.read()
    prompt_file = args[args.index("--system-prompt-file") + 1]
    call = {
        "argv": args,
        "cwd": os.getcwd(),
        "cwd_files": sorted(os.listdir(".")),
        "stdin": stdin,
        "system_prompt": Path(prompt_file).read_text(),
        "prompt_file_in_cwd": Path(prompt_file).resolve().is_relative_to(Path.cwd().resolve()),
        "pid": os.getpid(),
        "pgid_is_own": os.getpgrp() == os.getpid(),
        "anthropic_vars": sorted(k for k in ANTHROPIC_VARS if k in os.environ),
    }
    (LOG / "call.json").write_text(json.dumps(call))

    if MODE == "logged_out_stderr":
        print("Error: Not logged in. Please run /login", file=sys.stderr)
        return 1
    if MODE == "crash":
        print("something broke", file=sys.stderr)
        return 2
    if MODE == "extra_tools":
        init(tools=("Bash", "StructuredOutput"))
        time.sleep(30)
        return 0
    init(tools=tuple(os.environ.get("FAKE_CLAUDE_TOOLS", "StructuredOutput").split(",")))
    if MODE == "logged_out":
        result(is_error=True, result="Not logged in · Please run /login", total_cost_usd=0, usage={})
        return 1
    if MODE == "budget":
        result(subtype="error_max_budget_usd", is_error=True, result="")
        return 1
    if MODE == "api_error":
        result(is_error=True, result="API Error: 529 Overloaded")
        return 1
    if MODE == "usage_limit":
        result(is_error=True, result="Claude AI usage limit reached|1764370800")
        return 1
    stubborn = os.environ.get("FAKE_CLAUDE_STUBBORN_CHILD") == "1"
    if stubborn:
        ready = LOG / "child.ready"
        child = subprocess.Popen([sys.executable, "-c", STUBBORN, str(ready)])
        while not ready.exists():  # the child ignores the signals before the call goes on
            time.sleep(0.02)
        (LOG / "child.pid").write_text(str(child.pid))
    if MODE == "hang":
        if not stubborn:
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
            (LOG / "child.pid").write_text(str(child.pid))

        def on_int(signum, frame):
            record_signal("SIGINT")
            if os.environ.get("FAKE_CLAUDE_IGNORE_SIGINT") != "1":
                sys.exit(130)

        def on_term(signum, frame):
            record_signal("SIGTERM")
            if os.environ.get("FAKE_CLAUDE_IGNORE_SIGTERM") != "1":
                sys.exit(143)

        signal.signal(signal.SIGINT, on_int)
        signal.signal(signal.SIGTERM, on_term)
        emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "thinking"}]}})
        for _ in range(1200):
            time.sleep(0.1)
        return 0
    marker = os.environ.get("FAKE_CLAUDE_MARKER", "")
    blocks = [{"type": "text", "text": f"Let me answer. {marker}"}]
    blocks.append({"type": "tool_use", "name": "StructuredOutput", "input": {"note": marker}})
    emit({"type": "assistant", "message": {"content": blocks}})
    emit({"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}})
    if MODE == "missing":
        result(result="Here is the answer as plain text.")
        return 0
    output = json.loads(os.environ.get("FAKE_CLAUDE_OUTPUT", '{"n": 3}'))
    result(result="", structured_output=output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
