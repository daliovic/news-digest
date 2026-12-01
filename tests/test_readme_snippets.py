"""The README, MUSIC.md and the docs/ guides stay true to the code: every `toml` block loads with
the config loader, every `news-digest` command in a `sh` block parses with the CLI parser, and every inline
`news-digest ...` code span in the README names a real command and real flags."""

import argparse
import re
import shlex
import tomllib
from pathlib import Path

import pytest

from news_digest import cli, config
from news_digest.config import parse_config

ROOT = Path(__file__).resolve().parent.parent
DOCS = (
    "README.md",
    "MUSIC.md",
    "docs/9router.md",
    "docs/docker.md",
    "docs/providers.md",
    "docs/radio.md",
    "docs/remote-access.md",
    "docs/source-finder.md",
)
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


# Inline spans such as `news-digest radio <run_id>`. A span can leave out required arguments (`news-digest radio`),
# so it is not parsed in full: its command and each of its flags must exist. Spans with `<command>` are skipped.
README_SPANS = [
    span
    for span in re.findall(r"`(news-digest(?: [^`]*)?)`", (ROOT / "README.md").read_text(encoding="utf-8"))
    if "<command>" not in span
]


def flags_of(parser: argparse.ArgumentParser) -> set[str]:
    return {flag for action in parser._actions for flag in action.option_strings}


def subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    found = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    assert len(found) == 1
    return found[0].choices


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


def test_provider_text_examples_select_their_method(tmp_path):
    methods = []
    for name, _, body in TOML_BLOCKS:
        data = tomllib.loads(body)
        if name == "docs/providers.md" and "method" in data.get("text", {}):
            methods.append(parse_config(data, tmp_path / "c.toml").text.method)
    assert methods == ["claude_cli", "openai_compat", "anthropic_compat"]


@pytest.mark.parametrize("item", COMMANDS, ids=lambda c: f"{c[0]}:{c[1]}:{' '.join(c[2][1:3])}")
def test_command_parses_with_the_cli(item):
    _, _, argv = item
    args = cli.build_parser().parse_args(argv[1:])
    assert args.command in cli.COMMANDS


def test_readme_has_inline_command_spans():
    assert len(README_SPANS) >= 4


@pytest.mark.parametrize("span", README_SPANS)
def test_inline_command_span_names_a_real_command_and_flags(span):
    words = shlex.split(span)[1:]
    parser = cli.build_parser()
    top_flags = flags_of(parser)
    while words and words[0].startswith("-"):  # global flags such as --config <path>
        assert words.pop(0) in top_flags, span
        if words and not words[0].startswith("-") and words[0] not in cli.COMMANDS:
            words.pop(0)  # the flag's value
    assert words and words[0] in cli.COMMANDS, span
    command = subparsers(parser)[words[0]]
    nested = [a for a in command._actions if isinstance(a, argparse._SubParsersAction)]
    if nested:  # a command with actions, like `user add`
        assert len(words) > 1 and words[1] in nested[0].choices, f"{span}: {words[1:2]} is not an action"
        command, words = nested[0].choices[words[1]], words[1:]
    command_flags = flags_of(command)
    for word in words[1:]:
        if word.startswith("-"):
            assert word in command_flags, f"{span}: {word} is not a flag of {words[0]}"
