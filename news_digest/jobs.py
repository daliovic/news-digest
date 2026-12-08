"""Job runner (architecture 3.3): one job at a time, job rows, one event file per job, cancel, restart recovery.

- A job is a row of the `jobs` table (spec 4.3). `start()` writes it with status `running` and runs the job in a
  background thread of this process (the app is one uvicorn process with one worker, so one runner exists).
- Each job writes its events to `runs/<run_id>/jobs/<job_id>.jsonl`, one JSON object per line: `stage`,
  `detail`, `warning`, `error` and `done` from the pipeline, then one `end` line from the runner with the final
  status. The run page follows that file through SSE.
- One job at a time, across processes: a job holds the lock file `<data_dir>/.lock` (`fcntl.flock`) while it
  runs, in the app and in `news-digest run` alike. A second start gets `JobError` with status 409.
- Cancel sets the job's cancel flag; the pipeline and the text adapters check it (CLI adapters stop their
  process group).
- Recovery: whoever holds the lock knows no job runs anywhere, so any row still `running` (jobs and runs) is
  left from a process that ended: it becomes `failed` with "app restarted". `recover()` does it when the app
  starts (if the lock is free) and every `start()` does it again under the lock.

Job kinds: `digest` runs `pipeline.digest.run_digest` in a new run. `radio` runs `radio.episode.run_radio` on an
existing run (its `run_id` is given): options `rewrite_script` (run the radio_script task again) and `section`
(regenerate one section). The TTS provider is made in the job thread with `tts_provider` (default: the one in
`[tts]`), so a missing key fails the job with a clear message. `source_finder` runs `finder.job.run_finder` (spec
section 10): it has no run, its events go to `<data_dir>/finder/<job_id>/events.jsonl`, and only a manual start
(the confirmed request of the web page) runs it.
"""

import datetime as dt
import fcntl
import json
import logging
import os
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from news_digest.config import Config, check_window, ensure_data_dir, no_model_message, window_hours
from news_digest.finder import job as finder_job
from news_digest.pipeline import digest as digest_pipeline
from news_digest.radio import episode as radio_episode
from news_digest.store import db, prefs, runs
from news_digest.textgen.base import Cancelled, OnEvent, TextGenError
from news_digest.tts import create_provider
from news_digest.tts.base import TtsError
from news_digest.tts.engine import SectionTts

JOB_KINDS = ("digest", "radio", "source_finder")
TRIGGERS = ("manual", "schedule", "cli")
FINAL_STATUSES = ("ok", "failed", "cancelled")
LOCK_NAME = ".lock"
RESTARTED = "app restarted"
RECENT_JOBS = 20
SHUTDOWN_WAIT_S = 20.0  # a CLI adapter gets SIGINT, then SIGTERM after 10 s, then SIGKILL 5 s later

# The stages that `run_digest` sends, in order, with the label the run page shows.
DIGEST_STAGES = (
    ("fetch", "Fetch feeds"),
    ("context", "Profile, history and feedback"),
    ("search", "Search the web"),  # only when [search] has a backend (spec section 11)
    ("cluster", "Group the stories"),
    ("rank", "Rank the stories"),
    ("read", "Read articles"),
    ("save", "Save"),
)
OPTIONAL_STAGES = frozenset({"search"})  # shown only when the job sends it (or may still send it)
STAGES = {"digest": DIGEST_STAGES, "radio": radio_episode.RADIO_STAGES, "source_finder": finder_job.FINDER_STAGES}
KIND_LABELS = {"digest": "Digest", "radio": "Radio", "source_finder": "Find sources"}
STAGE_LABELS = {sid: label for stages in STAGES.values() for sid, label in stages}

log = logging.getLogger("news_digest.jobs")


class JobError(Exception):
    """A job cannot be started or changed. `status` is the HTTP status the API answers with."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Job:
    id: int
    kind: str
    run_id: str | None
    status: str
    trigger: str
    started_at: str | None
    ended_at: str | None
    error: str | None

    @property
    def final(self) -> bool:
        return self.status in FINAL_STATUSES

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "run_id": self.run_id,
            "status": self.status,
            "trigger": self.trigger,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "error": self.error,
        }

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Job":
        return cls(*(row[k] for k in ("id", "kind", "run_id", "status", "trigger", "started_at", "ended_at", "error")))


class DigestJob(Protocol):
    """What a digest job runs. Tests and the FakeText demo script give their own."""

    def __call__(
        self,
        cfg: Config,
        run_id: str,
        conn: sqlite3.Connection,
        on_event: OnEvent,
        cancel: threading.Event,
        *,
        window_hours: int,
        model: str | None,
    ) -> None: ...


class RadioJob(Protocol):
    """What a radio job runs. Tests and the FakeText demo script give their own."""

    def __call__(
        self,
        cfg: Config,
        run_id: str,
        conn: sqlite3.Connection,
        on_event: OnEvent,
        cancel: threading.Event,
        *,
        provider: SectionTts,
        job_id: int,
        rewrite_script: bool,
        section: str | None,
    ) -> None: ...


class FinderJob(Protocol):
    """What a source finder job runs. Tests give their own (FakeText and a local feed server)."""

    def __call__(
        self, cfg: Config, conn: sqlite3.Connection, on_event: OnEvent, cancel: threading.Event, *, job_id: int
    ) -> None: ...


TtsProviderFactory = Callable[[Config, sqlite3.Connection], SectionTts]


def run_radio_job(
    cfg: Config,
    run_id: str,
    conn: sqlite3.Connection,
    on_event: OnEvent,
    cancel: threading.Event,
    *,
    provider: SectionTts,
    job_id: int,
    rewrite_script: bool,
    section: str | None,
) -> None:
    """A real radio job: the configured text method for the script and the music of the saved prefs."""
    music = prefs.load_prefs(conn, cfg).music
    radio_episode.run_radio(
        cfg,
        run_id,
        conn,
        on_event,
        cancel,
        provider=provider,
        job_id=job_id,
        rewrite_script=rewrite_script,
        section=section,
        music=music,
    )


def run_digest_job(
    cfg: Config,
    run_id: str,
    conn: sqlite3.Connection,
    on_event: OnEvent,
    cancel: threading.Event,
    *,
    window_hours: int,
    model: str | None,
) -> None:
    """A real digest run: the configured text method and the data steps of `default_steps`."""
    steps = digest_pipeline.default_steps(cfg, conn)
    digest_pipeline.run_digest(cfg, run_id, steps, conn, on_event, cancel, window_hours=window_hours, model=model)


def run_finder_job(
    cfg: Config, conn: sqlite3.Connection, on_event: OnEvent, cancel: threading.Event, *, job_id: int
) -> None:
    """A real source finder job: the `[source_finder]` provider and the production address guard."""
    finder_job.run_finder(cfg, conn, on_event, cancel, job_id=job_id)


# --- lock file -------------------------------------------------------------------------------------------


class JobLock:
    """The lock file shared by the app and `news-digest run` (`fcntl.flock`, never blocks).

    The kernel drops the lock when its process ends, so a crash never leaves a stale lock.
    """

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        if self._fd is not None:
            raise RuntimeError("the job lock is already held by this runner")
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except BaseException:
            os.close(fd)
            raise
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        return True

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


# --- event files -----------------------------------------------------------------------------------------


def events_path(data_dir: Path, job: Job) -> Path | None:
    """`runs/<run_id>/jobs/<job_id>.jsonl`, `finder/<job_id>/events.jsonl` for a source finder job, or None for
    another job without a run."""
    if job.kind == "source_finder":
        return finder_job.job_dir(data_dir, job.id) / "events.jsonl"
    if not isinstance(job.run_id, str) or not runs.RUN_ID.match(job.run_id):
        return None
    return runs.run_dir(data_dir, job.run_id) / "jobs" / f"{job.id}.jsonl"


class EventLog:
    """Appends the events of one job to its file. Events sent before the run folder exists (the pipeline
    makes it) are kept and written once it does."""

    def __init__(self, path: Path | None, now: Callable[[], str], also: OnEvent | None = None):
        self.path = path
        self.now = now
        self.also = also
        self._pending: list[str] = []
        self._lock = threading.Lock()
        self.warnings = 0  # warning events so far: the end event says how many

    def __call__(self, event: dict) -> None:
        event = {"ts": self.now(), **event}
        if event.get("type") == "warning":
            self.warnings += 1
        line = json.dumps(event, ensure_ascii=False, default=str) + "\n"
        with self._lock:
            self._pending.append(line)
            self._flush()
        if self.also is not None:
            try:
                self.also(event)
            except Exception:  # a broken listener (the CLI's printer) must not stop the job
                log.exception("job event listener failed")

    def _flush(self) -> None:
        if self.path is None or not self.path.parent.parent.is_dir():
            return
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write("".join(self._pending))
        self._pending.clear()


class EventReader:
    """Reads the complete lines of an event file from where it last stopped. Line numbers start at 1."""

    def __init__(self, path: Path | None, after: int = 0):
        self.path = path
        self.count = 0  # lines read so far (skipped ones included)
        self._skip = max(after, 0)
        self._pos = 0

    def read_new(self) -> list[tuple[int, dict]]:
        if self.path is None:
            return []
        try:
            with self.path.open("rb") as f:
                f.seek(self._pos)
                data = f.read()
        except OSError:
            return []
        end = data.rfind(b"\n") + 1  # a line still being written is left for the next read
        self._pos += end
        out = []
        for raw in data[:end].splitlines():
            self.count += 1
            if self.count <= self._skip:
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if isinstance(event, dict):
                out.append((self.count, event))
        return out


def read_events(data_dir: Path, job: Job) -> list[tuple[int, dict]]:
    return EventReader(events_path(data_dir, job)).read_new()


def event_text(event: dict) -> str:
    """One line of the run page log for an event."""
    kind = event.get("type")
    if kind == "stage":
        stage = str(event.get("stage", ""))
        if stage == "validate":  # a step inside a model task (textgen.generate)
            return f"{event.get('task', 'model')}: checking the answer (attempt {event.get('attempt', 1)})"
        return STAGE_LABELS.get(stage, stage.capitalize())
    if kind == "detail":
        detail, task = str(event.get("detail") or event.get("event") or ""), event.get("task")
        return f"{task}: {detail}" if task else detail
    if kind == "warning":
        return f"Warning: {event.get('message', '')}"
    if kind == "error":
        return f"Error: {event.get('message', '')}"
    if kind == "done" and event.get("job") == "source_finder":
        parts = [f"{event.get('proposed') or 0} proposed", f"{event.get('refused') or 0} refused by the check"]
        if event.get("skipped"):
            parts.append(f"{event['skipped']} known already")
        if isinstance(event.get("web_searches"), int):
            searches = f"{event['web_searches']} web searches"
            if isinstance(event.get("searches_counted"), int):
                searches += f" reported ({event['searches_counted']} run)"
            parts.append(searches)
        if isinstance(event.get("cost_usd"), int | float):
            parts.append(f"${event['cost_usd']:.2f}")
        elif event.get("cost_note"):
            parts.append(str(event["cost_note"]))
        return "Sources checked: " + ", ".join(parts)
    if kind == "done" and event.get("job") == "radio":
        seconds = event.get("duration_s")
        parts = [f"{int(seconds // 60)} min {int(seconds % 60)} s"] if isinstance(seconds, int | float) else []
        parts.append(f"{event.get('requests') or 0} TTS request(s), {event.get('cached') or 0} from the cache")
        if isinstance(event.get("tts_cost_usd"), int | float):
            parts.append(f"${event['tts_cost_usd']:.2f}")
        elif event.get("tts_cost_note"):
            parts.append(str(event["tts_cost_note"]))
        answered = [str(m) for m in event.get("tts_answered_models") or () if m]
        if answered:
            parts.append(("answered by " if len(answered) == 1 else "answered by models ") + ", ".join(answered))
        asked = [str(m) for m in event.get("tts_asked_models") or () if m]
        if asked:
            parts.append(f"model asked for: {', '.join(asked)} (the answer does not name the model)")
        return "Episode saved: " + ", ".join(parts)
    if kind == "done":
        parts = [f"{event.get('input_tokens') or 0} tokens in", f"{event.get('output_tokens') or 0} out"]
        if event.get("web_searches"):
            parts.append(f"{event['web_searches']} web searches")
        if isinstance(event.get("cost_usd"), int | float):
            parts.append(f"${event['cost_usd']:.2f}")
        elif event.get("cost_note"):
            parts.append(str(event["cost_note"]))
        models = [str(m) for m in event.get("answered_models") or () if m]
        if models:
            parts.append(("answered by " if len(models) == 1 else "answered by models ") + ", ".join(models))
        return "Digest saved: " + ", ".join(parts) + _stage_text(event)
    if kind == "spent":
        return "Spent before the job ended: " + ", ".join(_spent_parts(event)) + _stage_text(event)
    if kind == "end":
        status = event.get("status")
        warnings = event.get("warnings")
        if status == "ok" and isinstance(warnings, int) and warnings > 0:
            return f"Job finished with {warnings} warning{'s' if warnings > 1 else ''}"
        text = {"ok": "Job finished", "failed": "Job failed", "cancelled": "Job cancelled"}.get(status, "Job ended")
        return f"{text}: {event['error']}" if event.get("error") and status != "ok" else text
    return str(event.get("message") or kind or "")


def _stage_text(event: dict) -> str:
    """The usage per model stage of a `done` or `spent` event, like "; rank 1200 in, 80 out, $0.010"."""
    stages = event.get("stages")
    if not isinstance(stages, dict) or not stages:
        return ""
    parts = []
    for stage, u in stages.items():
        if not isinstance(u, dict):
            continue
        text = f"{stage} {u.get('input_tokens') or 0} in, {u.get('output_tokens') or 0} out"
        if u.get("web_searches"):
            text += f", {u['web_searches']} searches"
        if isinstance(u.get("cost_usd"), int | float):
            text += f", ${u['cost_usd']:.3f}"
        parts.append(text)
    return "; " + "; ".join(parts) if parts else ""


def _spent_parts(event: dict) -> list[str]:
    """Tokens, web searches and cost of a `spent` event (a job that failed or was cancelled after model calls)."""
    parts = [f"{event.get('input_tokens') or 0} tokens in", f"{event.get('output_tokens') or 0} out"]
    if event.get("web_searches"):
        searches = f"{event['web_searches']} web searches"
        if isinstance(event.get("searches_counted"), int):
            searches += f" reported ({event['searches_counted']} run)"
        parts.append(searches)
    if isinstance(event.get("cost_usd"), int | float):
        parts.append(f"${event['cost_usd']:.2f}")
    elif event.get("cost_note"):
        parts.append(str(event["cost_note"]))
    return parts


def stage_states(kind: str, status: str, events: list[dict]) -> list[tuple[str, str, str]]:
    """(stage id, label, state) for the stage list: done, current, failed or pending."""
    stages = STAGES.get(kind, ())
    seen = [e.get("stage") for e in events if e.get("type") == "stage"]
    reached = max((i for i, (sid, _) in enumerate(stages) if sid in seen), default=-1)
    # A stage that runs only with some settings (web search) is left out once the job went past it without it.
    stages = tuple(
        (sid, label)
        for i, (sid, label) in enumerate(stages)
        if sid not in OPTIONAL_STAGES or sid in seen or (status == "running" and i > reached)
    )
    reached = max((i for i, (sid, _) in enumerate(stages) if sid in seen), default=-1)
    out = []
    for i, (sid, label) in enumerate(stages):
        if status == "ok" or i < reached:
            state = "done"
        elif i == reached:
            state = "current" if status == "running" else "failed"
        else:
            state = "pending"
        out.append((sid, label, state))
    return out


# --- runner ----------------------------------------------------------------------------------------------


@dataclass
class _Active:
    job: Job
    cancel: threading.Event
    finished: threading.Event
    emit: EventLog
    cfg: Config  # the config when the job started: a reload later does not change a running job


@dataclass(frozen=True)
class _Options:
    """What one job runs with: window and model (digest), or the radio options."""

    hours: int = 0
    model: str | None = None
    rewrite_script: bool = False
    section: str | None = None


class JobRunner:
    """Starts, cancels and lists jobs. One instance per process."""

    def __init__(
        self,
        cfg: Config,
        *,
        digest_job: DigestJob | None = None,
        radio_job: RadioJob | None = None,
        finder_job: FinderJob | None = None,
        tts_provider: TtsProviderFactory | None = None,
        now: Callable[[], dt.datetime] | None = None,
    ):
        self.cfg = cfg
        self.tz = ZoneInfo(cfg.timezone)
        self.db_path = cfg.data_dir / db.DB_NAME
        self.lock = JobLock(cfg.data_dir / LOCK_NAME)
        self.digest_job = digest_job or run_digest_job
        self.radio_job = radio_job or run_radio_job
        self.finder_job = finder_job or run_finder_job
        self.tts_provider = tts_provider or create_provider
        self._now = now or (lambda: dt.datetime.now(dt.UTC))
        self._mutex = threading.Lock()
        self._active: _Active | None = None
        self.stopping = threading.Event()  # set by `shutdown()`: no new job, and live logs end

    def now(self) -> dt.datetime:
        """The runner's clock (aware). The scheduler uses it too, so both agree on what "today" is."""
        return self._now()

    # --- start and stop

    def start(
        self,
        kind: str,
        trigger: str,
        *,
        window: str | None = None,
        model: str | None = None,
        on_event: OnEvent | None = None,
        run_id: str | None = None,
        rewrite_script: bool = False,
        section: str | None = None,
    ) -> Job:
        """Start a job in a background thread. Raises JobError: 409 when a job runs (here or in another
        process) or a run already has this minute's id, 400 for a bad kind, window or model (or bad radio
        options), 404 for a radio job on a run without a digest. A source finder job starts only by hand
        (`trigger` manual): the scheduler and `news-digest run` never start one."""
        if trigger not in TRIGGERS:
            raise ValueError(f"unknown trigger: {trigger!r}")
        if kind not in JOB_KINDS:
            raise JobError(f"unknown job kind: {kind!r}", 400)
        cfg = self.cfg
        if kind == "radio":
            options = self._radio_options(run_id, rewrite_script, section)
        elif kind == "source_finder":
            if trigger != "manual":
                raise JobError("the source finder runs only when started by hand", 400)
            options = _Options()
        else:
            options = _Options(*self._digest_options(window, model))
        with self._mutex:
            if self.stopping.is_set():
                raise JobError("the app is stopping", 503)
            if self._active is not None:
                raise JobError(f"job {self._active.job.id} is running; wait for it or cancel it")
            ensure_data_dir(self.cfg)
            if not self.lock.acquire():
                raise JobError("another job is running (news-digest run); wait for it to finish")
            try:
                job = self._insert(kind, trigger, run_id if kind == "radio" else None, new_run=kind == "digest")
            except BaseException:
                self.lock.release()
                raise
            emit = EventLog(self._events(job), self._stamp, also=on_event)
            active = _Active(job, threading.Event(), threading.Event(), emit, cfg)
            self._active = active
            thread = threading.Thread(
                target=self._run, args=(active, options), name=f"news-digest-job-{job.id}", daemon=True
            )
            try:
                thread.start()
            except BaseException:
                self._active = None
                self.lock.release()
                raise
        return job

    def set_config(self, cfg: Config) -> None:
        """Use a reloaded config for the next jobs (the settings provider form). A running job keeps its own.
        `data_dir` and `timezone` must be the ones this runner started with (the caller keeps them)."""
        if cfg.data_dir != self.cfg.data_dir or cfg.timezone != self.cfg.timezone:
            raise ValueError("data_dir and timezone need a restart")
        with self._mutex:
            self.cfg = cfg

    def cancel(self, job_id: int) -> Job:
        """Ask the running job to stop. Raises JobError (404 unknown job, 409 not running here)."""
        with self._mutex:
            active = self._active
            if active is not None and active.job.id == job_id:
                if not active.cancel.is_set():
                    active.cancel.set()
                    active.emit({"type": "detail", "detail": "cancel requested"})
                return active.job
        job = self.get(job_id)
        if job is None:
            raise JobError("no such job", 404)
        if job.final:
            raise JobError(f"job {job_id} is not running (it is {job.status})")
        raise JobError(f"job {job_id} runs in another process (news-digest run); stop it there")

    def shutdown(self) -> Job | None:
        """The app stops: refuse new jobs, end the live logs (`stopping`) and cancel the running job.
        Returns the job that was cancelled, if any."""
        self.stopping.set()
        return self.cancel_current()

    def cancel_current(self) -> Job | None:
        """Cancel the job of this runner, if one runs (the app stops)."""
        with self._mutex:
            active = self._active
        if active is None:
            return None
        try:
            return self.cancel(active.job.id)
        except JobError:  # it ended in the meantime
            return None

    def wait(self, job_id: int, timeout: float | None = None) -> bool:
        """Wait until a job of this runner has ended. True when it has (or is not running here)."""
        with self._mutex:
            active = self._active
        if active is None or active.job.id != job_id:
            return True
        return active.finished.wait(timeout)

    def recover(self) -> int:
        """Mark jobs and runs left `running` by an ended process as failed. Only when the lock is free."""
        with self._mutex:
            if self._active is not None:
                return 0
            ensure_data_dir(self.cfg)
            if not self.lock.acquire():
                return 0
            try:
                conn = db.connect(self.db_path)
                try:
                    return self._fail_stale(conn)
                finally:
                    conn.close()
            finally:
                self.lock.release()

    # --- reading

    def get(self, job_id: int) -> Job | None:
        rows = self._query("SELECT * FROM jobs WHERE id = ?", (job_id,))
        return Job.from_row(rows[0]) if rows else None

    def recent(self, limit: int = RECENT_JOBS) -> list[Job]:
        return [Job.from_row(r) for r in self._query("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))]

    def running(self) -> Job | None:
        """The job that runs now, in this process or in `news-digest run`.

        A `running` row of a process that ended without finishing it (a killed `news-digest run`) is stale:
        when no job runs here and the lock is free, `recover()` marks it failed first.
        """
        sql = "SELECT * FROM jobs WHERE status = 'running' ORDER BY id DESC LIMIT 1"
        rows = self._query(sql, ())
        if rows and not self.is_active(rows[0]["id"]) and self.recover():
            rows = self._query(sql, ())
        return Job.from_row(rows[0]) if rows else None

    def is_active(self, job_id: int) -> bool:
        with self._mutex:
            return self._active is not None and self._active.job.id == job_id

    def scheduled_on(self, day: dt.date) -> bool:
        """Is there a job with trigger `schedule` that started on `day` (in the configured time zone)?"""
        rows = self._query("SELECT started_at FROM jobs WHERE trigger = 'schedule' ORDER BY id DESC LIMIT 50", ())
        for row in rows:
            started = _parse_time(row["started_at"])
            if started is not None and started.astimezone(self.tz).date() == day:
                return True
        return False

    def events_file(self, job: Job) -> Path | None:
        return self._events(job)

    def default_window(self) -> str:
        return self.saved_prefs().window

    def default_model(self) -> str | None:
        """The model of a run that names none: `[text] model` (there is no model preference)."""
        return self.cfg.text.model

    # --- inside

    def _run(self, active: _Active, options: _Options) -> None:
        job = active.job
        status, error = "ok", None
        try:
            conn = db.connect(self.db_path)
            try:
                if job.kind == "source_finder":
                    self.finder_job(active.cfg, conn, active.emit, active.cancel, job_id=job.id)
                elif job.kind == "radio":
                    self.radio_job(
                        active.cfg,
                        job.run_id,
                        conn,
                        active.emit,
                        active.cancel,
                        provider=self.tts_provider(active.cfg, conn),
                        job_id=job.id,
                        rewrite_script=options.rewrite_script,
                        section=options.section,
                    )
                else:
                    self.digest_job(
                        active.cfg,
                        job.run_id,
                        conn,
                        active.emit,
                        active.cancel,
                        window_hours=options.hours,
                        model=options.model,
                    )
            finally:
                conn.close()
        except Cancelled as e:
            status, error = "cancelled", str(e) or "cancelled"
        except Exception as e:
            status, error = ("cancelled" if active.cancel.is_set() else "failed"), str(e) or type(e).__name__
            if not _expected(e):
                log.exception("job %d failed", job.id)
        finally:
            try:
                active.emit({"type": "end", "status": status, "error": error, "warnings": active.emit.warnings})
                self._finish(job.id, status, error)
            finally:
                with self._mutex:
                    self._active = None
                    self.lock.release()
                active.finished.set()

    def _insert(self, kind: str, trigger: str, run_id: str | None = None, *, new_run: bool) -> Job:
        """The job row. A digest job (`new_run`) gets a new run id; a radio job works on the existing run
        `run_id`; a source finder job has no run."""
        conn = db.connect(self.db_path)
        try:
            self._fail_stale(conn)
            now = self._now()
            if new_run:
                run_id = runs.new_run_id(now, self.cfg.timezone)
                taken = conn.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone()
                if taken or runs.run_dir(self.cfg.data_dir, run_id).exists():
                    raise JobError(
                        f"a run with id {run_id} exists already (one run per minute); start again in a minute"
                    )
            started = _iso(now, self.tz)
            cur = conn.execute(
                "INSERT INTO jobs (kind, run_id, status, trigger, started_at) VALUES (?, ?, 'running', ?, ?)",
                (kind, run_id, trigger, started),
            )
            return Job(int(cur.lastrowid), kind, run_id, "running", trigger, started, None, None)
        finally:
            conn.close()

    def _finish(self, job_id: int, status: str, error: str | None) -> None:
        conn = db.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE jobs SET status = ?, ended_at = ?, error = ? WHERE id = ?",
                (status, self._stamp(), error, job_id),
            )
        finally:
            conn.close()

    def _fail_stale(self, conn: sqlite3.Connection) -> int:
        """Rows left `running` or `queued` while nothing runs (the caller holds the lock)."""
        now = self._stamp()
        conn.execute("BEGIN IMMEDIATE")
        try:
            jobs = conn.execute(
                "UPDATE jobs SET status = 'failed', ended_at = ?, error = ? WHERE status IN ('running', 'queued')",
                (now, RESTARTED),
            ).rowcount
            conn.execute("UPDATE runs SET status = 'failed', error = ? WHERE status = 'running'", (RESTARTED,))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        if jobs:
            log.warning("%d job(s) were left running by an ended process: marked failed (%s)", jobs, RESTARTED)
        return jobs

    def _digest_options(self, window: str | None, model: str | None) -> tuple[int, str]:
        """Window and model of a run: the request's, else the saved window (which falls back to config) and
        `[text] model`."""
        if window is None:
            window = self.saved_prefs().window
        elif check_window(window) is not None:
            raise JobError(f"window {window!r} {check_window(window)}", 400)
        if model is None:
            model = self.cfg.text.model
        elif model not in self.cfg.text.models:
            raise JobError(f"model {model!r} is not one of [text] models", 400)
        if model is None:
            raise JobError(no_model_message("[text]", self.cfg.text.method), 400)
        return window_hours(window), model

    def _radio_options(self, run_id: str | None, rewrite_script: bool, section: str | None) -> _Options:
        """Check a radio job's run and options before it starts (no TTS and no model call)."""
        if not self.cfg.radio.enabled:
            raise JobError(radio_episode.RADIO_OFF, 400)
        if not isinstance(run_id, str) or not runs.RUN_ID.match(run_id):
            raise JobError("a radio job needs the run_id of a run", 400)
        if not isinstance(rewrite_script, bool):
            raise JobError("rewrite_script must be true or false", 400)
        if section is not None and (not isinstance(section, str) or not radio_episode.SECTION_ID.fullmatch(section)):
            raise JobError("section must be a section id of the script", 400)
        if rewrite_script and section is not None:
            raise JobError("Rewrite script and Regenerate section cannot be combined", 400)
        if not (runs.run_dir(self.cfg.data_dir, run_id) / "digest.json").is_file():
            raise JobError(f"run {run_id} has no digest", 404)
        try:
            radio_episode.load_digest(self.cfg, run_id)
            if section is not None:
                script = radio_episode.read_script(radio_episode.radio_dir(self.cfg, run_id))
                if script is None:
                    raise radio_episode.RadioError("this run has no radio script yet, so no section to regenerate")
                radio_episode.section_index(script, section)
        except radio_episode.RadioError as e:
            raise JobError(str(e), 400) from None
        return _Options(rewrite_script=rewrite_script, section=section)

    def saved_prefs(self) -> prefs.Prefs:
        """The saved preferences over the config defaults (`store.prefs.load_prefs`), read only."""
        conn = self._read_only()
        try:
            return prefs.load_prefs(conn, self.cfg)
        except sqlite3.Error:
            return prefs.load_prefs(None, self.cfg)
        finally:
            if conn is not None:
                conn.close()

    def _query(self, sql: str, args: tuple) -> list[sqlite3.Row]:
        conn = self._read_only()
        if conn is None:
            return []
        try:
            return conn.execute(sql, args).fetchall()
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def _read_only(self) -> sqlite3.Connection | None:
        """A read-only connection, or None when the database does not exist yet (reading never creates it)."""
        if not self.db_path.is_file():
            return None
        try:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            return None
        conn.row_factory = sqlite3.Row
        return conn

    def _events(self, job: Job) -> Path | None:
        return events_path(self.cfg.data_dir, job)

    def _stamp(self) -> str:
        return _iso(self._now(), self.tz)


def _expected(e: Exception) -> bool:
    """Errors that the event log and the job row explain well enough, without a traceback in the app log."""
    expected = (TextGenError, TtsError, radio_episode.RadioError, finder_job.FinderError, ValueError, OSError, JobError)
    return isinstance(e, expected)


def _iso(moment: dt.datetime, tz: ZoneInfo) -> str:
    return moment.astimezone(tz).isoformat(timespec="seconds")


def _parse_time(value: Any) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None
