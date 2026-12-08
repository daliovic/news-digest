# News Digest

A personal news digest that ranks recent news by what each story changes for you, not by what is popular. An
optional daily radio episode reads it to you.

- It reads RSS feeds, Hacker News, Lobste.rs and Reddit. A language model sorts the news into your own areas (for
  example money, security, work and daily life), using a profile you write in plain text.
- Each digest is a web page with an archive that follows stories over several days. You mark stories with "More",
  "Less" or "Done", and the next digests take it into account.
- Optional: a short radio episode of the digest, in English or Arabic, with music.
- It runs on your own machine or server, with your own API keys. There is no account to create and no service in
  the middle.

![A digest page, made from the synthetic test data](docs/screenshot.png)

## Install

Pick one of three ways. All of them serve the app on port 8765.

### A. uv (laptop, WSL)

You need Linux or macOS (Windows through WSL), [uv](https://docs.astral.sh/uv/), and ffmpeg if you want the radio.
uv installs Python 3.12 or newer when needed.

```sh
uv tool install "news-digest[radio] @ git+https://github.com/daliovic/news-digest"
news-digest init                        # the generic examples; --examples tunisia for the Tunisia set
news-digest doctor                      # checks the config, keys, models, ffmpeg, the data folder and ports (no quota)
news-digest serve                       # open http://127.0.0.1:8765
news-digest install-service             # optional: shows a systemd user unit; add --yes --enable to write and start it
```

- `init` writes `~/.config/news-digest/config.toml` and copies an example profile and sources into the data
  folder. It never overwrites a file. `generic` (the default, and what `init` uses without a terminal) gives a
  profile to fill in and international feeds, with the radio off; `tunisia` gives a profile for someone in Tunisia
  and Tunisian feeds, with an Arabic radio turned on. In a terminal, `init` asks which one (Enter: generic).
- The config starts with OpenRouter as the text provider and no model: the setup page asks for the key and a
  model (see "First run"). Until a model is set, `news-digest doctor` fails on it and no digest runs.
- `[radio]` adds numpy. ffmpeg comes from your OS (for example `sudo apt install ffmpeg`).
- `news-digest install-service --yes --enable` writes the systemd user unit and starts the service. To keep it
  running after you log out, run `loginctl enable-linger $USER` once.
- Upgrade: `uv tool upgrade news-digest`. For an install from a checkout (`"news-digest[radio] @ file://$PWD"`),
  pull it and run the same install line again with `--reinstall`. Your config and data are outside the install.
- Other commands: `news-digest run` makes one digest now (for cron), and `news-digest radio <run_id>` makes the
  episode of a run (it shows the cost estimate and asks first). Every command has `--help`. Use
  `news-digest --config <path> <command>` for another config file.
- This install can also use `claude_cli` (your Claude Code login) as the text model: the example config has it
  as a commented block under `[text]`. The Docker image cannot.

### B. Docker (server)

The image is `ghcr.io/daliovic/news-digest` (linux/amd64 and linux/arm64). On a server, the app runs in
[login mode](docs/remote-access.md#login-mode-your-own-server) (its own accounts and passwords) behind a reverse
proxy that gives HTTPS, such as Caddy, Coolify or Traefik.

```sh
mkdir news-digest && cd news-digest
curl -fsSLO https://raw.githubusercontent.com/daliovic/news-digest/main/compose.yaml
mkdir -m 700 secrets                    # optional key files (mounted read only at /run/secrets)
docker compose pull && docker compose up -d
docker compose logs app                 # the first start writes /data/config.toml and prints the next steps
docker compose exec app news-digest user add --email you@example.com --admin
```

The port is published on `127.0.0.1:8765` only. Compose keeps two volumes: `data` (the config, the accounts and
the runs) and `keys` (only the master key of the saved API keys; back it up apart from the data). Then set
`[server] hosts` and `trusted_proxies`, point your reverse proxy at the app, log in, and the setup page asks for an
API provider. [docs/docker.md](docs/docker.md) has each step, with Caddy, Coolify and Traefik examples, keys, the
master key, upgrades and backups. To build the image yourself, run
`docker compose up -d --build` in a checkout of this repo.

### C. Docker with a Tailscale sidecar (phone access, no open port)

A [Tailscale](https://tailscale.com) container joins your tailnet and serves the app over HTTPS. Nothing is
published on the host, so you can open the app from your phone without opening a port. You need a Tailscale auth
key.

```sh
mkdir news-digest && cd news-digest
base=https://raw.githubusercontent.com/daliovic/news-digest/main/deploy/tailscale
curl -fsSLO "$base/compose.yaml"
curl -fsSL --create-dirs -o tailscale/serve.json "$base/tailscale/serve.json"
mkdir -m 700 secrets                    # optional key files
install -m 600 /dev/null .env && $EDITOR .env   # one line: TS_AUTHKEY=tskey-auth-...
docker compose pull && docker compose up -d
docker compose exec app sed -i 's/^bind = .*/bind = "127.0.0.1"/' /data/config.toml
docker compose exec app sed -i 's/^trusted_proxies = .*/trusted_proxies = ["127.0.0.1"]/' /data/config.toml
docker compose exec app sed -i 's/^hosts = .*/hosts = ["news.your-tailnet.ts.net"]/' /data/config.toml
docker compose restart app
docker compose exec app news-digest user add --email you@example.com --admin
```

Replace `your-tailnet` with the name of your tailnet. The app then answers on `https://news.your-tailnet.ts.net`,
where you log in and the setup page asks for an API provider. The first `sed` line makes the app listen only
inside the sidecar's network, so only `tailscale serve` reaches it. Why this matters, and a tailnet policy that
allows only port 443: [docs/docker.md, setup C](docs/docker.md#setup-c-tailscale-sidecar). The volumes are the
same as in B, plus the Tailscale state.
This setup has not been tested end to end yet.

## First run

Open the app. While there is no digest yet and the install is not set up, Home opens the setup page (`/setup`):

1. Copy an example profile and sources (generic or Tunisia). A file that is already there is kept.
2. Choose the text provider and paste its API key (or, under Advanced, name a key file or a key variable).
3. Click **Test and list models** (free, no model call) and pick a model from the provider's list.
4. Edit your profile, then click **Run now** for the first digest.

In login mode, setting the provider needs an admin who entered the password in the last 10 minutes. In Tailscale
mode, set it from the machine itself (`http://127.0.0.1:8766/setup`). Without the browser, edit the config
(`[text]` for the provider, `[radio]` and `[tts]` for the radio) and your profile by hand, run
`news-digest doctor` again, then `news-digest run`.

Check `timezone` at the top of the config: the daily run and the dates on the pages use it. `init` writes the
system time zone, and the Docker image writes the `TZ` of `compose.yaml`. Edit it by hand, then restart the app.

## Costs

You pay your providers directly. These numbers are approximate, measured on real runs. Prices change, so check
your provider's page.

| What | Tokens | Cost, about |
|---|---|---|
| One digest (one rank call) | about 16k input, 1k to 2k output | about $0.02 with a flash-class model (Gemini 3.8 Flash on OpenRouter) |
| Radio script | 5k to 7k input, 8k output | $0.20 with an Opus-class model, much less with a smaller model |
| Radio voice (Gemini TTS) | about 6 minutes of audio | $0.07 |
| Key facts of the top articles (`extract`, on by default) | about 8k to 15k input, 1k output | under $0.01 with a flash-class model |
| Web search (optional, up to 10 searches) | Exa $0.007 each; Anthropic $0.01 each plus about 14k input tokens | up to $0.07 with Exa (free $10 credit a month), about $0.12 with Anthropic Haiku |

The app shows the cost of each run when it knows it: OpenRouter and Claude Code report a cost, and for other API
providers you add their prices in `[text.prices]` (and `[tts.prices]` for the voice). Without prices, a run shows
"cost unknown". Before a radio episode you start, the app shows the estimated cost and asks first. With `claude_cli`, a run
uses your Claude plan, and the cost shown is what Claude Code reports.

Google's Gemini API has a free tier for some text and speech models. It can be enough for one digest and one
episode a day, but its limits change without notice. See [docs/radio.md](docs/radio.md) for a Gemini voice with a
paid fallback.

## Providers

Settings > AI providers (and the setup page) starts each job with a **Provider** choice: Claude Code, Codex CLI,
the API providers below, 9router, or another OpenAI- or Anthropic-compatible server. It sets the server and the
method and shows only the fields that provider needs; a new provider needs a model chosen for it. **Refresh list**
asks the provider for its models (free, no model call).

- **OpenRouter**: many models with one key, and it reports the cost of each call.
- **Google Gemini**: text through its OpenAI-compatible endpoint, and the radio voice. Has a free tier.
- **Anthropic**: the Claude API directly.
- **A local server** that speaks the OpenAI API (for example llama.cpp, Ollama or vLLM).
- **Claude Code** (`claude_cli`, uv install only): uses your Claude subscription through `claude -p`.
- **[9router](docs/9router.md)** (optional): a router you run yourself, to spread tasks over several providers with
  automatic fallback. Put only providers you reach with an API key in it. 9router can also route consumer
  subscriptions (such as Claude, ChatGPT or Copilot plans), but that may break those providers' terms, and the
  account can be blocked.

Keys never go in the config. Paste a key in the write-only API key field in Settings > AI providers or on the
setup page: the app saves it encrypted (AES-256-GCM) and never shows it again. A key file (mode 600) or an
environment variable also works. The limit: the master key that opens the saved keys is on the same machine, so it
protects a copy of the data folder (a backup), not someone who can read your files or control the app. The config
blocks for each method, per-task models and where keys live: [docs/providers.md](docs/providers.md).

## Radio

The radio turns a digest into a short spoken episode (about 7 minutes by default), one TTS request per section,
mixed with music. It is off in the generic example: set `[radio] enabled = true` and add a TTS key. The
recommended setup is Gemini TTS directly (its free tier fits one episode a day), with OpenRouter as a paid
fallback. The app never retries a TTS request on its own and counts every request against a daily cap. Setup,
limits and prices: [docs/radio.md](docs/radio.md).

## Reddit

Reddit needs your own small Reddit app (free). Reddit now approves new apps by hand, so this can take time or
fail; an app you already have works. Without it, Reddit sources are skipped quietly and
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
your profile, and the app (not the model) checks each one before you see it. You accept or reject each proposal.
It costs money or plan usage, so it runs only when you start it, after it shows the worst case. Setup:
[docs/source-finder.md](docs/source-finder.md).

## Web search in the digest

Optional and off by default. With `[search]` set, a run searches the web like Claude Code does, with up to about
10 searches: today's news for your areas (the results join the feed items and are ranked with them), another
outlet for a top story behind a paywall or a Google News link, and other outlets on the top stories for the radio.
The run page shows the worst case first, and the job log and the run record the searches and their cost.

```toml
[search]
backend = "exa"             # preferred: its own free key at https://exa.ai ($10 credit a month)
api_key_file = "~/.config/exa/api-key"
# backend = "openrouter"    # with your OpenRouter key; or "anthropic" with an Anthropic key
# model = "claude-haiku-5-5"   # openrouter and anthropic: the model that runs the search tool
```

A Gemini key alone has no search backend (Google's terms forbid this use). The search queries are written from
your profile without private details, and go to the search provider. Every page is read by the app through the
same guard as the articles, and the `extract` step turns the pages into key facts for the radio. Details: spec
section 11 ([docs/spec.md](docs/spec.md)).

## Remote access

The app listens only on 127.0.0.1. To open it from another device:

- **Tailscale** (uv install): set `[server] remote_access = "tailscale"` and run `tailscale serve`. Every request
  must come from an allowed Tailscale login.
- **Login mode** (a server behind a reverse proxy, and the Docker image): set `remote_access = "login"`. The app
  then has its own accounts (`news-digest user add`, `news-digest user list` and more).

On a phone, you can add the app to the home screen, and it then opens in its own window. Details for both modes:
[docs/remote-access.md](docs/remote-access.md).

## Import an old archive

If you used the old news-digest skill, import its archive (it is only read, never changed):

```sh
news-digest import --archive ~/news-digests --profile <old-profile.md> --sources <old-sources.json>
```

`--profile` and `--sources` are the `profile.md` and `sources.json` the old skill used.

Run `news-digest init` first (the import needs the config). It copies the runs, feedback, profile, sources and some
settings, and never replaces what is already there, so you can run it again. The one exception: a `profile.md` or
`sources.json` that is still exactly the example `init` copied (not edited) is replaced by your old one. The daily
run stays off: turn it on in Settings > General.

## Data

`~/.config/news-digest/config.toml` holds the settings (key file paths and saved key names, never keys). You can
edit the text and speech providers in Settings > AI providers: a typed key goes to the encrypted key store, never
into the config. The page keeps the comments of the file, and keeps the last 5 versions as
`config.toml.bak-<time>` next to it. Edit `[server]`, `data_dir` and `timezone` by hand, then restart the app.

The data folder (`~/.local/share/news-digest/`, set by `data_dir`) holds `app.db`, `profile.md`, `sources.json`,
`keys.json` (the saved keys, encrypted), `runs/<run_id>/` (each digest and its radio episode) and `cache/`. The
master key of the saved keys is `master.key` next to `config.toml`. To back up, copy the config folder and the
data folder, and keep the master key apart from the data backups. In Docker, the config and the data are in the
`/data` volume and the master key in the `/keys` volume (see [docs/docker.md](docs/docker.md#master-key)).

## Privacy

Everything stays on your machine: the digests, the archive, your profile and your feedback. Providers get only
what each call needs: the text model gets the fetched news and your profile, the TTS provider gets the script of
one section, and feeds, Reddit and the sites of the top stories get plain read requests. Keys go only in request
headers. The model has no tools and gets no file paths, settings or keys. The one exception is "Find sources",
which gives its model the provider's web search (and nothing else); it sends your profile, your decision areas
and the URLs of your sources. With `[search]` on, the search provider gets the queries (written from your profile,
without private details) and the titles of the top stories; with `openrouter` or `anthropic`, the search model
gets only the query.

## Credits

- Music: two tracks from Pixabay, by NastelBom and Krasnoshchok. See [MUSIC.md](MUSIC.md).
- Icons: [Lucide](https://lucide.dev) (ISC). See [THIRD_PARTY.md](THIRD_PARTY.md).

## License

MIT, see [LICENSE](LICENSE). The bundled music is not under the MIT License: see [MUSIC.md](MUSIC.md).

## Development

```sh
git clone https://github.com/daliovic/news-digest && cd news-digest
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
See also [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md) and [CHANGELOG.md](CHANGELOG.md).
