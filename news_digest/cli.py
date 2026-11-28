"""Command line entry point: `news-digest <command>`.

Every command is a stub for now. Later tasks fill them in (see docs/plan.md).
"""

import argparse
import sys
from collections.abc import Sequence

from news_digest import __version__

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
    commands.add_parser("run", help="run one digest now (for cron or a systemd timer)")
    radio = commands.add_parser("radio", help="make the radio episode of a run")
    radio.add_argument("run_id", help="run id, for example 2026-11-28-0800")
    commands.add_parser("doctor", help="check Python, ffmpeg, logins, keys and Tailscale")
    imp = commands.add_parser("import", help="import an old ~/news-digests archive (read only)")
    imp.add_argument("--archive", required=True, metavar="DIR", help="old archive folder")
    imp.add_argument("--profile", required=True, metavar="FILE", help="old profile.md")
    imp.add_argument("--sources", required=True, metavar="FILE", help="old sources.json")
    commands.add_parser("install-service", help="install a systemd user unit for `serve`")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    print(f"news-digest {args.command}: not implemented yet", file=sys.stderr)
    return NOT_IMPLEMENTED_EXIT


if __name__ == "__main__":
    raise SystemExit(main())
