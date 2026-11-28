"""`news-digest doctor`: check the install and the config without using any quota (plan T9.1).

Checks: Python, uv, ffmpeg and numpy for radio, the config, key files, the data folder (profile and sources),
the free check of each text method, the free TTS check, Tailscale (in tailscale mode) and the ports.

Rules:
- It never calls a model and never sends a TTS request. The text checks are `ClaudeCli.auth_status()` (runs
  `claude auth status`) and the API adapters' `check_connection()` (one GET). The TTS check is
  `news_digest.tts.connection.check_connection()` (one GET), used only when that module exists.
- It never prints a key. Key files are read only to see that they are not empty; messages name the file or the
  environment variable, never the value. Provider messages are already redacted by the adapters.
- It writes nothing: a missing data folder is reported, not created.
"""

import importlib
import importlib.util
import os
import shutil
import socket
import stat
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from news_digest.config import API_TEXT_METHODS, TEXT_TASKS, Config, ConfigError, TextConfig, TtsConfig, load_config

MIN_PYTHON = (3, 12)
TTS_CHECK_MODULE = "news_digest.tts.connection"
SHOWN_ERRORS = 5  # sources.json errors shown before "and N more"

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"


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


def _tts_check() -> Callable[[TtsConfig], Any] | None:
    """The TTS "Test" check, or None when this version has none yet (it comes with plan T3.2)."""
    if importlib.util.find_spec(TTS_CHECK_MODULE) is None:
        return None
    return importlib.import_module(TTS_CHECK_MODULE).check_connection


def _port_free(port: int) -> bool:
    """True when 127.0.0.1:<port> can be bound now, with the same SO_REUSEADDR setting as uvicorn."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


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
    tts_check: Callable[[], Callable[[TtsConfig], Any] | None] = _tts_check
    port_free: Callable[[int], bool] = _port_free
    tailscale: Callable[[int], Any] = _tailscale
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)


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
    checks += _check_data(cfg)
    checks += _check_text(cfg, p)
    checks += _check_tts(cfg, p)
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
    uv = p.which("uv")
    out.append(
        Check(OK, "uv", uv)
        if uv
        else Check(WARN, "uv", "not found on PATH (needed to install and upgrade: https://docs.astral.sh/uv/)")
    )
    return out


def _check_radio_tools(cfg: Config, p: Probes) -> list[Check]:
    if not cfg.radio.enabled:
        return [Check(INFO, "radio", "off ([radio] enabled = false): ffmpeg and numpy are not needed")]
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
    seen: set[tuple[Path | None, str | None]] = set()
    for where, tc in _text_configs(cfg):
        if tc.method not in API_TEXT_METHODS or (tc.api_key_file, tc.api_key_env) in seen:
            continue
        seen.add((tc.api_key_file, tc.api_key_env))
        if tc.api_key_file is None and tc.api_key_env is None:
            out.append(Check(INFO, f"{where} key", "none set (fine for a local server that needs no key)"))
        else:
            out.append(_key_check(f"{where} key", tc.api_key_file, tc.api_key_env, "api_key", p))
    if cfg.radio.enabled:
        out.append(_key_check("tts key", cfg.tts.api_key_file, cfg.tts.api_key_env, "api_key", p))
    if cfg.reddit is not None:
        r = cfg.reddit
        out.append(_key_check("reddit secret", r.client_secret_file, r.client_secret_env, "client_secret", p))
    return out


def _key_check(name: str, key_file: Path | None, key_env: str | None, field_name: str, p: Probes) -> Check:
    """Where the key comes from and whether it is there. The value is never shown."""
    if key_env and p.environ.get(key_env, "").strip():
        return Check(OK, name, f"from the environment variable {key_env} (set)")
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
    out.append(_check_sources(cfg, d / "sources.json"))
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
    lower = text.lower()
    # Spec 4.5: the profile should name every area of [digest] areas, by its id in backticks or by its title.
    missing = [a.id for a in cfg.digest.areas if f"`{a.id}`" not in text and a.title.lower() not in lower]
    if missing:
        return Check(
            WARN,
            "profile",
            f"{path} does not name the areas {', '.join(missing)} of [digest] areas "
            "(write each area's id in backticks, or its title)",
        )
    return Check(OK, "profile", f"{path} names every area of [digest] areas")


def _check_sources(cfg: Config, path: Path) -> Check:
    from news_digest.pipeline.fetch import SourcesError, load_sources

    try:
        sources = load_sources(path)
    except SourcesError as e:
        shown = e.errors[:SHOWN_ERRORS]
        more = len(e.errors) - len(shown)
        detail = "; ".join(shown) + (f"; and {more} more" if more > 0 else "")
        hint = " (run `news-digest init`)" if not path.exists() else ""
        return Check(FAIL, "sources", detail + hint)
    reddit = sum(1 for s in sources.sources if s.type == "reddit")
    detail = f"{path}: {len(sources.sources)} sources in {len(sources.sections)} sections"
    if reddit and cfg.reddit is None:
        return Check(WARN, "sources", f"{detail}; {reddit} reddit sources are skipped (no [reddit] in config)")
    return Check(OK, "sources", detail)


# --- providers ---------------------------------------------------------------------------------------------


def _check_text(cfg: Config, p: Probes) -> list[Check]:
    from news_digest.textgen.base import TextGenError

    out = []
    claude_done = False
    for where, tc in _text_configs(cfg):
        name = f"{where} ({tc.method})"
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
    return out


def _check_tts(cfg: Config, p: Probes) -> list[Check]:
    from news_digest.tts.base import TtsError

    if not cfg.radio.enabled:
        return []
    name = f"tts ({cfg.tts.provider})"
    check = p.tts_check()
    if check is None:
        return [Check(INFO, name, "the free TTS check is not available yet in this version")]
    try:
        result = check(cfg.tts)
    except TtsError as e:
        return [Check(FAIL, name, str(e))]
    return [Check(OK, name, result.message)]


# --- server ------------------------------------------------------------------------------------------------


def _check_server(cfg: Config, p: Probes) -> list[Check]:
    s = cfg.server
    out = []
    ports = [("port", s.port)]
    if s.remote_access == "tailscale":
        out += _check_tailscale(cfg, p)
        ports.append(("local_port", s.local_port))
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
