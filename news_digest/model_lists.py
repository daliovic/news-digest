"""Model lists: the free list of model ids of each provider (W13, spec section 3 "Model lists").

Research: docs/research/model-lists.md. The calls never call a model, never search and use no quota:

- `openai_compat` text: `GET {base_url}/models` (OpenRouter lists text output models by default).
- `openai_compat` TTS on OpenRouter: `GET {base_url}/models?output_modalities=speech`; elsewhere `GET /models`.
- `anthropic_compat`: `GET {base_url}/v1/models?limit=1000`, then `after_id` while `has_more`.
- `gemini` TTS: `GET {base_url}/models?pageSize=1000`, then `pageToken`; only the models with both
  `generateContent` and `countTokens` (the two methods the TTS adapter calls). Gemini has no output field.
- `claude_cli`: no list command. The choices are the aliases the CLI resolves itself; nothing is fetched.

The request goes only to the saved `base_url`, through the text transport (`http.client`: no redirect, a total
timeout, at most 16 MB). The key goes only in a header and every message passes the Redactor.
"""

import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from news_digest.config import Config, TextConfig, TtsConfig
from news_digest.keystore import KeyRef

CLAUDE_ALIASES = ("fable", "opus", "sonnet", "haiku")  # Claude Code docs, "Model configuration" (2026-11-30)
CACHE_S = 600.0  # a fetched list is kept this long in memory
MAX_PAGES = 10  # paged lists (Anthropic, Gemini): never more requests than this
LIST_TIMEOUT_S = 30.0
OPENROUTER_HOST = "openrouter.ai"
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_METHODS = ("generateContent", "countTokens")
GEMINI_TTS_NOTE = "this list does not tell TTS models from text models"
# The provider form blocks that have a model field, in page order.
SECTIONS = ("text", "text.tasks.shortlist", "text.tasks.understand", "text.tasks.digest", "text.tasks.radio_script",
            "tts", "tts.fallback", "source_finder")  # fmt: skip


class ListError(Exception):
    """The list could not be fetched. The message never holds the key."""


@dataclass(frozen=True)
class Target:
    """What to list: a text method or a TTS provider, with its server and key source. Equal targets share one
    cached list."""

    kind: str  # "text" or "tts"
    method: str  # a text method, or a TTS provider
    base_url: str | None
    api_key_file: Path | None
    api_key_env: str | None
    api_key_saved: "KeyRef | None" = None
    table: str = field(default="text", compare=False)  # for messages: the config table

    @property
    def host(self) -> str:
        if self.method == "claude_cli":
            return "claude"
        url = self.base_url or (GEMINI_BASE_URL if self.method == "gemini" else "")
        return urllib.parse.urlsplit(url).hostname or url or self.method


@dataclass(frozen=True)
class ModelList:
    """The ids of one target. `listed` is True for a list the provider gave (a model not in it gets a warning);
    False for the `claude_cli` aliases, which are choices only."""

    ids: tuple[str, ...]
    source: str  # where the list comes from, for the page ("openrouter.ai", "Claude Code aliases")
    listed: bool
    fetched_at: float = 0.0  # time.time() of the fetch
    note: str = ""  # a limit of this list, said wherever it is used (Gemini: TTS and text models look the same)
    combos: tuple[str, ...] = ()  # ids the list marks `owned_by: "combo"` (a 9router combo of several models)

    def knows(self, model: str) -> bool:
        return model in self.ids


def text_target(cfg: TextConfig, table: str) -> Target:
    return Target("text", cfg.method, cfg.base_url, cfg.api_key_file, cfg.api_key_env, cfg.api_key_saved, table)


def tts_target(cfg: TtsConfig, table: str) -> Target:
    return Target("tts", cfg.provider, cfg.base_url, cfg.api_key_file, cfg.api_key_env, cfg.api_key_saved, table)


def section_target(cfg: Config, section: str) -> tuple[Target, tuple[str, ...]] | None:
    """The saved target of one form block and the models it names (for `[text]`: `model` and `models`). A task
    without its own table lists the provider of `[text]` and names no model (`[text]` has its own warning). None
    when there is no `[tts.fallback]`. A text block with no model names none."""
    if section == "text":
        return text_target(cfg.text, "text"), _unique((cfg.text.model, *cfg.text.models))
    if section.startswith("text.tasks."):
        task = section.removeprefix("text.tasks.")
        own = task in cfg.text_tasks
        tc = cfg.text_for(task)
        return text_target(tc, section), _unique((tc.model,)) if own else ()
    if section == "tts":
        return tts_target(cfg.tts, "tts"), (cfg.tts.model,)
    if section == "tts.fallback":
        fb = cfg.tts.fallback
        return (tts_target(fb, "tts.fallback"), (fb.model,)) if fb is not None else None
    if section == "source_finder":
        tc = cfg.source_finder.text
        return text_target(tc, "source_finder"), _unique((tc.model,))
    raise ValueError(f"unknown section: {section}")


def _unique(items: tuple[str | None, ...]) -> tuple[str, ...]:
    """The models without repeats, and without the None of a text block with no model (doctor reports it)."""
    return tuple(m for m in dict.fromkeys(items) if m is not None)


# --- fetching ----------------------------------------------------------------------------------------------


def fetch(target: Target, transport: Any = None, environ: Mapping[str, str] | None = None) -> ModelList:
    """The model list of one target. Raises ListError (the message names the host, never the key)."""
    if target.method == "claude_cli":
        return ModelList(CLAUDE_ALIASES, "Claude Code aliases", listed=False, fetched_at=time.time())
    from news_digest.textgen.base import TextGenError
    from news_digest.textgen.http_api import HttpTransport
    from news_digest.tts.base import TtsError

    transport = transport or HttpTransport()
    combos: list[str] = []
    try:
        key = _key(target, environ)
        if target.kind == "tts" and target.method == "gemini":
            ids = _gemini(target, key, transport)
        elif target.method == "anthropic_compat":
            ids = _anthropic(target, key, transport)
        elif target.method == "openai_compat":
            ids, combos = _openai(target, key, transport)
        else:
            raise ListError(f"{target.table}: no model list for {target.method}")
    except (TextGenError, TtsError) as e:
        raise ListError(str(e) or type(e).__name__) from None
    note = GEMINI_TTS_NOTE if target.kind == "tts" and target.method == "gemini" else ""
    return ModelList(
        tuple(sorted(set(ids))),
        target.host,
        listed=True,
        fetched_at=time.time(),
        note=note,
        combos=tuple(sorted(set(combos))),
    )


def _key(target: Target, environ: Mapping[str, str] | None) -> str | None:
    """The key as the "Test" reads it: optional for a text method (local servers), required for TTS."""
    if target.kind == "tts":
        from news_digest.tts.base import read_api_key

        return read_api_key(target.api_key_file, target.api_key_env, environ, target.table, target.api_key_saved)
    from news_digest.textgen.http_api import load_key

    tc = TextConfig(
        api_key_file=target.api_key_file, api_key_env=target.api_key_env, api_key_saved=target.api_key_saved
    )
    return load_key(tc, environ)


def _get(transport: Any, url: str, headers: dict[str, str], key: str | None, where: str) -> Any:
    from news_digest.textgen.http_api import Redactor, base_headers, parse_json, raise_for_status

    redact = Redactor(key)
    response = transport.request("GET", url, base_headers(headers), None, LIST_TIMEOUT_S, threading.Event(), redact)
    raise_for_status(response, where, redact)
    return parse_json(response, where, redact)


def _base(target: Target) -> str:
    if not target.base_url:
        raise ListError(f"{target.table}.base_url is required for {target.method}")
    return target.base_url.rstrip("/")


def _openai(target: Target, key: str | None, transport: Any) -> tuple[list[str], list[str]]:
    """The ids, and the ids marked `owned_by: "combo"` (9router lists its combos this way)."""
    base = _base(target)
    url = f"{base}/models"
    if target.kind == "tts" and target.host == OPENROUTER_HOST:
        url += "?output_modalities=speech"  # OpenRouter lists text output models unless asked
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    data = _get(transport, url, headers, key, f"models: {target.host}")
    items = data.get("data") if isinstance(data, dict) else None
    ids = _ids(items, "id", target)
    combos = [x["id"] for x in items if isinstance(x, dict) and x.get("owned_by") == "combo" and x.get("id") in ids]
    return ids, combos


def _anthropic(target: Target, key: str | None, transport: Any) -> list[str]:
    from news_digest.textgen.anthropic_compat import ANTHROPIC_HOST, ANTHROPIC_VERSION

    base = _base(target)
    if target.host == ANTHROPIC_HOST and not key:
        raise ListError("the Anthropic API needs a key (set api_key_file or api_key_env)")
    headers = {"anthropic-version": ANTHROPIC_VERSION}
    if key:
        headers["x-api-key"] = key
    ids: list[str] = []
    after = None
    for _ in range(MAX_PAGES):
        query = {"limit": "1000", **({"after_id": after} if after else {})}
        data = _get(transport, f"{base}/v1/models?{urllib.parse.urlencode(query)}", headers, key,
                    f"models: {target.host}")  # fmt: skip
        if not isinstance(data, dict):
            raise ListError(f"models: {target.host}: the answer is not a JSON object")
        ids += _ids(data.get("data"), "id", target)
        after = data.get("last_id")
        if data.get("has_more") is not True or not isinstance(after, str) or not after:
            return ids
    raise ListError(f"models: {target.host}: more than {MAX_PAGES} pages")


def _gemini(target: Target, key: str | None, transport: Any) -> list[str]:
    base = (target.base_url or GEMINI_BASE_URL).rstrip("/")
    headers = {"x-goog-api-key": key} if key else {}
    ids: list[str] = []
    token = None
    for _ in range(MAX_PAGES):
        query = {"pageSize": "1000", **({"pageToken": token} if token else {})}
        data = _get(transport, f"{base}/models?{urllib.parse.urlencode(query)}", headers, key,
                    f"models: {target.host}")  # fmt: skip
        if not isinstance(data, dict):
            raise ListError(f"models: {target.host}: the answer is not a JSON object")
        models = data.get("models", [])
        if not isinstance(models, list):
            raise ListError(f"models: {target.host}: the answer has no model list")
        for m in models:
            if not isinstance(m, dict) or not isinstance(m.get("name"), str):
                continue
            methods = m.get("supportedGenerationMethods")
            if isinstance(methods, list) and all(x in methods for x in GEMINI_METHODS):
                ids.append(m["name"].removeprefix("models/"))
        token = data.get("nextPageToken")
        if not isinstance(token, str) or not token:
            return ids
    raise ListError(f"models: {target.host}: more than {MAX_PAGES} pages")


def _ids(items: Any, name: str, target: Target) -> list[str]:
    if not isinstance(items, list):
        raise ListError(f"models: {target.host}: the answer has no model list")
    return [x[name] for x in items if isinstance(x, dict) and isinstance(x.get(name), str) and x[name]]


# --- cache -------------------------------------------------------------------------------------------------


class ModelLists:
    """Fetched lists kept in memory for CACHE_S seconds per target. A failed fetch is not kept. Tests pass a
    fake transport and clock."""

    def __init__(
        self,
        transport: Any = None,
        environ: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.transport = transport
        self.environ = environ
        self.clock = clock
        self._lock = threading.Lock()
        self._lists: dict[Target, tuple[float, ModelList]] = {}

    def get(self, target: Target) -> ModelList | None:
        """The cached list, or None (no network call)."""
        with self._lock:
            entry = self._lists.get(target)
            if entry is None:
                return None
            if self.clock() - entry[0] > CACHE_S:
                del self._lists[target]
                return None
            return entry[1]

    def fetch(self, target: Target) -> ModelList:
        """The cached list, else a new one from the provider. Raises ListError."""
        cached = self.get(target)
        if cached is not None:
            return cached
        result = fetch(target, self.transport, self.environ)
        with self._lock:
            self._lists[target] = (self.clock(), result)
        return result


def claude_resolved(events: Iterable[dict]) -> dict[str, str]:
    """`{requested model: resolved id}` from the `claude_cli` init details of one job's events (the last one
    wins). Values are cut and must be one short line, because the page shows them."""
    out: dict[str, str] = {}
    for event in events:
        if event.get("type") != "detail" or event.get("source") != "claude_cli" or event.get("subtype") != "init":
            continue
        asked, got = event.get("requested_model"), event.get("resolved_model")
        if isinstance(asked, str) and isinstance(got, str) and asked and got:
            out[asked[:200]] = " ".join(got.split())[:200]
    return out


def unknown(models: tuple[str, ...], found: ModelList) -> list[str]:
    """The models that a provider list does not name (none for the claude_cli aliases, which are not a list)."""
    if not found.listed:
        return []
    return [m for m in models if not found.knows(m)]
