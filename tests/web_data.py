"""Build a data folder from the synthetic fixtures for the web tests and screenshots."""

import shutil
from pathlib import Path

from news_digest.config import parse_config

FIXTURES = Path(__file__).resolve().parent / "fixtures"
V2_RUN = "2026-11-28-0800"
V2_EARLIER = "2026-11-27-0800"
V1_RUNS = ("2026-11-22-0800", "2026-11-23-0800")


def make_data_dir(root: Path) -> Path:
    """<root>/runs/ with the v2 run, its earlier run and the two v1 runs."""
    runs = root / "runs"
    latest = runs / V2_RUN
    latest.mkdir(parents=True)
    for name in ("raw.json", "brief.txt", "articles.json"):
        shutil.copy(FIXTURES / name, latest / name)
    shutil.copy(FIXTURES / "digest.v2.json", latest / "digest.json")
    shutil.copytree(FIXTURES / "runs" / V2_EARLIER, runs / V2_EARLIER)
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
