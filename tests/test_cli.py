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


@pytest.mark.parametrize(
    "argv",
    [
        ["init"],
        ["run"],
        ["radio", "2026-11-28-0800"],
        ["doctor"],
        ["import", "--archive", "a", "--profile", "p", "--sources", "s"],
        ["install-service"],
    ],
)
def test_stubs_say_not_implemented_and_exit_2(argv, capsys):
    assert cli.main(argv) == 2
    assert "not implemented yet" in capsys.readouterr().err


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
