"""The web search worst case on the run page and at /api/search/estimate (spec section 11). Local: no network."""

import dataclasses
import datetime as dt

import pytest
from starlette.testclient import TestClient

from news_digest.config import SearchConfig, parse_config
from news_digest.jobs import JobRunner
from news_digest.search import estimate as search_estimate
from news_digest.web import app as web_app
from tests.web_data import make_config, make_data_dir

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
        "notes": ["web search is off"],
    }


def test_run_page_shows_the_search_worst_case(tmp_path):
    cfg = make_config(make_data_dir(tmp_path))
    cfg = dataclasses.replace(cfg, search=SearchConfig(backend="exa", api_key_env="X", max_searches=6))
    client = client_for(cfg)
    page = " ".join(client.get("/run").text.split())
    assert "Web search (exa): up to 6 searches, at most $0.042 on top of the other model steps" in page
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
            "models": ["claude-fable-5-2"],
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
    # at the configured limits, with one retry: 2 x (50,000 in + 4,000 out)
    assert plan.model == "claude-fable-5-2" and plan.cost_usd == pytest.approx(2 * (50_000 * 8 + 4_000 * 40) / 1e6)
    assert extract.model == "claude-haiku-5-5"
    assert extract.cost_usd == pytest.approx(2 * (50_000 * 0.10 + 4_000 * 0.50) / 1e6)
    assert est.cost_usd == pytest.approx(6 * 0.007 + plan.cost_usd + extract.cost_usd)
    client = client_for(cfg)
    page = " ".join(client.get("/run").text.split())
    assert f"up to 6 searches and the search_plan and extract steps, at most ${est.cost_usd:.3f}" in page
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
    assert "up to 6 searches and the search_plan and extract steps, cost unknown" in page


def test_no_search_plan_step_without_news_searches(tmp_path):
    cfg = api_config(tmp_path, extract_prices=True)
    no_news = dataclasses.replace(cfg, search=dataclasses.replace(cfg.search, news_searches=0))
    assert [s.task for s in search_estimate.estimate(no_news).steps] == ["extract"]
    assert search_estimate.estimate(no_news).steps_label == "the extract step"


def test_web_search_card_suggests_a_small_model_for_the_steps(tmp_path):
    page = " ".join(client_for(api_config(tmp_path, extract_prices=True)).get("/settings/providers").text.split())
    assert "a small model like claude-haiku-5-5 is enough for both" in page
