# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- A README for people new to the app: what it is, three install paths (uv, Docker with compose, Docker with a
  Tailscale sidecar), the first run, the costs to expect and the providers. The long reference sections moved to
  [docs/providers.md](docs/providers.md), [docs/radio.md](docs/radio.md),
  [docs/source-finder.md](docs/source-finder.md) and [docs/remote-access.md](docs/remote-access.md). The Tailscale
  sidecar files are in `deploy/tailscale/`.

- First-run setup page (`/setup`): a new install without a profile, sources or a working text provider opens it
  from Home (only while there is no digest yet). It copies the generic or the Tunisia example (like
  `news-digest init`, never over an existing file), sets the `[text]` provider from a preset with the write-only
  API key (or a key file or key variable), tests it and lists its models for free, saves a model from that list,
  saves the profile, and links to "Run now". It works with the Docker layout of `init --docker`. Provider writes
  follow the Settings rules (admin with a fresh password in login mode, local listener in tailscale mode).

- Saved provider keys: each provider block in Settings > Providers has a write-only API key field. A typed key is saved
  encrypted (AES-256-GCM) in `keys.json` in the data folder, never in config.toml and never shown again; config
  names it with the new `api_key_name`. The master key comes from `NEWS_DIGEST_MASTER_KEY`, then
  `NEWS_DIGEST_MASTER_KEY_FILE`, then `master.key` in `NEWS_DIGEST_MASTER_KEY_DIR` or next to config.toml (made on the first save, never while
  keys are saved; the Docker image keeps it in its own `/keys` volume). A saved key is
  used only for the server it was saved for, and a block whose server changes loses it. New command
  `news-digest keys` (`list`, `rotate [--new]`, `new-master PATH`); `news-digest doctor` checks saved keys and
  warns when the master key sits in the data folder. Key files and key variables work as before
  (`api_key_env` first, then the saved key, then `api_key_file`). New dependency: cryptography.

- Docker image, the install path for a server: `Dockerfile` (Python 3.12 slim, ffmpeg, the app with `[radio]` from
  `uv.lock`, non-root user 10001, one `/data` volume for the config and the data, a health check on `/healthz`),
  `compose.yaml` (port on `127.0.0.1` only, `restart: unless-stopped`, key files mounted read only at
  `/run/secrets`) and [docs/docker.md](docs/docker.md) (Caddy, Coolify or Traefik, and a Tailscale sidecar). On
  the first start the container runs the new `news-digest init --docker`: a login-mode config with
  `bind = "0.0.0.0"`, the time zone from `TZ` and the examples from `NEWS_DIGEST_EXAMPLES` (default generic), and
  the next steps. It never overwrites a file. In the image, `news-digest doctor` says that `claude_cli` and
  `codex_cli` are not supported there (use an API method or the uv install). CI builds the image and runs a smoke
  test on every pull request, and a version tag pushes `ghcr.io/daliovic/news-digest:<version>` (linux/amd64
  and linux/arm64), and `:latest` for a final release only. `docker compose up -d --build` builds the image from
  a checkout.

- Login mode (`[server] remote_access = "login"`) for a copy on your own server behind a reverse proxy: the app's
  own login with argon2id passwords, 30-day rolling session cookies, a per-session write token, a login rate limit
  per IP and per email, and an Account page (change password, sign out other sessions). New `[server]` keys
  `bind`, `secure_cookies` and `trusted_proxies`. New command `news-digest user` (`add`, `passwd`, `list`,
  `disable`, `enable`, `sessions`). New `GET /healthz`. `news-digest doctor` checks login mode. Saving providers
  in login mode needs an admin who entered the password in the last 10 minutes. New dependency: argon2-cffi.

### Fixed

- Settings: the profile area check now uses the same rule as `news-digest doctor` (an area's id in backticks or
  its title). Before, it looked for `- money: ...` lines, so the example profiles showed "No decision areas found"
  right after `init`.
- Text answers that are only one Markdown code block (```` ```json ... ``` ````) are read without the fence and
  then checked as before. With `structured = "none"` (for example a Gemini model behind 9router) a digest came
  back fenced on both attempts and the run failed, although the JSON inside was valid. Text before or after the
  block, or two blocks, is still an error. The digest and radio prompts no longer show their JSON example in a
  code block, and every JSON prompt asks for bare JSON with no Markdown code block.
- docs/9router.md checked again with 9router v0.5.123, and a warning that Anthropic models with an Anthropic API
  key do not work through 9router (use the `anthropic_compat` preset directly).
- Model ids in the docs and examples come from the providers' model lists now. `google/gemini-3-flash` (spec,
  README and example config) does not exist on OpenRouter and is now `google/gemini-3.8-flash`; the source finder
  example `anthropic/claude-sonnet-5-5` is now `anthropic/claude-sonnet-5.5`. `google/gemini-3.8-flash-tts` is
  real: OpenRouter lists it with its speech models (`output_modalities=speech`), not in the default text list.
- Source finder with `openai_compat` (OpenRouter): the search cap and the worst case are real now. The web search
  tool always uses the Exa engine, because OpenRouter ignores `max_uses` for a model's native search (a Gemini job
  made 37 searches with `search_max_uses = 3` and cost 0.54 USD against a 0.17 USD estimate). The request also
  stops OpenRouter's tool loop after `search_max_uses` steps, and the confirm page counts the token limits once
  per model turn (up to `search_max_uses` + 1 turns per call, reasoning tokens included in the output).
  Without `search_price_usd`, the estimate uses Exa's price (0.007 USD per search plus 0.001 USD per result
  above 10). After the model call, a job that went past the worst case (searches, output tokens or cost) writes a
  warning in the job log and in the `done` event.

### Added

- Provider presets (S1): Settings > Providers has a "Preset" choice and a "Fill fields" button for `[text]`
  (OpenRouter, Google Gemini through its OpenAI-compatible endpoint, Anthropic, 9router on this machine or on a
  remote server, a local OpenAI-compatible server) and for `[tts]` and `[tts.fallback]` (Gemini, OpenRouter). A
  preset fills the method, server URL, structured output, output limit field and a key file, never the model, and
  writes nothing until "Save providers". It works without JavaScript. The key source stays only when the server
  stays the same.
- The model that answered: the API adapters read the answer's `model` field. The job log says "model answered by
  ..." for each call, the "Digest saved" line names the models of the run (`answered_models` in the `done`
  event), and each attempt gets `outputs/<task>-<attempt>.meta.json`. A 9router combo or an OpenRouter route that
  falls back to another model is visible now.
- `news-digest doctor` warns when a text block looks like 9router (port 20128, or a model list with combos) and
  `structured` is not `none`: 9router drops `response_format` for some providers without an error.
- docs/9router.md: how to run News Digest through a self-hosted 9router (key, dashboard password, no cloud sync,
  one combo per task, `structured = "none"`, cost unknown, only API-key providers).

- Model lists (W13): a "Fetch models" button on each provider block of Settings (text, each task override, TTS,
  TTS fallback, source finder) fetches the provider's free model list for the saved settings and offers the ids
  as choices of the model field (free text still works). A saved model that a fetched list does not name gets a
  warning. `news-digest doctor` checks every configured model against its list. `claude_cli` offers the aliases
  `fable`, `opus`, `sonnet` and `haiku`, and shows the id the last run resolved (now in the init event's job log
  detail). Lists are kept in memory for 10 minutes; no model call, no quota.
- Source finder (W11): "Find sources" in Settings > Sources asks a model with web search for news feeds that fit
  the profile and decision areas. The app checks each one (SSRF guard, a real RSS or Atom feed, at least 3 items in
  14 days, not paywall only, not a duplicate) before it is shown; Accept adds it to `sources.json`, Reject means it
  is never proposed again. It runs only on demand, after the worst case cost is confirmed. New config table
  `[source_finder]` (also in the provider form, with a "Test" button) and a `source_proposals` table. The model gets
  its provider's web search tool and no other tool: the one exception to the "no tools" rule.
- Feed pacing per host, `[fetch] min_interval_s` and `[fetch.host_min_interval_s]`: requests to Google News are
  2.5 s apart by default, other hosts are not spaced. A 429, or a 503 with Retry-After, is retried once, after
  Retry-After (at most 60 s) or 5 s. A paced host that still asks to wait gets no more requests in that run.
- Feed errors you can see (W3): the "N feed errors" count on Home, the archive and the digest page links to a new
  page per run, `/r/<run_id>/feed-errors`, with each failed source and its error. Settings > Sources flags a
  source that failed in the last 3 or more runs in a row, with the count and its last error. Each run records this
  in a new SQLite table, `source_failures` (migration `0002`).

- TTS fallback provider, `[tts.fallback]` and `[tts.fallback.prices]`: when the main TTS provider fails a section
  with a 429 or a server error, that section and the rest of the episode use the fallback (for example Gemini
  direct with OpenRouter as the fallback). A rejected request or broken audio does not switch, and nothing is
  retried on the same provider. Each provider has its own local count. `episode.json` and the player name the
  provider and model of each section. The radio estimate (page, API and `news-digest radio`) shows the fallback
  and its worst-case cost. Settings has a "Speech fallback" block with a free "Test", and `doctor` checks it.

### Changed

- Settings is split into six pages with a tab bar: General (`/settings`), Profile, Sources, Feedback, AI providers
  and Server (`/settings/<tab>`). The forms and their fields did not change; a save returns to its tab, and old
  links like `/settings#providers-h` go to the right tab.
- The text "Test" of an OpenAI-compatible server other than OpenRouter says "accepted the key" when the server
  refuses `GET /models` without the key (one more GET without the key), instead of "key not checked". A server
  that answers without a key still gets "key not checked"; one with no key set gets "no key set".

- Radio: no separate "act now" section. A "For you" story with status `act` is read in its area section with the
  other stories of that area, and its action is one short sentence. `act` is no longer a reserved area id.
  Old scripts that still have an `act` section are reused as they are by "Try again".
- Radio script prompt: a neutral greeting (no "good evening" on a morning run), an intro that previews the main
  stories without judging urgency, every story told completely with the length target as a guide (longer when
  needed, never padded), no exact versions, ids or counts that a listener does not need, the original source
  named (not "discussed on Hacker News", no view counts), varied short transitions, a short "How to write a
  story for radio" block with an example, and a shorter data part. The script task now gets the reader profile
  in `<reader_profile>`, so it knows who the listener is. "Calm news broadcast style" is said once, in the main
  prompt.
- Digest relevance ("profile + big shifts"): in the shortlist and the digest, a story about a product, tool,
  library, app, store, game or service counts only when it names something in the profile's "What I use", is a
  big shift for the whole field, or is a security problem that reaches the reader anyway (OS, browser, phone,
  router). This applies to "For you", the area sections and forums; short or empty area sections are fine.
  `know` now means it touches the reader directly. Hacker News and Reddit scores only break ties. The example
  profiles have a matching "Not for me (tools)" line.

- Reddit without a `[reddit]` table no longer adds a warning to each digest. Settings and `news-digest doctor`
  show one quiet note instead, with a link to the Reddit setup page. Real Reddit errors still show as warnings.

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
- Settings: the text and speech providers are editable in a form (method, models, server URL, limits, key file
  path or key variable, task overrides, prices). A save is checked with the config rules, keeps the comments and
  key order of `config.toml`, keeps the last 5 backups, and takes effect without a restart (a running job keeps
  its config). Key values are never shown or accepted; a key file that is missing or readable by others gets a
  warning. `[server]` and `data_dir` stay file-only and are shown read-only. Providers are saved only from
  this machine: through Tailscale the form is read only.
- Radio script task in Arabic (Modern Standard Arabic with full diacritics) or plain mode.
- Import of an old `~/news-digests` archive (read only).
- Web app manifest and icons, so the app can be added to a phone home screen over the Tailscale HTTPS URL
  (standalone window, light and dark theme colors, maskable icon, apple-touch-icon and favicon). No service
  worker and no offline cache.
- Open-source files: `LICENSE` (MIT), `CONTRIBUTING.md`, `SECURITY.md`, `THIRD_PARTY.md` and this changelog.
- CI workflow (ruff, pytest, and a gitleaks scan of the history and the tree) and `.gitleaks.toml`, which allowlists
  the fake keys in the tests.

### Changed

- Page URLs: the archive is `/archive` and the run page is `/run`. The old `/runs` and `/jobs` redirect (308)
  with their query string, so bookmarks still work. API paths are the same.
- Home: without an episode, the radio card has a "Make radio episode" button and the radio tile is "Make radio";
  both open the radio page with the estimate and the confirm button. With radio off there is no such button.
- Home: with the sidebar visible, the tiles are only Listen (or Make radio) and Run now; a phone keeps Archive,
  Stories and Settings too. "Run now" shows once (the form in "Recent runs" is replaced by an "All runs" link).
- Home and the digest page show "2 of 4 done" next to "For you"; the digest page updates it when Done is pressed.

### Fixed

- Archive and Home showed the numbers of an imported run twice ("5 items · 1 feed error · 5 items · 4 feeds,
  1 error"). The import stores the numbers correctly; the row also added the old digest's own stats text. A
  row now shows each number once. An imported run whose old folder had no `raw.json` shows no item or feed
  error numbers (the old stats text is not parsed).
