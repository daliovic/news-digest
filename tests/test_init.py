"""`news-digest init` (news_digest/init.py): writes config, profile and sources, and never overwrites a file."""

import argparse
import shutil
import stat
from pathlib import Path

import pytest

from news_digest import cli
from news_digest.config import load_config_file
from news_digest.init import CONFIG_EXAMPLE, EXAMPLE_SETS, InitError, init_files, set_keys
from news_digest.pipeline.fetch import load_sources
from news_digest.resources import examples_dir

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"


def make_examples(folder: Path, data_dir: Path) -> Path:
    """A copy of the example config pointing at `data_dir`, and small fake profile and sources for both sets."""
    folder.mkdir()
    text = (EXAMPLES / CONFIG_EXAMPLE).read_text(encoding="utf-8")
    text = text.replace('data_dir = "~/.local/share/news-digest"', f'data_dir = "{data_dir}"')
    assert str(data_dir) in text
    (folder / CONFIG_EXAMPLE).write_text(text, encoding="utf-8")
    for set_name, (profile, sources) in EXAMPLE_SETS.items():
        (folder / profile).write_text(f"profile {set_name}\n", encoding="utf-8")
        (folder / sources).write_text(f'{{"set": "{set_name}"}}\n', encoding="utf-8")
    return folder


@pytest.fixture
def paths(tmp_path):
    data_dir = tmp_path / "data"
    return make_examples(tmp_path / "examples", data_dir), tmp_path / "conf" / "config.toml", data_dir


@pytest.mark.parametrize("set_name", sorted(EXAMPLE_SETS))
def test_writes_config_profile_and_sources(paths, set_name):
    examples, config, data_dir = paths
    report = init_files(config, set_name, examples, timezone="America/Chicago")
    assert report.written == [config, data_dir / "profile.md", data_dir / "sources.json"]
    assert report.kept == []
    assert (data_dir / "profile.md").read_text() == f"profile {set_name}\n"
    assert (data_dir / "sources.json").read_text() == f'{{"set": "{set_name}"}}\n'
    for path in (config, data_dir / "profile.md", data_dir / "sources.json"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert (data_dir / "runs").is_dir()
    assert load_config_file(config).data_dir == data_dir


def changed_lines(before: str, after: str) -> list[tuple[str, str]]:
    a, b = before.splitlines(), after.splitlines()
    assert len(a) == len(b)
    return [(x, y) for x, y in zip(a, b, strict=True) if x != y]


def test_generic_config_gets_only_the_system_time(paths):
    examples, config, _ = paths
    init_files(config, "generic", examples, timezone="America/Chicago")
    cfg = load_config_file(config)
    assert cfg.timezone == "America/Chicago"
    assert cfg.radio.enabled is False  # decision of 2026-11-29: the generic set starts with radio off
    assert (cfg.radio.language, cfg.radio.script_rules) == ("en", "plain")
    changes = changed_lines((examples / CONFIG_EXAMPLE).read_text(), config.read_text())
    assert len(changes) == 1  # the example config is the generic one
    assert changes[0][1].startswith('timezone = "America/Chicago"') and "# IANA name" in changes[0][1]


def test_tunisia_config_turns_the_arabic_radio_on(paths):
    examples, config, _ = paths
    init_files(config, "tunisia", examples, timezone="Africa/Tunis")
    cfg = load_config_file(config)
    assert cfg.timezone == "Africa/Tunis"
    assert cfg.radio.enabled is True
    assert (cfg.radio.language, cfg.radio.script_rules) == ("ar", "msa-tunisia")
    changes = changed_lines((examples / CONFIG_EXAMPLE).read_text(), config.read_text())
    new = [after for _, after in changes]
    assert len(new) == 4  # nothing else changed, the top-level digest language included
    assert new[0].startswith('timezone = "Africa/Tunis"')
    assert changes[1] == (changes[1][0], changes[1][0].replace("enabled = false", "enabled = true"))
    assert new[2].startswith('language = "ar"') and new[2].endswith(changes[2][0].split('"en"', 1)[1])
    assert new[3].startswith('script_rules = "msa-tunisia"') and "# prompt variant" in new[3]  # the comment is kept


def test_time_zone_defaults_to_the_system_one(paths, monkeypatch):
    examples, config, _ = paths
    monkeypatch.setattr("news_digest.init.system_timezone", lambda: "Asia/Tokyo")
    init_files(config, "tunisia", examples)
    assert load_config_file(config).timezone == "Asia/Tokyo"


def test_set_keys_only_touches_active_lines_in_the_right_table():
    text = '# language = "ar"\nlanguage = "en"  # top\n[radio]\n# language = "x"\nlanguage = "ar" # radio\n'
    out = set_keys(text, {("radio", "language"): "en"})
    assert out == '# language = "ar"\nlanguage = "en"  # top\n[radio]\n# language = "x"\nlanguage = "en" # radio\n'


def test_set_keys_sets_a_boolean_and_keeps_the_comment():
    text = "[radio]\n# enabled = true\nenabled = true   # on\n[tts]\nenabled = true\n"
    out = set_keys(text, {("radio", "enabled"): False})
    assert out == "[radio]\n# enabled = true\nenabled = false   # on\n[tts]\nenabled = true\n"


def test_set_keys_does_not_set_a_boolean_over_a_string():
    with pytest.raises(InitError, match=r"no radio\.enabled line"):
        set_keys('[radio]\nenabled = "true"\n', {("radio", "enabled"): False})


def test_set_keys_refuses_a_missing_key(paths):
    examples, config, data_dir = paths
    with pytest.raises(InitError, match=r"no radio\.script_rules line"):
        set_keys('[radio]\nlanguage = "ar"\n', {("radio", "script_rules"): "plain"})
    (examples / CONFIG_EXAMPLE).write_text(f'data_dir = "{data_dir}"\n')  # no timezone line
    with pytest.raises(InitError, match="no timezone line"):
        init_files(config, "generic", examples, timezone="UTC")
    assert not config.exists()


@pytest.mark.parametrize(
    ("set_name", "radio"),
    [("generic", (False, "en", "plain")), ("tunisia", (True, "ar", "msa-tunisia"))],
)
def test_real_examples(tmp_path, set_name, radio):
    """`init --examples <set>` with the repo's own files: config, profile and sources all load, and only the
    Tunisia set starts with the radio on (decision of 2026-11-29)."""
    config = tmp_path / "config.toml"
    data_dir = tmp_path / "data"
    examples = tmp_path / "examples"
    shutil.copytree(EXAMPLES, examples)
    text = (examples / CONFIG_EXAMPLE).read_text().replace('"~/.local/share/news-digest"', f'"{data_dir}"')
    (examples / CONFIG_EXAMPLE).write_text(text)
    init_files(config, set_name, examples, timezone="Africa/Tunis")
    profile, sources = EXAMPLE_SETS[set_name]
    assert (data_dir / "profile.md").read_bytes() == (EXAMPLES / profile).read_bytes()
    assert (data_dir / "sources.json").read_bytes() == (EXAMPLES / sources).read_bytes()
    assert load_sources(data_dir / "sources.json").sources
    r = load_config_file(config).radio
    assert (r.enabled, r.language, r.script_rules) == radio


def test_never_overwrites_existing_files(paths):
    examples, config, data_dir = paths
    init_files(config, "generic", examples)  # makes the config and the data folder
    config.write_text(config.read_text() + "# my edit\n")
    (data_dir / "profile.md").write_text("my profile")
    (data_dir / "sources.json").unlink()
    report = init_files(config, "tunisia", examples)
    assert report.kept == [config, data_dir / "profile.md"]
    assert report.written == [data_dir / "sources.json"]
    assert config.read_text().endswith("# my edit\n")
    assert (data_dir / "profile.md").read_text() == "my profile"
    assert (data_dir / "sources.json").read_text() == '{"set": "tunisia"}\n'
    again = init_files(config, "tunisia", examples)
    assert again.written == []
    assert len(again.kept) == 3


def test_a_broken_link_counts_as_existing(paths, tmp_path):
    examples, config, _ = paths
    config.parent.mkdir()
    config.symlink_to(tmp_path / "nowhere.toml")
    with pytest.raises(InitError):  # the link is kept, and its target does not load
        init_files(config, "generic", examples)
    assert config.is_symlink()
    assert not (tmp_path / "nowhere.toml").exists()


def test_uses_the_data_folder_of_an_existing_config(paths, tmp_path):
    examples, config, _ = paths
    other = tmp_path / "other-data"
    config.parent.mkdir()
    config.write_text(f'data_dir = "{other}"\n')
    report = init_files(config, "generic", examples)
    assert report.kept == [config]
    assert (other / "profile.md").read_text() == "profile generic\n"


def test_a_bad_existing_config_copies_nothing(paths):
    examples, config, data_dir = paths
    config.parent.mkdir()
    config.write_text("unknown_key = 1\n")
    with pytest.raises(InitError) as exc:
        init_files(config, "generic", examples)
    assert any("unknown_key" in e for e in exc.value.errors)
    assert any("not copied" in e for e in exc.value.errors)
    assert config.read_text() == "unknown_key = 1\n"
    assert not data_dir.exists()


def test_a_missing_example_writes_nothing(paths):
    examples, config, data_dir = paths
    (examples / "sources.tunisia.json").unlink()
    with pytest.raises(InitError, match=r"sources\.tunisia\.json"):
        init_files(config, "tunisia", examples)
    assert not config.exists()
    assert not data_dir.exists()


def test_unknown_set_is_refused(paths):
    examples, config, _ = paths
    with pytest.raises(InitError, match="unknown example set"):
        init_files(config, "france", examples)
    assert not config.exists()


# --- the example files in the repo ---------------------------------------------------------------------------


def test_examples_dir_is_the_repo_examples_in_a_source_checkout():
    assert examples_dir() == EXAMPLES


def test_generic_examples_load():
    cfg = load_config_file(EXAMPLES / CONFIG_EXAMPLE)
    profile = (EXAMPLES / "profile.example.md").read_text(encoding="utf-8")
    for area in cfg.digest.areas:
        assert f"`{area.id}`" in profile
    sources = load_sources(EXAMPLES / "sources.example.json")
    assert sources.sources
    assert not any("news.google.com" in (s.url or "") for s in sources.sources)


def test_tunisia_profile_names_every_area():
    cfg = load_config_file(EXAMPLES / CONFIG_EXAMPLE)
    profile = (EXAMPLES / "profile.tunisia.md").read_text(encoding="utf-8")
    for area in cfg.digest.areas:
        assert f"`{area.id}`" in profile


@pytest.mark.parametrize("name", ["profile.example.md", "profile.tunisia.md", "sources.example.json"])
def test_examples_follow_the_writing_rules(name):
    assert "—" not in (EXAMPLES / name).read_text(encoding="utf-8")


# --- the command -------------------------------------------------------------------------------------------


def args_for(config: Path, examples: str | None, docker: bool = False) -> argparse.Namespace:
    return argparse.Namespace(config=str(config), examples=examples, docker=docker)


@pytest.fixture
def cli_paths(paths, monkeypatch):
    examples, config, data_dir = paths
    monkeypatch.setattr("news_digest.resources.examples_dir", lambda: examples)
    # The example config uses port 8765 (the old app's port): no test may bind it, even for a moment.
    monkeypatch.setattr("news_digest.ports.port_free", lambda port: pytest.fail(f"real port probe on {port}"))
    return config, data_dir


def test_cli_with_flag(cli_paths, capsys):
    config, data_dir = cli_paths
    assert cli.cmd_init(args_for(config, "tunisia"), is_free=lambda port: True) == 0
    out = capsys.readouterr().out
    assert f"wrote {config}" in out
    assert "news-digest doctor" in out
    assert (data_dir / "profile.md").read_text() == "profile tunisia\n"


def test_cli_asks_when_interactive(cli_paths):
    config, data_dir = cli_paths
    asked = []
    code = cli.cmd_init(
        args_for(config, None),
        ask=lambda prompt: asked.append(prompt) or "1",
        interactive=True,
        is_free=lambda port: True,
    )
    assert code == 0
    assert "tunisia" in asked[0]
    assert (data_dir / "profile.md").read_text() == "profile generic\n"


def test_cli_bad_answer_writes_nothing(cli_paths, capsys):
    config, _ = cli_paths
    assert cli.cmd_init(args_for(config, None), ask=lambda prompt: "7", interactive=True) == 2
    assert "nothing was written" in capsys.readouterr().err
    assert not config.exists()


def test_cli_uses_the_generic_set_without_a_terminal(cli_paths):
    config, data_dir = cli_paths

    def no_question(prompt):
        raise AssertionError("asked without a terminal")

    assert cli.cmd_init(args_for(config, None), ask=no_question, interactive=False, is_free=lambda port: True) == 0
    assert (data_dir / "profile.md").read_text() == "profile generic\n"


@pytest.mark.parametrize("answer", ["", "eof"])
def test_cli_enter_or_end_of_input_chooses_generic(cli_paths, answer):
    config, data_dir = cli_paths

    def ask(prompt):
        assert "(Enter: 1)" in prompt
        if answer == "eof":
            raise EOFError
        return answer

    assert cli.cmd_init(args_for(config, None), ask=ask, interactive=True, is_free=lambda port: True) == 0
    assert (data_dir / "profile.md").read_text() == "profile generic\n"


def test_cli_prompt_names_no_person():
    assert "Daly" not in cli.EXAMPLE_PROMPT and "profile for someone in Tunisia" in cli.EXAMPLE_PROMPT


def test_cli_reports_a_bad_config(cli_paths, capsys):
    config, _ = cli_paths
    config.parent.mkdir()
    config.write_text("[server]\nport = 0\n")
    assert cli.main(["--config", str(config), "init", "--examples", "generic"]) == 1
    err = capsys.readouterr().err
    assert f"kept  {config}" in err
    assert "server.port" in err


def test_packaged_examples_win(tmp_path, monkeypatch):
    package = tmp_path / "news_digest"
    shutil.copytree(EXAMPLES, package / "examples")
    monkeypatch.setattr("news_digest.resources.PACKAGE_DIR", package)
    assert examples_dir() == package / "examples"


def test_cli_hints_a_free_port_when_the_port_is_busy(cli_paths, capsys):
    config, _ = cli_paths
    busy = {8765, 8766}
    code = cli.cmd_init(args_for(config, "generic"), is_free=lambda port: port not in busy)
    assert code == 0
    out = capsys.readouterr().out
    assert "Note: port 8765 ([server] port) is in use on 127.0.0.1; set [server] port = 8767" in out


def test_cli_no_hint_when_the_port_is_free(cli_paths, capsys):
    config, _ = cli_paths
    assert cli.cmd_init(args_for(config, "generic"), is_free=lambda port: True) == 0
    assert "Note:" not in capsys.readouterr().out


def test_every_example_file_is_in_the_repo_and_packed_into_the_wheel():
    import tomllib

    for name in (CONFIG_EXAMPLE, *(n for pair in EXAMPLE_SETS.values() for n in pair)):
        assert (EXAMPLES / name).is_file(), name
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force["examples"] == "news_digest/examples"


def test_the_music_and_its_notice_are_packed_into_the_wheel():
    import tomllib

    from news_digest.radio.music import BUNDLED

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force["music"] == "news_digest/music"
    assert force["MUSIC.md"] == "news_digest/music/MUSIC.md"  # the license notice travels with the tracks
    assert (ROOT / "MUSIC.md").is_file()
    for track in BUNDLED:
        assert (ROOT / track.value).is_file(), track.value


# --- init --docker (the first start of the Docker image) ------------------------------------------------------


def test_docker_config_is_login_mode_with_the_data_next_to_the_config(tmp_path):
    folder = tmp_path / "data"
    config = folder / "config.toml"
    report = init_files(config, "generic", EXAMPLES, timezone="Europe/Berlin", docker=True)
    assert report.written == [config, folder / "profile.md", folder / "sources.json"]
    cfg = load_config_file(config)
    assert cfg.data_dir == folder
    assert (cfg.server.remote_access, cfg.server.bind) == ("login", "0.0.0.0")
    assert cfg.server.secure_cookies is True
    assert cfg.timezone == "Europe/Berlin"
    assert cfg.radio.enabled is False
    changes = changed_lines((EXAMPLES / CONFIG_EXAMPLE).read_text(), config.read_text())
    assert len(changes) == 4  # data_dir, timezone, remote_access and bind
    assert any(after.startswith('remote_access = "login"') and "# " in after for _, after in changes)


def test_cli_docker_needs_no_terminal_and_reads_the_set_and_time_zone_from_the_environment(
    tmp_path, monkeypatch, capsys
):
    config = tmp_path / "data" / "config.toml"
    monkeypatch.setenv(cli.ENV_EXAMPLES, "tunisia")
    monkeypatch.setenv("TZ", "America/Chicago")
    assert cli.cmd_init(args_for(config, None, docker=True), interactive=False) == 0
    out = capsys.readouterr().out
    assert "docker compose exec app news-digest user add --email you@example.com --admin" in out
    assert "trusted_proxies" in out and "/run/secrets" in out
    cfg = load_config_file(config)
    assert cfg.timezone == "America/Chicago"
    assert cfg.radio.enabled is True  # the tunisia set
    assert (tmp_path / "data" / "profile.md").read_bytes() == (EXAMPLES / "profile.tunisia.md").read_bytes()


def test_cli_docker_flag_wins_over_the_environment(tmp_path, monkeypatch):
    config = tmp_path / "data" / "config.toml"
    monkeypatch.setenv(cli.ENV_EXAMPLES, "tunisia")
    assert cli.cmd_init(args_for(config, "generic", docker=True), interactive=False) == 0
    assert load_config_file(config).radio.enabled is False


def test_cli_docker_refuses_an_unknown_set_in_the_environment(tmp_path, monkeypatch, capsys):
    config = tmp_path / "data" / "config.toml"
    monkeypatch.setenv(cli.ENV_EXAMPLES, "mars")
    assert cli.cmd_init(args_for(config, None, docker=True), interactive=False) == 2
    assert cli.ENV_EXAMPLES in capsys.readouterr().err
    assert not config.exists()


def test_cli_docker_keeps_an_existing_config(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv(cli.ENV_EXAMPLES, raising=False)
    folder = tmp_path / "data"
    folder.mkdir()
    config = folder / "config.toml"
    config.write_text(f'data_dir = "{folder}"\n')
    assert cli.cmd_init(args_for(config, None, docker=True), interactive=False) == 0
    assert f"kept  {config}" in capsys.readouterr().out
    assert config.read_text() == f'data_dir = "{folder}"\n'
    assert (folder / "profile.md").is_file()  # still copied into the existing config's data folder
