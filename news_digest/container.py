"""Entry point of the Docker image: `python -m news_digest.container <command> [args]`.

On the first start (no config file at $NEWS_DIGEST_CONFIG, `/data/config.toml` in the image) it runs
`news-digest init --docker`, which writes a login-mode config and the example profile and sources and prints the
next steps. Then it runs the given command (`serve` by default, from the image's CMD). An existing file is never
changed. `docker compose exec app news-digest ...` does not go through here: it finds the config through
$NEWS_DIGEST_CONFIG too.
"""

import sys
from collections.abc import Sequence

from news_digest import cli
from news_digest.config import ConfigError, resolve_config_path


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        config = resolve_config_path(None)
    except ConfigError as e:
        print("\n".join(e.errors), file=sys.stderr)
        return 1
    if not (config.exists() or config.is_symlink()):
        print(f"news-digest: first start, no config at {config} yet", flush=True)
        code = cli.main(["init", "--docker"])
        if code != 0:
            return code
        print(flush=True)
    return cli.main(args or ["serve"])


if __name__ == "__main__":
    raise SystemExit(main())
