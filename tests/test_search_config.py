"""[search] and [digest] extract_facts in config.toml (config.py, spec section 11)."""

import datetime as dt

import pytest

from news_digest.config import load_config_file
from news_digest.web import providers as pv
from tests.test_config import errors_of, fake_home, write  # noqa: F401 (fake_home is an autouse fixture there)


def test_search_is_off_by_default(tmp_path):
    cfg = load_config_file(write(tmp_path, ""))
    assert cfg.search.backend == "off" and not cfg.search.enabled
    assert cfg.digest.extract_facts is False  # no extra model call per run without search


def test_extract_facts_follows_search_unless_set(tmp_path):
    exa = '[search]\nbackend = "exa"\napi_key_env = "X"\n'
    assert load_config_file(write(tmp_path, exa)).digest.extract_facts is True
    off_set = exa + "[digest]\nextract_facts = false\n"
    assert load_config_file(write(tmp_path, off_set)).digest.extract_facts is False
    on_set = "[digest]\nextract_facts = true\n"
    assert load_config_file(write(tmp_path, on_set)).digest.extract_facts is True


def test_exa_with_budget_and_saved_key(tmp_path):
    cfg = load_config_file(
        write(
            tmp_path,
            """
            [search]
            backend = "exa"
            api_key_name = "exa"
            max_searches = 8
            news_searches = 4
            fallback_searches = 2
            context_searches = 2
            results_per_search = 6
            country = "FR"
            blocked_domains = ["spam.example", "example.org/blog"]
            [digest]
            extract_facts = false
            """,
        )
    )
    s = cfg.search
    assert (s.backend, s.url, s.max_searches, s.results_per_search, s.country) == (
        "exa", "https://api.exa.ai", 8, 6, "FR")  # fmt: skip
    assert s.blocked_domains == ("spam.example", "example.org/blog")
    assert s.api_key_saved is not None and s.api_key_saved.server == "https://api.exa.ai:443"
    assert cfg.digest.extract_facts is False


def test_anthropic_backend_needs_a_model_and_takes_prices(tmp_path):
    assert any("search.model: is required" in e for e in errors_of(tmp_path, '[search]\nbackend = "anthropic"\n'))
    cfg = load_config_file(
        write(
            tmp_path,
            """
            [search]
            backend = "anthropic"
            model = "claude-haiku-5-5"
            api_key_file = "~/.config/anthropic/api-key"
            [search.prices]
            checked = 2026-12-08
            input = 0.10
            output = 0.50
            """,
        )
    )
    assert cfg.search.url == "https://api.anthropic.com"
    assert cfg.search.prices is not None and cfg.search.prices.model == "claude-haiku-5-5"
    assert cfg.search.prices.checked == dt.date(2026, 12, 8)


@pytest.mark.parametrize(
    ("body", "words"),
    [
        ('backend = "google"', "search.backend"),
        ('backend = "exa"\nmodel = "x"', "search.model: is not used"),
        ('backend = "openrouter"\nmodel = "m"\nbase_url = "https://api.other.example/v1"', "must be an OpenRouter URL"),
        ('backend = "anthropic"\nmodel = "m"\nbase_url = "https://api.anthropic.com/v1"', "must not end with /v1"),
        ('backend = "exa"\ncountry = "fr"', "search.country"),
        ('backend = "exa"\nblocked_domains = ["https://x.example"]', "search.blocked_domains[0]"),
        ('backend = "exa"\nmax_searches = 99', "search.max_searches"),
        ('backend = "exa"\nresults_per_search = 50', "search.results_per_search"),
        ('backend = "exa"\napi_key = "sk-not-allowed"', "key values are not allowed"),
        ('backend = "exa"\nsurprise = 1', "search.surprise"),
    ],
)
def test_bad_search_tables(tmp_path, body, words):
    assert any(words in e for e in errors_of(tmp_path, "[search]\n" + body + "\n")), errors_of(
        tmp_path, "[search]\n" + body + "\n"
    )


@pytest.mark.parametrize(
    ("body", "news"),
    [
        ('backend = "exa"\napi_key_env = "X"', 4),  # Exa filters by publish date
        ('backend = "anthropic"\nmodel = "claude-haiku-5-5"\napi_key_env = "X"', 0),  # no date filter
        ('backend = "openrouter"\nmodel = "m"\napi_key_env = "X"', 0),
        ('backend = "anthropic"\nmodel = "claude-haiku-5-5"\napi_key_env = "X"\nnews_searches = 2', 2),  # wins
        ('backend = "exa"\napi_key_env = "X"\nnews_searches = 0', 0),
    ],
)
def test_news_searches_default_follows_the_backend_date_filter(tmp_path, body, news):
    cfg = load_config_file(write(tmp_path, f"[search]\n{body}\n"))
    assert cfg.search.news_searches == news


def test_settings_says_the_news_searches_default_of_the_backend(tmp_path):
    anthropic = load_config_file(write(tmp_path, '[search]\nbackend = "anthropic"\nmodel = "m"\napi_key_env = "X"\n'))
    assert pv.placeholders(anthropic)["search.news_searches"] == "0"
    (tmp_path / "exa").mkdir()
    exa = load_config_file(write(tmp_path / "exa", '[search]\nbackend = "exa"\napi_key_env = "X"\n'))
    assert pv.placeholders(exa)["search.news_searches"] == "4"
    [field] = [f for f in pv.SEARCH_FIELDS if f.key == "news_searches"]
    assert "0 with OpenRouter and Anthropic" in field.help
