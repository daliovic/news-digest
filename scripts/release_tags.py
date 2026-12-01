"""Which image tags a release tag gets (.github/workflows/docker.yml). Standard library only.

Usage: python scripts/release_tags.py <git tag> [package version]
The git tag must be "v" + the package version (news_digest.__version__, PEP 440). Prints `version=<version>` and
`latest=true|false`, the lines the workflow appends to $GITHUB_OUTPUT. Only a final release (like 0.1.0, no dev,
a, b, rc or post part) moves `:latest`, so a pre-release or a dev build never replaces it.
Exit 1 when the tag does not match the version or the version is not a PEP 440 version this project uses.
"""

import re
import sys
from pathlib import Path

PUBLIC_VERSION = re.compile(r"^[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?(\.post[0-9]+)?(\.dev[0-9]+)?$")
FINAL = re.compile(r"^[0-9]+(\.[0-9]+)*$")
INIT = Path(__file__).resolve().parent.parent / "news_digest" / "__init__.py"


def package_version(init: Path = INIT) -> str:
    m = re.search(r'^__version__ = "([^"]+)"$', init.read_text(encoding="utf-8"), re.MULTILINE)
    if not m:
        raise SystemExit(f"no __version__ in {init}")
    return m.group(1)


def release_tags(tag: str, version: str) -> dict[str, str]:
    """{"version": ..., "latest": "true" | "false"}; ValueError when the tag or version is not usable."""
    if not PUBLIC_VERSION.fullmatch(version):
        raise ValueError(f"__version__ {version} is not a PEP 440 version like 1.2.3, 1.2.3rc1 or 1.2.3.dev0")
    if tag != f"v{version}":
        raise ValueError(f"tag {tag} does not match __version__ {version} (expected v{version})")
    return {"version": version, "latest": "true" if FINAL.fullmatch(version) else "false"}


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 2):
        print(__doc__, file=sys.stderr)
        return 2
    tag = argv[0]
    version = argv[1] if len(argv) == 2 else package_version()
    try:
        out = release_tags(tag, version)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    print("\n".join(f"{k}={v}" for k, v in out.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
