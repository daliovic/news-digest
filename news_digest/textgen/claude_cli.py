"""Claude Code CLI adapter (architecture 3.5, task T2.2).

One call runs `claude -p` once, with the argv of `build_argv()`:

- `--tools ""`, `--strict-mcp-config`, `--disallowedTools "mcp__*"` and `--permission-mode dontAsk`: the model
  has no tools and no MCP servers. With `--json-schema` the only tool left is Claude Code's own
  `StructuredOutput`, which returns the answer in the `structured_output` field of the result event.
- `--setting-sources ""`: the user's CLAUDE.md, memory, hooks and settings are not loaded, while the
  subscription login still works. `--safe-mode` did the same in the pre-check of 2026-11-28 (with a larger
  context), so it is the documented fallback if a later Claude Code version drops `--setting-sources ""`.
  `--bare` is not used: it ignores subscription logins.
- `--system-prompt-file` replaces the default system prompt. The file lives in a private temp folder next to
  the working folder, never inside it.
- The working folder is a new, empty temp folder, so no project `.claude/`, `.mcp.json` or CLAUDE.md is found.
- The user input goes on stdin. `--no-session-persistence` keeps the call out of the session history.
- `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_BASE_URL` are removed from the environment, so the
  call always uses the Claude subscription login (owner decision, 2026-11-28). The init event's `apiKeySource` goes
  into the first `detail` event, and a value other than "none" also gives a warning.
- Spend and length caps: `--max-budget-usd`, `--max-turns` and our own wall-clock timeout (`timeout_s`).
- Web search (the source finder only, spec section 10): `--tools WebSearch --allowedTools WebSearch` instead of
  `--tools ""`, and `search_max_uses` more turns. The init event may then list `WebSearch` too, and nothing else.

Claude Code itself adds a reminder with the account email and an environment block (cwd, platform, date) to
the context. The prompts must not depend on them.

The process starts in its own process group. Cancel and timeout send SIGINT to the group, then SIGTERM after
`grace_s` seconds (10 by default, architecture 3.3), then SIGKILL if the leader still runs `kill_after_s`
seconds later, so a stuck CLI can never block the job runner. After the leader ends (cancel, timeout or a normal
end), what is left of the group gets SIGKILL, so no child outlives the call or keeps stdout open.

`--output-format stream-json --verbose` prints one JSON event per line. Each event becomes a short `detail`
event for `on_event` (no model text, which can be long and is saved in the run folder by `generate()`).
"""

import contextlib
import json
import os
import queue
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from news_digest.config import TextConfig
from news_digest.textgen.base import (
    AdapterRequest,
    AdapterResponse,
    AuthError,
    Cancelled,
    ConfigError,
    OnEvent,
    ProviderError,
    Timeout,
    Usage,
    WebSearch,
)

CLAUDE_BINARY = "claude"
MAX_TURNS = 3  # one StructuredOutput call plus room for one correction inside the same call
GRACE_S = 10.0  # seconds between SIGINT and SIGTERM (architecture 3.3)
KILL_AFTER_S = 5.0  # seconds between SIGTERM and SIGKILL
AUTH_STATUS_TIMEOUT_S = 15.0
STDERR_TAIL = 2000  # characters of stderr kept for error messages
ALLOWED_TOOLS = frozenset({"StructuredOutput"})  # the only tool the init event may list
WEB_SEARCH_TOOL = "WebSearch"  # Claude Code's web search tool: the source finder's one extra tool
# Removed from the child environment (owner decision, 2026-11-28): claude_cli always uses the Claude subscription login.
# Billing through an Anthropic API key belongs to the anthropic_compat method.
REMOVED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")

# Result text that means the CLI has no usable login (logged out, expired or revoked token, bad API key).
AUTH_HINTS = (
    "not logged in",
    "please run /login",
    "invalid api key",
    "oauth token",
    "authentication_error",
    "authentication failed",
)
# Result text that means the plan or account limit is reached: a new try only works later.
LIMIT_HINTS = ("usage limit", "limit reached", "rate limit")


def build_argv(
    binary: str, cfg: TextConfig, schema: dict, system_prompt_file: Path, web_search: WebSearch | None = None
) -> list[str]:
    """The full argv of one call. The user input is not in the argv: it goes on stdin. With `web_search`, the
    model gets Claude Code's WebSearch tool (allowed without a prompt) and nothing else."""
    tools = ["--tools", WEB_SEARCH_TOOL, "--allowedTools", WEB_SEARCH_TOOL] if web_search else ["--tools", ""]
    turns = MAX_TURNS + (web_search.max_uses if web_search else 0)
    return [
        binary,
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--json-schema",
        json.dumps(schema, ensure_ascii=False, separators=(",", ":")),
        *tools,
        "--strict-mcp-config",
        "--disallowedTools",
        "mcp__*",
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
        "--setting-sources",
        "",
        "--max-turns",
        str(turns),
        "--max-budget-usd",
        f"{cfg.max_budget_usd:g}",
        "--model",
        cfg.model,
        "--system-prompt-file",
        str(system_prompt_file),
    ]


@dataclass(frozen=True)
class AuthStatus:
    """The answer of `claude auth status` for the "Test" button. Holds no email and no token."""

    ok: bool
    detail: str
    auth_method: str | None = None
    subscription_type: str | None = None


class ClaudeCli:
    """The `claude_cli` adapter. `binary` is looked up on PATH at each call."""

    def __init__(self, binary: str = CLAUDE_BINARY, *, grace_s: float = GRACE_S, kill_after_s: float = KILL_AFTER_S):
        self.binary = binary
        self.grace_s = grace_s
        self.kill_after_s = kill_after_s

    def complete(self, request: AdapterRequest, on_event: OnEvent, cancel: threading.Event) -> AdapterResponse:
        path = self._find_binary()
        with tempfile.TemporaryDirectory(prefix="news-digest-claude-") as tmp:
            folder = Path(tmp)
            prompt_file = folder / "system-prompt.md"
            prompt_file.write_text(request.system, encoding="utf-8")
            workdir = folder / "work"
            workdir.mkdir()
            argv = build_argv(path, request.cfg, request.schema, prompt_file, request.web_search)
            call = _Call(request, argv, workdir, on_event, cancel, self.grace_s, self.kill_after_s)
            return call.run()

    def auth_status(self, timeout_s: float = AUTH_STATUS_TIMEOUT_S) -> AuthStatus:
        """Run `claude auth status --json`. It never calls a model and uses no quota."""
        path = self._find_binary()
        with tempfile.TemporaryDirectory(prefix="news-digest-claude-") as tmp:
            try:
                done = subprocess.run(
                    [path, "auth", "status", "--json"],
                    cwd=tmp,
                    env=child_env(),  # the same login rule as a real call
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                )
            except subprocess.TimeoutExpired:
                return AuthStatus(False, f"`claude auth status` did not answer in {timeout_s:g} seconds")
        try:
            data = json.loads(done.stdout)
        except ValueError:
            data = None
        info = data if isinstance(data, dict) else {}
        method = info.get("authMethod") if isinstance(info.get("authMethod"), str) else None
        plan = info.get("subscriptionType") if isinstance(info.get("subscriptionType"), str) else None
        if done.returncode != 0 or info.get("loggedIn") is False:
            return AuthStatus(False, "Claude Code is not logged in (run `claude auth login`)", method, plan)
        if data is None:
            return AuthStatus(False, "`claude auth status` gave no JSON answer")
        detail = "Claude Code is logged in" + (f" ({method})" if method else "")
        return AuthStatus(True, detail, method, plan)

    def _find_binary(self) -> str:
        path = shutil.which(self.binary)
        if path is None:
            raise ConfigError(f"the `{self.binary}` command was not found on PATH (install Claude Code)")
        return path


class _Call:
    """One running `claude -p` process: feed stdin, read events, stop on cancel or timeout."""

    def __init__(self, request, argv, workdir, on_event, cancel, grace_s, kill_after_s):
        self.request: AdapterRequest = request
        self.argv: list[str] = argv
        self.workdir: Path = workdir
        self.on_event: OnEvent = on_event
        self.cancel: threading.Event = cancel
        self.grace_s: float = grace_s
        self.kill_after_s: float = kill_after_s
        self.lines: queue.Queue[str | None] = queue.Queue()
        self.stderr: list[str] = []

    def run(self) -> AdapterResponse:
        if self.cancel.is_set():
            raise Cancelled(f"{self.request.task}: cancelled")
        try:
            proc = subprocess.Popen(
                self.argv,
                cwd=self.workdir,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_env(),
                start_new_session=True,  # its own process group, so cancel reaches every child
            )
        except OSError as e:
            raise ConfigError(f"cannot start `{self.argv[0]}` ({e.strerror})") from None
        threads = [
            threading.Thread(target=self._write_stdin, args=(proc,), daemon=True),
            threading.Thread(target=self._read_stdout, args=(proc,), daemon=True),
            threading.Thread(target=self._read_stderr, args=(proc,), daemon=True),
        ]
        for t in threads:
            t.start()
        try:
            result = self._read_events(proc)
        finally:
            if proc.poll() is None:
                self._stop(proc)
            proc.wait()
            # Children can outlive the leader (one that ignores SIGINT, or a normal end). Kill what is left of
            # the group, so nothing keeps running or holds stdout open.
            _signal_group(proc, signal.SIGKILL)
            for t in threads:
                t.join(timeout=5)
        return self._finish(result, proc.returncode)

    def _write_stdin(self, proc: subprocess.Popen) -> None:
        assert proc.stdin is not None
        with contextlib.suppress(BrokenPipeError, OSError, ValueError):
            proc.stdin.write(self.request.user.encode("utf-8"))
        with contextlib.suppress(BrokenPipeError, OSError, ValueError):
            proc.stdin.close()

    def _read_stdout(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                self.lines.put(raw.decode("utf-8", errors="replace"))
        finally:
            self.lines.put(None)

    def _read_stderr(self, proc: subprocess.Popen) -> None:
        assert proc.stderr is not None
        size = 0
        for raw in proc.stderr:
            text = raw.decode("utf-8", errors="replace")
            self.stderr.append(text)
            size += len(text)
            while size > STDERR_TAIL * 2 and len(self.stderr) > 1:
                size -= len(self.stderr.pop(0))

    def _read_events(self, proc: subprocess.Popen) -> dict | None:
        """Read events until stdout closes. Returns the result event, or None when there was none."""
        task = self.request.task
        deadline = time.monotonic() + self.request.cfg.timeout_s
        result: dict | None = None
        group_killed = False
        while True:
            if self.cancel.is_set():
                self._stop(proc)
                raise Cancelled(f"{task}: cancelled")
            left = deadline - time.monotonic()
            if left <= 0:
                self._stop(proc)
                raise Timeout(f"{task}: claude did not finish in {self.request.cfg.timeout_s} seconds")
            try:
                line = self.lines.get(timeout=min(0.2, left))
            except queue.Empty:
                if proc.poll() is not None and not group_killed:
                    # The leader has ended but a child still holds stdout open: kill the rest of the group so
                    # the reader sees the end of the stream instead of waiting for the timeout.
                    _signal_group(proc, signal.SIGKILL)
                    group_killed = True
                continue
            if line is None:
                return result
            event = _parse_line(line)
            if event is None:
                continue
            self._check_isolation(proc, event)
            if event.get("type") == "result":
                result = event
            self.on_event(_detail(task, event, self.request.cfg.model))
            self._check_key_source(event)

    def _check_isolation(self, proc: subprocess.Popen, event: dict) -> None:
        """Stop the call when the init event lists a tool that the argv should have removed (MCP tools too)."""
        if event.get("type") != "system" or event.get("subtype") != "init":
            return
        allowed = ALLOWED_TOOLS | ({WEB_SEARCH_TOOL} if self.request.web_search else set())
        extra = sorted(str(t) for t in event.get("tools") or [] if t not in allowed)
        if extra:
            self._stop(proc)
            raise ConfigError(f"claude started with tools it should not have ({', '.join(extra)}); call stopped")

    def _check_key_source(self, event: dict) -> None:
        """Warn when the init event says the CLI uses an API key instead of the subscription login."""
        if event.get("type") != "system" or event.get("subtype") != "init":
            return
        source = event.get("apiKeySource")
        if source is not None and source != "none":
            task = self.request.task
            self.on_event(
                {
                    "type": "warning",
                    "task": task,
                    "message": f"{task}: claude uses an API key ({source}), not the subscription login",
                }
            )

    def _finish(self, result: dict | None, returncode: int) -> AdapterResponse:
        task = self.request.task
        if result is None:
            text = self._stderr_tail()
            if _has_hint(text, AUTH_HINTS):
                raise AuthError(f"{task}: Claude Code is not logged in (run `claude auth login`)")
            raise ProviderError(
                f"{task}: claude exited with code {returncode} and no result" + (f": {text}" if text else ""),
                retryable=True,
            )
        usage = _usage(result)
        message = str(result.get("result") or "")
        subtype = str(result.get("subtype") or "")
        if result.get("is_error") or subtype.startswith("error"):
            if _has_hint(message, AUTH_HINTS):
                raise AuthError(f"{task}: Claude Code is not logged in (run `claude auth login`)")
            # The run may have spent turns before it failed: the error carries their usage (and cost).
            if subtype == "error_max_budget_usd":
                error = ProviderError(
                    f"{task}: the call reached the budget cap of {self.request.cfg.max_budget_usd:g} USD",
                    retryable=False,
                )
                error.usage = usage
                raise error
            if subtype != "error_max_turns":
                limited = _has_hint(message, LIMIT_HINTS)
                shown = _short(message or self._stderr_tail() or subtype or "unknown error")
                error = ProviderError(f"{task}: claude failed: {shown}", retryable=not limited)
                error.usage = usage
                raise error
        output = result.get("structured_output")
        if output is None:
            # No structured answer (the model wrote text, or ran out of turns). Hand the text to generate(),
            # whose parse fails, so the call is retried once with the error and then gives InvalidOutput.
            self.on_event({"type": "warning", "task": task, "message": f"{task}: claude gave no structured_output"})
            return AdapterResponse(message, usage)
        return AdapterResponse(json.dumps(output, ensure_ascii=False), usage)

    def _stop(self, proc: subprocess.Popen) -> None:
        """SIGINT to the process group, then SIGTERM after `grace_s`, then SIGKILL after `kill_after_s`."""
        for sig, wait_s in ((signal.SIGINT, self.grace_s), (signal.SIGTERM, self.kill_after_s)):
            if proc.poll() is not None:
                return
            _signal_group(proc, sig)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=wait_s)
        if proc.poll() is None:
            _signal_group(proc, signal.SIGKILL)
            proc.wait()

    def _stderr_tail(self) -> str:
        return "".join(self.stderr).strip()[-STDERR_TAIL:]


def child_env() -> dict[str, str]:
    """The environment of the `claude` process: ours without the Anthropic API variables (REMOVED_ENV)."""
    return {k: v for k, v in os.environ.items() if k not in REMOVED_ENV}


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


def _parse_line(line: str) -> dict | None:
    line = line.strip()
    if not line:
        return None
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def _detail(task: str, event: dict, requested_model: str = "") -> dict:
    """A short `detail` event for the job log. Model text is never copied, only its kind and size. The init
    event's detail also carries `requested_model` (the `--model` value, often an alias) and `resolved_model` (the
    id the CLI resolved it to), which Settings shows next to the alias choices (spec section 3, "Model lists")."""
    kind = str(event.get("type") or "unknown")
    subtype = event.get("subtype")
    out: dict[str, Any] = {"type": "detail", "task": task, "source": "claude_cli", "event": kind}
    if subtype:
        out["subtype"] = str(subtype)
    if kind == "system" and subtype == "init":
        resolved = event.get("model")
        out["detail"] = f"claude started (model {resolved or 'unknown'})"
        if isinstance(resolved, str) and resolved and requested_model:
            out["requested_model"] = requested_model
            out["resolved_model"] = resolved
        out["api_key_source"] = str(event.get("apiKeySource", "unknown"))
    elif kind == "assistant":
        blocks = _blocks(event)
        out["detail"] = "model: " + ", ".join(blocks) if blocks else "model message"
    elif kind == "result":
        usage = _usage(event)
        out.update(usage.as_dict())
        out["detail"] = f"claude finished ({usage.input_tokens} input tokens, {usage.output_tokens} output tokens)"
    else:
        out["detail"] = f"claude event {kind}" + (f" ({subtype})" if subtype else "")
    return out


def _blocks(event: dict) -> list[str]:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    names = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            names.append(f"tool {block.get('name', 'unknown')}")
        elif block.get("type") == "text":
            names.append(f"text ({len(str(block.get('text', '')))} characters)")
        elif block.get("type"):
            names.append(str(block["type"]))
    return names


def _usage(result: dict) -> Usage:
    """Tokens of the result event. Input counts cached tokens too, so the number shows what the call read."""
    raw = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    input_tokens = sum(_int(raw.get(k)) for k in keys)
    cost = result.get("total_cost_usd")
    cost_usd = float(cost) if isinstance(cost, int | float) and not isinstance(cost, bool) else None
    server = raw.get("server_tool_use") if isinstance(raw.get("server_tool_use"), dict) else {}
    return Usage(input_tokens, _int(raw.get("output_tokens")), cost_usd, _int(server.get("web_search_requests")))


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _has_hint(text: str, hints: Sequence[str]) -> bool:
    low = text.lower()
    return any(h in low for h in hints)


def _short(text: str, limit: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


__all__ = ["CLAUDE_BINARY", "MAX_TURNS", "AuthStatus", "ClaudeCli", "build_argv"]
