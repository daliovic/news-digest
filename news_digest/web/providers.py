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
import stat
import tomllib
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from news_digest import config_edit as ce
from news_digest.config import (
    FINDER_METHODS,
    SECRET_VALUE,
    STRUCTURED_MODES,
    TEXT_METHODS,
    TEXT_TASKS,
    TOKEN_PARAMS,
    TTS_PROVIDERS,
    URL,
    Config,
    ConfigError,
    TtsConfig,
    parse_config,
)

SHA_FIELD = "config_sha"


@dataclass(frozen=True)
class Field:
    """One config key in the form. `kind` sets how the text is read: str, int, float, lines (one per line, a list
    of strings) or date (YYYY-MM-DD). `widget` sets the HTML control: text, select, number, textarea, date, path
    (a key file path) or env (a key environment variable name)."""

    key: str
    label: str
    kind: str = "str"
    widget: str = "text"
    choices: tuple[str, ...] = ()
    help: str = ""


@dataclass(frozen=True)
class Section:
    """One config table. `id` is its dotted path ("text", "text.tasks.digest", "tts.prices"). `defaults` gives the
    object whose attribute of the same name is shown as the placeholder of an empty field (what applies when the
    key is not set). `test` is the kind of the provider "Test" button that belongs to it, if any."""

    id: str
    title: str
    fields: tuple[Field, ...]
    defaults: Callable[[Config], Any] = field(default=lambda cfg: None)
    note: str = ""
    test: str | None = None
    empty_label: str = "Default"  # the empty choice of a select ("Same as [text]" in a task override)

    @property
    def path(self) -> tuple[str, ...]:
        return tuple(self.id.split("."))

    def name(self, f: Field) -> str:
        """The form field name: the dotted config key."""
        return f"{self.id}.{f.key}"


def _key_fields(env_example: str) -> tuple[Field, ...]:
    return (
        Field(
            "api_key_name",
            "API key",
            widget="saved",
            help="Write only: a saved key is never shown again. It is stored encrypted, for this server only.",
        ),
        Field("api_key_file", "Key file", widget="path", help="Or: path to a file that holds the key (mode 600)."),
        Field(
            "api_key_env",
            "Key variable",
            widget="env",
            help=f"Optional: an environment variable that holds the key, like {env_example}. It wins over the file.",
        ),
    )


def _text_fields(*, top: bool) -> tuple[Field, ...]:
    blank = "" if top else "Empty: same as [text]."
    fields = [
        Field("method", "Method", widget="select", choices=TEXT_METHODS, help=blank),
        Field("model", "Model", help="Must be one of the models below." if top else blank),
    ]
    if top:
        fields.append(
            Field("models", "Models", kind="lines", widget="textarea", help="One per line. The run page offers these.")
        )
    fields += [
        Field("base_url", "Server URL", help="API methods only. OpenAI-compatible URLs end with /v1."),
        Field("structured", "Structured output", widget="select", choices=STRUCTURED_MODES),
        Field("token_param", "Output limit field", widget="select", choices=TOKEN_PARAMS, help="openai_compat only."),
        Field("timeout_s", "Timeout (s)", kind="int", widget="number"),
        Field("max_input_tokens", "Max input tokens", kind="int", widget="number"),
        Field("max_output_tokens", "Max output tokens", kind="int", widget="number"),
        Field("max_budget_usd", "Max budget (USD)", kind="float", widget="number", help="claude_cli only."),
        *_key_fields("OPENROUTER_API_KEY"),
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
    Field("provider", "Provider", widget="select", choices=TTS_PROVIDERS),
    Field("model", "Model"),
    Field("voice", "Voice"),
    Field("style", "Style"),
    Field("base_url", "Server URL", help="openai_compat only (for example OpenRouter)."),
    *_key_fields("GEMINI_API_KEY"),
    Field("daily_request_cap", "Daily request cap", kind="int", widget="number", help="Counts failed requests too."),
    Field("min_interval_s", "Wait between sections (s)", kind="float", widget="number"),
    Field("quota_reset", "Quota resets in time zone", help="An IANA name, like America/Los_Angeles."),
)

TEXT_SECTIONS = (
    Section("text", "Text", _text_fields(top=True), defaults=lambda cfg: cfg.text, test="text"),
    Section(
        "text.prices",
        "Text prices",
        PRICE_FIELDS,
        note="API methods only. They belong to the [text] model. Leave all three empty to remove them.",
    ),
    *(
        Section(
            f"text.tasks.{task}",
            f"Task override: {task}",
            _text_fields(top=False),
            defaults=lambda cfg: cfg.text,
            note="Empty fields use the [text] value.",
            empty_label="Same as [text]",
        )
        for task in TEXT_TASKS
    ),
)
TTS_SECTIONS = (
    Section("tts", "Speech", TTS_FIELDS, defaults=lambda cfg: cfg.tts, test="tts"),
    Section("tts.prices", "Speech prices", PRICE_FIELDS, note="Leave all three empty to remove them."),
)


def _fallback_defaults(cfg: Config) -> TtsConfig:
    """What an empty fallback field means: the saved [tts.fallback] values, or (none yet) the voice and style
    of [tts] and the [tts] defaults."""
    return cfg.tts.fallback or TtsConfig(voice=cfg.tts.voice, style=cfg.tts.style)


TTS_FALLBACK_SECTIONS = (
    Section(
        "tts.fallback",
        "Backup voice",
        TTS_FIELDS,
        defaults=_fallback_defaults,
        note=(
            "Optional. Used only when the main provider fails a section (a 429 or a server error): that section "
            "and the rest of the job use it. Provider and model are required. Empty every field to remove it."
        ),
        test="tts_fallback",
        empty_label="Not set",
    ),
    Section(
        "tts.fallback.prices",
        "Speech fallback prices",
        PRICE_FIELDS,
        note="Prices of the fallback model. Leave all three empty to remove them.",
    ),
)


class _FinderDefaults:
    """The placeholders of the [source_finder] block: its own keys, else the keys of its `text` part."""

    def __init__(self, cfg: Config):
        self._finder = cfg.source_finder

    def __getattr__(self, name: str) -> Any:
        if hasattr(self._finder, name):
            return getattr(self._finder, name)
        return getattr(self._finder.text, name)


FINDER_FIELDS = (
    Field("method", "Method", widget="select", choices=FINDER_METHODS, help="Each with its web search tool only."),
    Field("model", "Model"),
    Field("base_url", "Server URL", help="openai_compat: OpenRouter only (https://openrouter.ai/api/v1)."),
    *(f for f in _text_fields(top=False) if f.key not in ("method", "model", "base_url")),
    Field("max_candidates", "Feeds asked for", kind="int", widget="number", help="1 to 20 per search."),
    Field("min_recent_items", "Recent items needed", kind="int", widget="number", help="In the last 14 days."),
    Field(
        "search_max_uses",
        "Searches per call",
        kind="int",
        widget="number",
        help="Every method (claude_cli: extra turns).",
    ),
    Field("search_max_results", "Results per search", kind="int", widget="number", help="OpenRouter only."),
    Field(
        "search_price_usd",
        "Price per search (USD)",
        kind="float",
        widget="number",
        help="For the estimate and the cost, for example 0.01 for Anthropic. Empty with OpenRouter: Exa's price.",
    ),
)
FINDER_SECTIONS = (
    Section(
        "source_finder",
        "Source finder",
        FINDER_FIELDS,
        defaults=_FinderDefaults,
        test="source_finder",
        note="The model of Find sources. It gets web search and no other tool.",
    ),
    Section(
        "source_finder.prices",
        "Source finder prices",
        PRICE_FIELDS,
        note="API methods only. They belong to the [source_finder] model. Leave all three empty to remove them.",
    ),
)
SECTIONS = TEXT_SECTIONS + TTS_SECTIONS + TTS_FALLBACK_SECTIONS + FINDER_SECTIONS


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
)
JOB_IDS = {j.id: j for j in JOBS}


def job_of(section_id: str) -> str:
    """The job (card) a config table belongs to."""
    return next(j.id for j in JOBS if any(s.id == section_id for s in j.sections))


def job_values(form: Mapping[str, list[str]], job: str, current: Mapping[str, str]) -> dict[str, str]:
    """The values a save of one card applies: the card's fields as submitted (see `submitted`) over `current` (the
    file as written) for every other field, so a card never changes another card's tables."""
    out = dict(current)
    sent = submitted(form)
    for s in JOB_IDS[job].sections:
        for f in s.fields:
            out[s.name(f)] = sent[s.name(f)]
    return out


KNOWN_SERVERS = (  # host (and port) of a base_url, to the name a card shows
    ("openrouter.ai", "OpenRouter"),
    ("generativelanguage.googleapis.com", "Google Gemini"),
    ("api.anthropic.com", "Anthropic"),
    ("localhost:20128", "9router"),  # NINEROUTER_PORT
    ("127.0.0.1:20128", "9router"),
)
METHOD_LABELS = {
    "claude_cli": "Claude Code",
    "codex_cli": "Codex CLI",
    "openai_compat": "OpenAI-compatible server",
    "anthropic_compat": "Anthropic-compatible server",
    "gemini": "Google Gemini",
}


def provider_label(method: str, base_url: str | None) -> str:
    """The provider of a block in plain words: a known server by name, else the kind of server and its host."""
    if method == "gemini" or (method in ("claude_cli", "codex_cli")):
        return METHOD_LABELS[method]
    url = (base_url or "").strip()
    try:
        parts = urllib.parse.urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        host, port = "", None
    where = f"{host}:{port}" if port else host
    for known, name in KNOWN_SERVERS:
        if where == known or (":" not in known and host == known):
            return name
    label = METHOD_LABELS.get(method, method)
    return f"{label} ({where})" if where else label


# --- presets ----------------------------------------------------------------------------------------------
#
# A preset fills the provider keys of one block (spec section 3, "Presets"): never the model, which the user picks
# with "Fetch models" (model ids come from the provider's list, never from memory). It changes only the form: the
# page comes back with the fields filled and nothing is written until "Save providers".

NINEROUTER_PORT = 20128  # 9router's default port (docs/9router.md)


@dataclass(frozen=True)
class Preset:
    """Values for one provider block. `values` holds the provider keys it sets (an empty value removes the key).
    `key_file` is the suggested key file ("" for a server without a key). `url`: "fixed" uses the URL in
    `values`; "typed" needs the URL the user types (a remote server); "optional" uses the typed URL, else the one
    in `values`. `note` is said after the fields were filled."""

    id: str
    label: str
    values: Mapping[str, str]
    key_file: str = ""
    url: str = "fixed"
    note: str = ""


TEXT_PRESETS = (
    Preset(
        "openrouter",
        "OpenRouter",
        {
            "method": "openai_compat",
            "base_url": "https://openrouter.ai/api/v1",
            "structured": "json_schema",
            "token_param": "max_tokens",
        },
        key_file="~/.config/openrouter/api-key",
    ),
    Preset(
        "gemini",
        "Google Gemini (OpenAI-compatible endpoint)",
        {
            "method": "openai_compat",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "structured": "json_schema",
            "token_param": "max_tokens",
        },
        key_file="~/.config/gemini/api-key",
    ),
    Preset(
        "anthropic",
        "Anthropic",
        {
            "method": "anthropic_compat",
            "base_url": "https://api.anthropic.com",
            "structured": "json_schema",
            "token_param": "",
        },
        key_file="~/.config/anthropic/api-key",
    ),
    Preset(
        "9router-local",
        "9router (on this machine)",
        {
            "method": "openai_compat",
            "base_url": f"http://localhost:{NINEROUTER_PORT}/v1",
            "structured": "none",
            "token_param": "max_tokens",
        },
        key_file="~/.config/9router/api-key",
        note="9router drops structured output for some providers, so structured is none (see docs/9router.md).",
    ),
    Preset(
        "9router-remote",
        "9router (remote server)",
        {"method": "openai_compat", "base_url": "", "structured": "none", "token_param": "max_tokens"},
        key_file="~/.config/9router/api-key",
        url="typed",
        note="9router drops structured output for some providers, so structured is none (see docs/9router.md).",
    ),
    Preset(
        "local",
        "Local OpenAI-compatible server",
        {
            "method": "openai_compat",
            "base_url": "http://localhost:8080/v1",
            "structured": "none",
            "token_param": "max_tokens",
        },
        url="optional",
        note="Local servers differ: structured is none (the app checks every answer); try json_schema if yours "
        "supports it.",
    ),
)
TTS_PRESETS = (
    Preset("gemini", "Google Gemini", {"provider": "gemini", "base_url": ""}, key_file="~/.config/gemini/api-key"),
    Preset(
        "openrouter",
        "OpenRouter",
        {"provider": "openai_compat", "base_url": "https://openrouter.ai/api/v1"},
        key_file="~/.config/openrouter/api-key",
    ),
)
PRESETS: dict[str, tuple[Preset, ...]] = {"text": TEXT_PRESETS, "tts": TTS_PRESETS, "tts.fallback": TTS_PRESETS}
GEMINI_TTS_URL = "https://generativelanguage.googleapis.com/v1beta"  # what an empty [tts] base_url means


@dataclass
class PresetResult:
    values: dict[str, str]
    errors: list[str] = field(default_factory=list)
    note: str = ""


def find_preset(section: str, preset_id: str) -> Preset | None:
    return next((p for p in PRESETS.get(section, ()) if p.id == preset_id), None)


def preset_url(typed: str) -> str | None:
    """The typed server URL of a preset: `https://` is added when no scheme is given and `/v1` when there is no
    path. None when it is not an http or https URL."""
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


def apply_preset(values: Mapping[str, str], section: str, preset_id: str, typed_url: str = "") -> PresetResult:
    """The form values with one block filled from a preset. The model fields are left as they are. The key
    source is kept only when the method and the server (scheme, host and port) stay the same, so a key never
    goes to another server unseen; otherwise the key file becomes the preset's suggestion and the key variable is
    emptied. A `[text]` preset that changes the server is refused while a task override sets only one of its
    server and key source: that task would take the other half from `[text]` (see `_mixed_overrides`)."""
    out = dict(values)
    preset = find_preset(section, preset_id)
    if preset is None:
        return PresetResult(out, [f"{section}: choose a preset first"])
    filled = dict(preset.values)
    if preset.url != "fixed":
        url = preset_url(typed_url)
        if url is None and (preset.url == "typed" or typed_url.strip()):
            message = "type the server URL" if not typed_url.strip() else "the server URL must be an http(s) URL"
            return PresetResult(out, [f"{section}: {message} for the preset {preset.label}"])
        if url is not None:
            filled["base_url"] = url
    kind = "provider" if section.startswith("tts") else "method"
    old = (values.get(f"{section}.{kind}", "").strip(), _server(values.get(f"{section}.base_url", ""), section))
    new = (filled[kind], _server(filled["base_url"], section))
    key_names = (f"{section}.api_key_name", f"{section}.api_key_file", f"{section}.api_key_env")
    if section == "text" and old != new:
        mixed = _mixed_overrides(values)
        if mixed:
            return PresetResult(out, mixed)
    for key, value in filled.items():
        out[f"{section}.{key}"] = value
    kept = old == new and any(out.get(k, "").strip() for k in key_names)
    if not kept:
        out[f"{section}.api_key_name"] = ""  # a saved key belongs to its server (the save removes it)
        out[f"{section}.api_key_file"] = preset.key_file
        out[f"{section}.api_key_env"] = ""
    parts = [f"Filled from the preset {preset.label}. Nothing is saved yet."]
    if preset.note:
        parts.append(preset.note)
    if kept:
        parts.append("The key stays as it was (same server).")
    elif preset.key_file:
        parts.append(f"Paste the key in the API key field, or put it in {preset.key_file} (mode 600).")
    else:
        parts.append("No key is set; add a key file if your server needs one.")
    parts.append("Save, then use Fetch models to pick a model from the server's list, and save again.")
    return PresetResult(out, note=" ".join(parts))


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
                f"{prefix[:-1]} has its own key source but takes the server URL from [text]: with this preset its "
                "key would go to the new server. Set its server URL, or empty its key fields, then fill again"
            )
        elif has_url and not has_key:
            errors.append(
                f"{prefix[:-1]} has its own server URL but takes the key source from [text]: with this preset the "
                "new key would go to its server. Set its key file or key variable, or empty its server URL, then "
                "fill again"
            )
    return errors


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
    - An entry that `old` names but no block names any more (a preset that changed the server emptied it): deleted.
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
                plan.errors.append(f"{s.id}: {e}")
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
    """What applies to an empty field: the default, or for a task the [text] value."""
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
        except _FieldError as e:
            result.errors.append(str(e))
            continue
        except ce.EditError as e:
            result.errors.append(str(e))
            continue
        result.changed.append(name)
    if result.errors:
        return result
    new_text = ce.dumps(doc)
    try:
        parse_config(tomllib.loads(new_text), config_path)
    except ConfigError as e:
        result.errors = [short_error(m, config_path) for m in e.errors]
        return result
    except tomllib.TOMLDecodeError as e:  # tomlkit wrote something tomllib cannot read: never write it
        result.errors = [f"the new file would not be valid TOML ({e}); edit it by hand"]
        return result
    result.text = new_text
    return result


class _FieldError(ValueError):
    pass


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
