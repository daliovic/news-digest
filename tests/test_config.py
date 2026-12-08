import os
import textwrap
from pathlib import Path

import pytest

from news_digest import config
from news_digest.config import ConfigError, load_config, load_config_file

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "config.example.toml"


@pytest.fixture(autouse=True)
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TZ", "Europe/Paris")
    monkeypatch.delenv(config.ENV_CONFIG, raising=False)
    return home


def write(tmp_path: Path, body: str, name: str = "config.toml") -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def errors_of(tmp_path: Path, body: str) -> list[str]:
    path = write(tmp_path, body)
    with pytest.raises(ConfigError) as exc:
        load_config_file(path)
    return exc.value.errors


def one_error(tmp_path: Path, body: str) -> str:
    errors = errors_of(tmp_path, body)
    assert len(errors) == 1, errors
    return errors[0]


# --- example and defaults ------------------------------------------------------------------------------


def test_example_config_loads(fake_home):
    cfg = load_config_file(EXAMPLE)
    assert cfg.data_dir == fake_home / ".local/share/news-digest"
    assert cfg.timezone == "UTC"
    assert cfg.server.port == 8765 and cfg.server.local_port == 8766
    assert [a.id for a in cfg.digest.areas] == ["money", "security", "work", "life"]
    assert cfg.digest.window_hours == 24
    assert cfg.text.method == "openai_compat" and cfg.text.base_url == "https://openrouter.ai/api/v1"
    assert cfg.text.model is None and cfg.text.models == ()  # no default: the setup page asks for one
    assert cfg.text.api_key_file == fake_home / ".config/openrouter/api-key"
    assert cfg.radio.enabled is False
    assert cfg.radio.language == "en" and cfg.radio.script_rules == "plain"
    assert cfg.radio.music == "music/nastelbom-breaking-news-news-629327.mp3"
    assert cfg.radio.min_diacritics_ratio == 0.6
    assert cfg.tts.api_key_file == fake_home / ".config/gemini/api-key"
    assert cfg.tts.prices is not None and cfg.tts.prices.output == 9.0
    assert cfg.warnings == ()


def test_empty_config_uses_defaults(tmp_path, fake_home):
    cfg = load_config_file(write(tmp_path, ""))
    assert cfg.data_dir == fake_home / ".local/share/news-digest"
    assert cfg.timezone == "Europe/Paris"  # system time zone (from TZ here)
    assert cfg.language == "en"
    assert cfg.server == config.ServerConfig()
    assert cfg.digest.areas == config.DEFAULT_AREAS
    assert cfg.text.models == ("haiku",)
    assert cfg.radio.enabled is False
    assert cfg.radio.language == "en"
    assert cfg.tts.prices is None
    assert cfg.tts.quota_reset == "America/Los_Angeles"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("", 30.0),  # gemini by default: free AI Studio per-minute limits
        ("[tts]\nprovider = 'gemini'\n", 30.0),
        ("[tts]\nprovider = 'openai_compat'\nbase_url = 'https://openrouter.ai/api/v1'\n", 0.0),
        ("[tts]\nprovider = 'gemini'\nmin_interval_s = 0\n", 0.0),  # an explicit value always wins
        ("[tts]\nprovider = 'openai_compat'\nbase_url = 'https://openrouter.ai/api/v1'\nmin_interval_s = 12\n", 12.0),
    ],
)
def test_min_interval_default_depends_on_the_provider(tmp_path, body, expected):
    assert load_config_file(write(tmp_path, body)).tts.min_interval_s == expected


def test_the_example_leaves_min_interval_to_the_provider_default(tmp_path):
    """init copies the example, so a set value there would hide the 0 s default of openai_compat."""
    text = EXAMPLE.read_text(encoding="utf-8")
    assert load_config_file(EXAMPLE).tts.min_interval_s == 30.0
    switched = text.replace(
        'provider = "gemini"', 'provider = "openai_compat"\nbase_url = "https://openrouter.ai/api/v1"', 1
    )
    assert load_config_file(write(tmp_path, switched)).tts.min_interval_s == 0.0


def test_min_diacritics_ratio(tmp_path):
    assert load_config_file(write(tmp_path, "")).radio.min_diacritics_ratio == 0.6
    cfg = load_config_file(
        write(tmp_path, "[radio]\nlanguage = 'ar'\nscript_rules = 'msa-tunisia'\nmin_diacritics_ratio = 0.75\n")
    )
    assert cfg.radio.min_diacritics_ratio == 0.75
    assert load_config_file(write(tmp_path, "[radio]\nmin_diacritics_ratio = 1\n")).radio.min_diacritics_ratio == 1.0


def test_local_port_defaults_to_port_plus_one(tmp_path):
    cfg = load_config_file(write(tmp_path, "[server]\nport = 9000\n"))
    assert cfg.server.local_port == 9001


def test_local_port_may_equal_port_when_remote_access_is_off(tmp_path):
    # local_port is only opened in tailscale mode, so "off" (the default) does not check it.
    cfg = load_config_file(write(tmp_path, "[server]\nport = 9000\nlocal_port = 9000\nremote_access = 'off'\n"))
    assert cfg.server.port == cfg.server.local_port == 9000
    assert load_config_file(write(tmp_path, "[server]\nport = 9000\nlocal_port = 9000\n")).server.local_port == 9000


def test_radio_language_defaults_to_digest_language(tmp_path):
    cfg = load_config_file(write(tmp_path, 'language = "fr"\n'))
    assert cfg.radio.language == "fr"


def test_window_in_days(tmp_path):
    cfg = load_config_file(write(tmp_path, '[digest]\nwindow = "2d"\n'))
    assert cfg.digest.window_hours == 48


def test_task_override_merges_with_text(tmp_path):
    cfg = load_config_file(EXAMPLE)
    radio = cfg.text_for("radio_script")
    assert radio.max_output_tokens == 32000 and radio.model is None  # the [text] model, not set yet
    assert radio.method == "openai_compat" and radio.timeout_s == 600
    assert cfg.text_for("rank") is cfg.text
    assert cfg.text.max_output_tokens == 8000 and not cfg.text.max_output_set  # the example does not write it
    with pytest.raises(ValueError):
        cfg.text_for("nope")


API = '[text]\nmethod = "openai_compat"\nbase_url = "https://openrouter.ai/api/v1"\n'


def test_an_api_method_without_a_model_has_no_model(tmp_path):
    """The defaults are Claude Code aliases: an API method never gets one, and the config still loads."""
    cfg = load_config_file(write(tmp_path, API))
    assert cfg.text.model is None and cfg.text.models == () and cfg.warnings == ()
    assert cfg.text_for("rank").model is None
    cfg = load_config_file(write(tmp_path, API + 'model = "a/b"\n'))
    assert cfg.text.model == "a/b" and cfg.text.models == ("a/b",)


def test_models_without_a_model_is_an_error(tmp_path):
    """The run page would offer the listed models while doctor and the daily run refuse the missing default."""
    error = one_error(tmp_path, API + 'models = ["a/b"]\n')
    assert "text.model: is required when models is set" in error


def test_a_cli_task_or_finder_under_an_api_text_without_a_model_gets_the_cli_default(tmp_path):
    body = API + '[text.tasks.radio_script]\nmethod = "claude_cli"\n[source_finder]\nmethod = "claude_cli"\n'
    cfg = load_config_file(write(tmp_path, body))
    assert cfg.text.model is None
    radio = cfg.text_for("radio_script")
    assert (radio.method, radio.model) == ("claude_cli", "haiku")
    assert cfg.source_finder.text.model == "sonnet"  # the finder's own default
    codex = load_config_file(write(tmp_path, API + '[text.tasks.rank]\nmethod = "codex_cli"\n'))
    assert codex.text_for("rank").model == "haiku"


def test_a_cli_method_keeps_the_default_model(tmp_path):
    cfg = load_config_file(write(tmp_path, '[text]\nmethod = "claude_cli"\n'))
    assert cfg.text.model == "haiku" and cfg.text.models == ("haiku",)


def test_a_task_or_the_finder_on_an_api_method_gets_no_claude_model(tmp_path):
    body = '[text.tasks.radio_script]\nmethod = "openai_compat"\nbase_url = "https://openrouter.ai/api/v1"\n'
    body += '[source_finder]\nmethod = "openai_compat"\nbase_url = "https://openrouter.ai/api/v1"\n'
    cfg = load_config_file(write(tmp_path, body))
    assert cfg.text.model == "haiku" and cfg.text_for("radio_script").model is None
    assert cfg.source_finder.text.model is None and cfg.source_finder.text.models == ()
    same = load_config_file(write(tmp_path, API + 'model = "a/b"\n[text.tasks.rank]\ntimeout_s = 60\n'))
    assert same.text_for("rank").model == "a/b"  # same method: the [text] model is kept


def test_token_param_default_and_task_override(tmp_path):
    body = '[text]\ntoken_param = "max_completion_tokens"\n[text.tasks.radio_script]\ntoken_param = "max_tokens"\n'
    cfg = load_config_file(write(tmp_path, body))
    assert cfg.text.token_param == "max_completion_tokens"
    assert cfg.text_for("rank").token_param == "max_completion_tokens"
    assert cfg.text_for("radio_script").token_param == "max_tokens"
    assert load_config_file(write(tmp_path, "")).text.token_param == "max_tokens"


def test_system_timezone_falls_back_to_utc(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("not here")

    monkeypatch.setenv("TZ", "Not/AZone")
    monkeypatch.setattr(config.Path, "read_text", fail)
    monkeypatch.setattr(config.os, "readlink", fail)
    assert config.system_timezone() == "UTC"


def test_system_timezone_reads_the_localtime_link(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("not here")

    monkeypatch.delenv("TZ")
    monkeypatch.setattr(config.Path, "read_text", fail)
    monkeypatch.setattr(config.os, "readlink", lambda path: "/usr/share/zoneinfo/Africa/Tunis")
    assert config.system_timezone() == "Africa/Tunis"


# --- path of the config file ---------------------------------------------------------------------------


def test_config_path_order(tmp_path, fake_home):
    assert config.resolve_config_path(None, {}) == fake_home / ".config/news-digest/config.toml"
    assert config.resolve_config_path(None, {config.ENV_CONFIG: "~/env.toml"}) == fake_home / "env.toml"
    assert config.resolve_config_path("~/cli.toml", {config.ENV_CONFIG: "~/env.toml"}) == fake_home / "cli.toml"


def test_load_config_uses_env(tmp_path, monkeypatch):
    path = write(tmp_path, 'language = "de"\n', name="from-env.toml")
    monkeypatch.setenv(config.ENV_CONFIG, str(path))
    assert load_config().language == "de"
    assert load_config(str(EXAMPLE)).path == EXAMPLE


def test_missing_config_file(tmp_path):
    with pytest.raises(ConfigError, match="config file not found") as exc:
        load_config_file(tmp_path / "nope.toml")
    assert str(tmp_path / "nope.toml") in str(exc.value)


def test_invalid_toml_names_the_file(tmp_path):
    path = write(tmp_path, "[server\n")
    with pytest.raises(ConfigError, match="invalid TOML") as exc:
        load_config_file(path)
    assert str(path) in str(exc.value)


# --- unknown keys --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ("colour = 1\n", "colour"),
        ("[server]\nbind = '0.0.0.0'\n", "server.bind"),
        ("[digest]\nwindows = '24h'\n", "digest.windows"),
        ("[digest]\nareas = [{ id = 'money', title = 'Money', icon = 'x' }]\n", "digest.areas[0].icon"),
        ("[text]\ntemperature = 0.2\n", "text.temperature"),
        ("[text.tasks.rank]\ntasks = 1\n", "text.tasks.rank.tasks"),
        ("[text.tasks.summary]\nmodel = 'opus'\n", "text.tasks.summary"),
        ("[radio]\nvolume = 3\n", "radio.volume"),
        ("[tts]\nspeed = 1.2\n", "tts.speed"),
        ("[tts.prices]\nchecked = '2026-11-28'\ninput = 1\noutput = 2\ncurrency = 'USD'\n", "tts.prices.currency"),
        ("[whisper]\nmodel = 'small'\n", "whisper"),
    ],
)
def test_unknown_key_names_file_and_key(tmp_path, body, key):
    error = one_error(tmp_path, body)
    assert error.startswith(f"{tmp_path / 'config.toml'}: {key}: ")


def test_radio_section_ids_are_reserved():
    from news_digest.radio.script import FIXED_IDS

    assert set(config.RADIO_SECTION_IDS) == set(FIXED_IDS)


def test_all_errors_are_reported_together(tmp_path):
    errors = errors_of(tmp_path, "colour = 1\n[server]\nport = 'x'\n[radio]\nenabled = 'yes'\n")
    assert len(errors) == 3
    assert any(": colour: unknown key" in e for e in errors)
    assert any(": server.port: must be an integer" in e for e in errors)
    assert any(": radio.enabled: must be true or false" in e for e in errors)


# --- types and values ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "key", "message"),
    [
        ("[server]\nport = true\n", "server.port", "must be an integer"),
        ("[server]\nport = 70000\n", "server.port", "between 1 and 65535"),
        (
            "[server]\nport = 9000\nlocal_port = 9000\nremote_access = 'tailscale'\n",
            "server.local_port",
            "must differ",
        ),
        ("[server]\nremote_access = 'funnel'\n", "server.remote_access", "one of: off, tailscale, login"),
        ("[server]\nbind = '0.0.0.0'\n", "server.bind", 'only when remote_access is "login"'),
        ("[server]\nbind = '0.0.0.0'\nremote_access = 'tailscale'\n", "server.bind", "only when"),
        ("[server]\nbind = 'example.com'\nremote_access = 'login'\n", "server.bind", "IP address"),
        ("[server]\nsecure_cookies = 'yes'\n", "server.secure_cookies", "true or false"),
        ("[server]\ntrusted_proxies = ['proxy']\n", "server.trusted_proxies[0]", "IP address or network"),
        ("[server]\nhosts = ['bad host']\n", "server.hosts[0]", "host entry"),
        ("[server]\nhosts = ['ok', 'box:99999']\n", "server.hosts[1]", "host entry"),
        ("[server]\nallowed_logins = ['']\n", "server.allowed_logins", "empty"),
        ("[server]\nallowed_logins = 'me'\n", "server.allowed_logins", "list of strings"),
        ("timezone = 'Mars/Olympus'\n", "timezone", "IANA"),
        ("timezone = '../etc/passwd'\n", "timezone", "IANA"),
        ("language = 'English'\n", "language", "language code"),
        ("[digest]\nwindow = '24'\n", "digest.window", "24h or 2d"),
        ("[digest]\nwindow = '90d'\n", "digest.window", "at most"),
        ("[digest]\nper_area = 0\n", "digest.per_area", "between"),
        ("[digest]\nareas = []\n", "digest.areas", "non-empty list"),
        ("[digest]\nareas = [{ id = 'Money', title = 'M' }]\n", "digest.areas[0].id", "a to z"),
        ("[digest]\nareas = [{ id = 'intro', title = 'W' }]\n", "digest.areas[0].id", "reserved for a radio section"),
        (
            "[digest]\nareas = [{ id = 'm', title = 'A' }, { id = 'm', title = 'B' }]\n",
            "digest.areas[1].id",
            "repeats the id",
        ),
        ("[digest]\nareas = [{ id = 'money' }]\n", "digest.areas[0].title", "is required"),
        ("[text]\nmethod = 'gpt'\n", "text.method", "one of"),
        ("[text]\nstructured = 'xml'\n", "text.structured", "one of"),
        ("[text]\ntoken_param = 'max_output'\n", "text.token_param", "one of"),
        ("[text.tasks.rank]\ntoken_param = 'tokens'\n", "text.tasks.rank.token_param", "one of"),
        ("[text]\nmodel = 'opus'\nmodels = ['haiku']\n", "text.model", "not in text.models"),
        ("[text]\nmodels = ['a', 'a']\nmodel = 'a'\n", "text.models", "repeat"),
        ("[text]\nmax_budget_usd = 0\n", "text.max_budget_usd", "more than 0"),
        ("[text]\nmethod = 'openai_compat'\n", "text.base_url", "is required"),
        (
            "[text]\nmethod = 'anthropic_compat'\nbase_url = 'https://api.anthropic.com/v1'\n",
            "text.base_url",
            "must not end with /v1",
        ),
        (
            "[text]\nmethod = 'openai_compat'\nbase_url = 'https://user:pass@example.com/v1'\n",
            "text.base_url",
            "without user name",
        ),
        (
            "[text]\nmethod = 'openai_compat'\nbase_url = 'https://example.com/v1?x=1'\n",
            "text.base_url",
            "without user name",
        ),
        ("[text]\napi_key_env = 'MY-KEY'\n", "text.api_key_env", "environment variable name"),
        ("[text]\napi_key_env = 'openrouter_api_key'\n", "text.api_key_env", "environment variable name"),
        ("[text]\napi_key_env = '_KEY'\n", "text.api_key_env", "environment variable name"),
        ("[text]\napi_key_env = 'A" + "B" * 64 + "'\n", "text.api_key_env", "environment variable name"),
        (
            "[text.tasks.radio_script]\nmax_output_tokens = 'lots'\n",
            "text.tasks.radio_script.max_output_tokens",
            "must be an integer",
        ),
        ("[text.tasks.rank]\nmethod = 'openai_compat'\n", "text.tasks.rank.base_url", "is required"),
        ("[text]\ntasks = 3\n", "text.tasks", "must be a table"),
        ("server = 3\n", "server", "must be a table"),
        ("[radio]\nscript_rules = 'fancy'\n", "radio.script_rules", "one of"),
        ("[radio]\nmax_sections = 50\n", "radio.max_sections", "between"),
        ("[radio]\nsection_break_s = -1\n", "radio.section_break_s", "between"),
        ("[radio]\nmin_diacritics_ratio = 1.5\n", "radio.min_diacritics_ratio", "between"),
        ("[radio]\nmin_diacritics_ratio = 'most'\n", "radio.min_diacritics_ratio", "must be a number"),
        ("[radio]\nlanguage = 'en'\nscript_rules = 'msa-tunisia'\n", "radio.script_rules", 'radio.language = "ar"'),
        ("[tts]\nprovider = 'local'\n", "tts.provider", "one of"),
        ("[tts]\nprovider = 'openai_compat'\n", "tts.base_url", "is required"),
        ("[tts]\nquota_reset = 'Pacific'\n", "tts.quota_reset", "IANA"),
        ("[tts]\ndaily_request_cap = 0\n", "tts.daily_request_cap", "between"),
        ("[tts.prices]\ninput = 1\noutput = 2\n", "tts.prices.checked", "is required"),
        ("[tts.prices]\nchecked = 'yesterday'\ninput = 1\noutput = 2\n", "tts.prices.checked", "YYYY-MM-DD"),
        ("[tts.prices]\nchecked = 2026-11-28\ninput = -1\noutput = 2\n", "tts.prices.input", "between"),
    ],
)
def test_bad_values(tmp_path, body, key, message):
    error = one_error(tmp_path, body)
    assert f": {key}: " in error
    assert message in error


def test_toml_date_for_prices_checked(tmp_path):
    cfg = load_config_file(write(tmp_path, "[tts.prices]\nchecked = 2026-11-28\ninput = 1\noutput = 2\n"))
    assert cfg.tts.prices is not None and cfg.tts.prices.checked.isoformat() == "2026-11-28"


API_TEXT = """
[text]
method = "openai_compat"
base_url = "https://openrouter.ai/api/v1"
model = "vendor/model-a"
models = ["vendor/model-a", "vendor/model-b"]
"""


def test_text_prices_are_optional_and_bound_to_the_text_model(tmp_path):
    assert load_config_file(write(tmp_path, API_TEXT)).text.prices is None
    body = API_TEXT + "\n[text.prices]\nchecked = 2026-11-28\ninput = 0.3\noutput = 2.5\n"
    cfg = load_config_file(write(tmp_path, body))
    assert cfg.text.prices == config.TextPrices(
        checked=config.dt.date(2026, 11, 28), input=0.3, output=2.5, model="vendor/model-a"
    )


def test_a_task_keeps_text_prices_or_sets_its_own(tmp_path):
    body = (
        API_TEXT
        + "\n[text.prices]\nchecked = '2026-11-28'\ninput = 0.3\noutput = 2.5\n"
        + "\n[text.tasks.radio_script]\nmodel = 'vendor/model-b'\n"
        + "\n[text.tasks.rank]\nmodel = 'vendor/model-b'\n"
        + "[text.tasks.rank.prices]\nchecked = '2026-11-20'\ninput = 1\noutput = 4\n"
    )
    cfg = load_config_file(write(tmp_path, body))
    # Kept, but still for model-a: the shortlist task on model-b gets no cost from it.
    assert cfg.text_for("radio_script").prices.model == "vendor/model-a"
    digest = cfg.text_for("rank").prices
    assert (digest.model, digest.input, digest.output) == ("vendor/model-b", 1.0, 4.0)


@pytest.mark.parametrize(
    ("body", "key", "message"),
    [
        ("[text.prices]\ninput = 1\noutput = 2\n", "text.prices.checked", "is required"),
        ("[text.prices]\nchecked = 'soon'\ninput = 1\noutput = 2\n", "text.prices.checked", "YYYY-MM-DD"),
        ("[text.prices]\nchecked = 2026-11-28\ninput = -1\noutput = 2\n", "text.prices.input", "between"),
        ("[text.prices]\nchecked = 2026-11-28\ninput = 1\noutput = 2\nusd = 1\n", "text.prices.usd", "unknown"),
        ("[text]\nprices = 3\n", "text.prices", "must be a table"),
        ("[tts]\nprices = 3\n", "tts.prices", "must be a table"),
    ],
)
def test_bad_text_prices(tmp_path, body, key, message):
    error = one_error(tmp_path, body)
    assert f": {key}: " in error and message in error


def test_api_method_with_base_url(tmp_path):
    cfg = load_config_file(
        write(
            tmp_path,
            """
        [text]
        method = "openai_compat"
        base_url = "https://openrouter.ai/api/v1/"
        model = "google/gemini-3-flash"
        api_key_env = "OPENROUTER_API_KEY"
    """,
        )
    )
    assert cfg.text.base_url == "https://openrouter.ai/api/v1"
    assert cfg.text.api_key_env == "OPENROUTER_API_KEY"
    assert cfg.text.models == ("google/gemini-3-flash",)


# --- secrets -------------------------------------------------------------------------------------------

FAKE_KEYS = [
    "sk-test0000000000000000000000",
    "sk-ant-api03-test000000000000000",
    "AIzaSyTest000000000000000000000000000",
    "ghp_test0000000000000000000000000000",
    "Bearer sk-test0000000000000000",
    "gsk_test000000000000000000000000",
    "xai-test000000000000000000000000",
    "hf_test0000000000000000000000000",
    "pplx-test00000000000000000000000",
]


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ("[text]\napi_key = 'whatever'\n", "text.api_key"),
        ("[text]\napikey = 'whatever'\n", "text.apikey"),
        ("[tts]\nkey = 'whatever'\n", "tts.key"),
        ("[server]\ntoken = 'whatever'\n", "server.token"),
        ("[text.tasks.rank]\nsecret = 'whatever'\n", "text.tasks.rank.secret"),
        ("[tts]\ngemini_api_key = 'whatever'\n", "tts.gemini_api_key"),
        ("[tts]\npassword = 'whatever'\n", "tts.password"),
        ("api_token = 12345\n", "api_token"),
    ],
)
def test_secret_key_names_are_refused(tmp_path, body, key):
    error = one_error(tmp_path, body)
    assert f": {key}: key values are not allowed in config" in error
    assert "whatever" not in error
    assert "12345" not in error


@pytest.mark.parametrize("value", FAKE_KEYS)
def test_values_that_look_like_keys_are_refused(tmp_path, value):
    for body, key in [
        (f"[text]\napi_key_file = '{value}'\n", "text.api_key_file"),
        (f"[tts]\nstyle = '{value}'\n", "tts.style"),
        (f"[server]\nallowed_logins = ['me@example.com', '{value}']\n", "server.allowed_logins[1]"),
        (f"[digest]\nareas = [{{ id = 'money', title = '{value}' }}]\n", "digest.areas[0].title"),
    ]:
        error = one_error(tmp_path, body)
        assert f": {key}: key values are not allowed" in error
        assert value not in error
        assert value.split()[-1][:8] not in error


def test_secret_check_runs_before_other_checks(tmp_path):
    errors = errors_of(tmp_path, "colour = 1\n[text]\napi_key = 'sk-x'\n")
    assert len(errors) == 1 and ": text.api_key: " in errors[0]


def test_key_file_and_env_settings_are_allowed(tmp_path):
    cfg = load_config_file(
        write(
            tmp_path,
            """
        [text]
        api_key_file = "~/.config/openrouter/api-key"
        api_key_env = "OPENROUTER_API_KEY"
        max_input_tokens = 50000
    """,
        )
    )
    assert cfg.text.api_key_file is not None


# --- paths ---------------------------------------------------------------------------------------------


def test_tilde_is_expanded(tmp_path, fake_home):
    cfg = load_config_file(
        write(
            tmp_path,
            """
        data_dir = "~/nd-data"
        [text]
        api_key_file = "~/keys/text"
        [text.tasks.radio_script]
        api_key_file = "~/keys/radio_script"
        [radio]
        music = "~/music/mine.mp3"
        [tts]
        api_key_file = "~/keys/tts"
    """,
        )
    )
    assert cfg.data_dir == fake_home / "nd-data"
    assert cfg.text.api_key_file == fake_home / "keys/text"
    assert cfg.text_for("radio_script").api_key_file == fake_home / "keys/radio_script"
    assert cfg.radio.music == str(fake_home / "music/mine.mp3")
    assert cfg.tts.api_key_file == fake_home / "keys/tts"


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ("data_dir = 'relative/data'\n", "data_dir"),
        ("data_dir = ''\n", "data_dir"),
        ("[text]\napi_key_file = 'api-key'\n", "text.api_key_file"),
        ("[tts]\napi_key_file = './key'\n", "tts.api_key_file"),
        ("[radio]\nmusic = 'songs/mine.mp3'\n", "radio.music"),
        ("[radio]\nmusic = 'music/../../etc/passwd'\n", "radio.music"),
        ("[radio]\nmusic = ''\n", "radio.music"),
    ],
)
def test_bad_paths(tmp_path, body, key):
    assert f": {key}: " in one_error(tmp_path, body)


def test_absolute_music_path_is_kept(tmp_path):
    cfg = load_config_file(write(tmp_path, "[radio]\nmusic = '/srv/music/a.mp3'\n"))
    assert cfg.radio.music == "/srv/music/a.mp3"


# --- key file mode -------------------------------------------------------------------------------------


def key_file(tmp_path: Path, mode: int) -> Path:
    path = tmp_path / f"api-key-{mode:o}"
    path.write_text("sk-this-must-never-be-printed\n", encoding="utf-8")
    os.chmod(path, mode)
    return path


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o044])
def test_key_file_readable_by_others_warns(tmp_path, mode):
    path = key_file(tmp_path, mode)
    cfg = load_config_file(write(tmp_path, f"[tts]\napi_key_file = '{path}'\n"))
    assert len(cfg.warnings) == 1
    warning = cfg.warnings[0]
    assert ": tts.api_key_file: " in warning and "chmod 600" in warning and f"{mode:03o}" in warning
    assert "sk-this" not in warning


def test_private_key_file_does_not_warn(tmp_path):
    path = key_file(tmp_path, 0o600)
    cfg = load_config_file(write(tmp_path, f"[text]\napi_key_file = '{path}'\n"))
    assert cfg.warnings == ()


def test_missing_key_file_does_not_warn_or_fail(tmp_path):
    cfg = load_config_file(write(tmp_path, f"[text]\napi_key_file = '{tmp_path / 'none'}'\n"))
    assert cfg.warnings == ()


def test_key_file_is_never_opened(tmp_path, monkeypatch):
    path = key_file(tmp_path, 0o644)
    cfg_path = write(tmp_path, f"[text]\napi_key_file = '{path}'\n[tts]\napi_key_file = '{path}'\n")
    opened: list[Path] = []
    real_open, real_read_bytes, real_read_text = open, Path.read_bytes, Path.read_text

    def spy_open(file, *args, **kwargs):
        opened.append(Path(file))
        return real_open(file, *args, **kwargs)

    def spy_read_bytes(self):
        opened.append(self)
        return real_read_bytes(self)

    def spy_read_text(self, *args, **kwargs):
        opened.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr("builtins.open", spy_open)
    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)
    monkeypatch.setattr(Path, "read_text", spy_read_text)
    cfg = load_config_file(cfg_path)
    assert cfg_path in opened
    assert path not in opened
    assert len(cfg.warnings) == 1  # the same file named twice gives one warning


# --- data dir ------------------------------------------------------------------------------------------


def test_ensure_data_dir_creates_private_folders(tmp_path):
    cfg = load_config_file(write(tmp_path, f"data_dir = '{tmp_path / 'data'}'\n"))
    root = config.ensure_data_dir(cfg)
    assert root == tmp_path / "data"
    for sub in (root, root / "runs", root / "cache" / "tts"):
        assert sub.is_dir()
        assert sub.stat().st_mode & 0o077 == 0
    config.ensure_data_dir(cfg)  # a second call is fine


def test_ensure_data_dir_every_folder_is_700_under_a_loose_umask(tmp_path):
    cfg = load_config_file(write(tmp_path, f"data_dir = '{tmp_path / 'data'}'\n"))
    old = os.umask(0o002)
    try:
        root = config.ensure_data_dir(cfg)
    finally:
        os.umask(old)
    for sub in (root, root / "runs", root / "cache", root / "cache" / "tts"):
        assert sub.stat().st_mode & 0o777 == 0o700, sub


# --- error messages never echo values from the file -------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "key", "value"),
    [
        ("[server]\nhosts = ['ok', 'a b c-unique-value']\n", "server.hosts[1]", "unique-value"),
        ("[text]\nmodel = 'unique-model'\nmodels = ['haiku']\n", "text.model", "unique-model"),
        (
            "[digest]\nareas = [{ id = 'uniq', title = 'A' }, { id = 'uniq', title = 'B' }]\n",
            "digest.areas[1].id",
            "uniq",
        ),
        ("[digest]\nareas = [{ id = 'outro', title = 'A' }]\n", "digest.areas[0].id", "'outro'"),
        ("[text]\napi_key_env = 'abc-unique-1234'\n", "text.api_key_env", "unique"),
    ],
)
def test_errors_name_the_key_not_the_value(tmp_path, body, key, value):
    error = one_error(tmp_path, body)
    assert f": {key}: " in error
    assert value not in error


def test_pasted_key_in_api_key_env_is_refused(tmp_path):
    error = one_error(tmp_path, "[text]\napi_key_env = 'gsk_abcdefghijklmnop1234'\n")
    assert ": text.api_key_env: key values are not allowed" in error
    assert "gsk_abcdef" not in error


# --- reddit -------------------------------------------------------------------------------------------------


def test_no_reddit_table_means_no_reddit(tmp_path):
    assert load_config_file(write(tmp_path, "")).reddit is None


def test_reddit_table_with_defaults(tmp_path, fake_home):
    cfg = load_config_file(write(tmp_path, "[reddit]\nclient_id = 'abcDEF123_-x'\n"))
    assert cfg.reddit == config.RedditConfig("abcDEF123_-x", fake_home / ".config/reddit/client-secret", None, None)


def test_reddit_table_with_every_key(tmp_path, fake_home):
    cfg = load_config_file(
        write(
            tmp_path,
            """
            [reddit]
            client_id = "abcdefgh1234"
            client_secret_file = "~/keys/reddit"
            client_secret_env = "REDDIT_CLIENT_SECRET"
            user_agent_user = "sample_user-1"
            """,
        )
    )
    assert cfg.reddit == config.RedditConfig(
        "abcdefgh1234", fake_home / "keys/reddit", "REDDIT_CLIENT_SECRET", "sample_user-1"
    )


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ("[reddit]\n", "reddit.client_id"),
        ("[reddit]\nclient_id = 'short'\n", "reddit.client_id"),
        ("[reddit]\nclient_id = 'abcdefgh1234'\nclient_secret_file = 'relative/path'\n", "reddit.client_secret_file"),
        ("[reddit]\nclient_id = 'abcdefgh1234'\nclient_secret_env = 'lower'\n", "reddit.client_secret_env"),
        ("[reddit]\nclient_id = 'abcdefgh1234'\nuser_agent_user = 'u/someone'\n", "reddit.user_agent_user"),
        ("[reddit]\nclient_id = 'abcdefgh1234'\ncolour = 1\n", "reddit.colour"),
        ("reddit = 1\n", "reddit"),
    ],
)
def test_bad_reddit_values(tmp_path, body, key):
    assert f": {key}: " in one_error(tmp_path, body)


def test_reddit_client_secret_in_config_is_refused(tmp_path):
    fake = "fake-reddit-secret-never-print"
    error = one_error(tmp_path, f"[reddit]\nclient_id = 'abcdefgh1234'\nclient_secret = '{fake}'\n")
    assert ": reddit.client_secret: key values are not allowed" in error
    assert fake not in error


def test_reddit_secret_file_mode_warns_and_is_never_opened(tmp_path, monkeypatch):
    path = key_file(tmp_path, 0o644)
    opened: list[Path] = []
    real_read_text = Path.read_text

    def spy_read_text(self, *args, **kwargs):
        opened.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    cfg = load_config_file(write(tmp_path, f"[reddit]\nclient_id = 'abcdefgh1234'\nclient_secret_file = '{path}'\n"))
    assert path not in opened
    assert len(cfg.warnings) == 1 and ": reddit.client_secret_file: " in cfg.warnings[0]
    assert "sk-this" not in cfg.warnings[0]


# --- fetch --------------------------------------------------------------------------------------------------


def test_fetch_defaults_space_google_news_only(tmp_path):
    cfg = load_config_file(write(tmp_path, ""))
    assert cfg.fetch.min_interval_s == 0.0
    assert dict(cfg.fetch.host_min_interval_s) == {"news.google.com": 2.5}


def test_fetch_table_overrides_and_adds_hosts(tmp_path):
    body = """
        [fetch]
        min_interval_s = 0.5

        [fetch.host_min_interval_s]
        "news.google.com" = 3
        "feeds.example.com" = 1.5
        """
    cfg = load_config_file(write(tmp_path, body))
    assert cfg.fetch.interval_for("news.google.com") == 3.0
    assert cfg.fetch.interval_for("feeds.example.com") == 1.5
    assert cfg.fetch.interval_for("other.example.com") == 0.5


def test_a_listed_host_keeps_the_other_defaults(tmp_path):
    cfg = load_config_file(write(tmp_path, '[fetch.host_min_interval_s]\n"feeds.example.com" = 1\n'))
    assert cfg.fetch.interval_for("news.google.com") == 2.5


def test_the_example_lists_the_google_news_default(tmp_path):
    assert load_config_file(EXAMPLE).fetch.interval_for("news.google.com") == 2.5


@pytest.mark.parametrize(
    ("body", "key", "message"),
    [
        ("[fetch]\ncolour = 1\n", "fetch.colour", "unknown key"),
        ("[fetch]\nmin_interval_s = -1\n", "fetch.min_interval_s", "must be between 0 and 60"),
        ("[fetch]\nmin_interval_s = 61\n", "fetch.min_interval_s", "must be between 0 and 60"),
        ("[fetch]\nmin_interval_s = 'x'\n", "fetch.min_interval_s", "must be a number"),
        ("fetch = 1\n", "fetch", "must be a table"),
        ("[fetch]\nhost_min_interval_s = 2\n", "fetch.host_min_interval_s", "must be a table"),
        (
            '[fetch.host_min_interval_s]\n"News.Google.com" = 1\n',
            'fetch.host_min_interval_s."News.Google.com"',
            "must be a host name in lower case",
        ),
        (
            '[fetch.host_min_interval_s]\n"https://x.example.com" = 1\n',
            'fetch.host_min_interval_s."https://x.example.com"',
            "must be a host name in lower case",
        ),
        (
            '[fetch.host_min_interval_s]\n"x.example.com" = 100\n',
            'fetch.host_min_interval_s."x.example.com"',
            "must be between 0 and 60",
        ),
        (
            '[fetch.host_min_interval_s]\n"x.example.com" = true\n',
            'fetch.host_min_interval_s."x.example.com"',
            "must be a number",
        ),
    ],
)
def test_bad_fetch_values(tmp_path, body, key, message):
    error = one_error(tmp_path, body)
    assert f": {key}: {message}" in error


# --- [tts.fallback] --------------------------------------------------------------------------------------------

FALLBACK = """
[tts]
provider = "gemini"
model = "gemini-3.8-flash-tts"
voice = "Kore"
style = "calm"
min_interval_s = 35

[tts.fallback]
provider = "openai_compat"
model = "google/gemini-3.8-flash-tts"
base_url = "https://openrouter.ai/api/v1/"
api_key_file = "/keys/openrouter"
daily_request_cap = 20

[tts.fallback.prices]
checked = 2026-11-30
input = 1.0
output = 20.0
"""


def test_no_fallback_table_means_no_fallback(tmp_path):
    assert load_config_file(write(tmp_path, "[tts]\nprovider = 'gemini'\n")).tts.fallback is None


def test_fallback_table_is_parsed_with_its_own_defaults_and_prices(tmp_path):
    cfg = load_config_file(write(tmp_path, FALLBACK))
    fb = cfg.tts.fallback
    assert fb is not None and fb.fallback is None
    assert (fb.provider, fb.model, fb.base_url) == (
        "openai_compat",
        "google/gemini-3.8-flash-tts",
        "https://openrouter.ai/api/v1",
    )
    assert (fb.voice, fb.style) == ("Kore", "calm")  # taken from [tts]
    assert fb.min_interval_s == 0.0 and fb.quota_reset == "UTC"  # the openai_compat defaults
    assert fb.daily_request_cap == 20 and fb.api_key_file == Path("/keys/openrouter")
    assert fb.prices is not None and fb.prices.output == 20.0
    assert cfg.tts.min_interval_s == 35.0 and cfg.tts.prices is None


@pytest.mark.parametrize(
    "body, key, message",
    [
        ("[tts.fallback]\nmodel = 'x'\n", "tts.fallback.provider", "is required"),
        (
            "[tts.fallback]\nprovider = 'openai_compat'\nbase_url = 'https://x.test/v1'\n",
            "tts.fallback.model",
            "is required",
        ),
        ("[tts.fallback]\nprovider = 'openai_compat'\nmodel = 'm'\n", "tts.fallback.base_url", "is required"),
        ("[tts.fallback]\nprovider = 'local'\nmodel = 'm'\n", "tts.fallback.provider", "one of"),
        ("[tts.fallback]\nprovider = 'gemini'\nmodel = 'm'\nspeed = 2\n", "tts.fallback.speed", "unknown"),
        ("[tts.fallback]\nprovider = 'gemini'\nmodel = 'm'\nfallback = {}\n", "tts.fallback.fallback", "unknown"),
        ("[tts.fallback]\nprovider = 'gemini'\nmodel = 'gemini-3.8-flash-tts'\n", "tts.fallback.model", "must differ"),
        (
            "[tts.fallback]\nprovider = 'gemini'\nmodel = 'm'\ndaily_request_cap = 0\n",
            "tts.fallback.daily_request_cap",
            "between",
        ),
        (
            "[tts.fallback.prices]\ninput = 1\noutput = 2\n[tts.fallback]\nprovider = 'gemini'\nmodel = 'm'\n",
            "tts.fallback.prices.checked",
            "is required",
        ),
        ("[tts]\nfallback = 3\n", "tts.fallback", "must be a table"),
        (
            "[tts.fallback]\nprovider = 'gemini'\nmodel = 'm'\napi_key_file = './key'\n",
            "tts.fallback.api_key_file",
            "absolute",
        ),
    ],
)
def test_bad_fallback_values(tmp_path, body, key, message):
    error = one_error(tmp_path, body)
    assert f": {key}: " in error and message in error


@pytest.mark.parametrize("value", FAKE_KEYS)
def test_fallback_key_values_are_refused(tmp_path, value):
    body = f"[tts.fallback]\nprovider = 'gemini'\nmodel = 'm'\nvoice = '{value}'\n"
    error = one_error(tmp_path, body)
    assert ": tts.fallback.voice: key values are not allowed" in error and value not in error
    error = one_error(tmp_path, "[tts.fallback]\nprovider = 'gemini'\nmodel = 'm'\napi_key = 'whatever'\n")
    assert ": tts.fallback.api_key: key values are not allowed" in error


def test_fallback_key_file_mode_warns(tmp_path):
    path = key_file(tmp_path, 0o644)
    cfg = load_config_file(
        write(tmp_path, f"[tts.fallback]\nprovider = 'gemini'\nmodel = 'm'\napi_key_file = '{path}'\n")
    )
    assert len(cfg.warnings) == 1 and ": tts.fallback.api_key_file: " in cfg.warnings[0]


def test_login_mode_server_keys(tmp_path):
    cfg = load_config_file(
        write(
            tmp_path,
            "[server]\nremote_access = 'login'\nbind = '0.0.0.0'\nsecure_cookies = false\n"
            "trusted_proxies = ['172.16.0.0/12', '10.0.0.5', '::1']\nhosts = ['news.example.com']\n",
        )
    )
    s = cfg.server
    assert (s.remote_access, s.bind, s.secure_cookies) == ("login", "0.0.0.0", False)
    assert s.trusted_proxies == ("172.16.0.0/12", "10.0.0.5", "::1")


def test_login_mode_defaults(tmp_path):
    s = load_config_file(write(tmp_path, "[server]\nremote_access = 'login'\n")).server
    assert (s.bind, s.secure_cookies, s.trusted_proxies) == ("127.0.0.1", True, ())
    s = load_config_file(write(tmp_path, "[server]\nbind = 'localhost'\n")).server  # loopback works in any mode
    assert s.bind == "localhost"


# --- reasoning ----------------------------------------------------------------------------------------------

OPENROUTER_TEXT = '[text]\nmethod = "openai_compat"\nbase_url = "https://openrouter.ai/api/v1"\nmodel = "a/b"\n'
ANTHROPIC_TEXT = '[text]\nmethod = "anthropic_compat"\nbase_url = "https://api.anthropic.com"\nmodel = "m"\n'


def test_reasoning_is_absent_by_default(tmp_path):
    cfg = load_config_file(write(tmp_path, OPENROUTER_TEXT))
    assert cfg.text.reasoning is None and cfg.text_for("rank").reasoning is None
    assert load_config_file(write(tmp_path, "")).text.reasoning is None


def test_reasoning_inherits_like_the_other_step_lines(tmp_path):
    body = OPENROUTER_TEXT + 'reasoning = "low"\n[text.tasks.rank]\nreasoning = "none"\n[text.tasks.radio_script]\n'
    body += "timeout_s = 60\n"
    cfg = load_config_file(write(tmp_path, body))
    assert cfg.text.reasoning == "low"
    assert cfg.text_for("radio_script").reasoning == "low" and cfg.text_for("radio_script").reasoning == "low"
    assert cfg.text_for("rank").reasoning == "none"
    assert cfg.warnings == ()


def test_a_step_can_set_reasoning_alone(tmp_path):
    cfg = load_config_file(write(tmp_path, OPENROUTER_TEXT + '[text.tasks.rank]\nreasoning = "high"\n'))
    assert cfg.text.reasoning is None and cfg.text_for("rank").reasoning == "high"


@pytest.mark.parametrize(
    "base_url",
    [
        "https://openrouter.ai/api/v1",
        "https://api.openai.com/v1",
        "https://generativelanguage.googleapis.com/v1beta/openai",
    ],
)
def test_reasoning_is_accepted_for_the_known_servers(tmp_path, base_url):
    for level in ("none", "minimal", "low", "medium", "high"):
        body = f'[text]\nmethod = "openai_compat"\nbase_url = "{base_url}"\nmodel = "m"\nreasoning = "{level}"\n'
        assert load_config_file(write(tmp_path, body)).text.reasoning == level


@pytest.mark.parametrize(
    ("body", "key", "words"),
    [
        (OPENROUTER_TEXT + 'reasoning = "max"\n', "text.reasoning", "one of"),
        (OPENROUTER_TEXT + "reasoning = 1\n", "text.reasoning", "string"),
        ('[text]\nreasoning = "low"\n', "text.reasoning", "claude_cli has no reasoning setting"),
        ('[text]\nmethod = "codex_cli"\nreasoning = "low"\n', "text.reasoning", "codex_cli has no reasoning setting"),
        (
            ANTHROPIC_TEXT + 'reasoning = "none"\n',
            "text.reasoning",
            "anthropic_compat takes low, medium or high, not none",
        ),
        (
            ANTHROPIC_TEXT + 'reasoning = "minimal"\n',
            "text.reasoning",
            "not minimal: the app sends only the Anthropic effort",
        ),
        (
            OPENROUTER_TEXT + '[text.tasks.radio_script]\nmethod = "anthropic_compat"\n'
            'base_url = "https://api.anthropic.com"\nmodel = "m"\nreasoning = "none"\n',
            "text.tasks.radio_script.reasoning",
            "anthropic_compat takes low, medium or high, not none",
        ),
        (
            '[text]\nmethod = "openai_compat"\nbase_url = "http://localhost:20128/v1"\nmodel = "m"\n'
            'reasoning = "low"\n',
            "text.reasoning",
            "not of localhost (9router",
        ),
        (
            '[text]\nmethod = "openai_compat"\nbase_url = "https://llm.example.com/v1"\nmodel = "m"\n'
            'reasoning = "low"\n',
            "text.reasoning",
            "not of llm.example.com",
        ),
        (
            OPENROUTER_TEXT + '[text.tasks.rank]\nmethod = "claude_cli"\nreasoning = "low"\n',
            "text.tasks.rank.reasoning",
            "claude_cli has no reasoning setting",
        ),
        (
            OPENROUTER_TEXT + '[source_finder]\nreasoning = "low"\n',
            "source_finder.reasoning",
            "unknown key",
        ),
    ],
)
def test_reasoning_is_refused_where_the_app_cannot_send_it(tmp_path, body, key, words):
    error = one_error(tmp_path, body)
    assert f": {key}: " in error and words in error, error
    if "not supported" in error:
        assert "Remove the line" in error or error.endswith("Use low"), error


def test_reasoning_is_accepted_for_anthropic_compat_at_the_effort_levels(tmp_path):
    for level in ("low", "medium", "high"):
        assert load_config_file(write(tmp_path, ANTHROPIC_TEXT + f'reasoning = "{level}"\n')).text.reasoning == level


def test_max_output_tokens_defaults_to_32000_on_anthropic_compat_only(tmp_path):
    """No table writes it: anthropic_compat gets 32000, the others 8000, a step and the finder their own method's
    default. A written value always wins and a step inherits it."""
    cfg = load_config_file(write(tmp_path, ANTHROPIC_TEXT))
    assert cfg.text.max_output_tokens == 32000 and cfg.text_for("rank").max_output_tokens == 32000
    step = '[text.tasks.rank]\nmethod = "anthropic_compat"\nbase_url = "https://api.anthropic.com"\nmodel = "m"\n'
    cfg = load_config_file(write(tmp_path, OPENROUTER_TEXT + step))
    assert cfg.text.max_output_tokens == 8000 and cfg.text_for("rank").max_output_tokens == 32000
    cfg = load_config_file(write(tmp_path, OPENROUTER_TEXT + "max_output_tokens = 8000\n" + step))
    assert cfg.text_for("rank").max_output_tokens == 8000  # written in [text]: the step inherits it
    cfg = load_config_file(write(tmp_path, OPENROUTER_TEXT + step + "max_output_tokens = 12000\n"))
    assert cfg.text_for("rank").max_output_tokens == 12000
    cfg = load_config_file(write(tmp_path, ANTHROPIC_TEXT + "max_output_tokens = 16000\n"))
    assert cfg.text.max_output_tokens == 16000 and cfg.text_for("radio_script").max_output_tokens == 16000
    step = '[text.tasks.rank]\nmethod = "openai_compat"\nbase_url = "https://openrouter.ai/api/v1"\nmodel = "m"\n'
    assert load_config_file(write(tmp_path, ANTHROPIC_TEXT + step)).text_for("rank").max_output_tokens == 8000


def test_an_anthropic_step_does_not_get_a_writing_level_it_cannot_take(tmp_path):
    """[text] on OpenRouter with "minimal", the rank step on Anthropic: not sent there, and the config warns;
    "low" is inherited as usual."""
    step = '[text.tasks.rank]\nmethod = "anthropic_compat"\nbase_url = "https://api.anthropic.com"\nmodel = "m"\n'
    cfg = load_config_file(write(tmp_path, OPENROUTER_TEXT + 'reasoning = "minimal"\n' + step))
    assert cfg.text_for("rank").reasoning is None and cfg.text_for("radio_script").reasoning == "minimal"
    assert len(cfg.warnings) == 1 and "rank: the [text] reasoning is not sent" in cfg.warnings[0]
    assert "not minimal" in cfg.warnings[0]
    cfg = load_config_file(write(tmp_path, OPENROUTER_TEXT + 'reasoning = "low"\n' + step))
    assert cfg.text_for("rank").reasoning == "low" and cfg.warnings == ()


def test_a_step_on_another_provider_does_not_get_the_writing_reasoning(tmp_path):
    """Inherited by a step whose provider has no reasoning field: not sent, and the config warns."""
    body = OPENROUTER_TEXT + 'reasoning = "low"\n[text.tasks.rank]\nmethod = "claude_cli"\n'
    body += '[text.tasks.radio_script]\nbase_url = "http://localhost:20128/v1"\napi_key_env = "NINE_KEY"\n'
    cfg = load_config_file(write(tmp_path, body))
    assert cfg.text_for("rank").reasoning is None and cfg.text_for("radio_script").reasoning is None
    assert cfg.text.reasoning == "low"
    assert len(cfg.warnings) == 2
    assert cfg.warnings[0].startswith("text.tasks.rank: the [text] reasoning is not sent for this step: claude_cli")
    assert "not of localhost" in cfg.warnings[1]
