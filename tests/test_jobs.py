"""The job runner (architecture 3.3): one job at a time, job rows, event files, cancel, restart recovery, lock."""

import asyncio
import dataclasses
import datetime as dt
import json
import os
import shutil
import signal
import sqlite3
import threading
import types

import pytest

from news_digest import cli, jobs, scheduler
from news_digest.jobs import (
    LOCK_NAME,
    RESTARTED,
    EventLog,
    EventReader,
    JobError,
    JobLock,
    JobRunner,
    event_text,
    read_events,
    stage_states,
)
from news_digest.pipeline.articles import PUBLIC_WEB
from news_digest.store import db, prefs
from news_digest.store.prefs import muted_sources
from news_digest.textgen import base as textgen_base
from news_digest.textgen.fake import FakeText
from news_digest.web import app as web_app
from tests.digest_helpers import FIXTURE_RANK_ANSWER, FIXTURES, extract_answer
from tests.job_helpers import START, WAIT_S, Clock, FakeDigest, job_config

STAGES = ["fetch", "context", "cluster", "rank", "read", "save"]


@pytest.fixture
def cfg(tmp_path):
    return job_config(tmp_path)


@pytest.fixture
def clock():
    return Clock(START)


def runner_for(cfg, clock, **kw):
    return JobRunner(cfg, digest_job=kw.pop("digest_job", None) or FakeDigest(), now=clock, **kw)


def rows(cfg, sql, args=()):
    conn = sqlite3.connect(cfg.data_dir / db.DB_NAME)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


def finish(runner, job):
    assert runner.wait(job.id, WAIT_S), "the job did not end in time"
    return runner.get(job.id)


def test_a_digest_job_runs_and_records_its_row_run_and_events(cfg, clock):
    fake = FakeDigest()
    runner = runner_for(cfg, clock, digest_job=fake)
    job = runner.start("digest", "manual")
    assert (job.status, job.kind, job.trigger, job.run_id) == ("running", "digest", "manual", "2026-11-28-0800")
    done = finish(runner, job)
    assert done.status == "ok" and done.error is None
    assert done.started_at == "2026-11-28T08:00:00+01:00" and done.ended_at
    [run] = rows(cfg, "SELECT * FROM runs")
    assert (run["id"], run["status"]) == ("2026-11-28-0800", "ok")
    assert (cfg.data_dir / "runs" / job.run_id / "digest.json").is_file()
    path = cfg.data_dir / "runs" / job.run_id / "jobs" / f"{job.id}.jsonl"
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [e["stage"] for e in events if e["type"] == "stage" and e["stage"] in STAGES] == STAGES
    assert events[-2]["type"] == "done" and events[-1] == {**events[-1], "type": "end", "status": "ok"}
    assert all(e["ts"].startswith("2026-11-28T08:00:00") for e in events)
    assert fake.calls == [("2026-11-28-0800", 24, cfg.text.model)]


def test_a_second_job_is_refused_with_409_while_one_runs(cfg, clock):
    gate = threading.Event()
    runner = runner_for(cfg, clock, digest_job=FakeDigest(gate))
    job = runner.start("digest", "manual")
    clock.advance(minutes=5)
    with pytest.raises(JobError) as exc:
        runner.start("digest", "manual")
    assert exc.value.status == 409 and f"job {job.id} is running" in str(exc.value)
    gate.set()
    assert finish(runner, job).status == "ok"
    assert len(rows(cfg, "SELECT * FROM jobs")) == 1
    assert runner.start("digest", "manual").run_id == "2026-11-28-0805"


def test_cancel_stops_the_job(cfg, clock):
    gate = threading.Event()
    fake = FakeDigest(gate)
    runner = runner_for(cfg, clock, digest_job=fake)
    job = runner.start("digest", "manual")
    assert fake.fetching.wait(WAIT_S)
    assert runner.cancel(job.id).id == job.id
    done = finish(runner, job)
    assert done.status == "cancelled"
    assert rows(cfg, "SELECT status FROM runs") == [{"status": "cancelled"}]
    events = [e for _, e in read_events(cfg.data_dir, done)]
    assert any(e["type"] == "detail" and e["detail"] == "cancel requested" for e in events)
    assert events[-1]["type"] == "end" and events[-1]["status"] == "cancelled"
    assert not (cfg.data_dir / "runs" / job.run_id / "digest.json").exists()


def test_cancel_of_an_ended_or_unknown_job_is_refused(cfg, clock):
    runner = runner_for(cfg, clock)
    job = runner.start("digest", "manual")
    finish(runner, job)
    with pytest.raises(JobError) as exc:
        runner.cancel(job.id)
    assert exc.value.status == 409 and "not running" in str(exc.value)
    with pytest.raises(JobError) as exc:
        runner.cancel(999)
    assert exc.value.status == 404


def test_a_job_of_another_process_cannot_be_cancelled_here(cfg, clock):
    runner = runner_for(cfg, clock)
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    conn.execute("INSERT INTO jobs (kind, status, trigger, started_at) VALUES ('digest', 'running', 'cli', 'x')")
    conn.close()
    with pytest.raises(JobError) as exc:
        runner.cancel(1)
    assert exc.value.status == 409 and "another process" in str(exc.value)


def test_a_failed_run_records_the_error(cfg, clock):
    fake = FakeDigest(answers={"rank": ["not json", "still not json"]})
    runner = runner_for(cfg, clock, digest_job=fake)
    done = finish(runner, runner.start("digest", "manual"))
    assert done.status == "failed" and "rank" in done.error
    events = [e for _, e in read_events(cfg.data_dir, done)]
    assert [e["type"] for e in events[-2:]] == ["error", "end"]
    assert events[-1]["status"] == "failed"


def test_a_job_that_fails_before_its_run_folder_exists_still_ends(cfg, clock):
    def broken(*args, **kwargs):
        raise RuntimeError("could not start")

    runner = runner_for(cfg, clock, digest_job=broken)
    done = finish(runner, runner.start("digest", "manual"))
    assert (done.status, done.error) == ("failed", "could not start")
    assert read_events(cfg.data_dir, done) == []
    clock.advance(minutes=1)
    runner.digest_job = FakeDigest()
    assert finish(runner, runner.start("digest", "manual")).status == "ok"  # the lock was released


def test_the_end_event_counts_the_warnings_of_an_ok_job(cfg, clock):
    def warns(cfg, run_id, conn, on_event, cancel, **kwargs):
        (cfg.data_dir / "runs" / run_id).mkdir(parents=True)
        on_event({"type": "warning", "message": "the model made no web search"})

    runner = runner_for(cfg, clock, digest_job=warns)
    done = finish(runner, runner.start("digest", "manual"))
    end = read_events(cfg.data_dir, done)[-1][1]
    assert done.status == "ok" and end["warnings"] == 1
    assert event_text(end) == "Job finished with 1 warning"


def test_one_run_per_minute(cfg, clock):
    runner = runner_for(cfg, clock)
    finish(runner, runner.start("digest", "manual"))
    with pytest.raises(JobError) as exc:
        runner.start("digest", "manual")
    assert exc.value.status == 409 and "2026-11-28-0800 exists already" in str(exc.value)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"kind": "radio"}, "needs the run_id"),
        ({"kind": "podcast"}, "unknown job kind"),
        ({"kind": "digest", "window": "forever"}, "window 'forever'"),
        ({"kind": "digest", "window": "999d"}, "at most"),
        ({"kind": "digest", "model": "gpt-9"}, "not one of [text] models"),
    ],
)
def test_bad_requests_are_refused_with_400_and_write_nothing(cfg, clock, kwargs, message):
    runner = runner_for(cfg, clock)
    kind = kwargs.pop("kind")
    with pytest.raises(JobError) as exc:
        runner.start(kind, "manual", **kwargs)
    assert exc.value.status == 400 and message in str(exc.value)
    assert runner.recent() == []


def test_a_digest_without_a_text_model_is_refused_with_400(cfg, clock):
    text = dataclasses.replace(cfg.text, method="openai_compat", base_url="https://x.test/v1", model=None, models=())
    runner = runner_for(dataclasses.replace(cfg, text=text), clock)
    with pytest.raises(JobError) as exc:
        runner.start("digest", "manual")
    assert exc.value.status == 400 and "no model is set for [text] (openai_compat)" in str(exc.value)
    assert runner.recent() == []


def test_window_comes_from_the_request_then_prefs_then_config_and_model_never_from_prefs(cfg, clock):
    # There is no model preference (Settings redesign): a saved "model" pref is ignored, a run uses [text] model.
    fake = FakeDigest()
    runner = runner_for(cfg, clock, digest_job=fake)
    finish(runner, runner.start("digest", "manual", window="2d", model="opus"))
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    prefs.set_pref(conn, "window", "48h")
    prefs.set_pref(conn, "model", "sonnet")
    conn.close()
    clock.advance(minutes=1)
    finish(runner, runner.start("digest", "manual"))
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    prefs.set_pref(conn, "window", "nonsense")
    prefs.set_pref(conn, "model", "not-offered")
    conn.close()
    clock.advance(minutes=1)
    finish(runner, runner.start("digest", "manual"))
    assert cfg.text.model != "sonnet"
    assert [c[1:] for c in fake.calls] == [(48, "opus"), (48, cfg.text.model), (24, cfg.text.model)]
    assert runner.default_model() == cfg.text.model and runner.default_window() == cfg.digest.window


# --- restart recovery ---------------------------------------------------------------------------------


def crashed_job(cfg):
    """Rows as an app that died during a job leaves them."""
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    conn.execute(
        "INSERT INTO runs (id, created_at, status) VALUES ('2026-11-27-0800', '2026-11-27T08:00:00+01:00', 'running')"
    )
    conn.execute(
        "INSERT INTO jobs (kind, run_id, status, trigger, started_at) "
        "VALUES ('digest', '2026-11-27-0800', 'running', 'manual', '2026-11-27T08:00:00+01:00')"
    )
    conn.close()


def test_restart_marks_running_jobs_and_runs_failed(cfg, clock):
    crashed_job(cfg)
    runner = runner_for(cfg, clock)
    assert runner.recover() == 1
    [job] = runner.recent()
    assert (job.status, job.error) == ("failed", RESTARTED) and job.ended_at
    assert rows(cfg, "SELECT status, error FROM runs") == [{"status": "failed", "error": RESTARTED}]
    assert runner.recover() == 0


def test_recovery_leaves_a_job_alone_while_another_process_holds_the_lock(cfg, clock):
    crashed_job(cfg)  # here: the row of a `news-digest run` that is still running
    other = JobLock(cfg.data_dir / LOCK_NAME)
    assert other.acquire()
    runner = runner_for(cfg, clock)
    try:
        assert runner.recover() == 0
        assert runner.running().status == "running"
    finally:
        other.release()
    # once the other process is gone, the next start cleans up under the lock
    job = runner.start("digest", "manual")
    assert rows(cfg, "SELECT status FROM jobs WHERE id = 1") == [{"status": "failed"}]
    assert finish(runner, job).status == "ok"


# --- lock between `news-digest run` and the app ----------------------------------------------------


def test_the_app_refuses_a_job_while_the_lock_is_held_elsewhere(cfg, clock):
    other = JobLock(cfg.data_dir / LOCK_NAME)
    assert other.acquire()
    try:
        with pytest.raises(JobError) as exc:
            runner_for(cfg, clock).start("digest", "manual")
        assert exc.value.status == 409 and "news-digest run" in str(exc.value)
    finally:
        other.release()
    assert runner_for(cfg, clock).recent() == []


def write_config(cfg, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(f'data_dir = "{cfg.data_dir}"\ntimezone = "Africa/Tunis"\n', encoding="utf-8")
    return path


def test_cli_run_refuses_while_the_app_runs_a_job(cfg, clock, tmp_path, capsys):
    gate = threading.Event()
    app_runner = runner_for(cfg, clock, digest_job=FakeDigest(gate))
    job = app_runner.start("digest", "manual")
    try:
        assert cli.main(["--config", str(write_config(cfg, tmp_path)), "run"]) == 1
        assert "another job is running" in capsys.readouterr().err
    finally:
        gate.set()
    assert finish(app_runner, job).status == "ok"
    assert len(rows(cfg, "SELECT * FROM jobs")) == 1


def test_cli_run_holds_the_lock_so_the_app_refuses(cfg, tmp_path, capsys, monkeypatch):
    app_runner = JobRunner(cfg, digest_job=FakeDigest())
    seen = {}

    def digest_job(*args, **kwargs):
        with pytest.raises(JobError) as exc:
            app_runner.start("digest", "manual")
        seen["refused"] = str(exc.value)
        FakeDigest()(*args, **kwargs)

    monkeypatch.setattr(jobs, "run_digest_job", digest_job)
    assert cli.main(["--config", str(write_config(cfg, tmp_path)), "run", "--window", "2d"]) == 0
    assert "news-digest run" in seen["refused"]
    err = capsys.readouterr().err
    assert "Fetch feeds" in err and "Job finished" in err
    [job] = rows(cfg, "SELECT * FROM jobs")
    assert (job["trigger"], job["status"]) == ("cli", "ok")


def test_cli_run_reports_a_failed_run(cfg, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(jobs, "run_digest_job", FakeDigest(answers={"rank": ["x", "y"]}))
    assert cli.main(["--config", str(write_config(cfg, tmp_path)), "run"]) == 1
    assert "Job failed" in capsys.readouterr().err


def test_cli_run_refuses_a_bad_model(cfg, tmp_path, capsys):
    assert cli.main(["--config", str(write_config(cfg, tmp_path)), "run", "--model", "gpt-9"]) == 1
    assert "not one of [text] models" in capsys.readouterr().err


def test_the_lock_is_released_after_each_job(cfg, clock):
    runner = runner_for(cfg, clock)
    finish(runner, runner.start("digest", "manual"))
    other = JobLock(cfg.data_dir / LOCK_NAME)
    assert other.acquire()
    other.release()


# --- events --------------------------------------------------------------------------------------------


def test_event_reader_reads_only_complete_new_lines(tmp_path):
    path = tmp_path / "1.jsonl"
    path.write_text('{"type": "stage", "stage": "fetch"}\n{"type": "det', encoding="utf-8")
    reader = EventReader(path)
    assert reader.read_new() == [(1, {"type": "stage", "stage": "fetch"})]
    with path.open("a", encoding="utf-8") as f:
        f.write('ail", "detail": "x"}\nnot json\n{"type": "end", "status": "ok"}\n')
    assert reader.read_new() == [(2, {"type": "detail", "detail": "x"}), (4, {"type": "end", "status": "ok"})]
    assert reader.read_new() == []
    assert [n for n, _ in EventReader(path, after=2).read_new()] == [4]
    assert EventReader(tmp_path / "missing.jsonl").read_new() == []


def test_event_text():
    assert event_text({"type": "stage", "stage": "cluster"}) == "Group the stories"
    assert event_text({"type": "stage", "stage": "validate", "task": "rank", "attempt": 2}) == (
        "rank: checking the answer (attempt 2)"
    )
    assert event_text({"type": "detail", "task": "rank", "detail": "calling the model"}) == "rank: calling the model"
    assert event_text({"type": "warning", "message": "TAP: feed failed"}) == "Warning: TAP: feed failed"
    assert event_text({"type": "done", "input_tokens": 10, "output_tokens": 2, "cost_usd": 0.5}) == (
        "Digest saved: 10 tokens in, 2 out, $0.50"
    )
    assert event_text(
        {"type": "done", "input_tokens": 10, "output_tokens": 2, "cost_usd": 0.5, "answered_models": ["m-1"]}
    ) == ("Digest saved: 10 tokens in, 2 out, $0.50, answered by m-1")
    assert event_text({"type": "end", "status": "failed", "error": "boom"}) == "Job failed: boom"
    assert event_text({"type": "end", "status": "ok", "error": None}) == "Job finished"
    assert event_text({"type": "end", "status": "ok", "error": None, "warnings": 0}) == "Job finished"
    assert event_text({"type": "end", "status": "ok", "warnings": 1}) == "Job finished with 1 warning"
    assert event_text({"type": "end", "status": "ok", "warnings": 2}) == "Job finished with 2 warnings"
    assert event_text({"type": "end", "status": "failed", "error": "boom", "warnings": 2}) == "Job failed: boom"
    assert event_text({"type": "spent", "input_tokens": 10, "output_tokens": 2, "cost_usd": 0.024}) == (
        "Spent before the job ended: 10 tokens in, 2 out, $0.02"
    )
    assert event_text({"type": "spent", "input_tokens": 10, "output_tokens": 2, "cost_usd": None,
                       "cost_note": "cost unknown (no [text.prices])"}) == (
        "Spent before the job ended: 10 tokens in, 2 out, cost unknown (no [text.prices])"
    )  # fmt: skip
    finder_done = {"type": "done", "job": "source_finder", "proposed": 0, "refused": 0, "web_searches": 0}
    assert event_text(finder_done) == "Sources checked: 0 proposed, 0 refused by the check, 0 web searches"
    inflated = {**finder_done, "web_searches": 13, "searches_counted": 3}
    assert (
        event_text(inflated) == "Sources checked: 0 proposed, 0 refused by the check, 13 web searches reported (3 run)"
    )


def test_event_log_counts_warnings(tmp_path):
    emit = EventLog(None, lambda: "2026-12-02T12:00:00+01:00")
    emit({"type": "detail", "detail": "x"})
    emit({"type": "warning", "message": "a"})
    emit({"type": "warning", "message": "b"})
    assert emit.warnings == 2


def test_stage_states():
    events = [{"type": "stage", "stage": "fetch"}, {"type": "stage", "stage": "context"}]
    states = [s for _, _, s in stage_states("digest", "running", events)]
    assert states == ["done", "current", "pending", "pending", "pending", "pending", "pending"]  # search may come
    assert [s for _, _, s in stage_states("digest", "failed", events)][:3] == ["done", "failed", "pending"]
    assert {s for _, _, s in stage_states("digest", "ok", events)} == {"done"}
    assert {s for _, _, s in stage_states("digest", "running", [])} == {"pending"}
    # Web search is listed only when the run makes it, or may still make it.
    past = [*events, {"type": "stage", "stage": "cluster"}]
    assert "search" not in [sid for sid, _, _ in stage_states("digest", "running", past)]
    assert "search" not in [sid for sid, _, _ in stage_states("digest", "ok", events)]
    searched = [*events, {"type": "stage", "stage": "search"}]
    assert ("search", "Search the web", "current") in stage_states("digest", "running", searched)


# --- wiring ----------------------------------------------------------------------------------------------


def test_the_real_digest_job_uses_the_default_steps(cfg, monkeypatch):
    seen = {}

    def fake_run_digest(cfg_, run_id, steps, conn, on_event, cancel, **kw):
        seen.update(run_id=run_id, kw=kw, steps=steps)

    monkeypatch.setattr(jobs.digest_pipeline, "run_digest", fake_run_digest)
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    try:
        jobs.run_digest_job(cfg, "2026-11-28-0800", conn, print, threading.Event(), window_hours=48, model="opus")
    finally:
        conn.close()
    assert seen["run_id"] == "2026-11-28-0800" and seen["kw"] == {"window_hours": 48, "model": "opus"}
    reads = []
    monkeypatch.setattr(
        jobs.digest_pipeline.article_step, "read_into", lambda *a, **kw: reads.append(kw["guard"]) or ["read"]
    )
    assert seen["steps"].read_articles(cfg.data_dir, ["1"], threading.Event()) == ["read"]
    assert reads == [PUBLIC_WEB]  # the real read step, with the SSRF guard of the public web


def fake_system_time(monkeypatch, moment: dt.datetime) -> None:
    """Every `dt.datetime.now()` in jobs and scheduler returns `moment`, as if the computer's clock said so."""

    class FakeDatetime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)

    fake_dt = types.SimpleNamespace(**{name: getattr(dt, name) for name in dir(dt) if not name.startswith("__")})
    fake_dt.datetime = FakeDatetime
    for module in (jobs, scheduler):
        monkeypatch.setattr(module, "dt", fake_dt)


@pytest.mark.parametrize("system_hour", [0, 11])  # 01:00 and 12:00 in Tunis: before and after the 07:30 run
def test_serve_recovers_and_catches_up_before_serving(cfg, clock, monkeypatch, system_hour):
    """The scheduler in serve uses the runner's clock (START, 08:00 in Tunis), whatever the computer's time is."""
    fake_system_time(monkeypatch, dt.datetime(2026, 11, 28, system_hour, 0, tzinfo=dt.UTC))
    crashed_job(cfg)
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    prefs.set_pref(conn, "schedule_enabled", True)
    prefs.set_pref(conn, "schedule_time", "07:30")
    conn.close()
    seen = {}
    runner = runner_for(cfg, clock)

    async def no_servers(servers, on_stop=None):
        for _ in range(200):  # the scheduler's first check (the catch-up) runs in its thread
            if len(runner.recent()) == 2:
                break
            await asyncio.sleep(0.02)
        seen["jobs"] = runner.recent()

    monkeypatch.setattr(web_app, "_run_servers", no_servers)
    web_app.serve(cfg, runner=runner)
    newest, crashed = seen["jobs"]
    assert (crashed.status, crashed.error) == ("failed", RESTARTED)
    assert newest.trigger == "schedule"
    assert runner.wait(newest.id, WAIT_S)


def test_a_run_uses_the_saved_window_and_mutes_and_the_config_model(cfg, clock, monkeypatch):
    """Acceptance: the real digest job takes window, muted sources and muted topics from prefs, and the model from
    [text] model (a saved "model" pref, left by an older version, is ignored)."""
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    prefs.set_pref(conn, "window", "48h")
    prefs.set_pref(conn, "model", "opus")
    prefs.set_pref(conn, "muted_sources", ["Example Feed"])
    prefs.set_pref(conn, "muted_topics", ["celebrity gossip"])
    conn.close()
    seen = {}

    def fake_fetch_into(cfg_, conn_, run_dir, window_hours, cancel, **kw):  # no network
        seen["window_hours"], seen["muted"] = window_hours, muted_sources(conn_)
        shutil.copy(FIXTURES / "raw.json", run_dir / "raw.json")
        return []

    def fake_read(run_dir, refs, cancel, **kw):  # no network
        shutil.copy(FIXTURES / "articles.json", run_dir / "articles.json")
        return []

    fake = FakeText({"rank": [FIXTURE_RANK_ANSWER], "extract": [extract_answer]})
    monkeypatch.setattr(jobs.digest_pipeline, "fetch_into", fake_fetch_into)
    monkeypatch.setattr(jobs.digest_pipeline.article_step, "read_into", fake_read)
    monkeypatch.setattr(textgen_base, "adapter_for", lambda text_cfg: fake)  # never a real model
    runner = JobRunner(cfg, now=clock)  # the default digest job, as in the app and `news-digest run`
    done = finish(runner, runner.start("digest", "manual"))
    assert done.status == "ok", done.error
    assert seen == {"window_hours": 48, "muted": {"example feed"}}
    assert cfg.text.model != "opus" and {r.cfg.model for r in fake.requests} == {cfg.text.model}
    assert all("celebrity gossip" in r.user for r in fake.calls("rank"))
    # a model chosen on the run page wins for that run only
    clock.advance(minutes=1)
    fake2 = FakeText({"rank": [{"keep": []}]})  # the stories of the first run are left out of the second
    monkeypatch.setattr(textgen_base, "adapter_for", lambda text_cfg: fake2)
    assert finish(runner, runner.start("digest", "manual", model="haiku")).status == "ok"
    assert {r.cfg.model for r in fake2.requests} == {"haiku"}
    assert runner.default_model() == cfg.text.model


# --- `news-digest run` stopped by a signal ------------------------------------------------------------


def signal_when_fetching(fake, signum):
    def send():
        if fake.fetching.wait(WAIT_S):
            os.kill(os.getpid(), signum)

    threading.Thread(target=send, daemon=True).start()


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_cli_run_cancels_the_job_on_ctrl_c_or_sigterm(cfg, tmp_path, monkeypatch, capsys, signum):
    fake = FakeDigest(threading.Event())  # the gate stays closed: the job waits at fetch until cancelled
    monkeypatch.setattr(jobs, "run_digest_job", fake)
    signal_when_fetching(fake, signum)
    before = signal.getsignal(signal.SIGTERM)
    assert cli.main(["--config", str(write_config(cfg, tmp_path)), "run"]) == 130
    assert signal.getsignal(signal.SIGTERM) == before  # restored
    [job] = rows(cfg, "SELECT status FROM jobs")
    assert job["status"] == "cancelled"
    assert rows(cfg, "SELECT status FROM runs") == [{"status": "cancelled"}]
    assert "cancelling the job" in capsys.readouterr().err


def test_cli_run_waits_a_bounded_time_after_cancel(cfg, tmp_path, monkeypatch, capsys):
    release, ended = threading.Event(), threading.Event()
    fetching = threading.Event()

    def stubborn(cfg_, run_id, conn, on_event, cancel, **kw):  # ignores cancel
        fetching.set()
        release.wait(WAIT_S)
        ended.set()

    fake = type("F", (), {"fetching": fetching})()
    monkeypatch.setattr(jobs, "run_digest_job", stubborn)
    monkeypatch.setattr(jobs, "SHUTDOWN_WAIT_S", 0.2)
    signal_when_fetching(fake, signal.SIGTERM)
    try:
        assert cli.main(["--config", str(write_config(cfg, tmp_path)), "run"]) == 1
        assert "did not stop in time" in capsys.readouterr().err
    finally:
        release.set()
        assert ended.wait(WAIT_S)
