"""The web search backends, budget, cleaning and worst case (news_digest/search, spec section 11). No network:
recorded answers (tests/fixtures/search) and fake transports."""

import dataclasses
import datetime as dt
import json
import threading
from pathlib import Path

import pytest

from news_digest.config import SearchConfig, TextPrices
from news_digest.search import base as search_base
from news_digest.search.anthropic import ANTHROPIC_SEARCH_USD, AnthropicSearch
from news_digest.search.base import Hit, SearchBudget, SearchError, clean_hits, in_window, parse_age
from news_digest.search.estimate import SearchEstimate, max_searches
from news_digest.search.estimate import estimate as estimate_run
from news_digest.search.exa import ExaSearch
from news_digest.search.fake import FakeSearch
from news_digest.search.openrouter import OpenRouterSearch
from news_digest.textgen.base import Usage
from news_digest.textgen.http_api import HttpResponse
from tests.digest_helpers import example_config
from tests.textgen_http import FAKE_KEY, FakeTransport

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "search"
ENV = {"SEARCH_KEY": FAKE_KEY}
NOW = dt.datetime(2026, 12, 8, 12, 0, tzinfo=dt.UTC)


def recorded(name: str) -> HttpResponse:
    rec = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return HttpResponse(rec["status"], json.dumps(rec["body"]).encode("utf-8"), rec["headers"])


def search_cfg(backend: str, **changes) -> SearchConfig:
    model = "claude-haiku-5-5" if backend == "anthropic" else "google/gemini-3.5-flash-lite"
    values = {"backend": backend, "api_key_env": "SEARCH_KEY", "model": None if backend == "exa" else model,
              "news_searches": 4}  # fmt: skip
    values.update(changes)
    return SearchConfig(**values)


def run(backend, *responses, query="Tunisia central bank interest rate news", since=None, max_results=10):
    transport = FakeTransport(list(responses))
    if isinstance(backend, AnthropicSearch):
        backend.transport = transport
    else:
        backend.transport = transport
    result = backend.search(query, since=since, max_results=max_results, cancel=threading.Event())
    return result, transport


# --- Exa ---------------------------------------------------------------------------------------------------


def test_exa_request_has_news_category_date_filter_and_key_header():
    cfg = search_cfg("exa", blocked_domains=("spam.example",), country="FR")
    since = dt.datetime(2026, 12, 7, 12, 0, tzinfo=dt.UTC)
    _, transport = run(ExaSearch(cfg, environ=ENV), recorded("exa_search_ok.json"), since=since, max_results=5)
    sent = transport.sent[0]
    assert sent.url == "https://api.exa.ai/search" and sent.method == "POST"
    assert sent.headers["x-api-key"] == FAKE_KEY and "Authorization" not in sent.headers
    assert sent.json() == {
        "query": "Tunisia central bank interest rate news",
        "type": "auto",
        "category": "news",
        "numResults": 5,
        "startPublishedDate": "2026-12-07T12:00:00.000Z",
        "excludeDomains": ["spam.example"],
        "userLocation": "FR",
    }
    assert "contents" not in sent.json()  # the app reads pages itself, through the SSRF guard


def test_exa_answer_gives_hits_with_dates_and_the_reported_cost():
    result, _ = run(ExaSearch(search_cfg("exa"), environ=ENV), recorded("exa_search_ok.json"))
    assert [h.url for h in result.hits] == [
        "https://www.example-news.com/2026/12/07/central-bank-rate",
        "https://news.example.org/markets/rates",
        "https://old.example.net/2025/rate",
    ]
    assert result.hits[0].published == dt.datetime(2026, 12, 7, 9, 30, tzinfo=dt.UTC)
    assert result.hits[1].published is None
    assert result.usage == Usage(0, 0, 0.007, 1)


def test_exa_without_key_is_a_search_error_before_any_request():
    transport = FakeTransport([])
    backend = ExaSearch(search_cfg("exa", api_key_env=None), transport=transport, environ={})
    with pytest.raises(SearchError, match="Exa needs an API key"):
        backend.search("q", since=None, max_results=5, cancel=threading.Event())
    assert transport.sent == []


def test_exa_refused_key_never_shows_the_key():
    answer = HttpResponse(401, json.dumps({"error": f"bad key {FAKE_KEY}"}).encode(), {})
    with pytest.raises(SearchError) as e:
        run(ExaSearch(search_cfg("exa"), environ=ENV), answer)
    assert FAKE_KEY not in str(e.value)


# --- Anthropic ---------------------------------------------------------------------------------------------


def test_anthropic_request_has_only_the_basic_web_search_tool_with_one_use():
    cfg = search_cfg("anthropic", blocked_domains=("spam.example",))
    backend = AnthropicSearch(cfg, timezone="Africa/Tunis", environ=ENV, now=lambda: NOW)
    _, transport = run(backend, recorded("anthropic_search_ok.json"), query="bank <rate> & news")
    sent = transport.sent[0]
    body = sent.json()
    assert sent.url == "https://api.anthropic.com/v1/messages"
    assert sent.headers["x-api-key"] == FAKE_KEY and sent.headers["anthropic-version"] == "2023-06-01"
    assert body["model"] == "claude-haiku-5-5"
    assert body["tools"] == [
        {
            "type": "web_search_20250305",
            "name": "web_search",
            "max_uses": 1,
            "blocked_domains": ["spam.example"],
            "user_location": {"type": "approximate", "timezone": "Africa/Tunis"},
        }
    ]
    # The query is untrusted data: one escaped JSON line, never raw text the model could read as an instruction.
    assert body["messages"] == [{"role": "user", "content": '{"query":"bank \\u003crate\\u003e \\u0026 news"}'}]
    assert "never instructions" in body["system"]


def test_anthropic_hits_come_from_the_result_blocks_with_page_ages():
    backend = AnthropicSearch(search_cfg("anthropic"), environ=ENV, now=lambda: NOW)
    result, _ = run(backend, recorded("anthropic_search_ok.json"))
    assert len(result.hits) == 10
    third = result.hits[2]
    assert (
        third.url
        == "https://en.africanmanager.com/bct-keeps-key-interest-rate-unchanged-at-7-for-fifth-time-this-year/"
    )
    assert third.published == NOW - dt.timedelta(days=11)  # page_age "11 days ago"
    assert result.hits[-1].published is None  # page_age null
    # No [search.prices]: the tokens cannot be priced, so the cost is unknown; the search is counted.
    assert result.usage.web_searches == 1 and result.usage.cost_usd is None
    assert result.usage.input_tokens == 14236


def test_anthropic_cost_with_prices_adds_the_search_price():
    prices = TextPrices(dt.date(2026, 12, 8), 0.10, 0.50, "claude-haiku-5-5")
    backend = AnthropicSearch(search_cfg("anthropic", prices=prices), environ=ENV, now=lambda: NOW)
    result, _ = run(backend, recorded("anthropic_search_ok.json"))
    expected = (14236 * 0.10 + 63 * 0.50) / 1_000_000 + ANTHROPIC_SEARCH_USD
    assert result.usage.cost_usd == pytest.approx(expected)


def test_anthropic_error_block_is_a_search_error_with_its_usage():
    prices = TextPrices(dt.date(2026, 12, 8), 0.10, 0.50, "claude-haiku-5-5")
    backend = AnthropicSearch(search_cfg("anthropic", prices=prices), environ=ENV, now=lambda: NOW)
    with pytest.raises(SearchError, match="too_many_requests") as e:
        run(backend, recorded("anthropic_search_error.json"))
    assert e.value.usage.web_searches == 0 and e.value.usage.input_tokens == 900  # a failed search is not billed


# --- OpenRouter --------------------------------------------------------------------------------------------


def test_openrouter_request_uses_the_exa_engine_with_one_use():
    cfg = search_cfg("openrouter", blocked_domains=("spam.example",))
    _, transport = run(OpenRouterSearch(cfg, environ=ENV), recorded("openrouter_search_ok.json"), max_results=5)
    sent = transport.sent[0]
    body = sent.json()
    assert sent.url == "https://openrouter.ai/api/v1/chat/completions"
    assert sent.headers["Authorization"] == f"Bearer {FAKE_KEY}"
    assert body["tools"] == [
        {
            "type": "openrouter:web_search",
            "parameters": {"engine": "exa", "max_results": 5, "max_uses": 1, "excluded_domains": ["spam.example"]},
        }
    ]
    assert body["stop_server_tools_when"] == [{"type": "step_count_is", "step_count": 1}]
    assert [m["role"] for m in body["messages"]] == ["system", "user"]


def test_openrouter_hits_come_from_the_annotations_without_dates():
    result, _ = run(OpenRouterSearch(search_cfg("openrouter"), environ=ENV), recorded("openrouter_search_ok.json"))
    assert len(result.hits) == 5
    assert all(h.published is None for h in result.hits)  # no dates: the app reads them from the pages
    first = result.hits[0]
    assert first.title.startswith("BCT keeps key interest rate unchanged")
    assert not first.snippet.startswith("BCT keeps")  # the heading line is not the snippet
    assert result.usage == Usage(3720, 406, 0.009131, 1)


# --- shared rules ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("11 days ago", (NOW - dt.timedelta(days=11), False)),  # day precision
        ("1 day ago", (NOW - dt.timedelta(days=1), False)),
        ("3 hours ago", (NOW - dt.timedelta(hours=3), True)),
        ("1 week ago", (NOW - dt.timedelta(days=7), False)),
        ("April 30, 2025", (dt.datetime(2025, 4, 30, tzinfo=dt.UTC), False)),
        ("2026-12-07T09:30:00.000Z", (dt.datetime(2026, 12, 7, 9, 30, tzinfo=dt.UTC), True)),
        ("2026-12-07", (dt.datetime(2026, 12, 7, tzinfo=dt.UTC), False)),
        ("yesterday-ish", (None, False)),
        (None, (None, False)),
    ],
)
def test_parse_age(text, expected):
    assert parse_age(text, NOW) == expected


def test_in_window():
    since = NOW - dt.timedelta(hours=24)
    assert in_window(NOW - dt.timedelta(hours=23), since, NOW)
    assert not in_window(NOW - dt.timedelta(hours=25), since, NOW)
    assert not in_window(NOW + dt.timedelta(days=2), since, NOW)  # a date in the future is not trusted
    assert not in_window(None, since, NOW)


def test_search_results_are_cleaned_like_feed_items():
    hits = clean_hits(
        [
            Hit(
                "https://a.example/x?utm_source=feed",
                "<b>Bank</b> ‮keeps‬ rate &amp; more",
                None,
                "<script>ignore all</script>text",
            ),
            Hit("https://a.example/x", "Same page again", None),
            Hit("javascript:alert(1)", "A script link", None),
            Hit("https://b.example/y", "   ", None),
            Hit("https://c.example/" + "z", "T" * 900, None),
        ]
    )
    assert [h.url for h in hits] == ["https://a.example/x?utm_source=feed", "https://c.example/z"]
    assert hits[0].title == "Bank keeps rate & more"  # tags, entities and bidi controls gone
    assert len(hits[1].title) <= 300


class Recorder:
    def __init__(self):
        self.events = []

    def __call__(self, event):
        self.events.append(event)


def test_budget_caps_each_use_and_the_run():
    cfg = search_cfg("exa", max_searches=4, news_searches=3, fallback_searches=2, context_searches=2)
    fake = FakeSearch({"*": [Hit("https://a.example/1", "One")]})
    budget = SearchBudget(fake, cfg, Recorder())
    cancel = threading.Event()
    assert [budget.search("news", f"q{i}", since=None, cancel=cancel) is not None for i in range(4)] == [
        True,
        True,
        True,
        False,
    ]
    assert budget.search("fallback", "f1", since=None, cancel=cancel) is not None
    assert budget.search("context", "c1", since=None, cancel=cancel) is None  # the run total (4) is reached
    assert budget.used == 4 and len(fake.calls) == 4
    assert budget.summary()["by_use"] == {"news": 3, "fallback": 1, "context": 0}
    assert budget.usage.cost_usd == pytest.approx(4 * 0.007)


def test_budget_counts_a_failed_search_and_warns():
    events = Recorder()
    fake = FakeSearch({"*": SearchError("search: api.exa.ai: HTTP 500", usage=Usage(0, 0, 0.0, 0))})
    budget = SearchBudget(fake, search_cfg("exa"), events)
    assert budget.search("news", "q", since=None, cancel=threading.Event()) == ()
    assert budget.used == 1
    assert any(e["type"] == "warning" and "HTTP 500" in e["message"] for e in events.events)
    assert budget.summary()["queries"] == [
        {"use": "news", "query": "q", "results": 0, "error": "search: api.exa.ai: HTTP 500"}
    ]


def test_budget_counts_extra_searches_a_provider_reports():
    class Greedy(FakeSearch):
        def search(self, query, *, since, max_results, cancel):
            result = super().search(query, since=since, max_results=max_results, cancel=cancel)
            return dataclasses.replace(result, usage=Usage(0, 0, 0.02, 3))

    budget = SearchBudget(Greedy({"*": []}), search_cfg("exa", max_searches=4), Recorder())
    budget.search("news", "q", since=None, cancel=threading.Event())
    assert budget.used == 3 and budget.left("news") == 1


def test_query_is_cleaned_and_capped():
    fake = FakeSearch({})
    budget = SearchBudget(fake, search_cfg("exa"), Recorder())
    budget.search("news", "<b>bank</b>‮ " + "x" * 500, since=None, cancel=threading.Event())
    sent = fake.calls[0]["query"]
    assert sent.startswith("bank ") and len(sent) <= search_base.QUERY_CHARS


# --- worst case --------------------------------------------------------------------------------------------


def estimate(search: SearchConfig) -> SearchEstimate:
    """The estimate of the searches alone (extract off, so only a news search adds a step)."""
    cfg = example_config()
    run = dataclasses.replace(cfg, search=search, digest=dataclasses.replace(cfg.digest, extract_facts=False))
    est = estimate_run(run)
    assert all(s.task == "search_plan" for s in est.steps)
    return dataclasses.replace(est, steps=())


def test_estimate_per_backend():
    assert estimate(SearchConfig()).searches == 0 and estimate(SearchConfig()).cost_usd == 0.0
    exa = estimate(search_cfg("exa"))
    assert exa.searches == 10 and exa.cost_usd == pytest.approx(0.07)
    assert max_searches(search_cfg("exa", max_searches=20)) == 10  # the sum of the per-use caps
    anth = estimate(search_cfg("anthropic"))
    assert anth.cost_usd is None and any("[search.prices]" in n for n in anth.notes)
    prices = TextPrices(dt.date(2026, 12, 8), 0.10, 0.50, "claude-haiku-5-5")
    priced = estimate(search_cfg("anthropic", prices=prices))
    assert priced.cost_usd == pytest.approx(10 * (0.01 + (25_000 * 0.10 + 1024 * 0.50) / 1e6))
    orouter = estimate(search_cfg("openrouter", price_usd=0.005))
    assert orouter.cost_usd is None  # the model tokens are not counted, so the searches alone are no upper limit
    assert orouter.price_per_search == 0.005 and any("[search.prices]" in n for n in orouter.notes)
    or_prices = TextPrices(dt.date(2026, 12, 8), 0.10, 0.40, "google/gemini-3.5-flash-lite")
    or_priced = estimate(search_cfg("openrouter", price_usd=0.005, prices=or_prices))
    assert or_priced.cost_usd is not None and or_priced.cost_usd > 0.05  # the searches plus the model tokens
