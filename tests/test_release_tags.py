"""scripts/release_tags.py: a release tag must match __version__, and only a final release moves :latest."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "release_tags.py"
spec = importlib.util.spec_from_file_location("release_tags", SCRIPT)
release_tags = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_tags)


@pytest.mark.parametrize(
    ("version", "latest"),
    [
        ("0.1.0", "true"),
        ("1.10.2", "true"),
        ("0.2.0rc1", "false"),
        ("0.2.0a1", "false"),
        ("0.2.0b3", "false"),
        ("0.1.0.dev0", "false"),
        ("0.1.0.post1", "false"),
    ],
)
def test_only_a_final_release_moves_latest(version, latest):
    assert release_tags.release_tags(f"v{version}", version) == {"version": version, "latest": latest}


@pytest.mark.parametrize(
    ("tag", "version"),
    [("v0.1.1", "0.1.0"), ("0.1.0", "0.1.0"), ("v0.2.0-rc1", "0.2.0-rc1"), ("vnext", "next")],
)
def test_a_tag_that_does_not_match_or_a_bad_version_is_refused(tag, version):
    with pytest.raises(ValueError):
        release_tags.release_tags(tag, version)


def test_the_package_version_is_read_from_the_package():
    from news_digest import __version__

    assert release_tags.package_version() == __version__


def test_command_line_prints_the_github_output_lines():
    run = subprocess.run(
        [sys.executable, str(SCRIPT), "v0.2.0rc1", "0.2.0rc1"], capture_output=True, text=True, check=False
    )
    assert run.returncode == 0
    assert run.stdout.splitlines() == ["version=0.2.0rc1", "latest=false"]
    bad = subprocess.run([sys.executable, str(SCRIPT), "v9.9.9", "0.1.0"], capture_output=True, text=True, check=False)
    assert bad.returncode == 1 and "does not match" in bad.stderr
