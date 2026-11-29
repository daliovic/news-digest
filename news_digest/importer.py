"""`news-digest import`: bring an old `~/news-digests` archive into the new data folder (plan T1.3).

Every source is read only: the archive, the old `profile.md` and the old `sources.json` are opened for reading
and nothing is ever written next to them. The data folder must not be inside the archive, nor the archive
inside the data folder.

What is imported:
- run folders `<archive>/<run_id>/` with a readable `digest.json`: the files `raw.json`, `brief.txt`,
  `digest.json` and `articles.json` are copied to `<data_dir>/runs/<run_id>/` (other files, such as the old
  `digest.html`, are not), and a `runs` row is created: status `ok`, method `claude_cli`, model and cost
  unknown (NULL), `created_at` from `raw.json` `generated_at`, `window_hours`, `items` and `feed_errors` from
  `raw.json`;
- `feedback.json` events become `feedback` rows. A `ref-<N>` key becomes the ref `N`; a story slug and a
  headline slug are kept as they are (tests/fixtures/README.md);
- `settings.json`: `model` (only when it is in `[text] models`), `window`, `muted_sources` and `muted_topics`
  become prefs;
- `profile.md` is copied, and `sources.json` is converted: each subreddit of the old `"reddit"` map becomes a
  `"type": "reddit"` source in that section, named `r/<subreddit>`, with the old limit of 8 posts.

Nothing already in the data folder is replaced: a run that exists (folder or row) is skipped, a pref that is
set is kept (the muted lists too, so a topic un-muted in the new app stays un-muted), and an existing
`profile.md` or `sources.json` is kept. So the import can run again, and a second run adds only what is new.
The one exception: a `profile.md` or `sources.json` that is byte for byte one of the shipped example files (as
`news-digest init` copied it, never edited) is replaced, so `init` then `import` gives the old profile and
sources. Nothing the user wrote is lost: the example is still in the package.
Everything is read and checked before the first write.
"""

import datetime as dt
import json
import os
import shutil
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from news_digest.config import Config, check_window
from news_digest.init import EXAMPLE_SETS, FILE_MODE
from news_digest.pipeline.fetch import SourcesError, parse_sources
from news_digest.resources import examples_dir
from news_digest.store import prefs
from news_digest.store.runs import RUN_ID, run_dir

RUN_FILES = ("raw.json", "brief.txt", "digest.json", "articles.json")
REDDIT_LIMIT = 8  # posts per subreddit in the old digest (SKILL.md step 2)
FEEDBACK_KINDS = ("up", "down", "done")
METHOD = "claude_cli"  # the old app always ran `claude -p`


class ImportFailed(Exception):
    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("\n".join(self.errors))


@dataclass
class ImportReport:
    runs: list[str] = field(default_factory=list)
    runs_skipped: list[str] = field(default_factory=list)  # "<run_id>: reason"
    files_skipped: list[str] = field(default_factory=list)  # file names left in the archive's run folders
    feedback: int = 0
    feedback_skipped: list[str] = field(default_factory=list)
    prefs: list[str] = field(default_factory=list)
    prefs_kept: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    profile: str = ""  # "copied", "copied (replaced the unchanged example)" or "kept (already there)"
    sources: str = ""  # "converted", "converted (replaced the unchanged example)" or "kept (already there)"

    def lines(self) -> list[str]:
        out = [f"runs imported: {len(self.runs)}" + (f" ({', '.join(self.runs)})" if self.runs else "")]
        out += [f"  skipped {s}" for s in self.runs_skipped]
        if self.files_skipped:
            out.append(f"  files not copied: {', '.join(self.files_skipped)}")
        out.append(f"feedback events imported: {self.feedback}")
        out += [f"  skipped {s}" for s in self.feedback_skipped]
        out.append(f"prefs set: {', '.join(self.prefs) or 'none'}")
        if self.prefs_kept:
            out.append(f"  kept the values already set: {', '.join(self.prefs_kept)}")
        out.append(f"profile.md: {self.profile}")
        out.append(f"sources.json: {self.sources}")
        out += [f"note: {n}" for n in self.notes]
        return out


@dataclass(frozen=True)
class _Run:
    run_id: str
    files: tuple[str, ...]
    created_at: str
    window_hours: int | None
    items: int | None
    feed_errors: int | None


@dataclass(frozen=True)
class _Event:
    run_id: str
    item_key: str
    kind: str
    area: str | None
    headline: str | None
    source: str | None
    created_at: str


def import_archive(
    cfg: Config,
    conn: sqlite3.Connection,
    archive: Path,
    profile: Path,
    sources: Path,
    examples: Path | None = None,
) -> ImportReport:
    """Import the old archive into `cfg.data_dir` (which must exist, with its database open as `conn`).

    `examples` is the folder of the shipped example files (default: `examples_dir()`).
    """
    archive, profile, sources = archive.expanduser(), profile.expanduser(), sources.expanduser()
    check_paths(cfg.data_dir, archive, profile, sources)
    report = ImportReport()
    tz = ZoneInfo(cfg.timezone)

    # Read and check everything first.
    new_sources = convert_sources(_read_json(sources, "sources file"))
    try:
        parse_sources(new_sources, f"{sources} (converted)")
    except SourcesError as e:
        raise ImportFailed(e.errors) from None
    sources_text = json.dumps(new_sources, ensure_ascii=False, indent=2) + "\n"
    profile_text = _read_text(profile, "profile")
    settings = _read_optional_json(archive / "settings.json", {}, report)
    events = _feedback_events(_read_optional_json(archive / "feedback.json", [], report), report)
    plan = _plan_runs(cfg.data_dir, conn, archive, tz, report)
    new_prefs = _plan_prefs(cfg, conn, settings, report)
    untouched = _example_files(examples or examples_dir())

    # Then write: the database in one transaction, run folders made under a temporary name and renamed.
    made: list[Path] = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        for run in plan:
            made.append(_copy_run(cfg.data_dir, archive, run))
            conn.execute(
                "INSERT INTO runs (id, created_at, status, method, model, window_hours, items, feed_errors) "
                "VALUES (?, ?, 'ok', ?, NULL, ?, ?, ?)",
                (run.run_id, run.created_at, METHOD, run.window_hours, run.items, run.feed_errors),
            )
            report.runs.append(run.run_id)
        report.feedback = _insert_feedback(conn, events, report)
        for key, value in new_prefs.items():
            prefs.set_pref(conn, key, value)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        for folder in made:
            shutil.rmtree(folder, ignore_errors=True)
        raise
    report.prefs = list(new_prefs)
    report.profile = _write_file(cfg.data_dir / "profile.md", profile_text, untouched, "copied")
    report.sources = _write_file(cfg.data_dir / "sources.json", sources_text, untouched, "converted")
    return report


def _example_files(examples: Path) -> set[bytes]:
    """The bytes of every shipped example profile and sources file (what `init` copies, unchanged)."""
    names = {name for pair in EXAMPLE_SETS.values() for name in pair}
    return {(examples / name).read_bytes() for name in sorted(names) if (examples / name).is_file()}


# --- sources.json ---------------------------------------------------------------------------------------------


def convert_sources(data: Any) -> dict:
    """The old sources.json with its `"reddit": {section: [subreddits]}` map turned into reddit sources.

    Only the shape of the old file is checked here; `import_archive` then checks the result with the sources
    loader (`pipeline.fetch.parse_sources`), so a bad subreddit name or section stops the import.
    """
    if not isinstance(data, dict) or not isinstance(data.get("sources"), list):
        raise ImportFailed(["sources file: must be a JSON object with a sources list (the old format)"])
    out = {k: v for k, v in data.items() if k != "reddit"}
    reddit = data.get("reddit", {})
    if not isinstance(reddit, dict) or not all(
        isinstance(subs, list) and all(isinstance(s, str) for s in subs) for subs in reddit.values()
    ):
        raise ImportFailed(["sources file: reddit: must be an object of section id to a list of subreddit names"])
    out["sources"] = list(data["sources"]) + [
        {"section": section, "name": f"r/{sub}", "type": "reddit", "subreddit": sub, "limit": REDDIT_LIMIT}
        for section, subs in reddit.items()
        for sub in subs
    ]
    return out


# --- runs -----------------------------------------------------------------------------------------------------


def _plan_runs(data_dir: Path, conn: sqlite3.Connection, archive: Path, tz: ZoneInfo, report: ImportReport):
    existing = {row[0] for row in conn.execute("SELECT id FROM runs")}
    skipped_files: set[str] = set()
    plan = []
    for folder in sorted(p for p in archive.iterdir() if p.is_dir() and RUN_ID.match(p.name)):
        run_id = folder.name
        if run_id in existing or run_dir(data_dir, run_id).exists():
            report.runs_skipped.append(f"{run_id}: already in the data folder")
            continue
        digest = _load_or_none(folder / "digest.json")
        if not isinstance(digest, dict):
            report.runs_skipped.append(f"{run_id}: no readable digest.json")
            continue
        files = tuple(name for name in RUN_FILES if (folder / name).is_file() and not (folder / name).is_symlink())
        if "digest.json" not in files:
            report.runs_skipped.append(f"{run_id}: digest.json is not a plain file")
            continue
        skipped_files |= {p.name for p in folder.iterdir() if p.name not in files}
        raw = _load_or_none(folder / "raw.json")
        raw = raw if isinstance(raw, dict) else {}
        items, errors, hours = raw.get("items"), raw.get("errors"), raw.get("window_hours")
        plan.append(
            _Run(
                run_id,
                files,
                _created_at(raw.get("generated_at"), run_id, tz),
                round(hours) if isinstance(hours, int | float) and not isinstance(hours, bool) else None,
                len(items) if isinstance(items, list) else None,
                len(errors) if isinstance(errors, list) else None,
            )
        )
    report.files_skipped = sorted(skipped_files)
    return plan


def _created_at(generated_at: Any, run_id: str, tz: ZoneInfo) -> str:
    """`generated_at` of raw.json in the configured zone, or the run id read as a time in that zone."""
    when = None
    if isinstance(generated_at, str):
        try:
            when = dt.datetime.fromisoformat(generated_at)
        except ValueError:
            when = None
    if when is None or when.tzinfo is None:
        when = dt.datetime.strptime(run_id, "%Y-%m-%d-%H%M").replace(tzinfo=tz)
    return when.astimezone(tz).isoformat(timespec="seconds")


def _copy_run(data_dir: Path, archive: Path, run: _Run) -> Path:
    final = run_dir(data_dir, run.run_id)
    tmp = final.with_name(f".{run.run_id}.import")
    shutil.rmtree(tmp, ignore_errors=True)
    final.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp.mkdir(mode=0o700)
    try:
        for name in run.files:
            shutil.copyfile(archive / run.run_id / name, tmp / name)
        os.rename(tmp, final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return final


# --- feedback -------------------------------------------------------------------------------------------------


def _feedback_events(data: Any, report: ImportReport) -> list[_Event]:
    if not isinstance(data, list):
        report.notes.append("feedback.json is not a list of events: no feedback imported")
        return []
    out = []
    for i, ev in enumerate(data):
        problem = _event_problem(ev)
        if problem:
            report.feedback_skipped.append(f"event {i}: {problem}")
            continue
        out.append(
            _Event(
                ev["run"],
                item_key(ev["key"]),
                ev["kind"],
                _str_or_none(ev.get("area")),
                _str_or_none(ev.get("headline")),
                _str_or_none(ev.get("source")),
                ev["ts"],
            )
        )
    return out


def item_key(old_key: str) -> str:
    """The new `item_key` of an old feedback key: `ref-<N>` becomes `N`; slugs are kept."""
    if old_key.startswith("ref-") and old_key[4:].isdigit():
        return old_key[4:]
    return old_key


def _event_problem(ev: Any) -> str | None:
    if not isinstance(ev, dict):
        return "not an object"
    if not isinstance(ev.get("run"), str) or not RUN_ID.match(ev["run"]):
        return "no valid run id"
    if not isinstance(ev.get("key"), str) or not ev["key"].strip():
        return "no key"
    if ev.get("kind") not in FEEDBACK_KINDS:
        return f"unknown kind {ev.get('kind')!r}"
    try:
        when = dt.datetime.fromisoformat(ev.get("ts") if isinstance(ev.get("ts"), str) else "")
    except ValueError:
        return "no valid time"
    if when.tzinfo is None:
        return "time without an offset"
    return None


def _insert_feedback(conn: sqlite3.Connection, events: list[_Event], report: ImportReport) -> int:
    count = 0
    for ev in events:
        same = conn.execute(
            "SELECT 1 FROM feedback WHERE run_id = ? AND item_key = ? AND kind = ? AND created_at = ?",
            (ev.run_id, ev.item_key, ev.kind, ev.created_at),
        ).fetchone()
        if same:
            report.feedback_skipped.append(f"{ev.run_id} {ev.item_key} {ev.kind}: already imported")
            continue
        conn.execute(
            "INSERT INTO feedback (run_id, item_key, kind, area, headline, source, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ev.run_id, ev.item_key, ev.kind, ev.area, ev.headline, ev.source, ev.created_at),
        )
        count += 1
    return count


# --- prefs ----------------------------------------------------------------------------------------------------


def _plan_prefs(cfg: Config, conn: sqlite3.Connection, settings: Any, report: ImportReport) -> dict[str, Any]:
    if not isinstance(settings, dict):
        report.notes.append("settings.json is not an object: no settings imported")
        return {}
    out: dict[str, Any] = {}
    model, window = settings.get("model"), settings.get("window")
    if model is not None:
        if model in cfg.text.models:
            _set_unless_present(conn, "model", model, out, report)
        else:
            report.notes.append(f"settings.json model {model!r} is not in [text] models: not imported")
    if window is not None:
        if isinstance(window, str) and check_window(window) is None:
            _set_unless_present(conn, "window", window, out, report)
        else:
            report.notes.append(f"settings.json window {window!r} is not valid: not imported")
    for key in ("muted_sources", "muted_topics"):
        if key not in settings:
            continue
        value = settings[key]
        if not isinstance(value, list):
            report.notes.append(f"settings.json {key} is not a list: not imported")
            continue
        names = _unique([v.strip() for v in value if isinstance(v, str) and v.strip()])
        _set_unless_present(conn, key, names, out, report)
    return out


def _set_unless_present(conn: sqlite3.Connection, key: str, value: Any, out: dict, report: ImportReport) -> None:
    if prefs.get_pref(conn, key) is None:
        out[key] = value
    else:
        report.prefs_kept.append(key)


def _unique(values: list[str]) -> list[str]:
    """The values without repeats (case does not count), in their first order."""
    seen: set[str] = set()
    out = []
    for v in values:
        if v.lower() not in seen:
            seen.add(v.lower())
            out.append(v)
    return out


# --- files ----------------------------------------------------------------------------------------------------


def check_paths(data_dir: Path, archive: Path, profile: Path, sources: Path) -> None:
    """The sources exist, and the data folder and the archive are not inside each other."""
    archive, profile, sources = archive.expanduser(), profile.expanduser(), sources.expanduser()
    errors = []
    if not archive.is_dir():
        errors.append(f"{archive}: archive folder not found")
    for path, what in ((profile, "profile"), (sources, "sources file")):
        if not path.is_file():
            errors.append(f"{path}: {what} not found")
    if errors:
        raise ImportFailed(errors)
    a, d = archive.resolve(), data_dir.resolve()
    if a == d or a in d.parents or d in a.parents:
        raise ImportFailed([f"the data folder {d} and the archive {a} must not be inside each other"])


def _read_text(path: Path, what: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ImportFailed([f"{path}: cannot read the {what} ({e})"]) from None


def _read_json(path: Path, what: str) -> Any:
    try:
        return json.loads(_read_text(path, what))
    except json.JSONDecodeError as e:
        raise ImportFailed([f"{path}: invalid JSON ({e})"]) from None


def _read_optional_json(path: Path, default: Any, report: ImportReport) -> Any:
    if not path.is_file():
        report.notes.append(f"no {path.name} in the archive")
        return default
    data = _load_or_none(path)
    if data is None:
        report.notes.append(f"{path.name} is not readable JSON: not imported")
        return default
    return data


def _load_or_none(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_file(path: Path, text: str, untouched: set[bytes], done: str) -> str:
    """Write `text` to `path` when it is missing or is an unchanged example file. Returns the report line."""
    if not path.exists() and not path.is_symlink():
        _write(path, text)
        return done
    if path.is_file() and not path.is_symlink() and path.read_bytes() in untouched:
        _write(path, text)
        return f"{done} (replaced the unchanged example)"
    return "kept (already there)"


def _write(path: Path, text: str) -> None:
    """Write `text` by a new temp file (mode 0600, as `init` writes) and a rename."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)  # a temp file left by an earlier failed write
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None
