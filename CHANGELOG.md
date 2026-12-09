# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- Radio: the script is a neutral bulletin in the third person. It no longer speaks to the listener as "you", says
  how a story affects them or gives commands; only an urgent case (an exploited flaw in widely used software, an
  active scam, a costly deadline) gets one short neutral line such as "users are advised to...". Rank: a new figure
  that only continues a trend (reserves, exchange rate, inflation, prices) is not new for a story shown before,
  unless it crosses a threshold the source names, reverses the trend, or comes with a decision or measure.

## [0.2.0] - 2026-12-09

### Added

- Web search in the digest (`[search]`, off by default; spec section 11). Backends: Exa with its own key
  (preferred: news category, publish date filter), OpenRouter's `openrouter:web_search` (engine exa) and
  Anthropic's `web_search` server tool, each with a model that gets only the search tool. A run makes at most
  `max_searches` searches (10 by default): news for your areas from queries the new `search_plan` step writes
  (results dated inside the run window join the feed items before clustering and ranking), another outlet for a
  top story behind a paywall or a Google News link, and other outlets on the top stories for the radio. The run page
  and `doctor` show the worst case; `digest.json` (`search`, `usage_by_stage.web_search`), the job log and the
  `runs` table (new `web_searches` column, migration 0007) record the searches and their cost. Settings > AI
  providers has a Web search card (backend, model, key, budget) with a free Test.
- Key facts of the top articles: a new `extract` step (`[digest] extract_facts`, on by default when `[search]` has
  a backend) reads the pages of the top stories, like Claude Code's WebFetch, and writes up to 6 key facts per page
  and whether the page reports the story. The radio script keeps the article text of a page read and gets the facts
  of the other outlets' pages, one line per outlet. Settings has a model row for each new step ("Plan the web
  searches", "Pick the key facts of the articles").
- `reasoning` works for `anthropic_compat`: `low`, `medium` or `high` is sent as the Messages API effort
  (`output_config.effort`). `none` and `minimal` are a config error there, because the app sends only the
  Anthropic effort (`low`, `medium` or `high`), never a thinking setting. Settings shows the Reasoning field for
  the Anthropic providers too.
- `max_output_tokens` defaults to 32000 for `anthropic_compat` (8000 stays the default of the other methods),
  because Claude's hidden thinking counts against it and a radio script needs about 32000. A value written in the
  config always wins; a step inherits a written `[text]` value, and otherwise takes its own method's default. The
  Anthropic presets of Settings write 32000, and the "Default:" hints of Settings show the limit that applies. The
  example config no longer writes 8000 in `[text]` (so a new install that picks Anthropic gets 32000), and its
  `[text.tasks.radio_script]` limit is now 32000.
- An Anthropic API example in `examples/config.example.toml`: rank on `claude-opus-5-5`, radio script on
  `claude-sonnet-5-5`, with their prices, and a note on the cheaper Haiku 5.5 rank.
- Optional reasoning effort per text step: `reasoning = "none" | "minimal" | "low" | "medium" | "high"` in `[text]` or
  `[text.tasks.<task>]` (Settings > AI providers > Writing, Advanced, "Reasoning", also in each step's own
  settings). Absent (the default) sends nothing, so the request is the same as before. It is sent as OpenRouter's
  `reasoning: {effort}` object, or as `reasoning_effort` for OpenAI and Google Gemini, picked by the server URL.
  Gemini 3 and some OpenAI models refuse `none`: use `minimal` or `low` there. A lower effort leaves more of `max_output_tokens` for the answer (a live test saw a Gemini model spend about 6000
  of 8000 output tokens on reasoning, so the digest was cut). The config check and the Settings save refuse the
  line for other servers (9router included), `claude_cli` and `codex_cli`; a step that takes it
  from `[text]` but uses such a provider does not send it, and `doctor` warns.
- A new digest flow, now the only one. The app groups the items of the same story in code (same canonical URL
  or close titles), drops the stories shown in the last `history_runs` runs, and one small `rank` call (its own
  model row, "Rank the stories") scores the stories and writes a headline and a note each from compact lines: no
  brief and no article text go to the model. The app builds the area sections (at most `per_area` stories each,
  headline, note, sources and time) and reads the articles of the best `read_top` stories. The home page lists
  these top stories. On a flash-class model a digest costs about a third of the old flow (about $0.02).
  `digest.json` is version 3, with `sections` and `top`.
- Radio: the script gets the area stories with their notes and source names, and the text of the articles read
  for the top stories (capped). `radio/script.json` keeps the usage and model of its call.
- `news-digest compare-runs` compares two runs (for example two models or prompts on the same news): tokens and
  cost of every step (rank, radio script), totals with and without the radio script, top stories in both runs
  and section items with the same link.

### Removed

- The first digest flow and the `[digest] flow` switch: the `shortlist` and `digest` steps (tasks, prompts,
  schema, `[text.tasks.shortlist]` and `[text.tasks.digest]`), `brief.txt`, `for_you_max`, the "For you",
  forums and "Also happening" parts of the pages, their validation, Settings rows and `doctor` lines. A config
  that still sets these keys must remove them. Runs made by an older version (and imported archives) stay in
  the archive, with a short page that says an older version made them; they are not shown, read on the radio or
  used as history. The "Mute this source" button of the "For you" cards is now on every area item.
- The two-stage digest (`[digest] pipeline`, the "Understand articles" step, `[text.tasks.understand]` and its
  note cache). The live comparison of 2026-12-08 showed no saving (about 5% more tokens than one digest step).
  Migration 0006 drops the `article_understandings` table. A config that still sets `[digest] pipeline` or
  `[text.tasks.understand]` must remove it.

### Changed

- Web search, from the live test of 2026-12-09: `news_searches` defaults to 0 for `openrouter` and `anthropic`
  (they have no date filter, so news queries found 1 usable hit in 100) and stays 4 for `exa`; a written value
  wins. The fallback skips a hit or page dated more than 7 days back, tries first the hits whose title shares at
  least 2 words with the story's, and also runs for a page read with less than 1,000 characters of text (after the
  stories with no text at all). Context searches go first to the top stories without text of their own. The run
  page, Settings and `doctor` estimate now include the `search_plan` and `extract` steps, priced at the input they
  can really receive and their output limit, with the model named (unknown without prices for it). The run page
  and the Web search card show the last run's measured cost of these stages first, and the card suggests a small
  model for the two steps. A search hit dated only to the day shows its date, not a time.
- The rank step writes a short headline in the configured language for each story (French sources showed French
  headlines before) and a note on why it matters to the reader, which must not repeat the headline. The page
  shows the headline; the source title is the link's tooltip. Items in `digest.json` get `title` and `sources`.
- The rank step merges repeats: each kept story has a `same_as` list of the other cluster lines of the same
  story, and the app joins their links and sources. The list is untrusted: unknown ids (no retry) and ids past
  the first 4 are ignored with a warning, a story joins at most 5 lines, and the merged story takes its link
  from its line with the most sources, so one item cannot take over the link of a story more outlets carry. The
  headline and note always belong to that line (its own entry, or its source title with no note when the model
  did not keep it), so a headline is never shown with another line's link. The prompt asks the model to keep the line
  with the most sources, so that fallback is rare. No
  shared title word is needed, so a repeat in another language or other words ("Windows 11 updates" and
  "Patch Tuesday") is merged and not shown again in the next run. The run log names the merges. The code clustering stays the first pass, a bit looser: a one
  digit number counts as a word ("Nano Banana 3"), a decimal is one number ("5,6" is "5.6") and a final "s" is
  folded ("claims", "claim"). An English thousands comma is not a decimal ("2,300" is 2300, but "5,700 dinars"
  is 5.7), and a decimal that looks like a version never matches a whole number ("Python 3" and "Python 3.14" are
  two stories), while amounts still do ("31" and "31,1 milliards", "$31 billion" and "$31.1 billion").
- `per_area` is a maximum, not a target: the rank prompt keeps a story only when its title gives a reason it
  matters to the reader, a quiet area has fewer stories, and an area is never left empty when a clearly
  relevant story exists. The headline and the note may state only what the title and the line say. The prompt
  also says when a score of 5 fits.
- History: the app keeps the source titles of the stories shown in the last runs. A story whose titles all have
  the same words as a shown source title of 5 words or more is left out. A short or recurring title, or a story
  near a shown one (in its source titles, not only in the headline the digest showed), is marked `shown`, so a
  repeat in another language or from another link no longer comes back unless the rank step says it adds
  something. The rank answer has a `new` field: for a line marked `shown`, what its title adds to the earlier
  headline. A story whose lines were all shown and whose entries name nothing new is left out in code, with
  a warning; a follow-up the model merged into the old line stays. The prompt tells the
  model to ignore a `shown` mark that is about a different event, and says what is not new (a new source, more
  outlets, another wording).
- The area hint of a story comes from the section of its title item only (a Reuters item from a Google News feed
  in the money section made politics stories "money"). The sources count counts each outlet once (spelling
  variants, and Google News feed names from `also_in`, no longer count).
- Radio length follows `target_minutes`: the app shares the words of the target between the stories (about
  25 words per item, fewer when the room is short, 60 to 220 per top story, told from its article text) and the
  prompt gets these numbers and their sum,
  so items are no longer packed in lists. A digest with little news still gives a shorter script. The estimate
  before the script exists uses this length when it is larger than the guess from the digest text.
- The example config uses `google/gemini-3.8-flash` for the rank step (reasoning minimal) instead of flash-lite.
- `news-digest compare-runs` sizes its columns to the longest cell, so long model ids no longer touch.
- The job log line of every digest run shows the tokens and cost per model step (it did only for two-stage runs).

### Fixed

- An answer that keeps too many stories is now cut per area (the best `per_area` of each area), not over all
  areas. Before, a crowded area took slots that its section could not show, so the page had fewer stories (21 of
  24 in a test).
- The rank prompt says that an update, patch or release that is part of another line's event is the same story
  (Patch Tuesday and that month's Windows cumulative updates were often kept as two stories).

## [0.1.3] - 2026-12-08

### Added

- Two-stage digest, behind a switch that is off by default: `[digest] pipeline = "two_stage"` (Settings > AI
  providers > Writing, "Digest steps"). A new "Understand articles" step writes a short note per read article
  (summary in our own words, key facts, entities, topics, language) without the reader profile, and the digest
  step reads the notes instead of the article text. Notes are cached in `app.db` for 30 days, keyed by canonical
  URL, text hash, output language and prompt version; articles from sources whose URL carries a token are never
  cached, and never share a model call with cached ones. The step has its own model row (`[text.tasks.understand]`). `doctor` names its model. The output format
  does not change.
- Every digest run records tokens and cost per model step (shortlist, understand, digest) in its `done` event
  and in `digest.json` (`usage_by_stage`, `pipeline`); the job log line of a two-stage run shows them. New command `news-digest compare-runs <run A> <run B>` prints two
  runs side by side: tokens and cost per step, story count, and the stories both chose.

### Fixed

- An answer that the provider cut at the output token limit (`finish_reason` `length` with `openai_compat`,
  `stop_reason` `max_tokens` with `anthropic_compat`) and that is not valid is no longer retried with the same
  limit, which only cut it again and spent more. The step fails at once with an error that names it and says to
  raise `max_output_tokens` (a reasoning model also spends output tokens on its reasoning). The tokens and cost of
  the cut call still count in the run. The app never raises the limit by itself.
- A digest answer accepted on the retry that has no items in a section the rejected answer had with items (for
  example `forums` and `also`) now gives a warning in the run log and in `digest.json`. It stays valid, as the
  prompt allows a missing or empty section.
- With `structured = "none"`, a required key that the model left out and whose schema allows null (like `slug`
  of a section item) is set to null before the check, with a line in the run log, instead of failing the
  answer. A key that does not allow null is still an error.
- The retry error for an unexpected key now names the keys that object needs and says to remove the key only
  there, so a small model does not remove the same key from other objects that require it.

## [0.1.2] - 2026-12-08

### Changed

- New look for the whole web UI, in the Daly UI style ("Quiet") approved on 2026-12-03. The structure stays the
  same (sidebar with areas, top bar with search, the radio card, "For you", story cards, area lists); every page
  now uses one set of tokens, type and colors, in light and dark mode. Details:
  - The Daly UI tokens and the rules the app uses are ported into the one stylesheet, `static/app.css`. There is
    no second stylesheet and no font service.
  - The Poppins font (weights 400 to 700, Latin and Latin Extended) is bundled in `static/fonts/` and served by
    the app, so the CSP stays `font-src 'self'`. Its license (SIL Open Font License 1.1) is in THIRD_PARTY.md.
    Arabic text keeps the system Arabic fonts. The license also ships next to the fonts
    (`static/fonts/OFL.txt`), so the package and the Docker image carry it.
  - Every hover, keyboard focus and pressed state is written out for both themes, so buttons, links, sidebar
    items, chips, tiles, rows and inputs react the same way in light and dark mode. Text keeps WCAG AA contrast.
  - "Why it matters" and "What to do" share one shaded block on a story card; status pills in lists have one
    width; disabled buttons are flat grey; the digest page head is centered like Home.
  - The sidebar bottom block has its own Account icon and a "Sign out" row in the style of the other items.
  - The browser theme color follows the new page backgrounds (`#f7f8fa` light, `#0b0d12` dark). The web app
    manifest keeps the dark background, now `#0b0d12`.

### Fixed

- The Run page marks "Run" in the sidebar. It marked no item, because the page used the same template name for
  its job as the sidebar uses for the active item.

## [0.1.1] - 2026-12-02

### Fixed

- Radio: the estimate before the script exists guessed the length from `target_minutes` and was about 2 times too
  long (7.0 min for an episode of 3 min 44 s). It now follows the digest text of the section plan (measured on
  three real episodes). The worst-case request count is the same.
- Radio: the "Episode saved" line of the job log gives "cost unknown (no [tts.prices])" (or why else the cost is
  not known) when there is no TTS cost, and names the TTS model: the one the answer names (Gemini), else the
  model asked for (OpenAI-compatible `/audio/speech` names none).
- Account page: session times are in the app time zone and the short date format ("Wed 2 Dec, 11:38"), and each
  session has a short device name ("Chrome on Android") with the full user agent as its tooltip. Brave sends the
  same user agent as Chrome, so it shows as Chrome.
- The web app manifest `theme_color` and `background_color` are the dark background (`#0e0e0f`) instead of white.
  A manifest holds one color, while the app follows the system theme (light by default). So this is a trade-off:
  in dark mode the installed app no longer shows a white splash screen before the dark page, but in light mode it
  now shows a dark splash screen before the white page.
- Settings > AI providers: the model field is always a list (the saved model, then the provider's models), with
  **Other model id** next to it. Before, after 10 minutes or a restart it was a text box, and **Refresh list**
  filled a hidden suggestion list that showed nothing while the box held the saved model. **Refresh list** of
  Writing now also fills the "Different model per step" lists of the steps that use the Writing provider.
- A retryable provider error (a rate limit (HTTP 429), a busy or failing server (408, 409, 425, 5xx), a network
  error, or a failed `claude` run) is retried up to 2 times per task, after the `Retry-After` of the answer (at
  most 60 s) or 5 s then 15 s. Each retry is a line in the job log, and Cancel stops the wait. Before, one 429
  ended Find sources, a digest or a radio script at once. A 429 on a `:free` model that is still refused after the
  retries says that free models are rate limited upstream. The worst case of a run and of Find sources shows the
  usual case first, then the bound with these retries ("up to $0.59 (8 calls) if the provider fails and the
  retries run"): a failed call is usually not billed, but may be.
- The usage of a failed call that was billed (a `claude` run that fails after its turns, a paused Anthropic search
  whose continuation fails) is now counted in the task's usage instead of lost.
- Login mode sends `Strict-Transport-Security: max-age=31536000` on requests that came over HTTPS (directly, or
  `X-Forwarded-Proto: https` from a proxy in `trusted_proxies`). Plain HTTP never gets it.
- Find sources: the app makes no further model call (no retry) once the searches of the calls so far reach the
  "Up to N web searches" of the confirm page; one call can still go past it, since a call is never stopped. With
  OpenRouter, each call counts at most `search_max_uses` searches (the most its docs say it runs): one job
  reported 13 searches with a cap of 3 and was billed for 3. Such a call gives a warning, and the overrun check
  uses the same count. The confirm page says this in a note.
- A job that fails after a billed model call now logs what it spent ("Spent before the job ended: tokens, web
  searches, cost"), for Find sources (also when it fails or is cancelled while checking the feeds), digest and radio
  jobs (also when TTS or the mix fails after the script was written). The OpenAI-compatible adapter keeps the usage
  of an answer that used all `max_tokens` before it wrote anything (a reasoning model).
- Find sources: the job log always gives the number of web searches, and a run where the model made none ends
  with a warning (the model may not support the web search tool) instead of a plain OK. Any job that logged
  warnings now ends with "Job finished with N warnings".

## [0.1.0] - 2026-12-02

The first public release: the personal news digest as an app you install on your own machine or
server.

### Install and first run

- Three install paths: `uv tool install` (laptop, WSL), a Docker image with `compose.yaml` (server), and Docker
  with a Tailscale sidecar (`deploy/tailscale/`). See the README and [docs/docker.md](docs/docker.md).
- `news-digest init` writes `config.toml` and copies an example profile and sources: the generic set (a profile to
  fill in, international feeds, radio off) or the Tunisia set (`--examples tunisia`, Arabic radio on). Generic is
  the default: in a terminal `init` asks (Enter picks generic), and without one it uses generic. It never
  overwrites a file, and the config gets the system time zone.
- The example config is generic: time zone UTC until `init` writes the system one, radio off, and OpenRouter as
  the text provider with no model (`claude_cli` is a commented example). An API method never gets a Claude Code
  alias as its default model: without a `model` line, `doctor` fails on it, a digest job is refused with a message
  that says where to set it, and the setup page asks for one.
- First-run setup page (`/setup`): while there is no digest yet and the install is not set up, Home opens it. It
  copies an example set (generic by default), sets the `[text]` provider with the same Provider block as Settings
  and the write-only API key (or a key file or key variable), tests it and lists its models for free, saves a model from that list, saves the
  profile, and links to "Run now". It works with the uv and the Docker layout.
- `news-digest doctor` checks Python, uv, ffmpeg and numpy for the radio, the config, keys and saved keys, the data
  folder, the free check of each provider, every configured model against the provider's model list, login mode,
  Tailscale and the ports. It never calls a model and never prints a key.
- `news-digest install-service` writes a systemd user unit for `serve` (`news-digest-app.service` by default). It
  prints the unit first and writes it only with `--yes`; `--enable` also starts it.
- `news-digest import` reads an old `~/news-digests` archive (read only) and never replaces what is there, except an
  unedited example profile or sources file.

### Digest

- Sources: RSS and Atom feeds, Hacker News, Lobste.rs and the Reddit API (your own Reddit app; without it,
  subreddits are skipped quietly, with one note in Settings and `doctor`).
- A model picks a shortlist, reads the top articles, and writes a digest ranked by your decision areas and by
  what each story changes for you ("profile + big shifts"): a story about a product or tool counts only when it is
  in your profile, is a big shift for the field, or is a security problem that reaches you anyway. Hacker News and
  Reddit scores only break ties. Feedback (More, Less, Done) and the history of earlier runs go into the next
  digests.
- `news-digest run` makes one digest now (for cron), and Settings > General sets a daily run.
- Feed pacing per host (`[fetch] min_interval_s`, `[fetch.host_min_interval_s]`; Google News 2.5 s apart by
  default), one retry after a 429 or a 503 with Retry-After, and a page per run with each failed feed
  (`/r/<run_id>/feed-errors`). Settings > Sources flags a source that failed 3 or more runs in a row.
- The answers of the model are checked against a schema and the app's rules, with one retry that lists the errors.
  An answer that is only one Markdown code block is read without the fence.
- Source finder: "Find sources" in Settings > Sources asks a model with web search for feeds that fit your
  profile. The app checks each one (public address, a real feed, at least 3 items in 14 days, not paywall only,
  not a duplicate) before you see it, and Accept or Reject decides. It runs only on demand, after the worst case
  cost is confirmed. With OpenRouter it uses the Exa search engine, so the search cap and the estimate hold. This
  is the one model call with a tool (its provider's web search, nothing else).

### Radio

- An optional spoken episode of a digest (about 7 minutes), in English or in Modern Standard Arabic with full
  diacritics, mixed with one of two bundled Pixabay tracks (see [MUSIC.md](MUSIC.md)) or your own file.
- `news-digest radio <run_id>` and the radio page show the requests, minutes, cost and quota left and ask first. An
  automatic episode after the daily digest can be turned on in Settings > General. TTS requests are never retried
  on their own and count against `[tts] daily_request_cap`.
- TTS providers: Gemini directly (with a free `countTokens` check first) or an OpenAI-compatible speech API such as
  OpenRouter, and an optional `[tts.fallback]` used when the main provider fails a section with a 429 or a server
  error. The player shows which provider read each section.
- The script prompt: a neutral greeting, an intro that previews the main stories, every story told completely,
  the original source named, varied transitions, and the reader profile as context. Stories to act on are read in
  their area section, with the action in one short sentence.

### Providers and keys

- Text methods `claude_cli` (Claude Code with your subscription, uv install only), `openai_compat` (OpenRouter,
  Gemini, a local server, 9router) and `anthropic_compat`, each with a free "Test". Per-task models with
  `[text.tasks.<task>]`. `codex_cli` is planned and does not work yet.
- Settings > AI providers has one card per AI job: Writing, Voice (with the backup voice) and Finding sources. The
  card header shows the saved settings in plain words (the provider by name, the model, the key source), and
  "Change" opens the card's own form and Save, which changes only that job's tables. When providers cannot be
  changed, a banner says why with the one action that unlocks it ("Open on this computer" on the Tailscale address,
  "Confirm password" in login mode) and the cards show no form; an admin sees until when providers can be changed.
  In login mode only admins see key file paths, as on the Server tab.
  Each card starts with a **Provider** choice in plain words (Claude Code, Codex CLI, OpenRouter, Google Gemini,
  Anthropic API, 9router, another OpenAI- or Anthropic-compatible server; Gemini, OpenRouter or another server for
  the voice). It sets the method and the server, and only the fields of that provider are
  shown; the rest is folded under "Advanced", with each config key as a small hint and "Default: ..." under an
  empty field. Changing the provider clears the model, and the save asks for a model of the new provider (also
  for a step that kept a model of the old one); the old key source is dropped on another server. The model is a
  select from the provider's free list ("Refresh list", Claude Code aliases without a call) with an "Other model
  id" field, and it is always one of the Run page choices. Without JavaScript, "Apply" shows the fields of the
  chosen provider. "Test these settings" inside each form checks the values in the form before Save (free, no
  model call), with the same rules as a save: a typed key is used once in memory and never saved, logged or
  sent back, and a saved key goes only to its own server. The Writing card has "Different model per step" (Pick the stories,
  Write the digest, Write the radio script: "Same as above" or a model of the list; another provider for one step
  under Advanced). The Voice card has a switch for the backup voice (turning it off with a saved key asks to
  confirm). Each card has one "Prices for cost estimates" fold with the newest "Checked on" in its summary, and
  the worst case of a run is shown in money when prices are set. A refused voice key in a Test says where the key
  came from (a typed key: "check the key typed in the form"). A save is checked with
  the config rules, keeps the comments of `config.toml` and the last 5 backups, and takes effect without a
  restart.
- Saved keys: a write-only API key field on each provider block and on `/setup`. A typed key is saved encrypted
  (AES-256-GCM) in `keys.json` in the data folder and never shown again; the config names it with
  `api_key_name`. It is used only for the server it was saved for. The master key comes from
  `NEWS_DIGEST_MASTER_KEY`, `NEWS_DIGEST_MASTER_KEY_FILE`, or `master.key` next to `config.toml` (the `/keys`
  volume in Docker). New command `news-digest keys` (`list`, `rotate [--new]`, `new-master PATH`). Key files and
  key variables still work (order: `api_key_env`, the saved key, `api_key_file`). Keys are never accepted in
  `config.toml`.
- Costs: OpenRouter and Claude Code report the cost of each call; for other providers, `[text.prices]` and
  `[tts.prices]` give an estimate. The job log names the model that answered each call (useful with 9router
  combos or OpenRouter fallbacks), and `doctor` warns when a 9router server does not use `structured = "none"`.

### Web app and remote access

- Pages: Home, digest, archive (`/archive`), story timeline for developing stories, search, run page (`/run`),
  radio player, about, and Settings in six tabs (General, Profile, Sources, Feedback, AI providers, Server).
  Pages work without JavaScript for reading. Old links (`/runs`, `/jobs`, `/settings#...`) redirect.
- Settings > Sources lists your sources by section, each with its type, its status from the last run (items read,
  or the error and how many runs in a row failed) and a Mute or Unmute button. The JSON editor is still there,
  folded under "Edit sources.json (advanced)".
- Security on every page: a Host allowlist, and a page token and an Origin check on every write.
- Tailscale mode (`remote_access = "tailscale"`): only allowed Tailscale logins on the main port, and a second
  listener on 127.0.0.1 for the machine itself. Providers are saved only from that local listener.
- Login mode (`remote_access = "login"`) for your own server behind a reverse proxy: argon2id passwords, 30-day
  rolling sessions, a per-session write token, a login rate limit per IP and per email, an Account page, and
  `news-digest user` (`add`, `passwd`, `list`, `disable`, `enable`, `sessions`). Saving providers needs an admin
  who entered the password in the last 10 minutes. New `[server]` keys `bind`, `secure_cookies` and
  `trusted_proxies`, and `GET /healthz`.
- A web app manifest and icons, so the app can be added to a phone home screen. No service worker.
- Settings tabs: General (the window, the daily run with its time shown only while it is on, the radio choices or
  one line on how to turn radio on, and the theme in its own card), Feedback (muted sources and topics, one per
  line, and recent feedback with Undo) and Server (read only: where the app listens, remote access in words, users
  in login mode, data folder, config file and master key source, which in login mode only admins see, the restart
  notice and a pointer to `news-digest doctor`).
- A run uses `[text] model` (set in Settings > AI providers) unless the Run page picks another of `[text] models`
  for that run. There is no saved model preference: migration 0004 removes one saved by an early build, and
  `news-digest import` no longer imports the old `model` setting.

### Docker

- Image `ghcr.io/daliovic/news-digest` (linux/amd64 and linux/arm64): Python 3.12 slim, ffmpeg, the app with
  `[radio]`, a non-root user (uid 10001), a `/data` volume for the config and the data, a `/keys` volume for the
  master key, and a health check on `/healthz`. The first start runs `news-digest init --docker` (login mode, the
  time zone from `TZ`, the generic examples unless `NEWS_DIGEST_EXAMPLES` says otherwise). `claude_cli` and
  `codex_cli` are not in the image.
- `compose.yaml` publishes the port on `127.0.0.1` only and mounts key files read only at `/run/secrets`.
  [docs/docker.md](docs/docker.md) covers Caddy, Coolify, Traefik and a Tailscale sidecar.

### Project

- Docs for new users: the README (install paths, first run, costs, providers) and reference pages in `docs/`
  (providers, radio, source finder, remote access, Docker, Reddit setup, 9router).
- `LICENSE` (MIT), `CONTRIBUTING.md`, `SECURITY.md` (private vulnerability reporting), `THIRD_PARTY.md`, `MUSIC.md`,
  and issue templates for bug reports and feature requests.
- CI: ruff, pytest, a gitleaks scan of the history and the tree, and a Docker build with a smoke test on every pull
  request. A version tag pushes the image to GHCR (`:latest` for a final release only).

[Unreleased]: https://github.com/daliovic/news-digest/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/daliovic/news-digest/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/daliovic/news-digest/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/daliovic/news-digest/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/daliovic/news-digest/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/daliovic/news-digest/releases/tag/v0.1.0
