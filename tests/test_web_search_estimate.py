"""The web search worst case on the run page and at /api/search/estimate (spec section 11). Local: no network."""

import dataclasses
import datetime as dt
import json

import pytest
from starlette.testclient import TestClient

from news_digest.config import SearchConfig, parse_config
from news_digest.jobs import JobRunner
from news_digest.pipeline.digest import step_input_bound
from news_digest.search import estimate as search_estimate
from news_digest.web import app as web_app
from tests.web_data import RUN, make_config, make_data_dir

BASE = "http://127.0.0.1:8790"


def client_for(cfg):
    [(_, app)] = web_app.listener_apps(cfg, "tok", runner=JobRunner(cfg))
    return TestClient(app, base_url=BASE)


def test_run_page_and_api_say_search_is_off(tmp_path):
    cfg = make_config(make_data_dir(tmp_path))
    client = client_for(cfg)
    assert "Web search is off" in client.get("/run").text
    assert client.get("/api/search/estimate").json() == {
        "backend": "off",
        "searches": 0,
        "price_per_search": None,
        "search_cost_usd": 0.0,
        "steps": [],
        "steps_cost_usd": 0,
        "cost_usd": 0.0,
        "last_run": [],
        "last_run_cost_usd": None,
        "notes": ["web search is off"],
    }


def test_run_page_shows_the_search_worst_case(tmp_path):
    cfg = make_config(make_data_dir(tmp_path))
    cfg = dataclasses.replace(cfg, search=SearchConfig(backend="exa", api_key_env="X", max_searches=6))
    client = client_for(cfg)
    page = " ".join(client.get("/run").text.split())
    assert "Web search (exa): at most $0.042 for up to 6 searches, on top of the other model steps" in page
    assert client.get("/api/search/estimate").json()["searches"] == 6


def api_config(tmp_path, *, extract_prices: bool):
    """Exa search, an anthropic_compat [text] on Fable with its prices, extract on, and an extract step on Haiku
    (with or without prices for Haiku)."""
    data_dir = make_data_dir(tmp_path)
    tasks = {"extract": {"model": "claude-haiku-5-5"}}
    if extract_prices:
        tasks["extract"]["prices"] = {"checked": dt.date(2026, 12, 8), "input": 0.10, "output": 0.50}
    data = {
        "data_dir": str(data_dir),
        "timezone": "Africa/Tunis",
        "server": {"port": 8790},
        "text": {
            "method": "anthropic_compat",
            "base_url": "https://api.anthropic.com",
            "model": "claude-fable-5-2",
            "models": ["claude-fable-5-2", "claude-haiku-5-5"],
            "api_key_env": "X",
            "max_input_tokens": 50_000,
            "max_output_tokens": 4_000,
            "prices": {"checked": dt.date(2026, 12, 8), "input": 8.0, "output": 40.0},
            "tasks": tasks,
        },
        "search": {"backend": "exa", "api_key_env": "X", "max_searches": 6},
    }
    return parse_config(data, data_dir / "config.toml")


def test_estimate_counts_the_search_plan_and_extract_steps(tmp_path):
    cfg = api_config(tmp_path, extract_prices=True)
    est = search_estimate.estimate(cfg)
    assert [s.task for s in est.steps] == ["search_plan", "extract"]  # exa: 4 news searches by default
    plan, extract = est.steps
    # the input each step can receive (under max_input_tokens 50,000) and max_output_tokens, with one retry
    profile = (cfg.data_dir / "profile.md").read_text(encoding="utf-8")
    plan_in = step_input_bound(cfg, "search_plan", profile)  # no database here: the most muted topics there can be
    assert 30_000 < plan_in < 50_000  # 500 muted topics of 120 Arabic characters
    assert step_input_bound(cfg, "search_plan", profile, ["crypto", "football"]) < 8_000  # the saved list
    extract_in = step_input_bound(cfg, "extract", "")
    assert 30_000 < extract_in < 50_000  # 17 pages of 4,000 Arabic characters
    assert plan.model == "claude-fable-5-2"
    assert plan.cost_usd == pytest.approx(2 * (plan_in * 8 + 4_000 * 40) / 1e6)
    assert extract.model == "claude-haiku-5-5"
    assert extract.cost_usd == pytest.approx(2 * (extract_in * 0.10 + 4_000 * 0.50) / 1e6)
    assert est.cost_usd == pytest.approx(6 * 0.007 + plan.cost_usd + extract.cost_usd)
    client = client_for(cfg)
    page = " ".join(client.get("/run").text.split())
    assert (
        f"at most ${est.cost_usd:.3f} for up to 6 searches and the search_plan step on claude-fable-5-2 and the "
        "extract step on claude-haiku-5-5, on top of the other model steps"
    ) in page
    data = client.get("/api/search/estimate").json()
    assert [s["task"] for s in data["steps"]] == ["search_plan", "extract"]
    assert data["cost_usd"] == pytest.approx(est.cost_usd)
    settings = " ".join(client.get("/settings/providers").text.split())
    assert 'data-search-step="extract"' in settings and "claude-haiku-5-5" in settings


def test_a_step_without_prices_for_its_model_makes_the_cost_unknown(tmp_path):
    cfg = api_config(tmp_path, extract_prices=False)  # extract on Haiku, prices only for Fable
    est = search_estimate.estimate(cfg)
    extract = est.steps[1]
    assert extract.cost_usd is None and est.cost_usd is None and est.search_cost_usd == pytest.approx(0.042)
    assert "extract step: cost unknown (the prices are for claude-fable-5-2, not claude-haiku-5-5)" in est.notes
    page = " ".join(client_for(cfg).get("/run").text.split())
    assert "cost unknown for up to 6 searches and the search_plan step on claude-fable-5-2" in page


def test_no_search_plan_step_without_news_searches(tmp_path):
    cfg = api_config(tmp_path, extract_prices=True)
    no_news = dataclasses.replace(cfg, search=dataclasses.replace(cfg.search, news_searches=0))
    assert [s.task for s in search_estimate.estimate(no_news).steps] == ["extract"]
    assert search_estimate.estimate(no_news).steps_label == "the extract step on claude-haiku-5-5"


def test_web_search_card_suggests_a_small_model_for_the_steps(tmp_path):
    page = " ".join(client_for(api_config(tmp_path, extract_prices=True)).get("/settings/providers").text.split())
    assert "a small model like claude-haiku-5-5 is enough for both" in page


def test_run_page_names_the_model_of_the_estimate_whatever_model_is_picked(tmp_path):
    """The run page can pick another model for the steps without their own; the estimate is for the config's
    model, and the line says which (review of PR #23, finding 2)."""
    cfg = api_config(tmp_path, extract_prices=True)
    page = " ".join(client_for(cfg).get("/run").text.split())
    assert '<option value="claude-haiku-5-5">' in page  # another model can be picked for the run
    assert "the search_plan step on claude-fable-5-2" in page


def test_last_run_cost_comes_first(tmp_path):
    cfg = api_config(tmp_path, extract_prices=True)
    digest_path = cfg.data_dir / "runs" / RUN / "digest.json"
    digest = json.loads(digest_path.read_text(encoding="utf-8"))
    digest["usage_by_stage"] = {
        "search_plan": {"input_tokens": 900, "output_tokens": 80, "cost_usd": 0.0002},
        "web_search": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.042, "web_searches": 6},
        "rank": {"input_tokens": 1000, "output_tokens": 200, "cost_usd": 0.5},  # not a search stage
        "extract": {"input_tokens": 30_000, "output_tokens": 2_000, "cost_usd": 0.004},
    }
    digest_path.write_text(json.dumps(digest), encoding="utf-8")
    client = client_for(cfg)
    run_page = " ".join(client.get("/run").text.split())
    last = "last run $0.046 (search_plan $0.000, web_search $0.042, extract $0.004)"
    assert f"Web search (exa): {last}; at most $" in run_page
    settings = " ".join(client.get("/settings/providers").text.split())
    assert "Last run <b>$0.046 (search_plan $0.000, web_search $0.042, extract $0.004)</b>" in settings
    data = client.get("/api/search/estimate").json()
    assert data["last_run_cost_usd"] == pytest.approx(0.0462)
    assert [r["stage"] for r in data["last_run"]] == ["search_plan", "web_search", "extract"]


def test_last_run_with_an_unknown_stage_cost():
    digest = {"usage_by_stage": {"web_search": {"cost_usd": None}, "extract": {"cost_usd": 0.004}}}
    assert search_estimate.last_run(digest) == (("web_search", None), ("extract", 0.004))
    assert search_estimate.last_run({"usage_by_stage": "broken"}) == () and search_estimate.last_run(None) == ()
    est = dataclasses.replace(search_estimate.SearchEstimate("exa", 1, 0.007, 0.007), last_run=((("x", None)),))
    assert est.last_run_cost_usd is None and est.last_run_label == "cost not fully known (x unknown)"


def test_extract_input_bound_is_capped_unless_the_page_floor_is_over_the_cap(tmp_path):
    cfg = api_config(tmp_path, extract_prices=True)
    small = dataclasses.replace(cfg, text_tasks={
        "extract": dataclasses.replace(cfg.text_for("extract"), max_input_tokens=20_000)})  # fmt: skip
    assert step_input_bound(small, "extract", "") == 20_000  # _fit_extract cuts the pages to fit
    tiny = dataclasses.replace(small, text_tasks={
        "extract": dataclasses.replace(cfg.text_for("extract"), max_input_tokens=1_000)})  # fmt: skip
    assert step_input_bound(tiny, "extract", "") > 1_000  # the cut stops at EXTRACT_MIN_CHARS a page


@pytest.mark.parametrize(
    ("method", "cost", "note"),
    [
        ("claude_cli", 2 * 1.5, None),  # max_budget_usd a call, two attempts
        ("codex_cli", None, "extract step: cost unknown (codex_cli reports no USD cost)"),
    ],
)
def test_cli_steps(tmp_path, method, cost, note):
    cfg = api_config(tmp_path, extract_prices=True)
    step = dataclasses.replace(cfg.text_for("extract"), method=method, max_budget_usd=1.5)
    cfg = dataclasses.replace(cfg, text_tasks={"extract": step})
    [extract] = [s for s in search_estimate.estimate(cfg).steps if s.task == "extract"]
    assert extract.cost_usd == cost and extract.note == note


def test_the_saved_muted_topics_set_the_search_plan_bound(tmp_path):
    cfg = api_config(tmp_path, extract_prices=True)
    worst = search_estimate.estimate(cfg).steps[0].cost_usd
    saved = search_estimate.estimate(cfg, muted_topics=["crypto"]).steps[0].cost_usd
    assert worst is not None and saved is not None and saved < worst / 2
