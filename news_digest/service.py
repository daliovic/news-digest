"""`news-digest install-service`: a systemd user unit for `news-digest serve` (plan T9.1).

Rules:
- Without `--yes` it only prints the path and the unit it would write. With `--yes` it writes the unit, and never
  over an existing file.
- It runs `systemctl --user daemon-reload` and `systemctl --user enable --now <unit>` only with `--enable` (which
  needs `--yes`). Otherwise it prints those commands for the user to run.
- `news-digest.service` is refused: that name belongs to the old app's unit, which this command never touches.
- The unit runs this same Python (`sys.executable -m news_digest`) with the config path made absolute, so it keeps
  working after `uv tool upgrade` and never depends on the working folder.
- The systemd user manager has its own short PATH (no `~/.local/bin`, where `claude` usually is), so the unit
  sets `PATH` to the PATH at install time. Variables named by `api_key_env` or `client_secret_env` do not reach the
  service, so each one gives a warning (use the key file, or add an `EnvironmentFile=` line to the unit).
- `--enable` is refused while a port of `[server]` is in use (for example by the old app on 8765): the unit could
  not bind it and would restart forever. The dry run says so too, with a free port to use instead.
"""

import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from news_digest import keystore
from news_digest.config import Config, load_config_file, resolve_config_path
from news_digest.ports import busy_hint, port_free

DEFAULT_UNIT = "news-digest-app.service"
OLD_UNIT = "news-digest.service"  # the old app's unit (plan M10): never written, enabled or started here
UNIT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,200}\.service$")
UNIT_MODE = 0o644

Runner = Callable[[Sequence[str]], int]


class ServiceError(Exception):
    pass


@dataclass
class ServicePlan:
    unit_name: str
    unit_path: Path
    text: str
    port: int
    ports: list[tuple[str, int]] = field(default_factory=list)  # ([server] key, port) the service listens on
    warnings: list[str] = field(default_factory=list)


def unit_name(raw: str | None) -> str:
    name = raw or DEFAULT_UNIT
    if not name.endswith(".service"):
        name += ".service"
    if name == OLD_UNIT:
        raise ServiceError(
            f"{OLD_UNIT} is the unit name of the old News Digest app; this command never writes it. "
            f"Pick another name (the default is {DEFAULT_UNIT})."
        )
    if not UNIT_NAME.match(name):
        raise ServiceError(f"bad unit name {name!r}: use letters, digits, '_', '.' and '-', ending in .service")
    return name


def unit_dir(environ: Mapping[str, str]) -> Path:
    """`$XDG_CONFIG_HOME/systemd/user`, or `~/.config/systemd/user` (where systemd looks for user units)."""
    xdg = environ.get("XDG_CONFIG_HOME", "")
    if xdg and Path(xdg).is_absolute():
        return Path(xdg) / "systemd" / "user"
    home = environ.get("HOME", "")
    if not home or not Path(home).is_absolute():
        raise ServiceError("cannot find the home folder: HOME is not set to an absolute path")
    return Path(home) / ".config" / "systemd" / "user"


def systemd_quote(arg: str) -> str:
    """One ExecStart argument, quoted for systemd: `%` and `$` are doubled so they are not expanded."""
    arg = arg.replace("%", "%%").replace("$", "$$")
    if arg and not re.search(r'[\s"\'\\;]', arg):
        return arg
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'


def environment_quote(assignment: str) -> str:
    """One `NAME=value` of an Environment= line. systemd expands `%` there (not `$`), so only `%` is doubled."""
    return '"' + assignment.replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_unit(python: str, config_path: Path, path_env: str) -> str:
    argv = [python, "-m", "news_digest", "--config", str(config_path), "serve"]
    if any(c in a for a in [*argv, path_env] for c in "\n\r\0"):
        raise ServiceError("the Python path, config path or PATH has a line break or a NUL character")
    exec_start = " ".join(systemd_quote(a) for a in argv)
    return (
        "# Written by `news-digest install-service`. Remove this file to uninstall.\n"
        "[Unit]\n"
        "Description=News Digest web app (news-digest serve)\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        "Environment=PYTHONUNBUFFERED=1\n"
        "# The PATH of `news-digest install-service`, so the service finds `claude` and `ffmpeg` like your shell.\n"
        f"Environment={environment_quote('PATH=' + path_env)}\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def plan_service(
    config_arg: str | None, name: str | None, environ: Mapping[str, str], python: str = sys.executable
) -> ServicePlan:
    """Check the config and build the unit. Writes nothing. Raises ServiceError or config.ConfigError."""
    unit = unit_name(name)
    config_path = resolve_config_path(config_arg, environ).absolute()
    cfg = load_config_file(config_path)  # refuse to install a service whose config does not load
    if not Path(python).is_absolute():
        raise ServiceError(f"the Python path {python!r} is not absolute")
    path_env = environ.get("PATH", "")
    if not path_env:
        raise ServiceError("PATH is not set; the service needs it to find `claude` and `ffmpeg`")
    ports = [("port", cfg.server.port)]
    if cfg.server.remote_access == "tailscale":
        ports.append(("local_port", cfg.server.local_port))
    return ServicePlan(
        unit,
        unit_dir(environ) / unit,
        render_unit(python, config_path, path_env),
        cfg.server.port,
        ports,
        env_key_warnings(cfg),
    )


def env_key_warnings(cfg: Config) -> list[str]:
    """One warning per key that comes from an environment variable: the service does not see your shell's."""
    named = [("text.api_key_env", cfg.text.api_key_env)]
    named += [(f"text.tasks.{t}.api_key_env", tc.api_key_env) for t, tc in cfg.text_tasks.items()]
    named.append(("tts.api_key_env", cfg.tts.api_key_env))
    if cfg.reddit is not None:
        named.append(("reddit.client_secret_env", cfg.reddit.client_secret_env))
    out, seen = [], set()
    for key, var in named:
        if not var or (key.startswith("text.tasks.") and var == cfg.text.api_key_env) or (key, var) in seen:
            continue
        seen.add((key, var))
        out.append(
            f"warning: {key} = {var!r}: the service does not see variables from your shell. Use the key file "
            "(api_key_file or client_secret_file, mode 600), or add EnvironmentFile=<file with NAME=value lines, "
            "mode 600> to the [Service] part of the unit."
        )
    for var in (keystore.ENV_MASTER_KEY, keystore.ENV_MASTER_KEY_FILE):
        if os.environ.get(var, "").strip():
            out.append(
                f"warning: {var} is set in your shell, but the service does not see it, so it would not find the "
                "master key of the saved keys. Add it with EnvironmentFile=<file, mode 600> to the [Service] part "
                "of the unit, or keep the default master.key next to config.toml."
            )
    return out


def install(
    plan: ServicePlan,
    *,
    yes: bool,
    enable: bool,
    runner: Runner | None = None,
    is_free: Callable[[int], bool] = port_free,
) -> list[str]:
    """Print (dry run) or write the unit. Returns the lines to show. Raises ServiceError."""
    if enable and not yes:
        raise ServiceError("--enable needs --yes")
    taken = tuple(port for _, port in plan.ports)
    busy = [busy_hint(key, port, is_free, avoid=taken) for key, port in plan.ports if not is_free(port)]
    if enable and busy:
        raise ServiceError(
            "not enabled: " + "; ".join(busy) + ". The service could not listen there and would restart "
            "every 5 seconds. Change the port (or stop the program that uses it), then run this again."
        )
    lines = list(plan.warnings)
    lines += [f"warning: {hint}: `enable --now` would fail until it is free." for hint in busy]
    if plan.unit_path.exists() or plan.unit_path.is_symlink():
        same = plan.unit_path.is_file() and plan.unit_path.read_text(encoding="utf-8") == plan.text
        if not same:
            raise ServiceError(
                f"{plan.unit_path} already exists with other content; it is not changed. Remove it first, "
                "or pick another name with --name."
            )
        lines.append(f"{plan.unit_path} is already installed with this content (not changed)")
    elif not yes:
        lines += [f"Dry run: this would write {plan.unit_path}:", "", plan.text.rstrip("\n"), ""]
        lines.append("Run again with --yes to write it (nothing is enabled or started without --enable).")
        lines += _next_steps(plan, written=False)
        return lines
    else:
        _write_new(plan.unit_path, plan.text)
        lines.append(f"wrote {plan.unit_path}")
    if enable:
        run = runner or _run
        for argv in (
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", plan.unit_name],
        ):
            code = run(argv)
            if code != 0:
                raise ServiceError(f"`{' '.join(argv)}` failed with exit code {code}")
            lines.append(f"ran: {' '.join(argv)}")
        lines.append(f"started {plan.unit_name}: http://127.0.0.1:{plan.port}")
        lines += _linger_note()
        return lines
    lines += _next_steps(plan, written=True)
    return lines


def _next_steps(plan: ServicePlan, written: bool) -> list[str]:
    steps = ["", "Then, to start it now and at every login:" if not written else "To start it now and at every login:"]
    steps += [
        "  systemctl --user daemon-reload",
        f"  systemctl --user enable --now {plan.unit_name}",
        f"  journalctl --user -u {plan.unit_name} -f     # its log",
    ]
    return steps + _linger_note()


def _linger_note() -> list[str]:
    return [
        "",
        "A user unit stops when you log out, and starts only after you log in. To keep it running without a",
        "login (and start it at boot), turn on lingering once:",
        "  loginctl enable-linger $USER",
    ]


def _write_new(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, UNIT_MODE)
    except FileExistsError:
        raise ServiceError(f"{path} appeared while writing; it is not changed") from None
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def _run(argv: Sequence[str]) -> int:
    try:
        return subprocess.run(list(argv), check=False).returncode
    except OSError as e:
        raise ServiceError(f"cannot run {argv[0]} ({e.strerror})") from None
