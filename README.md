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
```

Screenshots of Home, a digest and the archive on the synthetic fixtures (Playwright stays in the uv cache, it is
not a project dependency):

```sh
uv run --with playwright playwright install chromium-headless-shell   # once, into ~/.cache/ms-playwright
uv run --with playwright python scripts/screenshots.py <output folder>
```

Third-party notices (Lucide icons) are in [THIRD_PARTY.md](THIRD_PARTY.md).
