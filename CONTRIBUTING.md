# Contributing

Thank you for helping. News Digest is a small personal app, so changes stay small and focused.

## Set up

```sh
uv sync
uv run ruff check
uv run ruff format --check
uv run pytest
```

Run one pytest process at a time (pytest-xdist is not a dependency). The tests never use the network and never
call a real provider. To check the Docker image as CI does, run
`docker build -t news-digest:dev .` and then `scripts/docker-smoke.sh news-digest:dev`.

CI runs the same checks, the Docker smoke test, and a [gitleaks](https://github.com/gitleaks/gitleaks) scan with `.gitleaks.toml`. If a
new fake key in a test makes gitleaks fail, add that exact value to the allowlist in `.gitleaks.toml` (fake values
only).

## Rules

- **No live provider calls in tests.** Use the fakes (`FakeText`, `FakeTTS`, the fake `claude` in
  `tests/fake_claude.py`) and recorded responses in `tests/fixtures/`. A test that opens a network connection fails.
- **No real data in the repo.** Test fixtures are synthetic. Never commit keys, config copies, digests or audio.
- **Keys stay out of output.** Keys go only in request headers, never in URLs, logs, run files, events or pages.
  A key typed in the web app goes only to the encrypted key store (`keys.json`), never into `config.toml`, and a
  page never shows it again. Tests use fake keys and a temporary master key, never a real one.
- **The model has no tools.** Do not add tools, MCP servers or file access to any text method. The one
  exception is the source finder task (`source_finder`, spec section 10): it gets the provider's web search tool
  and nothing else (never file access, fetch or code execution), and the app checks everything it proposes.
- **Security first.** Read [SECURITY.md](SECURITY.md) before you change the web app, login mode, the key store or
  the article fetcher. Report a security problem privately, not in an issue or a pull request.
- **Writing style** (code comments and docs too): simple English, short sentences, no slang, and no em dashes (use
  commas, parentheses or separate sentences).
- Code style is checked by `ruff check` and `ruff format` (line length 120).

## Pull requests

- One topic per pull request, with tests for new behavior.
- Update the docs (`docs/`, `CHANGELOG.md`) when behavior changes.
- Describe what you changed and how you tested it.

## Releases (maintainer)

A version tag `v<version>` must match `news_digest.__version__`. CI then pushes the Docker image to
`ghcr.io/daliovic/news-digest`. The first time, the package starts private: make it public once (GitHub >
Packages > news-digest > Package settings > Change visibility). Until then, `docker compose pull` fails with
`error from registry: denied`.

By contributing, you agree that your work is under the MIT License of this project (see `LICENSE`).
