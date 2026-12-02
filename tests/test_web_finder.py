"""The source finder pages (spec sections 5, 6 and 10): proposals in Settings > Sources, Accept and Reject, the
"Find sources" confirm page, the estimate, the job start and the provider block (no network, no model)."""

import json
import threading
import tomllib

import pytest
from starlette.testclient import TestClient

from news_digest.config import load_config_file
from news_digest.finder import proposals
from news_digest.jobs import JobRunner
from news_digest.store import db
from news_digest.web import app as web_app
from news_digest.web.settings import ProviderChecks
from tests.finder_helpers import finder_config, finder_data_dir
from tests.test_web_providers import config_path, key_file, make_site, save  # noqa: F401 (fixtures)
from tests.textgen_http import FAKE_KEY, FakeTransport, recorded

BASE = "http://127.0.0.1:8790"
FORM = {"Origin": BASE}
WRITE = {"Origin": BASE, "X-ND-Token": "tok"}
WAIT_S = 10.0
EVIL = '<script>alert("x")</script>'


class FakeFinder:
    """A finder job that only records its call and adds one event."""

    def __init__(self):
        self.calls = []
        self.done = threading.Event()

    def __call__(self, cfg, conn, on_event, cancel, *, job_id):
        self.calls.append(job_id)
        on_event({"type": "stage", "stage": "context"})
        on_event({"type": "done", "job": "source_finder", "proposed": 1, "refused": 2, "skipped": 0,
                  "cost_usd": 0.03})  # fmt: skip
        self.done.set()


@pytest.fixture
def data_dir(tmp_path):
    return finder_data_dir(tmp_path / "data")


def site_for(cfg, finder=None):
    runner = JobRunner(cfg, finder_job=finder or FakeFinder())
    [(_, app)] = web_app.listener_apps(cfg, "tok", runner=runner)
    return TestClient(app, base_url=BASE), app.app.state.handlers, runner


def add_proposal(data_dir, url="https://new.example/feed.xml", **changes) -> int:
    fields = dict(url=url, feed_url=url, title="New Wire", site_name="New", area="security", section="money",
                  language="en", reason="Covers banks.", check_ok=True, check_detail="5 items in the last 14 days",
                  items=8, recent_items=5) | changes  # fmt: skip
    conn = db.connect(data_dir / db.DB_NAME)
    try:
        proposals.store(conn, proposals.NewProposal(**fields), job_id=1, now="2026-11-30T12:00:00+01:00")
        return conn.execute("SELECT id FROM source_proposals WHERE url = ?", (url,)).fetchone()[0]
    finally:
        conn.close()


def status_of(data_dir, proposal_id):
    conn = db.connect(data_dir / db.DB_NAME)
    try:
        return proposals.get(conn, proposal_id).status
    finally:
        conn.close()


# --- Settings > Sources -------------------------------------------------------------------------------------


def test_settings_lists_pending_proposals_escaped(data_dir):
    pid = add_proposal(data_dir, title=EVIL, reason=f"Great {EVIL}", feed_url="https://new.example/feed.xml?a=<b>")
    client, _, _ = site_for(finder_config(data_dir))
    html = client.get("/settings/sources").text
    assert 'href="/settings/sources/find"' in html
    assert f'data-proposal="{pid}"' in html
    assert EVIL not in html and "&lt;script&gt;" in html
    assert 'href="https://new.example' not in html  # the URL is text, never a link
    assert f'action="/settings/sources/proposals/{pid}/accept"' in html
    assert '<option value="money" selected>Money</option>' in html


def test_settings_without_proposals(data_dir):
    client, _, _ = site_for(finder_config(data_dir))
    assert "No proposals waiting" in client.get("/settings/sources").text


def test_accept_adds_the_feed_and_marks_it(data_dir):
    pid = add_proposal(data_dir)
    client, _, _ = site_for(finder_config(data_dir))
    r = client.post(f"/settings/sources/proposals/{pid}/accept", data={"token": "tok", "section": "security"},
                    headers=FORM, follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and r.headers["location"].startswith("/settings/sources?saved=accepted")
    data = json.loads((data_dir / "sources.json").read_text())
    [added] = [x for x in data["sources"] if x["name"] == "New Wire"]
    assert added == {"section": "security", "name": "New Wire", "type": "rss", "limit": 10,
                                   "url": "https://new.example/feed.xml"}  # fmt: skip
    assert status_of(data_dir, pid) == "accepted"
    assert "Feed added to sources.json" in client.get("/settings/sources?saved=accepted").text
    again = client.post(f"/settings/sources/proposals/{pid}/accept", data={"token": "tok", "section": "security"},
                        headers=FORM)  # fmt: skip
    assert again.status_code == 404


def test_accept_refused_keeps_everything(data_dir):
    pid = add_proposal(data_dir)
    client, _, _ = site_for(finder_config(data_dir))
    before = (data_dir / "sources.json").read_text()
    r = client.post(f"/settings/sources/proposals/{pid}/accept", data={"token": "tok", "section": "nowhere"},
                    headers=FORM)  # fmt: skip
    assert r.status_code == 400 and "is not in sources.json" in r.text
    assert (data_dir / "sources.json").read_text() == before
    assert status_of(data_dir, pid) == "proposed"


def test_reject_marks_it(data_dir):
    pid = add_proposal(data_dir)
    client, _, _ = site_for(finder_config(data_dir))
    before = (data_dir / "sources.json").read_text()
    r = client.post(f"/settings/sources/proposals/{pid}/reject", data={"token": "tok"}, headers=FORM,
                    follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and status_of(data_dir, pid) == "rejected"
    assert (data_dir / "sources.json").read_text() == before
    assert (
        client.post(f"/settings/sources/proposals/{pid}/reject", data={"token": "tok"}, headers=FORM).status_code == 404
    )
    assert client.post("/settings/sources/proposals/999/reject", data={"token": "tok"}, headers=FORM).status_code == 404
    assert client.post("/settings/sources/proposals/x1/reject", data={"token": "tok"}, headers=FORM).status_code == 404


@pytest.mark.parametrize(
    ("path", "data"),
    [
        ("/settings/sources/proposals/{pid}/accept", {"section": "money"}),
        ("/settings/sources/proposals/{pid}/reject", {}),
        ("/api/jobs", {"kind": "source_finder", "confirm": "1"}),
    ],
)
def test_every_new_post_needs_origin_and_token(data_dir, path, data):
    pid = add_proposal(data_dir)
    finder = FakeFinder()
    client, _, _ = site_for(finder_config(data_dir), finder)
    url = path.format(pid=pid)
    assert client.post(url, data={**data, "token": "tok"}).status_code == 403  # no Origin
    assert client.post(url, data={**data, "token": "tok"}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post(url, data=data, headers=FORM).status_code == 403  # no token
    assert client.post(url, data={**data, "token": "nope"}, headers=FORM).status_code == 403
    assert status_of(data_dir, pid) == "proposed" and finder.calls == []


# --- Find sources: confirm page, estimate, start ------------------------------------------------------------


def test_find_page_shows_the_estimate_and_the_start_form(data_dir):
    client, _, _ = site_for(finder_config(data_dir, max_budget_usd=0.5, max_candidates=7))
    html = client.get("/settings/sources/find").text
    assert "At most $1.00" in html and "At most 7 feeds" in html and "no other tool" in html
    assert "up to 4 if the provider is busy or rate limited (usually not billed)" in html
    assert "At most $1.00; up to $2.00 if the provider fails and the retries run" in html
    assert "A failed call may still be billed" in html
    assert 'name="kind" value="source_finder"' in html and 'name="confirm" value="1"' in html
    assert "data-finder-blocked" not in html


def test_find_page_blocks_without_profile(data_dir):
    (data_dir / "profile.md").unlink()
    client, _, _ = site_for(finder_config(data_dir))
    html = client.get("/settings/sources/find").text
    assert "data-finder-blocked" in html and "Write your profile" in html


def test_estimate_api(data_dir):
    cfg = finder_config(data_dir, method="openai_compat", base_url="https://openrouter.ai/api/v1", model="a/b")
    client, _, _ = site_for(cfg)
    data = client.get("/api/sources/estimate").json()
    assert data["method"] == "openai_compat" and data["calls"] == 2 and data["cost_usd"] is None
    assert data["turns_per_call"] == 6  # the default search_max_uses (5) plus the answer
    assert data["tokens"] == 2 * 6 * (100_000 + 8000)
    assert data["retry_calls"] == 4 and data["retry_tokens"] == 4 * 6 * (100_000 + 8000)
    assert data["retry_cost_usd"] is None


def test_find_page_shows_the_model_turns_of_openrouter(data_dir):
    cfg = finder_config(data_dir, method="openai_compat", base_url="https://openrouter.ai/api/v1", model="a/b")
    client, _, _ = site_for(cfg)
    html = client.get("/settings/sources/find").text
    assert "each with up to 6 model turns" in html and "reasoning tokens included" in html


def test_a_finder_job_needs_the_confirm(data_dir):
    finder = FakeFinder()
    client, _, _ = site_for(finder_config(data_dir), finder)
    r = client.post("/api/jobs", json={"kind": "source_finder"}, headers=WRITE)
    assert r.status_code == 400 and "confirm" in r.json()["error"]
    r = client.post("/api/jobs", json={"kind": "source_finder", "confirm": "yes"}, headers=WRITE)
    assert r.status_code == 400
    r = client.post("/api/jobs", data={"token": "tok", "kind": "source_finder"}, headers=FORM)
    assert r.status_code == 400
    assert finder.calls == []


def test_confirmed_form_starts_the_job_and_the_run_page_shows_it(data_dir):
    finder = FakeFinder()
    client, _, runner = site_for(finder_config(data_dir), finder)
    r = client.post("/api/jobs", data={"token": "tok", "kind": "source_finder", "confirm": "1"}, headers=FORM,
                    follow_redirects=False)  # fmt: skip
    assert r.status_code == 303
    job_id = int(r.headers["location"].split("=")[1])
    assert finder.done.wait(WAIT_S) and runner.wait(job_id, WAIT_S)
    job = runner.get(job_id)
    assert (job.kind, job.status, job.run_id) == ("source_finder", "ok", None)
    assert (data_dir / "finder" / str(job_id) / "events.jsonl").is_file()
    html = client.get(f"/run?job={job_id}").text
    assert "Find sources" in html and "data-open-proposals" in html
    assert "Sources checked: 1 proposed, 2 refused by the check, $0.03" in html
    assert "Profile, areas and sources" in html


def test_json_start_with_confirm(data_dir):
    finder = FakeFinder()
    client, _, runner = site_for(finder_config(data_dir), finder)
    r = client.post("/api/jobs", json={"kind": "source_finder", "confirm": True}, headers=WRITE)
    assert r.status_code == 201 and r.json()["kind"] == "source_finder"
    assert runner.wait(r.json()["id"], WAIT_S) and finder.calls == [r.json()["id"]]


def test_the_scheduler_trigger_cannot_start_it(data_dir):
    _, _, runner = site_for(finder_config(data_dir))
    from news_digest.jobs import JobError

    for trigger in ("schedule", "cli"):
        with pytest.raises(JobError, match="by hand"):
            runner.start("source_finder", trigger)


# --- the provider block -------------------------------------------------------------------------------------


def test_test_button_checks_the_finder_provider(data_dir):
    cfg = finder_config(data_dir, method="openai_compat", base_url="https://openrouter.ai/api/v1", model="a/b",
                        api_key_env="TEST_API_KEY")  # fmt: skip
    client, handlers, _ = site_for(cfg)
    transport = FakeTransport([recorded("openrouter_key.json")])
    handlers.checks = ProviderChecks(cfg, text_transport=transport, environ={"TEST_API_KEY": FAKE_KEY})
    r = client.post("/api/providers/test", json={"kind": "source_finder"}, headers=WRITE)
    assert r.status_code == 200 and r.json()["ok"] is True
    assert transport.sent[0].url == "https://openrouter.ai/api/v1/key"  # the free check, no model, no search
    assert 'data-provider-test="source_finder"' in client.get("/settings/providers").text


def test_provider_form_saves_the_finder_table(config_path):  # noqa: F811
    client, handlers = make_site(config_path)
    html = client.get("/settings/providers").text
    assert 'name="source_finder.model"' in html and 'name="source_finder.prices.input"' in html
    r = save(client, source_finder__model="opus", source_finder__max_candidates="6")
    assert r.status_code == 303, r.text
    data = tomllib.loads(config_path.read_text())
    assert data["source_finder"] == {"model": "opus", "max_candidates": 6}
    assert handlers.cfg.source_finder.text.model == "opus" and handlers.cfg.source_finder.max_candidates == 6
    assert load_config_file(config_path).source_finder.max_candidates == 6
    # the finder offers only providers with a web search tool it knows: no other OpenAI-compatible server
    r = save(client, service__source_finder="openai_compat", source_finder__base_url="https://api.openai.com/v1")
    assert r.status_code == 400 and "Finding sources: choose a provider" in r.text
    r = save(client, service__source_finder="openrouter")
    assert r.status_code == 400 and "Finding sources: Model: choose a model of OpenRouter" in r.text
