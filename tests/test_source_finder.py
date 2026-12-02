"""The source finder (spec section 10): config, task, feed checks, proposals, Accept and the job (no network,
no model: FakeText and a local feed server)."""

import json
import threading
from pathlib import Path

import pytest

from news_digest.config import ConfigError, FetchConfig, parse_config
from news_digest.finder import proposals
from news_digest.finder.candidates import check_candidates, url_key
from news_digest.finder.check import FeedChecker, is_paywall_only
from news_digest.finder.estimate import estimate, overruns, search_price_of
from news_digest.finder.job import NO_SEARCH_WARNING, FinderError, SearchCapReached, _done, job_dir, run_finder
from news_digest.finder.sources_edit import AcceptError, add_feed, dump_sources, unique_name
from news_digest.jobs import event_text
from news_digest.pipeline.fetch import parse_sources
from news_digest.store import db
from news_digest.textgen import base as textgen_base
from news_digest.textgen.base import Cancelled, ProviderError, TextGenError, Usage, WebSearch, generate, get_task
from news_digest.textgen.fake import FakeText
from tests.finder_helpers import (
    NOW,
    XML,
    atom,
    candidate,
    feed_url,
    finder_config,
    finder_data_dir,
    guard_for,
    rss,
)
from tests.local_http import routes_handler, serve

# --- config ------------------------------------------------------------------------------------------------


def test_config_defaults_and_keys(tmp_path):
    cfg = finder_config(tmp_path)
    f = cfg.source_finder
    assert (f.text.method, f.text.model, f.max_candidates, f.min_recent_items) == ("claude_cli", "sonnet", 10, 3)
    cfg = finder_config(
        tmp_path,
        method="anthropic_compat",
        base_url="https://api.anthropic.com",
        model="claude-sonnet-5-5",
        api_key_file="/tmp/k",
        max_candidates=5,
        search_max_uses=3,
        search_price_usd=0.01,
        prices={"checked": "2026-11-30", "input": 3.0, "output": 15.0},
    )
    f = cfg.source_finder
    assert f.text.method == "anthropic_compat" and f.text.prices.model == "claude-sonnet-5-5"
    assert (f.max_candidates, f.search_max_uses, f.search_price_usd) == (5, 3, 0.01)


@pytest.mark.parametrize(
    ("table", "key"),
    [
        ({"models": ["a"]}, "source_finder.models"),
        ({"method": "codex_cli"}, "source_finder.method"),
        ({"method": "openai_compat", "base_url": "https://api.openai.com/v1"}, "source_finder.base_url"),
        ({"method": "openai_compat"}, "source_finder.base_url"),
        ({"max_candidates": 50}, "source_finder.max_candidates"),
        ({"min_recent_items": 0}, "source_finder.min_recent_items"),
        ({"bogus": 1}, "source_finder.bogus"),
        ({"api_key": "x"}, "source_finder.api_key"),
    ],
)
def test_config_errors_name_the_key(tmp_path, table, key):
    with pytest.raises(ConfigError) as e:
        parse_config({"source_finder": table}, tmp_path / "config.toml")
    assert any(f"{key}:" in m for m in e.value.errors)


def test_anthropic_structured_output_is_none(tmp_path):
    base = {"method": "anthropic_compat", "base_url": "https://api.anthropic.com", "model": "m"}
    assert finder_config(tmp_path, **base).source_finder.text.structured == "none"
    with pytest.raises(ConfigError, match=r"source_finder\.structured: must be \"none\" for anthropic_compat"):
        finder_config(tmp_path, **base, structured="json_schema")
    assert finder_config(tmp_path).source_finder.text.structured == "json_schema"  # claude_cli keeps its schema


def test_openrouter_is_accepted(tmp_path):
    cfg = finder_config(tmp_path, method="openai_compat", base_url="https://openrouter.ai/api/v1", model="a/b")
    assert cfg.source_finder.text.base_url == "https://openrouter.ai/api/v1"


# --- task ---------------------------------------------------------------------------------------------------


def task_inputs(cfg, **changes):
    inputs = {
        "profile": "I live in Sampleton.",
        "areas": list(cfg.digest.areas),
        "language": "en",
        "sections": {"security": "Security", "money": "Money"},
        "known_urls": ["https://security.example.com/feed.xml"],
        "max_candidates": 3,
    }
    return inputs | changes


def test_validator_accepts_a_good_answer(tmp_path):
    cfg = finder_config(tmp_path)
    data = {"candidates": [candidate("https://news.example/feed.xml")]}
    assert check_candidates(data, task_inputs(cfg)) == []


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"url": "ftp://news.example/feed"}, "http or https"),
        ({"url": "https://user:pw@news.example/feed"}, "user name"),
        ({"url": "https://news.example/" + "a" * 600}, "longer than"),
        ({"area": "sports"}, ".area"),
        ({"section": "nowhere"}, ".section"),
        ({"language": "English"}, ".language"),
        ({"site_name": ""}, ".site_name"),
        ({"site_name": "www.example.com"}, ".site_name"),
        ({"reason": "See https://evil.example/x"}, ".reason"),
        ({"reason": "x" * 201}, ".reason"),
    ],
)
def test_validator_errors(tmp_path, change, error):
    cfg = finder_config(tmp_path)
    data = {"candidates": [candidate("https://news.example/feed.xml") | change]}
    assert any(error in e for e in check_candidates(data, task_inputs(cfg)))


def test_validator_limits_count_and_repeats(tmp_path):
    cfg = finder_config(tmp_path)
    one = candidate("https://news.example/feed.xml")
    two = candidate("https://NEWS.example/feed.xml/?utm_source=x")
    errors = check_candidates({"candidates": [one, two, one, one]}, task_inputs(cfg))
    assert any("most allowed is 3" in e for e in errors)
    assert any("repeats" in e for e in errors)


def test_prompt_and_input_escape_known_urls(tmp_path):
    cfg = finder_config(tmp_path)
    task = get_task("source_finder")
    inputs = task_inputs(cfg, known_urls=["https://x.example/feed?a=<b>&c"])
    system, user = task.system(inputs), task.user(inputs)
    assert "web search" in system and "`security`: Security" in system and "At most 3" in system
    assert "<b>" not in user and "\\u003cb\\u003e" in user and "\\u0026c" in user
    assert "<reader_profile>" in user and "<known_feeds>" in user


def test_only_the_finder_task_may_get_web_search(tmp_path):
    cfg = finder_config(tmp_path)
    fake = FakeText({"shortlist": [{"for_you": []}]})
    with pytest.raises(ValueError, match="may not use web search"):
        generate("shortlist", {}, cfg.text, lambda e: None, threading.Event(), adapter=fake,
                 web_search=WebSearch(1, 1))  # fmt: skip
    assert fake.requests == []


def test_generate_passes_web_search_to_the_adapter(tmp_path):
    cfg = finder_config(tmp_path)
    fake = FakeText({"source_finder": [{"candidates": []}]})
    search = WebSearch(2, 3)
    generate("source_finder", task_inputs(cfg), cfg.source_finder.text, lambda e: None, threading.Event(),
             adapter=fake, web_search=search)  # fmt: skip
    assert fake.requests[0].web_search == search


# --- feed check ---------------------------------------------------------------------------------------------


def checker(server, **kw):
    private = kw.pop("private", None)
    return FeedChecker(FetchConfig(), min_recent_items=kw.pop("min_recent_items", 3), now=NOW,
                       cancel=threading.Event(), guard=guard_for(server, private), **kw)  # fmt: skip


ROUTES = {
    "/good.xml": (200, XML, rss(5, 3, title="Good &amp; Co")),
    "/atom.xml": (200, {"Content-Type": "application/atom+xml"}, atom(4)),
    "/stale.xml": (200, XML, rss(1, 10)),
    "/page.html": (200, {"Content-Type": "text/html"}, b"<html><body><p>Hello</p></body></html>"),
    "/rdf.xml": (200, XML, b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"></rdf:RDF>'),
    "/paywall.xml": (200, XML, rss(5, desc="", prefix="[$] ")),
    "/short.xml": (200, XML, rss(5, desc="")),
    "/moved": (301, {"Location": "/good.xml"}, b""),
    "/to-private": (302, {"Location": "http://intranet.example/feed.xml"}, b""),
    "/gone.xml": (404, {"Content-Type": "text/html"}, b"no"),
}


@pytest.fixture
def server():
    with serve(routes_handler(ROUTES)) as s:
        yield s


def test_a_good_feed_passes(server):
    result = checker(server).check(feed_url(server, "/good.xml"), set())
    assert result.ok and result.title == "Good & Co" and (result.items, result.recent_items) == (8, 5)
    assert "5 items in the last 14 days" in result.detail
    assert checker(server).check(feed_url(server, "/atom.xml"), set()).ok


@pytest.mark.parametrize(
    ("path", "detail"),
    [
        ("/stale.xml", "only 1 items in the last 14 days"),
        ("/page.html", "not an RSS or Atom feed (a web page (text/html))"),
        ("/rdf.xml", "RSS 1.0"),
        ("/paywall.xml", "paywall only"),
        ("/gone.xml", "HTTP 404"),
        ("/to-private", "resolves to a non-public address (10.1.2.3)"),
    ],
)
def test_refused_feeds(server, path, detail):
    result = checker(server, private={"intranet.example": ["10.1.2.3"]}).check(feed_url(server, path), set())
    assert not result.ok and detail in result.detail


def test_a_private_address_is_never_fetched(server):
    result = checker(server, private={"intranet.example": ["192.168.1.9"]}).check(
        "http://intranet.example/feed.xml", set()
    )
    assert not result.ok and "non-public address" in result.detail
    for url in ("http://127.0.0.1:1/feed", "file:///etc/passwd", "http://[::1]/feed", "http://100.100.1.1/f"):
        assert not checker(server).check(url, set()).ok
    assert server.seen == []


def test_headlines_without_paywall_markers_pass(server):
    assert checker(server).check(feed_url(server, "/short.xml"), set()).ok


def test_paywall_rule():
    readable = {"title": "[$] News", "desc": "x" * 80}
    marked = {"title": "[$] News", "desc": ""}
    plain = {"title": "News", "desc": ""}
    phrase = {"title": "News", "desc": "Subscribers only"}
    assert not is_paywall_only([readable, marked])
    assert is_paywall_only([marked, plain])
    assert is_paywall_only([phrase])
    assert not is_paywall_only([plain])


def test_redirect_to_a_current_source_is_a_duplicate(server):
    good = url_key(feed_url(server, "/good.xml"))
    result = checker(server).check(feed_url(server, "/moved"), {good})
    assert not result.ok and "already in sources.json" in result.detail


def test_min_recent_items_is_configurable(server):
    assert checker(server, min_recent_items=1).check(feed_url(server, "/stale.xml"), set()).ok


# --- the job ------------------------------------------------------------------------------------------------


@pytest.fixture
def data_dir(tmp_path):
    return finder_data_dir(tmp_path / "data")


def run_job(cfg, server, answers, job_id=1, cancel=None, private=None):
    events: list[dict] = []
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    fake = FakeText({"source_finder": answers})
    try:
        run_finder(cfg, conn, events.append, cancel or threading.Event(), job_id=job_id, adapter=fake,
                   guard=guard_for(server, private), now=lambda: NOW)  # fmt: skip
        rows = {r["url"]: dict(r) for r in conn.execute("SELECT * FROM source_proposals")}
    finally:
        conn.close()
    return events, rows, fake


def test_job_checks_candidates_and_stores_proposals(data_dir, server):
    cfg = finder_config(data_dir)
    good, stale = feed_url(server, "/good.xml"), feed_url(server, "/stale.xml")
    answer = {"candidates": [candidate(good, "Good"), candidate(stale, "Stale"),
                             candidate("https://security.example.com/feed.xml", "Known"),
                             candidate("http://intranet.example/feed.xml", "Inside")]}  # fmt: skip
    events, rows, fake = run_job(cfg, server, [answer], private={"intranet.example": ["10.0.0.7"]})
    assert rows[url_key(good)]["status"] == "proposed" and rows[url_key(good)]["title"] == "Good & Co"
    assert rows[url_key(stale)]["status"] == "failed" and "only 1 items" in rows[url_key(stale)]["check_detail"]
    assert rows[url_key("http://intranet.example/feed.xml")]["status"] == "failed"
    assert url_key("https://security.example.com/feed.xml") not in rows  # a current source is skipped
    done = events[-1]
    assert done["type"] == "done" and (done["proposed"], done["refused"], done["skipped"]) == (1, 2, 1)
    stages = [e["stage"] for e in events if e["type"] == "stage" and e["stage"] != "validate"]
    assert stages == ["context", "search", "check", "save"]
    request = fake.requests[0]
    assert request.web_search == WebSearch(5, 5)
    assert "https://security.example.com/feed.xml" in request.user  # known feeds are sent, so not proposed
    assert (job_dir(cfg.data_dir, 1) / "inputs" / "source_finder.json").is_file()
    assert (job_dir(cfg.data_dir, 1) / "outputs" / "source_finder-1.txt").is_file()


def test_rejected_and_pending_urls_are_not_checked_again(data_dir, server):
    cfg = finder_config(data_dir)
    good, atom_url = feed_url(server, "/good.xml"), feed_url(server, "/atom.xml")
    run_job(cfg, server, [{"candidates": [candidate(good), candidate(atom_url, "Atom")]}])
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    try:
        rejected = next(p for p in proposals.pending(conn) if p.url == url_key(good))
        assert proposals.decide(conn, rejected.id, "rejected", "2026-11-30T13:00:00+01:00")
    finally:
        conn.close()
    seen_before = len(server.seen)
    events, rows, fake = run_job(cfg, server, [{"candidates": [candidate(good), candidate(atom_url, "Atom")]}], 2)
    assert len(server.seen) == seen_before  # neither was fetched again
    assert rows[url_key(good)]["status"] == "rejected" and rows[url_key(atom_url)]["status"] == "proposed"
    assert events[-1]["skipped"] == 2
    assert good in fake.requests[0].user or url_key(good) in fake.requests[0].user


def test_a_failed_url_is_checked_again_later(data_dir, server):
    cfg = finder_config(data_dir)
    stale = feed_url(server, "/stale.xml")
    run_job(cfg, server, [{"candidates": [candidate(stale)]}])
    cfg = finder_config(data_dir, min_recent_items=1)
    _, rows, fake = run_job(cfg, server, [{"candidates": [candidate(stale)]}], 2)
    assert rows[url_key(stale)]["status"] == "proposed" and rows[url_key(stale)]["job_id"] == 2
    assert url_key(stale) not in fake.requests[0].user  # a failed URL is not listed as known


def test_two_urls_of_one_feed_give_one_proposal(data_dir, server):
    cfg = finder_config(data_dir)
    both = [candidate(feed_url(server, "/good.xml")), candidate(feed_url(server, "/moved"), "Moved")]
    _, rows, _ = run_job(cfg, server, [{"candidates": both}])
    assert [r["status"] for r in rows.values()].count("proposed") == 1
    assert "already proposed" in rows[url_key(feed_url(server, "/moved"))]["check_detail"]


def test_job_needs_a_profile_and_valid_sources(data_dir, server):
    cfg = finder_config(data_dir)
    (data_dir / "profile.md").write_text("  \n")
    with pytest.raises(FinderError, match="profile"):
        run_job(cfg, server, [])
    (data_dir / "profile.md").write_text("I live here.\n")
    (data_dir / "sources.json").write_text("{}")
    with pytest.raises(FinderError, match=r"sources\.json"):
        run_job(cfg, server, [])


def test_cancel_stops_before_the_next_candidate(data_dir, server):
    cfg = finder_config(data_dir)
    cancel = threading.Event()

    def answer(request):
        cancel.set()  # the cancel comes while the model answers
        return {"candidates": [candidate(feed_url(server, "/good.xml"))]}

    from news_digest.textgen.base import Cancelled

    with pytest.raises(Cancelled):
        run_job(cfg, server, [answer], cancel=cancel)
    assert server.seen == []


# --- accept, reject and sources.json ------------------------------------------------------------------------


def test_a_candidate_that_leads_to_a_rejected_feed_is_skipped(data_dir, server):
    cfg = finder_config(data_dir)
    good = feed_url(server, "/good.xml")
    run_job(cfg, server, [{"candidates": [candidate(good)]}])
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    try:
        [p] = proposals.pending(conn)
        assert proposals.decide(conn, p.id, "rejected", "2026-11-30T13:00:00+01:00")
    finally:
        conn.close()
    moved = feed_url(server, "/moved")
    events, rows, fake = run_job(cfg, server, [{"candidates": [candidate(moved, "Moved")]}], 2)
    assert url_key(moved) not in rows  # skipped, not stored
    assert rows[url_key(good)]["status"] == "rejected"
    assert events[-1]["skipped"] == 1 and events[-1]["proposed"] == 0
    assert any("feed rejected before" in e.get("detail", "") for e in events)
    assert good in fake.requests[0].user  # the rejected feed URL is sent as known


def test_add_feed_goes_after_the_last_source_of_its_section(data_dir):
    path = data_dir / "sources.json"
    add_feed(path, url="https://new.example/feed.xml", name="New Sec", section="security")
    sources = json.loads(path.read_text())["sources"]
    i = next(n for n, s in enumerate(sources) if s["name"] == "New Sec")
    assert sources[i - 1]["section"] == "security"
    assert all(s["section"] != "security" for s in sources[i + 1 :])
    assert [s["section"] for s in sources].index("security") < i


def test_add_feed_writes_valid_sources(data_dir):
    path = data_dir / "sources.json"
    before = json.loads(path.read_text())
    name = add_feed(path, url="https://new.example/feed.xml", name="Example Security Wire", section="money")
    data = json.loads(path.read_text())
    assert name == "Example Security Wire (2)"
    [added] = [x for x in data["sources"] if x not in before["sources"]]
    assert [x for x in data["sources"] if x != added] == before["sources"] and data["sections"] == before["sections"]
    assert added == {"section": "money", "name": name, "type": "rss", "limit": 10,
                                   "url": "https://new.example/feed.xml"}  # fmt: skip
    parse_sources(data)
    assert path.read_text().count("\n    {") == len(data["sources"])  # one source per line


@pytest.mark.parametrize(
    ("setup", "kwargs", "error"),
    [
        (None, {"section": "nowhere"}, "section"),
        (None, {"url": "https://security.example.com/feed.xml/"}, "already has this feed"),
        ("{", {}, "cannot be read"),
        ('{"sections": {}, "sources": [{"x": 1}]}', {}, "has problems"),
    ],
)
def test_add_feed_refusals_write_nothing(data_dir, setup, kwargs, error):
    path = data_dir / "sources.json"
    if setup is not None:
        path.write_text(setup)
    before = path.read_text()
    args = {"url": "https://new.example/feed.xml", "name": "New", "section": "money"} | kwargs
    with pytest.raises(AcceptError, match=error):
        add_feed(path, **args)
    assert path.read_text() == before


def test_unique_name_and_dump():
    assert unique_name("  A   B ", {"a b", "a b (2)"}) == "A B (3)"
    assert unique_name("", set()) == "New feed"
    text = dump_sources({"_comment": "x", "sections": {"a": "A"}, "sources": []})
    assert json.loads(text) == {"_comment": "x", "sections": {"a": "A"}, "sources": []}


def test_decide_only_pending(tmp_path):
    conn = db.connect(tmp_path / db.DB_NAME)
    try:
        new = proposals.NewProposal("https://a.example/f", "https://a.example/f", "A", "A", "money", "money", "en",
                                    "r", True, "ok", 5, 3)  # fmt: skip
        assert proposals.store(conn, new, job_id=1, now="t") == "proposed"
        [p] = proposals.pending(conn)
        assert proposals.decide(conn, p.id, "accepted", "t2")
        assert not proposals.decide(conn, p.id, "rejected", "t3")
        assert proposals.store(conn, new, job_id=2, now="t") == "accepted"  # never replaced
        with pytest.raises(ValueError):
            proposals.decide(conn, p.id, "proposed", "t")
    finally:
        conn.close()


# --- estimate -----------------------------------------------------------------------------------------------


def test_estimate_claude_cli_is_the_budget_cap(tmp_path):
    est = estimate(finder_config(tmp_path, max_budget_usd=0.5).source_finder)
    assert (est.calls, est.tokens, est.cost_usd) == (2, None, 1.0)
    assert (est.retry_calls, est.retry_tokens, est.retry_cost_usd) == (4, None, 2.0)


def test_estimate_api_with_prices_and_searches(tmp_path):
    cfg = finder_config(
        tmp_path,
        method="anthropic_compat",
        base_url="https://api.anthropic.com",
        model="m",
        max_input_tokens=10_000,
        max_output_tokens=2_000,
        search_max_uses=5,
        search_price_usd=0.01,
        prices={"checked": "2026-11-30", "input": 3.0, "output": 15.0},
    )
    est = estimate(cfg.source_finder)
    assert est.tokens == 24_000 and est.searches == 10
    assert est.cost_usd == pytest.approx((20_000 * 3 + 4_000 * 15) / 1e6 + 0.1)
    # with the provider retries: 4 calls, every number doubles
    assert (est.retry_calls, est.retry_tokens, est.retry_searches) == (4, 48_000, 20)
    assert est.retry_cost_usd == pytest.approx(2 * est.cost_usd)


def test_estimate_openrouter_counts_every_turn_of_the_tool_loop(tmp_path):
    """The live job of 2026-11-30 (Gemini on OpenRouter): 1 call, 2722 input and 6115 output tokens, 37 searches,
    0.543 USD, against a page that said 6 searches and 0.17 USD. With the Exa engine max_uses is enforced, and each
    of the up to max_uses + 1 turns of a call counts its own token limits."""
    cfg = finder_config(
        tmp_path,
        method="openai_compat",
        base_url="https://openrouter.ai/api/v1",
        model="google/gemini-3.8-flash",
        max_input_tokens=30_000,
        max_output_tokens=4_000,
        search_max_uses=3,
        search_price_usd=0.007,
        prices={"checked": "2026-11-30", "input": 0.825, "output": 4.125},
    )
    est = estimate(cfg.source_finder)
    assert (est.calls, est.turns_per_call, est.searches) == (2, 4, 6)
    assert est.tokens == 2 * 4 * (30_000 + 4_000)
    assert est.cost_usd == pytest.approx((240_000 * 0.825 + 32_000 * 4.125) / 1e6 + 6 * 0.007)
    assert any("4 model turns" in n and "reasoning" in n for n in est.notes)
    assert est.as_dict()["turns_per_call"] == 4


def test_estimate_other_api_methods_have_one_turn_per_call(tmp_path):
    cfg = finder_config(tmp_path, method="anthropic_compat", base_url="https://api.anthropic.com", model="m")
    assert estimate(cfg.source_finder).turns_per_call == 1


def job3_config(tmp_path, **changes):
    """The config of live job 3 (2026-11-30), with the Exa engine."""
    finder = dict(
        method="openai_compat",
        base_url="https://openrouter.ai/api/v1",
        model="google/gemini-3.8-flash",
        max_input_tokens=30_000,
        max_output_tokens=4_000,
        search_max_uses=3,
        search_max_results=5,
        prices={"checked": "2026-11-30", "input": 0.825, "output": 4.125},
    )
    return finder_config(tmp_path, **(finder | changes)).source_finder


@pytest.mark.parametrize(("results", "price"), [(5, 0.007), (10, 0.007), (11, 0.008), (25, 0.022)])
def test_openrouter_search_price_is_exa_when_not_set(tmp_path, results, price):
    finder = job3_config(tmp_path, search_max_results=results)
    assert search_price_of(finder) == pytest.approx(price)
    est = estimate(finder)
    assert est.cost_usd == pytest.approx((240_000 * 0.825 + 32_000 * 4.125) / 1e6 + 6 * price)
    assert not any("search_price_usd" in n for n in est.notes)


def test_a_set_search_price_wins_and_other_methods_have_no_default(tmp_path):
    assert search_price_of(job3_config(tmp_path, search_price_usd=0.02)) == 0.02
    anthropic = finder_config(tmp_path, method="anthropic_compat", base_url="https://api.anthropic.com", model="m")
    assert search_price_of(anthropic.source_finder) is None


def test_usage_beyond_the_worst_case_gives_a_warning(tmp_path):
    """Job 3 really used 37 searches, 6115 output tokens and 0.543 USD."""
    finder = job3_config(tmp_path)
    events: list[dict] = []
    _done(events.append, finder, Usage(2722, 6115, 0.54297275, 37), {"proposed": 6, "refused": 2, "skipped": 0})
    warning, done = events
    assert warning["type"] == "warning" and "past the worst case" in warning["message"]
    # the overrun check uses the bound with the provider retries (4 calls): 12 searches, 0.744 USD
    assert "37 web searches, more than the cap of 12" in warning["message"]
    # 6115 output tokens are under 4 x 4 x 4000, and 0.543 USD under the bound of 0.744 USD
    assert done["type"] == "done" and len(done["warnings"]) == 1
    over = overruns(estimate(finder), Usage(10, 70_000, 0.9, 0), 0.9, finder.text.max_output_tokens)
    assert over == [
        "70000 output tokens, more than the limit of 64000",
        "cost 0.9000 USD, more than the worst case of 0.7440 USD",
    ]


def test_usage_within_the_worst_case_gives_no_warning(tmp_path):
    events: list[dict] = []
    _done(events.append, job3_config(tmp_path), Usage(14_200, 3_100, 0.0458, 3), {"proposed": 1})
    assert [e["type"] for e in events] == ["done"] and "warnings" not in events[0]


def test_estimate_without_prices_is_unknown(tmp_path):
    cfg = finder_config(tmp_path, method="openai_compat", base_url="https://openrouter.ai/api/v1", model="a/b")
    est = estimate(cfg.source_finder)
    assert est.cost_usd is None
    assert any("no [source_finder.prices]" in n for n in est.notes)
    assert any("OpenRouter" in n for n in est.notes)


def test_events_and_folder_never_hold_a_key(data_dir, server, monkeypatch):
    cfg = finder_config(data_dir)
    events, _, _ = run_job(cfg, server, [{"candidates": []}])
    text = json.dumps(events) + "".join(p.read_text() for p in Path(job_dir(cfg.data_dir, 1)).rglob("*.*"))
    assert "api_key" not in text


def test_migration_keeps_jobs_and_allows_the_new_kind(tmp_path):
    import sqlite3

    path = tmp_path / db.DB_NAME
    migrations = db.load_migrations()
    conn = db.connect(path, migrations[:2])
    conn.execute(
        "INSERT INTO jobs (kind, run_id, status, trigger, started_at) VALUES ('digest', 'r1', 'ok', 'manual', 't')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO jobs (kind, status, trigger) VALUES ('source_finder', 'ok', 'manual')")
    conn.close()
    conn = db.connect(path)
    try:
        assert [tuple(r) for r in conn.execute("SELECT id, kind, run_id FROM jobs")] == [(1, "digest", "r1")]
        conn.execute("INSERT INTO jobs (kind, status, trigger) VALUES ('source_finder', 'ok', 'manual')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO jobs (kind, status, trigger) VALUES ('other', 'ok', 'manual')")
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert {"jobs_status", "jobs_trigger_started", "source_proposals_status"} <= indexes
    finally:
        conn.close()


# --- web search cap, cost of a failed job, runs with no search ---------------------------------------------------


OPENROUTER_FINDER = {"method": "openai_compat", "base_url": "https://openrouter.ai/api/v1", "model": "a/b",
                     "search_max_uses": 3}  # fmt: skip


def run_failing_job(cfg, server, fake):
    events: list[dict] = []
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    try:
        with pytest.raises(TextGenError) as info:
            run_finder(cfg, conn, events.append, threading.Event(), job_id=1, adapter=fake,
                       guard=guard_for(server), now=lambda: NOW)  # fmt: skip
    finally:
        conn.close()
    return events, info.value


def test_no_further_call_once_the_reported_searches_reach_the_cap(data_dir, server):
    """claude_cli has no per call search cap the app knows of: every reported search counts. A call that reaches
    the job's cap ends the job before the retry, with what the call spent in the log."""
    cfg = finder_config(data_dir)
    cap = estimate(cfg.source_finder).searches
    fake = FakeText({"source_finder": ["not json", {"candidates": []}]}, usage=Usage(42_221, 1_833, 0.021, cap + 1))
    events, error = run_failing_job(cfg, server, fake)
    assert isinstance(error, SearchCapReached) and len(fake.requests) == 1
    assert f"made {cap + 1} web searches, the cap of the job is {cap}" in str(error)
    warnings = [e["message"] for e in events if e["type"] == "warning"]
    assert any("model call 1: the provider reports" in w and "OpenRouter" not in w for w in warnings)
    spent = next(e for e in events if e["type"] == "spent")
    assert (spent["input_tokens"], spent["web_searches"], spent["cost_usd"]) == (42_221, cap + 1, 0.021)


def test_job_15_an_inflated_openrouter_count_gives_one_warning_and_no_overrun(data_dir, server):
    """Job 15 (2026-12-02): OpenRouter reported 13 searches in one call with max_uses 3 and billed 3. The call
    counts 3 searches: one per call warning, no overrun warning, and the done line gives both numbers."""
    cfg = finder_config(data_dir, **OPENROUTER_FINDER)
    fake = FakeText({"source_finder": [{"candidates": []}]}, usage=Usage(42_221, 1_833, 0.021, 13))
    events, _, _ = run_job_with(cfg, server, fake)
    warnings = [e["message"] for e in events if e["type"] == "warning"]
    assert len(warnings) == 1
    assert "model call 1: the provider reports 13 web searches, more than search_max_uses (3)" in warnings[0]
    assert "OpenRouter runs at most 3 per call" in warnings[0] and "app counts 3" in warnings[0]
    done = events[-1]
    assert (done["web_searches"], done["searches_counted"]) == (13, 3) and "warnings" not in done
    assert "13 web searches reported (3 run)" in event_text(done)


def test_job_15_an_inflated_openrouter_count_still_allows_the_retry(data_dir, server):
    cfg = finder_config(data_dir, **OPENROUTER_FINDER)
    fake = FakeText({"source_finder": ["not json", {"candidates": []}]}, usage=Usage(42_221, 1_833, 0.021, 13))
    events, _, fake = run_job_with(cfg, server, fake)
    assert len(fake.requests) == 2
    assert (events[-1]["web_searches"], events[-1]["searches_counted"]) == (26, 6)
    assert not any("more than the cap" in e.get("message", "") for e in events)


def test_openrouter_calls_stop_once_the_counted_searches_reach_the_cap(data_dir, server, monkeypatch):
    """A provider retry and the invalid output retry: each call counts at most max_uses, and the call after the
    cap is not made."""
    monkeypatch.setattr(textgen_base, "_wait_before_retry", lambda cancel, seconds: False)
    cfg = finder_config(data_dir, **OPENROUTER_FINDER)
    cap = estimate(cfg.source_finder).searches
    calls_to_cap = cap // 3

    def busy(request):
        error = ProviderError("source_finder: openrouter.ai: HTTP 503", retryable=True, status=503)
        error.usage = Usage(1_000, 10, 0.01, 5)
        raise error

    answers = [busy] * (calls_to_cap - 1) + ["not json", {"candidates": []}]
    fake = FakeText({"source_finder": answers}, usage=Usage(1_000, 10, 0.01, 3))
    events, error = run_failing_job(cfg, server, fake)
    assert isinstance(error, SearchCapReached) and len(fake.requests) == calls_to_cap
    assert f"made {cap} web searches, the cap of the job is {cap}" in str(error)
    spent = next(e for e in events if e["type"] == "spent")  # every call counted once, as reported
    assert spent["web_searches"] == 5 * (calls_to_cap - 1) + 3
    assert spent["searches_counted"] == cap  # each call counts at most max_uses (3)
    assert f"{spent['web_searches']} web searches reported ({cap} run)" in event_text(spent)


def test_a_cancel_while_checking_the_feeds_still_logs_the_model_cost(data_dir, server):
    cfg = finder_config(data_dir, **OPENROUTER_FINDER)
    cancel = threading.Event()

    def answer(request):
        cancel.set()  # the user cancels while the model answers: the job stops at the feed check
        return {"candidates": [candidate(feed_url(server, "/good.xml"))]}

    events: list[dict] = []
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    fake = FakeText({"source_finder": [answer]}, usage=Usage(34_115, 3_114, 0.0556, 3))
    try:
        with pytest.raises(Cancelled):
            run_finder(cfg, conn, events.append, cancel, job_id=1, adapter=fake, guard=guard_for(server),
                       now=lambda: NOW)  # fmt: skip
    finally:
        conn.close()
    spent = next(e for e in events if e["type"] == "spent")
    assert (spent["input_tokens"], spent["web_searches"], spent["cost_usd"]) == (34_115, 3, 0.0556)
    assert "searches_counted" not in spent  # the same as the reported count
    assert not any(e["type"] == "done" for e in events)


def test_a_retry_runs_while_the_searches_stay_under_the_cap(data_dir, server):
    cfg = finder_config(data_dir, **OPENROUTER_FINDER)
    fake = FakeText({"source_finder": ["not json", {"candidates": []}]}, usage=Usage(100, 10, 0.001, 3))
    events, _, fake = run_job_with(cfg, server, fake)
    assert len(fake.requests) == 2 and events[-1]["web_searches"] == 6
    assert not any("more than search_max_uses" in e.get("message", "") for e in events)


def run_job_with(cfg, server, fake):
    events: list[dict] = []
    conn = db.connect(cfg.data_dir / db.DB_NAME)
    try:
        run_finder(cfg, conn, events.append, threading.Event(), job_id=1, adapter=fake,
                   guard=guard_for(server), now=lambda: NOW)  # fmt: skip
        rows = {r["url"]: dict(r) for r in conn.execute("SELECT * FROM source_proposals")}
    finally:
        conn.close()
    return events, rows, fake


def test_a_failed_call_that_was_billed_shows_its_cost(data_dir, server):
    """Job 17 (2026-12-02): a reasoning model used all max_tokens, the job failed and showed no cost."""
    cfg = finder_config(data_dir, **OPENROUTER_FINDER)

    def no_room(request):
        error = ProviderError("source_finder: openrouter.ai: the model used all max_tokens (4000)", retryable=False)
        error.usage = Usage(30_000, 4_000, 0.024457, 2)
        raise error

    events, error = run_failing_job(cfg, server, FakeText({"source_finder": [no_room]}))
    assert error.usage == Usage(30_000, 4_000, 0.024457, 2)
    spent = next(e for e in events if e["type"] == "spent")
    assert event_text(spent) == "Spent before the job ended: 30000 tokens in, 4000 out, 2 web searches, $0.02"
    assert not any(e["type"] == "done" for e in events)


def test_a_job_that_fails_before_any_call_logs_no_spending(data_dir, server):
    cfg = finder_config(data_dir, **OPENROUTER_FINDER)

    def down(request):
        raise ProviderError("source_finder: openrouter.ai: HTTP 503", retryable=False)

    events, _ = run_failing_job(cfg, server, FakeText({"source_finder": [down]}))
    assert not any(e["type"] == "spent" for e in events)


def test_no_web_search_gives_a_warning_and_the_count(data_dir, server):
    """Jobs 14 and 16 (2026-12-02): the model never searched and the job ended OK without saying so."""
    cfg = finder_config(data_dir, **OPENROUTER_FINDER)
    fake = FakeText({"source_finder": [{"candidates": []}]}, usage=Usage(3_076, 1_738, 0.0, 0))
    events, _, _ = run_job_with(cfg, server, fake)
    assert [e["message"] for e in events if e["type"] == "warning"] == [NO_SEARCH_WARNING]
    assert event_text(events[-1]) == "Sources checked: 0 proposed, 0 refused by the check, 0 web searches, $0.00"


def test_a_run_with_searches_has_no_search_warning(data_dir, server):
    cfg = finder_config(data_dir, **OPENROUTER_FINDER)
    fake = FakeText({"source_finder": [{"candidates": []}]}, usage=Usage(34_115, 3_114, 0.0556, 3))
    events, _, _ = run_job_with(cfg, server, fake)
    assert not [e for e in events if e["type"] == "warning"]
    assert "3 web searches, $0.06" in event_text(events[-1])


def test_estimate_says_openrouter_counts_refused_searches(tmp_path):
    est = estimate(finder_config(tmp_path, **OPENROUTER_FINDER).source_finder)
    assert any("OpenRouter runs at most 3 searches per call" in n and f"reach {est.searches}" in n
               for n in est.notes)  # fmt: skip
