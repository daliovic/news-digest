import io
import subprocess
import sys

import pytest

from news_digest import cli

COMMANDS = ["init", "serve", "run", "radio", "doctor", "import", "install-service", "user"]


def test_help_lists_every_command(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for command in COMMANDS:
        assert command in out


def test_serve_reports_a_config_error_and_exits_1(tmp_path, capsys):
    assert cli.main(["--config", str(tmp_path / "missing.toml"), "serve"]) == 1
    assert "config file not found" in capsys.readouterr().err


def test_no_command_is_an_error(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([])
    assert exc.value.code == 2


def test_python_m_entry_point():
    result = subprocess.run(
        [sys.executable, "-m", "news_digest", "--help"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0
    assert "install-service" in result.stdout


def radio_setup(tmp_path, key=True, enabled=True, fallback=""):
    from tests.web_data import make_data_dir

    data = make_data_dir(tmp_path / "data")
    key_file = tmp_path / "gemini-key"
    if key:
        key_file.write_text("test-key-not-real\n")
        key_file.chmod(0o600)
    config = tmp_path / "config.toml"
    config.write_text(
        f'data_dir = "{data}"\ntimezone = "Africa/Tunis"\n[server]\nport = 8791\n'
        f"[radio]\nenabled = {'true' if enabled else 'false'}\n"
        f'[tts]\napi_key_file = "{key_file}"\n'
        "[tts.prices]\nchecked = 2026-11-28\ninput = 0.5\noutput = 9.0\n" + fallback,
        encoding="utf-8",
    )
    return config


def test_radio_prints_the_estimate_and_needs_yes_without_a_terminal(tmp_path, capsys, monkeypatch):
    config = radio_setup(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert cli.main(["--config", str(config), "radio", "2026-11-28-0800"]) == 1
    err = capsys.readouterr().err
    assert "6 TTS request(s), 0 from the cache" in err and "10 of 10 left today (local count" in err
    assert "add --yes" in err


def test_radio_without_a_key_or_with_a_bad_run_exits_1(tmp_path, capsys):
    config = radio_setup(tmp_path, key=False)
    assert cli.main(["--config", str(config), "radio", "2026-11-28-0800"]) == 1
    assert "TTS key file not found" in capsys.readouterr().err
    assert cli.main(["--config", str(config), "radio", "2026-11-22-0800"]) == 1
    assert cli.main(["--config", str(config), "radio", "nope"]) == 1
    assert "not a run id" in capsys.readouterr().err


def test_radio_off_in_config_exits_1_before_the_estimate(tmp_path, capsys):
    config = radio_setup(tmp_path, enabled=False)
    assert cli.main(["--config", str(config), "radio", "2026-11-28-0800", "--yes"]) == 1
    err = capsys.readouterr().err
    assert "radio is off in config ([radio] enabled)" in err and "TTS request" not in err


def test_radio_estimate_names_the_main_provider_and_the_fallback_worst_case(tmp_path, capsys, monkeypatch):
    fb_key = tmp_path / "openrouter-key"
    fb_key.write_text("test-fallback-key-not-real\n")
    fb_key.chmod(0o600)
    fallback = (
        '[tts.fallback]\nprovider = "openai_compat"\nmodel = "google/gemini-3.8-flash-tts"\n'
        f'base_url = "https://openrouter.ai/api/v1"\napi_key_file = "{fb_key}"\ndaily_request_cap = 3\n'
        "[tts.fallback.prices]\nchecked = 2026-11-30\ninput = 1.0\noutput = 20.0\n"
    )
    config = radio_setup(tmp_path, fallback=fallback)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert cli.main(["--config", str(config), "radio", "2026-11-28-0800"]) == 1  # no terminal: asks for --yes
    err = capsys.readouterr().err
    assert "main: gemini gemini-3.8-flash-tts; fallback (only if the main provider fails): openai_compat " in err
    assert "google/gemini-3.8-flash-tts, at most about $" in err and "3 of 3 left today (local count)" in err
    assert "test-fallback-key-not-real" not in err and "test-key-not-real" not in err


def test_radio_with_a_missing_fallback_key_names_the_fallback_table(tmp_path, capsys):
    fallback = '[tts.fallback]\nprovider = "openai_compat"\nmodel = "m"\nbase_url = "https://openrouter.ai/api/v1"\n'
    config = radio_setup(tmp_path, fallback=fallback)
    assert cli.main(["--config", str(config), "radio", "2026-11-28-0800"]) == 1
    assert "tts.fallback.api_key_file" in capsys.readouterr().err


# --- user (login mode accounts) ---------------------------------------------------------------------------


def user_setup(tmp_path):
    from news_digest.accounts import Accounts
    from tests.auth_helpers import cheap_hasher

    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{tmp_path / "data"}"\n[server]\nremote_access = "login"\n')
    accounts = Accounts(tmp_path / "data" / "accounts.db", hasher=cheap_hasher())
    return str(config), accounts


def user(config, accounts, *argv, password="correct horse battery"):
    args = cli.build_parser().parse_args(["--config", config, "user", *argv])
    return cli.cmd_user(args, ask_password=lambda: password, accounts=accounts)


def test_user_add_list_disable_enable(tmp_path, capsys):
    config, accounts = user_setup(tmp_path)
    assert user(config, accounts, "add", "--email", "Me@Example.com", "--admin") == 0
    assert "added me@example.com (admin)" in capsys.readouterr().out
    assert user(config, accounts, "add", "--email", "me@example.com") == 1
    assert "already exists" in capsys.readouterr().err
    assert user(config, accounts, "list") == 0
    out = capsys.readouterr().out
    assert "me@example.com  admin  active" in out and "correct horse" not in out
    assert user(config, accounts, "disable", "--email", "me@example.com") == 0
    assert accounts.get_user("me@example.com").status == "disabled"
    assert user(config, accounts, "enable", "--email", "me@example.com") == 0
    assert accounts.get_user("me@example.com").status == "active"


def test_user_add_refuses_a_weak_or_mismatched_password(tmp_path, capsys):
    config, accounts = user_setup(tmp_path)
    assert user(config, accounts, "add", "--email", "me@example.com", password="short") == 1
    assert "at least 10" in capsys.readouterr().err
    assert user(config, accounts, "add", "--email", "me@example.com", password=None) == 1
    assert "differ" in capsys.readouterr().err
    assert accounts.get_user("me@example.com") is None


def test_user_password_is_never_an_argument():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["user", "add", "--email", "a@b.c", "--password", "x"])


def test_ask_new_password_asks_twice():
    answers = iter(["one password", "one password"])
    assert cli.ask_new_password(lambda prompt: next(answers)) == "one password"
    answers = iter(["one password", "another one"])
    assert cli.ask_new_password(lambda prompt: next(answers)) is None


def test_user_passwd_and_sessions(tmp_path, capsys):
    config, accounts = user_setup(tmp_path)
    created = accounts.add_user("me@example.com", "correct horse battery", "admin")
    accounts.create_session(created.id, "Firefox")
    assert user(config, accounts, "sessions", "--email", "me@example.com") == 0
    assert "Firefox" in capsys.readouterr().out
    assert user(config, accounts, "passwd", "--email", "me@example.com", password="a brand new one") == 0
    assert "1 session(s) ended" in capsys.readouterr().out
    assert accounts.authenticate("me@example.com", "a brand new one") is not None
    accounts.create_session(created.id)
    assert user(config, accounts, "sessions", "--email", "me@example.com", "--revoke-all") == 0
    assert "1 session(s) ended" in capsys.readouterr().out
    assert user(config, accounts, "passwd", "--email", "nobody@example.com") == 1
    assert "no user" in capsys.readouterr().err


def test_user_command_uses_the_config_data_folder(tmp_path, monkeypatch, capsys):
    config, _ = user_setup(tmp_path)
    monkeypatch.setattr(cli, "ask_new_password", lambda: "correct horse battery")
    assert cli.main(["--config", config, "user", "add", "--email", "me@example.com", "--admin"]) == 0
    assert (tmp_path / "data" / "accounts.db").is_file()
    assert cli.main(["--config", config, "user", "list"]) == 0
    assert "me@example.com" in capsys.readouterr().out
