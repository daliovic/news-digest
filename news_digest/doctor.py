"""`news-digest doctor`: check the install and the config without using any quota (plan T9.1).

Checks: Python, uv, ffmpeg and numpy for radio, the config, key files, the data folder (profile and sources),
the free check of each text method (in the Docker image, claude_cli and codex_cli fail: they are not
installed there), the free TTS check, every configured model against its provider's free model
list (spec section 3, "Model lists"), Tailscale (in tailscale mode), the login settings and accounts (in login
mode) and the ports. With radio off, the radio checks
(ffmpeg, numpy, the TTS key, the TTS check and the TTS models) are skipped with one info line.

Rules:
- It never calls a model and never sends a TTS request. The text checks are `ClaudeCli.auth_status()` (runs
  `claude auth status`) and the API adapters' `check_connection()` (one GET). The TTS check is
  `news_digest.tts.connection.check_connection()` (one GET). The model lists are `model_lists.fetch()` (one GET,
  or a few for a paged list), once per distinct provider.
- It never prints a key. Key files are read only to see that they are not empty; messages name the file or the
  environment variable, never the value. Provider messages are already redacted by the adapters.
- It writes nothing: a missing data folder is reported, not created.
"""

import importlib.util
import os
import shutil
import sqlite3
import stat
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from news_digest import keystore
from news_digest.accounts import accounts_db_path
from news_digest.config import (
    API_TEXT_METHODS,
    ENV_IN_CONTAINER,
    LOOPBACK_BINDS,
    TEXT_TASKS,
    Config,
    ConfigError,
    TextConfig,
    TtsConfig,
    load_config,
    no_model_message,
)
from news_digest.ports import port_free
from news_digest.profile import missing_areas

MIN_PYTHON = (3, 12)
SHOWN_ERRORS = 5  # sources.json errors shown before "and N more"

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"
CLI_METHODS = ("claude_cli", "codex_cli")
IN_IMAGE = (
    "{method} is not supported in the Docker image (the CLI and its login are not in it). Use an API method "
    "(openai_compat or anthropic_compat), or the uv install for {method} (docs/docker.md)"
)
RADIO_OFF = "radio is off ([radio] enabled): ffmpeg, numpy and the TTS key and check are skipped"


@dataclass(frozen=True)
class Check:
    status: str  # ok | warn | fail | info
    name: str
    detail: str

    def line(self) -> str:
        return f"[{self.status}]".ljust(7) + f"{self.name}: {self.detail}"


def _claude_auth() -> Any:
    from news_digest.textgen.claude_cli import ClaudeCli

    return ClaudeCli().auth_status()


def _text_check(cfg: TextConfig) -> Any:
    if cfg.method == "openai_compat":
        from news_digest.textgen.openai_compat import check_connection
    else:
        from news_digest.textgen.anthropic_compat import check_connection
    return check_connection(cfg)


def _tts_check(cfg: TtsConfig, table: str) -> Any:
    from news_digest.tts.connection import check_connection

    return check_connection(cfg, table=table)


def _model_list(target: Any) -> Any:
    from news_digest import model_lists

    return model_lists.fetch(target)


def _tailscale(port: int) -> Any:
    from news_digest.web.security import detect_tailscale

    return detect_tailscale(port)


@dataclass
class Probes:
    """Everything doctor looks at outside the config. Tests replace these with fakes."""

    which: Callable[[str], str | None] = shutil.which
    python_version: tuple[int, ...] = tuple(sys.version_info[:3])
    has_module: Callable[[str], bool] = lambda name: importlib.util.find_spec(name) is not None
    claude_auth: Callable[[], Any] = _claude_auth
    text_check: Callable[[TextConfig], Any] = _text_check
    tts_check: Callable[[TtsConfig, str], Any] = _tts_check
    model_list: Callable[[Any], Any] = _model_list
    port_free: Callable[[int], bool] = port_free
    tailscale: Callable[[int], Any] = _tailscale
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)


def in_container(p: Probes) -> bool:
    """Running in the Docker image (it sets NEWS_DIGEST_CONTAINER=1)."""
    return p.environ.get(ENV_IN_CONTAINER, "") == "1"


def run_doctor(config_arg: str | None, probes: Probes | None = None) -> list[Check]:
    p = probes or Probes()
    checks = [*_check_tools(p)]
    try:
        cfg = load_config(config_arg, p.environ)
    except ConfigError as e:
        checks += [Check(FAIL, "config", err) for err in e.errors]
        checks.append(Check(INFO, "other checks", "skipped until the config loads"))
        return checks
    checks.append(Check(OK, "config", f"{cfg.path} loads"))
    checks += [Check(WARN, "config", w) for w in cfg.warnings]
    checks += _check_radio_tools(cfg, p)
    checks += _check_keys(cfg, p)
    checks += _check_master_key(cfg, p)
    checks += _check_data(cfg)
    checks += _check_text(cfg, p)
    checks += _check_tts(cfg, p)
    checks += _check_search(cfg, p)
    lists: dict[Any, Any] = {}
    checks += _check_models(cfg, p, lists)
    checks += _check_9router(cfg, lists)
    checks += _check_server(cfg, p)
    return checks


def failed(checks: Iterable[Check]) -> bool:
    return any(c.status == FAIL for c in checks)


# --- tools -------------------------------------------------------------------------------------------------


def _check_tools(p: Probes) -> list[Check]:
    version = ".".join(str(n) for n in p.python_version)
    need = ".".join(str(n) for n in MIN_PYTHON)
    out = [
        Check(OK, "python", version)
        if tuple(p.python_version[:2]) >= MIN_PYTHON
        else Check(FAIL, "python", f"{version} is too old (needs {need} or newer)")
    ]
    if in_container(p):
        out.append(Check(INFO, "uv", "not needed in the Docker image (upgrade by pulling a newer image)"))
        return out
    uv = p.which("uv")
    out.append(
        Check(OK, "uv", uv)
        if uv
        else Check(WARN, "uv", "not found on PATH (needed to install and upgrade: https://docs.astral.sh/uv/)")
    )
    return out


def _check_radio_tools(cfg: Config, p: Probes) -> list[Check]:
    if not cfg.radio.enabled:
        # The owner's decision of 2026-11-29: with radio off, ffmpeg, numpy, the TTS key and the TTS check are skipped,
        # and this one line says so.
        return [Check(INFO, "radio", RADIO_OFF)]
    out = []
    ffmpeg = p.which("ffmpeg")
    out.append(
        Check(OK, "ffmpeg", ffmpeg)
        if ffmpeg
        else Check(FAIL, "ffmpeg", "not found on PATH (radio needs it: install ffmpeg from your OS packages)")
    )
    out.append(
        Check(OK, "numpy", "installed")
        if p.has_module("numpy")
        else Check(FAIL, "numpy", "not installed (radio needs the [radio] extra: news-digest[radio])")
    )
    return out


# --- keys --------------------------------------------------------------------------------------------------


def _text_configs(cfg: Config) -> list[tuple[str, TextConfig]]:
    """[text] and each task override that differs from it, without repeats."""
    out: list[tuple[str, TextConfig]] = [("text", cfg.text)]
    for task in TEXT_TASKS:
        tc = cfg.text_for(task)
        if all(tc != seen for _, seen in out):
            out.append((f"text.tasks.{task}", tc))
    return out


def _check_keys(cfg: Config, p: Probes) -> list[Check]:
    out = []
    seen: set[tuple[Any, ...]] = set()
    for where, tc in _text_configs(cfg):
        source = (tc.api_key_file, tc.api_key_env, tc.api_key_saved)
        if tc.method not in API_TEXT_METHODS or source in seen:
            continue
        seen.add(source)
        if tc.api_key_file is None and tc.api_key_env is None and tc.api_key_saved is None:
            out.append(Check(INFO, f"{where} key", "none set (fine for a local server that needs no key)"))
        else:
            out.append(_key_check(f"{where} key", tc.api_key_file, tc.api_key_env, "api_key", p, tc.api_key_saved))
    if cfg.radio.enabled:
        t = cfg.tts
        out.append(_key_check("tts key", t.api_key_file, t.api_key_env, "api_key", p, t.api_key_saved))
        fb = cfg.tts.fallback
        if fb is not None:
            out.append(_key_check("tts fallback key", fb.api_key_file, fb.api_key_env, "api_key", p, fb.api_key_saved))
    if cfg.reddit is not None:
        r = cfg.reddit
        out.append(_key_check("reddit secret", r.client_secret_file, r.client_secret_env, "client_secret", p))
    return out


def _key_check(
    name: str,
    key_file: Path | None,
    key_env: str | None,
    field_name: str,
    p: Probes,
    saved: keystore.KeyRef | None = None,
) -> Check:
    """Where the key comes from and whether it is there. The value is never shown."""
    if key_env and p.environ.get(key_env, "").strip():
        return Check(OK, name, f"from the environment variable {key_env} (set)")
    if saved is not None:
        prefix = f"{key_env} is not set; " if key_env else ""
        try:
            keystore.read_key(saved, p.environ)  # decrypts, to prove the master key fits; the value is dropped
        except keystore.KeyStoreError as e:
            return Check(FAIL, name, f"{prefix}{e}")
        return Check(OK, name, f"{prefix}saved key {saved.name!r} (encrypted, for {saved.server or 'its provider'})")
    if key_file is None:
        return Check(FAIL, name, f"the environment variable {key_env} is not set and no {field_name}_file is given")
    prefix = f"{key_env} is not set; " if key_env else ""
    try:
        info = key_file.stat()
    except FileNotFoundError:
        return Check(FAIL, name, f"{prefix}key file {key_file} does not exist")
    except OSError as e:
        return Check(FAIL, name, f"{prefix}cannot read key file {key_file} ({e.strerror})")
    if not stat.S_ISREG(info.st_mode):
        return Check(FAIL, name, f"{prefix}{key_file} is not a regular file")
    try:
        empty = not key_file.read_bytes().strip()
    except OSError as e:
        return Check(FAIL, name, f"{prefix}cannot read key file {key_file} ({e.strerror})")
    if empty:
        return Check(FAIL, name, f"{prefix}key file {key_file} is empty")
    mode = stat.S_IMODE(info.st_mode)
    # A loose mode is already a config warning (shown above), so it is not repeated here.
    return Check(OK, name, f"{prefix}key file {key_file} (mode {mode:03o})")


# --- data folder -------------------------------------------------------------------------------------------


def _check_master_key(cfg: Config, p: Probes) -> list[Check]:
    """Where the master key of the saved keys comes from, and a warning when it sits with the data it protects."""
    store = keystore.store_path(cfg.data_dir)
    try:
        entries = keystore.list_keys(store)
    except keystore.KeyStoreError as e:
        return [Check(FAIL, "saved keys", str(e))]
    source = keystore.master_source(keystore.default_master_path(cfg.path, p.environ), p.environ)
    if not entries and source.kind == "default" and not (source.path and source.path.exists()):
        return [Check(INFO, "master key", "no saved keys yet (the master key is made on the first save)")]
    try:
        masters = keystore.load_master(source, p.environ)
    except keystore.KeyStoreError as e:
        return [Check(FAIL, "master key", str(e))]
    if masters is None:
        return [Check(FAIL, "master key", f"{source.describe()} does not exist, so the saved keys cannot be read")]
    detail = f"{source.describe()}, {len(entries)} saved key{'s' if len(entries) != 1 else ''}"
    note = keystore.master_note(keystore.default_master_path(cfg.path, p.environ), cfg.data_dir, p.environ)
    if note:
        return [Check(WARN, "master key", f"{detail}. {note}")]
    return [Check(OK, "master key", detail)]


def _check_data(cfg: Config) -> list[Check]:
    d = cfg.data_dir
    if not d.exists():
        return [Check(WARN, "data folder", f"{d} does not exist yet (`news-digest init` makes it)")]
    if not d.is_dir():
        return [Check(FAIL, "data folder", f"{d} is not a folder")]
    if not os.access(d, os.W_OK | os.X_OK):
        return [Check(FAIL, "data folder", f"{d} is not writable")]
    mode = stat.S_IMODE(d.stat().st_mode)
    out = [
        Check(OK, "data folder", f"{d} (mode {mode:03o})")
        if not mode & 0o077
        else Check(WARN, "data folder", f"{d} can be read by group or others (mode {mode:03o}); run: chmod 700 {d}")
    ]
    out.append(_check_profile(cfg, d / "profile.md"))
    out += _check_sources(cfg, d / "sources.json")
    return out


def _check_profile(cfg: Config, path: Path) -> Check:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Check(
            WARN, "profile", f"{path} not found: digests are judged without a profile (run `news-digest init`)"
        )
    except (OSError, UnicodeDecodeError) as e:
        return Check(FAIL, "profile", f"cannot read {path} ({e.__class__.__name__})")
    # Spec 4.5: the profile should name every area of [digest] areas, by its id in backticks or by its title.
    missing = missing_areas(text, cfg.digest.areas)
    if missing:
        return Check(
            WARN,
            "profile",
            f"{path} does not name the areas {', '.join(missing)} of [digest] areas "
            "(write each area's id in backticks, or its title)",
        )
    return Check(OK, "profile", f"{path} names every area of [digest] areas")


def _check_sources(cfg: Config, path: Path) -> list[Check]:
    from news_digest.pipeline.fetch import SourcesError, load_sources
    from news_digest.pipeline.reddit import SETUP_URL, not_set_up_note

    try:
        sources = load_sources(path)
    except SourcesError as e:
        shown = e.errors[:SHOWN_ERRORS]
        more = len(e.errors) - len(shown)
        detail = "; ".join(shown) + (f"; and {more} more" if more > 0 else "")
        hint = " (run `news-digest init`)" if not path.exists() else ""
        return [Check(FAIL, "sources", detail + hint)]
    out = [Check(OK, "sources", f"{path}: {len(sources.sources)} sources in {len(sources.sections)} sections")]
    note = not_set_up_note(sources, cfg.reddit)
    if note:
        out.append(Check(INFO, "reddit", f"{note}; to read them, see {SETUP_URL}"))
    return out


# --- providers ---------------------------------------------------------------------------------------------


def _check_digest(cfg: Config) -> list[Check]:
    """The model of the rank step and the digest size."""
    d, tc = cfg.digest, cfg.text_for("rank")
    detail = (
        f"rank by {tc.model or 'no model'} ({tc.method}), up to {d.per_area} stories per area, "
        f"{d.read_top} articles read"
    )
    return [Check(INFO, "digest", detail)]


def _check_text(cfg: Config, p: Probes) -> list[Check]:
    from news_digest.textgen.base import TextGenError

    out = _check_digest(cfg)
    claude_done = False
    container = in_container(p)
    for where, tc in _text_configs(cfg):
        name = f"{where} ({tc.method})"
        inherited = where != "text" and tc.method == cfg.text.method and cfg.text.model is None
        if tc.model is None and not inherited:  # a task on the [text] method without a model: [text] says it
            out.append(Check(FAIL, f"{where} model", no_model_message(f"[{where}]", tc.method)))
        if container and tc.method in CLI_METHODS:
            out.append(Check(FAIL, name, IN_IMAGE.format(method=tc.method)))
            continue
        if tc.method == "claude_cli":
            if claude_done:
                continue
            claude_done = True
            if p.which("claude") is None:
                out.append(Check(FAIL, name, "the `claude` command was not found on PATH (install Claude Code)"))
                continue
            try:
                status = p.claude_auth()
            except OSError as e:
                out.append(Check(FAIL, name, f"cannot run `claude auth status` ({e.strerror})"))
                continue
            except TextGenError as e:
                out.append(Check(FAIL, name, str(e)))
                continue
            out.append(Check(OK if status.ok else FAIL, name, status.detail))
        elif tc.method in API_TEXT_METHODS:
            try:
                result = p.text_check(tc)
            except TextGenError as e:
                out.append(Check(FAIL, name, str(e)))
                continue
            out.append(Check(OK, name, result.message))
        else:
            out.append(Check(FAIL, name, f"the text method {tc.method} is not available in this version yet"))
    finder = cfg.source_finder.text
    if finder.model is None:
        message = no_model_message("[source_finder]", finder.method)
        out.append(Check(WARN, "source_finder model", f"Find sources will not work: {message}"))
    if container and finder.method in CLI_METHODS:
        out.append(
            Check(
                WARN,
                f"source_finder ({finder.method})",
                "Find sources will not work: " + IN_IMAGE.format(method=finder.method),
            )
        )
    return out


def _check_search(cfg: Config, p: Probes) -> list[Check]:
    """[search] (spec section 11): off, or the backend, its key and the worst case of a run. No network call."""
    from news_digest.search.estimate import estimate

    s = cfg.search
    if not s.enabled:
        return [Check(INFO, "web search", "off ([search] backend); the digest uses the feeds only")]
    est = estimate(cfg)
    cost = f"at most {est.cost_usd:.3f} USD" if est.cost_usd is not None else "cost unknown"
    model = f" with {s.model}" if s.model else ""
    steps = f" and {est.steps_label}" if est.steps else ""
    out = [Check(INFO, "web search", f"{s.backend}{model}: up to {est.searches} searches{steps} per run, {cost}")]
    out += [Check(INFO, "web search", st.note) for st in est.steps if st.note]
    if s.api_key_file is None and s.api_key_env is None and s.api_key_saved is None:
        out.append(Check(FAIL, "search key", f"no key set in [search] (backend {s.backend} needs one)"))
    else:
        out.append(_key_check("search key", s.api_key_file, s.api_key_env, "api_key", p, s.api_key_saved))
    if not cfg.digest.extract_facts and (s.fallback_searches or s.context_searches):
        out.append(Check(INFO, "web search", "fallback and context searches need [digest] extract_facts, which is off"))
    return out


def _check_tts(cfg: Config, p: Probes) -> list[Check]:
    from news_digest.tts.base import TtsError

    if not cfg.radio.enabled:
        return []
    tables = [("tts", f"tts ({cfg.tts.provider})", cfg.tts)]
    if cfg.tts.fallback is not None:
        tables.append(("tts.fallback", f"tts fallback ({cfg.tts.fallback.provider})", cfg.tts.fallback))
    out = []
    for table, name, tc in tables:
        try:
            result = p.tts_check(tc, table)
        except TtsError as e:
            out.append(Check(FAIL, name, str(e)))
        else:
            out.append(Check(OK, name, result.message))
    return out


def _check_models(cfg: Config, p: Probes, lists: dict[Any, Any]) -> list[Check]:
    """Every configured model against its provider's free list: one line per provider block. A model that the
    list does not name is a warning (lists can be incomplete), never a failure. `lists` keeps each target's
    ModelList or ListError, so each provider is asked once."""
    from news_digest import model_lists as ml

    out = []
    seen = set()
    for section in ml.SECTIONS:
        if section.startswith("tts") and not cfg.radio.enabled:
            continue
        found = ml.section_target(cfg, section)
        if found is None or not found[1] or found in seen:
            continue
        seen.add(found)
        target, models = found
        name = f"{section} model"
        if target.method == "claude_cli":
            other = [m for m in models if m not in ml.CLAUDE_ALIASES]
            out.append(
                Check(
                    INFO,
                    name,
                    f"{', '.join(other)} is not a Claude Code alias ({', '.join(ml.CLAUDE_ALIASES)}); "
                    "claude_cli has no model list, so the CLI checks it at the first call",
                )
                if other
                else Check(OK, name, f"{', '.join(models)}: Claude Code alias, the CLI resolves it")
            )
            continue
        if target not in lists:
            try:
                lists[target] = p.model_list(target)
            except ml.ListError as e:
                lists[target] = e
        result = lists[target]
        if isinstance(result, ml.ListError):
            out.append(Check(WARN, name, f"could not fetch the model list ({result}); the models are not checked"))
            continue
        missing = ml.unknown(models, result)
        if missing:
            out.append(
                Check(
                    WARN,
                    name,
                    f"{', '.join(missing)} not in the list of {result.source} ({len(result.ids)} "
                    "models); lists can be incomplete, so check the id",
                )
            )
        else:
            note = f" ({result.note})" if result.note else ""
            out.append(Check(OK, name, f"{', '.join(models)} listed by {result.source}{note}"))
    return out


NINEROUTER_PORT = 20128


def _check_9router(cfg: Config, lists: Mapping[Any, Any]) -> list[Check]:
    """A text block that looks like 9router (port 20128, or a model list with combos) should use structured
    "none": 9router drops `response_format` for some providers (its OpenAI to Gemini translation), so the answer
    is not held to the schema and only the prompt and the app's checks keep it valid (docs/9router.md)."""
    import urllib.parse

    from news_digest import model_lists as ml

    out = []
    blocks = [*_text_configs(cfg), ("source_finder", cfg.source_finder.text)]
    for where, tc in blocks:
        if tc.method != "openai_compat" or not tc.base_url or tc.structured == "none":
            continue
        try:
            port = urllib.parse.urlsplit(tc.base_url).port
        except ValueError:
            port = None
        found = lists.get(ml.text_target(tc, where))
        combos = found.combos if isinstance(found, ml.ModelList) else ()
        if port != NINEROUTER_PORT and not combos:
            continue
        why = f"port {NINEROUTER_PORT}" if port == NINEROUTER_PORT else f"its model list has combos ({combos[0]})"
        out.append(
            Check(
                WARN,
                f"{where} structured",
                f"{ml.text_target(tc, where).host} looks like 9router ({why}) and structured is {tc.structured!r}: "
                "9router drops response_format for some providers (Gemini), so the schema is not sent and nothing "
                'says so. Set structured = "none" (the app still checks every answer); see docs/9router.md',
            )
        )
    return out


# --- server ------------------------------------------------------------------------------------------------


def _check_server(cfg: Config, p: Probes) -> list[Check]:
    s = cfg.server
    out = []
    ports = [("port", s.port)]
    if s.remote_access == "tailscale":
        out += _check_tailscale(cfg, p)
        ports.append(("local_port", s.local_port))
    if s.remote_access == "login":
        out += _check_login(cfg)
    for key, port in ports:
        out.append(
            Check(OK, f"server.{key}", f"{port} is free on 127.0.0.1")
            if p.port_free(port)
            else Check(
                WARN,
                f"server.{key}",
                f"{port} is in use on 127.0.0.1 (fine if this app is already running; else stop the other "
                "program or change the port)",
            )
        )
    return out


def _check_tailscale(cfg: Config, p: Probes) -> list[Check]:
    if p.which("tailscale") is None:
        return [Check(FAIL, "tailscale", 'remote_access is "tailscale" but the `tailscale` command was not found')]
    info = p.tailscale(cfg.server.port)
    out = []
    if cfg.server.allowed_logins:
        out.append(Check(OK, "tailscale", f"allowed logins: {', '.join(cfg.server.allowed_logins)}"))
    elif info.owner:
        out.append(Check(OK, "tailscale", f"owner {info.owner} is allowed (allowed_logins is empty)"))
    else:
        out.append(
            Check(FAIL, "tailscale", "allowed_logins is empty and the tailnet owner was not found (is Tailscale up?)")
        )
    if info.serve_hosts:
        out.append(Check(OK, "tailscale serve", f"points to port {cfg.server.port} ({', '.join(info.serve_hosts)})"))
    else:
        out.append(
            Check(
                WARN,
                "tailscale serve",
                f"does not point to port {cfg.server.port}; run: tailscale serve --bg {cfg.server.port}",
            )
        )
    return out


LOCAL_HOST_NAMES = ("127.0.0.1", "localhost", "[::1]")


def _check_login(cfg: Config) -> list[Check]:
    """remote_access = "login": an active admin, secure cookies, the listen address, the proxies and the public
    host name. Reads accounts.db read only (never creates or migrates it)."""
    s = cfg.server
    out = [_check_admin(cfg)]
    if s.secure_cookies:
        out.append(Check(OK, "server.secure_cookies", "the session cookie is Secure (HTTPS only)"))
    else:
        out.append(
            Check(
                WARN,
                "server.secure_cookies",
                "false: the session cookie also goes over plain HTTP. Use this only for a local test, never on a "
                "public server",
            )
        )
    if s.bind in LOOPBACK_BINDS:
        out.append(Check(OK, "server.bind", f"{s.bind}: only a reverse proxy on this machine can reach the app"))
    else:
        out.append(
            Check(
                INFO,
                "server.bind",
                f"{s.bind}: the app listens beyond this machine. Publish the port only to the reverse proxy (HTTPS), "
                "not to the internet",
            )
        )
    if s.trusted_proxies:
        out.append(Check(OK, "server.trusted_proxies", ", ".join(s.trusted_proxies)))
    else:
        out.append(
            Check(
                WARN,
                "server.trusted_proxies",
                "empty: behind a reverse proxy every client has the proxy's address, so the login limit per IP is "
                "shared by everyone. Set it to the proxy's address",
            )
        )
    public = [h for h in s.hosts if h.lower().rsplit(":", 1)[0] not in LOCAL_HOST_NAMES]
    if public:
        out.append(Check(OK, "server.hosts", f"public name(s): {', '.join(public)}"))
    else:
        out.append(
            Check(
                FAIL,
                "server.hosts",
                "no public name: add the name the browser uses (for example news.example.com) to [server] hosts, "
                "or every request through the proxy gets 403",
            )
        )
    return out


def _check_admin(cfg: Config) -> Check:
    path = accounts_db_path(cfg.data_dir)
    hint = "add one with: news-digest user add --email you@example.com --admin"
    if not path.is_file():
        return Check(FAIL, "accounts", f"no {path.name} yet, so nobody can log in; {hint}")
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin' AND status = 'active'").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as e:
        return Check(FAIL, "accounts", f"{path.name} could not be read: {e}")
    if not row or not row[0]:
        return Check(FAIL, "accounts", f"no active admin; {hint}")
    return Check(OK, "accounts", f"{row[0]} active admin(s)")
