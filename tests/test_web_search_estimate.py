"""The web search worst case on the run page and at /api/search/estimate (spec section 11). Local: no network."""

import dataclasses

from starlette.testclient import TestClient

from news_digest.config import SearchConfig
from news_digest.jobs import JobRunner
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
        "cost_usd": 0.0,
        "notes": ["web search is off"],
    }


def test_run_page_shows_the_search_worst_case(tmp_path):
    cfg = make_config(make_data_dir(tmp_path))
    cfg = dataclasses.replace(cfg, search=SearchConfig(backend="exa", api_key_env="X", max_searches=6))
    client = client_for(cfg)
    page = " ".join(client.get("/run").text.split())
    assert "Web search (exa): up to 6 searches, at most $0.042 on top of the model steps" in page
    assert client.get("/api/search/estimate").json()["searches"] == 6
