"""Files that ship with the app but live outside the Python package in the repo (examples).

The wheel carries `examples/` as `news_digest/examples` (hatch `force-include` in pyproject.toml). A source
checkout (`uv run`, an editable install) has no such folder inside the package, so the repo's own `examples/`
next to the package is used instead.
"""

from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent


def examples_dir() -> Path:
    packaged = PACKAGE_DIR / "examples"
    if packaged.is_dir():
        return packaged
    return PACKAGE_DIR.parent / "examples"
