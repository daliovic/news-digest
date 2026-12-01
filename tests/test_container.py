"""The Docker image's entry point (news_digest/container.py): `init --docker` on the first start only, then the
command."""

import pytest

from news_digest import cli, container
from news_digest.config import ENV_CONFIG


@pytest.fixture
def calls(monkeypatch):
    seen: list[list[str]] = []

    def fake_main(argv):
        seen.append(list(argv))
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    return seen


def test_first_start_runs_init_docker_then_the_command(tmp_path, monkeypatch, calls):
    monkeypatch.setenv(ENV_CONFIG, str(tmp_path / "config.toml"))
    assert container.main(["serve"]) == 0
    assert calls == [["init", "--docker"], ["serve"]]


def test_an_existing_config_is_not_touched(tmp_path, monkeypatch, calls):
    config = tmp_path / "config.toml"
    config.write_text("")
    monkeypatch.setenv(ENV_CONFIG, str(config))
    assert container.main(["doctor"]) == 0
    assert calls == [["doctor"]]


def test_no_command_means_serve(tmp_path, monkeypatch, calls):
    config = tmp_path / "config.toml"
    config.write_text("")
    monkeypatch.setenv(ENV_CONFIG, str(config))
    assert container.main([]) == 0
    assert calls == [["serve"]]


def test_a_failed_init_stops_before_the_command(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_CONFIG, str(tmp_path / "config.toml"))
    seen = []
    monkeypatch.setattr(cli, "main", lambda argv: seen.append(argv) or 2)
    assert container.main(["serve"]) == 2
    assert seen == [["init", "--docker"]]


def test_real_first_start_writes_a_login_config(tmp_path, monkeypatch, capsys):
    """Without fakes: the first start writes the config and the examples, then runs `user list` against it."""
    monkeypatch.setenv(ENV_CONFIG, str(tmp_path / "config.toml"))
    monkeypatch.delenv(cli.ENV_EXAMPLES, raising=False)
    assert container.main(["user", "list"]) == 0
    out = capsys.readouterr().out
    assert "first start" in out and "no users yet" in out
    assert (tmp_path / "profile.md").is_file()
    assert 'remote_access = "login"' in (tmp_path / "config.toml").read_text()
