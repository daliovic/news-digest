# News Digest

A daily news digest that ranks recent news by what it changes for you, not by what is popular.

- It reads RSS feeds, Hacker News, Lobste.rs and Reddit, and a language model sorts the news into your own areas
  (for example money, security, work and daily life), using a profile you write.
- Each digest is a local web page, with an archive that follows stories over several days.
- Optional: a short radio episode of the digest, in Arabic or English, with music. It needs a TTS key.

It is a small app for its author and a few friends. Everything runs on your own machine.

![A digest page, made from the synthetic test data](docs/screenshot.png)

## Quick start

There are three ways to install it:

- **uv**, on a laptop, in WSL, or on any machine where you want `claude_cli` or `codex_cli`: the steps below.
- **Docker**, on a server: `docker compose up -d` with the `compose.yaml` of this repo. The app then runs in
  [login mode](#login-mode-your-own-server) behind a reverse proxy (Caddy, Coolify or Traefik). See
  [docs/docker.md](docs/docker.md). The image has no `claude_cli` or `codex_cli`: use an API method there.
- **Docker + Tailscale**: the same image with a Tailscale sidecar, reachable only in your tailnet. See
  [docs/docker.md, setup C](docs/docker.md#setup-c-tailscale-sidecar).

With uv: you need Linux or macOS (Windows through WSL), [uv](https://docs.astral.sh/uv/), and ffmpeg for the radio. uv
installs Python 3.12 or newer when needed. There is no public repo yet: install from a checkout of this repo, or
from the git URL the author gives you (`"news-digest[radio] @ git+<that URL>"`).

```sh
cd news-digest-app                                    # your checkout
uv tool install "news-digest[radio] @ file://$PWD"   # [radio] adds numpy; ffmpeg comes from your OS
news-digest init --examples generic     # or --examples tunisia
news-digest doctor                      # checks the config, keys, models, ffmpeg, the data folder and ports (no quota)
news-digest serve                       # open http://127.0.0.1:8765
news-digest install-service             # optional: shows a systemd user unit; add --yes to write it
```

- `init` writes `~/.config/news-digest/config.toml` and copies an example profile and sources into the data
  folder. It never overwrites a file. `generic` gives a profile to fill in and international feeds, with the
  radio off; `tunisia` gives the author's profile and Tunisia feeds, with an Arabic radio turned on.
- Then edit the config (time zone, `[text]`, `[radio]`) and your profile, and run `doctor` again.
- `news-digest install-service --yes --enable` also starts the service. To keep it running after you log out,
  run `loginctl enable-linger $USER` once.
- Other commands: `news-digest run` makes one digest now (for cron), and `news-digest radio <run_id>` makes the
  episode of a run (it shows the cost estimate and asks first). Every command has `--help`. Use
  `news-digest --config <path> <command>` for another config file.
- Upgrade: for a `file://` install, pull the checkout, then run the same `uv tool install` line again with
  `--reinstall`. For a git URL install, run `uv tool upgrade news-digest`. Your config and data are outside the
  install.

## Text model

Set `[text] method` in the config. Each block below is a complete `[text]` table.

**`claude_cli`**: uses Claude Code (`claude -p`) with your Claude subscription. Install Claude Code and log in
once; the app never stores your Claude login. `max_budget_usd` is the most one call may spend.

```toml
[text]
method = "claude_cli"
model = "sonnet"
models = ["haiku", "sonnet", "opus"]   # the choices on the run page
max_budget_usd = 1.0
```

**`openai_compat`**: any OpenAI-compatible API, for example OpenRouter or a local server. `base_url` includes `/v1`.

```toml
[text]
method = "openai_compat"
base_url = "https://openrouter.ai/api/v1"
model = "google/gemini-3.8-flash"
api_key_file = "~/.config/openrouter/api-key"
```

**`anthropic_compat`**: the Anthropic Messages API, or a server that speaks it. `base_url` has no `/v1`.

```toml
[text]
method = "anthropic_compat"
base_url = "https://api.anthropic.com"
model = "claude-sonnet-5-5"
max_output_tokens = 8000
api_key_file = "~/.config/anthropic/api-key"
```

`codex_cli` (Codex CLI with a ChatGPT login) is planned and does not work yet.

Settings > Providers has **presets** that fill the method, server URL, structured output and key file for
OpenRouter, Google Gemini, Anthropic, 9router and a local OpenAI-compatible server. Choose one and click **Fill
fields**; nothing is saved until you click **Save providers**. A preset never picks the model: use **Fetch models**
after saving.

To spread tasks over several providers with automatic fallback, you can run [9router](docs/9router.md) yourself
and point News Digest at it. Read [docs/9router.md](docs/9router.md) first: it must have a key, and it needs
`structured = "none"`.

Model ids change often, so do not guess them. In Settings > Providers, **Fetch models** (next to each model field)
asks the provider for its list of models (free: no model call) and offers the ids as choices. A saved model that
the list does not name gets a warning, and `news-digest doctor` checks every configured model the same way. For
`claude_cli` the choices are the Claude Code aliases (`fable`, `opus`, `sonnet`, `haiku`), which the CLI resolves
itself; after a run, the button also shows which full model id an alias meant.

One task can use another model, for example a stronger one for the radio script:

```toml
[text.tasks.radio_script]
model = "opus"
max_output_tokens = 16000
```

### Where keys live

Keys never go in the config: the app refuses to start if it finds one there. Put each key in its own file with
mode 600 and point to it with `api_key_file`. The convention is `~/.config/<service>/api-key`:

```sh
mkdir -p ~/.config/openrouter
install -m 600 /dev/null ~/.config/openrouter/api-key
$EDITOR ~/.config/openrouter/api-key    # paste the key, save
```

The app warns when a key file can be read by group or others. `api_key_env` can name an environment variable
instead (useful for tests; the systemd service does not see your shell variables). `doctor` checks that each key
file exists, but never shows the key.

## Radio

The radio is optional. It turns a digest into a short spoken episode (about 7 minutes by default), one TTS
request per section, mixed with music. The generic example starts with it off: to use it, set
`[radio] enabled = true` and add a TTS key (below). While it is off, `doctor` skips the radio checks.

```toml
[radio]
enabled = true
language = "en"            # or "ar"
script_rules = "plain"     # "msa-tunisia" for Modern Standard Arabic with full diacritics (needs language "ar")
max_sections = 7           # one TTS request per section
```

Before an episode you start (on a digest page or with `news-digest radio`), the app shows the number of
requests, the minutes, the cost and the quota left, and asks. It never retries a TTS request on its own, and it
counts every request (failed ones too) against `[tts] daily_request_cap`. The automatic episode after the daily
digest (turned on in Settings) does not ask, but it has the same cap. With a `[tts.fallback]`, each provider has
its own cap, and on automatic runs the fallback's `daily_request_cap` is the only limit on paid fallback requests:
set it to the number of sections (about 7).

**Recommended for a daily 7-section episode: Gemini direct, with OpenRouter as the fallback.** Gemini's free
tier is enough for one episode a day, and the fallback covers the days it is not.

**Gemini direct** (`provider = "gemini"`): a key from Google AI Studio. Each section is first checked with
`countTokens`, which is free and makes no audio, so a bad request fails before it uses quota.

```toml
[tts]
provider = "gemini"
model = "gemini-3.8-flash-tts"
voice = "Aoede"
api_key_file = "~/.config/gemini/api-key"
daily_request_cap = 10              # the free tier: 10 requests a day per model
min_interval_s = 35                 # wait between sections, for the free-tier per-minute limit
quota_reset = "America/Los_Angeles" # Gemini resets at midnight Pacific
```

The free tier limit, as Google reported it on 2026-11-30: `GenerateRequestsPerDayPerProjectPerModel-FreeTier`,
10 requests a day per model. A 7-section episode needs 7, so one episode a day fits, with little room for "Try
again" or "Regenerate section". Free tiers change without notice, so a day can still run out.

**OpenRouter as the fallback** (`[tts.fallback]`), paid with its credits. It is used only when Gemini fails a
section with a 429 (quota) or a server error: that section and the rest of the episode are then read by the
fallback. A rejected request (another 4xx) or broken audio does not switch. A section is never sent twice to the
same provider. Each provider has its own local count and cap, and the player shows which sections the fallback
read.

```toml
[tts.fallback]
provider = "openai_compat"
base_url = "https://openrouter.ai/api/v1"
model = "google/gemini-3.8-flash-tts"   # the same voice model, served by OpenRouter
api_key_file = "~/.config/openrouter/api-key"
daily_request_cap = 7               # the only limit on paid requests in the automatic episode

[tts.fallback.prices]               # USD per 1M tokens, for the cost estimate
checked = 2026-11-30
input = 0.50
output = 9.00
```

The fallback takes the same keys as `[tts]`; `provider` and `model` are required, and the voice and style default
to the `[tts]` ones. Before an episode, the estimate also shows the fallback and its worst-case cost (every
section read by it). The Settings page has a "Speech fallback" block with its own "Test" button. A
`[tts.fallback]` whose key cannot be read stops radio jobs until it is fixed or removed.

**OpenRouter only** (`provider = "openai_compat"` in `[tts]`) also works, without a fallback:

```toml
[tts]
provider = "openai_compat"
base_url = "https://openrouter.ai/api/v1"
model = "google/gemini-3.8-flash-tts"
voice = "Aoede"
api_key_file = "~/.config/openrouter/api-key"
```

The `[tts]` limit `daily_request_cap` (default 10) still applies on this route; raise it if your plan allows more.
`min_interval_s` (the wait between sections) is 0 by default on this route, so set it only if your provider has
a per-minute limit.

Add `[tts.prices]` (USD per 1M tokens, with the date you checked them) to see a cost in the estimate. The full
list of keys, with comments, is in [examples/config.example.toml](examples/config.example.toml).

## Reddit

Reddit needs your own small Reddit app (free, a few minutes). Without it, Reddit sources are skipped quietly and
everything else works: the digest shows no Reddit warning, and Settings and `news-digest doctor` show one note with
a link to the setup steps. See [docs/reddit-setup.md](docs/reddit-setup.md). When Reddit is set up, a real problem
(a failed login or a 429) still shows as a warning in the digest, and a subreddit that cannot be read (403 or 404)
as an error for that source.

```toml
[reddit]
client_id = "your-app-client-id"
client_secret_file = "~/.config/reddit/client-secret"
```

## Find new sources

Settings > Sources has a **Find sources** button. A model with web search looks for RSS or Atom feeds that fit
your profile and decision areas, and the app (not the model) checks each one: a public address only, a real feed
the app can read, at least 3 items in the last 14 days, not paywall only, and not a feed you have. The feeds that
pass show under Sources; **Accept** adds one to `sources.json` (in the section you choose), **Reject** means it is
never proposed again.

It costs money or plan usage, so it runs only when you start it: the button first shows the worst case and asks
you to confirm. It never runs on a schedule. The provider is set in `[source_finder]` (also in Settings >
Providers, with a free "Test" button):

```toml
[source_finder]
method = "openai_compat"                # or claude_cli (the default) or anthropic_compat
base_url = "https://openrouter.ai/api/v1"   # openai_compat works with OpenRouter only (its web search tool)
model = "anthropic/claude-sonnet-5.5"
api_key_file = "~/.config/openrouter/api-key"
max_candidates = 10                     # feeds asked for per search
```

With `openai_compat`, OpenRouter searches with Exa, not the model's own search: only then does OpenRouter stop at
`search_max_uses` searches. Leave `search_price_usd` unset there: the app uses Exa's price, 0.007 USD per search
plus 0.001 USD per result above 10 (`search_max_results`). One call can then make up to
`search_max_uses` + 1 model turns, and the confirm page counts the token limits once per turn. If a job still goes past the worst case it showed
(more searches, output tokens or cost), the job log says so in a warning.

With `anthropic_compat`, leave `structured` unset (it means `none` there): web search adds citations, which the
Anthropic API refuses together with `json_schema` output. The app checks the JSON answer either way.

This is the one place where a model gets a tool: its provider's web search, and nothing else (no files, no page
fetch, no code). Web pages could try to steer it, so the app treats what it returns as untrusted: only URLs and
short labels, checked before you see them and shown as plain text.

## Remote access (phone)

The app listens only on 127.0.0.1. To open it from your phone, use [Tailscale](https://tailscale.com):

```toml
[server]
port = 8765
local_port = 8766                    # for the browser on this machine
remote_access = "tailscale"
allowed_logins = ["you@example.com"] # empty: the owner of the tailnet
```

Then run `tailscale serve --bg 8765` and open the HTTPS MagicDNS name of the machine. Every request on `port` must
come from an allowed Tailscale login. On the same machine, use `http://127.0.0.1:8766`. Details, and why tagged
devices are refused: [docs/architecture.md, section 7](docs/architecture.md#7-security).

The local listener trusts every request it gets. If you forward `local_port` to other devices (for example a
`tailscale serve --tcp` forward from a Windows host), each device that reaches it can do what this machine can,
including saving providers. Forward it only on a tailnet with your own devices.

The archive is at `/archive` and the run page at `/run`. Bookmarks of the old `/runs` and `/jobs` still work
(they redirect).

### Add to the home screen

The app has a web app manifest and icons, so you can add it to the phone home screen. It then opens in its own
window, without the browser bar. Open the HTTPS MagicDNS name first (the `tailscale serve` URL, not the
`127.0.0.1` one), then:

- **Android (Chrome)**: menu (three dots), then "Add to Home screen" (or "Install app").
- **iPhone (Safari)**: the Share button, then "Add to Home Screen".

There is no offline mode and no service worker: the app needs Tailscale to be on, like in the browser. The
manifest and the icons pass the same checks as every page (Host allowlist and Tailscale login).

## Login mode (your own server)

To run the app on a server without Tailscale (for example on a VPS behind Caddy or another reverse proxy), use the
app's own login. The [Docker image](docs/docker.md) sets it up on its first start; for the uv install, set it by
hand:

```toml
[server]
port = 8765
remote_access = "login"
hosts = ["news.example.com"]         # the public name the browser uses
bind = "127.0.0.1"                   # "0.0.0.0" only inside a container whose port only the proxy reaches
trusted_proxies = ["127.0.0.1"]      # the proxy's address, so the login limit sees the real client IP
secure_cookies = true                # keep it true: the proxy must serve HTTPS
```

Then add the first account (the password is asked twice, it is never an argument) and start the app:

```sh
news-digest user add --email you@example.com --admin
news-digest doctor
news-digest serve
```

Point the reverse proxy at `127.0.0.1:8765` with HTTPS, and keep the `Host` header (Caddy does by default). Every
page then needs a login, except `/login`, `/healthz` (answers `ok`, for a health check), the web app manifest
(`/manifest.webmanifest`) and the static files.

- Sessions last 30 days and are extended while you use them. The Account page changes the password and signs out
  the other sessions.
- After 5 failed logins in 15 minutes from one address or for one email, the login waits for a while (up to 15
  minutes), even with the right password. So anyone who knows your email can keep you locked out by trying wrong
  passwords. To get back in, wait 15 minutes, or restart the app (`news-digest serve`): the count is kept in
  memory only.
- Saving providers in Settings needs an admin who entered the password in the last 10 minutes, because a changed
  server URL and key file could send a key to another server.
- Manage accounts with `news-digest user list`, `news-digest user passwd --email you@example.com`,
  `news-digest user disable --email you@example.com`, `news-digest user enable --email you@example.com` and
  `news-digest user sessions --email you@example.com --revoke-all`.
- All accounts share one data folder. An account without `--admin` is not read only: it can do everything except
  save providers, so it can start runs and radio episodes (which spend your provider quota and money), edit the
  profile, sources and preferences, and accept source proposals. Give an account only to someone you trust with
  that.
- `news-digest doctor` checks login mode: an active admin, `secure_cookies`, `bind`, `trusted_proxies`, and a
  public name in `hosts`.

`secure_cookies = false` is only for a test over plain HTTP on your own machine. Details:
[docs/architecture.md, section 7](docs/architecture.md#7-security).

## Import an old archive

If you used the old news-digest skill, import its archive (it is only read, never changed):

```sh
news-digest import --archive ~/news-digests --profile <old-profile.md> --sources <old-sources.json>
```

`--profile` and `--sources` are the `profile.md` and `sources.json` the old skill used.

Run `news-digest init` first (the import needs the config). It copies the runs, feedback, profile, sources and some
settings, and never replaces what is already there, so you can run it again. The one exception: a `profile.md` or
`sources.json` that is still exactly the example `init` copied (not edited) is replaced by your old one. The daily
run stays off: turn it on in Settings.

## Data

`~/.config/news-digest/config.toml` holds the settings (key file paths, never keys). You can edit the text and
speech providers in Settings: the page takes key file paths, never keys, keeps the comments of the file, and keeps
the last 5 versions as `config.toml.bak-<time>` next to it. Edit `[server]` and `data_dir` by hand, then restart
the app. The data folder
(`~/.local/share/news-digest/`, set by `data_dir`) holds `app.db`, `profile.md`, `sources.json`, `runs/<run_id>/`
(each digest and its radio episode) and `cache/`. To back up, copy those two places.

## Privacy

Everything stays on your machine: the digests, the archive, your profile and your feedback. Providers get only
what each call needs: the text model gets the fetched news and your profile, the TTS provider gets the script of
one section, and feeds, Reddit and the sites of the top stories get plain read requests. Keys go only in request
headers. The model has no tools and gets no file paths, settings or keys. The one exception is "Find sources",
which gives its model the provider's web search (and nothing else); it sends your profile, your decision areas
and the URLs of your sources.

## Credits

- Music: two tracks from Pixabay, by NastelBom and Krasnoshchok. See [MUSIC.md](MUSIC.md).
- Icons: [Lucide](https://lucide.dev) (ISC). See [THIRD_PARTY.md](THIRD_PARTY.md).

## License

MIT, see [LICENSE](LICENSE). The bundled music is not under the MIT License: see [MUSIC.md](MUSIC.md).

## Development

```sh
uv sync
uv run ruff check
uv run pytest
uv run news-digest --config <config.toml> serve
```

A demo with a fake model and fake TTS (no provider, no quota). It serves a copy of the synthetic fixtures until
Ctrl-C:

```sh
uv run python scripts/fake_run.py serve                                          # open the printed address, then Run
uv run --with playwright python scripts/fake_run.py screenshots <folder>         # run page during and after a run
uv run --with playwright python scripts/fake_run.py radio-screenshots <folder>   # a radio episode (FakeTTS)
```

Screenshots of Home, a digest and the archive (Playwright stays in the uv cache, it is not a project dependency):

```sh
uv run --with playwright playwright install chromium-headless-shell   # once, into ~/.cache/ms-playwright
uv run --with playwright python scripts/screenshots.py <output folder>
```

The design is in [docs/spec.md](docs/spec.md) and [docs/architecture.md](docs/architecture.md).
See also [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).
