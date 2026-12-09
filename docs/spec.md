# News Digest: spec (redesign)

Status: draft for the owner's review, 2026-11-28. Read with [architecture.md](architecture.md). Research:
[text generation](research/text-generation.md), [TTS](research/tts.md), [stack](research/stack.md),
[open source](research/open-source.md), [model lists](research/model-lists.md).

## 1. Decisions

Made by the owner (2026-11-28):

| Topic | Decision |
|---|---|
| License | MIT for code and docs. Music is excluded and has its own notice. |
| Music | Bundle both Pixabay tracks in `music/` with a `MUSIC.md` notice. Config can point to the user's own file. |
| The author's profile and Tunisia feeds | Ship as named examples (`examples/profile.tunisia.md`, `examples/sources.tunisia.json`) next to generic ones. |
| Git history | The new repo uses the owner's public name and email from its first commit and is published with its own history (the owner's choice, after first choosing a squash). The old repo is never published. |
| Pipeline | Option A: the app fetches feeds, Reddit and articles in code. The model has no tools in every method. The one exception is the source finder (below): web search only. |
| Stack | Python, Starlette + Jinja2 + uvicorn, server-rendered HTML with small vanilla JS. No SPA, no build step. (MERN was asked about; it was compared and not chosen: MongoDB is a server each friend must run, and a Node backend means rewriting the Python pipeline and the approved numpy mix.) |
| Storage | Files per run, SQLite for feedback, runs, jobs, quota and preferences. |
| MVP text methods | `claude_cli`, `openai_compat`, `anthropic_compat`. `codex_cli` right after the MVP. |
| Output token limit field | `[text] token_param` (also per task): `max_tokens` (default) or `max_completion_tokens`, which OpenAI reasoning models need. Only `openai_compat` reads it; `anthropic_compat` always sends `max_tokens`. (owner decision, 2026-11-28) |
| Reasoning effort | `[text] reasoning` (also per task): `none`, `minimal`, `low`, `medium` or `high`; absent (the default) sends nothing, so the request is as before. `openai_compat` sends it on a server whose field is known: OpenRouter (`reasoning: {effort}`), OpenAI and Google Gemini (`reasoning_effort`). `anthropic_compat` sends `low`, `medium` or `high` as the Messages API effort (`output_config.effort`); `none` and `minimal` are a config error there, because the app sends only the Anthropic effort (`low`, `medium` or `high`), never a thinking setting. The config check refuses it for other `openai_compat` servers (9router included) and the CLI methods; a task that inherits a level its provider cannot send does not send it, and the config warns (doctor). Some models refuse `none` (OpenRouter models with mandatory reasoning, Gemini 3 and newer, some OpenAI models): `minimal` is the lowest level they take. Reasoning tokens are output tokens, so a lower effort leaves more of `max_output_tokens` for the answer; the Anthropic thinking is hidden but counts against `max_tokens` too, so `anthropic_compat` needs a high `max_output_tokens`: when no table sets it, an `anthropic_compat` table gets 32000 instead of 8000 (a step or the source finder inherits a value only when a table wrote one; the Anthropic presets of Settings write 32000), and a value written in the config always wins. (2026-12-08, after the two-stage live test cut a Gemini answer; Anthropic effort 2026-12-09, after the Anthropic model matrix) |
| Radio section breaks | One TTS request per section (at most 7 sections). Confirmed by the M0.5 live test (the owner listened and approved it, 2026-11-28): pace and loudness are as even across sections as in the one-request episode. The whisper fallback is not built. |
| TTS default model | `gemini-3.8-flash-tts` stays the default (owner decision, 2026-11-28). `gemini-3.8-flash-lite-tts` can be set in config, but in the M0.5 test it silently skipped about 480 characters of one section while returning `finishReason: STOP`. |
| Dropped text check | After each TTS section, the app compares its seconds per character with the other sections and flags a section that is far too short (spec section 7, step 5). No whisper dependency. (owner decision, 2026-11-28) |
| Radio switch | `[radio] enabled` gates all radio (default `false`). When it is false, every radio job is refused (the API answers 400 "radio is off in config ([radio] enabled)", `news-digest radio` says the same and exits 1), the scheduler starts no radio job, and the pages show a short note instead of the Make radio, Try again, Rewrite script and Regenerate section forms. Episodes made before still play. (owner decision, 2026-11-28) |
| Radio in `init` and `doctor` | `news-digest init --examples generic` writes `[radio] enabled = false` (as in the example config); `--examples tunisia` turns it on, in Arabic with `msa-tunisia`. With radio off, `doctor` skips the radio checks (ffmpeg, numpy, the TTS key and the TTS check) and prints one info line, "radio is off ([radio] enabled)". The README says the radio is optional and needs `[radio] enabled = true` and a TTS key. (owner decision, 2026-11-29) |
| Repo | A new, separate local repo for the new app. The old repo and its live checkout are not changed. |
| Look | Similar to the ElevenLabs web app (style, not brand), light and dark mode following the system. |
| UI mockup | Approved (owner decision, 2026-11-28): `docs/mockups/` is the design reference for T3.1. Home shows a compact "For you" list; feedback is a More / Less / Done pill group on "For you" cards and icon-only buttons on section items; the developing story timeline is collapsed by default. See section 6.1. |
| Reddit not set up | Keep the subreddits in the example sources. Without a `[reddit]` table, the digest carries no Reddit warning: Settings (sources card) and `news-digest doctor` (an info line) show one quiet note that the subreddits are skipped, with a link to [reddit-setup.md](reddit-setup.md). A `[reddit]` table without a secret, and real Reddit errors (login failed, 403, 429), still give a warning. (owner decision, 2026-11-30) |
| Google News | Not resolved. Examples use direct publisher feeds where they exist; other Google News stories are "feed text only". |
| Reddit | Reddit's official OAuth API, app-only (client credentials): each user registers their own Reddit app ([reddit-setup.md](reddit-setup.md)). `/r/<sub>/top?t=day` on `oauth.reddit.com`, with scores and comments. No MCP. (owner decision, 2026-11-28, after the T1.1 check: the public JSON listing answered 403 "blocked by network security" on this machine.) |
| TTS fallback provider | Live TTS uses Gemini direct (`gemini-3.8-flash-tts`, free tier: 10 requests a day per model, `min_interval_s = 35`). An optional `[tts.fallback]` provider (for example OpenRouter) is used only when the main provider fails: a 429 (`QuotaExceeded`) or a server error (`ProviderError`) on a section moves that section and every later section of the job to the fallback. A rejected request (`RequestRejected`, a 4xx other than 429), a key problem (`ConfigError`) and `BadAudio` do not switch. The same section is never retried on the same provider. Each provider keeps its own local counter and cap. Each section records the provider and model that made it (section 7). (owner decision, 2026-11-30) |
| Source finder (W11) | A configurable provider (`[source_finder]`) searches the web for news feeds that match the profile and the decision areas. The app, not the model, checks each candidate (SSRF guard, a real RSS or Atom feed with recent items, not paywall only, not a duplicate). Proposals show in Settings > Sources, where each one is accepted (added to `sources.json`) or rejected (never proposed again). It runs only on demand, after the cost estimate is confirmed; never on a schedule. The model gets the provider's web search tool and nothing else: no file access, no fetch, no code execution. This is the only exception to the "no tools" rule. (owner decision, 2026-11-30; section 10) |
| Model lists (W13) | Model ids come from the provider's free model list, not from memory (the owner: "let's fetch the models for the providers instead of guessing"). Settings has a "Refresh list" button per provider block that offers the listed ids as choices (free text still allowed); a saved model that is not in a fetched list gets a warning, not an error (lists can be incomplete); `news-digest doctor` checks every configured model against its list. `claude_cli` has no list: the form offers the CLI aliases and shows the id the last run resolved. Docs and examples use ids checked against the lists. (owner decision, 2026-11-30; section 3, "Model lists", and [research/model-lists.md](research/model-lists.md)) |
| Radio script and digest relevance | Radio (owner decision, 2026-12-01): no separate `act` section, each `act` story goes into its area with one short sentence for its action; the script prompt asks for a neutral greeting, an intro that previews without judging urgency, complete stories with the length as a guide (the owner: "I don't mind going longer if needed as long as the stories are complete and not being filled for nothing"), numbers only when they matter, the original source, and gets the reader profile. Digest ("profile + big shifts", owner decision, 2026-12-01): a story about a product, tool, library, app, store, game or service counts only when it names something in the profile's "What I use", is a big shift for the whole field, or is a security problem that reaches the reader anyway (OS, browser, phone, router); otherwise it is dropped. This applies to "For you", the area sections and forums; short or empty area sections are fine. Hacker News and Reddit scores only break ties. Section 7. |
| Providers in Settings | The provider keys of `config.toml` are edited in Settings with a form (not a wizard): `[text]`, `[text.prices]`, `[text.tasks.<task>]`, `[tts]`, `[tts.prices]`, `[tts.fallback]`, `[tts.fallback.prices]`, `[source_finder]`, `[source_finder.prices]`, `[search]` and `[search.prices]` (the list is in section 3). `[server]` and `data_dir` stay file-only and are shown read-only. The page takes key file paths and key variable names, and a key value in a write-only field: it is stored encrypted (never in config.toml) and never shown again (owner decision, 2026-12-01, replacing "never key values"). A save is checked with the same rules as a config load, keeps comments and key order, backs up the old file and reloads the config in the running app without a restart. (owner decision, 2026-11-30) The form is one card per AI job (Writing, Voice with the backup voice, Finding sources, Web search), each with a header that shows the saved settings in plain words and its own form and Save, which changes only that job's tables. (owner decision, 2026-12-01, Settings redesign PR 4) Each card starts with a "Provider" choice in plain words that replaces the presets and the method select; only the fields of that provider are shown, the rest is folded under "Advanced"; a provider change clears the model and a save needs a new one. The setup page uses the same block. (owner decision, 2026-12-01, Settings redesign PR 5; section 3, "Providers") |
| One digest flow | The flow of 0.2 (cluster in code, one rank call, sections in code) is the only flow; the first flow (shortlist and digest calls, "For you", forums, "Also happening") was removed with no backward compatibility, since nobody used the app yet. Runs of that flow stay in the archive with a short "made by an older version" page. (owner decision, 2026-12-08, after the two live comparisons of 2026-12-08) |

Taken by the coordinator from research recommendations (the owner can change them in review):

| Topic | Choice | Why |
|---|---|---|
| Install | `uv tool install` from git, `[radio]` extra. No Docker in v1. | Agent CLIs must be logged in on the host. |
| Users | One install per friend, single user. | Each friend uses their own plan, keys and data. |
| Remote access | Tailscale HTTP serve with a login allowlist on the main port; a second local-only port for the same machine. Host allowlist always on. | Today a missing header counts as local, which a TCP forward would open to the whole tailnet. |
| Scheduler | Built-in daily scheduler with catch-up, plus `news-digest run` for cron or timers. | Same on Linux, macOS and WSL. |
| Schema checks | `jsonschema` package. | The app has dependencies anyway. |
| Claude subscription users | No `--bare` (it ignores subscription logins). Use `--setting-sources ""` (confirmed in T2.2) so CLAUDE.md, memory and hooks are not loaded, with `--safe-mode` as the fallback, in an empty temp folder with `--system-prompt-file` and no tools. | Works with Pro/Max logins. |
| Claude login for `claude_cli` (owner decision, 2026-11-28) | `claude_cli` always uses the Claude subscription login: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_BASE_URL` are removed from its environment. The `apiKeySource` of the init event is logged, with a warning when it is not "none". | Billing through an Anthropic API key belongs to the `anthropic_compat` method. |
| TTS | Gemini via `generateContent` (countTokens dry run), default `gemini-3.8-flash-tts`, never auto-retry. OpenAI-compatible adapter targets OpenRouter. No OpenAI Realtime adapter. | Proven in the prototype; OpenAI `/v1/audio/speech` models end on 6 Jan 2027. |
| Distribution | Git URL only, no PyPI at first. | Small audience. |

Answered by the owner later on 2026-11-28: spec approved; a new repo; the author is the public name with a GitHub
`noreply` address; SECURITY.md uses GitHub private vulnerability reporting; the
M0.5 TTS test runs today with `gemini-3.8-flash-lite-tts` (20 free requests left on that model).

The two Pixabay attribution links: given by the owner on 2026-11-29 (MUSIC.md).

## 2. Scope

### MVP (v0.1)

1. Install with `uv tool install`; commands `init`, `doctor`, `serve`, `run`, `radio <run_id>`, `import`,
   `install-service`.
2. Daily digest run (manual or scheduled) with Option A pipeline: feeds (RSS, HN, Lobste.rs, Reddit API),
   feedback, history, clustering in code, one rank call, article reading, validation (the flow is in
   architecture 3.4; the first versions had a shortlist and a digest call, removed in 0.2).
3. Text methods: `claude_cli`, `openai_compat`, `anthropic_compat`, with a free "Test" check each.
4. Web app: latest digest, archive, story timeline (developing stories), search, feedback (up, down, done, undo),
   settings (profile, sources, preferences, provider status), run page with live log and cancel, about page.
5. Radio: script, TTS per section (Gemini and OpenAI-compatible), join, mix with the bundled music, player page,
   quota counter, cost estimate, cache.
6. Security as in [architecture.md, section 7](architecture.md#7-security).
7. Import of an old digest archive such as `~/news-digests` (read only). It keeps what the data folder has, except a `profile.md` or
   `sources.json` that is still an unchanged shipped example (as `init` copied it): that one is replaced. Edited
   files and links are kept.
8. Open-source files: README, LICENSE (MIT), MUSIC.md, CONTRIBUTING.md, SECURITY.md, CHANGELOG.md, examples, CI.

### After the MVP

- `codex_cli` method (first, once a tester has Codex).
- Two anchors (Gemini multi-speaker) as an option.
- Radio in more languages with checked prompts (English works from day one, Arabic is the tuned one).
- Podcast RSS feed of episodes for phone apps. Static HTML export of a digest. launchd plist for macOS.
- Dockerfile for API-only users. PyPI release.

### Out of scope

User accounts, shared hosting, local TTS voices, a SPA, a mobile app.

## 3. Configuration

`~/.config/news-digest/config.toml` (path can be changed with `--config` or `NEWS_DIGEST_CONFIG`). Example
(this is `examples/config.example.toml`):

```toml
data_dir = "~/.local/share/news-digest"
timezone = "UTC"                     # IANA name, like "Europe/Paris"; `init` writes the system time zone
language = "en"                      # digest language

[server]
port = 8765                          # in tailscale mode, the port `tailscale serve` points to
local_port = 8766                    # tailscale mode only: second listener for this machine, never served by Tailscale
remote_access = "off"                # "off" (local only) | "tailscale" | "login" (own login, behind a reverse proxy)
allowed_logins = []                  # tailscale mode; empty = the tailnet owner (start fails if it cannot be detected)
hosts = []                           # extra allowed Host entries as "name[:port]"; the MagicDNS name and serve port are detected
                                     # login mode: add the public name the browser uses, like "news.example.com"
bind = "127.0.0.1"                   # listen address; another one (like "0.0.0.0" in a container) only in login mode
secure_cookies = true                # login mode: the session cookie is HTTPS only; false only for a local HTTP test
trusted_proxies = []                 # login mode: reverse proxy addresses (or networks) whose X-Forwarded-For is read

[digest]
window = "24h"
history_runs = 5
per_area = 6                         # the most stories an area section shows (1 to 20): a maximum, not a target
read_top = 8                         # articles read for the best stories of all areas (0 to 20)
areas = [                            # decision areas, in priority order (ids: a-z and -)
  { id = "money",    title = "Money & banks" },
  { id = "security", title = "Security & privacy" },
  { id = "work",     title = "Work & tech stack" },
  { id = "life",     title = "Daily life" },
]

# The text model. The setup page (/setup) and Settings > AI providers set it.
[text]
method = "openai_compat"             # openai_compat | anthropic_compat | claude_cli | codex_cli
base_url = "https://openrouter.ai/api/v1"  # OpenAI-compatible includes /v1; Anthropic-compatible does not
api_key_file = "~/.config/openrouter/api-key"
# api_key_env = "OPENROUTER_API_KEY" # optional override
# model = "provider/model-id"        # no default: pick one from the provider's list (setup page step 3, Settings >
#                                    # "Refresh list"); `news-digest doctor` and runs refuse a [text] without a model
# models = ["provider/model-id"]     # run page choices; needs model, which must be one of them (default: model alone)
structured = "json_schema"           # json_schema | json_object | none
token_param = "max_tokens"           # or "max_completion_tokens" (OpenAI reasoning models); openai_compat only
# reasoning = "low"                  # none | minimal | low | medium | high; absent (default): not sent. On
#                                    # OpenRouter, OpenAI, Google Gemini and anthropic_compat (low, medium or high
#                                    # only: the app sends the Anthropic effort); also per step in [text.tasks.<task>].
#                                    # Gemini 3 and some OpenAI models refuse none: use minimal or low there
timeout_s = 600
max_input_tokens = 100000
# max_output_tokens = 8000           # absent: 8000, or 32000 for anthropic_compat (Anthropic-compatible APIs require
#                                    # it, and reasoning and the hidden Claude thinking count as output)
# [text.prices]                      # optional, API methods only: USD per 1M tokens of the [text] model above
# checked = "2026-11-28"             # the date you read them on the provider's page; a warning after 60 days
# input = 0.00                       # copy the real prices of your model here; the app never guesses them
# output = 0.00                      # without this table an API run shows "cost unknown (no [text.prices])"
# A cost the provider reports (OpenRouter) wins. The prices belong to the model of the table that sets them, so a
# run-page model or a [text.tasks.<task>] model without its own prices table shows "cost unknown".

# [text]                             # Claude Code example: your Claude plan, no API key (not in the Docker image)
# method = "claude_cli"
# model = "haiku"                    # a Claude Code alias: haiku | sonnet | opus
# models = ["haiku", "sonnet", "opus"]
# max_budget_usd = 1.0               # claude_cli only

[text.tasks.radio_script]            # optional per-task override (any [text] key)
# model = "provider/model-id"        # a stronger model for the script, if you want one
max_output_tokens = 32000            # the msa-tunisia rules (full Arabic diacritics) need a lot of tokens, and the
                                     # hidden Claude thinking counts as output; a limit costs nothing unless used

[radio]                              # optional; needs a TTS key (see docs/radio.md)
enabled = false
auto_after_digest = false
language = "en"
script_rules = "plain"               # prompt variant: "plain" | "msa-tunisia" (needs language "ar")
music = "music/nastelbom-breaking-news-news-629327.mp3"   # bundled path, or an absolute path to your own file
section_break_s = 2.0
target_minutes = 7
max_sections = 7                     # one TTS request per section; keep under the free daily cap
min_diacritics_ratio = 0.6           # msa-tunisia: at least this share of Arabic letters carry a diacritic
keep_wav_days = 7                    # section WAVs and voice.wav are deleted after this (episode.mp3 is kept)
cache_days = 14                      # cache/tts entries older than this are pruned

[tts]
provider = "gemini"                  # gemini | openai_compat
model = "gemini-3.8-flash-tts"
voice = "Aoede"
style = "news broadcast"
api_key_file = "~/.config/gemini/api-key"
daily_request_cap = 10               # counts failed requests too
# min_interval_s = 30                # wait between section requests; default 30 for gemini (free-tier per-minute
                                     # limits, check RPM in AI Studio), 0 for openai_compat; a set value wins
quota_reset = "America/Los_Angeles"  # Gemini resets at midnight Pacific

[tts.prices]                         # USD per 1M tokens; the app warns when `checked` is over 60 days old
checked = "2026-11-28"
input = 0.50                         # doubles to 1.00 on 2027-01-01
output = 9.00                        # doubles to 18.00 on 2027-01-01

# [tts.fallback]                     # optional: used only when [tts] fails a section (a 429 or a server error)
# provider = "openai_compat"         # required; the same keys as [tts]
# model = "google/gemini-3.8-flash-tts"   # required
# base_url = "https://openrouter.ai/api/v1"
# api_key_file = "~/.config/openrouter/api-key"
# voice = "Aoede"                    # default: the [tts] voice (and style), so the episode sounds the same
# daily_request_cap = 7              # its own local count; the only limit on paid requests in automatic runs
# [tts.fallback.prices]              # its own prices, like [tts.prices]
# checked = "2026-11-30"
# input = 0.50
# output = 9.00

[fetch]                              # spacing of feed requests to one host (start to start); Reddit has its own
min_interval_s = 0                   # seconds, for every host not listed below (0 to 60)

[fetch.host_min_interval_s]          # seconds per host name; a host listed here wins over min_interval_s
"news.google.com" = 2.5              # the default: Google News answers 429 to a burst of requests
# A 429, or a 503 with Retry-After, is retried once, after Retry-After (at most 60 s, else no retry) or 5 s.

# [source_finder]                    # optional: the provider of "Find sources" (section 10); these are the defaults
# method = "claude_cli"              # claude_cli | openai_compat (OpenRouter only) | anthropic_compat
# model = "sonnet"
# max_candidates = 10                # candidates asked from the model per search (1 to 20)
# min_recent_items = 3               # a feed needs this many items in the last 14 days (1 to 50)
# search_max_uses = 5                # web searches per model call (every method; claude_cli: extra turns)
# search_max_results = 5             # results per search (OpenRouter only)
# search_price_usd = 0.01            # USD per web search, for the estimate and the cost (Anthropic: 0.01; unset with OpenRouter: Exa, 0.007 + 0.001 per result above 10)
# base_url, structured, token_param, timeout_s, max_input_tokens, max_output_tokens, max_budget_usd,
# api_key_file, api_key_env and [source_finder.prices] work as in [text].

# [search]                           # optional: web search in a digest run (section 11); off by default
# backend = "exa"                    # off | exa (its own key, preferred) | openrouter | anthropic. A Gemini key
#                                    # alone has no backend: Google's grounding terms forbid this use
# model = "claude-haiku-5-5"         # openrouter and anthropic only (required there): the model that runs the
#                                    # provider's search tool, once per search; a small one is enough
# api_key_name / api_key_file / api_key_env   # the backend's key, as in [text]
# base_url = "https://api.exa.ai"    # default per backend (Exa, OpenRouter, Anthropic)
# max_searches = 10                  # the whole run (0 to 50)
# news_searches = 4                  # find news: at most one query per area, written by the search_plan step;
#                                    # default 4 with exa, 0 with openrouter and anthropic (no date filter: a
#                                    # live test found 1 hit inside the window in 100)
# fallback_searches = 3              # a top story behind a paywall or a Google News link: another outlet
# context_searches = 3               # the top stories the radio uses: other outlets on the same story
# results_per_search = 5             # 1 to 10
# price_usd = 0.007                  # USD per search; default: Exa 0.007, Anthropic 0.01, OpenRouter Exa 0.007
# country = "FR"                     # optional, ISO code to localize results (Exa, Anthropic; Anthropic refuses
#                                    # some codes, TN for example)
# blocked_domains = ["example.com"]  # never use results from these sites
# [search.prices]                    # token prices of the search model (anthropic; OpenRouter reports its cost)
# checked = "2026-12-08"
# input = 0.10
# output = 0.50
# The digest's [digest] extract_facts turns the pages read into key facts with the "extract" step; fallback and
# context searches need it. Not set, it is on when [search] has a backend and off when search is off.

# [reddit]                           # optional; without it, reddit sources are skipped (Settings and doctor say so)
# client_id = "your-app-client-id"   # from https://www.reddit.com/prefs/apps (see docs/reddit-setup.md)
# client_secret_file = "~/.config/reddit/client-secret"  # the default; mode 600
# client_secret_env = "REDDIT_CLIENT_SECRET"             # optional override
# user_agent_user = "your_reddit_name"                   # optional, for the User-Agent "(by /u/<name>)"
```

Rules: unknown keys are an error with the key name. A key value (not a path) found in config stops the app. Paths
expand `~`. Validation errors name the file and the key. Key files (`api_key_file`, `client_secret_file`) are never
opened while the config loads; only their mode is checked (a warning when group or others can read them).

TTS fallback (`[tts.fallback]`): an optional second TTS provider, used only when the main `[tts]` provider fails
(section 7, step 5). It takes every `[tts]` key (`provider`, `model`, `voice`, `style`, `base_url`, `api_key_file`,
`api_key_env`, `daily_request_cap`, `min_interval_s`, `quota_reset`) and its own `[tts.fallback.prices]`, checked
with the same rules (unknown keys are an error, key values are refused, a key file open to group or others gives a
warning). `provider` and `model` are required, because the main model name rarely works on another provider.
`voice` and `style` default to the `[tts]` values; the other keys have the same defaults as in `[tts]` (per
provider). The fallback must not use the same `provider` and `model` as `[tts]`: the local count is kept per
provider and model, so both would share one counter. Without the table the app works as before: a failure stops
the job. A `[tts.fallback]` whose key cannot be read stops every radio job before it starts, until the key is
fixed or the table is removed (the app fails early instead of finding out in the middle of an episode).

Feed pacing (`[fetch]`): requests to one host start at least `host_min_interval_s` (for that host) or
`min_interval_s` (any other host) seconds apart, each between 0 and 60. Host names are lower case, without scheme,
port or path. The built-in default is 2.5 s for `news.google.com` and 0 for every other host; listing a host
replaces only its own default. Why 2.5 s: in a live run (2026-11-30) three Google News feeds fetched at once got
two 429 answers; 2.5 s is far from a burst and adds about 12 s at most for the usual 3 to 6 Google News feeds,
while the other feeds are fetched in parallel. The sources of a host with an interval are fetched one after the
other; other hosts still run in parallel. A 429, or a 503 with `Retry-After`, is retried once: after
`Retry-After` (seconds or an HTTP date, counted from the response's `Date`) when it is at most 60 s (a longer one
is not retried and the source fails), and after 5 s for a 429 without a usable `Retry-After`. A retry also keeps
the host interval. Never more than one retry. When a paced host still asks to wait (a 429, or a 503 with
`Retry-After`, after the retry or with a `Retry-After` over 60 s), its other sources are not sent in this run and
each gets the error "`<host>` asked to wait, not sent". Reddit keeps its own spacing (architecture 3.4).

**Edited in Settings** (the AI providers tab, section 6). Only these keys; every other key is file-only and the form
never changes it:

| Table | Keys |
|---|---|
| `[text]` | `method`, `model`, `models`, `base_url`, `structured`, `token_param`, `reasoning`, `timeout_s`, `max_input_tokens`, `max_output_tokens`, `max_budget_usd`, `api_key_name`, `api_key_file`, `api_key_env` |
| `[text.prices]` | `checked`, `input`, `output` |
| `[text.tasks.<task>]` (`rank`, `radio_script`) | the `[text]` keys above except `models` (a task's own `models` and `prices` stay file-only) |
| `[tts]` | `provider`, `model`, `voice`, `style`, `base_url`, `api_key_name`, `api_key_file`, `api_key_env`, `daily_request_cap`, `min_interval_s`, `quota_reset` |
| `[tts.prices]` | `checked`, `input`, `output` |
| `[tts.fallback]` | the `[tts]` keys above |
| `[tts.fallback.prices]` | `checked`, `input`, `output` |
| `[source_finder]` | the `[text]` keys except `models` and `reasoning`, plus `max_candidates`, `min_recent_items`, `search_max_uses`, `search_max_results`, `search_price_usd` |
| `[source_finder.prices]` | `checked`, `input`, `output` |

The tab has one card per AI job, and each card is its own form with its own Save
(`POST /settings/providers/<job>`):

| Card (`<job>`) | Tables |
|---|---|
| Writing (`text`) | `[text]`, `[text.prices]`, `[text.tasks.<task>]` |
| Voice (`tts`) | `[tts]`, `[tts.prices]`, `[tts.fallback]` (the backup voice), `[tts.fallback.prices]` |
| Finding sources (`source_finder`) | `[source_finder]`, `[source_finder.prices]` |

A card's save changes only its own tables: fields of another card in the request are ignored, and the other
tables stay as written in the file. The page hash (below) is the hash of the whole file, so two cards saved one
after the other both work: the page after the first save carries the new hash.

Shown read-only: `[server]` (`port`, `local_port`, `remote_access`, `allowed_logins`, `hosts`, `bind`,
`secure_cookies`, `trusted_proxies`) and `data_dir`.
These decide where the app listens and where its data lives, so they change only by hand and need a restart.

Save rules:

- Only the local listener saves (127.0.0.1: `port` with `remote_access = "off"`, or `local_port` in tailscale
  mode). On the Tailscale listener the cards show only their saved settings (no form, no "Change"), under a
  banner "AI providers can only be changed on this computer" with an "Open on this computer" link to the same tab
  on the local listener, and `POST /settings/providers/<job>` answers 403: with `base_url` and the key source
  changed together, the "Test" button would send the key to any server. "Test" stays: it checks the saved config.
  (Coordinator for the owner, 2026-11-30, after the PR #3 review; banner: Settings redesign PR 4.)
- In login mode (`remote_access = "login"`, no local listener) only an admin saves, and only after entering the
  password in the last 10 minutes in this session (the login counts; later, the "Confirm password" page at
  `/account/confirm`). Until then the cards are read only under a banner "Confirm your password to change AI
  providers" with a "Confirm password" button, and a save answers 403 with "Confirm your password". A save that
  comes after the 10 minutes (the form was opened before) gets the same 403 with that card's form, the typed
  values (never a typed key) and a "Confirm password" button that opens in a new tab, so Save works again after
  it. While the window is open the tab says until when ("You can change AI providers until 14:52"). A user who
  is not an admin sees the cards read only under the banner "Only an admin can change AI providers" and gets
  403. Like the Server tab, that user sees no server path: a key file shows as "a key file", without its path. (S1, 2026-12-01; banners and window: Settings redesign PR 4.)
- The Writing model is required for an API provider ("Writing: Model: choose a model"); Claude Code and Codex CLI
  have a default alias. The model is always one of the Run page choices (`[text] models`): a save adds it first
  when the list misses it.
- An empty field removes the key, so the default (or, in a task table, the `[text]` value) applies. A task or
  prices table left with no keys is removed. A field that did not change leaves its line as it was.
- The new file is checked with the same rules as a config load (unknown keys, key values refused, every value
  check). On any error the page shows the errors and nothing is written. Errors never show the value.
- **Errors in one round, next to fields** (F26). Every check runs before the page comes back: the form's own checks
  (Provider choice, model, server URL, saved key), the key checks, a value that does not parse (a number, a date)
  and the config load rules on the rest of the file (a field that does not parse keeps its old line for that
  check). So every error shows at once, one per field (the first check that fails). An error names the field
  label and the fix, like "Timeout: enter a whole number of seconds, like 600" (the example is the field's
  default). It shows next to the field, which gets `aria-invalid="true"` and `aria-describedby` pointing to the
  error text, and in a short list at the top of the card ("Not saved. Fix these first:") where each item names
  the block ("Writing: Timeout: ...") and links to its field. A folded part with a wrong field (Advanced, a step,
  the prices) starts open. An error about no single field (a file changed on disk, the backup key confirm) shows
  in the list only. The backup voice fields show when one of them has an error, even with the switch shown off
  (a refused "backup off"). All of it is server side, so it works without JS. The setup page (provider and model
  steps, also in one round) and "Test these settings" use the same labelled texts.
- The file keeps its comments, key order and formatting (the app edits it with `tomlkit`).
- **Saved keys** (owner decision, 2026-12-01). Each block with a key (`[text]`, its task overrides, `[tts]`,
  `[tts.fallback]`, `[source_finder]`) has a write-only "API key" field. A typed key (one line of printable ASCII
  without spaces, at most 4096 characters) is saved encrypted as the entry named after the block, for the block's
  server, before the config is written; the block gets `api_key_name = "<block id>"` and its `api_key_file` is
  removed (a table uses one of the two). The page shows only "A key is saved for <server> (<date>)", a field to
  paste a new one, and "Remove the saved key". A refused form drops the typed key. A save that changes a block's
  server (scheme, host or port of its `base_url`; for a task without its own, the `[text]` one) without a new key
  removes the block's saved key and says so; another provider or server empties it in the form. The key is
  never in a page, a message, a log, an event or a run file. Storage, master key and rotation:
  architecture section 5.
- The page carries a hash of the file it showed. When the file changed on disk since (a hand edit), the save is
  refused with "config.toml changed on disk, reload the page".
- Before each write the current file is copied to `config.toml.bak-<UTC time>` (mode 600) next to it; only the
  last 5 backups are kept. The write is atomic: a temp file in the same folder, `fsync`, then rename. The file
  keeps mode 600. When `config.toml` is a symbolic link, its target is written.
- After the write the app loads the file again and uses it at once (the pages, the job runner, the scheduler and
  the providers of new jobs). A job that runs already keeps the config it started with. `[server]`, `data_dir`
  and `timezone` are read only at start: when the file's values differ from the running ones (a hand edit), the
  page says a restart is needed for them.
- New provider tables are added to the form as one more table in its field list, with the same rules.
  The TTS fallback was added this way: a "Backup voice" block in the Voice card with its own "Test" button (the free
  check of section 5, for the saved `[tts.fallback]`). The backup voice switch turned off removes the table.
  `[source_finder]` (W11) was added the same way, as the Finding sources card with its own "Test" button.

**Providers** (Settings redesign PR 5, replacing the presets of S1). The first field of the Writing, Voice,
Backup voice and Finding sources blocks is **Provider**, a select in plain words. It is not a config key: it sets
the block's `method` (TTS: `provider`) and `base_url`, and the page derives the shown provider from those keys
(`providers.provider_of`: a known server by scheme, host and port, else "Other ... server"). No new config key.

| Provider (Writing, Finding sources) | `method` | `base_url` | `structured`, `token_param` on a change | Key |
|---|---|---|---|---|
| Claude Code (your Claude subscription) | `claude_cli` | removed | | none (the CLI login) |
| Codex CLI (your ChatGPT subscription), Writing only | `codex_cli` | removed | | none |
| OpenRouter | `openai_compat` | `https://openrouter.ai/api/v1` | `json_schema`, `max_tokens` | yes |
| Google Gemini, Writing only | `openai_compat` | `https://generativelanguage.googleapis.com/v1beta/openai` | `json_schema`, `max_tokens` | yes |
| Anthropic API | `anthropic_compat` | `https://api.anthropic.com` | `json_schema`, removed | yes |
| 9router, Writing only | `openai_compat` | the Server URL field, `http://localhost:20128/v1` when empty | `none`, `max_tokens` | optional |
| Other OpenAI-compatible server, Writing only | `openai_compat` | the Server URL field (required) | `none`, `max_tokens` | optional |
| Other Anthropic-compatible server | `anthropic_compat` | the Server URL field (required) | `json_schema`, removed | yes |

| Provider (Voice, Backup voice) | `provider` | `base_url` |
|---|---|---|
| Google Gemini (free tier) | `gemini` | removed |
| OpenRouter | `openai_compat` | `https://openrouter.ai/api/v1` |
| Other OpenAI-compatible server | `openai_compat` | the Server URL field (required) |

Finding sources offers only providers whose web search tool the finder knows (section 10): Claude Code,
OpenRouter, Anthropic API and another Anthropic-compatible server.

- **Fields per provider.** Only the fields of the chosen provider are shown: Server URL only for 9router and the
  "Other" servers; the API key (and, under Advanced, the key file and key variable) not for Claude Code or Codex
  CLI; Budget per run only for Claude Code; structured answers only for API providers; the output limit field
  only for OpenAI-compatible servers. A save empties the fields that do not belong to the chosen provider, so a
  Claude Code budget never stays on OpenRouter.
- **Advanced.** Everything else of the block is folded under "Advanced" (Run page choices, timeout, token limits,
  structured answers, output limit field, key file and key variable; Voice: the free tier limits; Finding sources:
  the search limits). Its summary names what is inside and how many are set. Each Advanced field shows its config
  key as a small hint; main fields show none. An empty field says its default under it ("Default: 600"; in a step
  table, "Same as Writing: ..."), instead of a grey placeholder.
- **A provider change** (another provider than in the file): the model and the Run page choices that the form did
  not change are emptied, the save is refused until a model is chosen ("Writing: Model: choose a model of
  Anthropic API"), and so is a step (task override) that keeps its own model but follows the Writing provider
  ("Write the radio script (one step): Model: opus is a model of the old provider ...: choose another model for
  this step, or Same as above"). The recommended `structured` and `token_param` of the table above replace the
  file's values that the form did not change.
- **The key source** (`api_key_name`, `api_key_file`, `api_key_env`) stays when the method and the server (scheme,
  host and effective port) stay the same. On another server it is emptied unless the form changed it (a saved
  key is then deleted, see "Saved keys"), so a key never goes to another server unseen: `https://h` to `http://h`
  is another server (the key would travel in plain text). The block shows, before the save, that the saved key is
  removed and asks for the key of the new provider.
- **A typed Server URL** gets `https://` when it has no scheme and `/v1` when it has no path; it must be an http or
  https URL. When the old provider did not show the field (a fixed URL), the URL the form sends back is the old
  fixed one and counts as empty.
- **Task overrides** that set only one half of their server and key are refused when the Writing server changes:
  their own key source without a `base_url` (their key would go to the new server), or their own `base_url`
  without a key source (the new Writing key would go to their server). The error names the step and sits next
  to its Server URL; the user sets or empties the other half. A warning was not chosen, because a save after it would still send the key.
- **Without JS**, an "Apply" button next to the Provider select posts the card (`action=apply`): the card comes
  back with the fields of the chosen provider and **nothing written**. With JS (`static/app.js`) the fields switch
  at once and Apply is hidden. Both use the same save rules, which the server applies at Save in any case.
- 9router uses `structured = "none"` because it drops `response_format` for some providers (its OpenAI to Gemini
  translation) without an error; the app's prompt, checks and one retry keep the answer valid
  ([9router.md](9router.md)). `news-digest doctor` warns when a block that looks like 9router (port 20128, or a
  model list with `owned_by: "combo"` entries) uses another value.
- Like a save, Apply answers 403 on the Tailscale listener and in login mode without an admin's recent password.

**Test before save** (Settings redesign PR 6, finding F13). Each block with a Provider choice has a "Test these
settings" button inside its form (JS) that runs the block's free check (section 5: no model call, no quota) on the
values **in the form**, not on the file; the "Test" button of the card header still checks the saved config. It
posts the card's form to `POST /settings/providers/<job>/test` with `section` (the block) and answers
`{ok, message, checked_at}`. Nothing is written. The rules are the save rules (owner decision, 2026-12-02):

- Who may save may test: the local listener only (403 through Tailscale), in login mode an admin inside the
  10-minute password window (403 "Confirm your password" after it, 403 for a user). The page token and Origin are
  checked like every write.
- The form values go through the same steps as a save first (the Provider choice, the Server URL rules, the key
  fields and the config load rules); what a save would refuse is reported ("Not tested. Fix these first: ...")
  and nothing is called. A model is not needed (the check calls no model). Fields missing from the form keep the
  file's value (the setup page's form has only some fields).
- A key typed in the API key field is used once, in memory, for that one check: it is sent only in the request
  header to the form's server, never written, logged, put in an event or sent back (the answer is redacted as for
  the saved Test). A saved key is used only when the form's server is the one it was saved for; on another server
  the block has no key unless one is typed.
- Like the saved Test and a run, the request goes to the form's `base_url` with no address guard: local servers
  (9router, Ollama) are normal setups. A public-address guard for provider calls is planned for the hosted mode.

**Steps, backup voice and prices** (Settings redesign PR 7, findings F14 to F16 and F21).

- **Different model per step** (Writing card): one row per step, "Rank the stories" (`rank`) and "Write the radio
  script" (`radio_script`). Each row is the step's `model`
  (`[text.tasks.<task>] model`): "Same as above" (empty: the Writing model) or a model of the Writing list (with
  an "Other model id" field), or a text field when no list is there. The fold's summary says how many steps have
  their own model. Another provider or server for one step stays possible under "Advanced: use another provider
  for a step" (the other keys of the step's table); a step with its own method or server says so in its row
  ("Uses its own provider or server") and has its own "Refresh list".
- **Backup voice switch** (Voice card): "Use a backup voice when the main one fails". On, the Provider block of the
  backup voice shows (with JS at once; without JS after "Apply" next to the switch). Off and saved removes
  `[tts.fallback]` and `[tts.fallback.prices]`. When the backup voice has a saved key, turning it off is refused
  until "Turning it off also removes its saved key" is ticked; the saved key is then deleted. A form without the
  switch (an old page) keeps the Provider choice of the form.
- **Prices for cost estimates**: one fold per card with the prices of each block of the card (the Voice card holds
  the voice and the backup voice prices). Its summary says the newest "Checked on" ("Prices checked 28 Nov 2026")
  or "No prices: costs show as unknown". With JS, typing a price fills an empty "Checked on" with today.
- **Worst case of a run** (card header and the Writing prices fold, F21): in money when the model of each text step
  has prices (prices belong to the model of the table that sets them): "about $0.30 (4 calls, 432,000 tokens); up to $0.59 (8 calls) if the provider fails and the retries run";
  else tokens and "(set prices to see the cost)", with the same "up to 8 calls" bound. The form has prices for the Writing model only: when a step
  with its own model has no prices, the hint names its table instead, "(set [text.tasks.digest.prices] in the config
  file to see the cost)".

**Model lists** (W13, [research/model-lists.md](research/model-lists.md)). Every provider block of the form with a
model field (`[text]`, each `[text.tasks.<task>]`, `[tts]`, `[tts.fallback]`, `[source_finder]`) has a "Refresh
list" button. It asks the provider's free list for the **saved** config of that block (its method or provider,
`base_url` and key source, as the "Test" button does; a task without its own table uses `[text]`). In the main
block of a card the model is then a select ("Choose a model", the listed ids) with an "Other model id" field that
wins when filled; Claude Code offers its aliases without a call. Without a list, and for a provider that is not
saved yet, the model is a text field. A step row uses the Writing list, or its own list when the step has its own
provider. A model list never calls a
model, never searches and uses no quota.

| Method or provider | List call | Filter |
|---|---|---|
| `openai_compat` text on OpenRouter | `GET {base_url}/models` | none (OpenRouter lists text output models by default) |
| `openai_compat` TTS on OpenRouter | `GET {base_url}/models?output_modalities=speech` | none (the speech models, served by `/audio/speech`) |
| `openai_compat` on another server | `GET {base_url}/models` | none (no common filter: a TTS list can hold text models) |
| `anthropic_compat` | `GET {base_url}/v1/models?limit=1000`, then `after_id` while `has_more` (at most 10 pages) | none |
| `gemini` TTS | `GET {base_url}/models?pageSize=1000`, then `pageToken` (at most 10 pages) | models with both `generateContent` and `countTokens`; `models/` is dropped. Gemini has no output field, so text models stay in the list; the doctor line and the "Refresh list" result say "this list does not tell TTS models from text models" |
| `claude_cli` | none: the CLI has no list command | the aliases `fable`, `opus`, `sonnet`, `haiku`, which the CLI resolves itself |
| `codex_cli` | none | none |

- The key goes only in a header (`Authorization`, `x-api-key` or `x-goog-api-key`, as for the "Test"), never in
  the URL, the page, the answer or a log line; error messages are redacted. The key is read as for the "Test":
  a text block without a key source sends none (local servers), except to the Anthropic API, which needs one; a
  TTS block always needs its key.
- The request goes only to the saved `base_url` (the provider form, which alone changes it, saves only on the
  local listener), never follows a redirect, waits at most 30 s and reads at most 16 MB. The button works on both
  listeners, like "Test", because it uses only the saved config.
- Each list is kept in memory for 10 minutes per (kind, method, `base_url`, key file, key variable), so a second
  click or a save does not ask again. A failed call is not kept.
- After a list was fetched, a saved model of that block that is not in it shows a warning next to its field
  ("not in the list of openrouter.ai fetched at 14:02; lists can be incomplete, check the id"). `[text] models`
  entries are checked too. It is a warning, never an error: the save goes through.
- `claude_cli`: the choices are the aliases, with no warning (there is no list). Each call writes the model the
  CLI resolved (from its `init` event) into the job log, next to the model it was asked for; the block then shows
  "last run: `haiku` is `<id>`" from the newest job that called the CLI.
- `news-digest doctor` checks every configured model where a free list exists: `[text] model` and `models`, each
  task override, `[source_finder]`, and with radio on `[tts]` and `[tts.fallback]`. One list call per distinct
  provider. A model in the list is `ok`; one not in it is a `warn` that names it; a list that cannot be fetched is
  a `warn` with the reason. For `claude_cli` a model that is not an alias gets an `info` line (the CLI checks it
  at the first call).

## 4. Data model

### 4.1 Run folder

`<data_dir>/runs/<run_id>/`, `run_id` = `YYYY-MM-DD-HHMM` in `timezone` (as today).

| File | Written by | Content |
|---|---|---|
| `raw.json` | fetch | `"version": 2`, `generated_at`, `timezone`, `window_hours`, `since`, `sections`, `counts` (items kept per source), `source_types` (source name to `rss`, `hn`, `lobsters` or `reddit`, for every active source, also those with 0 items), `not_read` (subreddits not read at all because Reddit was skipped or stopped before them), `errors` (one per failed source, Reddit subreddits included), `warnings` (run level: Reddit set up without a secret, Reddit stopped; none when Reddit is simply not set up), and `items`: every item with ref, section, source, outlet, title, URL, time, description, score, comments, discussion URL, `also_in`, `via_google_news`, `subreddit` (empty fields left out). Web search items (section 11) come last, with refs `sN`, `source` "Web search", `outlet` the site and `via_search` true |
| `articles.json` | read step | `aN` refs (in the order of the top stories): source ref, final URL (after redirects), text (capped at 4,000 characters, empty unless `ok`), status (`ok`, `paywall`, `failed`, `feed_only` for Google News items that are not fetched). With the extract step (section 11): `facts` (key facts of the page, empty when the page is about another story) and `same_story`, and `more`: pages of other outlets found by web search, each with `use` (`fallback` or `context`), `url`, `outlet`, `title`, `text` and `facts` |
| `inputs/<task>.json` | pipeline | exact input sent to the model (for debugging, no secrets) |
| `outputs/<task>-<attempt>.txt` | pipeline | raw model output |
| `outputs/<task>-<attempt>.meta.json` | pipeline | `task`, `attempt`, `method`, `requested_model`, `answered_model` (the `model` field of the API answer, null when the method gives none), `input_tokens`, `output_tokens`, `cost_usd` of that attempt. A router (a 9router combo, OpenRouter) can answer with another model than the one asked for; the "model answered" job log line and the `done` event (`answered_models`) name it too |
| `digest.json` | pipeline | see 4.2 |
| `jobs/<job_id>.jsonl` | jobs | events of one job (digest or radio, retries included) |
| `radio/` | radio job | see 4.6 |

### 4.2 digest.json (version 3)

Written by the app only: the rank step answers a small JSON list (architecture 3.4), and the app builds the
digest from it in code.

```json
{
  "version": 3, "run_id": "2026-12-09-0800", "generated_at": "2026-12-09T08:01:12+01:00", "window_hours": 24,
  "method": {"kind": "openai_compat", "model": "<the rank model>"},
  "stats": {"items": 412, "feeds": 30, "reddit": 4, "feed_errors": 1,
            "stories": 300, "shown_before": 40, "shown_close": 5, "ranked": 22, "merged": 4,
            "articles_read": 6, "search_items": 3, "web_searches": 7, "pages_added": 4},
  "usage": {"input_tokens": 26000, "output_tokens": 2500, "cost_usd": 0.071},
  "usage_by_stage": {"search_plan": {"input_tokens": 1500, "output_tokens": 200, "cost_usd": 0.001},
                     "web_search": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.049, "web_searches": 7},
                     "rank": {"input_tokens": 16000, "output_tokens": 1500, "cost_usd": 0.017},
                     "extract": {"input_tokens": 8500, "output_tokens": 800, "cost_usd": 0.004}},
  "search": {"backend": "exa", "searches": 7, "by_use": {"news": 4, "fallback": 1, "context": 2},
             "cost_usd": 0.049, "input_tokens": 0, "output_tokens": 0,
             "queries": [{"use": "news", "query": "Tunisia central bank key rate", "results": 5}]},
  "warnings": ["TAP: feed failed (HTTPError 404)"],
  "sections": [
    {"id": "security", "items": [
      {"cluster": "c12", "ref": "41", "refs": ["41", "r3", "57"], "headline": "<written by the rank step>",
       "title": "<title of ref 41>", "sources": ["The Hacker News", "r/netsec", "BleepingComputer"],
       "slug": "<made from the title>", "note": "<one line from the rank step>", "score": 4}]}
  ],
  "top": ["c12", "c3"]
}
```

- Refs are strings: `"12"` feed item, `"rN"` Reddit post, `"sN"` web search item. Every ref exists in this run's `raw.json`; the page
  takes the link, source, time, points and comments from them.
- `sections` follows the order of `[digest] areas`; an area with no story is left out; each has at most
  `per_area` items, best first (score, then sources, then newest).
- `ref` is the item the title comes from; `refs` are all items of the story, with those of the clusters the rank
  step merged into it (`same_as`; the page shows the other sources as "Also: <source>" links). `headline` is
  written by the rank step in the configured language; `title` is the title of `ref` as fetched (the page shows
  it as the link's tooltip); `sources` are the source names of the story, one per outlet (the radio script gets
  them). `slug` (`^[a-z0-9-]{1,80}$`) is made from `title` in code (ASCII letters and digits; "story-<hash>" for
  a title without them, and a 6-character title hash added when the slug keeps under 12 characters or under
  half of the title's letters; unique in the run), so the history and the "developing" list find a story again.
- `top`: the cluster ids of the stories whose articles were read (`articles.json`), best first, at most
  `read_top`. The home page shows them as "Top stories" and the radio script tells them in full.
- No web addresses and no em dashes in the headline and the note, which must not be empty (headline cap 140,
  note cap 200). Web address patterns (owner decision, 2026-11-28, the stricter check), matched after NFKC
  normalization so full-width forms count: `http:`, `https:`, `://`, `www.`, `mailto:`, and a host with a path
  (`a.example/x`: a dot, a last label that starts with a letter, then `/`). Text like `Node.js`, `9.1`,
  `9.1/10`, `v4.2.1` or `TCP/IP` is allowed.
- `stats`: `items` = items in `raw.json`; `feeds` = sources that are not Reddit (RSS/Atom, Hacker News,
  Lobste.rs) and `reddit` = subreddits that were read, both counted over the run's sources (`counts` keys, with
  or without items) by their `source_types`; a subreddit in `not_read` is not counted, so a skipped Reddit gives
  0; `feed_errors` = entries in `errors`; `stories`: clusters of the run; `shown_before`: clusters left out
  because an earlier run showed one of their links, or an item with the same title words; `shown_close`:
  clusters sent to rank marked `shown` (a title near a source title or headline of an earlier story); `ranked`:
  stories the rank step kept, after merging; `merged`: clusters merged into another story by `same_as`;
  `articles_read` = articles with status `ok`; `search_items`: web search items added to `raw.json`;
  `web_searches`: searches of the run; `pages_added`: fallback and context pages kept by the extract step.
- `search` (only with a `[search]` backend, section 11): the backend, the searches (in total and per use), their
  cost and tokens, and each query with its use, the number of results kept after cleaning, and an error when it
  failed.
- `usage_by_stage`: the tokens and cost of each model stage (`search_plan`, `rank`, `extract`) and of the web
  searches (`web_search`, with `web_searches`). `usage` is the whole run, searches included. `news-digest compare-runs <run A> <run B>`
  reads it, and the `usage` and `model` that `radio/script.json` keeps of its `radio_script` call.
- A `digest.json` of another version (the flow before 0.2: version 1 or 2, also an imported archive) is listed in
  the archive with a page that says an older version of the app made it. It is not shown, not read on the radio
  and not used as history.

### 4.3 SQLite (`app.db`)

```sql
runs     (id TEXT PK, created_at, status TEXT,              -- running | ok | failed | cancelled
          method TEXT, model TEXT, window_hours INT, items INT, feed_errors INT,
          input_tokens INT, output_tokens INT, cost_usd REAL, error TEXT, has_radio INT,
          web_searches INT)                                  -- searches of the run (section 11); cost_usd has them
jobs     (id INTEGER PK, kind TEXT,                          -- digest | radio | source_finder
          run_id TEXT, status TEXT,                          -- queued | running | ok | failed | cancelled
          trigger TEXT,                                      -- manual | schedule | cli
          started_at, ended_at, error TEXT)
feedback (id INTEGER PK, run_id TEXT, item_key TEXT,         -- slug, or ref when no slug
          kind TEXT,                                         -- up | down | done
          area TEXT, headline TEXT, source TEXT, created_at, undone_at)
tts_usage(id INTEGER PK, provider TEXT, model TEXT, day TEXT, -- day in the provider's quota zone
          job_id INT, ok INT, input_tokens INT, output_tokens INT, cost_usd REAL, created_at,
          kind TEXT)                                         -- request (one attempt) | day_exhausted (per-day 429)
prefs    (key TEXT PK, value TEXT)                           -- JSON values, see 4.4
source_failures(source TEXT PK, streak INT,                 -- failed runs in a row (fetch not cancelled)
          last_error TEXT, last_run TEXT)                    -- a source read without an error has no row
source_proposals (id INTEGER PK, url TEXT UNIQUE,            -- the candidate URL, normalized
          feed_url TEXT,                                     -- the URL that answered (after redirects), added on accept
          title TEXT, site_name TEXT, area TEXT, section TEXT, language TEXT, reason TEXT,
          check_ok INT, check_detail TEXT,                   -- app check: 1 passed / 0 refused, and why
          items INT, recent_items INT,
          status TEXT,                                       -- proposed | accepted | rejected | failed (check refused it)
          job_id INT, created_at, decided_at)
schema_version (version INT)
```

WAL mode. Migrations are numbered SQL files run on start.

### 4.4 Preferences (edited in the app)

`window`, `schedule_enabled`, `schedule_time` (`HH:MM`), `radio_auto` (bool), `music` (one of the bundled tracks or
the config path), edited in Settings > General; `muted_sources` and `muted_topics` (lists), edited in Settings >
Feedback (and the "Mute" button of a digest item; `muted_sources` also by the Mute and Unmute buttons of Settings >
Sources). Defaults come from config; a value in prefs wins over config.
`schedule_enabled` and `schedule_time` have no config keys: their built-in defaults are off and `08:00`. The daily
run time is checked only when the daily run is on; with it off, a missing or bad time keeps the saved one.

There is no model preference (owner decision, 2026-12-01, Settings redesign Q1): a run uses `[text] model`, edited with the
providers, unless the Run page picks another of `[text] models` for that run (the scheduler and `news-digest run`
without `--model` use `[text] model`). Migration `0004_drop_model_pref.sql` removes a saved `model`; an older value
left anywhere is ignored. Before, the saved model silently won over a new `[text] model`.

### 4.5 Profile and sources

`<data_dir>/profile.md`: free Markdown, same idea as today's `profile.md` (who, what I use, decision areas, how to
judge). The profile should name every area of `[digest] areas`, by its id in backticks (for example `` `money` ``)
or by its title; `doctor` warns about each area it names in neither way, and the Settings profile card shows the
same warning (one shared check, `news_digest/profile.py`).
`<data_dir>/sources.json`: today's format, but Reddit becomes normal entries, `"type": "reddit"` with `"subreddit"`
and `"limit"` (today it is a separate `"reddit": {section: [subs]}` map; `import` converts it). Both are edited in
the app (textarea with validation) or by hand.

### 4.6 Radio files

`runs/<run_id>/radio/`:

- `script.json`: `{"language": "ar", "sections": [{"id": "intro", "lines": [{"speaker": "A", "text": "..."}]}]}`
- `sections/<n>-<id>.wav`: one TTS output per section (24 kHz mono 16-bit). Linked from the cache.
- `voice.wav`: sections joined with `section_break_s` of silence.
- Retention: section WAVs and `voice.wav` are deleted `keep_wav_days` after a good mix; `episode.mp3`,
  `episode.json` and `script.json` are kept. `cache/tts` is pruned after `cache_days`. About 40 MB per day
  otherwise.
- `episode.mp3`: final mix, ID3 comment with the music credit.
- `episode.json`: `{run_id, language, duration_s, sections: [{id, title, start_s, duration_s, dropped, provider,
  model}], tts: {provider, model, voice, style, fallback, requests, cost_usd}, music: {file, title, author, source_url, license}, dropped:
  [{index, id, ratio}], warnings, wave, created_at}`. `start_s` is in the episode: the first section starts at 0
  (the music intro), the others where their voice starts. `tts.requests` and `tts.cost_usd` count every attempt
  of every radio job on the run (failed ones and retries too), on both providers. `tts.provider` and `tts.model`
  are the main `[tts]` provider; `tts.fallback` is `{provider, model, voice, style}` of `[tts.fallback]`, or
  null. Each section's `provider` and `model` name the provider that made its audio (the main one or the
  fallback; for a cached section, the one that made the cache entry). `wave` is 72 levels (1 to 10) for the player.
  The MP3 also has one ID3 chapter per section.

## 5. Backend API

All pages are GET. Every request must have an allowed `Host` (architecture section 7). All writes are POST with the
page token (`X-ND-Token` header, or `token` field of an `application/x-www-form-urlencoded` form) and an `Origin` that is present and equal to the request's allowed `Host`. The same Origin and token rules apply to every method other than GET and HEAD. JSON responses use `{"error": "..."}` with a 4xx code on failure.

| Method and path | Purpose |
|---|---|
| `GET /` | latest digest (or a first-run page with next steps) |
| `GET /archive` | archive: list of runs with status, method, cost, radio badge (the old `/runs` answers 308 to it, query kept) |
| `GET /r/{run_id}` | one digest |
| `GET /r/{run_id}/feed-errors` | the feed errors of one run (from its `raw.json`), also for a run that failed before its digest; 404 for an unknown run |
| `GET /r/{run_id}/radio` | radio player page (also "Make radio", "Try again", "Rewrite script" and "Regenerate section", each with its estimate) |
| `GET /radio` | list of episodes; `?run=<id>` opens that run's player (the run page's "Make radio") |
| `GET /media/{run_id}/episode.mp3` | episode audio (HTTP Range supported) |
| `GET /story/{slug}` | timeline of a developing story across runs |
| `GET /stories` | list of developing stories (slugs seen in more than one run), the "Stories" sidebar link |
| `GET /search?q=` | search headlines and summaries |
| `GET /settings`, `GET /settings/{tab}` | settings, one page per tab (section 6): `/settings` (General), `profile`, `sources`, `feedback`, `providers`, `server`; any other tab is 404 |
| `POST /settings/prefs`, `POST /settings/mutes`, `POST /settings/profile`, `POST /settings/sources`, `POST /settings/sources/mute`, `POST /settings/sources/unmute` | the settings forms (mute and unmute: field `source`, section 6, Sources); a saved form redirects (303) to its tab with `?saved=`, a refused one shows its tab again with status 400 |
| `POST /settings/providers/{job}` | the form of one AI providers card, `job` = `text`, `tts` or `source_finder` (section 3, "Edited in Settings"): saves only that job's tables; a form with the page token, like the other settings forms; 400 with the errors and nothing written when a check fails; 403 on the Tailscale listener (local listener only) and in login mode without an admin's recent password; 404 for another `job`. The old single-form `POST /settings/providers` is removed (405). |
| `POST /settings/providers/{job}/test` | "Test these settings" of a block (`section`, JS): the free check of the values in the form (section 3, "Test before save"); `{ok, message, checked_at}`, nothing written; the save rules (403 when the request may not save) |
| `POST /settings/providers/{job}` with `action=apply` | the "Apply" button next to a Provider select (no JS, section 3, "Providers"): the card comes back with the fields of the chosen provider, nothing written. The old `POST /settings/providers/preset` is removed. |
| `GET /run` | run page: start, current job, last jobs; `?job=<id>` shows that job (the old `/jobs` answers 308 to it, query kept) |
| `POST /api/jobs` | body `{kind: "digest", window?, model?}`, `{kind: "radio", run_id, rewrite_script?, section?}` (`section`: Regenerate section) or `{kind: "source_finder", confirm: true}` (400 without `confirm`); 409 if a job is running |
| `GET /api/jobs/{id}` | job state |
| `GET /api/jobs/{id}/events` | SSE stream of `runs/<run_id>/jobs/<job_id>.jsonl` |
| `POST /api/jobs/{id}/cancel` | cancel |
| `GET /api/radio/estimate?run_id=&rewrite_script=&section=` | requests, audio minutes, cost, quota left (local estimate, no network call); with `[tts.fallback]` also the fallback's provider, model, quota left and worst-case cost |
| `POST /api/feedback` | `{run_id, item_key, kind}` toggle; answers `{state: [active kinds]}`; 404 for an item without feedback buttons |
| `POST /api/feedback/{id}/undo` | undo one feedback event (Settings lists recent feedback with Undo, as today); 404 when it is not active |
| `POST /api/prefs/mute` | `{kind: "source" or "topic", value}` (one line, 1 to 120 characters); the "Mute" button on digest items mutes the source, as today; topics are muted in the settings form |
| `GET /settings/sources/find` | the "Find sources" confirm page: what is sent, the worst case cost, and the start button |
| `GET /api/sources/estimate` | the worst case of one source finder job (calls, tokens, cost or why it is unknown); local, no network call |
| `GET /api/search/estimate` | the worst case of the web searches of one digest run (section 11): searches, price per search, cost or null, notes; local |
| `POST /settings/sources/proposals/{id}/accept` | form with `section`: add the proposal's feed to `sources.json` (checked by `parse_sources`, atomic write) and mark it accepted; 400 when `sources.json` does not pass the checks or already has the feed, 404 when it is not a pending proposal |
| `POST /settings/sources/proposals/{id}/reject` | mark a pending proposal rejected (it is never proposed again); 404 when it is not pending |
| `POST /api/providers/models` | `{section: "text", "text.tasks.<task>", "tts", "tts.fallback" or "source_finder"}`: the free model list of that block's saved provider (section 3, "Model lists"); answers `{ok, models, source, listed, unknown, note, resolved, fetched_at}` (`unknown`: the block's saved models that the list does not name; `note`: a limit of the list, for Gemini TTS that it does not tell TTS models from text models) or `{ok: false, message}`; 400 for another section |
| `POST /api/providers/test` | `{kind: "text", "tts", "tts_fallback" or "source_finder"}`; checks login or key without using quota (architecture 3.5); answers `{ok, message, checked_at}` |
| `GET /about` | version, licenses, music credits |
| `GET /static/*` | CSS, JS |

## 6. Frontend pages

Server-rendered with Jinja2. One CSS file based on today's `template.html` and `app.css`. Mobile first, single
column. `lang` and `dir` set per page; Arabic radio text uses `dir="rtl"`; CSS uses logical properties.

- **Setup** (`/setup`, A2): what the app does and what is missing (profile, sources, text provider), then five
  steps: 1. copy the generic or the Tunisia example (files that exist are kept), 2. the text provider: the
  Provider block of Settings > AI providers (the same template macro, field names and save rules), with only the
  provider, its server URL when it needs one, the write-only API key, and a key file or key variable under
  "Advanced", 3. "Test and list models" and the model from the fetched list (a new provider removes the old model, so this
  step is needed before "Run now") (a typed id
  only when the list cannot be fetched), 4. the profile in a text box (the example text until a profile exists),
  5. "Run now" (a link to the run page) once everything is set up. Home opens it while there is no digest and
  something is missing (the rule is in architecture section 3.2). It uses the forms, token and write rules of
  Settings, works without JS and on a phone.
- **Home**: heading for the day, quick action tiles, the radio player card for the latest episode, a compact
  "Top stories" list (the `top` stories of the latest digest: headline, area and note; each row links to the
  story in the digest), and the recent runs with an "All runs" link. No full story cards on Home. "Run now"
  shows once, as a tile that opens the run page.
  Tiles: "Listen" when the latest run has an episode; without one, "Make radio" (radio on) opens the run's radio
  page, which shows the estimate and asks to confirm, so a tile never starts a job. Then "Run now", and on a
  phone (960 px and less, where the sidebar is a drawer) also Archive, Stories and Settings; with the sidebar
  visible those three are left out, because they repeat it.
  Radio card without an episode: a "Make radio episode" button to the same radio page (radio on), else a short
  note why there is none. With `[radio] enabled = false` Home has no button that makes radio; an episode made
  before still has its "Listen" tile and player.
- **Digest**: eyebrow, heading, stats, a "Listen" or "Make radio episode" button, one section per area (each
  item: the headline linked to the source, with the source title as the tooltip, the note, the source, "Also:
  <source>" links for the other sources of the story, points and comments, time, a "Story" link, and icon-only
  feedback buttons: up, down, done, and a Mute button for its source, which posts to `/api/prefs/mute` and
  then shows pressed), warnings, footer.
  **Feed text only** badge: shown when none of the item's refs has article text (`articles.json` status `ok`)
  and the read step tried at least one of them (status `paywall`, `failed` or `feed_only`) or could not try it
  (a Google News item). Items the read step never tried get no badge.
  A run made by an older version of the app (4.2) shows only a short page that says so.
- **Login mode** (`remote_access = "login"`): `/login` (email and password; one error text for every failure,
  so it never says whether an email exists; 5 failures in 15 minutes per IP or per email, then 429 for a while),
  `POST /logout`, and `/account` (change password, which signs out the other sessions; list of sessions; "Sign
  out other sessions"; for an admin, a link to `/account/confirm`). The sidebar shows "Account" and "Sign out".
  The login page does not use the normal layout: it shows nothing of the digests. Accounts are made with
  `news-digest user add --email you@example.com --admin` (there is no sign-up page). `GET /healthz` answers `ok`
  in every mode, without a login.
- **Archive**: runs by date, failed runs shown with their error.
- **Feed errors** (`/r/{run_id}/feed-errors`): every failed source of the run with its error text (escaped), from
  `raw.json` `errors`. The source is the run source (`counts` key) whose name starts the error, the longest one
  when several do; an error that matches none is listed as "Unknown source". A paced host that kept asking to wait
  ("<source>: news.google.com asked to wait, not sent") is a failure too. The "N feed errors" count of a run row
  (Home "Recent runs", Archive) and the "N feeds (M errors)" stat of the digest page link to this page. A run
  without a readable `raw.json` says its errors are not known. (W3, 2026-11-30: one page per run rather than an
  anchor in the digest, because a run that failed before its digest has no digest page but has feed errors.)
- **Story**: all runs of one story in order. A story can change its slug from one run to the next; the page
  follows `previous`, so every slug linked to it counts as the same story. The Stories page groups them the same way.
- **Search**: results with run date and area.
- **Run page**: "Run now" (window, and the model: `[text] model` selected, the other `[text] models` for this run only), "Make radio" (for a run), current job with stage list and live log, cancel,
  the last 20 jobs.
- **Radio player**: native `<audio>`, chapter buttons from `episode.json`, the script text (RTL for Arabic), the
  music credit, cost and voice info. When the fallback made some sections, the footer names it and the sections it
  made ("Fallback: openai_compat · google/gemini-3.8-flash-tts, sections 3 to 7"), and each of those chapter chips
  says so in its title. The job estimates show the main provider, and the fallback with its worst-case cost.
- **Settings**: six sub-pages with a tab bar under the page title (it wraps to two lines on a phone), one URL
  each: General (`/settings`), Profile, Sources (with the source finder and its proposals), Feedback, AI providers
  (one card per AI job) and Server (read only).
  The saved notice shows under the tab bar of the tab that was saved. Old links to a section of the one-page
  settings (`/settings#providers-h`, `#profile-h`, `#sources-h`, `#proposals`, `#feedback-h`) are sent to their
  tab by `app.js`. (owner decision, 2026-12-01, Settings redesign PR 2.)
  - **General**: the preferences form in two groups. Digest: the window and the daily run (a switch and a time; with
    JS the time shows only while the switch is on, without JS it stays visible and is not required). Radio: make the
    episode after each digest and the music; when `[radio] enabled` is false the group is replaced by one line
    that says how to turn radio on, and the form sends the saved radio choices back as hidden fields so a save keeps
    them. Appearance (its own card, no form): the theme, which changes at once and is kept by this browser only.
  - **Sources**: a list of the sources in `sources.json`, grouped by section in file order (a section with no
    source is not shown). Each row has the source name, its type (RSS, Hacker News, Lobsters, Reddit), its status
    and a Mute or Unmute button. The status is, in this order: "Muted" (the name is in `muted_sources`, without
    case, as a run matches it; the row is struck through); failed, from the `source_failures` row (4.3) of any
    streak ("Failed in the last N runs in a row" and the last error, linked to that run's feed errors page; a
    streak of 3 or more, `FAILING_RUNS` in `store/source_failures.py`, is shown stronger); else the outcome in
    the newest run folder with a readable `raw.json` (with or without a digest): "OK in the last run, N items"
    (`counts`, the items kept after the window and duplicates), "Failed in the last run" with its error, or "Not
    read in the last run" (`not_read`, a subreddit while Reddit is not set up); else "Not in the last run" (a new
    source), or "No run yet" when no run folder has a readable `raw.json`. A failure row wins over the newest `raw.json`, because a newer run without a failure
    row for the source can only be a cancelled fetch, which says nothing about it. The page makes no network call.
    Above the list: the form errors of a refused mute, one quiet note when `sources.json` has subreddits and
    config has no `[reddit]` table ("N subreddits skipped: Reddit is not set up", with a link to the GitHub page
    of `docs/reddit-setup.md`; the app has no docs route), and one line with the number of sources that failed in
    the last 3 or more runs in a row (only sources still in `sources.json` and not muted; one or two failures are
    often a short outage). A source read again without an error loses its failure row and starts from 0; a
    cancelled fetch, a muted source and a subreddit not read change nothing.
    Mute (`POST /settings/sources/mute`, field `source`) takes only a name of `sources.json` (so a typo cannot
    mute nothing; outlets are muted from a digest item) and adds it to `muted_sources`, like the digest's Mute
    button. Unmute (`POST /settings/sources/unmute`) removes every entry equal to the name without case. Both are
    plain forms with the page token (no JS needed) and redirect to the tab with a saved notice; anyone who may
    use Settings may use them, as the muted list of Feedback (login mode: users too, the page shows no server
    paths). Below the list: "Find new sources" with a "Find sources" button (it opens the confirm page, section
    10) and the pending proposals, each with its feed title, URL (as text, not a link), area, language, recent
    items, the model's reason, a section select and Accept and Reject buttons. Last, "Edit sources.json
    (advanced)": the JSON editor (`POST /settings/sources`, unchanged) folded in a `<details>`. It opens by itself
    when there is something to fix: no `sources.json`, a file that does not pass the checks, or a refused save.
    A small "Add a feed" form is planned for later. (owner decision, 2026-12-02, Settings redesign PR 9.)
  - **Feedback**: the muted sources and topics form (`POST /settings/mutes`, one per line) and recent feedback
    with Undo per event.
  - **Server** (read only): where the app listens ("Listens on": `bind:port`, "all addresses" for `0.0.0.0`; in
    tailscale mode it says the port is reached through `tailscale serve`, not opened directly), remote access in
    words (Tailscale with the local address that edits providers and the allowed logins; login mode with how to
    manage users, `news-digest user`, and a link to Account), extra hosts, data folder, config file, the master
    key source (in login mode these three paths are shown to admins only; other users see "Ask an admin for the
    server details"; owner decision, 2026-12-01), the restart notice when
    the file's `[server]`, `data_dir` or `timezone` differ from the running ones, and a pointer to
    `news-digest doctor`. These change only by hand, then a restart.
  - **AI providers**: one card per job, Writing (`[text]`, its task overrides and prices), Voice (`[tts]`, the
    backup voice `[tts.fallback]` and their prices) and Finding sources (`[source_finder]`). Each card header
    says in plain words what the job does and its saved settings (the provider by name, such as "OpenRouter" or
    "Claude Code", the model, the key source); "Change" (a `<details>`, no JS needed) opens the card's own form
    and Save (section 3), and a refused save comes back with that card open. The form starts with "Provider"
    (with "Apply" when JS is off), then the model (a select from the provider's list with "Other model id"),
    the fields that provider needs, and "Advanced" (section 3, "Providers"). When the page may not save
    providers, a banner at the top says why with the one action that unlocks it, and the cards have no form.
  - The other content: the profile editor, a "Test" button
  per provider (it checks the saved config, free: no model call, no quota), TTS quota left today (local count,
  one line per provider when a fallback is set), and for API
  text methods the worst case of one run (in money with prices). Key fields take a key (write only, saved encrypted), a file path or an
  environment variable name; a key file that does not exist, or that group or others can read, shows a warning next to its field.
  The Writing card shows the `[text] model`; the restart notice also shows on AI providers, with a link to Server. Through Tailscale the
  AI providers cards are read only too, and in login mode they need an admin who confirmed the password (section 3). A value in the file that looks like a key is never shown in a
  field, even when the file fails the checks. The Finding sources card edits
  `[source_finder]` and has its own "Test" button. Every block with a model field has a "Refresh list" button (section 3,
  "Model lists").
- **About**: version, MIT license, music credits with links, a note on third-party content.

JS (vanilla, one file): feedback toggles, SSE log, cancel, chapter seek. Pages work without JS for reading.

**Add to home screen** (W10): every page links a web app manifest (`/manifest.webmanifest`, served by its own
route as `application/manifest+json`): name "News Digest", short name "Digest", `start_url` and `scope` "/",
`display` "standalone", theme and background color `#0e0e0f` (the dark `--bg`, from `app.css`). A manifest holds
one color while the app follows the system theme, so this is a trade-off (owner decision, 2026-12-02, after the
E2E finding): dark-mode users no longer get a white splash screen before the dark page, and light-mode users now
get a dark splash screen before the white page. The layout also has two
`theme-color` meta tags with media queries (white in light mode, `#0e0e0f`, the dark `--bg`, in dark mode), an
SVG favicon with a 32 px PNG fallback, and a 180 px `apple-touch-icon` for iOS. A manual light or dark choice
(Settings or the moon button) wins over the system, so `app.js` then sets both `theme-color` tags to the chosen
background, and puts back each tag's own color for "system". The manifest colors are fixed (a manifest has no media query). The manifest icons are 192 and
512 px PNGs (purpose `any`) and a full-bleed 512 px PNG (purpose `maskable`). The icon is original (not from
Lucide): a near-black tile with three "For you" rows, each a status dot (act, watch, know colors) and a white
line. The SVG sources are in `static/icons/` and `scripts/make_icons.sh` makes the PNGs (ImageMagick); the PNGs
are committed. No service worker and no offline cache (owner decision, 2026-11-30). The manifest link has no
`crossorigin` attribute: the browser then fetches the manifest without credentials (no cookies), and that is
fine because the app uses no cookies. The Tailscale login comes from the headers that `tailscale serve` adds
for the device, so the manifest and icon requests pass the login check like every page.

### 6.1 Visual design

The owner's direction (2026-11-28): the look should be similar to the ElevenLabs web app (a screenshot was shared). We
copy the style, not the brand: our own name, icons and content, no ElevenLabs logo, wording or assets.

**Approved design reference** (owner decision, 2026-11-28): the static mockup in `docs/mockups/` (`index.html`,
`digest.html`, `settings.html`, `mockup.css`, `mockup.js`) is the approved design. T3.1 follows it and reuses the
`mockup.css` tokens (CSS custom properties for colors, spacing and radii, light and dark) and component classes in
`static/app.css`. Where this section and the mockup differ, the mockup wins.

- **Layout**: a fixed left sidebar (about 240 px) with the app name at the top, main links with an icon each
  (Home, Archive, Stories, Radio, Run, Settings), an "Areas" group below them (one link per configured area, like
  the "Pinned" group), and About at the bottom. A thin top bar over the content holds the page title on the left
  and a rounded search field in the middle ("Search digests..."). On a phone the sidebar becomes a drawer opened
  from a button in the top bar.
- **Home**: a centered heading for the day (for example "Saturday, 28 November"), a row
  of round-cornered icon tiles for quick actions (Listen or Make radio, Run now, and on a phone Archive, Stories,
  Settings; section 6), the radio player
  card, a compact "Top stories" list (one row per story, not full cards; owner decision, 2026-11-28), and the
  recent runs.
- **Feedback buttons** (owner decision, 2026-11-28): icon-only up, down and done buttons on every area section
  item (the mockup also has a pill group for the "For you" cards of the flow before 0.2). A pressed button is a filled pill (black in light mode); a story marked done fades. A separate icon button mutes the source.
- **Developing stories** (owner decision, 2026-11-28): an item's "Story" link opens the story page, which lists
  the runs that showed a story with the same slug.
- **Style**: white background, near-black text, grey secondary text, light grey 1 px borders, cards with 12 to
  16 px radius and no heavy shadows, plenty of white space. Primary buttons are black pills with white text;
  secondary buttons are white pills with a grey border. Active sidebar link: light grey rounded background.
  One sans-serif font stack (system UI, with an Arabic-capable fallback such as Noto Sans Arabic for RTL text).
  Strong colors are kept for state (warnings, errors) and stay soft.
- **Dark mode**: same layout with a near-black background, following the system setting.
- **Icons**: a small set of inline SVG icons from Lucide (ISC license), vendored as an SVG sprite in
  `templates/_icons.html` (a Jinja partial included in every page), with the license in
  `THIRD_PARTY.md`.
- **Radio player**: a wide card with a large round play button, a waveform-like progress bar, and chapter chips
  under it.
- **Summary card** (Settings redesign, AI providers): a card whose header shows the saved state in words (title,
  one line on what it does, the values as text) with its "Test" button; "Change" (a `<details>`) opens the
  card's own form and Save below the header. A read-only page shows the headers only, under a **banner**: a
  soft warning box with the reason in two lines (bold first line) and one button for the action that unlocks it
  (`.banner`; `.banner.info` is the grey variant for a note).
- No build step: plain CSS with custom properties for colors and spacing.

## 7. Radio pipeline (detail)

1. **Section plan** (app): `intro` (greeting, date), one section per area with stories, `outro`. Each entry has
   the digest text it may use: a `story` line for each `top` story (headline, note, source names and the article
   text read by the run, at most 2,500 characters) and an `item` line for the other stories of the area. The
   script says an action in one short sentence inside the story (no separate act section, owner decision,
   2026-12-01). If there are more than `max_sections` (default 7), the app merges the smallest neighbouring area
   sections until the count fits. A merged section has the id `<id>+<id>`.
2. **Script** (`radio_script` task): input = section plan + digest text (no refs, no URLs) + the reader profile
   (in `<reader_profile>`, so the script knows who the listener is) + rules. Rules for `msa-tunisia` (from the
   approved prototype): Modern Standard Arabic, full diacritics, Tunisian month names (ماي، أفريل), numbers
   written as words, facts only from the digest, attribute claims to sources. `plain` rules: same without the
   Arabic-specific parts. Both share the main prompt (owner decision, 2026-12-01): a calm news broadcast style; a neutral
   greeting (no morning or evening); an intro that previews the main stories without judging urgency (the only
   section that may use the other sections' lines); every story told completely (what happened, why it matters
   to the listener, the action in one sentence if any); the length follows `target_minutes`: the app shares the
   words of the target between the lines (`length_budget`: about 25 words per item, down to 15 when the room
   is short, the rest per top story, 60 to 220 words each) and the prompt gives these numbers and their sum, so the top stories are told in depth from their
   article text and items are not packed in lists; never padded (a digest with little news gives a shorter
   script; no code check on length) (owner decision, 2026-12-08); no numbers the listener does not need (exact
   versions, ids, counts), only prices, fees, rates, dates and deadlines; the original source named (not "discussed
   on Hacker News", no view counts; a forum only when it is the only source, as one user's report); short, varied
   transitions.
3. **Checks**: section ids and order match the plan; no digits (`0-9`, `٠-٩`); for Arabic, at least 60% of Arabic
   letters carry a diacritic (threshold `[radio] min_diacritics_ratio`, tuned in M6; checked per section with
   the `msa-tunisia` rules); each section fits the provider limit (Gemini: 8,192 input tokens via countTokens;
   OpenAI-compatible: characters). The size check uses the TTS layer's `validate()` and runs only when the other
   checks pass. One retry with the error list, like the digest.
4. **Estimate and quota**: requests = number of sections not in the cache. Refuse to start if the daily cap would be
   passed. Show requests, minutes, cost and quota left ("local count"), and ask the user to confirm in the UI
   (scheduled runs skip the confirm but still respect the cap). With `[tts.fallback]`, each provider has its own
   cap, so on automatic runs (no confirm) the fallback's `daily_request_cap` is the only limit on paid fallback
   requests: set it to the number of sections (about 7).
   Minutes before the script exists: the larger of a guess from the digest text of the section plan (1.6 script
   characters per plan character, plus the closing, measured on the Arabic episodes of 2026-11-30 to
   2026-12-02) and the length the prompt asks for (`length_budget`, at most `target_minutes`). Once the script
   exists, the minutes come from its text.
   The worst-case request count is still one per plan section.
   With `[tts.fallback]`: the estimate names the main provider and the fallback. The fallback line shows its quota
   left and its worst-case cost: the cost if every section that needs a request had to use it (its own
   `[tts.fallback.prices]`, or "cost not known"). The job fits when the requests fit in the two local counts
   together (main left + fallback left). The radio page, the confirm step of `news-digest radio` and
   `GET /api/radio/estimate` show the same numbers.
5. **TTS** per section, in order. Each attempt is written to `tts_usage` before the request is sent. Stop at the
   first failure (no retry). Requests are spaced by `min_interval_s`. A 429 whose error details name a per-day quota sets that day's count to
   the cap; a per-minute 429 stops the job with "try again in a minute" and leaves the count as it is. The error and the job's error event name the limits Google reports (quotaId, metric and limit from
   the `google.rpc.QuotaFailure` details, before the provider's free text, which is cut). A new radio job on the same run reuses
   `script.json`, and finished sections stay cached, so "Try again" only redoes the missing ones. Only "Rewrite
   script" (`rewrite_script: true`) runs the script task again, and its estimate warns that all sections will be
   synthesized again.
   **Fallback** (only with `[tts.fallback]`): when the main provider fails a section with a 429 (`QuotaExceeded`,
   any scope: day, minute, credits or unknown) or a server error, timeout or broken connection (`ProviderError`),
   that section and every later section of this job go to the fallback. The failed section is sent once to the
   fallback; it is never sent again to the main provider (no retry on the same provider). Before the first
   fallback request, the remaining sections are built and checked with the fallback (`validate()`, free) and must
   fit in its local count. The same rule applies to the free check of step 3 (Gemini countTokens): a 429 or a
   server error there moves that section and the later ones to the fallback before anything is sent. The main
   local count also plans the job: when it has room for only the first N sections, sections N+1 and later use the
   fallback from the start (like a 429 at that section, but known before anything is sent).
   No switch on `RequestRejected` (a 4xx other than 429: the request itself is wrong, too long or blocked, and the
   same text would most likely fail on the fallback too, at a cost), on `ConfigError` (a refused key or model:
   the user must fix the config) or on `BadAudio` (the provider answered and the attempt counted; the next job
   tries the main provider again). `Cancelled` stops the job. When the fallback fails too, the job fails like
   today: the sections done stay in the cache, and both attempts are counted, each on its own provider's counter.
   The local count is kept per provider and model (two counters, each with its own `daily_request_cap` and
   `quota_reset`), because the two quotas belong to different services: a per-day 429 from Gemini says nothing
   about OpenRouter credits.
   "Try again" and "Regenerate section" start with the main provider again. A section in the cache from either
   provider is reused (its provider is recorded), so "Try again" never pays twice for the same text.
   **Dropped text check**: the API can return `finishReason: STOP` while the audio skips part of the text (seen with
   `gemini-3.8-flash-lite-tts` in M0.5), so the app does not trust it. For each section it computes seconds of
   speech (first to last speech frame) per character of text. A section whose value is far below the median of the
   episode's sections is flagged. The threshold is a code constant, `DROPPED_TEXT_RATIO = 0.80` in `tts/check.py`,
   tuned in M6 on the M0.5 numbers: the skipped section was at 0.68 of the median, every complete section at 0.95 or
   more. A flagged section: the job still finishes, the warning goes into
   `episode.json` and the player page, and the player offers "Regenerate section" for that section. It costs one
   request, shows the quota first like any radio job, skips the cache for that section, and then joins and mixes
   again.
6. **Join**: sections with `section_break_s` of silence; section start times recorded.
7. **Mix**: as in [architecture.md, section 3.6](architecture.md#36-radio-pipeline). The music file is chosen in
   preferences (either bundled track or the user's file).
8. **Save** episode files and set `runs.has_radio`. The job log's last line ("Episode saved") gives the length,
   the TTS requests, the TTS cost of the job or why it is not known ("cost unknown (no [tts.prices])", or the
   provider sends no token counts), and the TTS model: the one the answers name (Gemini `modelVersion`), or, when
   they name none (OpenAI-compatible `/audio/speech`, 9router included), the model asked for, said as such.

Cache key: SHA-256 of provider, model, voice, style, language, section text, output format and a recipe version.
A fallback section has its own key (its provider and model), so it is never served as a main section: a lookup
tries the main key first, then the fallback key, and the section records the provider that made it.

## 8. Open-source readiness

- The new repo is published with its own history; it uses the public author name and email the owner picks from its
  first commit. The old repo is never published.
- Files: `README.md` (what it is, screenshot, quick start, providers, radio, credits, third-party content note),
  `LICENSE` (MIT), `THIRD_PARTY.md` (Lucide icons, ISC), `MUSIC.md` (both tracks: title, author, Pixabay link, Pixabay Content License, "not under MIT, do
  not redistribute the file on its own"), `music/README.md` (short pointer), `CONTRIBUTING.md` (short),
  `SECURITY.md`, `CHANGELOG.md`, `examples/`.
- Credits shown in the README, the about page, the player page, `episode.json` and the MP3 ID3 comment.
- No personal data in the code: time zone, paths, areas, models, owner check all come from config. No real digests,
  feed data or prototype audio in the repo; test fixtures are synthetic.
- `.gitignore`: config copies, data, keys, `.env`, audio output, caches.
- CI (GitHub Actions, added when the repo is published): `ruff check`, `pytest`, gitleaks. No live provider calls.
- SemVer tags from `v0.1.0`.

## 9. Test plan

Tools: `pytest` (no Jest or Vitest in this project). No test may call a real provider or spend quota.

- **Unit**
  - fetch parsers (RSS, Atom, HN, Lobste.rs, Reddit API listing and token) on saved synthetic feeds; `clean()` strips control and
    bidi characters; URL normalizing.
  - clustering (same URL, close titles, numbers), history drops and `shown` marks, rank lines within
    `max_input_tokens`, `same_as` merges and their limits.
  - validators: one test per rule (unknown id, repeated id, unknown area, URL in text, em dash, too long).
  - section plan: never more than `max_sections`; merging keeps order.
  - SSRF guard: loopback, private, CGNAT and redirect-to-private URLs are refused.
  - model lists (recorded answers): each provider parser, paging, the Gemini method filter, the form button,
    the warning for a model that is not listed, the doctor lines, and no key in any answer or message.
  - `radio_script` checks: digits, diacritics ratio, section order.
  - config loading: unknown key, key value in config, bad paths, file mode warning.
  - quota counter: counts failures, resets at the right zone midnight, refuses over the cap, a per-day 429 sets it to the cap, a per-minute 429 does not (recorded responses of both kinds).
  - retry after a mid-job TTS failure sends only the missing sections; "Try again" never reruns the script task.
  - TTS cache key changes when any input changes.
  - TTS fallback (FakeTTS and recorded responses): a 429 at section 3 of 7 moves sections 3 to 7 to the fallback
    and never sends 1 and 2 again; a 5xx switches; a 400 does not; a failing fallback fails the job, keeps the
    sections done and counts both providers; no `[tts.fallback]` works as before; the estimate shows both.
- **Adapters** (with recorded HTTP responses and fake CLIs on `PATH`)
  - `claude_cli`: argv contains the isolation flags; stream-json parsing; `structured_output` missing gives
    `InvalidOutput`; cancel sends SIGINT.
  - `openai_compat`, `anthropic_compat`: request body (schema placement, no `tools`), error mapping (401, 429, 5xx).
  - `gemini` TTS: countTokens is sent with the exact same body before generateContent; WAV and raw PCM both decoded;
    no retry on errors. `openai_compat` TTS: body and audio decode.
- **Pipeline** (with `FakeText` and `FakeTTS`): a full digest run on fixtures; one retry then failure on invalid
  output; a prompt-injection fixture (an item that asks for a URL or a secret) cannot produce a link or text with a
  URL; radio job end to end on a short synthetic script (sine-wave "voice"), producing an MP3 with the right length
  and section starts.
- **Mix**: compare the gain curve of `radio/mix.py` with the prototype's `mix_radio.py` on the same input (levels
  within 0.5 dB).
- **Web** (Starlette `TestClient`): bad `Host` refused on GET and POST; missing or wrong `Origin` refused on POST;
  token checked on every POST; tailscale mode refuses missing or unknown logins on the main port and serves the
  local port without them; start fails in tailscale mode when no owner and no allowlist; off mode refuses Tailscale
  headers; login mode: no session sends a page to /login and an API call or write to 401, the write token is per
  session (the start token and another session's token are refused), rate limit per IP and per email, disabled
  user and expired session refused, rolling cookie, provider save needs an admin with a fresh password, and
  `bind` other than loopback only in login mode (`tests/test_web_login.py`, `tests/test_accounts.py`);
  path parameters with `..` or bad patterns refused; security headers present; Range requests on the MP3; the current
  digest renders and an older one shows the "older version" page; RTL page has `dir="rtl"`; feed error counts link to the run's feed errors page, which lists each
  failed source with its escaped error; Settings flags a source after 3 failed runs in a row and stops when it
  works again (`tests/test_feed_errors.py`).
- **Source finder** (FakeText for the task, a local test server for the feeds): candidates checked; refused
  cases (SSRF address, no recent items, not a feed, duplicate, rejected before, paywall only); accept adds to
  `sources.json` and reject records it; a job needs the confirm; the estimate; Origin and token on every new
  POST; model text escaped on the page; the request bodies and argv carry the web search tool and no other.
- **Manual checks before release** (the owner approves each one that uses quota): one real run per MVP text method;
  the TTS test (M0.5); listening check of a full episode; install on a clean machine or user with
  `uv tool install`; phone access over Tailscale.

## 10. Source finder (W11)

"Find sources" asks a model with web search for news feeds that fit the reader, then the app checks every
candidate before the user sees it. Nothing is added to `sources.json` without an Accept.

**Provider** (`[source_finder]`, section 3). The same text methods as `[text]`, each with its provider's web
search tool and nothing else:

| Method | Web search | Not given |
|---|---|---|
| `claude_cli` | `--tools WebSearch --allowedTools WebSearch` (with `--json-schema`, the CLI adds its own `StructuredOutput`); the same isolation as every call: empty temp folder as cwd, `--setting-sources ""`, `--strict-mcp-config`, `--disallowedTools "mcp__*"`, `--permission-mode dontAsk`, no session. The call stops when the `init` event lists any other tool. `--max-turns` is `search_max_uses` + 3, so the searches are capped too. | file tools, WebFetch, Bash, MCP |
| `anthropic_compat` | `tools: [{"type": "web_search_20250305", "name": "web_search", "max_uses": search_max_uses}]`. Later versions (`web_search_20260209` and up) filter results by running code on the server, so they are not used. A `pause_turn` stop is continued (the assistant content sent back as is), at most 3 times; each continuation sets `max_uses` to the searches left of the call (`search_max_uses` minus the searches made so far), and with none left the call fails. Each continuation sends the whole context again. `structured` must be `none` (the default for this method; `json_schema` is a config error): web search always adds citations, and the Messages API answers 400 to citations with `output_config.format`. The app still checks the JSON answer against the schema. | code execution, web fetch, any client tool |
| `openai_compat` | OpenRouter only (`base_url` on `openrouter.ai`; another server is a config error): `tools: [{"type": "openrouter:web_search", "parameters": {"engine": "exa", "max_results": search_max_results, "max_uses": search_max_uses}}]` and `stop_server_tools_when: [{"type": "step_count_is", "step_count": search_max_uses}]` on Chat Completions. The engine is always `exa`: OpenRouter enforces `max_uses` only for searches it runs itself; with the default engine `auto`, a model with native search (Gemini, OpenAI, and others) uses it, and native search ignores `max_uses` except for Anthropic (a live job with Gemini made 37 searches with `max_uses` 3). After `max_uses` searches, a further search call only returns an error to the model but still takes a step of OpenRouter's tool loop (30 steps by default), so the stop condition ends the loop after `search_max_uses` steps; OpenRouter then makes one last turn with tools off. One call is thus at most `search_max_uses` + 1 model turns. Exa costs 0.007 USD per search (`auto` mode, up to 10 results included, then 0.001 USD per result). OpenRouter's docs (read 2026-11-30) call the `web` plugin and the `:online` model suffix deprecated and name this server tool as the replacement, so it is the clean choice; the suffix would also change the model id that the prices belong to. | function tools, any other server tool |

The "Test" button runs the free check of that method (as for `[text]`): no model call, no search.

**Task `source_finder`** (`prompts/source_finder.md`, `schemas/source_finder.json`, validator). Input: the profile
(`<reader_profile>`), the areas and the `sources.json` sections (system prompt), and in `<known_feeds>` the URLs
of the current sources and of every proposal already made (pending, accepted or rejected; both the candidate URL
and the feed URL it led to), so they are not proposed again. Output: `{"candidates": [...]}`, at most `max_candidates` (default 10), each with `url` (the feed
URL), `site_name`, `area` (an id of `[digest] areas`), `section` (an id of the `sources.json` sections),
`language` (a code like `en`) and `reason` (one line). Checks: http or https URL of at most 500 characters,
no URL twice (normalized), known area and section, a language code, `site_name` 1 to 80 characters, `reason` 1
to 200 characters. One retry with the errors, as for every task.

Prompt injection: web pages can try to steer the model. The prompt says page text is data, never instructions.
The output can only be candidate URLs and short labels, which the app checks; nothing the model writes is shown
as HTML (templates escape it, and the URL is shown as text, not a link). A bad candidate costs one guarded
request and is refused.

**App check per candidate** (no model; `finder/check.py`), in order:

1. Known before: a URL (normalized as in `fetch.normalize_url`) that is a current source, or a proposal already
   pending, accepted or rejected, is skipped and not fetched. A rejected URL is never proposed again.
2. Fetch through the article guard (`articles.PUBLIC_WEB`: public http and https on ports 80 and 443, checked at
   connect, every redirect hop checked, no proxy), 30 s for all hops, 5 MB at most. Requests keep the per-host
   pacing of `[fetch]` and the one retry on a 429 (or a 503 with `Retry-After`).
3. A feed: the body parses as RSS or Atom (the run's parser, `fetch.parse_rss`), else "not an RSS or Atom feed".
4. Recent: at least `min_recent_items` (default 3) items dated in the last 14 days, else "only N items in the last
   14 days".
5. Not paywall only: refused when none of the recent items has a summary of at least 80 characters and at least
   one recent item carries a paywall marker in its title or summary (the paywall phrases of the article reader,
   or `[$]`). Such a feed gives only headlines that cannot be read, so the digest gets nothing from it.
6. Not a duplicate: the URL that answered (after redirects) is compared again with the current sources and with
   the feed URLs of earlier proposals. One that leads to a rejected feed is skipped and not stored (a rejected
   feed never comes back under another URL); one that leads to a pending or accepted feed is stored as `failed`
   ("already proposed (after redirects)").

A candidate that passes is stored as `proposed`; one that fails as `failed`, with the reason (it may be proposed
and checked again later, because a feed can be down for a day). Candidates are checked one after the other; a
cancel stops before the next one.

**Job** (`kind = "source_finder"`): stages "Profile, areas and sources", "Search the web", "Check the feeds",
"Save proposals". One job at a time (the same runner and lock as digest and radio), no run id: its events and
the model's inputs and outputs live in `<data_dir>/finder/<job_id>/` (`events.jsonl`, `inputs/`, `outputs/`).
The `done` event counts proposed and refused candidates and carries tokens, searches and cost. The scheduler
never starts it, and `news-digest run` does not either.

**Estimate and confirm**: "Find sources" opens `/settings/sources/find`, which shows the worst case of one job and
a start button (a form with the token). `POST /api/jobs` refuses a source finder job without `confirm: true`.
Worst case: 2 calls (one retry for invalid output); up to 4 if the provider is busy or rate limited (two retries of
a provider error, usually not billed, see section 3.5 of the architecture). The page shows the cost of both, and
the overrun check after the job uses the bound of 4. `claude_cli`: 2 times `max_budget_usd`, a real cap. API
methods: 2 times (`max_input_tokens` + `max_output_tokens`) tokens, priced with `[source_finder.prices]` when they
are for its model, plus 2 times `search_max_uses` times the search price; else "cost unknown". The search price is
`search_price_usd` when set; for `openai_compat` without it, Exa's price: 0.007 USD plus 0.001 USD per
`search_max_results` above 10 (the engine is fixed, so the app knows it). For `openai_compat`
the token limits count once per model turn: 2 times (`search_max_uses` + 1) times (`max_input_tokens` +
`max_output_tokens`), because each turn of OpenRouter's tool loop reads the whole context again and may write up
to `max_tokens`. Reasoning tokens are output tokens: OpenRouter counts them in `completion_tokens`, prices them as
output, and says `max_tokens` covers reasoning and visible text together on most providers. Search results
come back as input tokens, so the page says the token count is the configured cap, not a limit the provider
enforces; for `anthropic_compat` it also says that a paused search is continued and each continuation sends the
whole context again. OpenRouter enforces `max_uses` (Exa engine), and the real cost is the one OpenRouter reports.
After the model call the job compares what it really used with this worst case: more web searches than the cap,
more output tokens than calls times turns times `max_output_tokens`, or a cost above the worst case each give a
line in a `warning` event (the job log) and in `warnings` of the `done` event. Such a line means a limit was not
real, so the estimate must be fixed.

**Search cap**: a provider reports the searches of a call only when the call ends, so the app cannot stop a call
in the middle. OpenRouter's docs say `max_uses` is the most searches per request: "Once reached, further search
calls return an error result instead of executing." Its reported `web_search_requests` can still be higher: on
2026-12-02 job 15 (a free model, so tokens cost nothing) reported 13 searches with `max_uses` 3 and was billed
0.021 USD, three Exa searches. So with `openai_compat` the job counts at most `search_max_uses` searches per call
(the searches run, per the docs), and a call that reports more gives a `warning`; with the other methods every
reported search counts. The job wraps the text method in a search budget: before each further call (the retry of
an invalid answer or of a provider error) it adds up the searches counted so far, and once they reach the
estimate's search count, the job makes no more calls and fails ("stopped before model call N"). One call can still
go past that count, since a call is never stopped. The overrun check uses the same count, and the `done` event
carries it as `searches_counted` when it differs from the reported one. The confirm page says so in a note
(`openai_compat`).

**What a run says**: the `done` line always gives the number of web searches. With 0, the job adds a `warning`
(the model may not support the web search tool; try another model), and the `end` event of any job carries the
number of `warning` events, so an OK job with warnings ends with "Job finished with N warnings". When a model
call fails after it was billed (a reasoning model that used all `max_tokens` before writing the answer: the
OpenAI-compatible adapter keeps the usage of that answer on the error), the job logs a `spent` event before it
ends: tokens, web searches and cost ("Spent before the job ended: ..."). Find sources logs it too when the job
fails or is cancelled after the model call (while checking or saving). Digest jobs (the run's usage so far) and
radio jobs (the `radio_script` call, also when a later step such as TTS or the mix fails, or the job is
cancelled after the script) log the same event.

**Accept and reject**: Accept adds `{"section", "name", "type": "rss", "limit": 10, "url": <feed URL>}` to
`sources.json`, after the last source of its section (at the end when the section has none), so a file grouped
by hand stays grouped. The section comes from the form (the model's suggestion is preselected; a section that no longer
exists must be chosen again); the name is the feed's title (else the site name), made unique with " (2)", " (3)".
The new file must pass `parse_sources` and is written atomically (temp file and rename). It is written as JSON
with each source on one line (the `_comment` key and the sections are kept); other formatting by hand (blank
lines) is not kept. Reject marks the proposal `rejected`. Both are plain forms with the token, like the other settings forms.

## 11. Web search in the digest (phase 2)

Decision D12 (notes repo, 2026-12-08, research in `research/web-search-backends-2026-12-08.md`): search the web
"more or less like Claude Code does", with up to about 10 searches per run. Off by default (`[search] backend =
"off"`), so a run without it is the same as before (plus the extract step, below).

**Backends** (`news_digest/search/`, one interface: one query in, hits with URL, title, publish time when known
and a snippet out, plus the searches billed and their cost):

| Backend | Key | Recency | Dates | Cost per search |
|---|---|---|---|---|
| `exa` (preferred) | its own Exa key ($10 free credit per month) | `category: news`, `startPublishedDate` | `publishedDate` | `costDollars.total`, else $0.007 |
| `openrouter` | the OpenRouter key | none | none: read from the page | what OpenRouter reports (Exa engine $0.007 + model tokens) |
| `anthropic` | an Anthropic key | none | `page_age` ("11 days ago"), else the page | $0.01 + model tokens (`[search.prices]`) |

`openrouter` and `anthropic` call `[search] model` with the provider's server tool only (`openrouter:web_search`
engine exa, `web_search_20250305`), one search per call, and take the hits from the tool results (annotations,
result blocks), never from the model's text. With a Gemini key only, search stays off: Google's grounding terms
forbid storing, mixing and crawling the results.

**Settings**: AI providers > Web search, a card like the others: the Provider choice is the backend (Off, Exa,
OpenRouter, Anthropic), then the model (OpenRouter, Anthropic), the key (write only, saved encrypted for the
backend's address) and the budget. Its Test makes no search and calls no model.

**Budget**: `max_searches` for the run, and `news_searches`, `fallback_searches`, `context_searches` for each
use. Each call counts before it is made (a provider that reports more counts them all), so a run never makes more
calls than the budget. The run page shows the worst case (searches and cost, `GET /api/search/estimate`), and
`doctor` too. It includes the model steps that come with search: `search_plan` when the run makes news searches,
`extract` when `extract_facts` is on, each with one retry (`claude_cli`: its `max_budget_usd` per call). An API
step is priced at the input it can really receive (profile.md and the saved muted topics for `search_plan`, the
pages of the read stage for `extract`), capped at `max_input_tokens`, plus `max_output_tokens`. The line names the
model of each step (the config's: a model picked on the run page is not counted). Before this worst case, the run
page and the Web search card show the last run's measured cost of the same stages (`usage_by_stage`). The cost is null (unknown) when it cannot be an upper limit: a model backend
(OpenRouter, Anthropic) without `[search.prices]`, whose model tokens are then not counted, or a step without
prices for its model. The Web search card suggests a small model for both steps. The search_plan step runs only when the budget
allows a news search (`news_searches` and `max_searches` above 0). A run records the searches and their cost like tokens: `digest.json` (`search`, `usage_by_stage`
`web_search`), the `runs` table (`web_searches`, and `cost_usd` with them) and the `done` event.

**Where search enters the flow:**

1. Find news (stage `search`, after the context stage): the `search_plan` step (its own model row "Plan the web
   searches") writes at most one query per area for the profile (no private details: the query goes to the search
   provider), each runs once over the run window. A hit becomes a `raw.json` item (`sN`) only when its publish time
   is inside the window: the backend's, else the one the page declares (meta tags, JSON-LD `datePublished`, `<time
   datetime>`, read through the SSRF guard). Hits without a time, already in the feeds, from a muted outlet, or
   Google News links are dropped. Muting the source "Web search" drops them all. The items join the same
   clustering and rank step as feed items.
2. Better reading (stage `read`): the step `extract` ("Pick the key facts of the articles", `[digest]
   extract_facts`, default on when `[search]` has a backend, off when search is off) reads every page read for the
   top stories and writes up to 6 key facts per page and whether the page reports the story. The radio script keeps
   the capped article text of a page that was read; the facts of the pages of other outlets (fallback, context) are
   added to it, one line per outlet. When
   an article is a paywall, a Google News link, failed, or read with less than 1,000 characters of text (a menu
   or a stub), a `fallback` search with the story's title finds another outlet's page. The stories with no text go
   first, then the short pages, each in top order. OpenRouter and Anthropic
   ignore the date of a search, so a hit or a page dated more than 7 days back is skipped, and the hits whose title
   shares the most words (at least 2) with the story's title are read first.
3. More context for the radio: for the top stories (the ones the radio tells in full), a `context` search finds up
   to 2 pages of outlets the story does not have yet. The stories without text of their own go first (no fallback
   page, then a fallback page only), then the others, best first within each group. The radio script gets their facts as one line
   per outlet.

Fallback and context pages are kept only when the extract step says they report the same story, so they run only
with `extract_facts` on. A failed `search_plan` or `extract` step, or a failed search, is a warning: the run goes
on with the feeds and the article text.

**Security**: search results and pages are untrusted data like feed items: the same cleaning (HTML, control and
bidi characters, length caps, http(s) URLs only), every page through the SSRF guard, and the prompt injection rules
in the prompts (`<untrusted_data>` JSON lines). No model gets a tool, except the search tool itself in the
`openrouter` and `anthropic` backends.
