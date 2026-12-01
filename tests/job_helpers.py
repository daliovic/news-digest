"""Shared helpers for the job runner, scheduler and run page tests: a fake clock and a FakeText digest job."""

import dataclasses
import datetime as dt
import threading

from news_digest.pipeline.digest import DigestSteps, run_digest
from news_digest.textgen.fake import FakeText
from tests.digest_helpers import example_config, fixture_steps, model_digest, model_shortlist

WAIT_S = 10.0


class Clock:
    """A fake clock: `now()` returns the set time; `advance()` moves it."""

    def __init__(self, start: dt.datetime):
        self.t = start
        self._lock = threading.Lock()

    def __call__(self) -> dt.datetime:
        with self._lock:
            return self.t

    def set(self, moment: dt.datetime) -> None:
        with self._lock:
            self.t = moment

    def advance(self, **delta) -> None:
        with self._lock:
            self.t = self.t + dt.timedelta(**delta)


class FakeDigest:
    """A digest job that runs the real pipeline with the fixture steps and FakeText (never a model).

    `gate`: while it is not set, the fetch step waits (the job stays at its first stage), until cancel.
    `answers`: FakeText answers per task (default: a valid shortlist and digest).
    `calls`: (run_id, window_hours, model) of every run. `fetching` is set once the job waits at the gate
    (its run folder and its `fetch` stage event exist then).
    """

    def __init__(self, gate: threading.Event | None = None, answers: dict | None = None, clock=None):
        self.gate = gate
        self.answers = answers
        self.clock = clock
        self.calls: list[tuple[str, int, str | None]] = []
        self.started = threading.Event()
        self.fetching = threading.Event()

    def __call__(self, cfg, run_id, conn, on_event, cancel, *, window_hours, model):
        self.calls.append((run_id, window_hours, model))
        answers = self.answers or {"shortlist": [model_shortlist()], "digest": [model_digest()]}
        fake = FakeText({k: list(v) for k, v in answers.items()})
        steps = fixture_steps()
        if self.gate is not None:
            steps = DigestSteps(
                fetch=self._gated(steps.fetch),
                read_articles=steps.read_articles,
                history=steps.history,
                feedback=steps.feedback,
            )
        self.started.set()
        run_digest(
            cfg,
            run_id,
            steps,
            conn,
            on_event,
            cancel,
            window_hours=window_hours,
            model=model,
            adapter=fake,
            now=self.clock,
        )

    def _gated(self, fetch):
        def wrapped(run_dir, window_hours, cancel):
            self.fetching.set()
            while not self.gate.wait(0.02):
                if cancel.is_set():
                    break
            return fetch(run_dir, window_hours, cancel)

        return wrapped


def job_config(tmp_path):
    """The fixtures' config with the radio on (the example has it off), so radio jobs can start."""
    cfg = example_config(tmp_path / "data")
    cfg = dataclasses.replace(cfg, radio=dataclasses.replace(cfg.radio, enabled=True))
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    (cfg.data_dir / "profile.md").write_text("I am a developer in Sampleton.\n", encoding="utf-8")
    return cfg


# 2026-11-28 08:00 in Africa/Tunis (UTC+1)
START = dt.datetime(2026, 11, 28, 7, 0, tzinfo=dt.UTC)
