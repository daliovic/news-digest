"""Daily scheduled digest run with catch-up (architecture 3.3).

One scheduled attempt per day (in the configured `timezone`), whatever its result: at the scheduled time, a
digest job with trigger `schedule` starts if no job with trigger `schedule` started today. A failed scheduled
run is not retried, so a broken config cannot loop or spend quota on every restart. A manual or `cli` run
earlier that day does not skip the scheduled one.

Catch-up: the first check runs when the app starts, so a time that passed while the app was down (or while WSL
slept) still gets its run that day. When another job is running, the scheduled run waits for the next check:
it has not been attempted yet.

Settings come from prefs (spec 4.4): `schedule_enabled` (default off, so a new install never spends quota on its
own) and `schedule_time` (`HH:MM`, default 08:00).
"""

import datetime as dt
import logging
import re
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from news_digest.config import Config
from news_digest.jobs import Job, JobError, JobRunner
from news_digest.store import db, prefs

DEFAULT_TIME = dt.time(8, 0)
CHECK_INTERVAL_S = 30.0
TIME = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")
# Hook for plan M7: start the radio job after a good scheduled digest when `radio_auto` is on.

log = logging.getLogger("news_digest.scheduler")


@dataclass(frozen=True)
class Schedule:
    enabled: bool
    at: dt.time | None  # None when the saved time is not valid (then nothing is scheduled)


def parse_time(value: object) -> dt.time | None:
    m = TIME.match(value) if isinstance(value, str) else None
    return dt.time(int(m[1]), int(m[2])) if m else None


class Scheduler:
    def __init__(
        self,
        cfg: Config,
        runner: JobRunner,
        *,
        now: Callable[[], dt.datetime] | None = None,
        interval_s: float = CHECK_INTERVAL_S,
    ):
        self.cfg = cfg
        self.runner = runner
        self.tz = ZoneInfo(cfg.timezone)
        self.interval_s = interval_s
        self._now = now or (lambda: dt.datetime.now(dt.UTC))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def schedule(self) -> Schedule:
        values = _prefs(self.cfg)
        enabled = values.get("schedule_enabled") is True
        raw_time = values.get("schedule_time")
        at = DEFAULT_TIME if raw_time is None else parse_time(raw_time)
        if enabled and at is None:
            log.warning("schedule_time %r is not HH:MM: no scheduled run", raw_time)
        return Schedule(enabled, at)

    def due(self) -> bool:
        """Is the scheduled run of today due now (time passed, no `schedule` job today)?"""
        plan = self.schedule()
        if not plan.enabled or plan.at is None:
            return False
        local = self._now().astimezone(self.tz)
        if local.time() < plan.at:
            return False
        return not self.runner.scheduled_on(local.date())

    def tick(self) -> Job | None:
        """One check: start the scheduled run when it is due. Returns the job it started."""
        if not self.due():
            return None
        try:
            job = self.runner.start("digest", "schedule")
        except JobError as e:
            log.info("scheduled run waits for the next check: %s", e)
            return None
        log.info("scheduled run started: job %d, run %s", job.id, job.run_id)
        return job

    # --- background thread (the app)

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("the scheduler runs already")
        self._thread = threading.Thread(target=self._loop, name="news-digest-scheduler", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def _loop(self) -> None:
        while True:
            try:
                self.tick()  # the first check, right at start, is the catch-up
            except Exception:
                log.exception("scheduler check failed")
            if self._stop.wait(self.interval_s):
                return


def _prefs(cfg: Config) -> dict:
    path = cfg.data_dir / db.DB_NAME
    if not path.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return {}
    try:
        return {key: prefs.get_pref(conn, key) for key in ("schedule_enabled", "schedule_time")}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
