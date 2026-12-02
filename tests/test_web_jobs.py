"""The run page, the job API and the SSE log (spec 5 and 6), behind the security layer."""

import asyncio
import datetime as dt
import json
import os
import re
import signal
import threading

import pytest
from starlette.testclient import TestClient

from news_digest import __version__
from news_digest.jobs import LOCK_NAME, JobLock, JobRunner
from news_digest.store import db
from news_digest.web import app as web_app
from tests.job_helpers import WAIT_S, Clock, FakeDigest
from tests.web_data import make_config, make_data_dir

BASE = "http://127.0.0.1:8790"
TOKEN = "tok"
GOOD = {"Origin": BASE, "X-ND-Token": TOKEN}


@pytest.fixture
def data_dir(tmp_path):
    return make_data_dir(tmp_path / "data")


@pytest.fixture
def clock():
    return Clock(dt.datetime(2026, 11, 28, 8, 0, tzinfo=dt.UTC))  # 09:00 in Tunis, after the fixture run of 08:00


class Site:
    def __init__(self, data_dir, clock, digest_job=None):
        self.cfg = make_config(data_dir)
        self.runner = JobRunner(self.cfg, digest_job=digest_job or FakeDigest(), now=clock)
        [(_, app)] = web_app.listener_apps(self.cfg, TOKEN, runner=self.runner)
        self.client = TestClient(app, base_url=BASE)

    def start(self, **body):
        return self.client.post("/api/jobs", headers=GOOD, json={"kind": "digest", **body})

    def wait(self, job_id):
        assert self.runner.wait(job_id, WAIT_S)
        return self.runner.get(job_id)


def events_of(body: str) -> list[tuple[str | None, str | None, dict]]:
    """(id, event name, data) of every SSE message with data."""
    out = []
    for block in body.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line and not line.startswith(":"))
        if "data" in fields:
            out.append((fields.get("id"), fields.get("event"), json.loads(fields["data"])))
    return out


def test_start_returns_201_and_the_job_ends_ok(data_dir, clock):
    site = Site(data_dir, clock)
    r = site.start(window="48h", model="opus")
    assert r.status_code == 201
    job = r.json()
    assert (job["kind"], job["status"], job["trigger"]) == ("digest", "running", "manual")
    assert job["events_url"] == f"/api/jobs/{job['id']}/events"
    assert site.wait(job["id"]).status == "ok"
    state = site.client.get(f"/api/jobs/{job['id']}").json()
    assert state["status"] == "ok" and state["run_id"] == "2026-11-28-0900"


def test_a_second_start_gets_409_while_a_job_runs(data_dir, clock):
    gate = threading.Event()
    site = Site(data_dir, clock, FakeDigest(gate))
    first = site.start().json()
    clock.advance(minutes=1)
    r = site.start()
    assert r.status_code == 409 and "is running" in r.json()["error"]
    gate.set()
    site.wait(first["id"])


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"kind": "radio"}, 400),
        ({"kind": "radio", "run_id": "2026-11-28-0800", "rewrite_script": "yes"}, 400),
        ({"kind": "digest", "window": "1y"}, 400),
        ({"kind": "digest", "model": "gpt-9"}, 400),
        ({"kind": "digest", "window": 24}, 400),
        ({}, 400),
    ],
)
def test_bad_job_requests_get_400(data_dir, clock, body, status):
    site = Site(data_dir, clock)
    r = site.client.post("/api/jobs", headers=GOOD, json=body)
    assert r.status_code == status and "error" in r.json()


def test_a_body_that_is_not_a_json_object_gets_400(data_dir, clock):
    site = Site(data_dir, clock)
    r = site.client.post("/api/jobs", headers={**GOOD, "Content-Type": "application/json"}, content=b"[1, 2]")
    assert r.status_code == 400


@pytest.mark.parametrize(
    "headers",
    [{"X-ND-Token": TOKEN}, {"Origin": BASE}, {"Origin": "http://evil.example", "X-ND-Token": TOKEN}],
)
def test_writes_need_the_token_and_origin(data_dir, clock, headers):
    site = Site(data_dir, clock)
    assert site.client.post("/api/jobs", headers=headers, json={"kind": "digest"}).status_code == 403
    assert site.client.post("/api/jobs/1/cancel", headers=headers).status_code == 403
    assert site.runner.recent() == []


def test_the_run_page_form_starts_a_job_without_js(data_dir, clock):
    site = Site(data_dir, clock)
    form = {"token": TOKEN, "kind": "digest", "window": "7d", "model": "haiku"}
    r = site.client.post("/api/jobs", headers={"Origin": BASE}, data=form, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/run?job=1"
    assert site.wait(1).status == "ok"
    assert site.runner.digest_job.calls[0][1:] == (168, "haiku")


def test_a_refused_form_shows_the_run_page_with_the_error(data_dir, clock):
    gate = threading.Event()
    site = Site(data_dir, clock, FakeDigest(gate))
    site.start()
    clock.advance(minutes=1)
    r = site.client.post("/api/jobs", headers={"Origin": BASE}, data={"token": TOKEN, "kind": "digest"})
    assert r.status_code == 409
    assert 'role="alert"' in r.text and "job 1 is running" in r.text
    gate.set()
    site.wait(1)


def test_cancel_through_the_api(data_dir, clock):
    gate = threading.Event()
    fake = FakeDigest(gate)
    site = Site(data_dir, clock, fake)
    job = site.start().json()
    assert fake.fetching.wait(WAIT_S)
    r = site.client.post(f"/api/jobs/{job['id']}/cancel", headers=GOOD)
    assert r.status_code == 202
    assert site.wait(job["id"]).status == "cancelled"
    again = site.client.post(f"/api/jobs/{job['id']}/cancel", headers=GOOD)
    assert again.status_code == 409 and "not running" in again.json()["error"]


def test_cancel_form_redirects_to_the_job(data_dir, clock):
    gate = threading.Event()
    site = Site(data_dir, clock, FakeDigest(gate))
    job = site.start().json()
    r = site.client.post(
        f"/api/jobs/{job['id']}/cancel", headers={"Origin": BASE}, data={"token": TOKEN}, follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"] == f"/run?job={job['id']}"
    assert site.wait(job["id"]).status == "cancelled"


@pytest.mark.parametrize("path", ["/api/jobs/7", "/api/jobs/7/events", "/api/jobs/0", "/api/jobs/x/events"])
def test_unknown_or_bad_job_ids_are_404(data_dir, clock, path):
    r = Site(data_dir, clock).client.get(path)
    assert r.status_code == 404 and "error" in r.json()


def test_unknown_job_on_the_run_page_is_404(data_dir, clock):
    site = Site(data_dir, clock)
    assert site.client.get("/run?job=5").status_code == 404
    assert site.client.get("/run?job=../x").status_code == 404


def test_sse_replays_the_event_file_and_ends_with_the_job_state(data_dir, clock):
    site = Site(data_dir, clock)
    job = site.start().json()
    site.wait(job["id"])
    r = site.client.get(job["events_url"])
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    messages = events_of(r.text)
    stages = [d["stage"] for _, name, d in messages if name is None and d["type"] == "stage"]
    assert stages[0] == "fetch" and stages[-1] == "save"
    ids = [int(i) for i, name, _ in messages if name is None]
    assert ids == list(range(1, len(ids) + 1))
    assert all(d["text"] and d["time"] for _, name, d in messages if name is None)
    last_id, name, state = messages[-1]
    assert (last_id, name, state["status"], state["id"]) == (None, "end", "ok", job["id"])
    # resume after the lines a page already shows, by query or by Last-Event-ID
    after = events_of(site.client.get(job["events_url"] + "?after=3").text)
    assert int(after[0][0]) == 4
    resumed = events_of(site.client.get(job["events_url"], headers={"Last-Event-ID": str(ids[-1])}).text)
    assert [name for _, name, _ in resumed] == ["end"]


def test_sse_streams_a_running_job_live(data_dir, clock):
    gate = threading.Event()
    fake = FakeDigest(gate)
    site = Site(data_dir, clock, fake)
    job = site.start().json()
    assert fake.fetching.wait(WAIT_S)
    seen = []
    with site.client.stream("GET", job["events_url"]) as r:
        for line in r.iter_lines():
            if line.startswith("data: "):
                seen.append(json.loads(line[6:]))
                if seen[-1].get("stage") == "fetch":
                    gate.set()  # the job goes on only after the page saw its first stage
            if line == "event: end":
                break
    assert seen[0]["stage"] == "fetch" and seen[-1]["type"] == "end" and seen[-1]["status"] == "ok"


def test_run_page_without_jobs(data_dir, clock):
    r = Site(data_dir, clock).client.get("/run")
    assert r.status_code == 200
    assert "No jobs yet" in r.text
    assert re.search(r'<button class="btn btn-primary" type="submit" data-run-now>', r.text)
    assert f'<input type="hidden" name="token" value="{TOKEN}">' in r.text
    for model in ("haiku", "sonnet", "opus"):
        assert f'<option value="{model}"' in r.text
    assert '<option value="sonnet" selected>' in r.text  # [text] model of the test config


def test_run_page_shows_a_finished_job_with_stages_and_log(data_dir, clock):
    site = Site(data_dir, clock)
    job = site.start().json()
    site.wait(job["id"])
    html = site.client.get("/run").text
    assert html.count('class="stage is-done"') == 6
    assert "Fetch feeds" in html and "Job finished" in html
    assert 'href="/r/2026-11-28-0900" data-open-digest>Open digest' in html
    assert 'data-status="ok"' in html and "data-cancel-form" not in html


def test_run_page_shows_a_running_job_with_cancel(data_dir, clock):
    gate = threading.Event()
    fake = FakeDigest(gate)
    site = Site(data_dir, clock, fake)
    job = site.start().json()
    assert fake.fetching.wait(WAIT_S)
    html = site.client.get("/run").text
    assert "Current job" in html and 'data-status="running"' in html
    assert 'class="stage is-current" data-stage="fetch"' in html
    assert f'action="/api/jobs/{job["id"]}/cancel"' in html
    assert re.search(r"data-run-now disabled", html)
    gate.set()
    site.wait(job["id"])


def test_a_failed_job_shows_its_error(data_dir, clock):
    site = Site(data_dir, clock, FakeDigest(answers={"shortlist": ["bad", "bad"]}))
    job = site.start().json()
    site.wait(job["id"])
    html = site.client.get(f"/run?job={job['id']}").text
    assert 'class="stage is-failed" data-stage="shortlist"' in html
    assert "Job failed" in html and f'class="pill pill-act pill-dot" data-job-pill="{job["id"]}">Failed' in html


def test_run_link_and_run_now_are_enabled(data_dir, clock):
    site = Site(data_dir, clock)
    home = site.client.get("/").text
    assert '<a href="/run">' in home
    assert '<a class="tile" href="/run" data-tile="run">' in home
    # "Run now" shows once on Home: the tile (the run page starts the job), no second form in "Recent runs"
    assert home.count(">Run now<") == 1
    assert 'action="/api/jobs"' not in home
    assert "Starting a run from the app comes with the run page" not in home


def test_run_page_has_no_inline_script(data_dir, clock):
    html = Site(data_dir, clock).client.get("/run").text
    assert re.findall(r"<script[^>]*>", html) == [f'<script src="/static/app.js?v={__version__}">']
    assert " on" + "click=" not in html and "style=" not in html


# --- stale rows and stopping the app ----------------------------------------------------------------------


def test_a_stale_cli_row_shows_failed_and_run_now_is_enabled(data_dir, clock):
    """A `news-digest run` killed without cleanup leaves its row `running`; the lock is free again."""
    site = Site(data_dir, clock)
    conn = db.connect(data_dir / db.DB_NAME)
    conn.execute(
        "INSERT INTO jobs (kind, run_id, status, trigger, started_at) "
        "VALUES ('digest', '2026-11-28-0830', 'running', 'cli', '2026-11-28T08:30:00+01:00')"
    )
    conn.close()
    html = site.client.get("/run").text
    assert 'data-status="failed"' in html and "app restarted" in html
    assert re.search(r'<button class="btn btn-primary" type="submit" data-run-now>', html)
    assert site.runner.get(1).status == "failed"


def test_a_cli_row_stays_running_while_its_process_holds_the_lock(data_dir, clock):
    site = Site(data_dir, clock)
    conn = db.connect(data_dir / db.DB_NAME)
    conn.execute("INSERT INTO jobs (kind, status, trigger, started_at) VALUES ('digest', 'running', 'cli', 'x')")
    conn.close()
    other = JobLock(data_dir / LOCK_NAME)
    assert other.acquire()
    try:
        html = site.client.get("/run").text
        assert 'data-status="running"' in html and re.search(r"data-run-now disabled", html)
    finally:
        other.release()


def test_shutdown_cancels_the_job_and_ends_open_live_logs(data_dir, clock):
    gate = threading.Event()
    fake = FakeDigest(gate)
    site = Site(data_dir, clock, fake)
    job = site.start().json()
    assert fake.fetching.wait(WAIT_S)
    ended = threading.Event()
    with site.client.stream("GET", job["events_url"]) as r:
        timer = threading.Timer(0.3, site.runner.shutdown)
        timer.start()
        for _ in r.iter_lines():
            pass  # the stream ends without waiting for the job to be final
        ended.set()
    timer.join()
    assert ended.is_set()
    assert site.wait(job["id"]).status == "cancelled"
    clock.advance(minutes=1)
    refused = site.start()
    assert refused.status_code == 503 and "stopping" in refused.json()["error"]


class _FakeServer:
    def __init__(self):
        self.should_exit = False
        self.force_exit = False

    async def serve(self):
        while not self.should_exit:
            await asyncio.sleep(0.01)


def test_a_stop_signal_runs_on_stop_before_the_servers_stop():
    calls = []
    servers = [_FakeServer(), _FakeServer()]

    def on_stop():
        calls.append([s.should_exit for s in servers])

    async def main():
        asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), signal.SIGTERM)
        await web_app._run_servers(servers, on_stop=on_stop)

    asyncio.run(main())
    assert calls == [[False, False]]
    assert all(s.should_exit for s in servers)
