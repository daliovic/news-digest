"""Command line entry point: `news-digest <command>`.

`serve`, `run` and `import` work. The other commands are stubs that later tasks fill in (see docs/plan.md).
"""

import argparse
import contextlib
import signal
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

from news_digest import __version__
from news_digest.config import ConfigError, ensure_data_dir, load_config
from news_digest.importer import ImportFailed, check_paths, import_archive
from news_digest.store import db

NOT_IMPLEMENTED_EXIT = 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="news-digest",
        description="A personal news digest that ranks recent news by what it changes for you.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config",
        metavar="PATH",
        help="path of config.toml (default: $NEWS_DIGEST_CONFIG, then ~/.config/news-digest/config.toml)",
    )
    commands = parser.add_subparsers(dest="command", metavar="<command>", required=True)

    commands.add_parser("init", help="write config.toml and copy the example profile and sources")
    commands.add_parser("serve", help="start the web app")
    run = commands.add_parser("run", help="run one digest now (for cron or a systemd timer)")
    run.add_argument("--window", metavar="WINDOW", help="time window like 24h or 2d (default: prefs, then config)")
    run.add_argument("--model", metavar="MODEL", help="one of [text] models (default: prefs, then [text] model)")
    radio = commands.add_parser("radio", help="make the radio episode of a run")
    radio.add_argument("run_id", help="run id, for example 2026-11-28-0800")
    commands.add_parser("doctor", help="check Python, ffmpeg, logins, keys and Tailscale")
    imp = commands.add_parser("import", help="import an old ~/news-digests archive (read only)")
    imp.add_argument("--archive", required=True, metavar="DIR", help="old archive folder")
    imp.add_argument("--profile", required=True, metavar="FILE", help="old profile.md")
    imp.add_argument("--sources", required=True, metavar="FILE", help="old sources.json")
    commands.add_parser("install-service", help="install a systemd user unit for `serve`")
    return parser


def cmd_serve(args: argparse.Namespace) -> int:
    # Imported here so commands that do not serve pages do not load the web stack.
    from news_digest.config import ConfigError, load_config
    from news_digest.web.app import serve
    from news_digest.web.security import StartupError

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 1
    for warning in cfg.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    try:
        serve(cfg)
    except StartupError as e:
        print(f"news-digest serve: {e}", file=sys.stderr)
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    command = COMMANDS.get(args.command)
    if command is not None:
        return command(args)
    print(f"news-digest {args.command}: not implemented yet", file=sys.stderr)
    return NOT_IMPLEMENTED_EXIT


def cmd_import(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print("\n".join(e.errors), file=sys.stderr)
        return 1
    paths = (Path(args.archive), Path(args.profile), Path(args.sources))
    try:
        check_paths(cfg.data_dir, *paths)  # before the data folder is made, which must not be in the archive
        conn = db.connect(ensure_data_dir(cfg) / db.DB_NAME)
        try:
            report = import_archive(cfg, conn, *paths)
        finally:
            conn.close()
    except ImportFailed as e:
        print("import failed, nothing was imported:", file=sys.stderr)
        print("\n".join(f"  {line}" for line in e.errors), file=sys.stderr)
        return 1
    print(f"imported into {cfg.data_dir}")
    print("\n".join(report.lines()))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """One digest job in this process, with the same job rows, event file and lock as the app.

    Ctrl-C and SIGTERM cancel the job and wait for it to end, at most SHUTDOWN_WAIT_S.
    Exit codes: 0 ok, 1 failed (or refused, for example while another job runs, or the job did not stop in
    time), 130 cancelled.
    """
    from news_digest.jobs import SHUTDOWN_WAIT_S, JobError, JobRunner, event_text

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print("\n".join(e.errors), file=sys.stderr)
        return 1
    for warning in cfg.warnings:
        print(f"warning: {warning}", file=sys.stderr)

    def show(event: dict) -> None:
        print(f"{str(event.get('ts', ''))[11:19]}  {event_text(event)}", file=sys.stderr, flush=True)

    runner = JobRunner(cfg)
    try:
        job = runner.start("digest", "cli", window=args.window, model=args.model, on_event=show)
    except JobError as e:
        print(f"news-digest run: {e}", file=sys.stderr)
        return 1
    print(f"job {job.id}, run {job.run_id}", file=sys.stderr, flush=True)
    with _sigterm_as_interrupt():
        try:
            while not runner.wait(job.id, timeout=0.5):
                pass
        except KeyboardInterrupt:
            print("news-digest run: cancelling the job", file=sys.stderr, flush=True)
            runner.cancel(job.id)
            try:
                stopped = runner.wait(job.id, SHUTDOWN_WAIT_S)
            except KeyboardInterrupt:  # a second Ctrl-C or SIGTERM: stop waiting
                stopped = False
            if not stopped:
                print(f"news-digest run: job {job.id} did not stop in time", file=sys.stderr)
                return 1
    final = runner.get(job.id)
    status = final.status if final else "failed"
    if status == "ok":
        print(f"digest saved in {cfg.data_dir / 'runs' / job.run_id}")
        return 0
    return 130 if status == "cancelled" else 1


@contextlib.contextmanager
def _sigterm_as_interrupt() -> Iterator[None]:
    """SIGTERM (from a timer, cron or `kill`) cancels the job like Ctrl-C, so its row and its model process
    end cleanly. Signal handlers can only be set in the main thread; elsewhere nothing changes."""

    def interrupt(signum: int, frame: object) -> None:
        raise KeyboardInterrupt

    try:
        previous = signal.signal(signal.SIGTERM, interrupt)
    except ValueError:  # not the main thread
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


COMMANDS = {"serve": cmd_serve, "run": cmd_run, "import": cmd_import}


if __name__ == "__main__":
    raise SystemExit(main())
