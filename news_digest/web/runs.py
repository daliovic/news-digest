"""Read run folders and the `runs` table for the pages (read only).

`files`, `latest_id` and `digests` give only current digests (`store.runs.is_current`); `digest` gives any readable
digest.json, so the archive can list an older run and its page can say it was made by an older version.

Pages never write here. Files are read again when their modification time changes, so a new run shows up
without a restart and an unchanged archive is not parsed on every request.
"""

import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from news_digest.pipeline.refs import RefIndex, build_refs
from news_digest.store.db import DB_NAME
from news_digest.store.runs import is_current
from news_digest.web.security import RUN_ID, check_run_id


@dataclass(frozen=True)
class RunFiles:
    """The parsed files of one run folder with a current digest (None when another file is missing or broken)."""

    run_id: str
    digest: dict | None
    raw: dict | None
    articles: dict | None
    refs: RefIndex
    episode: dict | None


class RunStore:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.runs_dir = data_dir / "runs"
        self.db_path = data_dir / DB_NAME
        self._cache: dict[Path, tuple[int, Any]] = {}
        self._lock = threading.Lock()

    # --- folders

    def run_dir(self, run_id: str) -> Path:
        """The folder of a run. The id is checked against the pattern first, so it cannot leave runs/."""
        return self.runs_dir / check_run_id(run_id)

    def run_ids(self) -> list[str]:
        """Ids of run folders that have a digest.json, newest first."""
        try:
            entries = list(self.runs_dir.iterdir())
        except OSError:
            return []
        ids = [p.name for p in entries if RUN_ID.fullmatch(p.name) and (p / "digest.json").is_file()]
        return sorted(ids, reverse=True)

    def latest_id(self) -> str | None:
        """The newest run with a current digest (a broken or older newer file does not hide older runs)."""
        for run_id in self.run_ids():
            if is_current(self.digest(run_id)):
                return run_id
        return None

    def digest(self, run_id: str) -> dict | None:
        data = self._json(self.run_dir(run_id) / "digest.json")
        return data if isinstance(data, dict) else None

    def episode(self, run_id: str) -> dict | None:
        """The run's radio/episode.json, or None. An older run keeps its episode, so it stays playable."""
        return _dict_or_none(self._json(self.run_dir(run_id) / "radio" / "episode.json"))

    def raw(self, run_id: str) -> dict | None:
        """The run's raw.json, or None when it is missing or broken."""
        return _dict_or_none(self._json(self.run_dir(run_id) / "raw.json"))

    def latest_raw(self) -> tuple[str, dict] | None:
        """(run id, raw.json) of the newest run folder with a readable raw.json, with or without a digest (a run
        that failed after its fetch counts). The source list of Settings > Sources reads its outcomes."""
        try:
            entries = list(self.runs_dir.iterdir())
        except OSError:
            return None
        for run_id in sorted((p.name for p in entries if RUN_ID.fullmatch(p.name)), reverse=True):
            raw = self.raw(run_id)
            if raw is not None and isinstance(raw.get("counts"), dict):
                return run_id, raw
        return None

    def files(self, run_id: str) -> RunFiles | None:
        """All files a digest page needs, or None when the run has no current digest.json."""
        folder = self.run_dir(run_id)
        digest = self.digest(run_id)
        if digest is None or not is_current(digest):
            return None
        raw = _dict_or_none(self._json(folder / "raw.json"))
        articles = _dict_or_none(self._json(folder / "articles.json"))
        stamp = (_stamp(folder / "raw.json"), _stamp(folder / "articles.json"))
        refs = self._cached(("refs", folder), stamp, lambda: build_refs(raw, articles))
        return RunFiles(run_id, digest, raw, articles, refs, self.episode(run_id))

    def digests(self) -> list[tuple[str, dict]]:
        """(run_id, digest) for every run with a current digest, newest first."""
        out = []
        for run_id in self.run_ids():
            data = self.digest(run_id)
            if data is not None and is_current(data):
                out.append((run_id, data))
        return out

    # --- database

    def db_runs(self) -> dict[str, dict]:
        """Rows of the `runs` table by id. An app without a database yet has no rows."""
        if not self.db_path.is_file():
            return {}
        try:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            return {}
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM runs").fetchall()
        except sqlite3.Error:
            return {}
        finally:
            conn.close()
        return {row["id"]: dict(row) for row in rows if isinstance(row["id"], str) and RUN_ID.fullmatch(row["id"])}

    # --- cache

    def _json(self, path: Path) -> Any:
        stamp = _stamp(path)
        if stamp is None:
            return None
        return self._cached(("json", path), stamp, lambda: _read_json(path))

    def _cached(self, key: Any, stamp: Any, load: Any) -> Any:
        """`load()` again only when the stamp (file modification times) changed."""
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and hit[0] == stamp:
                return hit[1]
        value = load()
        with self._lock:
            self._cache[key] = (stamp, value)
        return value


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _dict_or_none(value: Any) -> dict | None:
    return value if isinstance(value, dict) else None
