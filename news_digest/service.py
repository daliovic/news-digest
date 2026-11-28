"""`news-digest install-service`: a systemd user unit for `news-digest serve` (plan T9.1).

Rules:
- Without `--yes` it only prints the path and the unit it would write. With `--yes` it writes the unit, and never
  over an existing file.
- It runs `systemctl --user daemon-reload` and `systemctl --user enable --now <unit>` only with `--enable` (which
  needs `--yes`). Otherwise it prints those commands for the user to run.
- `news-digest.service` is refused: that name belongs to the old app's unit, which this command never touches.
- The unit runs this same Python (`sys.executable -m news_digest`) with the config path made absolute, so it keeps
  working after `uv tool upgrade` and never depends on the shell's PATH or working folder.
"""

import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from news_digest.config import load_config_file, resolve_config_path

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
    lines: list[str] = field(default_factory=list)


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


def render_unit(python: str, config_path: Path) -> str:
    argv = [python, "-m", "news_digest", "--config", str(config_path), "serve"]
    if any(c in a for a in argv for c in "\n\r\0"):
        raise ServiceError("the Python or config path has a line break or a NUL character")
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
    return ServicePlan(unit, unit_dir(environ) / unit, render_unit(python, config_path), cfg.server.port)


def install(
    plan: ServicePlan,
    *,
    yes: bool,
    enable: bool,
    runner: Runner | None = None,
) -> list[str]:
    """Print (dry run) or write the unit. Returns the lines to show. Raises ServiceError."""
    if enable and not yes:
        raise ServiceError("--enable needs --yes")
    lines = []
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
