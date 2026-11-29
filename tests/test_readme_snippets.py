"""The README and MUSIC.md stay true to the code: every `toml` block loads with the config loader, and every
`news-digest` command in a `sh` block parses with the CLI parser."""

import re
import shlex
import tomllib
from pathlib import Path

import pytest

from news_digest import cli, config
from news_digest.config import parse_config

ROOT = Path(__file__).resolve().parent.parent
DOCS = ("README.md", "MUSIC.md")
FENCE = re.compile(r"^```(\w+)\n(.*?)^```", re.MULTILINE | re.DOTALL)


@pytest.fixture(autouse=True)
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TZ", "Europe/Paris")
    monkeypatch.delenv(config.ENV_CONFIG, raising=False)
    return home


def blocks(lang: str) -> list[tuple[str, int, str]]:
    found = []
    for name in DOCS:
        text = (ROOT / name).read_text(encoding="utf-8")
        for m in FENCE.finditer(text):
            if m[1] == lang:
                found.append((name, text.count("\n", 0, m.start()) + 1, m[2]))
    return found


TOML_BLOCKS = blocks("toml")
COMMANDS = [
    (name, line, cmd)
    for name, line, body in blocks("sh")
    for cmd in (shlex.split(row, comments=True) for row in body.splitlines())
    if cmd and cmd[0] == "news-digest"
]


def block_id(item: tuple[str, int, str]) -> str:
    return f"{item[0]}:{item[1]}"


def test_the_docs_have_snippets():
    assert len(TOML_BLOCKS) >= 8
    assert {cmd[1] for _, _, cmd in COMMANDS} >= {"init", "doctor", "serve", "install-service", "import"}


@pytest.mark.parametrize("item", TOML_BLOCKS, ids=block_id)
def test_toml_block_loads_as_a_config_fragment(item, tmp_path):
    name, line, body = item
    data = tomllib.loads(body)
    cfg = parse_config(data, tmp_path / f"{name}-{line}.toml")
    assert cfg.warnings == ()


def test_readme_text_examples_select_their_method(tmp_path):
    methods = []
    for _, _, body in TOML_BLOCKS:
        data = tomllib.loads(body)
        if "method" in data.get("text", {}):
            methods.append(parse_config(data, tmp_path / "c.toml").text.method)
    assert methods == ["claude_cli", "openai_compat", "anthropic_compat"]


@pytest.mark.parametrize("item", COMMANDS, ids=lambda c: f"{c[0]}:{c[1]}:{' '.join(c[2][1:3])}")
def test_command_parses_with_the_cli(item):
    _, _, argv = item
    args = cli.build_parser().parse_args(argv[1:])
    assert args.command in cli.COMMANDS
