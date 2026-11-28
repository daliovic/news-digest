"""`news-digest init`: write config.toml and copy an example profile and sources (plan T9.1).

Rules:
- An existing file is never overwritten. Each file is created with O_EXCL, so even a file that appears between
  the check and the write is kept.
- The profile and sources go into the data folder named by the config (the one just written, or the one that was
  already there). When that config does not load, nothing is copied and the errors are shown.
- All example files are checked before anything is written, so a missing example writes nothing.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from news_digest.config import ConfigError, ensure_data_dir, load_config_file

CONFIG_EXAMPLE = "config.example.toml"
# The two example sets of spec section 1: generic ones, and Daly's Tunisia profile and feeds.
EXAMPLE_SETS = {
    "generic": ("profile.example.md", "sources.example.json"),
    "tunisia": ("profile.tunisia.md", "sources.tunisia.json"),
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

    def lines(self) -> list[str]:
        out = [f"wrote {p}" for p in self.written]
        out += [f"kept  {p} (it already exists, not changed)" for p in self.kept]
        return out


def init_files(config_path: Path, example_set: str, examples: Path) -> InitReport:
    """Write the config at `config_path` and copy the chosen example set into the config's data folder."""
    if example_set not in EXAMPLE_SETS:
        raise InitError([f"unknown example set {example_set!r} (choose: {', '.join(EXAMPLE_SETS)})"])
    profile_name, sources_name = EXAMPLE_SETS[example_set]
    sources = {name: examples / name for name in (CONFIG_EXAMPLE, profile_name, sources_name)}
    missing = [str(p) for p in sources.values() if not p.is_file()]
    if missing:
        raise InitError([f"example file not found: {p}" for p in missing])

    report = InitReport()
    _copy_new(sources[CONFIG_EXAMPLE], config_path, report)
    try:
        cfg = load_config_file(config_path)
    except ConfigError as e:
        raise InitError(
            [*e.errors, "the profile and sources were not copied: fix the config, then run `news-digest init` again"],
            report.lines(),
        ) from None
    data_dir = ensure_data_dir(cfg)
    _copy_new(sources[profile_name], data_dir / "profile.md", report)
    _copy_new(sources[sources_name], data_dir / "sources.json", report)
    return report


def _copy_new(source: Path, target: Path, report: InitReport) -> None:
    """Copy `source` to `target` unless `target` exists (a file, a folder or a link, even a broken one)."""
    if target.exists() or target.is_symlink():
        report.kept.append(target)
        return
    data = source.read_bytes()
    target.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    except FileExistsError:
        report.kept.append(target)
        return
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    report.written.append(target)
