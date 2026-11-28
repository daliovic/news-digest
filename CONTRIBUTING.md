# Contributing

Thank you for helping. News Digest is a small personal app, so changes stay small and focused.

## Set up

```sh
uv sync
uv run ruff check
uv run ruff format --check
uv run pytest
```

Run one pytest process at a time. The tests never use the network and never call a real provider.

## Rules

- **No live provider calls in tests.** Use the fakes (`FakeText`, `FakeTTS`, the fake `claude` in
  `tests/fake_claude.py`) and recorded responses in `tests/fixtures/`. A test that opens a network connection fails.
- **No real data in the repo.** Test fixtures are synthetic. Never commit keys, config copies, digests or audio.
- **Keys stay out of output.** Keys go only in request headers, never in URLs, logs, run files, events or pages.
- **The model has no tools.** Do not add tools, MCP servers or file access to any text method.
- **Writing style** (code comments and docs too): simple English, short sentences, no slang, and no em dashes (use
  commas, parentheses or separate sentences).
- Code style is checked by `ruff check` and `ruff format` (line length 120).

## Pull requests

- One topic per pull request, with tests for new behavior.
- Update the docs (`docs/`, `CHANGELOG.md`) when behavior changes.
- Describe what you changed and how you tested it.

By contributing, you agree that your work is under the MIT License of this project (see `LICENSE`).
