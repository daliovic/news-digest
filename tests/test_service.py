"""`news-digest install-service` (news_digest/service.py), in a temp HOME. It never runs systemctl for real."""

import socket
import stat
import subprocess
from pathlib import Path

import pytest

from news_digest import cli
from news_digest.service import (
    DEFAULT_UNIT,
    OLD_UNIT,
    ServiceError,
    environment_quote,
    install,
    plan_service,
    render_unit,
    systemd_quote,
    unit_dir,
    unit_name,
)


def FREE(port):
    return True


def free_port() -> int:
    """A port that is free now. The CLI tests use the real port check, so a fixed port fails when it is taken."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A temp HOME with a valid config, so nothing can land in the real ~/.config/systemd/user."""
    home = tmp_path / "home"
    (home / ".config" / "news-digest").mkdir(parents=True)
    (home / ".config" / "news-digest" / "config.toml").write_text(
        f'data_dir = "{tmp_path / "data"}"\ntimezone = "UTC"\n[server]\nport = {free_port()}\n'
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("NEWS_DIGEST_CONFIG", raising=False)
    return home


@pytest.fixture
def no_systemctl(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a command: {args!r}")

    monkeypatch.setattr(subprocess, "run", refuse)


def unit_path(home: Path, name: str = DEFAULT_UNIT) -> Path:
    return home / ".config" / "systemd" / "user" / name


def test_dry_run_prints_the_unit_and_writes_nothing(home, no_systemctl, capsys):
    assert cli.main(["install-service"]) == 0
    out = capsys.readouterr().out
    assert f"Dry run: this would write {unit_path(home)}" in out
    assert "ExecStart=" in out and " -m news_digest --config " in out and out.count(" serve") >= 1
    assert str(home / ".config" / "news-digest" / "config.toml") in out
    assert "--yes" in out
    assert "loginctl enable-linger" in out
    assert "systemctl --user enable --now news-digest-app.service" in out
    assert not (home / ".config" / "systemd").exists()


def test_yes_writes_the_unit(home, no_systemctl, capsys):
    assert cli.main(["install-service", "--yes"]) == 0
    out = capsys.readouterr().out
    path = unit_path(home)
    assert f"wrote {path}" in out
    assert "loginctl enable-linger" in out
    text = path.read_text()
    assert "[Service]" in text and "WantedBy=default.target" in text
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    # Run again: same content is fine and changes nothing.
    assert cli.main(["install-service", "--yes"]) == 0
    assert "already installed" in capsys.readouterr().out
    assert path.read_text() == text


def test_never_overwrites_another_unit(home, no_systemctl, capsys):
    path = unit_path(home)
    path.parent.mkdir(parents=True)
    path.write_text("[Unit]\nDescription=mine\n")
    assert cli.main(["install-service", "--yes"]) == 1
    assert "already exists with other content" in capsys.readouterr().err
    assert path.read_text() == "[Unit]\nDescription=mine\n"


@pytest.mark.parametrize("name", ["news-digest", "news-digest.service"])
def test_refuses_the_old_unit_name(home, no_systemctl, capsys, name):
    old = unit_path(home, OLD_UNIT)
    old.parent.mkdir(parents=True)
    old.write_text("old app unit\n")
    assert cli.main(["install-service", "--name", name, "--yes", "--enable"]) == 1
    assert "old News Digest app" in capsys.readouterr().err
    assert old.read_text() == "old app unit\n"
    assert sorted(p.name for p in old.parent.iterdir()) == [OLD_UNIT]


@pytest.mark.parametrize("name", ["../evil.service", "a b.service", ".hidden.service", "x/y"])
def test_refuses_bad_names(name):
    with pytest.raises(ServiceError, match="bad unit name"):
        unit_name(name)


def test_other_name(home, no_systemctl):
    assert cli.main(["install-service", "--name", "digest-test", "--yes"]) == 0
    assert unit_path(home, "digest-test.service").is_file()


def test_enable_needs_yes(home, no_systemctl, capsys):
    assert cli.main(["install-service", "--enable"]) == 1
    assert "--enable needs --yes" in capsys.readouterr().err
    assert not (home / ".config" / "systemd").exists()


def test_enable_runs_systemctl_through_the_runner(home):
    ran = []
    plan = plan_service(None, None, {"HOME": str(home), "PATH": "/usr/bin"})
    lines = install(plan, yes=True, enable=True, runner=lambda argv: ran.append(list(argv)) or 0, is_free=FREE)
    assert ran == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", DEFAULT_UNIT],
    ]
    assert unit_path(home).is_file()
    port = plan.ports[0][1]
    assert any(f"http://127.0.0.1:{port}" in line for line in lines)


def test_enable_failure_is_reported(home):
    plan = plan_service(None, None, {"HOME": str(home), "PATH": "/usr/bin"})
    with pytest.raises(ServiceError, match="exit code 1"):
        install(plan, yes=True, enable=True, runner=lambda argv: 1, is_free=FREE)


def test_bad_config_is_refused(home, no_systemctl, capsys):
    (home / ".config" / "news-digest" / "config.toml").write_text("nonsense = 1\n")
    assert cli.main(["install-service", "--yes"]) == 1
    assert "nonsense" in capsys.readouterr().err
    assert not (home / ".config" / "systemd").exists()


def test_xdg_config_home(tmp_path):
    assert unit_dir({"XDG_CONFIG_HOME": str(tmp_path), "HOME": "/nowhere"}) == tmp_path / "systemd" / "user"
    assert unit_dir({"XDG_CONFIG_HOME": "relative", "HOME": str(tmp_path)}) == tmp_path / ".config/systemd/user"
    with pytest.raises(ServiceError, match="HOME"):
        unit_dir({})


def test_config_path_is_absolute(home, tmp_path, monkeypatch):
    monkeypatch.chdir(home / ".config")
    plan = plan_service("news-digest/config.toml", None, {"HOME": str(home), "PATH": "/usr/bin"})
    assert f"--config {home / '.config' / 'news-digest' / 'config.toml'} serve" in plan.text


def test_quoting():
    assert systemd_quote("/usr/bin/python3") == "/usr/bin/python3"
    assert systemd_quote("/home/a b/c") == '"/home/a b/c"'
    assert systemd_quote('/x"y') == '"/x\\"y"'
    assert systemd_quote("/50%/$HOME") == "/50%%/$$HOME"
    with pytest.raises(ServiceError):
        render_unit("/usr/bin/python3", Path("/a\nb"), "/usr/bin")


def write_config(home: Path, body: str) -> None:
    (home / ".config" / "news-digest" / "config.toml").write_text(f'data_dir = "{home / "data"}"\n{body}')


def test_unit_sets_the_install_time_path(home, no_systemctl, monkeypatch):
    monkeypatch.setenv("PATH", "/home/u/.local/bin:/opt/my tools/bin:/usr/bin")
    assert cli.main(["install-service", "--yes"]) == 0
    text = unit_path(home).read_text()
    assert 'Environment="PATH=/home/u/.local/bin:/opt/my tools/bin:/usr/bin"\n' in text


def test_no_path_is_refused(home):
    with pytest.raises(ServiceError, match="PATH is not set"):
        plan_service(None, None, {"HOME": str(home)})


def test_environment_quote():
    assert environment_quote("PATH=/a:/b") == '"PATH=/a:/b"'
    assert environment_quote('PATH=/50%/$x/"q"\\') == '"PATH=/50%%/$x/\\"q\\"\\\\"'
    with pytest.raises(ServiceError, match="line break"):
        render_unit("/usr/bin/python3", Path("/c.toml"), "/usr/bin\n/x")


def test_keys_from_environment_variables_give_warnings(home, no_systemctl, capsys):
    write_config(
        home,
        f'[server]\nport = {free_port()}\n[text]\nmethod = "openai_compat"\nbase_url = "https://api.example.test/v1"\n'
        'model = "m"\nmodels = ["m"]\napi_key_env = "ND_TEXT_KEY"\n[tts]\napi_key_env = "ND_TTS_KEY"\n'
        '[reddit]\nclient_id = "abcdefgh12"\nclient_secret_env = "ND_REDDIT"\n',
    )
    assert cli.main(["install-service"]) == 0
    out = capsys.readouterr().out
    for key, var in [
        ("text.api_key_env", "ND_TEXT_KEY"),
        ("tts.api_key_env", "ND_TTS_KEY"),
        ("reddit.client_secret_env", "ND_REDDIT"),
    ]:
        assert f"warning: {key} = '{var}'" in out
    assert out.count("EnvironmentFile=") == 3


def test_key_files_give_no_warning(home, no_systemctl, capsys):
    assert cli.main(["install-service"]) == 0
    assert "warning:" not in capsys.readouterr().out


@pytest.fixture
def busy_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        yield s.getsockname()[1]


def test_enable_is_refused_while_the_port_is_in_use(home, busy_port, no_systemctl, capsys):
    write_config(home, f"[server]\nport = {busy_port}\n")
    assert cli.main(["install-service", "--yes", "--enable"]) == 1
    err = capsys.readouterr().err
    assert f"port {busy_port} ([server] port) is in use" in err
    assert "set [server] port = " in err
    assert not unit_path(home).exists()  # refused before anything is written


def test_dry_run_says_the_port_is_in_use(home, busy_port, no_systemctl, capsys):
    write_config(home, f"[server]\nport = {busy_port}\n")
    assert cli.main(["install-service"]) == 0
    out = capsys.readouterr().out
    assert f"warning: port {busy_port} ([server] port) is in use" in out
    assert "`enable --now` would fail" in out


def test_tailscale_mode_checks_the_local_port_too(home):
    write_config(
        home,
        '[server]\nport = 18020\nlocal_port = 18021\nremote_access = "tailscale"\n'
        'allowed_logins = ["me@example.test"]\n',
    )
    plan = plan_service(None, None, {"HOME": str(home), "PATH": "/usr/bin"})
    assert plan.ports == [("port", 18020), ("local_port", 18021)]
    with pytest.raises(ServiceError) as exc:
        install(plan, yes=True, enable=True, runner=lambda argv: 0, is_free=lambda port: port != 18021)
    assert "port 18021 ([server] local_port) is in use" in str(exc.value)
    assert "set [server] local_port = 18022" in str(exc.value)
