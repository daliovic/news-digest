"""`news-digest init`: write config.toml and copy an example profile and sources (plan T9.1).

Rules:
- An existing file is never overwritten. Each file is created with O_EXCL, so even a file that appears between
  the check and the write is kept.
- The profile and sources go into the data folder named by the config (the one just written, or the one that was
  already there). When that config does not load, nothing is copied and the errors are shown.
- All example files are checked before anything is written, so a missing example writes nothing.
- The config is the example config with a few keys changed for the chosen set (comments are kept): `timezone`
  becomes the system time zone. The example config is the generic one, with the radio off (it needs a TTS key;
  decision of 2026-11-29), in English with the `plain` script rules. The Tunisia set turns the radio on, in
  Arabic with the `msa-tunisia` rules.
- `copy_examples` is the copy step alone; the web setup page (`web/setup.py`) uses it too.
- `init --docker` (the first start of the Docker image) also sets login mode for a container: `data_dir` becomes
  the folder of the config (`/data` in the image), `[server] remote_access = "login"` and `bind = "0.0.0.0"`.
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from news_digest.config import Config, ConfigError, ensure_data_dir, load_config_file, system_timezone

CONFIG_EXAMPLE = "config.example.toml"
# The two example sets of spec section 1: generic ones (the default), and a Tunisia profile and feeds.
EXAMPLE_SETS = {
    "generic": ("profile.example.md", "sources.example.json"),
    "tunisia": ("profile.tunisia.md", "sources.tunisia.json"),
}
# Keys of the example config changed per set, as (table, key) -> value. "" is the top level.
TUNISIA_RADIO: dict[tuple[str, str], str | bool] = {
    ("radio", "enabled"): True,
    ("radio", "language"): "ar",
    ("radio", "script_rules"): "msa-tunisia",
}
# Login mode inside a container (`init --docker`): the app listens on every address of the container, and only the
# published port or the reverse proxy reaches it.
DOCKER_SERVER: dict[tuple[str, str], str | bool] = {
    ("server", "remote_access"): "login",
    ("server", "bind"): "0.0.0.0",
}
FILE_MODE = 0o600
DIR_MODE = 0o700


class InitError(Exception):
    def __init__(self, errors: list[str], lines: list[str] | None = None):
        self.errors = list(errors)
        self.lines = list(lines or [])  # what was written or kept before the error
        super().__init__("\n".join(self.errors))


@dataclass
class InitReport:
    written: list[Path] = field(default_factory=list)
    kept: list[Path] = field(default_factory=list)
    config: Config | None = None  # the config that was written or kept, once it loads

    def lines(self) -> list[str]:
        out = [f"wrote {p}" for p in self.written]
        out += [f"kept  {p} (it already exists, not changed)" for p in self.kept]
        return out


def init_files(
    config_path: Path,
    example_set: str,
    examples: Path,
    timezone: str | None = None,
    docker: bool = False,
) -> InitReport:
    """Write the config at `config_path` and copy the chosen example set into the config's data folder.

    `timezone` is the IANA name written into the config (default: the system time zone, which reads `TZ` first).
    `docker` writes the container config: login mode on 0.0.0.0, with the data folder next to the config.
    """
    sources = example_files(example_set, examples, CONFIG_EXAMPLE)

    changes: dict[tuple[str, str], str | bool] = {("", "timezone"): timezone or system_timezone()}
    if example_set == "tunisia":
        changes.update(TUNISIA_RADIO)
    if docker:
        changes[("", "data_dir")] = str(config_path.absolute().parent)
        changes.update(DOCKER_SERVER)
    config_text = set_keys(sources[CONFIG_EXAMPLE].read_text(encoding="utf-8"), changes)

    report = InitReport()
    _write_new(config_text.encode("utf-8"), config_path, report)
    try:
        cfg = load_config_file(config_path)
    except ConfigError as e:
        raise InitError(
            [*e.errors, "the profile and sources were not copied: fix the config, then run `news-digest init` again"],
            report.lines(),
        ) from None
    report.config = cfg
    copy_examples(ensure_data_dir(cfg), example_set, examples, report)
    return report


def example_files(example_set: str, examples: Path, *extra: str) -> dict[str, Path]:
    """The example files of one set (its profile and sources, plus `extra` names), by file name. Raises InitError
    for an unknown set or a missing file, so nothing is written when one is missing."""
    if example_set not in EXAMPLE_SETS:
        raise InitError([f"unknown example set {example_set!r} (choose: {', '.join(EXAMPLE_SETS)})"])
    files = {name: examples / name for name in (*extra, *EXAMPLE_SETS[example_set])}
    missing = [str(p) for p in files.values() if not p.is_file()]
    if missing:
        raise InitError([f"example file not found: {p}" for p in missing])
    return files


def copy_examples(data_dir: Path, example_set: str, examples: Path, report: InitReport | None = None) -> InitReport:
    """Copy the profile and sources of one example set into `data_dir` as `profile.md` and `sources.json`. A file
    that exists is kept (the same rule as `init`). Used by `init` and by the web setup page."""
    report = report if report is not None else InitReport()
    files = example_files(example_set, examples)
    profile_name, sources_name = EXAMPLE_SETS[example_set]
    _write_new(files[profile_name].read_bytes(), data_dir / "profile.md", report)
    _write_new(files[sources_name].read_bytes(), data_dir / "sources.json", report)
    return report


TABLE_LINE = re.compile(r"^\s*\[+\s*([A-Za-z0-9_.-]+)\s*\]+")


def set_keys(text: str, changes: dict[tuple[str, str], str | bool]) -> str:
    """Set the string or boolean value of `key = ...` lines in their tables, keeping the rest of each line (its
    comment). A string replaces a `"..."` value and a boolean replaces `true` or `false`.

    Only active lines are changed (a commented-out example line is not). Raises InitError when a key is not found,
    so a changed example config cannot silently keep the old value.
    """
    lines = text.splitlines(keepends=True)
    table = ""
    found: set[tuple[str, str]] = set()
    for i, line in enumerate(lines):
        header = TABLE_LINE.match(line)
        if header:
            table = header.group(1)
            continue
        for (t, key), value in changes.items():
            if t != table or (t, key) in found:
                continue
            old = r"(true|false)\b" if isinstance(value, bool) else r'"[^"\\]*"'
            m = re.match(rf"^(\s*{re.escape(key)}\s*=\s*){old}", line)
            if m:
                lines[i] = m.group(1) + _toml_value(value) + line[m.end() :]
                found.add((t, key))
    missing = [f"{t + '.' if t else ''}{k}" for t, k in changes if (t, k) not in found]
    if missing:
        raise InitError([f"the example config has no {key} line to set" for key in missing])
    return "".join(lines)


def _toml_value(value: str | bool) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if not re.fullmatch(r"[A-Za-z0-9_+/.-]+", value):
        raise InitError([f"unexpected value {value!r} for the config"])
    return f'"{value}"'


def _write_new(data: bytes, target: Path, report: InitReport) -> None:
    """Write `data` to `target` unless `target` exists (a file, a folder or a link, even a broken one)."""
    if target.exists() or target.is_symlink():
        report.kept.append(target)
        return
    target.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    except FileExistsError:
        report.kept.append(target)
        return
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    report.written.append(target)
