"""`news-digest doctor` (news_digest/doctor.py) with fakes for every check. No model call, no key in the output."""

import dataclasses
import json
import os
import sys
from pathlib import Path

import pytest

from news_digest import cli, doctor
from news_digest.doctor import FAIL, INFO, OK, WARN, Probes, run_doctor
from news_digest.model_lists import ModelList
from news_digest.ports import port_free
from news_digest.textgen import openai_compat
from news_digest.textgen.base import AuthError
from news_digest.textgen.claude_cli import AuthStatus
from news_digest.tts.base import ConfigError as TtsConfigError
from tests.textgen_http import FakeTransport, recorded

ROOT = Path(__file__).resolve().parent.parent
SECRET = "sk-doctor-SECRET-do-not-print-91f3"
FAKE_CLAUDE = ROOT / "tests" / "fake_claude.py"


@dataclasses.dataclass
class Calls:
    claude_auth: int = 0
    text: list = dataclasses.field(default_factory=list)
    tts: list = dataclasses.field(default_factory=list)
    ports: list = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class TtsCheck:
    message: str
    key_checked: bool = True


def probes(calls: Calls, **changes) -> Probes:
    def which(name):
        return f"/usr/bin/{name}" if name in ("uv", "ffmpeg", "claude", "tailscale") else None

    def claude_auth():
        calls.claude_auth += 1
        return AuthStatus(True, "Claude Code is logged in (claude.ai)")

    def text_check(cfg):
        calls.text.append(cfg)
        return openai_compat.CheckResult("api.example.test answered GET /models (key not checked)", False)

    def tts_check(cfg, table="tts"):
        calls.tts.append(cfg)
        return TtsCheck("Gemini accepted the key; model gemini-3.8-flash-tts found")

    def port_free(port):
        calls.ports.append(port)
        return True

    values = {
        "which": which,
        "python_version": (3, 12, 4),
        "has_module": lambda name: True,
        "claude_auth": claude_auth,
        "text_check": text_check,
        "tts_check": tts_check,
        # no network: a list that names no model and gives no warning (tests/test_model_lists.py checks the lines)
        "model_list": lambda target: ModelList((), "fake", listed=False),
        "port_free": port_free,
        "tailscale": lambda port: pytest.fail("tailscale is only checked in tailscale mode"),
        "environ": {},
    }
    values.update(changes)
    return Probes(**values)


def key_file(folder: Path, name: str, mode: int = 0o600, text: str = SECRET) -> Path:
    path = folder / "keys" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text + "\n")
    path.chmod(mode)
    return path


def write_config(tmp_path: Path, body: str, *, data: bool = True) -> Path:
    data_dir = tmp_path / "data"
    if data:
        data_dir.mkdir(mode=0o700)
        (data_dir / "profile.md").write_text(
            "Areas: `money`, `security`, Work & tech stack, and `life`.\n", encoding="utf-8"
        )
        (data_dir / "sources.json").write_text(
            json.dumps(
                {
                    "sections": {"tech": "Tech"},
                    "sources": [{"section": "tech", "name": "Feed", "type": "rss", "url": "https://example.test/f"}],
                }
            ),
            encoding="utf-8",
        )
    path = tmp_path / "config.toml"
    path.write_text(f'data_dir = "{data_dir}"\ntimezone = "UTC"\n{body}', encoding="utf-8")
    return path


def by_name(checks, name):
    found = [c for c in checks if c.name == name]
    assert found, f"no check named {name!r} in {[c.name for c in checks]}"
    return found


def output(checks) -> str:
    return "\n".join(c.line() for c in checks)


API_TEXT = """
[text]
method = "openai_compat"
base_url = "https://api.example.test/v1"
model = "m"
models = ["m"]
api_key_file = "{key}"
"""

RADIO = """
[radio]
enabled = true
[tts]
api_key_file = "{key}"
"""


def test_claude_cli_config_all_ok(tmp_path):
    calls = Calls()
    checks = run_doctor(str(write_config(tmp_path, "")), probes(calls))
    assert not doctor.failed(checks), output(checks)
    assert by_name(checks, "python")[0].status == OK
    assert by_name(checks, "uv")[0].status == OK
    assert by_name(checks, "config")[0].status == OK
    assert by_name(checks, "radio")[0].status == INFO  # off by default: no ffmpeg, numpy or TTS check
    assert by_name(checks, "data folder")[0].status == OK
    assert by_name(checks, "profile")[0].status == OK
    assert by_name(checks, "sources")[0].status == OK
    assert by_name(checks, "text (claude_cli)")[0].detail == "Claude Code is logged in (claude.ai)"
    assert by_name(checks, "server.port")[0].status == OK
    assert calls.claude_auth == 1
    assert calls.text == [] and calls.tts == []
    assert calls.ports == [8765]  # only looked at through the fake: no test binds a real port


def test_api_and_radio_checks_never_print_keys(tmp_path):
    calls = Calls()
    text_key = key_file(tmp_path, "text")
    tts_key = key_file(tmp_path, "tts", mode=0o644)  # a loose mode gives a config warning, never the value
    body = API_TEXT.format(key=text_key) + RADIO.format(key=tts_key)
    checks = run_doctor(str(write_config(tmp_path, body)), probes(calls))
    text = output(checks)
    assert SECRET not in text
    assert by_name(checks, "text key")[0].status == OK
    assert "mode 600" in by_name(checks, "text key")[0].detail
    assert by_name(checks, "tts key")[0].status == OK
    assert any(c.status == WARN and "chmod 600" in c.detail for c in by_name(checks, "config"))
    assert by_name(checks, "ffmpeg")[0].status == OK
    assert by_name(checks, "numpy")[0].status == OK
    assert by_name(checks, "tts (gemini)")[0].status == OK
    assert len(calls.text) == 1 and calls.text[0].method == "openai_compat"
    assert len(calls.tts) == 1 and calls.tts[0].provider == "gemini"
    assert calls.claude_auth == 0


def test_real_api_check_redacts_an_echoed_key(tmp_path):
    """The default openai_compat check through a fake transport whose 401 body echoes the key."""
    transport = FakeTransport([recorded("openai_error_401.json", key=SECRET)])

    def text_check(cfg):
        return openai_compat.check_connection(cfg, transport=transport)

    path = write_config(tmp_path, API_TEXT.format(key=key_file(tmp_path, "text")))
    checks = run_doctor(str(path), probes(Calls(), text_check=text_check))
    assert by_name(checks, "text (openai_compat)")[0].status == FAIL
    assert [s.method for s in transport.sent] == ["GET"]  # a model list, never a completion
    assert SECRET not in output(checks)


def test_key_problems(tmp_path):
    missing = tmp_path / "keys" / "missing"
    empty = key_file(tmp_path, "empty", text="  ")
    body = API_TEXT.format(key=missing) + RADIO.format(key=empty)
    body += '[reddit]\nclient_id = "abcdefgh12"\nclient_secret_env = "ND_TEST_REDDIT"\n'
    body += f'client_secret_file = "{tmp_path / "keys" / "reddit"}"\n'
    checks = run_doctor(str(write_config(tmp_path, body)), probes(Calls(), environ={"ND_TEST_REDDIT": SECRET}))
    assert by_name(checks, "text key")[0].status == FAIL
    assert "does not exist" in by_name(checks, "text key")[0].detail
    assert by_name(checks, "tts key")[0].status == FAIL
    assert "is empty" in by_name(checks, "tts key")[0].detail
    reddit = by_name(checks, "reddit secret")[0]
    assert reddit.status == OK and "ND_TEST_REDDIT (set)" in reddit.detail
    assert SECRET not in output(checks)


def test_no_key_for_a_local_server_is_info(tmp_path):
    body = '[text]\nmethod = "openai_compat"\nbase_url = "http://127.0.0.1:11434/v1"\nmodel = "m"\nmodels = ["m"]\n'
    checks = run_doctor(str(write_config(tmp_path, body)), probes(Calls()))
    assert by_name(checks, "text key")[0].status == INFO


def test_task_override_with_another_method_is_checked_too(tmp_path):
    calls = Calls()
    body = API_TEXT.format(key=key_file(tmp_path, "text")) + '[text.tasks.radio_script]\nmethod = "claude_cli"\n'
    body += 'model = "opus"\nmodels = ["opus"]\n'
    checks = run_doctor(str(write_config(tmp_path, body)), probes(calls))
    assert by_name(checks, "text (openai_compat)")[0].status == OK
    assert by_name(checks, "text.tasks.radio_script (claude_cli)")[0].status == OK
    assert len(calls.text) == 1 and calls.claude_auth == 1


def test_api_text_without_a_model_fails(tmp_path):
    body = API_TEXT.format(key=key_file(tmp_path, "text")).replace('model = "m"\nmodels = ["m"]\n', "")
    body += "[text.tasks.radio_script]\nmax_output_tokens = 16000\n"  # inherits [text]: no second model line
    body += '[source_finder]\nmethod = "openai_compat"\nbase_url = "https://openrouter.ai/api/v1"\n'
    checks = run_doctor(str(write_config(tmp_path, body)), probes(Calls()))
    assert not [c for c in checks if c.name == "text.tasks.radio_script model"]
    check = by_name(checks, "text model")[0]
    assert check.status == FAIL and "no model is set for [text] (openai_compat)" in check.detail
    assert by_name(checks, "text (openai_compat)")[0].status == OK  # the free provider check still runs
    finder = by_name(checks, "source_finder model")[0]
    assert finder.status == WARN and finder.detail.startswith("Find sources will not work: no model")
    assert doctor.failed(checks)


def test_claude_logged_out_and_missing(tmp_path):
    path = str(write_config(tmp_path, ""))
    logged_out = probes(Calls(), claude_auth=lambda: AuthStatus(False, "Claude Code is not logged in"))
    assert by_name(run_doctor(path, logged_out), "text (claude_cli)")[0].status == FAIL
    no_claude = probes(Calls(), which=lambda name: None)
    check = by_name(run_doctor(path, no_claude), "text (claude_cli)")[0]
    assert check.status == FAIL and "not found on PATH" in check.detail


def test_api_check_error_is_a_failure(tmp_path):
    def text_check(cfg):
        raise AuthError("test: api.example.test: HTTP 401")

    path = write_config(tmp_path, API_TEXT.format(key=key_file(tmp_path, "text")))
    checks = run_doctor(str(path), probes(Calls(), text_check=text_check))
    assert by_name(checks, "text (openai_compat)")[0].status == FAIL
    assert doctor.failed(checks)


def test_tts_check_error_is_a_failure(tmp_path):
    def tts_check(cfg, table="tts"):
        raise TtsConfigError("Gemini test: HTTP 403 (check the key in tts.api_key_file)")

    body = RADIO.format(key=key_file(tmp_path, "tts"))
    checks = run_doctor(str(write_config(tmp_path, body)), probes(Calls(), tts_check=tts_check))
    assert by_name(checks, "tts (gemini)")[0].status == FAIL


def test_radio_tools_missing(tmp_path):
    body = RADIO.format(key=key_file(tmp_path, "tts"))
    checks = run_doctor(
        str(write_config(tmp_path, body)),
        probes(Calls(), which=lambda name: None if name == "ffmpeg" else "/x", has_module=lambda name: False),
    )
    assert by_name(checks, "ffmpeg")[0].status == FAIL
    assert by_name(checks, "numpy")[0].status == FAIL


def test_radio_off_skips_every_radio_check_with_one_info_line(tmp_path):
    calls = Calls()
    body = '[radio]\nenabled = false\n[tts]\napi_key_file = "/nowhere/tts-key"\n'  # a missing key file
    checks = run_doctor(
        str(write_config(tmp_path, body)),
        probes(calls, which=lambda name: "/x" if name in ("uv", "claude") else None, has_module=lambda name: False),
    )
    assert not doctor.failed(checks), output(checks)
    radio = by_name(checks, "radio")
    assert [(c.status, c.detail) for c in radio] == [(INFO, doctor.RADIO_OFF)]
    assert "radio is off ([radio] enabled)" in radio[0].line()
    names = {c.name for c in checks}
    assert not names & {"ffmpeg", "numpy", "tts key"}
    assert not any(n.startswith("tts (") for n in names)
    assert calls.tts == []


def test_old_python_and_no_uv(tmp_path):
    checks = run_doctor(
        str(write_config(tmp_path, "")),
        probes(Calls(), python_version=(3, 11, 9), which=lambda name: "/x" if name == "claude" else None),
    )
    assert by_name(checks, "python")[0].status == FAIL
    assert by_name(checks, "uv")[0].status == WARN


def test_bad_config_skips_the_rest(tmp_path):
    calls = Calls()
    path = tmp_path / "config.toml"
    path.write_text("nonsense = 1\n")
    checks = run_doctor(str(path), probes(calls))
    assert by_name(checks, "config")[0].status == FAIL
    assert by_name(checks, "other checks")[0].status == INFO
    assert calls == Calls()


def test_missing_data_folder_is_not_created(tmp_path):
    path = write_config(tmp_path, "", data=False)
    checks = run_doctor(str(path), probes(Calls()))
    assert by_name(checks, "data folder")[0].status == WARN
    assert not (tmp_path / "data").exists()


def test_data_folder_problems(tmp_path):
    path = write_config(tmp_path, "")
    data = tmp_path / "data"
    data.chmod(0o755)
    (data / "profile.md").write_text("no areas named here")
    (data / "sources.json").write_text('{"sections": {}, "sources": [], "reddit": {}}')
    checks = run_doctor(str(path), probes(Calls()))
    assert by_name(checks, "data folder")[0].status == WARN
    profile = by_name(checks, "profile")[0]
    assert profile.status == WARN and "money" in profile.detail
    assert by_name(checks, "sources")[0].status == FAIL


def test_reddit_sources_without_reddit_config(tmp_path):
    path = write_config(tmp_path, "")
    sources = {
        "sections": {"tech": "Tech"},
        "sources": [{"section": "tech", "name": "r/x", "type": "reddit", "subreddit": "programming"}],
    }
    (tmp_path / "data" / "sources.json").write_text(json.dumps(sources))
    checks = run_doctor(str(path), probes(Calls()))
    assert by_name(checks, "sources")[0].status == OK
    [note] = by_name(checks, "reddit")
    assert note.status == INFO  # a quiet note, not a warning or a failure
    assert note.detail.startswith("1 subreddit skipped: Reddit is not set up (no [reddit] table in config)")
    assert note.detail.endswith("https://github.com/daliovic/news-digest/blob/main/docs/reddit-setup.md")


def test_no_reddit_note_when_reddit_is_set_up_or_unused(tmp_path):
    secret = tmp_path / "reddit-secret"
    secret.write_text("fake-reddit-secret-for-tests\n")
    secret.chmod(0o600)
    path = write_config(tmp_path, f'[reddit]\nclient_id = "abcdefgh1234"\nclient_secret_file = "{secret}"\n')
    sources = {
        "sections": {"tech": "Tech"},
        "sources": [{"section": "tech", "name": "r/x", "type": "reddit", "subreddit": "programming"}],
    }
    (tmp_path / "data" / "sources.json").write_text(json.dumps(sources))
    assert [c for c in run_doctor(str(path), probes(Calls())) if c.name == "reddit"] == []
    unused = tmp_path / "unused"
    unused.mkdir()
    path = write_config(unused, "")
    (unused / "data" / "sources.json").write_text('{"sections": {"tech": "Tech"}, "sources": []}')
    assert [c for c in run_doctor(str(path), probes(Calls())) if c.name == "reddit"] == []


def test_port_in_use_is_a_warning(tmp_path):
    checks = run_doctor(
        str(write_config(tmp_path, "[server]\nport = 18001\n")), probes(Calls(), port_free=lambda p: False)
    )
    check = by_name(checks, "server.port")[0]
    assert check.status == WARN and "18001" in check.detail


def test_tailscale_mode(tmp_path):
    from news_digest.web.security import TailscaleInfo

    calls = Calls()
    body = '[server]\nport = 18001\nlocal_port = 18002\nremote_access = "tailscale"\n'
    info = TailscaleInfo(owner="owner@example.test", serve_hosts=("box.tail0.ts.net",))
    checks = run_doctor(str(write_config(tmp_path, body)), probes(calls, tailscale=lambda port: info))
    assert [c.status for c in by_name(checks, "tailscale")] == [OK]
    assert by_name(checks, "tailscale serve")[0].status == OK
    assert calls.ports == [18001, 18002]
    nobody = probes(Calls(), tailscale=lambda port: TailscaleInfo())
    checks = run_doctor(str(write_config(tmp_path, body, data=False)), nobody)
    assert by_name(checks, "tailscale")[0].status == FAIL
    assert by_name(checks, "tailscale serve")[0].status == WARN


LOGIN = (
    '[server]\nport = 18001\nremote_access = "login"\nhosts = ["news.example.com"]\ntrusted_proxies = ["10.0.0.5"]\n'
)


def test_login_mode_without_an_admin_fails(tmp_path):
    checks = run_doctor(str(write_config(tmp_path, LOGIN)), probes(Calls()))
    [check] = by_name(checks, "accounts")
    assert check.status == FAIL and "user add" in check.detail
    assert not (tmp_path / "data" / "accounts.db").exists()  # doctor writes nothing


def test_login_mode_all_ok(tmp_path):
    from news_digest.accounts import Accounts
    from tests.auth_helpers import PASSWORD, cheap_hasher

    path = write_config(tmp_path, LOGIN)
    accounts = Accounts(tmp_path / "data" / "accounts.db", hasher=cheap_hasher())
    accounts.add_user("user@example.com", PASSWORD, "user")
    assert by_name(run_doctor(str(path), probes(Calls())), "accounts")[0].status == FAIL  # a user is not an admin
    accounts.add_user("admin@example.com", PASSWORD, "admin")
    checks = run_doctor(str(path), probes(Calls()))
    for name in ("accounts", "server.secure_cookies", "server.bind", "server.trusted_proxies", "server.hosts"):
        assert by_name(checks, name)[0].status == OK, name


def test_login_mode_warnings(tmp_path):
    body = '[server]\nport = 18001\nremote_access = "login"\nsecure_cookies = false\nbind = "0.0.0.0"\n'
    checks = run_doctor(str(write_config(tmp_path, body)), probes(Calls()))
    assert by_name(checks, "server.secure_cookies")[0].status == WARN
    assert by_name(checks, "server.bind")[0].status == INFO
    assert by_name(checks, "server.trusted_proxies")[0].status == WARN
    assert by_name(checks, "server.hosts")[0].status == FAIL


def test_port_probe_sees_a_listening_socket():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        assert not port_free(s.getsockname()[1])


# --- the command, with the fake `claude` on PATH ---------------------------------------------------------


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text(f"#!{sys.executable}\n" + FAKE_CLAUDE.read_text())
    script.chmod(0o755)
    log = tmp_path / "claude-log"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    return log


def test_cli_runs_only_claude_auth_status(tmp_path, fake_claude, capsys):
    path = write_config(tmp_path, "[server]\nport = 18003\n")  # the real port probe binds it for a moment
    code = cli.main(["--config", str(path), "doctor"])
    out = capsys.readouterr().out
    assert "[ok]   text (claude_cli): Claude Code is logged in" in out
    assert json.loads((fake_claude / "auth.json").read_text())["argv"] == ["auth", "status", "--json"]
    assert not (fake_claude / "call.json").exists()  # `claude -p` (a model call) never ran
    assert code == (1 if "[fail]" in out else 0)


def test_cli_exit_code(tmp_path, capsys):
    path = tmp_path / "config.toml"
    path.write_text("nonsense = 1\n")
    assert cli.main(["--config", str(path), "doctor"]) == 1
    assert "Some checks failed" in capsys.readouterr().out


def test_a_tts_fallback_gets_its_own_key_line_and_free_check(tmp_path):
    calls = Calls()
    seen = []

    def tts_check(cfg, table="tts"):
        seen.append((table, cfg.provider))
        if table == "tts.fallback":
            raise TtsConfigError("test: openrouter.ai: HTTP 401 (check the key in tts.fallback.api_key_file)")
        return TtsCheck("Gemini accepted the key")

    body = RADIO.format(key=key_file(tmp_path, "tts")) + (
        '[tts.fallback]\nprovider = "openai_compat"\nmodel = "google/gemini-3.8-flash-tts"\n'
        f'base_url = "https://openrouter.ai/api/v1"\napi_key_file = "{key_file(tmp_path, "or")}"\n'
    )
    checks = run_doctor(str(write_config(tmp_path, body)), probes(calls, tts_check=tts_check))
    assert seen == [("tts", "gemini"), ("tts.fallback", "openai_compat")]
    assert by_name(checks, "tts (gemini)")[0].status == OK
    assert by_name(checks, "tts fallback (openai_compat)")[0].status == FAIL
    assert by_name(checks, "tts fallback key")[0].status == OK
    assert SECRET not in output(checks)


# --- Docker image (NEWS_DIGEST_CONTAINER=1) -----------------------------------------------------------------

IN_IMAGE = {"NEWS_DIGEST_CONTAINER": "1"}


@pytest.mark.parametrize("method", ["claude_cli", "codex_cli"])
def test_cli_methods_fail_clearly_in_the_image(tmp_path, method):
    calls = Calls()
    path = write_config(tmp_path, f'[text]\nmethod = "{method}"\nmodel = "m"\nmodels = ["m"]\n')
    checks = run_doctor(str(path), probes(calls, environ=IN_IMAGE))
    found = by_name(checks, f"text ({method})")[0]
    assert found.status == FAIL
    assert "not supported in the Docker image" in found.detail and "uv install" in found.detail
    assert calls.claude_auth == 0
    assert by_name(checks, "uv")[0].status == INFO


def test_source_finder_on_claude_cli_warns_in_the_image(tmp_path):
    key = key_file(tmp_path, "api-key")
    checks = run_doctor(str(write_config(tmp_path, API_TEXT.format(key=key))), probes(Calls(), environ=IN_IMAGE))
    assert by_name(checks, "text (openai_compat)")[0].status == OK
    finder = by_name(checks, "source_finder (claude_cli)")[0]
    assert finder.status == WARN and "Find sources" in finder.detail


def test_outside_the_image_nothing_changes(tmp_path):
    checks = run_doctor(str(write_config(tmp_path, "")), probes(Calls()))
    assert not [c for c in checks if c.name == "source_finder (claude_cli)"]
    assert by_name(checks, "text (claude_cli)")[0].status == OK


def test_a_step_that_cannot_send_the_writing_reasoning_is_a_warning(tmp_path):
    calls = Calls()
    body = API_TEXT.format(key=key_file(tmp_path, "text")).replace("api.example.test", "openrouter.ai")
    body += 'reasoning = "low"\n[text.tasks.rank]\nmethod = "claude_cli"\n'
    checks = run_doctor(str(write_config(tmp_path, body)), probes(calls))
    [warning] = [c for c in by_name(checks, "config") if c.status == WARN]
    assert warning.detail.startswith("text.tasks.rank: the [text] reasoning is not sent for this step: claude_cli")


def test_reasoning_on_an_unknown_server_fails_the_config_check(tmp_path):
    body = API_TEXT.format(key=key_file(tmp_path, "text")) + 'reasoning = "low"\n'
    checks = run_doctor(str(write_config(tmp_path, body)), probes(Calls()))
    [fail] = by_name(checks, "config")
    assert fail.status == FAIL and "text.reasoning: is not supported here" in fail.detail
    assert "not of api.example.test" in fail.detail


def test_digest_line_names_the_rank_model(tmp_path):
    calls = Calls()
    body = API_TEXT.format(key=key_file(tmp_path, "text")) + '[text.tasks.rank]\nmodel = "cheap"\n'
    checks = run_doctor(str(write_config(tmp_path, body)), probes(calls))
    [line] = by_name(checks, "digest")
    assert line.status == INFO
    assert line.detail == "rank by cheap (openai_compat), up to 6 stories per area, 8 articles read"
    assert not doctor.failed(checks), output(checks)


def test_web_search_off_is_one_info_line(tmp_path):
    checks = run_doctor(str(write_config(tmp_path, "")), probes(Calls()))
    (line,) = by_name(checks, "web search")
    assert line.status == INFO and line.detail.startswith("off")


def test_web_search_shows_the_worst_case_and_checks_the_key(tmp_path):
    key = key_file(tmp_path, "exa")
    body = f'[search]\nbackend = "exa"\napi_key_file = "{key}"\n'
    checks = run_doctor(str(write_config(tmp_path, body)), probes(Calls()))
    detail = by_name(checks, "web search")[0].detail
    # claude_cli [text]: each step stops at max_budget_usd (1 USD), with one retry: 2 x 2 USD on top of 0.070
    assert "exa: up to 10 searches and the search_plan and extract steps on haiku per run, at most 4.070 USD" in detail
    assert by_name(checks, "search key")[0].status == OK and SECRET not in output(checks)
    (tmp_path / "b").mkdir()
    checks = run_doctor(str(write_config(tmp_path / "b", '[search]\nbackend = "exa"\n')), probes(Calls()))
    assert by_name(checks, "search key")[0].status == FAIL
