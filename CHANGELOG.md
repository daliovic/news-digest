# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [0.1.0] - unreleased

The first release: the redesign of the personal news digest as an app you install.

### Added

- Commands: `init`, `doctor`, `serve`, `import` and `install-service` (`run` and `radio` are not built yet).
- `init` writes `config.toml` and copies an example profile and sources (generic, or the Tunisia examples). It
  never overwrites a file. The config gets the system time zone; the generic choice gets an English radio.
- `doctor` checks Python, uv, ffmpeg for radio, the config, key files, the data folder, the free check of each text
  method and the TTS provider, Tailscale and the ports. It never calls a model and never prints a key.
- `install-service` writes a systemd user unit for `serve` (`news-digest-app.service` by default). It prints the
  unit first and writes it only with `--yes`.
- Digest pipeline: RSS and Atom feeds, Hacker News, Lobste.rs and the Reddit API, a brief ranked by decision areas
  from the config, with feedback and history of earlier runs.
- Text methods `claude_cli`, `openai_compat` and `anthropic_compat`, each with a free "Test" check.
- Web app on 127.0.0.1 (digest, archive, story timeline, search, about) with a Host allowlist, a page token and an
  Origin check on writes, and optional Tailscale access with a login allowlist.
- Radio script task in Arabic (Modern Standard Arabic with full diacritics) or plain mode.
- Import of an old `~/news-digests` archive (read only).
- Open-source files: `LICENSE` (MIT), `CONTRIBUTING.md`, `SECURITY.md`, `THIRD_PARTY.md` and this changelog.
- CI workflow (ruff, pytest, and a gitleaks scan of the history and the tree) and `.gitleaks.toml`, which allowlists
  the fake keys in the tests.
