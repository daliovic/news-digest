"""Load and check config.toml (spec section 3).

Rules:
- The path comes from `--config`, then `NEWS_DIGEST_CONFIG`, then ~/.config/news-digest/config.toml.
- Unknown keys are an error. Every error names the file and the key.
- A key value (not a key file path) in the config stops the app. Error messages never show a value from the
  file: they name the key (and the list index) instead.
- Paths expand `~`.
- A key file that group or others can read gives a warning. Key files are never opened here: only their mode
  is checked.
"""

import contextlib
import dataclasses
import datetime as dt
import ipaddress
import os
import re
import stat
import tomllib
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from news_digest import keystore
from news_digest.pipeline import gnews

ENV_CONFIG = "NEWS_DIGEST_CONFIG"
ENV_IN_CONTAINER = "NEWS_DIGEST_CONTAINER"  # "1" in the Docker image (doctor: no claude, codex or uv there)
DEFAULT_CONFIG_PATH = "~/.config/news-digest/config.toml"
DEFAULT_DATA_DIR = "~/.local/share/news-digest"
DEFAULT_MUSIC = "music/nastelbom-breaking-news-news-629327.mp3"
DEFAULT_REDDIT_SECRET_FILE = "~/.config/reddit/client-secret"
GEMINI_TTS_URL = "https://generativelanguage.googleapis.com/v1beta"  # what an empty [tts] base_url means (gemini)

TEXT_METHODS = ("claude_cli", "openai_compat", "anthropic_compat", "codex_cli")
API_TEXT_METHODS = ("openai_compat", "anthropic_compat")
# The output limit when no table sets max_output_tokens. Claude thinks before it answers on the Messages API, and the
# hidden thinking counts against max_tokens, so anthropic_compat starts higher (a radio script needs 32000).
DEFAULT_MAX_OUTPUT_TOKENS = 8000
ANTHROPIC_MAX_OUTPUT_TOKENS = 32000
DEFAULT_CLI_MODEL = "haiku"  # a Claude Code alias: the default model of the CLI methods, never of an API method
STRUCTURED_MODES = ("json_schema", "json_object", "none")
TOKEN_PARAMS = ("max_tokens", "max_completion_tokens")  # openai_compat only
REASONING_LEVELS = ("none", "minimal", "low", "medium", "high")  # [text] reasoning; absent: no reasoning field is sent
# The reasoning field of each openai_compat server whose docs we checked, by base_url host (architecture 3.5):
# "openrouter" sends OpenRouter's `reasoning: {effort}` object, "openai" the Chat Completions `reasoning_effort`
# (OpenAI, and Google's OpenAI compatibility layer). Other servers (9router, local servers) are not supported.
# anthropic_compat sends the Messages API `output_config.effort` ("anthropic", any base_url).
REASONING_FORMATS = {
    "openrouter.ai": "openrouter",
    "api.openai.com": "openai",
    "generativelanguage.googleapis.com": "openai",
}
# The levels that anthropic_compat takes: the Anthropic effort levels of REASONING_LEVELS. The app sends only the
# effort (`output_config.effort`), never a thinking setting, so "none" and "minimal" have no Anthropic equivalent.
ANTHROPIC_EFFORTS = ("low", "medium", "high")
TEXT_TASKS = ("search_plan", "rank", "extract", "radio_script")
FINDER_METHODS = ("claude_cli", "openai_compat", "anthropic_compat")  # codex_cli comes with M12
OPENROUTER_HOST = "openrouter.ai"  # the only openai_compat server whose web search tool the source finder knows
REMOTE_ACCESS_MODES = ("off", "tailscale", "login")
LOOPBACK_BINDS = ("127.0.0.1", "localhost")  # the only [server] bind values allowed outside login mode
SCRIPT_RULES = ("msa-tunisia", "plain")
TTS_PROVIDERS = ("gemini", "openai_compat")
# Default wait between section requests, per provider: the free AI Studio tier has per-minute limits, paid routes
# (OpenRouter and other OpenAI-compatible servers) need no spacing. An explicit tts.min_interval_s always wins.
DEFAULT_MIN_INTERVAL_S = {"gemini": 30.0, "openai_compat": 0.0}
PRICES_MAX_AGE_DAYS = 60  # [tts.prices] and [text.prices] older than this give a warning
# [fetch] host_min_interval_s defaults: hosts that need spacing between requests. A host in the config wins.
DEFAULT_HOST_MIN_INTERVAL_S = {gnews.HOST: gnews.MIN_INTERVAL_S}
MAX_FETCH_INTERVAL_S = 60.0
# [search] backends (spec section 11): "off", an Exa key, OpenRouter's openrouter:web_search server tool, or
# Anthropic's web_search server tool. A Gemini key alone has no search backend (Google's grounding terms forbid
# storing, mixing and crawling the results).
SEARCH_BACKENDS = ("off", "exa", "openrouter", "anthropic")
SEARCH_URLS = {
    "exa": "https://api.exa.ai",
    "openrouter": "https://openrouter.ai/api/v1",
    "anthropic": "https://api.anthropic.com",
}
MODEL_SEARCH_BACKENDS = ("openrouter", "anthropic")  # a model runs the search tool: `model` is required
# Backends that filter results by publish date (Exa's startPublishedDate). The others return evergreen pages for a
# news query, which the date check drops (live test of 2026-12-09: 1 hit in the window of 100), so their default
# news_searches is 0.
DATED_SEARCH_BACKENDS = ("exa",)
NEWS_SEARCHES_DATED = 4
COUNTRY = re.compile(r"^[A-Z]{2}$")
DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+(/[^\s?#]*)?$")
RADIO_SECTION_IDS = ("intro", "outro")  # fixed sections of the radio plan (radio/script.py)

# A key whose name says it holds a secret. `api_key_file` and `api_key_env` do not match: they end in
# `_file` and `_env`.
SECRET_KEY_NAME = re.compile(r"(^|_)(api_?key|key|token|secret|password|passwd|credentials?)$", re.IGNORECASE)
# A value that looks like an API key or token (OpenAI, Anthropic, Google, GitHub, GitLab, Slack, Groq, xAI,
# Hugging Face, Perplexity).
SECRET_PREFIXES = r"sk-|AIza|ghp_|gho_|github_pat_|glpat-|xox[abpr]-|gsk_|xai-|hf_|pplx-"
SECRET_VALUE = re.compile(rf"^\s*((?i:bearer)\s+)?({SECRET_PREFIXES})")

AREA_ID = re.compile(r"^[a-z]+(-[a-z]+)*$")
WINDOW = re.compile(r"^([1-9][0-9]*)([hd])$")
LANGUAGE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
HOST_ENTRY = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?$")
REDDIT_CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
REDDIT_USER = re.compile(r"^[A-Za-z0-9_-]{3,20}$")
HOST_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
URL = re.compile(r"^https?://[^/\s?#@]+(/[^\s?#]*)?$")
MAX_WINDOW_HOURS = 30 * 24


class ConfigError(Exception):
    """The config file is missing, cannot be parsed, or has invalid values."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("\n".join(self.errors))


@dataclass(frozen=True)
class Area:
    id: str
    title: str


@dataclass(frozen=True)
class ServerConfig:
    port: int = 8765
    local_port: int = 8766
    remote_access: str = "off"
    allowed_logins: tuple[str, ...] = ()
    hosts: tuple[str, ...] = ()
    bind: str = "127.0.0.1"  # listen address; another value only in login mode (behind a reverse proxy)
    secure_cookies: bool = True  # login mode: Secure session cookie (false only for local HTTP tests)
    trusted_proxies: tuple[str, ...] = ()  # login mode: proxies whose X-Forwarded-For gives the client IP


@dataclass(frozen=True)
class DigestConfig:
    window: str = "24h"
    window_hours: int = 24
    history_runs: int = 5
    areas: tuple[Area, ...] = ()
    per_area: int = 6  # the most stories an area section shows
    read_top: int = 8  # articles read, for the best stories of all areas
    # The `extract` task turns the pages read into key facts (spec section 11). When the file does not set it, it is
    # on only when [search] has a backend: with search off it would be one more model call per run for little gain.
    extract_facts: bool = False


@dataclass(frozen=True)
class TextPrices:
    """[text.prices]: USD per 1M tokens for openai_compat and anthropic_compat. They belong to `model`, the model
    of the table that sets them, so they are never used for another model (a run-page choice or a task override
    with its own model gives "cost unknown")."""

    checked: dt.date
    input: float  # USD per 1M input tokens
    output: float  # USD per 1M output tokens
    model: str


@dataclass(frozen=True)
class TextConfig:
    method: str = "claude_cli"
    # None: an API method with no `model` line (the defaults are Claude Code aliases, which API providers do not
    # have). The config loads, so the setup page can ask for a model; a model call refuses it (`no_model_message`).
    model: str | None = DEFAULT_CLI_MODEL
    models: tuple[str, ...] = (DEFAULT_CLI_MODEL,)
    timeout_s: int = 600
    max_input_tokens: int = 100_000
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    max_budget_usd: float = 1.0
    base_url: str | None = None
    structured: str = "json_schema"
    api_key_file: Path | None = None
    api_key_env: str | None = None
    token_param: str = "max_tokens"  # body field of the output limit (openai_compat)
    prices: TextPrices | None = None  # API methods only; claude_cli reports its own cost
    reasoning: str | None = None  # REASONING_LEVELS; openai_compat on a REASONING_FORMATS host, anthropic_compat
    # (ANTHROPIC_EFFORTS only); None: not sent
    api_key_name: str | None = None  # a saved key (keystore.py), instead of api_key_file
    api_key_saved: keystore.KeyRef | None = None  # set by parse_config from api_key_name
    # True when a table set max_output_tokens (a step or the finder inherits it). False: the method's default
    # (`default_max_output_tokens`), so an anthropic_compat step under an openai_compat [text] gets 32000.
    max_output_set: bool = False
    # A key typed in Settings for one "Test" of the form values (spec section 3, "Test before save"): set only in
    # memory for that check, never read from or written to a file, and never in a repr. It wins over the others.
    api_key_typed: str | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class RadioConfig:
    enabled: bool = False
    auto_after_digest: bool = False
    language: str = "en"
    script_rules: str = "plain"
    music: str = DEFAULT_MUSIC  # a bundled path ("music/...") or an absolute path
    section_break_s: float = 2.0
    target_minutes: int = 7
    max_sections: int = 7
    min_diacritics_ratio: float = 0.6  # msa-tunisia: share of Arabic letters that must carry a diacritic
    keep_wav_days: int = 7
    cache_days: int = 14


@dataclass(frozen=True)
class TtsPrices:
    checked: dt.date
    input: float  # USD per 1M input tokens
    output: float  # USD per 1M output tokens


@dataclass(frozen=True)
class TtsConfig:
    provider: str = "gemini"
    model: str = "gemini-3.8-flash-tts"
    voice: str = "Aoede"
    style: str = "news broadcast"
    base_url: str | None = None
    api_key_file: Path | None = None
    api_key_env: str | None = None
    daily_request_cap: int = 10
    min_interval_s: float = DEFAULT_MIN_INTERVAL_S["gemini"]  # the parser sets the provider's default
    quota_reset: str = "America/Los_Angeles"
    prices: TtsPrices | None = None
    api_key_name: str | None = None  # a saved key (keystore.py), instead of api_key_file
    api_key_saved: keystore.KeyRef | None = None  # set by parse_config from api_key_name
    # A key typed in Settings for one "Test" of the form values (spec section 3, "Test before save"): set only in
    # memory for that check, never read from or written to a file, and never in a repr. It wins over the others.
    api_key_typed: str | None = field(default=None, repr=False, compare=False)
    # [tts.fallback]: a second provider, used only when this one fails a section (spec section 7, step 5). Always
    # None on the fallback itself.
    fallback: "TtsConfig | None" = None


@dataclass(frozen=True)
class RedditConfig:
    """Reddit's OAuth API, app-only (client credentials). The secret is read only when Reddit is fetched."""

    client_id: str
    client_secret_file: Path
    client_secret_env: str | None = None
    user_agent_user: str | None = None


@dataclass(frozen=True)
class FetchConfig:
    """Spacing of feed requests to the same host (Reddit has its own, in pipeline/reddit.py)."""

    min_interval_s: float = 0.0  # every host without its own entry
    host_min_interval_s: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_HOST_MIN_INTERVAL_S))

    def interval_for(self, host: str | None) -> float:
        """The minimum seconds between the starts of two requests to `host` (a lower-case host name)."""
        return self.host_min_interval_s.get(host or "", self.min_interval_s)


def no_model_message(what: str, method: str) -> str:
    """The error of a text block with no model (see TextConfig.model). `what` names it, like "[text]"."""
    return (
        f"no model is set for {what} ({method}): choose one in Settings > AI providers (or on the setup page), "
        'or add model = "..." to the config'
    )


def _finder_text() -> TextConfig:
    return TextConfig(model="sonnet", models=("sonnet",))


@dataclass(frozen=True)
class SourceFinderConfig:
    """[source_finder]: the provider of "Find sources" (spec section 10). `text` holds the method, model, limits,
    key and prices, read like a [text] table. The model gets the provider's web search tool and nothing else."""

    text: TextConfig = field(default_factory=_finder_text)
    max_candidates: int = 10  # candidates asked from the model per job
    min_recent_items: int = 3  # items a feed needs in the last 14 days
    search_max_uses: int = 5  # web searches per call (claude_cli: extra turns; anthropic_compat: max_uses)
    search_max_results: int = 5  # results per search (OpenRouter)
    search_price_usd: float | None = None  # USD per web search, for the estimate and the cost


@dataclass(frozen=True)
class SearchConfig:
    """[search]: the web search backend of a digest run and its budget (spec section 11).

    `backend` "off" (the default) makes no search. "exa" calls Exa's /search with its own key; "openrouter" and
    "anthropic" give `model` the provider's web search server tool for one search per call (no other tool). The
    key fields work like the [text] ones. `max_searches` caps the whole run; `news_searches`, `fallback_searches`
    and `context_searches` cap each use inside it. `news_searches` defaults to `default_news_searches(backend)`."""

    backend: str = "off"
    model: str | None = None
    base_url: str | None = None  # None: SEARCH_URLS of the backend
    api_key_file: Path | None = None
    api_key_env: str | None = None
    api_key_name: str | None = None
    api_key_saved: keystore.KeyRef | None = None  # set by parse_config from api_key_name
    api_key_typed: str | None = field(default=None, repr=False, compare=False)  # Settings "Test" only
    timeout_s: int = 60
    max_searches: int = 10
    news_searches: int = 0  # parse_config: default_news_searches(backend)
    fallback_searches: int = 3
    context_searches: int = 3
    results_per_search: int = 5
    price_usd: float | None = None  # USD per search; None: the backend's known price (search.estimate)
    country: str | None = None  # ISO 3166-1 alpha-2, to localize results where the backend supports it
    blocked_domains: tuple[str, ...] = ()
    prices: TextPrices | None = None  # token prices of `model` (anthropic; OpenRouter reports its cost)

    @property
    def enabled(self) -> bool:
        return self.backend != "off"

    @property
    def url(self) -> str:
        return self.base_url or SEARCH_URLS.get(self.backend, "")


@dataclass(frozen=True)
class Config:
    path: Path
    data_dir: Path
    timezone: str
    language: str
    server: ServerConfig
    digest: DigestConfig
    text: TextConfig
    radio: RadioConfig
    tts: TtsConfig
    reddit: RedditConfig | None = None  # None: no [reddit] table, so reddit sources are skipped
    fetch: FetchConfig = field(default_factory=FetchConfig)
    text_tasks: Mapping[str, TextConfig] = field(default_factory=dict)
    source_finder: SourceFinderConfig = field(default_factory=SourceFinderConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    warnings: tuple[str, ...] = ()

    def text_for(self, task: str) -> TextConfig:
        """The text config for one task: [text] with the [text.tasks.<task>] override applied."""
        if task not in TEXT_TASKS:
            raise ValueError(f"unknown text task: {task}")
        return self.text_tasks.get(task, self.text)


DEFAULT_AREAS = (
    Area("money", "Money & banks"),
    Area("security", "Security & privacy"),
    Area("work", "Work & tech stack"),
    Area("life", "Daily life"),
)

TOP_KEYS = {
    "data_dir",
    "timezone",
    "language",
    "server",
    "digest",
    "text",
    "radio",
    "tts",
    "reddit",
    "fetch",
    "source_finder",
    "search",
}
SERVER_KEYS = {
    "port",
    "local_port",
    "remote_access",
    "allowed_logins",
    "hosts",
    "bind",
    "secure_cookies",
    "trusted_proxies",
}
DIGEST_KEYS = {"window", "history_runs", "areas", "per_area", "read_top", "extract_facts"}
AREA_KEYS = {"id", "title"}
TEXT_KEYS = {
    "method",
    "model",
    "models",
    "timeout_s",
    "max_input_tokens",
    "max_output_tokens",
    "max_budget_usd",
    "base_url",
    "structured",
    "api_key_file",
    "api_key_env",
    "api_key_name",
    "token_param",
    "reasoning",
    "prices",
    "tasks",
}
TASK_KEYS = TEXT_KEYS - {"tasks"}
RADIO_KEYS = {
    "enabled",
    "auto_after_digest",
    "language",
    "script_rules",
    "music",
    "section_break_s",
    "target_minutes",
    "max_sections",
    "min_diacritics_ratio",
    "keep_wav_days",
    "cache_days",
}
TTS_KEYS = {
    "provider",
    "model",
    "voice",
    "style",
    "base_url",
    "api_key_file",
    "api_key_env",
    "api_key_name",
    "daily_request_cap",
    "min_interval_s",
    "quota_reset",
    "prices",
    "fallback",
}
TTS_FALLBACK_KEYS = TTS_KEYS - {"fallback"}
PRICE_KEYS = {"checked", "input", "output"}
REDDIT_KEYS = {"client_id", "client_secret_file", "client_secret_env", "user_agent_user"}
FETCH_KEYS = {"min_interval_s", "host_min_interval_s"}
SEARCH_KEYS = {
    "backend",
    "model",
    "base_url",
    "api_key_file",
    "api_key_env",
    "api_key_name",
    "timeout_s",
    "max_searches",
    "news_searches",
    "fallback_searches",
    "context_searches",
    "results_per_search",
    "price_usd",
    "country",
    "blocked_domains",
    "prices",
}
FINDER_KEYS = {"max_candidates", "min_recent_items", "search_max_uses", "search_max_results", "search_price_usd"}

_MISSING = object()


def resolve_config_path(cli_value: str | None = None, environ: Mapping[str, str] | None = None) -> Path:
    """`--config`, then $NEWS_DIGEST_CONFIG, then the default path, with `~` expanded."""
    env = os.environ if environ is None else environ
    raw = cli_value or env.get(ENV_CONFIG) or DEFAULT_CONFIG_PATH
    try:
        return Path(raw).expanduser()
    except RuntimeError as e:  # no home directory to expand `~`
        raise ConfigError([f"{raw}: cannot expand ~ ({e})"]) from e


def load_config(cli_value: str | None = None, environ: Mapping[str, str] | None = None) -> Config:
    """Find, read and check the config file. Raises ConfigError with every problem found."""
    return load_config_file(resolve_config_path(cli_value, environ))


def load_config_file(path: Path) -> Config:
    try:
        raw_bytes = path.read_bytes()
    except FileNotFoundError:
        raise ConfigError([f"{path}: config file not found (create one with `news-digest init`)"]) from None
    except OSError as e:
        raise ConfigError([f"{path}: cannot read config file ({e.strerror})"]) from None
    try:
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except UnicodeDecodeError:
        raise ConfigError([f"{path}: config file is not valid UTF-8"]) from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError([f"{path}: invalid TOML ({e})"]) from None
    return parse_config(data, path)


def parse_config(data: Mapping[str, Any], path: Path) -> Config:
    """Check a parsed TOML document. `path` is used in messages and as Config.path."""
    secrets = find_secrets(data)
    if secrets:
        raise ConfigError(
            [
                f"{path}: {key}: key values are not allowed in config; enter the key in Settings > AI providers (saved "
                "encrypted), put it in a file (mode 600) and set api_key_file, or name an environment variable with "
                "api_key_env"
                for key in secrets
            ]
        )
    c = _Checker(path)
    c.unknown_keys(data, TOP_KEYS, "")
    language = c.get(data, "language", "", "str", "en", check=_check_language)
    tz_value = c.get(data, "timezone", "", "str", None, check=_check_timezone)
    timezone = tz_value if tz_value is not None else system_timezone()
    data_dir = c.path(data, "data_dir", "", None) or _expand_default(DEFAULT_DATA_DIR, c)

    server = _parse_server(c, c.table(data, "server", ""))
    search = _parse_search(c, c.table(data, "search", ""))
    digest = _parse_digest(c, c.table(data, "digest", ""), search_on=search.enabled)
    text_table = c.table(data, "text", "")
    text = _parse_text(c, text_table, "text.", TextConfig(), top=True)
    tasks: dict[str, TextConfig] = {}
    tasks_table = c.table(text_table, "tasks", "text.")
    for task, override in tasks_table.items():
        key = f"text.tasks.{task}"
        if task not in TEXT_TASKS:
            c.error(key, f"unknown task (known: {', '.join(TEXT_TASKS)})")
            continue
        if not isinstance(override, dict):
            c.error(key, "must be a table")
            continue
        tasks[task] = _parse_text(c, override, key + ".", text, top=False)
    radio = _parse_radio(c, c.table(data, "radio", ""), language)
    tts = _parse_tts(c, c.table(data, "tts", ""))
    reddit = None
    if "reddit" in data:
        reddit_table = c.table(data, "reddit", "")
        reddit = _parse_reddit(c, reddit_table) if isinstance(data["reddit"], dict) else None
    fetch = _parse_fetch(c, c.table(data, "fetch", ""))
    finder = _parse_source_finder(c, c.table(data, "source_finder", ""))

    if c.errors:
        raise ConfigError(c.errors)
    keys = _KeyBinder(data_dir, path)
    text = keys.text(text)
    tasks = {task: keys.text(tc) for task, tc in tasks.items()}
    tts = keys.tts(tts)
    finder = dataclasses.replace(finder, text=keys.text(finder.text))
    search = keys.search(search)
    key_files = [("text.api_key_file", text.api_key_file), ("tts.api_key_file", tts.api_key_file)]
    if tts.fallback is not None:
        key_files.append(("tts.fallback.api_key_file", tts.fallback.api_key_file))
    key_files += [(f"text.tasks.{t}.api_key_file", tc.api_key_file) for t, tc in tasks.items()]
    key_files.append(("source_finder.api_key_file", finder.text.api_key_file))
    key_files.append(("search.api_key_file", search.api_key_file))
    if reddit is not None:
        key_files.append(("reddit.client_secret_file", reddit.client_secret_file))
    warnings = _key_file_warnings(path, key_files)
    for task, tc in tasks.items():
        if text.reasoning is not None and tc.reasoning is None:
            warnings.append(
                f"text.tasks.{task}: the [text] reasoning is not sent for this step: "
                f"{reasoning_refused(tc.method, tc.base_url, text.reasoning)}"
            )
    return Config(
        path=path,
        data_dir=data_dir,
        timezone=timezone,
        language=language,
        server=server,
        digest=digest,
        text=text,
        radio=radio,
        tts=tts,
        reddit=reddit,
        fetch=fetch,
        text_tasks=tasks,
        source_finder=finder,
        search=search,
        warnings=tuple(warnings),
    )


def find_secrets(data: Any, prefix: str = "") -> list[str]:
    """Dotted names of every key that holds, or looks like it holds, a secret value."""
    found: list[str] = []
    if isinstance(data, dict):
        for k, v in data.items():
            key = f"{prefix}{k}"
            if SECRET_KEY_NAME.search(str(k)) and not isinstance(v, dict):
                found.append(key)
            else:
                found += find_secrets(v, key + ".")
    elif isinstance(data, list):
        for i, v in enumerate(data):
            found += find_secrets(v, f"{prefix[:-1]}[{i}].")
    elif isinstance(data, str) and SECRET_VALUE.match(data):
        found.append(prefix[:-1])
    return found


def system_timezone() -> str:
    """The IANA name of the system time zone, or "UTC" when it cannot be found."""
    candidates = []
    tz_env = os.environ.get("TZ", "").lstrip(":")
    if tz_env:
        candidates.append(tz_env)
    with contextlib.suppress(OSError):
        candidates.append(Path("/etc/timezone").read_text(encoding="utf-8").strip())
    try:
        target = os.readlink("/etc/localtime")
        if "zoneinfo/" in target:
            candidates.append(target.split("zoneinfo/", 1)[1])
    except OSError:
        pass
    for name in candidates:
        if name and _check_timezone(name) is None:
            return name
    return "UTC"


def ensure_data_dir(cfg: Config) -> Path:
    """Create the data folder and its fixed sub-folders (mode 700 for new folders).

    `mkdir(parents=True)` gives the mode only to the last folder, so each sub-folder is made on its own.
    """
    cfg.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for sub in ("runs", "cache", "cache/tts", "finder"):
        (cfg.data_dir / sub).mkdir(mode=0o700, exist_ok=True)
    return cfg.data_dir


# --- sections ---------------------------------------------------------------------------------------


def _parse_server(c: "_Checker", t: dict) -> ServerConfig:
    p = "server."
    c.unknown_keys(t, SERVER_KEYS, p)
    port = c.get(t, "port", p, "int", 8765, check=_check_port)
    local_port = c.get(t, "local_port", p, "int", port + 1 if port < 65535 else port - 1, check=_check_port)
    remote_access = c.get(t, "remote_access", p, "str", "off", check=_enum(REMOTE_ACCESS_MODES))
    # local_port is the second listener of tailscale mode only (spec section 3), so "off" and "login" modes never
    # open it.
    if remote_access == "tailscale" and local_port == port:
        c.error(p + "local_port", "must differ from server.port in tailscale mode")
    logins = c.get(t, "allowed_logins", p, "list[str]", [], check=_check_non_empty_items)
    hosts = c.get(t, "hosts", p, "list[str]", [])
    for i, host in enumerate(hosts):
        if not _is_host_entry(host):
            c.error(f"{p}hosts[{i}]", "is not a host entry like name or name:port")
    bind = c.get(t, "bind", p, "str", "127.0.0.1", check=_check_bind)
    # Listening on another address is for a container or a VPS behind a reverse proxy: only the login mode has a
    # login of its own there (architecture section 7). "off" and "tailscale" stay on 127.0.0.1.
    if bind not in LOOPBACK_BINDS and remote_access != "login":
        c.error(p + "bind", 'may differ from 127.0.0.1 or localhost only when remote_access is "login"')
    secure_cookies = c.get(t, "secure_cookies", p, "bool", True)
    proxies = c.get(t, "trusted_proxies", p, "list[str]", [])
    for i, proxy in enumerate(proxies):
        if not _is_network(proxy):
            c.error(f"{p}trusted_proxies[{i}]", "is not an IP address or network like 10.0.0.5 or 172.16.0.0/12")
    return ServerConfig(
        port,
        local_port,
        remote_access,
        tuple(logins),
        tuple(hosts),
        bind=bind,
        secure_cookies=secure_cookies,
        trusted_proxies=tuple(proxies),
    )


def _parse_digest(c: "_Checker", t: dict, *, search_on: bool) -> DigestConfig:
    """[digest]. `search_on`: [search] has a backend (the default of extract_facts)."""
    p = "digest."
    c.unknown_keys(t, DIGEST_KEYS, p)
    window = c.get(t, "window", p, "str", "24h", check=check_window)
    hours = window_hours(window) if check_window(window) is None else 24
    history_runs = c.get(t, "history_runs", p, "int", 5, check=_int_range(0, 100))
    areas = DEFAULT_AREAS
    raw_areas = t.get("areas", _MISSING)
    if raw_areas is not _MISSING:
        areas = _parse_areas(c, raw_areas)
    per_area = c.get(t, "per_area", p, "int", 6, check=_int_range(1, 20))
    read_top = c.get(t, "read_top", p, "int", 8, check=_int_range(0, 20))
    extract = c.get(t, "extract_facts", p, "bool", search_on)
    return DigestConfig(window, hours, history_runs, areas, per_area, read_top, extract)


def _parse_areas(c: "_Checker", raw: Any) -> tuple[Area, ...]:
    key = "digest.areas"
    if not isinstance(raw, list) or not raw:
        c.error(key, "must be a non-empty list of { id, title } tables")
        return DEFAULT_AREAS
    areas, seen = [], set()
    for i, a in enumerate(raw):
        k = f"{key}[{i}]"
        if not isinstance(a, dict):
            c.error(k, "must be a table { id, title }")
            continue
        c.unknown_keys(a, AREA_KEYS, k + ".")
        area_id = c.get(a, "id", k + ".", "str", _MISSING, check=_check_area_id)
        title = c.get(a, "title", k + ".", "str", _MISSING, check=_check_title)
        if area_id is _MISSING or title is _MISSING:
            continue
        if area_id in seen:
            c.error(k + ".id", "repeats the id of an earlier area")
        seen.add(area_id)
        areas.append(Area(area_id, title))
    return tuple(areas)


def _parse_text(c: "_Checker", t: dict, p: str, base: TextConfig, *, top: bool) -> TextConfig:
    c.unknown_keys(t, TEXT_KEYS if top else TASK_KEYS, p)
    method = c.get(t, "method", p, "str", base.method, check=_enum(TEXT_METHODS))
    model: str | None
    if "model" in t:
        model = c.get(t, "model", p, "str", base.model, check=_check_non_empty)
    elif method in API_TEXT_METHODS and base.method not in API_TEXT_METHODS:
        model = None  # never send the default Claude Code alias to an API provider
    elif method not in API_TEXT_METHODS and base.model is None:
        model = DEFAULT_CLI_MODEL  # a CLI task or finder under an API [text] that has no model yet
    else:
        model = base.model
    models = base.models
    if model is None and top and "models" in t:
        c.error(p + "model", "is required when models is set (the run page offers models, and a run needs a default)")
    elif model is None:
        models = ()  # no model, so no choices either (the base ones are Claude Code aliases)
    elif top:
        models = tuple(c.get(t, "models", p, "list[str]", [model], check=_check_models))
        if model is not None and model not in models:
            c.error(p + "model", "is not in text.models")
    elif "models" in t:
        models = tuple(c.get(t, "models", p, "list[str]", list(base.models), check=_check_models))
    timeout_s = c.get(t, "timeout_s", p, "int", base.timeout_s, check=_int_range(1, 24 * 3600))
    max_in = c.get(t, "max_input_tokens", p, "int", base.max_input_tokens, check=_int_range(1000, 10_000_000))
    max_out_base = base.max_output_tokens if base.max_output_set else default_max_output_tokens(method)
    max_out = c.get(t, "max_output_tokens", p, "int", max_out_base, check=_int_range(1, 1_000_000))
    budget = c.get(t, "max_budget_usd", p, "float", base.max_budget_usd, check=_float_range(0.0, 1000.0, True))
    base_url = c.get(t, "base_url", p, "str", base.base_url, check=_check_url)
    structured = c.get(t, "structured", p, "str", base.structured, check=_enum(STRUCTURED_MODES))
    key_file, key_name = _key_source(c, t, p, base.api_key_file, base.api_key_name)
    key_env = c.get(t, "api_key_env", p, "str", base.api_key_env, check=_check_env_name)
    token_param = c.get(t, "token_param", p, "str", base.token_param, check=_enum(TOKEN_PARAMS))
    if base_url is not None:
        base_url = base_url.rstrip("/")
    reasoning = c.get(t, "reasoning", p, "str", base.reasoning, check=_enum(REASONING_LEVELS))
    why = reasoning_refused(method, base_url, reasoning) if reasoning in REASONING_LEVELS else None
    if why is not None:
        if "reasoning" in t:
            c.error(p + "reasoning", f"is not supported here: {why}")
        reasoning = None  # inherited from [text] by a step whose provider cannot send this level
    if method in API_TEXT_METHODS and not base_url and "base_url" not in t:
        c.error(p + "base_url", f"is required when method is {method!r}")
    if method == "anthropic_compat" and base_url and base_url.endswith("/v1"):
        c.error(p + "base_url", "must not end with /v1 for anthropic_compat (the app adds /v1/messages)")
    prices = base.prices  # a task without its own table keeps [text.prices], still bound to the [text] model
    if "prices" in t:
        found = _parse_prices(c, t, p)
        prices = TextPrices(*found, model=model) if found and isinstance(model, str) else None
    return TextConfig(
        method,
        model,
        models,
        timeout_s,
        max_in,
        max_out,
        float(budget),
        base_url,
        structured,
        key_file,
        key_env,
        token_param,
        prices,
        reasoning,
        api_key_name=key_name,
        max_output_set=base.max_output_set or "max_output_tokens" in t,
    )


def default_max_output_tokens(method: str) -> int:
    """max_output_tokens when no table sets it: higher for anthropic_compat (see ANTHROPIC_MAX_OUTPUT_TOKENS)."""
    return ANTHROPIC_MAX_OUTPUT_TOKENS if method == "anthropic_compat" else DEFAULT_MAX_OUTPUT_TOKENS


def reasoning_format(method: str, base_url: str | None) -> str | None:
    """How a table sends `reasoning` (a REASONING_FORMATS value, or "anthropic"), or None when it cannot:
    openai_compat on a server whose reasoning field we know, and anthropic_compat."""
    if method == "anthropic_compat":
        return "anthropic"
    if method != "openai_compat" or not base_url:
        return None
    return REASONING_FORMATS.get(_url_host(base_url))


def reasoning_refused(method: str, base_url: str | None, level: str) -> str | None:
    """Why a table cannot send `reasoning = level` (for the config error and warning), or None when it can."""
    if method in ("claude_cli", "codex_cli"):
        return f"{method} has no reasoning setting in this app (the CLI picks its own). Remove the line"
    if method == "anthropic_compat":
        if level in ANTHROPIC_EFFORTS:
            return None
        return (
            f"anthropic_compat takes low, medium or high, not {level}: the app sends only the Anthropic effort "
            "(low, medium or high), never a thinking setting. Use low"
        )
    if reasoning_format(method, base_url) is not None:
        return None
    host = _url_host(base_url) if base_url else ""
    return (
        f"the app knows the reasoning field of OpenRouter, OpenAI and Google Gemini only, not of "
        f"{host or 'this server'} (9router and other servers could refuse or ignore a guess). Remove the line"
    )


def _key_source(
    c: "_Checker", t: dict, p: str, base_file: Path | None, base_name: str | None
) -> tuple[Path | None, str | None]:
    """`api_key_file` and `api_key_name` of one table (one of them, or neither). A table that sets one does not
    take the other from the table it inherits from (a task from [text])."""
    if "api_key_file" in t and "api_key_name" in t:
        c.error(p + "api_key_name", "and api_key_file cannot both be set: use the saved key or the key file")
    key_file = c.path(t, "api_key_file", p, None if "api_key_name" in t else base_file)
    name = c.get(t, "api_key_name", p, "str", None if "api_key_file" in t else base_name, check=_check_key_name)
    return key_file, name


class _KeyBinder:
    """Sets `api_key_saved` of the tables that name a saved key: the store in the data folder, the default master
    key next to the config, and the server this table sends its key to."""

    def __init__(self, data_dir: Path, config_path: Path):
        self.store = keystore.store_path(data_dir)
        self.master = keystore.default_master_path(config_path)

    def _ref(self, name: str | None, url: str | None) -> keystore.KeyRef | None:
        if name is None:
            return None
        return keystore.KeyRef(name, self.store, self.master, keystore.server_of(url))

    def text(self, tc: TextConfig) -> TextConfig:
        return dataclasses.replace(tc, api_key_saved=self._ref(tc.api_key_name, tc.base_url))

    def search(self, s: "SearchConfig") -> "SearchConfig":
        return dataclasses.replace(s, api_key_saved=self._ref(s.api_key_name, s.url or None))

    def tts(self, t: TtsConfig) -> TtsConfig:
        url = t.base_url or (GEMINI_TTS_URL if t.provider == "gemini" else None)
        fallback = self.tts(t.fallback) if t.fallback is not None else None
        return dataclasses.replace(t, api_key_saved=self._ref(t.api_key_name, url), fallback=fallback)


def _parse_radio(c: "_Checker", t: dict, language: str) -> RadioConfig:
    p = "radio."
    c.unknown_keys(t, RADIO_KEYS, p)
    d = RadioConfig()
    radio_language = c.get(t, "language", p, "str", language, check=_check_language)
    script_rules = c.get(t, "script_rules", p, "str", d.script_rules, check=_enum(SCRIPT_RULES))
    if script_rules == "msa-tunisia" and isinstance(radio_language, str) and radio_language.split("-")[0] != "ar":
        c.error(p + "script_rules", 'msa-tunisia writes Arabic, so it needs radio.language = "ar"')
    return RadioConfig(
        enabled=c.get(t, "enabled", p, "bool", d.enabled),
        auto_after_digest=c.get(t, "auto_after_digest", p, "bool", d.auto_after_digest),
        language=radio_language,
        script_rules=script_rules,
        music=c.music(t, "music", p, d.music),
        section_break_s=float(
            c.get(t, "section_break_s", p, "float", d.section_break_s, check=_float_range(0.0, 10.0))
        ),
        target_minutes=c.get(t, "target_minutes", p, "int", d.target_minutes, check=_int_range(1, 60)),
        max_sections=c.get(t, "max_sections", p, "int", d.max_sections, check=_int_range(3, 20)),
        min_diacritics_ratio=float(
            c.get(t, "min_diacritics_ratio", p, "float", d.min_diacritics_ratio, check=_float_range(0.0, 1.0))
        ),
        keep_wav_days=c.get(t, "keep_wav_days", p, "int", d.keep_wav_days, check=_int_range(0, 3650)),
        cache_days=c.get(t, "cache_days", p, "int", d.cache_days, check=_int_range(0, 3650)),
    )


def _parse_tts(c: "_Checker", t: dict) -> TtsConfig:
    p = "tts."
    c.unknown_keys(t, TTS_KEYS, p)
    tts = _parse_tts_table(c, t, p, TtsConfig())
    if "fallback" not in t:
        return tts
    table = c.table(t, "fallback", p)
    if not isinstance(t["fallback"], dict):
        return tts  # c.table reported it
    return dataclasses.replace(tts, fallback=_parse_tts_fallback(c, table, tts))


def _parse_tts_fallback(c: "_Checker", t: dict, main: TtsConfig) -> TtsConfig:
    """[tts.fallback]: the [tts] keys except `fallback`, checked the same way (spec section 3).

    `provider` and `model` are required (the main model name rarely works on another provider). `voice` and
    `style` default to the [tts] values, so the episode sounds the same. The fallback may not use the provider
    and model of [tts]: the local count is kept per provider and model, so both would share one counter.
    """
    p = "tts.fallback."
    c.unknown_keys(t, TTS_FALLBACK_KEYS, p)
    for name in ("provider", "model"):
        if name not in t:
            c.error(p + name, "is required")
    fallback = _parse_tts_table(c, t, p, TtsConfig(voice=main.voice, style=main.style))
    if "provider" in t and "model" in t and (fallback.provider, fallback.model) == (main.provider, main.model):
        c.error(p + "model", "must differ from [tts] (another provider or model): each has its own local count")
    return fallback


def _parse_tts_table(c: "_Checker", t: dict, p: str, d: TtsConfig) -> TtsConfig:
    """The keys shared by [tts] and [tts.fallback]; `d` gives the defaults."""
    provider = c.get(t, "provider", p, "str", d.provider, check=_enum(TTS_PROVIDERS))
    base_url = c.get(t, "base_url", p, "str", None, check=_check_url)
    if base_url is not None:
        base_url = base_url.rstrip("/")
    if provider == "openai_compat" and not base_url and "base_url" not in t:
        c.error(p + "base_url", "is required when provider is 'openai_compat'")
    default_reset = "America/Los_Angeles" if provider == "gemini" else "UTC"
    key_file, key_name = _key_source(c, t, p, None, None)
    prices = None
    if "prices" in t:
        found = _parse_prices(c, t, p)
        prices = TtsPrices(*found) if found else None
    return TtsConfig(
        provider=provider,
        model=c.get(t, "model", p, "str", d.model, check=_check_non_empty),
        voice=c.get(t, "voice", p, "str", d.voice, check=_check_non_empty),
        style=c.get(t, "style", p, "str", d.style),
        base_url=base_url,
        api_key_file=key_file,
        api_key_name=key_name,
        api_key_env=c.get(t, "api_key_env", p, "str", None, check=_check_env_name),
        daily_request_cap=c.get(t, "daily_request_cap", p, "int", d.daily_request_cap, check=_int_range(1, 100_000)),
        min_interval_s=float(
            c.get(
                t,
                "min_interval_s",
                p,
                "float",
                DEFAULT_MIN_INTERVAL_S.get(provider, d.min_interval_s),
                check=_float_range(0.0, 3600.0),
            )
        ),
        quota_reset=c.get(t, "quota_reset", p, "str", default_reset, check=_check_timezone),
        prices=prices,
    )


def _parse_reddit(c: "_Checker", t: dict) -> RedditConfig | None:
    p = "reddit."
    c.unknown_keys(t, REDDIT_KEYS, p)
    client_id = c.get(t, "client_id", p, "str", _MISSING, check=_check_reddit_client_id)
    secret_file = c.path(t, "client_secret_file", p, None) or _expand_default(
        DEFAULT_REDDIT_SECRET_FILE, c, p + "client_secret_file"
    )
    secret_env = c.get(t, "client_secret_env", p, "str", None, check=_check_env_name)
    user = c.get(t, "user_agent_user", p, "str", None, check=_check_reddit_user)
    if client_id is _MISSING:
        return None
    return RedditConfig(client_id, secret_file, secret_env, user)


def _parse_fetch(c: "_Checker", t: dict) -> FetchConfig:
    p = "fetch."
    c.unknown_keys(t, FETCH_KEYS, p)
    seconds = _float_range(0.0, MAX_FETCH_INTERVAL_S)
    default = float(c.get(t, "min_interval_s", p, "float", 0.0, check=seconds))
    hosts = dict(DEFAULT_HOST_MIN_INTERVAL_S)
    for host, value in c.table(t, "host_min_interval_s", p).items():
        key = f'{p}host_min_interval_s."{host}"'
        if not HOST_NAME.match(host):
            c.error(key, "must be a host name in lower case, like news.google.com (no scheme, port or path)")
            continue
        problem = seconds(value) if _is_kind(value, "float") else f"must be {_KIND_NAMES['float']}"
        if problem:
            c.error(key, problem)
            continue
        hosts[host] = float(value)
    return FetchConfig(default, hosts)


def _parse_source_finder(c: "_Checker", t: dict) -> SourceFinderConfig:
    """[source_finder]: the [text] keys (but `models`) for the provider, plus the finder's own keys."""
    p = "source_finder."
    d = SourceFinderConfig()
    if "models" in t:
        c.error(p + "models", "unknown key (the source finder uses one model: set model)")
    if "reasoning" in t:
        c.error(p + "reasoning", "unknown key (reasoning is a setting of the [text] steps only)")
    text_part = {k: v for k, v in t.items() if k not in FINDER_KEYS and k not in ("models", "reasoning")}
    text = _parse_text(c, text_part, p, d.text, top=False)
    if isinstance(text.model, str):
        text = replace(text, models=(text.model,))
    if "method" in t and text.method not in FINDER_METHODS:
        c.error(p + "method", f"must be one of: {', '.join(FINDER_METHODS)} (codex_cli comes later)")
    if text.method == "openai_compat" and text.base_url and _url_host(text.base_url) != OPENROUTER_HOST:
        c.error(
            p + "base_url",
            "must be an OpenRouter URL (https://openrouter.ai/api/v1): web search for openai_compat uses "
            "OpenRouter's openrouter:web_search tool",
        )
    if text.method == "anthropic_compat":
        # Web search always returns citations, and the Messages API refuses citations together with
        # output_config.format (400): the answer is JSON text, checked by the app. An unset key means "none".
        if t.get("structured") == "json_schema":
            c.error(
                p + "structured",
                'must be "none" for anthropic_compat: web search adds citations, which the API refuses with '
                "json_schema output (the app checks the JSON answer itself)",
            )
        elif "structured" not in t:
            text = replace(text, structured="none")
    price = c.get(t, "search_price_usd", p, "float", None, check=_float_range(0.0, 100.0))
    return SourceFinderConfig(
        text=text,
        max_candidates=c.get(t, "max_candidates", p, "int", d.max_candidates, check=_int_range(1, 20)),
        min_recent_items=c.get(t, "min_recent_items", p, "int", d.min_recent_items, check=_int_range(1, 50)),
        search_max_uses=c.get(t, "search_max_uses", p, "int", d.search_max_uses, check=_int_range(1, 20)),
        search_max_results=c.get(t, "search_max_results", p, "int", d.search_max_results, check=_int_range(1, 25)),
        search_price_usd=float(price) if price is not None else None,
    )


def _parse_search(c: "_Checker", t: dict) -> SearchConfig:
    """[search] (spec section 11): the backend, its model and key, and the run's search budget."""
    p = "search."
    d = SearchConfig()
    c.unknown_keys(t, SEARCH_KEYS, p)
    backend = c.get(t, "backend", p, "str", d.backend, check=_enum(SEARCH_BACKENDS))
    model = c.get(t, "model", p, "str", None, check=_check_non_empty)
    if backend in MODEL_SEARCH_BACKENDS and model is None:
        c.error(p + "model", f"is required when backend is {backend!r} (the model that runs the search tool)")
    if backend in ("off", "exa") and model is not None:
        c.error(p + "model", f"is not used when backend is {backend!r}: remove the line")
    base_url = c.get(t, "base_url", p, "str", None, check=_check_url)
    if base_url is not None:
        base_url = base_url.rstrip("/")
        if backend == "openrouter" and _url_host(base_url) != OPENROUTER_HOST:
            c.error(p + "base_url", "must be an OpenRouter URL (https://openrouter.ai/api/v1) for backend openrouter")
        if backend == "anthropic" and base_url.endswith("/v1"):
            c.error(p + "base_url", "must not end with /v1 (the app adds /v1/messages)")
    key_file, key_name = _key_source(c, t, p, None, None)
    key_env = c.get(t, "api_key_env", p, "str", None, check=_check_env_name)
    timeout_s = c.get(t, "timeout_s", p, "int", d.timeout_s, check=_int_range(5, 600))
    total = c.get(t, "max_searches", p, "int", d.max_searches, check=_int_range(0, 50))
    news = c.get(t, "news_searches", p, "int", default_news_searches(backend), check=_int_range(0, 20))
    fallback = c.get(t, "fallback_searches", p, "int", d.fallback_searches, check=_int_range(0, 20))
    context = c.get(t, "context_searches", p, "int", d.context_searches, check=_int_range(0, 20))
    results = c.get(t, "results_per_search", p, "int", d.results_per_search, check=_int_range(1, 10))
    price = c.get(t, "price_usd", p, "float", None, check=_float_range(0.0, 10.0))
    country = c.get(t, "country", p, "str", None, check=_check_country)
    domains = c.get(t, "blocked_domains", p, "list[str]", [])
    for i, domain in enumerate(domains):
        if not DOMAIN.match(domain):
            c.error(f"{p}blocked_domains[{i}]", "must be a bare domain like example.com (no scheme)")
    prices = None
    if "prices" in t:
        found = _parse_prices(c, t, p)
        prices = TextPrices(*found, model=model) if found and isinstance(model, str) else None
    return SearchConfig(
        backend=backend,
        model=model,
        base_url=base_url,
        api_key_file=key_file,
        api_key_env=key_env,
        api_key_name=key_name,
        timeout_s=timeout_s,
        max_searches=total,
        news_searches=news,
        fallback_searches=fallback,
        context_searches=context,
        results_per_search=results,
        price_usd=float(price) if price is not None else None,
        country=country,
        blocked_domains=tuple(domains),
        prices=prices,
    )


def default_news_searches(backend: str) -> int:
    """NEWS_SEARCHES_DATED for a backend with a date filter, else 0 (DATED_SEARCH_BACKENDS)."""
    return NEWS_SEARCHES_DATED if backend in DATED_SEARCH_BACKENDS else 0


def _check_country(value: str) -> str | None:
    return None if COUNTRY.match(value) else "must be a two-letter country code in capitals, like FR"


def _url_host(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def _parse_prices(c: "_Checker", parent: dict, prefix: str) -> tuple[dt.date, float, float] | None:
    """The `prices` table of `parent` (`checked`, `input`, `output`), for [tts.prices] and [text.prices]."""
    if not isinstance(parent["prices"], dict):
        c.table(parent, "prices", prefix)  # reports "must be a table" once
        return None
    t, p = parent["prices"], prefix + "prices."
    c.unknown_keys(t, PRICE_KEYS, p)
    checked = t.get("checked", _MISSING)
    day: dt.date | None = None
    if checked is _MISSING:
        c.error(p + "checked", "is required (the date the prices were checked, YYYY-MM-DD)")
    elif isinstance(checked, dt.date) and not isinstance(checked, dt.datetime):
        day = checked
    elif isinstance(checked, str):
        try:
            day = dt.date.fromisoformat(checked)
        except ValueError:
            c.error(p + "checked", "must be a date as YYYY-MM-DD")
    else:
        c.error(p + "checked", "must be a date as YYYY-MM-DD")
    price_in = c.get(t, "input", p, "float", _MISSING, check=_float_range(0.0, 10_000.0))
    price_out = c.get(t, "output", p, "float", _MISSING, check=_float_range(0.0, 10_000.0))
    if day is None or price_in is _MISSING or price_out is _MISSING:
        return None
    return day, float(price_in), float(price_out)


def _expand_default(raw: str, c: "_Checker", key: str = "data_dir") -> Path:
    try:
        return Path(raw).expanduser()
    except RuntimeError:
        c.error(key, f"cannot expand the default {raw} (no home directory)")
        return Path(raw)


def _key_file_warnings(config_path: Path, key_files: list[tuple[str, Path | None]]) -> list[str]:
    warnings, seen = [], set()
    for key, path in key_files:
        if path is None or path in seen:
            continue
        seen.add(path)
        try:
            mode = path.stat().st_mode
        except OSError:
            continue  # a missing key file is reported by `news-digest doctor`
        if mode & (stat.S_IRGRP | stat.S_IROTH):
            warnings.append(
                f"{config_path}: {key}: key file {path} can be read by group or others "
                f"(mode {stat.S_IMODE(mode):03o}); run: chmod 600 {path}"
            )
    return warnings


# --- checker ------------------------------------------------------------------------------------------


class _Checker:
    """Collects errors as "<file>: <dotted.key>: <message>"."""

    def __init__(self, path: Path):
        self.path_name = str(path)
        self.errors: list[str] = []

    def error(self, key: str, message: str) -> None:
        self.errors.append(f"{self.path_name}: {key}: {message}")

    def unknown_keys(self, table: Mapping[str, Any], known: set[str], prefix: str) -> None:
        for k in table:
            if k not in known:
                self.error(f"{prefix}{k}", "unknown key")

    def table(self, parent: Mapping[str, Any], name: str, prefix: str) -> dict:
        value = parent.get(name, {})
        if not isinstance(value, dict):
            self.error(prefix + name, "must be a table")
            return {}
        return value

    def get(
        self,
        table: Mapping[str, Any],
        name: str,
        prefix: str,
        kind: str,
        default: Any,
        check: Callable[[Any], str | None] | None = None,
    ) -> Any:
        key = prefix + name
        if name not in table:
            if default is _MISSING:
                self.error(key, "is required")
            return default
        value = table[name]
        if not _is_kind(value, kind):
            self.error(key, f"must be {_KIND_NAMES[kind]}")
            return default
        if check is not None:
            problem = check(value)
            if problem:
                self.error(key, problem)
                return default
        return value

    def path(self, table: Mapping[str, Any], name: str, prefix: str, default: Path | None) -> Path | None:
        """An absolute path, or one that starts with `~`, returned with `~` expanded."""
        if name not in table:
            return default
        key = prefix + name
        raw = self.get(table, name, prefix, "str", _MISSING)
        if raw is _MISSING:
            return default
        expanded = self._expand(key, raw)
        if expanded is None:
            return default
        if not expanded.is_absolute():
            self.error(key, "must be an absolute path or start with ~")
            return default
        return expanded

    def music(self, table: Mapping[str, Any], name: str, prefix: str, default: str) -> str:
        """A bundled path (music/<file>) or an absolute path (or one that starts with `~`)."""
        if name not in table:
            return default
        raw = self.get(table, name, prefix, "str", _MISSING, check=_check_non_empty)
        if raw is _MISSING:
            return default
        if raw.startswith("music/"):
            if ".." in Path(raw).parts or raw.endswith("/"):
                self.error(prefix + name, "a bundled path must be music/<file name>")
                return default
            return raw
        expanded = self._expand(prefix + name, raw)
        if expanded is None:
            return default
        if not expanded.is_absolute():
            self.error(prefix + name, "must be a bundled path (music/<file>) or an absolute path")
            return default
        return str(expanded)

    def _expand(self, key: str, raw: str) -> Path | None:
        if not raw.strip():
            self.error(key, "must not be empty")
            return None
        try:
            return Path(raw).expanduser()
        except RuntimeError:
            self.error(key, "cannot expand ~ (no home directory)")
            return None


_KIND_NAMES = {
    "str": "a string",
    "int": "an integer",
    "float": "a number",
    "bool": "true or false",
    "list[str]": "a list of strings",
}


def _is_kind(value: Any, kind: str) -> bool:
    if kind == "str":
        return isinstance(value, str)
    if kind == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "float":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if kind == "bool":
        return isinstance(value, bool)
    if kind == "list[str]":
        return isinstance(value, list) and all(isinstance(v, str) for v in value)
    raise ValueError(kind)


# --- value checks (return a problem, or None) -----------------------------------------------------------


def _enum(choices: tuple[str, ...]) -> Callable[[str], str | None]:
    def check(value: str) -> str | None:
        return None if value in choices else f"must be one of: {', '.join(choices)}"

    return check


def _int_range(low: int, high: int) -> Callable[[int], str | None]:
    def check(value: int) -> str | None:
        return None if low <= value <= high else f"must be between {low} and {high}"

    return check


def _float_range(low: float, high: float, exclusive_low: bool = False) -> Callable[[float], str | None]:
    def check(value: float) -> str | None:
        ok = (value > low if exclusive_low else value >= low) and value <= high
        if ok:
            return None
        return (
            f"must be more than {low:g} and at most {high:g}"
            if exclusive_low
            else f"must be between {low:g} and {high:g}"
        )

    return check


def _check_port(value: int) -> str | None:
    return None if 1 <= value <= 65535 else "must be a port between 1 and 65535"


def _check_non_empty(value: str) -> str | None:
    return None if value.strip() else "must not be empty"


def _check_non_empty_items(values: list[str]) -> str | None:
    return None if all(v.strip() for v in values) else "must not contain empty strings"


def _check_models(values: list[str]) -> str | None:
    if not values:
        return "must not be empty"
    if not all(v.strip() for v in values):
        return "must not contain empty strings"
    if len(set(values)) != len(values):
        return "must not repeat a model"
    return None


def _check_bind(value: str) -> str | None:
    if value in LOOPBACK_BINDS:
        return None
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return "must be an IP address (like 127.0.0.1 or 0.0.0.0) or localhost"
    return None


def _is_network(value: str) -> bool:
    try:
        ipaddress.ip_network(value, strict=False)
    except ValueError:
        return False
    return True


def _is_host_entry(value: str) -> bool:
    m = HOST_ENTRY.match(value)
    return bool(m) and (not m[2] or 1 <= int(m[2][1:]) <= 65535)


def check_window(value: str) -> str | None:
    """None when `value` is a valid window (like 24h or 2d), else the problem."""
    m = WINDOW.match(value) if isinstance(value, str) else None
    if not m:
        return "must be a number of hours or days, like 24h or 2d"
    hours = int(m[1]) * (24 if m[2] == "d" else 1)
    return None if hours <= MAX_WINDOW_HOURS else f"must be at most {MAX_WINDOW_HOURS}h"


def window_hours(value: str) -> int:
    """The hours of a window like 24h or 2d. Raises ValueError when `check_window` refuses it."""
    problem = check_window(value)
    if problem:
        raise ValueError(f"window {value!r} {problem}")
    m = WINDOW.match(value)
    return int(m[1]) * (24 if m[2] == "d" else 1)


def _check_area_id(value: str) -> str | None:
    if not AREA_ID.match(value):
        return "must use only a to z and -, like daily-life"
    if value in RADIO_SECTION_IDS:
        return f"is reserved for a radio section ({', '.join(RADIO_SECTION_IDS)})"
    return None


def _check_title(value: str) -> str | None:
    if not value.strip():
        return "must not be empty"
    return None if len(value) <= 60 else "must be at most 60 characters"


def _check_language(value: str) -> str | None:
    return None if LANGUAGE.match(value) else "must be a language code like en or ar"


def _check_timezone(value: str) -> str | None:
    if not value or value.startswith("/") or ".." in value:
        return "must be an IANA time zone name like Africa/Tunis"
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        return "must be an IANA time zone name like Africa/Tunis"
    return None


def _check_url(value: str) -> str | None:
    if not URL.match(value):
        return "must be an http or https URL without user name, password, query or fragment"
    return None


def _check_reddit_client_id(value: str) -> str | None:
    if REDDIT_CLIENT_ID.match(value):
        return None
    return "must be the client id of your Reddit app (8 to 64 letters, digits, _ or -)"


def _check_reddit_user(value: str) -> str | None:
    if REDDIT_USER.match(value):
        return None
    return "must be a Reddit user name without u/ (3 to 20 letters, digits, _ or -)"


def _check_key_name(value: str) -> str | None:
    if keystore.NAME.match(value):
        return None
    return "must be a saved key name: lower-case letters, digits, '.', '_' or '-' (Settings > AI providers sets it)"


def _check_env_name(value: str) -> str | None:
    if ENV_NAME.match(value):
        return None
    return "must be an environment variable name in capitals, like OPENROUTER_API_KEY"


__all__ = [
    "Area",
    "Config",
    "ConfigError",
    "DigestConfig",
    "FetchConfig",
    "RadioConfig",
    "RedditConfig",
    "SearchConfig",
    "ServerConfig",
    "SourceFinderConfig",
    "TextConfig",
    "TtsConfig",
    "TtsPrices",
    "check_window",
    "ensure_data_dir",
    "find_secrets",
    "load_config",
    "load_config_file",
    "parse_config",
    "resolve_config_path",
    "system_timezone",
    "window_hours",
]
