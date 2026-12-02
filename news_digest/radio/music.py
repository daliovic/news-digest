"""The music of the radio episode: the two bundled tracks (MUSIC.md) or the user's own file (spec 4.4, 7 step 7).

A music setting (`[radio] music` in config, `music` in prefs) is either a bundled path `music/<file>` or an
absolute path to the user's own file. The bundled tracks are not under the MIT License; their credit goes into
`episode.json`, the MP3's ID3 comment, the player page and the about page.

Where the bundled files are: in a source checkout (and an editable install) the `music/` folder sits next to the
`news_digest` package; a built wheel puts it inside the package (`[tool.hatch.build.targets.wheel.force-include]`
in pyproject.toml). `music_dir()` looks in the package first, then next to it.
"""

from dataclasses import asdict, dataclass
from pathlib import Path

from news_digest.config import Config

PIXABAY_LICENSE = "Pixabay Content License"
PIXABAY_LICENSE_URL = "https://pixabay.com/service/license-summary/"


@dataclass(frozen=True)
class Track:
    value: str  # the setting: "music/<file>" or an absolute path
    title: str
    author: str | None
    source_url: str | None  # the track's page (None for the user's own file)
    license: str | None
    bundled: bool

    @property
    def file(self) -> str:
        return Path(self.value).name

    @property
    def label(self) -> str:
        """For the settings form."""
        who = f" by {self.author}" if self.author else ""
        return f"{self.title}{who}" + (" (bundled)" if self.bundled else " (your file)")

    def credit(self) -> str:
        """One line for the ID3 comment and the player page."""
        if not self.bundled:
            return f"Music: {self.file} (your own file)"
        parts = [f'Music: "{self.title}"']
        if self.author:
            parts.append(f"by {self.author}")
        if self.license:
            parts.append(f"({self.license})")
        line = " ".join(parts)
        return f"{line}, {self.source_url}" if self.source_url else line

    def as_episode(self) -> dict:
        """The `music` block of episode.json (spec 4.6)."""
        data = asdict(self)
        return {"file": self.file, **{k: data[k] for k in ("title", "author", "source_url", "license")}}


# Titles, authors and pages as on Pixabay (owner decision, 2026-11-29). Keep them the same as MUSIC.md.
BUNDLED = (
    Track(
        "music/nastelbom-breaking-news-news-629327.mp3",
        "Breaking News - News",
        "NastelBom",
        "https://pixabay.com/music/main-title-breaking-news-news-629327/",
        PIXABAY_LICENSE,
        True,
    ),
    Track(
        "music/krasnoshchok-news-breaking-news-607255.mp3",
        "News - Breaking News",
        "Krasnoshchok",
        "https://pixabay.com/music/main-title-news-breaking-news-607255/",
        PIXABAY_LICENSE,
        True,
    ),
)


def music_dir() -> Path:
    """The folder of the bundled tracks (inside the package in a wheel, next to it in a checkout)."""
    package = Path(__file__).resolve().parent.parent
    for folder in (package / "music", package.parent / "music"):
        if folder.is_dir():
            return folder
    return package.parent / "music"


def track_for(value: str) -> Track:
    """The track of a music setting. A file that is not bundled has no known author or license."""
    for track in BUNDLED:
        if track.value == value:
            return track
    return Track(value, Path(value).stem, None, None, None, False)


def resolve(value: str) -> Path:
    """The file of a music setting."""
    if value.startswith("music/"):
        return music_dir() / Path(value).name
    return Path(value)


def choices(cfg: Config) -> tuple[Track, ...]:
    """The tracks the preferences form offers: the bundled ones, and the config's own file when it has one."""
    if any(t.value == cfg.radio.music for t in BUNDLED):
        return BUNDLED
    return (*BUNDLED, track_for(cfg.radio.music))


def is_choice(cfg: Config, value: object) -> bool:
    return isinstance(value, str) and any(t.value == value for t in choices(cfg))
