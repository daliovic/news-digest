import io
import subprocess
import sys

import pytest

from news_digest import cli

COMMANDS = ["init", "serve", "run", "radio", "doctor", "import", "install-service"]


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
