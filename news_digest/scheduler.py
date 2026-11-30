"""Daily scheduled digest run with catch-up (architecture 3.3).

One scheduled attempt per day (in the configured `timezone`), whatever its result: at the scheduled time, a
digest job with trigger `schedule` starts if no job with trigger `schedule` started today. A failed scheduled
run is not retried, so a broken config cannot loop or spend quota on every restart. A manual or `cli` run
earlier that day does not skip the scheduled one.

Catch-up: the first check runs when the app starts, so a time that passed while the app was down (or while WSL
slept) still gets its run that day. When another job is running, the scheduled run waits for the next check:
it has not been attempted yet.

Settings come from the saved prefs (`store.prefs.load_prefs`, spec 4.4): `schedule_enabled` (default off, so a
new install never spends quota on its own) and `schedule_time` (`HH:MM`, default 08:00, also used when the saved
value is not valid).

Radio after the digest (`radio_auto` in prefs, and `[radio] enabled`): once today's scheduled digest has ended
`ok`, the next check starts one radio job (trigger `schedule`) on that run, unless a radio job on that run exists
already (whatever its result, so a failure is not retried). It skips the confirm step of the UI but not the
daily TTS cap, which the radio job checks before any request (and before the script is written).
"""

import datetime as dt
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from news_digest.config import Config
from news_digest.jobs import Job, JobError, JobRunner

CHECK_INTERVAL_S = 30.0
TIME = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")

log = logging.getLogger("news_digest.scheduler")


@dataclass(frozen=True)
class Schedule:
    enabled: bool
    at: dt.time | None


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
        self.runner = runner
        self.tz = ZoneInfo(cfg.timezone)
        self.interval_s = interval_s
        self._now = now or runner.now  # one clock with the runner, whose jobs it compares against
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def cfg(self) -> Config:
        """The runner's config, so a config reload (the settings provider form) reaches the scheduler too."""
        return self.runner.cfg

    def schedule(self) -> Schedule:
        saved = self.runner.saved_prefs()
        return Schedule(saved.schedule_enabled, parse_time(saved.schedule_time))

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
        """One check: start the scheduled run when it is due, else the radio job after it. Returns the job it
        started."""
        if not self.due():
            return self.radio_tick()
        try:
            job = self.runner.start("digest", "schedule")
        except JobError as e:
            log.info("scheduled run waits for the next check: %s", e)
            return None
        log.info("scheduled run started: job %d, run %s", job.id, job.run_id)
        return job

    def radio_due(self) -> str | None:
        """The run of today's good scheduled digest when its radio job should start now, else None."""
        if not self.cfg.radio.enabled or not self.runner.saved_prefs().radio_auto:
            return None
        today = self._now().astimezone(self.tz).date()
        recent = self.runner.recent()
        for job in recent:
            if job.kind != "digest" or job.trigger != "schedule":
                continue
            started = job.started_at and dt.datetime.fromisoformat(job.started_at).astimezone(self.tz).date()
            if started != today:
                return None
            if job.status != "ok" or job.run_id is None:
                return None
            if any(j.kind == "radio" and j.run_id == job.run_id for j in recent):
                return None
            return job.run_id
        return None

    def radio_tick(self) -> Job | None:
        run_id = self.radio_due()
        if run_id is None:
            return None
        try:
            job = self.runner.start("radio", "schedule", run_id=run_id)
        except JobError as e:
            log.info("radio after the scheduled run waits for the next check: %s", e)
            return None
        log.info("radio after the scheduled run started: job %d, run %s", job.id, run_id)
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
