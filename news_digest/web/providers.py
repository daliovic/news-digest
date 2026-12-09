"""The Settings provider form: which config keys it edits, how it shows them and how a save is checked.

Spec section 3 ("Edited in Settings") lists the keys. Each config table is a `Section` with a small list of
`Field`s; the template and the parser both read that list, so a new provider table is one more `Section`
here plus its keys in `config.py`. The TTS fallback and `[source_finder]` (W11) were added this way.

Safety rules (architecture sections 5 and 7):
- Key fields hold a file path or an environment variable name, or (the write-only API key field) a key that is
  saved encrypted (keystore.py) and never shown. A key file is never opened: only its mode is read
  (`key_file_note`).
- The new file must pass `config.parse_config` (the load rules: unknown keys, key values refused, every value
  check) before anything is written. Errors name the key, never the value.
- A refused form is shown again with what was typed, except a value that looks like a key, which is dropped.
"""

import datetime as dt
import math
import re
import stat
import tomllib
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from news_digest import config_edit as ce
from news_digest.config import (
    ANTHROPIC_MAX_OUTPUT_TOKENS,
    FINDER_METHODS,
    REASONING_LEVELS,
    SEARCH_BACKENDS,
    SEARCH_URLS,
    SECRET_VALUE,
    STRUCTURED_MODES,
    TEXT_METHODS,
    TEXT_TASKS,
    TOKEN_PARAMS,
    TTS_PROVIDERS,
    URL,
    Config,
    ConfigError,
    SearchConfig,
    SourceFinderConfig,
    TextConfig,
    TtsConfig,
    default_max_output_tokens,
    default_news_searches,
    parse_config,
)

SHA_FIELD = "config_sha"


@dataclass(frozen=True)
class Field:
    """One config key in the form. `kind` sets how the text is read: str, int, float, lines (one per line, a list
    of strings) or date (YYYY-MM-DD). `widget` sets the HTML control: text, select, number, textarea, date, path
    (a key file path), env (a key environment variable name), saved (the write-only API key) or hidden (set by the
    Provider choice, never typed: `method` and the TTS `provider`).

    In the block of a card (Writing, Voice, Backup voice, Finding sources) a field shows only for the providers in
    `show` (None: every provider), and an `advanced` field sits in the folded "Advanced" part with its config key
    as a small hint. Task overrides and prices show every field."""

    key: str
    label: str
    kind: str = "str"
    widget: str = "text"
    choices: tuple[str, ...] = ()
    help: str = ""
    show: frozenset[str] | None = None
    advanced: bool = False
    labels: tuple[tuple[str, str], ...] = ()  # choice labels of this field only, over CHOICE_LABELS

    def shows_for(self, provider: str) -> bool:
        return self.widget != "hidden" and (self.show is None or provider in self.show)

    def choice_label(self, choice: str, shared: Mapping[str, str]) -> str:
        """A select choice in plain words: this field's own label, else the shared one, else the value."""
        return dict(self.labels).get(choice) or shared.get(choice, choice)


# The choices of a select in plain words (the value stays the config value).
CHOICE_LABELS = {
    "json_schema": "JSON schema",
    "json_object": "JSON object",
    "none": "None (the app checks the text)",
    "max_tokens": "max_tokens",
    "max_completion_tokens": "max_completion_tokens (OpenAI reasoning models)",
}


@dataclass(frozen=True)
class Section:
    """One config table. `id` is its dotted path ("text", "text.tasks.digest", "tts.prices"). `defaults` gives the
    object whose attribute of the same name is the default of an empty field (shown as "Default: ..."). `test` is
    the kind of the provider "Test" button that belongs to it, if any."""

    id: str
    title: str
    fields: tuple[Field, ...]
    defaults: Callable[[Config], Any] = field(default=lambda cfg: None)
    note: str = ""
    test: str | None = None
    empty_label: str = "Default"  # the empty choice of a select ("Same as Writing" in a task override)

    @property
    def path(self) -> tuple[str, ...]:
        return tuple(self.id.split("."))

    def name(self, f: Field) -> str:
        """The form field name: the dotted config key."""
        return f"{self.id}.{f.key}"


# Provider ids (see PROVIDERS below) that a field belongs to.
CLI = frozenset({"claude_cli", "codex_cli"})
OPENAI_SERVERS = frozenset({"openrouter", "gemini", "9router", "openai_compat"})
TEXT_API = OPENAI_SERVERS | {"anthropic", "anthropic_compat"}
TYPED_URL = frozenset({"9router", "openai_compat", "anthropic_compat"})
# The providers whose reasoning field the app knows (config.REASONING_FORMATS). "Other OpenAI-compatible server"
# shows it too (it may be api.openai.com); the save refuses it for an unknown server. 9router is not supported.
# The Anthropic providers send it as the effort (low, medium or high; the save refuses None and Minimal there).
REASONING_PROVIDERS = frozenset({"openrouter", "gemini", "openai_compat", "anthropic", "anthropic_compat"})
REASONING_LABELS = (
    ("none", "None (no reasoning, where the model allows it)"),
    ("minimal", "Minimal"),
    ("low", "Low"),
    ("medium", "Medium"),
    ("high", "High"),
)


def _key_fields(env_example: str, file_example: str, show: frozenset[str] | None) -> tuple[Field, ...]:
    return (
        Field(
            "api_key_name",
            "API key",
            widget="saved",
            help="Write only: the key is saved encrypted, used only for this provider's server, and never shown again.",
            show=show,
        ),
        Field(
            "api_key_file",
            "Key file",
            widget="path",
            help=f"Instead of a saved key (for servers and Docker secrets): a file that holds only the key, mode 600, "
            f"like {file_example}.",
            show=show,
            advanced=True,
        ),
        Field(
            "api_key_env",
            "Key variable",
            widget="env",
            help=f"Or an environment variable of the app, like {env_example}. A variable wins over the saved key, a "
            "saved key over the file.",
            show=show,
            advanced=True,
        ),
    )


def _text_fields(*, top: bool) -> tuple[Field, ...]:
    """The fields of `[text]` (`top`) or of a task override, whose empty fields mean "same as Writing"."""
    blank = "" if top else "Empty: same as Writing."
    fields = [
        Field("method", "Method", widget="hidden" if top else "select", choices=TEXT_METHODS, help=blank),
        Field("model", "Model", widget="model" if top else "text", help=blank),
    ]
    if top:
        fields.append(
            Field(
                "models",
                "Run page choices",
                kind="lines",
                widget="textarea",
                help="Models the Run page offers for one run, one per line. The model above is always included.",
                advanced=True,
            )
        )
    fields += [
        Field(
            "base_url",
            "Server URL",
            help="The address of your server. OpenAI-compatible URLs end with /v1.",
            show=TYPED_URL,
        ),
        Field(
            "structured",
            "Structured answers",
            widget="select",
            choices=STRUCTURED_MODES,
            help="Leave the default unless the provider's docs say otherwise.",
            show=TEXT_API,
            advanced=True,
        ),
        Field(
            "token_param",
            "Name of the output limit field",
            widget="select",
            choices=TOKEN_PARAMS,
            help="OpenAI-compatible servers only.",
            show=OPENAI_SERVERS,
            advanced=True,
        ),
        Field(
            "reasoning",
            "Reasoning",
            widget="select",
            choices=REASONING_LEVELS,
            help=(
                "How much the model thinks before it answers. Reasoning uses output tokens: lower it when answers "
                "are cut. "
                + ("Default: nothing is sent, so the model's own default applies. " if top else blank + " ")
                + "Gemini 3 and some OpenAI models refuse None, so pick Minimal or Low there. "
                + "Anthropic takes Low, Medium or High (the app sends only its effort). "
                + "OpenRouter, OpenAI, Google Gemini and Anthropic only."
            ),
            show=REASONING_PROVIDERS,
            advanced=True,
            labels=REASONING_LABELS,
        ),
        Field("timeout_s", "Timeout, seconds", kind="int", widget="number", advanced=True),
        Field("max_input_tokens", "Most input tokens per call", kind="int", widget="number", advanced=True),
        Field(
            "max_output_tokens",
            "Most output tokens per call",
            kind="int",
            widget="number",
            help=(
                "Reasoning and Claude's hidden thinking count as output. Default: 32000 on Anthropic, "
                "8000 on the others."
            ),
            advanced=True,
        ),
        Field(
            "max_budget_usd",
            "Budget per run (USD)",
            kind="float",
            widget="number",
            help="Claude Code stops a call that would cost more.",
            show=frozenset({"claude_cli"}),
        ),
        *_key_fields("OPENROUTER_API_KEY", "~/.config/openrouter/api-key", TEXT_API),
    ]
    return tuple(fields)


PRICE_FIELDS = (
    Field(
        "checked", "Checked on", kind="date", widget="date", help="The day you read the prices on the provider's page."
    ),
    Field("input", "Input (USD per 1M tokens)", kind="float", widget="number"),
    Field("output", "Output (USD per 1M tokens)", kind="float", widget="number"),
)

TTS_FIELDS = (
    Field("provider", "Provider", widget="hidden", choices=TTS_PROVIDERS),
    Field("model", "Model", widget="model"),
    Field("voice", "Voice"),
    Field("style", "Style", help="How the voice should read, like calm news."),
    Field(
        "base_url", "Server URL", help="The address of your server, ending with /v1.", show=frozenset({"openai_compat"})
    ),
    *_key_fields("GEMINI_API_KEY", "~/.config/gemini/api-key", None),
    Field(
        "daily_request_cap",
        "Requests per day",
        kind="int",
        widget="number",
        help="Free tier limit, counted on this machine. Counts failed requests too.",
        advanced=True,
    ),
    Field("min_interval_s", "Wait between sections, seconds", kind="float", widget="number", advanced=True),
    Field(
        "quota_reset",
        "Day resets at midnight in",
        help="A time zone name, like America/Los_Angeles.",
        advanced=True,
    ),
)


def _writing_defaults(cfg: Config) -> TextConfig:
    """What an empty Writing field means: the TextConfig default, and the output limit of the saved method."""
    return replace(TextConfig(), max_output_tokens=default_max_output_tokens(cfg.text.method))


def _step_defaults(cfg: Config, task: str) -> TextConfig:
    """What an empty step field means: the Writing value, but an output limit that Writing did not write is the
    default of the step's own method (an Anthropic step under OpenRouter gets 32000)."""
    if cfg.text.max_output_set:
        return cfg.text
    return replace(cfg.text, max_output_tokens=default_max_output_tokens(cfg.text_for(task).method))


STEP_NAMES = {
    "search_plan": "Plan the web searches",
    "rank": "Rank the stories",
    "extract": "Pick the key facts of the articles",
    "radio_script": "Write the radio script",
}
TEXT_SECTIONS = (
    Section("text", "Writing", _text_fields(top=True), defaults=_writing_defaults, test="text"),
    Section(
        "text.prices",
        "Prices for cost estimates",
        PRICE_FIELDS,
        note="API providers only. They belong to the Writing model. Leave all three empty to remove them.",
    ),
    *(
        Section(
            f"text.tasks.{task}",
            f"{STEP_NAMES[task]} (one step)",
            _text_fields(top=False),
            defaults=lambda cfg, task=task: _step_defaults(cfg, task),
            note="Empty fields use the Writing settings above.",
            empty_label="Same as Writing",
        )
        for task in TEXT_TASKS
    ),
)
TTS_SECTIONS = (
    Section("tts", "Voice", TTS_FIELDS, defaults=lambda cfg: TtsConfig(), test="tts"),
    Section("tts.prices", "Prices for cost estimates", PRICE_FIELDS, note="Leave all three empty to remove them."),
)


def _fallback_defaults(cfg: Config) -> TtsConfig:
    """What an empty backup voice field means: the voice and style of [tts], else the [tts] defaults."""
    return TtsConfig(voice=cfg.tts.voice, style=cfg.tts.style)


TTS_FALLBACK_SECTIONS = (
    Section(
        "tts.fallback",
        "Backup voice",
        TTS_FIELDS,
        defaults=_fallback_defaults,
        note=(
            "Optional. Used only when the main voice fails a section (a rate limit or a server error): that section "
            "and the rest of the episode use it."
        ),
        test="tts_fallback",
    ),
    Section(
        "tts.fallback.prices",
        "Backup voice prices",
        PRICE_FIELDS,
        note="Prices of the backup voice model. Leave all three empty to remove them.",
    ),
)


class _FinderDefaults:
    """The defaults of the [source_finder] block: its own keys, else the keys of its `text` part."""

    def __init__(self, cfg: Config):
        self._finder = SourceFinderConfig()
        self._method = cfg.source_finder.text.method

    def __getattr__(self, name: str) -> Any:
        if name == "max_output_tokens":  # the finder never inherits [text]: its own method's default
            return default_max_output_tokens(self._method)
        if hasattr(self._finder, name):
            return getattr(self._finder, name)
        return getattr(self._finder.text, name)


FINDER_FIELDS = (
    Field("method", "Method", widget="hidden", choices=FINDER_METHODS),
    Field("model", "Model", widget="model"),
    Field(
        "base_url",
        "Server URL",
        help="The address of your Anthropic-compatible server.",
        show=frozenset({"anthropic_compat"}),
    ),
    *(f for f in _text_fields(top=True) if f.key not in ("method", "model", "models", "base_url", "reasoning")),
    Field("max_candidates", "Feeds asked for per search", kind="int", widget="number", help="1 to 20."),
    Field(
        "min_recent_items",
        "Recent items a feed needs",
        kind="int",
        widget="number",
        help="In the last 14 days.",
        advanced=True,
    ),
    Field(
        "search_max_uses",
        "Searches per call",
        kind="int",
        widget="number",
        help="Claude Code: extra turns.",
        advanced=True,
    ),
    Field(
        "search_max_results",
        "Results per search",
        kind="int",
        widget="number",
        show=frozenset({"openrouter"}),
        advanced=True,
    ),
    Field(
        "search_price_usd",
        "Price per search (USD)",
        kind="float",
        widget="number",
        help="For the estimate and the cost, for example 0.01 for Anthropic. Empty with OpenRouter: Exa's price.",
        show=TEXT_API,
        advanced=True,
    ),
)
FINDER_SECTIONS = (
    Section(
        "source_finder",
        "Finding sources",
        FINDER_FIELDS,
        defaults=_FinderDefaults,
        test="source_finder",
        note="The model of Find sources. It gets web search and no other tool.",
    ),
    Section(
        "source_finder.prices",
        "Prices for cost estimates",
        PRICE_FIELDS,
        note="API providers only. They belong to the Finding sources model. Leave all three empty to remove them.",
    ),
)
# [search] (spec section 11): the Provider choice is the backend; "off" shows no other field.
SEARCH_ON = frozenset({"exa", "openrouter", "anthropic"})
SEARCH_MODEL = frozenset({"openrouter", "anthropic"})
SEARCH_FIELDS = (
    Field("backend", "Backend", widget="hidden", choices=SEARCH_BACKENDS),
    Field(
        "model",
        "Search model",
        help="The model that runs the provider's search tool, once per search (a small one is enough, like "
        "claude-haiku-5-5). It gets only the search tool.",
        show=SEARCH_MODEL,
    ),
    *_key_fields("EXA_API_KEY", "~/.config/exa/api-key", SEARCH_ON),
    Field("max_searches", "Searches per run at most", kind="int", widget="number", help="0 to 50.", show=SEARCH_ON),
    Field(
        "news_searches",
        "Searches for news",
        kind="int",
        widget="number",
        help="At most one per area, from your profile. Empty: 4 with Exa, 0 with OpenRouter and Anthropic: they "
        "have no date filter, so news searches find old pages that are left out.",
        show=SEARCH_ON,
    ),
    Field(
        "fallback_searches",
        "Searches for a paywalled story",
        kind="int",
        widget="number",
        help="Another outlet for a top story behind a paywall or a Google News link.",
        show=SEARCH_ON,
    ),
    Field(
        "context_searches",
        "Searches for radio context",
        kind="int",
        widget="number",
        help="Other outlets on the top stories the radio tells.",
        show=SEARCH_ON,
    ),
    Field(
        "results_per_search",
        "Results per search",
        kind="int",
        widget="number",
        help="1 to 10.",
        show=SEARCH_ON,
        advanced=True,
    ),
    Field(
        "price_usd",
        "Price per search (USD)",
        kind="float",
        widget="number",
        help="Empty: Exa 0.007, Anthropic 0.01, OpenRouter (Exa engine) 0.007.",
        show=SEARCH_ON,
        advanced=True,
    ),
    Field(
        "country",
        "Country",
        help="Optional two-letter code to localize results (Exa, Anthropic; Anthropic refuses some, like TN).",
        show=frozenset({"exa", "anthropic"}),
        advanced=True,
    ),
    Field(
        "blocked_domains",
        "Blocked sites",
        kind="lines",
        widget="textarea",
        help="One site per line, like example.com: never used.",
        show=SEARCH_ON,
        advanced=True,
    ),
    Field("base_url", "Server URL", help="Empty: the backend's own address.", show=SEARCH_ON, advanced=True),
    Field("timeout_s", "Timeout, seconds", kind="int", widget="number", show=SEARCH_ON, advanced=True),
)
SEARCH_SECTIONS = (
    Section(
        "search",
        "Web search",
        SEARCH_FIELDS,
        defaults=lambda cfg: SearchConfig(news_searches=default_news_searches(cfg.search.backend)),
        test="search",
        note="Optional. A digest run searches the web for news, for paywalled stories and for radio context.",
    ),
    Section(
        "search.prices",
        "Prices for cost estimates",
        PRICE_FIELDS,
        note="Anthropic: the token prices of the search model (the results are input tokens). Leave all three empty "
        "to remove them.",
    ),
)
SECTIONS = TEXT_SECTIONS + TTS_SECTIONS + TTS_FALLBACK_SECTIONS + FINDER_SECTIONS + SEARCH_SECTIONS


def all_fields() -> list[tuple[Section, Field]]:
    return [(s, f) for s in SECTIONS for f in s.fields]


# --- jobs (the cards of Settings > AI providers) ------------------------------------------------------------
#
# Each card edits the tables of one job and has its own form and Save button (POST /settings/providers/<job>). A
# save changes only that job's tables: the other fields come from the file as written (`job_values`).


@dataclass(frozen=True)
class Job:
    id: str
    title: str
    sections: tuple[Section, ...]


JOBS = (
    Job("text", "Writing", TEXT_SECTIONS),
    Job("tts", "Voice", TTS_SECTIONS + TTS_FALLBACK_SECTIONS),
    Job("source_finder", "Finding sources", FINDER_SECTIONS),
    Job("search", "Web search", SEARCH_SECTIONS),
)
JOB_IDS = {j.id: j for j in JOBS}


def job_of(section_id: str) -> str:
    """The job (card) a config table belongs to."""
    return next(j.id for j in JOBS if any(s.id == section_id for s in j.sections))


def job_values(
    form: Mapping[str, list[str]], job: str, current: Mapping[str, str], *, keep_missing: bool = False
) -> dict[str, str]:
    """The values a save of one card applies: the card's fields as submitted (see `submitted`) over `current` (the
    file as written) for every other field, so a card never changes another card's tables. A card field missing
    from the form is empty, unless `keep_missing` (a Test of the setup page's form, which has only some fields)."""
    out = dict(current)
    sent = submitted(form)
    for s in JOB_IDS[job].sections:
        for f in s.fields:
            name = s.name(f)
            if not (keep_missing and name not in form):
                out[name] = sent[name]
    return out


PROVIDER_SECTIONS = ("text", "tts", "tts.fallback", "source_finder", "search")  # the blocks with a Provider choice


def card_values(
    form: Mapping[str, list[str]],
    job: str,
    current: Mapping[str, str],
    *,
    check: bool = True,
    require_model: bool = True,
    keep_missing: bool = False,
) -> "ProviderResult":
    """The values a save (or, with `check` False, the Apply button) of one card makes: `job_values`, then for each
    block of the card with a Provider choice, a typed "Other model id" and `apply_provider` with the chosen
    provider (none sent: the provider of the file). A Test of the form passes `require_model` False (it calls no
    model) and `keep_missing` (see `job_values`)."""
    out = job_values(form, job, current, keep_missing=keep_missing)
    result = ProviderResult(out)
    notes = []
    for sec in JOB_IDS[job].sections:
        other = (form.get(MODEL_OTHER_PREFIX + sec.id) or [""])[0].strip()
        if other and sec.id.startswith("text.tasks."):  # "Other model id" of a step row
            out[f"{sec.id}.model"] = other
    for sec in JOB_IDS[job].sections:
        if sec.id not in PROVIDER_SECTIONS:
            continue
        other = (form.get(MODEL_OTHER_PREFIX + sec.id) or [""])[0].strip()
        if other:
            out[f"{sec.id}.model"] = other
        chosen = (form.get(SERVICE_PREFIX + sec.id) or [""])[0].strip() or provider_of(sec.id, current)
        if sec.id == "tts.fallback" and "backup_switch" in form:  # the switch of the Voice card wins
            key = current.get("tts.fallback.api_key_name", "").strip()
            if (form.get("backup_on") or [""])[0] == "on":
                if chosen == NO_BACKUP:
                    chosen = TTS_PROVIDER_LIST[0].id
            elif key and (not check or (form.get("backup_remove_key") or [""])[0] != "on"):
                if check:
                    result.errors.append(
                        'Backup voice: it has a saved key. To turn it off, also tick "Turning it off also removes '
                        'its saved key"'
                    )
                # A refused save, or Apply (which saves nothing), keeps the submitted backup provider and fields
                # (with the key name) behind a switch shown off, so turning it back on and saving cannot remove
                # the key without the confirm.
                result.backup_off = True
                if chosen == NO_BACKUP:
                    chosen = provider_of(sec.id, current)
            else:
                chosen = NO_BACKUP
        step = apply_provider(out, sec.id, chosen, current, check=check, require_model=require_model)
        out = step.values
        result.errors += step.errors
        result.changed = result.changed or step.changed
        if step.note:
            notes.append(step.note)
    result.values, result.note = out, " ".join(notes)
    return result


# --- providers (the "Provider" choice of a card) ---------------------------------------------------------------
#
# The first field of a card's block is "Provider", a select in plain words (spec section 3, "Providers"). It is not
# a config key: the block's `method` (TTS: `provider`) and `base_url` are set from it, and the page derives the
# shown provider from those keys (`provider_of`). Only the fields of the chosen provider are shown (`Field.show`).
# Changing it clears the model, which the user then picks for the new provider (`apply_provider`).

NINEROUTER_PORT = 20128  # 9router's default port (docs/9router.md)
NINEROUTER_URL = f"http://localhost:{NINEROUTER_PORT}/v1"
OPENROUTER_URL = "https://openrouter.ai/api/v1"
GEMINI_TTS_URL = "https://generativelanguage.googleapis.com/v1beta"  # what an empty [tts] base_url means
SERVICE_PREFIX = "service."  # the form name of a block's Provider select: service.<table>
MODEL_OTHER_PREFIX = "model_other."  # the "Other model id" field next to a model select: model_other.<table>
NO_BACKUP = "none"  # the Backup voice choice that removes [tts.fallback]


@dataclass(frozen=True)
class Provider:
    """One choice of the Provider select. `values` are the keys it sets in the block: `method` (TTS: `provider`)
    and `base_url` always ("" removes it), and the recommended `structured` and `token_param`, which are set only
    when the provider changes and the user did not change them in the form. `url`: "fixed" (the URL in `values`),
    "typed" (the Server URL field, required) or "default" (the Server URL field, `values` when empty). `key`:
    "yes", "optional" (a local server may need none) or "no" (a CLI with its own login)."""

    id: str
    label: str
    values: Mapping[str, str]
    url: str = "fixed"
    key: str = "yes"
    note: str = ""


def _text_provider(id: str, label: str, method: str, base_url: str, **kw: Any) -> Provider:
    structured = kw.pop("structured", "json_schema")
    token_param = kw.pop("token_param", "max_tokens" if method == "openai_compat" else "")
    values = {"method": method, "base_url": base_url, "structured": structured, "token_param": token_param}
    # Claude's hidden thinking counts as output: the Anthropic presets write the larger default (empty: 8000)
    values["max_output_tokens"] = str(ANTHROPIC_MAX_OUTPUT_TOKENS) if method == "anthropic_compat" else ""
    return Provider(id, label, values, **kw)


TEXT_PROVIDERS = (
    Provider(
        "claude_cli",
        "Claude Code (your Claude subscription)",
        {"method": "claude_cli", "base_url": "", "max_output_tokens": ""},
        key="no",
    ),
    Provider(
        "codex_cli",
        "Codex CLI (your ChatGPT subscription)",
        {"method": "codex_cli", "base_url": "", "max_output_tokens": ""},
        key="no",
    ),
    _text_provider("openrouter", "OpenRouter", "openai_compat", "https://openrouter.ai/api/v1"),
    _text_provider(
        "gemini", "Google Gemini", "openai_compat", "https://generativelanguage.googleapis.com/v1beta/openai"
    ),
    _text_provider("anthropic", "Anthropic API", "anthropic_compat", "https://api.anthropic.com"),
    _text_provider(
        "9router",
        "9router",
        "openai_compat",
        NINEROUTER_URL,
        structured="none",
        url="default",
        key="optional",
        note="9router drops structured answers for some providers, so they are off (see docs/9router.md).",
    ),
    _text_provider(
        "openai_compat",
        "Other OpenAI-compatible server",
        "openai_compat",
        "",
        structured="none",
        url="typed",
        key="optional",
        note="Servers differ, so structured answers are off and the app checks every answer.",
    ),
    _text_provider("anthropic_compat", "Other Anthropic-compatible server", "anthropic_compat", "", url="typed"),
)
# The source finder needs a provider web search tool: Claude Code, OpenRouter's, or Anthropic's (config section 10).
FINDER_PROVIDER_IDS = ("claude_cli", "openrouter", "anthropic", "anthropic_compat")
TTS_PROVIDER_LIST = (
    Provider("gemini", "Google Gemini (free tier)", {"provider": "gemini", "base_url": ""}),
    Provider("openrouter", "OpenRouter", {"provider": "openai_compat", "base_url": "https://openrouter.ai/api/v1"}),
    Provider(
        "openai_compat", "Other OpenAI-compatible server", {"provider": "openai_compat", "base_url": ""}, url="typed"
    ),
)
# [search]: the backend sets `backend`; every backend has its own fixed address (an empty base_url means it).
SEARCH_PROVIDERS = (
    Provider("off", "Off (no web search)", {"backend": "off", "base_url": ""}, key="no"),
    Provider("exa", "Exa (its own key, recommended)", {"backend": "exa", "base_url": ""}),
    Provider("openrouter", "OpenRouter (web search tool)", {"backend": "openrouter", "base_url": ""}),
    Provider("anthropic", "Anthropic API (web search tool)", {"backend": "anthropic", "base_url": ""}),
)
PROVIDERS: dict[str, tuple[Provider, ...]] = {
    "text": TEXT_PROVIDERS,
    "source_finder": tuple(p for p in TEXT_PROVIDERS if p.id in FINDER_PROVIDER_IDS),
    "tts": TTS_PROVIDER_LIST,
    "tts.fallback": (Provider(NO_BACKUP, "No backup voice", {}, key="no"), *TTS_PROVIDER_LIST),
    "search": SEARCH_PROVIDERS,
}
SHORT_LABELS = {  # the name a card header shows
    "claude_cli": "Claude Code",
    "codex_cli": "Codex CLI",
    "gemini": "Google Gemini",
    "anthropic": "Anthropic",
    "openai_compat": "OpenAI-compatible server",
    "anthropic_compat": "Anthropic-compatible server",
    "exa": "Exa",
    "off": "Off",
}


def find_provider(section: str, provider_id: str) -> Provider | None:
    return next((p for p in PROVIDERS.get(section, ()) if p.id == provider_id), None)


def _kind_key(section: str) -> str:
    if section == "search":
        return "backend"
    return "provider" if section.startswith("tts") else "method"


def provider_of(section: str, values: Mapping[str, str]) -> str:
    """The Provider choice that matches a block's keys: a known server by its scheme, host and port, else "Other
    ... server". An empty method means the default (Claude Code; TTS: Gemini); a Backup voice with no field set is
    "none"."""
    if section == "tts.fallback" and not any(values.get(f"tts.fallback.{f.key}", "").strip() for f in TTS_FIELDS):
        return NO_BACKUP
    kind = values.get(f"{section}.{_kind_key(section)}", "").strip()
    if section == "search":
        return kind if kind in SEARCH_BACKENDS else "off"
    url = values.get(f"{section}.base_url", "").strip()
    if section.startswith("tts"):
        if kind in ("", "gemini"):
            return "gemini"
        return "openrouter" if url and _server(url, section) == _server(OPENROUTER_URL, section) else "openai_compat"
    kind = kind or "claude_cli"
    if kind in CLI:
        return kind
    if section == "source_finder" and kind == "openai_compat":
        return "openrouter"  # the only openai_compat server of the finder (config check)
    try:
        parts = urllib.parse.urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        host, port = "", None
    if kind == "openai_compat" and host in ("localhost", "127.0.0.1") and port == NINEROUTER_PORT:
        return "9router"
    for p in TEXT_PROVIDERS:
        known = p.values.get("base_url", "")
        same = known and _server(url, section) == _server(known, section)
        if p.url == "fixed" and same and p.values["method"] == kind:
            return p.id
    return kind  # openai_compat or anthropic_compat: "Other ... server"


def provider_label(section: str, values: Mapping[str, str]) -> str:
    """The provider of a block in plain words, for its card header: a known provider by name, else the kind of
    server and its host."""
    pid = provider_of(section, values)
    name = SHORT_LABELS.get(pid) or next((p.label for p in PROVIDERS.get(section, ()) if p.id == pid), pid)
    if pid in ("openai_compat", "anthropic_compat"):
        url = values.get(f"{section}.base_url", "").strip()
        try:
            parts = urllib.parse.urlsplit(url)
            where = (parts.hostname or "") + (f":{parts.port}" if parts.port else "")
        except ValueError:
            where = ""
        return f"{name} ({where})" if where else name
    return name


def config_values(cfg: Config, section: str) -> dict[str, str]:
    """The provider keys of a running block as form values (for `provider_of` and `provider_label`)."""
    if section == "search":
        return {"search.backend": cfg.search.backend, "search.base_url": cfg.search.base_url or ""}
    if section == "source_finder":
        block: Any = cfg.source_finder.text
    elif section == "tts.fallback":
        block = cfg.tts.fallback
        if block is None:
            return {}
    else:
        block = cfg.text if section == "text" else cfg.tts
    kind = _kind_key(section)
    return {f"{section}.{kind}": getattr(block, kind) or "", f"{section}.base_url": block.base_url or ""}


@dataclass
class ProviderResult:
    values: dict[str, str]
    errors: list[str] = field(default_factory=list)
    changed: bool = False  # another provider than in the file
    note: str = ""
    backup_off: bool = False  # a refused "backup off": `values` keep the backup fields, the switch shows off


def server_url(typed: str) -> str | None:
    """A typed server URL: `https://` is added when no scheme is given and `/v1` when there is no path. None when it
    is not an http or https URL."""
    text = typed.strip().rstrip("/")
    if not text:
        return None
    if "://" not in text:
        text = "https://" + text
    if not URL.match(text):
        return None
    try:
        path = urllib.parse.urlsplit(text).path
    except ValueError:  # passes the URL pattern but is not a URL, like http://[::1
        return None
    if path in ("", "/"):
        text += "/v1"
    return text


def _section(section_id: str) -> "Section":
    return next(s for s in SECTIONS if s.id == section_id)


def apply_provider(
    values: Mapping[str, str],
    section: str,
    provider_id: str,
    old: Mapping[str, str],
    *,
    check: bool = True,
    require_model: bool = True,
) -> ProviderResult:
    """The block's values for the chosen provider. `values` are the submitted values, `old` the file as written.

    - `method` (TTS `provider`) and `base_url` come from the provider; a typed or default Server URL from the
      field. Fields that do not belong to the provider are emptied (a Claude Code budget never stays on OpenRouter).
    - Another provider than in the file (`changed`): the recommended `structured` and `token_param` replace the
      file's values the user did not change; the model, the Run page choices and a key file or key variable the
      user did not change are emptied (they belong to the old provider); on another server, so is the key source
      (`plan_keys` then deletes the saved key).
    - `check`: also report what the save needs (a Server URL; with `require_model`, a model for the new provider
      and no step left with a model of the old one). The Apply button (no JS) passes False: it only shows the new
      provider's fields. The setup page passes `require_model` False: it picks the model in its next step.
    - Backup voice "No backup voice": every `[tts.fallback]` field and its prices are emptied (the tables go)."""
    out = dict(values)
    provider = find_provider(section, provider_id)
    if provider is None:
        return ProviderResult(out, [f"{_section(section).title}: choose a provider"])
    sec = _section(section)
    before = provider_of(section, old)
    changed = before != provider.id
    if provider.id == NO_BACKUP:
        for name in [sec.name(f) for f in sec.fields] + [f"tts.fallback.prices.{f.key}" for f in PRICE_FIELDS]:
            out[name] = ""
        return ProviderResult(out, changed=changed)
    errors: list[str] = []
    kind = _kind_key(section)
    old_provider = find_provider(section, before)
    # the same provider keeps its keys as written (an unset method stays unset; a URL with another path stays)
    out[f"{section}.{kind}"] = old.get(f"{section}.{kind}", "") if not changed else provider.values[kind]
    if provider.url == "fixed":
        out[f"{section}.base_url"] = old.get(f"{section}.base_url", "") if not changed else provider.values["base_url"]
    else:
        typed = out.get(f"{section}.base_url", "").strip()
        hidden_before = changed and (old_provider is None or old_provider.url == "fixed")
        if hidden_before and typed == old.get(f"{section}.base_url", "").strip():
            typed = ""  # the old provider did not show the field: this is its fixed URL, not something typed
        url = server_url(typed) if typed else (provider.values["base_url"] or None)
        if url is None and check:
            what = "type the address of your server, like https://host/v1" if not typed else "must be an http(s) URL"
            errors.append(f"{section}.base_url: {what}")
        out[f"{section}.base_url"] = url or typed
    for f in sec.fields:
        if f.widget != "hidden" and f.key != "base_url" and not f.shows_for(provider.id):
            out[sec.name(f)] = ""
    notes = []
    new_server = (out[f"{section}.{kind}"].strip(), _server(out.get(f"{section}.base_url", ""), section))
    old_server = (old.get(f"{section}.{kind}", "").strip(), _server(old.get(f"{section}.base_url", ""), section))
    if changed:
        for key in ("structured", "token_param"):
            name = f"{section}.{key}"
            if key in provider.values and out.get(name, "") == old.get(name, ""):
                out[name] = provider.values[key]
        # the output limit follows the provider only while it is a preset value (empty, or the old provider's): a
        # number the user wrote stays
        name, old_limit = f"{section}.max_output_tokens", old.get(f"{section}.max_output_tokens", "").strip()
        preset_before = old_provider.values.get("max_output_tokens", "") if old_provider else ""
        if (
            "max_output_tokens" in provider.values
            and out.get(name, "").strip() == old_limit
            and old_limit in ("", preset_before)
        ):
            out[name] = provider.values["max_output_tokens"]
        for key in ("model", "models"):
            name = f"{section}.{key}"
            if name in out and out[name].strip() == old.get(name, "").strip():
                out[name] = ""
        if provider.note:
            notes.append(provider.note)
    if new_server != old_server:  # the key source belongs to the old server (`plan_keys` deletes a saved key)
        for key in ("api_key_name", "api_key_file", "api_key_env"):
            name = f"{section}.{key}"
            if out.get(name, "").strip() == old.get(name, "").strip():
                out[name] = ""
    if section == "text" and new_server != old_server:
        errors += _mixed_overrides(out)
    if section == "text" and changed and check and require_model:
        errors += _old_task_models(out, old, provider)
    needs_model = section != "search" or provider.id in SEARCH_MODEL
    if check and require_model and needs_model and not out.get(f"{section}.model", "").strip():
        if changed:
            errors.append(f"{section}.model: choose a model of {provider.label}")
        elif section == "text" and provider.id not in CLI:
            errors.append(f"{section}.model: choose a model")
    if section == "text":
        model = out.get("text.model", "").strip()
        models = [m.strip() for m in out.get("text.models", "").splitlines() if m.strip()]
        if model and models and model not in models:
            out["text.models"] = "\n".join([model, *models])  # the default model is always a Run page choice
    return ProviderResult(out, errors, changed, " ".join(notes))


def _old_task_models(values: Mapping[str, str], old: Mapping[str, str], provider: Provider) -> list[str]:
    """Steps that keep a model of the old Writing provider: they have their own model but use the Writing provider
    (no method or server of their own), and the form did not change that model."""
    errors = []
    for task in TEXT_TASKS:
        prefix = f"text.tasks.{task}."
        model = values.get(prefix + "model", "").strip()
        own = values.get(prefix + "method", "").strip() or values.get(prefix + "base_url", "").strip()
        if model and not own and model == old.get(prefix + "model", "").strip():
            errors.append(
                f"{prefix}model: {model} is a model of the old provider, which {provider.label} may not have: choose "
                "another model for this step, or Same as above"
            )
    return errors


def _server(url: str, section: str) -> str:
    """Where a key goes: scheme, host and effective port (`https://h` and `https://h:443` are the same server;
    `http://h` is not, since the key would travel in plain text)."""
    url = url.strip() or (GEMINI_TTS_URL if section.startswith("tts") else "")
    try:
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme.lower()
        port = parts.port or {"https": 443, "http": 80}.get(scheme, "")
        host = parts.hostname or ""
    except ValueError:  # not a URL (like http://[::1): an unknown server, never the same as a real one
        return f"unknown server: {url}"
    return f"{scheme}://{host}:{port}"


def _mixed_overrides(values: Mapping[str, str]) -> list[str]:
    """Errors for the task overrides that set their own key source but not their server, or their own server but
    not their key source. Each takes the missing half from `[text]`, so after a `[text]` server change its key
    would go to the new server (or the new key to its server). The user fills or empties the other half first."""
    errors = []
    for task in TEXT_TASKS:
        prefix = f"text.tasks.{task}."
        has_url = bool(values.get(prefix + "base_url", "").strip())
        has_key = any(values.get(prefix + k, "").strip() for k in ("api_key_name", "api_key_file", "api_key_env"))
        if has_key and not has_url:
            errors.append(
                f"{prefix}base_url: this step has its own key source but takes the server URL from Writing: with the "
                "new Writing server its key would go there. Set its server URL, or empty its key fields"
            )
        elif has_url and not has_key:
            errors.append(
                f"{prefix}base_url: this step has its own server URL but takes the key source from Writing: the new "
                "Writing key would go to its server. Set its key file or key variable, or empty its server URL"
            )
    return errors


def own_provider_steps(values: Mapping[str, str]) -> set[str]:
    """The steps (task tables) with a provider or server of their own, not the Writing one."""
    return {
        f"text.tasks.{t}"
        for t in TEXT_TASKS
        if values.get(f"text.tasks.{t}.method", "").strip() or values.get(f"text.tasks.{t}.base_url", "").strip()
    }


def price_summary(job: "Job", values: Mapping[str, str]) -> str:
    """The summary of a card's "Prices for cost estimates" fold: the newest "Checked on" of its prices, or that
    costs show as unknown."""
    dates = []
    for s in job.sections:
        if s.id.endswith(".prices"):
            try:
                dates.append(dt.date.fromisoformat(values.get(f"{s.id}.checked", "").strip()))
            except ValueError:
                continue
    if not dates:
        return "No prices: costs show as unknown"
    newest = max(dates)
    return f"Prices checked {newest.day} {newest:%b} {newest.year}"


# --- Test before save (spec section 3, "Test before save") ---------------------------------------------------
#
# The "Test" button inside a card's form tests the values in the form, not the file. The values go through the
# same steps as a save (`card_values`, `plan_keys`, `build` and the config load rules), so nothing a save would
# refuse is ever called; then the block's free check runs on that config, in memory. A typed key is put only in
# the block's `api_key_typed` for that one check: it is never written, logged or sent back.
TEST_KINDS = {"text": "text", "tts": "tts", "tts.fallback": "tts_fallback", "source_finder": "source_finder",
              "search": "search"}  # fmt: skip


def test_config(doc: Any, values: Mapping[str, str], config_path: Path) -> tuple[Config | None, list[str]]:
    """The config the form would save (`doc` is the file as read; it is changed), or the errors of a save."""
    result = build(doc, values, config_path)
    if result.errors or result.text is None:
        return None, result.errors
    return parse_config(tomllib.loads(result.text), config_path), []


def with_typed_key(cfg: Config, section: str, key: str | None) -> Config:
    """`cfg` with `key` in memory as the key of one block (`api_key_typed`), or unchanged without a key."""
    if not key:
        return cfg
    if section == "text":
        return replace(cfg, text=replace(cfg.text, api_key_typed=key))
    if section == "source_finder":
        finder = cfg.source_finder
        return replace(cfg, source_finder=replace(finder, text=replace(finder.text, api_key_typed=key)))
    if section == "tts":
        return replace(cfg, tts=replace(cfg.tts, api_key_typed=key))
    if section == "search":
        return replace(cfg, search=replace(cfg.search, api_key_typed=key))
    fallback = cfg.tts.fallback
    if fallback is None:
        return cfg
    return replace(cfg, tts=replace(cfg.tts, fallback=replace(fallback, api_key_typed=key)))


# --- saved keys (keystore.py) -----------------------------------------------------------------------------
#
# The "API key" field of a block is write only: the page never shows a saved key, only that one is saved (and for
# which server). A typed key is saved encrypted as the entry named after the block (its section id) and the
# block's `api_key_name` names it; the block's key file is then emptied (a table uses one of the two).
SECRET_PREFIX = "secret."
REMOVE_PREFIX = "secret_remove."


def key_sections() -> tuple[Section, ...]:
    return tuple(s for s in SECTIONS if any(f.key == "api_key_name" for f in s.fields))


def effective_url(values: Mapping[str, str], section: str) -> str:
    """The URL a block sends its key to: its own `base_url`, else (a task) the one of [text], else the Gemini URL
    for a gemini TTS block."""
    url = values.get(f"{section}.base_url", "").strip()
    if not url and section.startswith("text.tasks."):
        url = values.get("text.base_url", "").strip()
    if not url and section.startswith("tts") and values.get(f"{section}.provider", "").strip() in ("", "gemini"):
        url = GEMINI_TTS_URL
    if not url and section == "search":
        url = SEARCH_URLS.get(values.get("search.backend", "").strip(), "")
    return url


@dataclass
class KeyPlan:
    """What a provider save does to the saved keys. `values`: the provider values to save (a changed copy of the
    submitted ones). `save`: (entry name, server, value) to encrypt before the config is written. `remove`: entry
    names to delete after it is written. `notes`: said after the save."""

    values: dict[str, str] = field(default_factory=dict)
    save: list[tuple[str, str, str]] = field(default_factory=list)
    remove: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.save or self.remove)


def plan_keys(
    form: Mapping[str, list[str]],
    submitted: Mapping[str, str],
    old: Mapping[str, str],
    sections: tuple[Section, ...] = SECTIONS,
) -> KeyPlan:
    """Read the write-only key fields of the form and make `plan.values`: the submitted provider fields changed to
    match. `submitted` is not changed, so a refused form shows what was sent. Only the key fields of `sections`
    are read (a card save passes its own tables, so a forged `secret.<table>` of another card does nothing).

    - A typed key: saved as the block's entry for the block's new server; `api_key_name` names it and the key
      file is emptied.
    - "Remove": `api_key_name` is emptied and the entry deleted.
    - A block whose server changed (`old` holds the values of the file) and that keeps its saved key without a
      new one typed: the saved key is dropped, so a changed `base_url` can never receive it.
    - An entry that `old` names but no block names any more (another provider or server emptied it): deleted.
    An entry still named by another block is not deleted. The typed values are never put in a message."""
    from news_digest import keystore

    values = dict(submitted)
    plan = KeyPlan(values=values)
    for s in (s for s in key_sections() if s in sections):
        name_field = f"{s.id}.api_key_name"
        typed = form.get(SECRET_PREFIX + s.id) or []
        value = typed[0] if len(typed) == 1 else ""
        remove = (form.get(REMOVE_PREFIX + s.id) or [""])[0] == "on"
        new_server = keystore.server_of(effective_url(values, s.id))
        current = values.get(name_field, "").strip()
        if value.strip():
            try:
                keystore.check_value(value)
            except keystore.KeyStoreError as e:
                plan.errors.append(f"{name_field}: {e}")
                continue
            plan.save.append((s.id, new_server, value.strip()))
            values[name_field] = s.id
            values[f"{s.id}.api_key_file"] = ""
            if current and current != s.id:
                plan.remove.append(current)
            continue
        if not current:
            continue
        if remove:
            values[name_field] = ""
            plan.remove.append(current)
            plan.notes.append(f"The saved key of [{s.id}] was removed.")
        elif new_server != keystore.server_of(effective_url(old, s.id)):
            values[name_field] = ""
            plan.remove.append(current)
            plan.notes.append(f"[{s.id}] now uses another server, so its saved key was removed. Enter the key again.")
    still_named = {values.get(f"{s.id}.api_key_name", "").strip() for s in key_sections()}
    for s in key_sections():
        name = old.get(f"{s.id}.api_key_name", "").strip()
        if name and name not in still_named and name not in plan.remove:
            plan.remove.append(name)
            plan.notes.append(f"[{s.id}] no longer uses its saved key, so it was removed.")
    plan.remove = [n for n in dict.fromkeys(plan.remove) if n not in still_named]
    return plan


def saved_keys(values: Mapping[str, str], store: Path, master_default: Path) -> dict[str, Any]:
    """For each block that names a saved key: its `keystore.KeyStatus` (the info without the value, and why the
    current master key cannot read it), or None when the entry is missing."""
    from news_digest import keystore

    out: dict[str, Any] = {}
    for s in key_sections():
        name = values.get(f"{s.id}.api_key_name", "").strip()
        if name:
            out[s.id] = keystore.key_status(store, master_default, name)
    return out


# --- showing ----------------------------------------------------------------------------------------------


def form_text(value: Any) -> str:
    """A config value as the form shows it ("" for a key that is not set)."""
    if value is ce.MISSING or value is None:
        return ""
    if isinstance(value, list | tuple):
        return "\n".join(str(v) for v in value)
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def file_values(doc: Any) -> dict[str, str]:
    """Every form field filled from the file as written."""
    return {s.name(f): form_text(ce.get_value(doc, (*s.path, f.key))) for s, f in all_fields()}


PATH_FIELDS = frozenset(s.name(f) for s, f in all_fields() if f.widget == "path")


def placeholders(cfg: Config) -> dict[str, str]:
    """What applies to an empty field (said as "Default: ..." under it): the default of the config key, for a task
    the running [text] value, for the backup voice's voice and style those of [tts]."""
    out = {}
    for s, f in all_fields():
        source = s.defaults(cfg)
        value = getattr(source, f.key, None) if source is not None else None
        out[s.name(f)] = form_text(value)
    return out


def safe_to_show(values: Mapping[str, str]) -> dict[str, str]:
    """Values to put in the form (from the file or a refused form), without any value that looks like a key
    (checked per line, for the models list)."""
    return {k: ("" if any(SECRET_VALUE.match(line) for line in v.splitlines()) else v) for k, v in values.items()}


def without_paths(values: Mapping[str, str]) -> dict[str, str]:
    """`values` with every file path field (the key files) emptied: in login mode only admins see server paths."""
    return {k: "" if k in PATH_FIELDS else v for k, v in values.items()}


def filled(values: Mapping[str, str]) -> set[str]:
    """Ids of the sections with at least one value (their folded block starts open)."""
    return {s.id for s, f in all_fields() if values.get(s.name(f), "").strip()}


def key_file_note(raw: str) -> str | None:
    """A warning for a key file path: missing, not a file, or open to group or others. The file is never opened."""
    if not raw.strip():
        return None
    try:
        path = Path(raw.strip()).expanduser()
    except RuntimeError:
        return None
    if not path.is_absolute():
        return None  # the config check reports it
    try:
        st = path.stat()
    except FileNotFoundError:
        return "No file at this path yet."
    except OSError as e:
        return f"Cannot check this file ({e.strerror})."
    if not stat.S_ISREG(st.st_mode):
        return "This path is not a regular file."
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o077:
        return f"Group or others can access this file (mode {mode:03o}). Run: chmod 600 {path}"
    return None


def key_file_notes(values: Mapping[str, str]) -> dict[str, str]:
    notes = {}
    for s, f in all_fields():
        if f.widget == "path":
            note = key_file_note(values.get(s.name(f), ""))
            if note:
                notes[s.name(f)] = note
    return notes


# --- saving -----------------------------------------------------------------------------------------------


@dataclass
class SaveResult:
    errors: list[str] = field(default_factory=list)
    text: str | None = None  # the new file, when it passed every check
    changed: list[str] = field(default_factory=list)  # dotted keys that changed


def submitted(form: Mapping[str, list[str]]) -> dict[str, str]:
    """The form's provider fields as text (CRLF made LF). A field sent more than once counts as missing."""
    out = {}
    for s, f in all_fields():
        values = form.get(s.name(f)) or []
        out[s.name(f)] = values[0].replace("\r\n", "\n") if len(values) == 1 else ""
    return out


def build(doc: Any, values: Mapping[str, str], config_path: Path) -> SaveResult:
    """Apply the submitted values to `doc` (changed in place) and check the result with the load rules."""
    result = SaveResult()
    for s, f in all_fields():
        name = s.name(f)
        key = (*s.path, f.key)
        text = _normal(values.get(name, ""), f)
        if text == _normal(form_text(ce.get_value(doc, key)), f):
            continue  # unchanged: the line stays as written
        try:
            if text == "":
                ce.remove_value(doc, key)
            else:
                ce.set_value(doc, key, ce.toml_value(_read(f, text, name)))
        except (_FieldError, ce.EditError) as e:
            result.errors.append(str(e))  # the line stays as written, and the load rules still check the rest
            continue
        result.changed.append(name)
    new_text = ce.dumps(doc)
    try:
        parse_config(tomllib.loads(new_text), config_path)
    except ConfigError as e:
        result.errors += [short_error(m, config_path) for m in e.errors]
    except tomllib.TOMLDecodeError as e:  # tomlkit wrote something tomllib cannot read: never write it
        result.errors.append(f"the new file would not be valid TOML ({e}); edit it by hand")
    if not result.errors:
        result.text = new_text
    return result


class _FieldError(ValueError):
    pass


# --- errors of a refused form (F26) ----------------------------------------------------------------------------
#
# Every check says "<form field name>: <message>", like the config load rules ("text.timeout_s: must be an
# integer"), or a message without a field. `label_errors` turns them into the label of the field and the fix.


@dataclass(frozen=True)
class FormError:
    """One error of a refused form. `field`: the form field it is shown next to (None: only in the list at the
    top of the form, for a message about no field or a field that is not shown). `short`: the text next to the
    field ("Timeout: enter a whole number of seconds, like 600"); `text`: the text of the list, with its block
    ("Writing: Timeout: ...")."""

    text: str
    field: str | None = None
    short: str = ""

    @property
    def field_id(self) -> str:
        """The id of the field's control in the page (`provider_field` in _settings_macros.html)."""
        return "p-" + (self.field or "").replace(".", "-")


FIELDS_BY_NAME = {s.name(f): (s, f) for s, f in all_fields()}
_INDEX = re.compile(r"\[\d+\]$")  # "text.models[2]": an entry of a list field
_BETWEEN = re.compile(r"must be between (\S+) and (\S+)")


def label_errors(messages: list[str], examples: Mapping[str, str]) -> list[FormError]:
    """The errors of a refused form by field label, with the fix, in order, one per field (the first check that
    fails says it: a later one about the same field mostly repeats it). `examples`: the default of each field
    (`placeholders`), said as "like 600" in a number error."""
    out: list[FormError] = []
    seen: set[str] = set()
    for message in messages:
        name, _, rest = message.partition(": ")
        found = FIELDS_BY_NAME.get(_INDEX.sub("", name)) if rest else None
        if found is None:
            if message not in (e.text for e in out):
                out.append(FormError(message))
            continue
        name = _INDEX.sub("", name)
        if name in seen:
            continue
        seen.add(name)
        sec, f = found
        label, _, unit = f.label.partition(", ")
        short = f"{label}: {_fix(rest, f, unit, examples.get(name, ''))}"
        out.append(FormError(f"{sec.title}: {short}", None if f.widget == "hidden" else name, short))
    return out


def _fix(message: str, f: Field, unit: str, example: str) -> str:
    """A check's message as what to do: "must be an integer" is "enter a whole number of seconds, like 600"."""
    of = f" of {unit}" if unit else ""
    like = f", like {example.removesuffix('.0')}" if _is_number(example) else ""
    between = _BETWEEN.fullmatch(message)
    if between:
        return f"enter a number from {between[1]} to {between[2]}{of and ' (' + unit + ')'}"
    if message in ("must be an integer", "must be a whole number"):
        return f"enter a whole number{of}{like}"
    if message == "must be a number":
        return f"enter a number{of}{like}"
    if message.startswith("must be a date as YYYY-MM-DD"):
        return "enter a date as YYYY-MM-DD, like 2026-12-01"
    if message == "is required":
        return "fill this in" if f.kind != "date" else "enter the date you checked the prices"
    return message


def _is_number(text: str) -> bool:
    try:
        return math.isfinite(float(text))
    except ValueError:
        return False


def _normal(text: str, f: Field) -> str:
    """The text that counts for "did it change": stripped, and for lists one clean entry per line."""
    if f.kind == "lines":
        return "\n".join(line.strip() for line in text.splitlines() if line.strip())
    return text.strip()


def _read(f: Field, text: str, name: str) -> Any:
    if f.kind == "str":
        return text
    if f.kind == "lines":
        return text.split("\n")
    if f.kind == "int":
        try:
            return int(text)
        except ValueError:
            raise _FieldError(f"{name}: must be a whole number") from None
    if f.kind == "float":
        try:
            number = float(text)
        except ValueError:
            raise _FieldError(f"{name}: must be a number") from None
        if not math.isfinite(number):
            raise _FieldError(f"{name}: must be a number")
        return number
    if f.kind == "date":
        try:
            return dt.date.fromisoformat(text)
        except ValueError:
            raise _FieldError(f"{name}: must be a date as YYYY-MM-DD") from None
    raise ValueError(f.kind)


def short_error(message: str, config_path: Path) -> str:
    """A config error without the file name (the page says which file)."""
    prefix = f"{config_path}: "
    return message[len(prefix) :] if message.startswith(prefix) else message


def restart_keys(running: Config, loaded: Config) -> list[str]:
    """Parts read only at start that differ between the running config and the file."""
    out = []
    if running.server != loaded.server:
        out.append("[server]")
    if running.data_dir != loaded.data_dir:
        out.append("data_dir")
    if running.timezone != loaded.timezone:
        out.append("timezone")
    return out
