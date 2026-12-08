"""Command line entry point: `news-digest <command>`.

Every command works: `init`, `serve`, `run`, `radio`, `doctor`, `compare-runs`, `import`, `install-service`, `keys`
and `user` (accounts of `remote_access = "login"`).
"""

import argparse
import contextlib
import getpass
import os
import signal
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

from news_digest import __version__
from news_digest.config import ConfigError, ensure_data_dir, load_config, resolve_config_path
from news_digest.importer import ImportFailed, check_paths, import_archive
from news_digest.init import EXAMPLE_SETS
from news_digest.service import DEFAULT_UNIT, OLD_UNIT
from news_digest.store import db

NOT_IMPLEMENTED_EXIT = 2
ENV_EXAMPLES = "NEWS_DIGEST_EXAMPLES"  # `init --docker`: the example set when --examples is not given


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

    init = commands.add_parser("init", help="write config.toml and copy the example profile and sources")
    init.add_argument(
        "--examples",
        choices=sorted(EXAMPLE_SETS),
        help="which example profile and sources to copy (default: asked in a terminal, else generic)",
    )
    init.add_argument(
        "--docker",
        action="store_true",
        help="the config of the Docker image: login mode on 0.0.0.0, data next to the config, no questions "
        f"(examples from --examples, then ${ENV_EXAMPLES}, then generic)",
    )
    commands.add_parser("serve", help="start the web app")
    run = commands.add_parser("run", help="run one digest now (for cron or a systemd timer)")
    run.add_argument("--window", metavar="WINDOW", help="time window like 24h or 2d (default: prefs, then config)")
    run.add_argument("--model", metavar="MODEL", help="one of [text] models (default: [text] model)")
    radio = commands.add_parser("radio", help="make the radio episode of a run")
    radio.add_argument("run_id", help="run id, for example 2026-11-28-0800")
    radio.add_argument("--rewrite-script", action="store_true", help="run the radio script task again")
    radio.add_argument("--section", metavar="ID", help="regenerate one section (one request), then mix again")
    radio.add_argument("--yes", action="store_true", help="start without asking after the estimate")
    commands.add_parser("doctor", help="check Python, ffmpeg, logins, keys, the data folder and ports (no quota)")
    compare = commands.add_parser(
        "compare-runs",
        help="compare two digest runs: tokens and cost per step, stories, overlap (reads run folders only)",
        description="Compare two digest runs, for example one of each [digest] pipeline: input and output tokens "
        "and cost per model step, the number of For you stories and which stories both runs chose. It reads the "
        "run folders only: no model call and no network.",
    )
    compare.add_argument("run_a", help="run id, for example 2026-12-08-0800")
    compare.add_argument("run_b", help="the other run id")
    imp = commands.add_parser("import", help="import an old ~/news-digests archive (read only)")
    imp.add_argument("--archive", required=True, metavar="DIR", help="old archive folder")
    imp.add_argument("--profile", required=True, metavar="FILE", help="old profile.md")
    imp.add_argument("--sources", required=True, metavar="FILE", help="old sources.json")
    svc = commands.add_parser(
        "install-service", help="write a systemd user unit for `serve` (prints it first; writes only with --yes)"
    )
    svc.add_argument("--name", metavar="UNIT", help=f"unit name (default {DEFAULT_UNIT}; {OLD_UNIT} is refused)")
    svc.add_argument("--yes", action="store_true", help="write the unit file (without it, only print it)")
    svc.add_argument(
        "--enable", action="store_true", help="also run systemctl --user daemon-reload and enable --now (needs --yes)"
    )
    user = commands.add_parser("user", help='manage the accounts of remote_access = "login"')
    user_cmds = user.add_subparsers(dest="user_command", metavar="<action>", required=True)
    add = user_cmds.add_parser(
        "add",
        help="add a user (asks the password twice)",
        description="Add a user. The password is asked twice, without echo. Every account shares the one data "
        "folder: a user that is not an admin is not read only. It can do everything except save providers: start "
        "runs (which spend provider quota), edit the profile, sources and preferences, and accept source proposals.",
    )
    add.add_argument("--email", required=True)
    add.add_argument(
        "--admin",
        action="store_true",
        help="give the admin role (can also save providers; without it: everything else)",
    )
    passwd = user_cmds.add_parser("passwd", help="set a new password (asks it twice; ends the user's sessions)")
    passwd.add_argument("--email", required=True)
    user_cmds.add_parser("list", help="list the users")
    disable = user_cmds.add_parser("disable", help="disable a user and end their sessions")
    disable.add_argument("--email", required=True)
    enable = user_cmds.add_parser("enable", help="enable a disabled user")
    enable.add_argument("--email", required=True)
    sessions = user_cmds.add_parser("sessions", help="list a user's sessions, or end them all with --revoke-all")
    sessions.add_argument("--email", required=True)
    sessions.add_argument("--revoke-all", action="store_true", help="end every session of the user")
    keys = commands.add_parser(
        "keys",
        help="list the saved provider keys, or rotate their master key (values are never shown)",
        description="Provider keys entered in Settings are saved encrypted in keys.json in the data folder. The "
        "master key comes from $NEWS_DIGEST_MASTER_KEY, then $NEWS_DIGEST_MASTER_KEY_FILE, then master.key next "
        "to config.toml.",
    )
    keys_cmds = keys.add_subparsers(dest="keys_command", metavar="<action>", required=True)
    keys_cmds.add_parser("list", help="list the saved keys: name, server, master key id, date (never the value)")
    rotate = keys_cmds.add_parser("rotate", help="encrypt every saved key again with the current master key")
    rotate.add_argument(
        "--new",
        action="store_true",
        help="first make a new master key in the master key file, then drop the old one (file sources only)",
    )
    new_master = keys_cmds.add_parser("new-master", help="write a new master key file (it must not exist yet)")
    new_master.add_argument("path", help="where to write it (mode 600), for example a Docker secret file")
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
    status = _follow(runner, job, "run", SHUTDOWN_WAIT_S)
    if status == "ok":
        print(f"digest saved in {cfg.data_dir / 'runs' / job.run_id}")
        return 0
    return {"cancelled": 130, "stuck": 1}.get(status, 1)


def cmd_radio(args: argparse.Namespace) -> int:
    """One radio job on a run, in this process (same job rows, event file and lock as the app).

    The estimate is printed first (requests, minutes, cost, quota left; no network call). Without `--yes` the
    command asks before it starts, and refuses when it cannot ask (no terminal). Exit codes as `run`.
    """
    from news_digest.jobs import SHUTDOWN_WAIT_S, JobError, JobRunner, event_text
    from news_digest.radio import RadioError
    from news_digest.radio.episode import RADIO_OFF, estimate
    from news_digest.store.runs import RUN_ID
    from news_digest.tts.base import TtsError

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print("\n".join(e.errors), file=sys.stderr)
        return 1
    if not cfg.radio.enabled:
        print(f"news-digest radio: {RADIO_OFF}", file=sys.stderr)
        return 1
    if not RUN_ID.fullmatch(args.run_id):
        print(f"news-digest radio: not a run id: {args.run_id}", file=sys.stderr)
        return 1
    runner = JobRunner(cfg)
    try:
        conn = db.connect(ensure_data_dir(cfg) / db.DB_NAME)
        try:
            est = estimate(
                cfg,
                args.run_id,
                runner.tts_provider(cfg, conn),
                rewrite_script=args.rewrite_script,
                section=args.section,
            )
        finally:
            conn.close()
    except (RadioError, TtsError) as e:
        print(f"news-digest radio: {e}", file=sys.stderr)
        return 1
    cost = f"about ${est.cost_usd:.2f}" if est.cost_usd is not None else "cost not known"
    print(
        f"{est.requests} TTS request(s), {est.cached} from the cache, about {est.audio_s / 60:.1f} min, {cost}; "
        f"{est.quota_left} of {est.quota_cap} left today (local count, resets {est.resets_at})",
        file=sys.stderr,
    )
    if est.fallback is not None:
        fb = est.fallback
        fb_cost = f"at most about ${fb.cost_usd:.2f}" if fb.cost_usd is not None else "cost not known"
        print(
            f"main: {est.provider} {est.model}; fallback (only if the main provider fails): {fb.provider} "
            f"{fb.model}, {fb_cost} if every request uses it; {fb.quota_left} of {fb.quota_cap} left today "
            "(local count)",
            file=sys.stderr,
        )
    for warning in est.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if not est.fits:
        print("news-digest radio: not enough TTS requests left today", file=sys.stderr)
        return 1
    if not args.yes:
        if not sys.stdin.isatty():
            print("news-digest radio: add --yes to start without a terminal", file=sys.stderr)
            return 1
        if input("Start? [y/N] ").strip().lower() not in ("y", "yes"):
            return 1

    def show(event: dict) -> None:
        print(f"{str(event.get('ts', ''))[11:19]}  {event_text(event)}", file=sys.stderr, flush=True)

    try:
        job = runner.start(
            "radio",
            "cli",
            run_id=args.run_id,
            rewrite_script=args.rewrite_script,
            section=args.section,
            on_event=show,
        )
    except JobError as e:
        print(f"news-digest radio: {e}", file=sys.stderr)
        return 1
    print(f"job {job.id}, run {job.run_id}", file=sys.stderr, flush=True)
    status = _follow(runner, job, "radio", SHUTDOWN_WAIT_S)
    if status == "ok":
        print(f"episode saved in {cfg.data_dir / 'runs' / job.run_id / 'radio'}")
        return 0
    return {"cancelled": 130}.get(status, 1)


def _follow(runner, job, name: str, wait_s: float) -> str:
    """Wait for the job; Ctrl-C and SIGTERM cancel it and wait at most `wait_s`. Returns its final status, or
    "stuck" when it did not stop in time."""
    with _sigterm_as_interrupt():
        try:
            while not runner.wait(job.id, timeout=0.5):
                pass
        except KeyboardInterrupt:
            print(f"news-digest {name}: cancelling the job", file=sys.stderr, flush=True)
            runner.cancel(job.id)
            try:
                stopped = runner.wait(job.id, wait_s)
            except KeyboardInterrupt:  # a second Ctrl-C or SIGTERM: stop waiting
                stopped = False
            if not stopped:
                print(f"news-digest {name}: job {job.id} did not stop in time", file=sys.stderr)
                return "stuck"
    final = runner.get(job.id)
    return final.status if final else "failed"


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


EXAMPLE_CHOICES = {
    "1": "generic",
    "2": "tunisia",
}
EXAMPLE_PROMPT = (
    "Which example profile and sources?\n"
    "  1) generic: a profile to fill in, and international feeds\n"
    "  2) tunisia: a profile for someone in Tunisia, with Tunisian and regional feeds\n"
    "Choose 1 or 2 (Enter: 1): "
)


def cmd_init(
    args: argparse.Namespace,
    ask: Callable[[str], str] = input,
    interactive: bool | None = None,
    is_free: Callable[[int], bool] | None = None,
) -> int:
    from news_digest.init import InitError, init_files
    from news_digest.ports import busy_hint, port_free
    from news_digest.resources import examples_dir

    choice = args.examples
    docker = args.docker
    if choice is None and docker:
        choice = os.environ.get(ENV_EXAMPLES, "").strip().lower() or "generic"
        if choice not in EXAMPLE_SETS:
            print(
                f"news-digest init: {ENV_EXAMPLES} must be {' or '.join(sorted(EXAMPLE_SETS))}; nothing was written",
                file=sys.stderr,
            )
            return 2
    if choice is None:
        if not (sys.stdin.isatty() if interactive is None else interactive):
            answer = ""  # no terminal to ask in (a script, a pipe): the generic set
        else:
            try:
                answer = ask(EXAMPLE_PROMPT).strip().lower()
            except EOFError:
                answer = ""
        choice = EXAMPLE_CHOICES.get(answer or "1", answer)
        if choice not in EXAMPLE_SETS:
            print(f"news-digest init: unknown choice {answer!r}; nothing was written", file=sys.stderr)
            return 2
    try:
        config_path = resolve_config_path(args.config)
        report = init_files(config_path, choice, examples_dir(), docker=docker)
    except (ConfigError, InitError) as e:
        done = e.lines if isinstance(e, InitError) else []
        print("\n".join([*done, *(f"news-digest init: {err}" for err in e.errors)]), file=sys.stderr)
        return 1
    print("\n".join(report.lines()))
    if docker:
        print(DOCKER_NEXT.format(config=config_path))
        return 0
    if report.config is not None:
        free = is_free or port_free
        server = report.config.server
        ports = [("port", server.port)] + (
            [("local_port", server.local_port)] if server.remote_access == "tailscale" else []
        )
        taken = tuple(port for _, port in ports)
        for key, port in ports:
            if not free(port):
                print(f"\nNote: {busy_hint(key, port, free, avoid=taken)}.")
    print(
        "\nNext: run `news-digest serve` and open the setup page for the API key and a model (or set [text] in the "
        "config), check timezone and [radio], then run `news-digest doctor`."
    )
    return 0


DOCKER_NEXT = """
Next steps (details in docs/docker.md):
  1. Add the first admin (the password is asked twice):
       docker compose exec app news-digest user add --email you@example.com --admin
  2. In {config}, [server]: add the public name the browser uses to hosts (for example "news.example.com"),
     and the reverse proxy's address or network to trusted_proxies.
  3. [text] starts as OpenRouter with no model: set its key and a model on the setup page, or in the config with
     another API method (claude_cli and codex_cli do not work in the image). For a key file, put it in the secrets
     folder (mounted read only at /run/secrets) and point api_key_file at it, like "/run/secrets/openrouter-api-key".
  4. Restart and check: docker compose restart app, then docker compose exec app news-digest doctor"""


def cmd_doctor(args: argparse.Namespace) -> int:
    from news_digest.doctor import failed, run_doctor

    checks = run_doctor(args.config)
    for check in checks:
        print(check.line())
    if failed(checks):
        print("\nSome checks failed (see [fail] above).")
        return 1
    print("\nNo check failed.")
    return 0


def cmd_compare_runs(args: argparse.Namespace) -> int:
    from news_digest.compare import CompareError, compare_runs

    try:
        cfg = load_config(args.config)
        print(compare_runs(cfg.data_dir, args.run_a, args.run_b))
    except ConfigError as e:
        print("\n".join(e.errors), file=sys.stderr)
        return 1
    except (CompareError, ValueError) as e:
        print(f"news-digest compare-runs: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_install_service(args: argparse.Namespace, runner=None) -> int:
    from news_digest.service import ServiceError, install, plan_service

    try:
        plan = plan_service(args.config, args.name, os.environ)
        lines = install(plan, yes=args.yes, enable=args.enable, runner=runner)
    except ConfigError as e:
        print("\n".join(f"news-digest install-service: {err}" for err in e.errors), file=sys.stderr)
        return 1
    except ServiceError as e:
        print(f"news-digest install-service: {e}", file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


def ask_new_password(ask: Callable[[str], str] = getpass.getpass) -> str | None:
    """The new password, asked twice without echo (never an argument). None when the two do not match."""
    first = ask("New password: ")
    if first != ask("New password again: "):
        return None
    return first


def cmd_user(
    args: argparse.Namespace,
    ask_password: Callable[[], str | None] | None = None,
    accounts=None,
) -> int:
    """`news-digest user <action>`: the accounts in `accounts.db` (login mode). Passwords are asked without echo;
    they are never read from an argument or printed."""
    from news_digest.accounts import AccountError, Accounts, accounts_db_path

    action = args.user_command
    if accounts is None:
        try:
            cfg = load_config(args.config)
        except ConfigError as e:
            print("\n".join(e.errors), file=sys.stderr)
            return 1
        if cfg.server.remote_access != "login":
            print(
                f'note: [server] remote_access is "{cfg.server.remote_access}"; accounts are used only when it is '
                '"login"',
                file=sys.stderr,
            )
        accounts = Accounts(accounts_db_path(ensure_data_dir(cfg)))
    ask = ask_password or ask_new_password
    try:
        if action in ("add", "passwd"):
            if action == "passwd":
                accounts.require_user(args.email)  # before asking for a password
            elif accounts.get_user(args.email) is not None:
                raise AccountError(f"a user with the email {args.email.strip().lower()} already exists")
            try:
                password = ask()
            except (EOFError, KeyboardInterrupt):
                print(f"\nnews-digest user {action}: no password given, nothing changed", file=sys.stderr)
                return 1
            if password is None:
                print(f"news-digest user {action}: the passwords differ, nothing changed", file=sys.stderr)
                return 1
            if action == "add":
                user = accounts.add_user(args.email, password, "admin" if args.admin else "user")
                print(f"added {user.email} ({user.role})")
            else:
                ended = accounts.set_password(args.email, password)
                print(f"password changed for {args.email.strip().lower()}; {ended} session(s) ended")
        elif action == "list":
            users = accounts.list_users()
            if not users:
                print("no users yet; add one with: news-digest user add --email you@example.com --admin")
            for user, count in users:
                print(f"{user.email}  {user.role}  {user.status}  created {user.created_at}  {count} session(s)")
        elif action in ("disable", "enable"):
            ended = accounts.set_status(args.email, "disabled" if action == "disable" else "active")
            done = f"disabled; {ended} session(s) ended" if action == "disable" else "enabled"
            print(f"{args.email.strip().lower()} {done}")
        elif action == "sessions":
            user = accounts.require_user(args.email)
            if args.revoke_all:
                print(f"{accounts.revoke_user_sessions(user.id)} session(s) ended for {user.email}")
            else:
                found = accounts.sessions_for(user.id)
                if not found:
                    print(f"no sessions for {user.email}")
                for s in found:
                    print(f"started {s.created_at}  last used {s.last_seen}  ends {s.expires_at}  {s.user_agent}")
    except AccountError as e:
        print(f"news-digest user {action}: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_keys(args: argparse.Namespace) -> int:
    """`news-digest keys <action>`: the saved provider keys (keystore.py). No value is ever printed."""
    from news_digest import keystore

    action = args.keys_command
    try:
        if action == "new-master":
            kid = keystore.write_new_master(Path(args.path).expanduser())
            print(f"wrote master key {kid} to {args.path} (mode 600)")
            return 0
        try:
            cfg = load_config(args.config)
        except ConfigError as e:
            print("\n".join(e.errors), file=sys.stderr)
            return 1
        store = keystore.store_path(cfg.data_dir)
        master = keystore.default_master_path(cfg.path)
        if action == "list":
            entries = keystore.list_keys(store)
            print(f"master key: {keystore.master_source(master).describe()}")
            if not entries:
                print("no saved keys yet (enter one in Settings > AI providers)")
            for k in entries:
                print(f"{k.name}  {k.server or '-'}  master key {k.kid}  saved {k.saved_at}")
        elif action == "rotate":
            report = keystore.rotate(store, master, new=args.new)
            if report.new_kid:
                print(f"new master key {report.new_kid}")
            print(f"encrypted again: {', '.join(report.reencrypted) or 'no saved keys'}")
            if report.dropped:
                print(f"old master keys removed from the file: {', '.join(report.dropped)}")
    except keystore.KeyStoreError as e:
        print(f"news-digest keys {action}: {e}", file=sys.stderr)
        return 1
    return 0


COMMANDS = {
    "init": cmd_init,
    "serve": cmd_serve,
    "run": cmd_run,
    "radio": cmd_radio,
    "doctor": cmd_doctor,
    "compare-runs": cmd_compare_runs,
    "import": cmd_import,
    "install-service": cmd_install_service,
    "user": cmd_user,
    "keys": cmd_keys,
}


if __name__ == "__main__":
    raise SystemExit(main())
