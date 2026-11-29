"""The daily scheduler (architecture 3.3): one scheduled attempt per day, failed or not, and catch-up on start."""

import datetime as dt
import threading
import time

import pytest

from news_digest.jobs import JobRunner
from news_digest.scheduler import Scheduler, parse_time
from news_digest.store import db, prefs
from tests.job_helpers import WAIT_S, Clock, FakeDigest, job_config

TUNIS = dt.timezone(dt.timedelta(hours=1))  # Africa/Tunis in November (no summer time)


def local(day: int, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(2026, 11, day, hour, minute, tzinfo=TUNIS)


@pytest.fixture
def cfg(tmp_path):
    return job_config(tmp_path)


@pytest.fixture
def clock():
    return Clock(local(28, 6))


def set_prefs(cfg, **values):
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    for key, value in values.items():
        prefs.set_pref(conn, key, value)
    conn.close()


def make(cfg, clock, digest_job=None):
    runner = JobRunner(cfg, digest_job=digest_job or FakeDigest(), now=clock)
    return runner, Scheduler(cfg, runner, now=clock)


def ended(runner, job):
    assert runner.wait(job.id, WAIT_S)
    return runner.get(job.id)


def test_nothing_is_scheduled_by_default(cfg, clock):
    runner, sched = make(cfg, clock)
    clock.set(local(28, 23))
    assert sched.tick() is None
    set_prefs(cfg, schedule_time="08:00")
    assert sched.tick() is None
    assert runner.recent() == []


def test_the_run_starts_at_the_scheduled_time_in_the_configured_zone(cfg, clock):
    set_prefs(cfg, schedule_enabled=True, schedule_time="08:00")
    runner, sched = make(cfg, clock)
    clock.set(local(28, 7, 59))
    assert sched.tick() is None
    clock.set(dt.datetime(2026, 11, 28, 7, 0, tzinfo=dt.UTC))  # 08:00 in Tunis
    job = sched.tick()
    assert job is not None and (job.trigger, job.run_id) == ("schedule", "2026-11-28-0800")
    assert ended(runner, job).status == "ok"


def test_one_scheduled_attempt_per_day_even_when_it_failed(cfg, clock):
    set_prefs(cfg, schedule_enabled=True, schedule_time="08:00")
    failing = FakeDigest(answers={"shortlist": ["bad", "bad"]})
    runner, sched = make(cfg, clock, failing)
    clock.set(local(28, 8))
    job = sched.tick()
    assert ended(runner, job).status == "failed"
    for later in (local(28, 8, 1), local(28, 12), local(28, 23, 59)):
        clock.set(later)
        assert sched.tick() is None
    assert len(failing.calls) == 1
    clock.set(local(29, 7, 59))
    assert sched.tick() is None
    clock.set(local(29, 8))
    runner.digest_job = FakeDigest()
    job = sched.tick()
    assert job is not None and ended(runner, job).status == "ok"
    assert [j.trigger for j in runner.recent()] == ["schedule", "schedule"]


def test_catch_up_on_start_when_the_time_passed(cfg, clock):
    set_prefs(cfg, schedule_enabled=True, schedule_time="08:00")
    runner, _ = make(cfg, clock)
    clock.set(local(28, 14, 30))  # the app (or WSL) was down at 08:00
    sched = Scheduler(cfg, runner, now=clock)  # a fresh start
    job = sched.tick()
    assert job is not None and job.run_id == "2026-11-28-1430"
    ended(runner, job)
    restarted = Scheduler(cfg, JobRunner(cfg, digest_job=FakeDigest(), now=clock), now=clock)
    clock.set(local(28, 15))
    assert restarted.tick() is None  # a restart later that day does not run it again


def test_no_catch_up_of_a_past_day(cfg, clock):
    set_prefs(cfg, schedule_enabled=True, schedule_time="08:00")
    runner, sched = make(cfg, clock)
    clock.set(local(29, 1))  # 28 November was missed; 29 November is not due yet
    assert sched.tick() is None
    assert runner.recent() == []


def test_a_manual_run_earlier_that_day_does_not_skip_the_scheduled_run(cfg, clock):
    set_prefs(cfg, schedule_enabled=True, schedule_time="08:00")
    runner, sched = make(cfg, clock)
    clock.set(local(28, 7))
    ended(runner, runner.start("digest", "manual"))
    clock.advance(minutes=1)
    ended(runner, runner.start("digest", "cli"))
    clock.set(local(28, 8))
    job = sched.tick()
    assert job is not None and job.trigger == "schedule"
    ended(runner, job)


def test_a_busy_runner_delays_the_scheduled_run_until_the_next_check(cfg, clock):
    set_prefs(cfg, schedule_enabled=True, schedule_time="08:00")
    gate = threading.Event()
    runner, sched = make(cfg, clock, FakeDigest(gate))
    clock.set(local(28, 7, 58))
    manual = runner.start("digest", "manual")
    clock.set(local(28, 8))
    assert sched.tick() is None  # not attempted yet: nothing was started
    gate.set()
    ended(runner, manual)
    clock.set(local(28, 8, 1))
    job = sched.tick()
    assert job is not None and job.trigger == "schedule"
    ended(runner, job)


@pytest.mark.parametrize("bad", ["8:00", "25:00", "08:60", "", 800, None])
def test_a_bad_schedule_time_falls_back_to_0800(cfg, clock, bad):
    set_prefs(cfg, schedule_enabled=True, schedule_time=bad)
    runner, sched = make(cfg, clock)
    clock.set(local(28, 7, 59))
    assert sched.tick() is None
    clock.set(local(28, 8))
    job = sched.tick()
    assert job is not None and ended(runner, job).trigger == "schedule"


@pytest.mark.parametrize("bad", ["yes", 1, None])
def test_schedule_enabled_must_be_true(cfg, clock, bad):
    set_prefs(cfg, schedule_enabled=bad, schedule_time="08:00")
    _, sched = make(cfg, clock)
    clock.set(local(28, 9))
    assert sched.tick() is None


def test_parse_time():
    assert parse_time("07:05") == dt.time(7, 5)
    assert parse_time("23:59") == dt.time(23, 59)
    assert parse_time("7:05") is None


def test_the_scheduler_thread_checks_at_start_and_stops(cfg, clock):
    set_prefs(cfg, schedule_enabled=True, schedule_time="08:00")
    clock.set(local(28, 9))
    runner = JobRunner(cfg, digest_job=FakeDigest(), now=clock)
    sched = Scheduler(cfg, runner, now=clock, interval_s=0.05)
    sched.start()
    try:
        deadline = time.monotonic() + WAIT_S
        while not runner.recent() and time.monotonic() < deadline:
            time.sleep(0.02)
        [job] = runner.recent()
        assert job.trigger == "schedule"
        ended(runner, job)
    finally:
        sched.stop()
    assert len(runner.recent()) == 1


class RecordRadio:
    """A radio job that only records its calls (the radio pipeline has its own tests)."""

    def __init__(self):
        self.calls = []

    def __call__(self, cfg, run_id, conn, on_event, cancel, *, provider, job_id, rewrite_script, section):
        self.calls.append((run_id, rewrite_script, section))


def radio_scheduler(cfg, clock, digest_job=None):
    radio = RecordRadio()
    runner = JobRunner(
        cfg, digest_job=digest_job or FakeDigest(), radio_job=radio, tts_provider=lambda c, conn: None, now=clock
    )
    return runner, Scheduler(cfg, runner, now=clock), radio


def test_radio_starts_once_after_a_good_scheduled_digest_when_radio_auto_is_on(cfg, clock):
    assert cfg.radio.enabled  # the example config turns the radio on
    set_prefs(cfg, schedule_enabled=True, schedule_time="08:00", radio_auto=True)
    runner, sched, radio = radio_scheduler(cfg, clock)
    clock.set(local(28, 8, 0))
    digest = sched.tick()
    assert ended(runner, digest).status == "ok"
    job = sched.tick()
    assert job is not None and (job.kind, job.trigger, job.run_id) == ("radio", "schedule", digest.run_id)
    assert ended(runner, job).status == "ok"
    assert radio.calls == [(digest.run_id, False, None)]
    assert sched.tick() is None  # one radio job per scheduled run, whatever its result
    clock.set(local(29, 7))
    assert sched.tick() is None  # a new day, before the scheduled time


def test_no_radio_after_the_digest_when_radio_auto_is_off_or_the_digest_failed(cfg, clock):
    set_prefs(cfg, schedule_enabled=True, schedule_time="08:00")
    runner, sched, radio = radio_scheduler(cfg, clock)
    clock.set(local(28, 8, 0))
    assert ended(runner, sched.tick()).status == "ok"
    assert sched.tick() is None and radio.calls == []

    set_prefs(cfg, radio_auto=True)
    failing = FakeDigest(answers={"shortlist": ["bad", "bad"]})
    runner, sched, radio = radio_scheduler(cfg, clock, failing)
    clock.set(local(29, 8, 0))
    assert ended(runner, sched.tick()).status == "failed"
    assert sched.tick() is None and radio.calls == []


def test_no_radio_after_the_digest_when_radio_is_off_in_config(cfg, clock):
    import dataclasses

    off = dataclasses.replace(cfg, radio=dataclasses.replace(cfg.radio, enabled=False))
    set_prefs(off, schedule_enabled=True, schedule_time="08:00", radio_auto=True)
    runner, sched, radio = radio_scheduler(off, clock)
    clock.set(local(28, 8, 0))
    assert ended(runner, sched.tick()).status == "ok"
    assert sched.tick() is None and radio.calls == []


def test_without_its_own_clock_the_scheduler_uses_the_runner_clock(cfg, clock):
    runner = JobRunner(cfg, digest_job=FakeDigest(), now=clock)
    sched = Scheduler(cfg, runner)  # no `now`: as serve builds it
    set_prefs(cfg, schedule_enabled=True, schedule_time="05:30")
    assert sched.due()  # 06:00 on the runner clock, whatever the computer's time is
    set_prefs(cfg, schedule_enabled=True, schedule_time="06:30")
    assert not sched.due()
