# News Digest

A personal news digest that ranks recent news by what it changes for you, with an optional radio bulletin.

Work in progress. The design is in [docs/architecture.md](docs/architecture.md), [docs/spec.md](docs/spec.md)
and [docs/plan.md](docs/plan.md).

## Development

```sh
uv sync
uv run news-digest --help
uv run ruff check
uv run pytest
uv run news-digest --config <config.toml> serve   # web app on 127.0.0.1:<port> from [server]
uv run news-digest --config <config.toml> run     # one digest now (for cron); --window 2d, --model <name>
```

The run page with a fake model (test only: `FakeText` never calls a model, and only this script can use it; the
installed command has no setting that selects it). It serves a copy of the synthetic fixtures until Ctrl-C:

```sh
uv run python scripts/fake_run.py serve                                    # open the printed address, then Run
uv run --with playwright python scripts/fake_run.py screenshots <folder>   # run page during and after a run
uv run --with playwright python scripts/fake_run.py radio-screenshots <folder>   # a radio episode (FakeTTS)
```

Radio jobs in that demo use `FakeTTS` (sine-wave sections, no provider). The radio needs ffmpeg on PATH and numpy
(the `radio` extra; it is in the dev group too). `uv run news-digest --config <config.toml> radio <run_id>`
prints the estimate, then asks before it sends anything (`--yes` to skip the question).

Screenshots of Home, a digest and the archive on the synthetic fixtures (Playwright stays in the uv cache, it is
not a project dependency):

```sh
uv run --with playwright playwright install chromium-headless-shell   # once, into ~/.cache/ms-playwright
uv run --with playwright python scripts/screenshots.py <output folder>
```

Third-party notices (Lucide icons) are in [THIRD_PARTY.md](THIRD_PARTY.md). The bundled music is not under the
MIT License: see [MUSIC.md](MUSIC.md).
