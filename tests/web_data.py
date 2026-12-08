"""Build a data folder from the synthetic fixtures for the web tests and screenshots."""

import shutil
from pathlib import Path

from news_digest.config import parse_config

FIXTURES = Path(__file__).resolve().parent / "fixtures"
RUN = "2026-11-28-0800"  # the current digest (fixtures/digest.json)
# Runs with a digest of an older app version: the classic flow before 0.2 and two of the imported archive.
OLD_RUNS = ("2026-11-27-0800", "2026-11-23-0800", "2026-11-22-0800")
OLD_RUN = OLD_RUNS[0]  # the classic flow before 0.2
V1_RUNS = ("2026-11-22-0800", "2026-11-23-0800")


def make_data_dir(root: Path) -> Path:
    """<root>/runs/ with the current run and three runs with an older digest."""
    runs = root / "runs"
    latest = runs / RUN
    latest.mkdir(parents=True)
    for name in ("raw.json", "articles.json", "digest.json"):
        shutil.copy(FIXTURES / name, latest / name)
    shutil.copytree(FIXTURES / "runs" / OLD_RUNS[0], runs / OLD_RUNS[0])
    for run_id in V1_RUNS:
        shutil.copytree(FIXTURES / "v1" / "archive" / run_id, runs / run_id)
    shutil.copy(FIXTURES / "v1" / "profile.md", root / "profile.md")
    shutil.copy(FIXTURES / "sources.json", root / "sources.json")
    return root


def make_config(data_dir: Path, **server):
    """A config for the fixtures (areas and time zone as in examples/config.example.toml)."""
    data = {
        "data_dir": str(data_dir),
        "timezone": "Africa/Tunis",
        "server": {"port": 8790, **server},
        "text": {"method": "claude_cli", "model": "sonnet", "models": ["haiku", "sonnet", "opus"]},
    }
    return parse_config(data, data_dir / "config.toml")
