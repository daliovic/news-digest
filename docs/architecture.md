# News Digest: architecture (redesign)

Status: draft for the owner's review, 2026-11-28. Phase 1 (research and specs). Nothing here is implemented yet.

Research behind this document: [text generation](research/text-generation.md), [TTS](research/tts.md),
[stack](research/stack.md), [open source](research/open-source.md). The decisions already made are listed in
[spec.md, section 1](spec.md#1-decisions).

## 1. Goals and non-goals

Goals:

- A small, open-source app that builds a personal news digest every day and can read it as a radio bulletin.
- The owner and a few friends. Each friend runs their own copy on their own machine, with their own agent or API keys.
- Simple and boring: Python, server-rendered HTML, files plus SQLite, one install command.
- The same pipeline for every text method: Claude Code, Codex, OpenAI-compatible APIs, Anthropic-compatible APIs.
- Fetched content is untrusted. No model ever gets tools, except web search for the source finder (3.8) and the
  search tool of the `openrouter` and `anthropic` web search backends (3.9).

Non-goals (for now):

- No shared server with user accounts. No cloud hosting. No mobile app (the web pages work on a phone).
- No SPA, no build step.
- No local TTS voices (rejected for quality).

## 2. Big picture

```
                 +------------------- news-digest (one Python process) -------------------+
 browser  <--->  | web (Starlette + Jinja2)   jobs (one at a time)   scheduler (daily)     |
 (phone via      |        |                        |                                       |
  Tailscale)     |        v                        v                                       |
                 |   store: SQLite (app.db)   pipeline: fetch -> cluster -> rank ->        |
                 |   + files per run                     sections -> read -> save         |
                 |                            radio:    script -> TTS per section ->      |
                 |                                      join -> mix -> episode.mp3        |
                 +--------------------------------------------------------------------------+
                          |                 |                         |
                          v                 v                         v
                   feeds, HN, Reddit   text method:               TTS provider:
                   RSS, articles       claude / codex CLI,         Gemini (generateContent),
                   (untrusted)         OpenAI- or Anthropic-       OpenAI-compatible
                                       compatible API (no tools)   (/v1/audio/speech, OpenRouter)
```

One process does everything. There is no queue, no Redis, no separate worker service. Long jobs (a digest run takes
2 to 4 minutes, a radio episode about 1 to 2 minutes) run in a background thread inside the app, one at a time. The
agent CLIs and ffmpeg are subprocesses of that thread.

## 3. Components

### 3.1 Package layout

```
news_digest/
  cli.py            # news-digest init | serve | run | radio | doctor | import | install-service
  config.py         # load and check config.toml, paths, secrets
  config_edit.py    # change keys of config.toml (tomlkit), atomic write with backups (Settings provider form)
  model_lists.py    # the free model list of each provider (Settings "Refresh list", doctor), cached in memory
  importer.py       # `news-digest import` of an old ~/news-digests archive (read only)
  store/            # db.py (SQLite, migrations), runs.py (run folders), prefs.py (prefs table),
                    # feedback.py (feedback events: toggle, undo, recent)
  pipeline/         # fetch.py, reddit.py, articles.py, gnews.py, collect.py (raw.json items, source outcomes,
                    # input budget), history.py, feedback.py, context.py (history and feedback types), cluster.py,
                    # urls.py, rank.py, web.py (search items, fallback and context pages, extract
                    # inputs), digest.py (orchestrates a run), validate.py, refs.py
  textgen/          # base.py (interface, errors), claude_cli.py, openai_compat.py, anthropic_compat.py,
                    # codex_cli.py (after MVP), fake.py (tests), prompts/*.md, schemas/*.json
  tts/              # base.py (interface, errors), engine.py (shared rules), gemini.py, openai_compat.py,
                    # quota.py, cache.py, check.py (dropped text), audio.py (WAV), http.py, fake.py,
                    # connection.py (the no-quota "Test" check)
  radio/            # script.py (radio_script task + checks), assemble.py (join sections), mix.py (music)
  search/           # web search of a digest run (3.9): base.py (interface, budget, cleaning, dates), exa.py,
                    # openrouter.py, anthropic.py, fake.py (tests), estimate.py (worst case)
  finder/           # source finder (3.8): check.py (feed checks), proposals.py (table), job.py (the job),
                    # sources_edit.py (accept: add a feed to sources.json), estimate.py (worst case)
  jobs.py           # job runner, cancel, events
  scheduler.py      # daily run with catch-up
  web/              # app.py (routes), security.py, views.py (display data), settings.py (forms, "Test"),
                    # providers.py (provider form fields and checks), templates/*.html, static/app.js,
                    # static/app.css, static/icons/ (app icons), manifest.webmanifest (served at /manifest.webmanifest)
music/              # the two Pixabay tracks + README.md (license notice)
examples/           # config.example.toml, profile.example.md, sources.example.json, *.tunisia.* (a Tunisia set)
tests/
```

### 3.2 Web (Starlette + Jinja2 + uvicorn)

- Server-rendered pages in a clean, ElevenLabs-like style (left sidebar, top search bar, rounded cards, pill
  buttons; see [spec.md, section 6.1](spec.md#61-visual-design)). A small vanilla `app.js` for feedback buttons, the live job log (Server-Sent Events) and
  the audio player chapters. No build step. htmx is not used in the MVP.
- Pages read from SQLite and run folders, and render digests on request from `digest.json` (no static HTML files).
- Page URLs (spec section 5): `/` Home, `/archive`, `/run` (the run page), `/r/{run_id}`, `/radio`, `/stories`,
  `/settings` (with its tabs `/settings/profile`, `/settings/sources`, `/settings/feedback`, `/settings/providers`
  and `/settings/server`), `/setup` (first-run setup). Renamed pages keep a permanent redirect (308, query string
  kept) from the old URL, so bookmarks
  still work: `/runs` to `/archive` and `/jobs` to `/run`. API paths (`/api/...`) did not change.
- Security layer (kept from today's `app/server.py`, see section 7): per-start token on every write, same-origin
  check, security headers, Tailscale login allowlist.
- Writes: `app.js` sends JSON (`Content-Type: application/json`, at most 16 KB) with the token in `X-ND-Token` for
  feedback, undo, mute and the provider tests. The settings forms are plain HTML forms
  (`application/x-www-form-urlencoded` with the `token` field), so they work without JS; a refused form comes back
  with status 400, its errors and the submitted text, and a saved one redirects (303) to its settings tab. Pages never
  create `app.db` (they open it read-only when it exists); the first write creates and migrates it.
- Feedback (`store/feedback.py`): one `feedback` row per press. Pressing an active kind undoes it; `up` and `down`
  replace each other; `done` is separate. Undo sets `undone_at` and never deletes a row. The area, headline and
  source of a row come from the run's `digest.json`, not from the request. Only area section items take feedback (an
  unknown item, or a run made by an older version, is refused).
- Settings: sources are saved only when they pass `parse_sources` (the rules a run uses), as written (formatting
  kept), by a temp file and rename. The profile must be non-empty; area ids that differ from `[digest] areas` give
  a warning, not an error. There is no model preference: a run uses `[text] model` unless the Run page picks
  another of `[text] models`. A saved window or music that is no longer valid falls back to the config.
- Provider form (`web/providers.py`, `config_edit.py`; spec section 3, "Edited in Settings"): a small field list
  per config table (`Section` with `Field`s: name, kind, label, choices) drives both the HTML and the parsing, so a
  new table (a `[tts.fallback]` provider, a `[source_finder]` provider) is one more `Section` plus its keys in
  `config.py`. Field names in the form are the dotted keys (`text.model`, `text.tasks.digest.model`,
  `tts.prices.input`). The form is filled from the file as written (not from defaults): an empty field means the
  key is not set, and the default is shown as the placeholder. A save reads the file with `tomlkit`, changes only
  the keys whose value changed, removes keys left empty and tables left without keys, then checks the result with
  `parse_config` (the load rules). Only then `config_edit.save_config` writes it: backup
  `config.toml.bak-<UTC time>` (last 5 kept, mode 600), temp file in the same folder, `fsync`, rename, `fsync` of
  the folder. A form hash (`config_sha`, SHA-256 of the file shown) refuses a save over a file that changed on
  disk. The "Test" buttons check the running (saved) config. The sections are grouped into jobs (`providers.JOBS`:
  Writing, Voice, Finding sources, Web search), one card and one form per job: a save (`POST /settings/providers/<job>`,
  `providers.job_values`) takes that job's fields from the form and every other field from the file as written,
  so a card never changes another card's tables. `providers.provider_label` names the provider of a block in the
  card header (a known server by host, else the kind of server and its host).
  The block of a card with a Provider choice (`providers.PROVIDER_SECTIONS`) starts with that choice
  (`service.<table>` in the form, `providers.PROVIDERS`), which is not a config key: `providers.provider_of`
  derives it from `method` (TTS `provider`) and `base_url`, and `providers.apply_provider` (through
  `providers.card_values`) sets those keys from it at save, empties the fields the provider does not use
  (`Field.show`), and on a provider change empties the old model and key source and asks for a new model. One
  Jinja macro (`provider_block` in `templates/_settings_macros.html`) renders the block for Settings and for the
  setup page; the fields of other providers are in the page with `hidden`, and `static/app.js` shows them on a
  change (without JS, the "Apply" button posts `action=apply` and the server renders them, writing nothing).
- First-run setup (`/setup`, `web/setup.py`, A2): one page for a new install (uv or Docker) with five steps:
  copy an example set (`init.copy_examples`, the copy step of `news-digest init`: a file that exists is kept), the
  `[text]` provider (the Provider block of Settings with only the provider, server and key fields,
  `setup.provider_values` on top of `providers.apply_provider`, saved by the same `App._write_providers` and
  `providers.plan_keys` as Settings; a key file or key variable is under Advanced),
  "Test and list models" (the free provider check and the free model list, as in Settings), the model (it must be
  in the fetched list; a typed id only when the list cannot be fetched), and the profile editor. Then a "Run now"
  link to the run page. The provider and model writes follow the provider rules of section 7 (local listener in
  tailscale mode; an admin with a fresh password in login mode); the example copy and the profile follow the
  profile rules. **The rule**: `/` sends the browser to `/setup` (303) only while there is no digest yet and the
  install is not set up. Set up means, from the files and the config only (no network call):
  `profile.md` has text, `sources.json` exists, and `[text]` can run: `claude_cli` or `codex_cli` with its command
  on the PATH (never in the Docker image), or an API method whose key variable is set, or whose saved key is in
  the store for the same server, or whose key file is a non-empty file, or that names no key at all (a local
  server); an API method also needs `model` written in `[text]`. Saving another provider (method or server) on the
  setup page removes `model` and `models`, so the setup is not done, and "Run now" is not shown, until step 3 saves
  a model from the new provider's list. Home checks a saved key only by its entry and server (it never reads the
  master key); `/setup` also decrypts it to tell whether the current master key opens it. Both setup writes call
  `_write_providers` on the event loop, like Settings, so no await falls between its hash check and its write. Once
  a digest exists, `/` never redirects; `/setup` stays reachable by its URL and from the empty home
  page.
- Config reload: after a save, `App.apply_config` loads the file again and hands the new `Config` to the page
  handlers (views, provider checks) and to `JobRunner.set_config`; the scheduler reads the runner's config, so it
  follows. `JobRunner.start` takes the config once and the job thread uses that copy, so a running job keeps the
  config it started with. `[server]`, `data_dir` and `timezone` are kept from the start (listeners, data folder
  and time zone objects are built once); when the file differs there, the settings page says a restart is
  needed.

### 3.3 Jobs and scheduler

- `jobs.py` runs one job at a time (`digest`, `radio` or `source_finder`). A job row in SQLite holds its state. Each job writes its
  own event file `runs/<run_id>/jobs/<job_id>.jsonl`: `stage`, `detail`, `warning`, `error`, `done` (with tokens and
  cost when known).
- The app runs as one uvicorn process with one worker (the job runner lives in that process).
- The UI follows a job through SSE that reads its event file. A restart of the app does not lose the history: on
  start, any job left `running` becomes `failed` with "app restarted".
- Cancel: a flag per job. CLI subprocesses start in their own process group and get SIGINT, then SIGTERM after
  10 seconds, then SIGKILL after 5 more seconds. After the leader ends, what is left of the group gets SIGKILL. API calls use a read timeout and check the flag between steps.
- `news-digest run` (for cron or a systemd timer) uses the same code and a lock file in the data folder, so it never
  runs at the same time as an app job.
- As built in T4.1: the lock is `<data_dir>/.lock` with `fcntl.flock`, held by whoever runs a job (the app or
  `news-digest run`); the kernel drops it when the process ends, so a crash leaves no stale lock. A second start
  gets 409 (`JobError`). Whoever holds the lock knows nothing else runs, so "app restarted" recovery (jobs and runs
  left `running`) happens on app start when the lock is free, and again at every job start. A job that runs in
  `news-digest run` is cancelled there (Ctrl-C or SIGTERM, then a wait of at most 20 s), not from the app. A
  `running` row whose process ended without finishing it (for example a killed `news-digest run`) is marked
  failed as soon as the app sees it while no job runs here and the lock is free. Stopping the app refuses new
  jobs, ends open live logs and cancels the running job before the listeners stop (uvicorn waits for open
  responses). Run ids have minute precision, so a second
  run in the same minute is refused with 409. The event file ends with an `end` line (final status). The SSE
  stream sends each line with `id` = its line number (resume by `Last-Event-ID` or `?after=N`) and ends with an
  `end` event that carries the job state. Every run uses the saved prefs (`window`, `muted_sources`,
  `muted_topics`) and the default model `[text] model`; a window or model chosen on the run page or with
  `--window`/`--model` wins for that run only.
  The schedule prefs default to off (`schedule_enabled`) at 08:00 (`schedule_time`), so a new install never
  spends quota on its own. A `radio` job (T7.1) works on an existing run (`run_id`, with `rewrite_script` or
  `section`) and gets its TTS provider from `JobRunner(tts_provider=...)` in the job thread; it holds the same
  lock and follows the same cancel and `shutdown()` rules (the TTS wait, the stages and the mix check the flag).
  A `source_finder` job (3.8) has no run: its event file is `<data_dir>/finder/<job_id>/events.jsonl`, next to
  the model's `inputs/` and `outputs/`. It holds the same lock, and nothing starts it but a confirmed request.
- `scheduler.py`: one scheduled attempt per day (in `timezone`), whatever its result. A failed scheduled run is not
  retried automatically, so a broken config cannot loop or spend quota on every restart. At the configured time,
  start a digest run if there is no job with `trigger = schedule` today (in `timezone`). A manual run earlier that
  day does not skip the scheduled run. On app start, if the time has passed
  and there is no `trigger = schedule` job today, start one (catch-up, needed on WSL where the distro sleeps). Optionally start the radio job
  right after a successful digest.

### 3.4 Digest pipeline (Option A: the app does the work)

The app does all data work in code. The model only judges and writes JSON, with no tools, in every method.

1. **Fetch** (`fetch.py`, ported from today, and `reddit.py`): RSS/Atom, Hacker News (Algolia), Lobste.rs, and
   Reddit through its official OAuth API, app-only (no MCP; decided 2026-11-28, since the public JSON listing
   was blocked on the owner's machine). Each user registers their own Reddit app ([reddit-setup.md](reddit-setup.md)); the
   app gets a token with the client credentials grant (kept in memory only, for its lifetime) and reads
   `oauth.reddit.com/r/<sub>/top?t=day` with a User-Agent in Reddit's form
   (`<platform>:news-digest:<version> (by /u/<user>)`). Requests are spaced (1 s) and follow the
   `X-Ratelimit-Remaining` and `X-Ratelimit-Reset` headers (wait for a reset that comes within 60 s, else stop).
   Reddit requests never follow redirects (urllib would copy the Authorization header to the new host). Errors of
   one subreddit (403 private or quarantined, 404 banned, another 4xx, a 3xx such as a redirect to the search page,
   an answer that is not a listing) are per-source errors like a failed feed, and the other subreddits go on. A 401
   gets one new token, once per run. Errors of Reddit itself (a refused or broken token, a second 401, a 429, a far
   rate limit reset, a 5xx, a network error) stop Reddit: the posts already read are kept, the other subreddits are
   not asked, and one warning is recorded. A `[reddit]` table without a secret: reddit sources are skipped with
   one warning. No `[reddit]` table: reddit sources are skipped quietly (no digest warning); Settings and `doctor`
   show one note with a link to the setup page instead (owner decision, 2026-11-30). Feed requests (not Reddit) are paced per
   host by `[fetch]` (2.5 s between Google News requests by default, spec section 3): the sources of a paced host
   are fetched one after the other, other hosts in parallel, and a 429 (or a 503 with `Retry-After`) is retried
   once; a paced host that still asks to wait gets no more requests in that run. The waits use an injected
   `sleep` and `clock` (`cancel.wait` in a run, so a cancel ends them). Pinned and NSFW posts are dropped; Reddit
   posts are deduped among themselves only, so each keeps its own thread. Muted sources (and Google News outlets)
   are skipped. Feed items get refs `"1"`, `"2"`, ..., Reddit posts
   `"r1"`, `"r2"`, ... Text is cleaned as today (HTML, control and bidi characters stripped, length caps). Output:
   `raw.json` (times in `timezone`). The step is `fetch_into(cfg, conn, run_dir, window_hours, cancel)`: it
   writes into the run folder that the pipeline made (it never makes run folders or run ids) and returns
   `raw["warnings"]`. A cancel skips the feeds not started yet and stops Reddit; the files are still written and
   the pipeline stops at its next stage.
2. **Context**: the feedback summary (from SQLite), the profile, and the stories shown in the last `history_runs`
   runs (`history.shown_stories`: every story and item of those runs, with the URLs of their refs, the headline
   shown and the source titles of their refs). Only runs with a current `digest.json` (`store.runs.is_current`)
   count.
3. **Cluster** (`pipeline/cluster.py`, no model): the items become stories. Same canonical URL
   (`urls.canonical_url`; an item without a URL never matches by URL), or close titles: lowercase words without
   stop words (English, French, Arabic, and the "Show HN" / "Ask HN" prefixes), a decimal number one word with a
   point ("5,6" and "5.6" both give "5.6"), an English thousands comma read as such ("2,300" is 2300: a comma
   followed by exactly 3 digits; but "5,700 dinars" is 5.7, as Tunisian prices have 3 decimals), a one digit number kept ("Nano Banana 3"), a final Latin "s" folded on
   words of 4 letters or more ("claims" and "claim"), at least 3 shared words; a title of at most 4 such words
   must be fully in the other ("Apple releases iOS update" and "... macOS update" stay two stories), one of 5 or
   6 words may miss one word ("central bank cuts key rate to 7%" and "central bank lowers key interest rate to
   7%" are one story), a longer one needs 80% of the shorter title in the longer one or a Jaccard index of 0.5;
   titles whose numbers differ ("9.1", "9.2"; "5,6 %", "6,5 %") never match (a whole number matches an amount
   with the same whole part, "31" and "31,1 milliards", "$31 billion" and "$31.1 billion"; a decimal with a point
   is an amount when a unit follows or a currency sign is before it, else it is often a version ("iOS 18.2") and never matches a whole number: "Python 3" and "Python 3.14" differ). An item joins a cluster by title only when it is close
   to an item of the cluster and to its first item, so titles do not chain. This first pass is strict on
   purpose: outlets word one story very differently (the live test of 2026-12-08 found the Nvidia export story
   in 5 clusters), so the rank step merges the repeats it sees (step 4).
   A cluster has an id (`cN`), the title of its first item that is not a Reddit post or a Google News item
   (`primary`), the titles of all its items, its sources (`source_names`: one per outlet, names that differ only
   in case, accents or punctuation count once, and the `also_in` of a Google News item, which names other Google
   News feeds and not outlets, is left out), canonical URLs, the area of the `primary` item's source section when
   that is a configured area (else none: the rank step gives one; a broad feed such as a Google News search in
   the money section gave wrong hints when any item's section counted) and the newest time.
   Then the shown stories of step 2 are used. A cluster is dropped when it shares a URL with one, or when each of
   its item titles has the same words as a shown source title of at least 5 words (the same article from another
   link). A short or recurring title ("Coupure d'eau à Tunis") can be a new event, and a cluster with another
   title can carry a follow-up: those are only marked. A kept cluster whose item titles are near a shown story's
   source titles or headline (the same words, or at least 3 shared words that are at least half of the shorter
   title, numbers not different: looser than the clustering rule, since a mark drops nothing) gets
   `"shown": "<that earlier headline>"` in its rank line, so the rank step can keep a follow-up and leave out a
   repeat. Matching on source titles finds repeats when the digest showed a headline in another language (an
   English headline for French sources).
4. **Rank** (task `rank`, `[text.tasks.rank]`, its own model so a user can pick a cheaper one; the example uses
   `google/gemini-3.8-flash`, reasoning minimal, because flash-lite left areas empty and repeated the titles in
   the 2026-12-08 test): input = profile, feedback and one compact line per cluster (`id`, `title`, `area`, main
   `source`, number of distinct `sources`, and `shown` when set; no URL, no description, no article text). The
   prompt gets `per_area` as a maximum, not a target: a story is kept only when its title gives a reason it
   matters to the reader, a quiet area has fewer stories (the 2026-12-08 test filled areas with weak stories
   when the prompt said "aim for"), and an area is never left empty when a clearly relevant story exists. The
   headline and the note may state only what the title and the line say (no invented place, cause or number).
   Output `{"keep": [{"id", "same_as" (ids), "new", "headline", "note", "area", "score" (1 to 5)}]}`: a flat
   list; stories that are not for the reader are left out. `headline` is written in the configured language (at most 100
   characters asked, 140 allowed), `note` says why the story matters to the reader and must not repeat the
   headline. `same_as` lists the other cluster lines of the same story (`[]` when none): a flat list of ids is
   the simplest shape for small models. `new` is what a line marked `shown` adds to the earlier headline (`""`
   otherwise): after the merges, a story whose clusters all have `shown` and whose entries name nothing `new`
   is left out in code with a warning (`rank.shown_repeat`; the 2026-12-08 test kept "Android 18 Beta 1"
   although it was marked), so a repeat needs an explicit reason to come back. A story with a cluster that was
   not shown stays (a follow-up the model listed in the `same_as` of the old line), with that cluster as its
   main one. Rules (`validate.check_rank`): known kept ids, no kept id twice, a
   configured area, a headline and a note with the text rules (no URL, no em dash; note cap 200 characters, the
   prompt asks for 160). On failure, one retry with the error list; then the run fails with a clear message, and
   the raw model output is kept in the run folder. The input is small, so the retry is cheap.
   `same_as` is never an error, so it never costs a retry, and it is untrusted (a title can try to pull other
   stories in, a weak model can join two events). The rule needs no shared words, because outlets word one
   story differently and in other languages (the 2026-12-08 test: a shared word check refused "Windows 11
   updates" into "Patch Tuesday", which then came back as a repeat, and a French and an Arabic title of one
   story): `rank.same_as_links` ignores, with a warning, unknown ids and ids past the first 4 of a list, a
   story joins at most 5 clusters, and the merged story takes its link, title, primary item and area hint from
   its cluster with the most sources (on a tie, the entry's own), so a one-source line cannot take over the
   link of a story that more outlets carry; the other clusters show as "Also" links, so a wrong merge is visible
   on the page. The headline and the note always belong to that main cluster, so a headline written for one
   line is never shown with the link and source name of another: they come from the best entry when its own
   cluster is the main one, else from the main cluster's own entry when the model kept it, else the headline is
   the main cluster's source title, with no note. A `same_as` id that is also kept, or in two lists, is merged
   (`rank.ranked_stories`): lists that share an id join, the story takes the area and score of its best entry
   (highest score, then the first), and the refs, titles, sources and URLs of the other clusters are added
   (`cluster.merge_clusters`). More stories than `per_area` in an area is not an error: the best `per_area` of
   that area are kept with a warning. The cut is per area, never over all areas, so a crowded area cannot take
   the slots of a quiet one (a global cut of the best `per_area` times the areas left 21 of 24 slots filled). When the cluster lines do not fit the step's `max_input_tokens` (minus the prompt,
   profile, feedback and the retry reserve, `collect.input_budget`), the stories with the fewest sources (then
   the oldest) are left out first, with a warning.
5. **Sections** (`pipeline/rank.py`, no model): one per area in config order, the best `per_area` stories each
   (score, then sources, then newest). Each item: the rank headline, the source title (the page shows it as the
   link's tooltip), the source names, the note, the refs (link and time come from the refs).
6. **Read** (`articles.py`, `read_into(run_dir, refs, cancel)`): the articles of the best `read_top` stories of
   all sections (the ref of the title), 6 at a time. `top` in `digest.json` lists those stories. HTML is
   stripped (scripts, styles, navigation, header, footer, aside and forms left out; the text of `<article>`,
   else `<main>`, else the page), each article is capped at 4,000 characters (`ARTICLE_TEXT_CHARS`), and gets an
   `aN` ref in the order asked. Status: `ok`;
   `paywall` (HTTP 402, a page marked `isAccessibleForFree: false`, or a short page that asks to subscribe);
   `failed` (network or HTTP error, blocked by the guard, not HTML or plain text, too large, too slow, or under 80
   characters of text), with one warning each; `feed_only` for Google News items. Only `ok` articles keep text.
   Google News links are opaque IDs that do not redirect to the publisher, so they are not resolved (owner
   decision): the examples use direct publisher feeds where they exist. `stats.articles_read` is recorded. The
   article text is not sent to the rank step; the radio script uses it.
   SSRF guard (feed URLs are untrusted): only http and https on ports 80 and 443; the host is resolved and
   loopback, private, link-local, CGNAT/tailnet (100.64.0.0/10), multicast and reserved addresses are refused (one
   such address is enough to refuse the host; IPv6 site-local and IPv4-compatible `::/96` addresses are refused,
   and IPv4-mapped and NAT64 `64:ff9b::/96` addresses count as the IPv4 inside). The check runs inside the HTTP and
   HTTPS connections, on the addresses they then connect to, so a second DNS answer cannot swap in a private
   address. Redirects are followed by the read step, not by urllib: every hop is checked again; at most 5
   redirects. Proxies from the environment are not used for articles. Caps: 2 MB per page, and one 30 s deadline
   per article for all its hops, from the connect to the end of the body; each socket operation waits at most
   10 s or the time left. At the deadline a timer shuts down the request's socket, which wakes any blocked read
   (TLS handshake, status line, headers, body), so a server that sends a byte now and then stops at the deadline.
   The name lookup has no timeout of its own. The guard is a value (`Guard`, the
   `article_guard` of `default_steps()`): tests pass one that also allows their 127.0.0.1 test server, and the
   production rule (`PUBLIC_WEB`) has no switch to weaken it.
7. **Save**: `digest.json` (version 3, spec 4.2) in the run folder, a run row in SQLite with stats, cost and
   warnings, the `done` event.

`pipeline/digest.py` (`run_digest`) runs these steps and sends `stage`, `detail`, `warning`, `error` and `done`
events. It gets the data steps as functions (`DigestSteps`): `fetch(run_dir, window_hours, cancel)` writes
`raw.json`, `read_articles(run_dir, refs, cancel)` writes `articles.json`, `shown(limit)` and `feedback()` return
the context; each data step returns its warnings (feed errors are read from `raw.json`).
After a fetch that was not cancelled, `run_digest` counts each source it read in the `source_failures` table
(`store/source_failures.py`): a source with an error gets one more failed run in a row, a source read without one
loses its row. The source of an error is the run source whose name starts it (`collect.source_outcomes`): every
feed, paced host and subreddit error is written as `<source name>: <error>`, with the name exactly as in
`sources.json` (only the error part goes through `clean()`).
`default_steps()` builds the real fetch and read steps. A model chosen on the run page applies only to the tasks
that use the `[text]` method and have no model of their own in `[text.tasks.<task>]`; a task with another method
or model keeps its own.

Why this flow (research two-stage-compare-2026-12-08 and v2-compare-2026-12-08): the flow before 0.2 sent a
brief of every item to two model calls (a shortlist, then the whole digest JSON), about 60k input tokens per run,
and the large digest JSON often failed validation with small models, each retry repeating about 30k tokens. Now
the model only scores and annotates and the app does the rest in code: the rank step was about 16k input tokens
in the live test (about 300 lines of about 40 tokens, the profile and the prompt) plus 1k to 2k output, about a
third of the old cost. The old flow and its `shortlist` and `digest` tasks were removed in 0.2.

8. **Radio** (task `radio_script`, `[text.tasks.radio_script]`, the better model): its own job, started by "Make
   radio episode" or by the scheduler after the scheduled digest (`radio_auto` and `[radio] enabled`), with its
   estimate, quota check, "Try again" and "Rewrite script" (3.6). Its plan (`radio.episode.plan_for_run`,
   `radio.script.build_plan`) is intro, one section per area, outro: a `story` line for each top story
   (headline, note, source names from the digest item, and the article text, capped at 2,500 characters, when
   it was read) and an `item` line for the others. The length follows `target_minutes`: `radio.script.
   length_budget` shares the words of the target between the lines (about 25 words per item, the rest per
   story, 60 to 220 words each; when the room is short the items go down to 15 words first) and the prompt
   gets these numbers and their real sum as the length (so it never gives two totals), so the script tells the top stories in
   depth from their article text instead of packing items in lists (the 2026-12-08 test gave 4 of 7 minutes).
   A digest with little news gives a shorter script (the caps stop padding). The estimate before the script
   exists takes the larger of this length and the guess from the plan text. `radio/script.json` keeps the
   `usage` and `model` of the call.

Web search (3.9) uses these seams: search items join the feed items before clustering (`cluster_items` takes
plain item dicts), the read stage adds fallback and context pages and the `extract` step after
`DigestSteps.read_articles`, and the radio plan takes the facts by ref (`radio.episode.article_brief`).

The run page lists the stages (fetch, context, search, cluster, rank, read, save; search only with a backend). The digest page shows the area lists
(with "Also: <source>" links for the other sources of a story); the home page shows "Top stories" (the `top`
list). Settings > AI providers > Writing has a model row per step ("Rank the stories", "Write the radio
script", and "Plan the web searches" and "Pick the key facts of the articles" for the two steps of 3.9). The run
page shows the worst case of the web searches (3.9). `doctor` names the rank model and the search backend.

Runs made before 0.2 (the old flow, `digest.json` version 1 or 2, and an imported archive) stay in the archive
list, but their page only says that an older version of the app made them (`old_digest.html`): showing them
would need the old templates. They are not used as history, and get no radio episode. Their files stay in the
run folder.

#### Cost per stage and `compare-runs`

Every run records the tokens and cost of its model stages (`search_plan`, `rank`, `extract`) and of its web
searches (`web_search`, with the count) in the `done` (or `spent`) event, in the job
log line, and in `digest.json` as `usage_by_stage`. `news-digest compare-runs <run A> <run B>` prints two runs
side by side (tokens and cost per step, with the `radio_script` step from `radio/script.json` and a "with radio"
total, story count, the top stories both runs have, and the section items with the same link, matched by
canonical URL). It is for comparing models, prompts or settings on two runs of the same news. It reads only the
run folders.

A two-stage digest (a cached note per article, then the digest from the notes) was tried in 0.1.3 and removed
after the live comparison of 2026-12-08: it used about 5% more tokens than one digest step, because the brief,
not the articles, is most of the digest input. Migration 0006 drops its cache table.

Run folders (and `runs/`) are made with mode 700.

### 3.5 Text generation interface

```python
def generate(task: str, inputs: dict, cfg: TextConfig,
             on_event: Callable[[dict], None], cancel: threading.Event) -> TextResult
# task: "rank" | "radio_script" | "source_finder"
#   each task = prompts/<task>.md + schemas/<task>.json + validate_<task>(data, inputs)
# TextResult: data (validated dict), usage {input_tokens, output_tokens, cost_usd or None},
#             attempts, raw_path (raw model output saved in the run folder)
# Errors: ConfigError, AuthError, ProviderError(retryable), Timeout, Cancelled, InvalidOutput(errors),
#         OutputCut (an InvalidOutput: the answer was cut at the output token limit)
```

`generate()` is shared code: it builds the prompt, calls the adapter, validates, and retries once. An answer that
is only one Markdown code block (```` ```json ... ``` ````, common with `structured = "none"`) is read without the
fence; text before or after the block still makes it invalid JSON. The retry sends
the same input plus a `<previous_answer_errors>` block with the error list (at most 30 errors), not the previous
answer. An unexpected key error also names the keys that object needs. An invalid answer that the provider cut at
the output token limit (`finish_reason` `length`, `stop_reason` `max_tokens`) is not retried, as the same limit
would cut the retry: `OutputCut` says to raise `max_output_tokens`, and keeps the usage of the call. With
`structured = "none"`, a required key the answer left out is set to null before the check when its schema allows
null (a `detail` event lists them). It writes `inputs/<task>.json` (system prompt and every user input), `outputs/<task>-<attempt>.txt` and
`outputs/<task>-<attempt>.meta.json` (the model asked for, the model the answer named, the usage). The API adapters
return the `model` field of the answer, so a router's fallback model shows in the job log and the `done` event.
Prompts live in `prompts/<task>.md` with `{{areas}}`, `{{per_area}}` and `{{language}}` filled from config, so
no area is written in the prompt files; `prompts/safety.md` holds the safety rule the tasks share. The reader
profile goes in `<reader_profile>`; cluster lines, articles and feedback go in `<untrusted_data>` as JSON
lines with `<`, `>` and `&` escaped, so fetched text cannot close the block. An adapter only turns (system prompt,
user input, JSON schema) into text plus usage:

| Adapter | How it calls the model | Isolation |
|---|---|---|
| `claude_cli` | `claude -p --output-format stream-json --verbose --json-schema ... --tools "" --strict-mcp-config --disallowedTools "mcp__*" --permission-mode dontAsk --no-session-persistence --max-budget-usd <cap> --model <m> --system-prompt-file <task prompt> --max-turns 3 --setting-sources ""`, input on stdin. `--setting-sources ""` keeps the user's CLAUDE.md, memory and hooks out while a subscription login still works; `--safe-mode` is the fallback (confirmed in the T2.2 pre-check with Claude Code 2.1.331). The answer is the `structured_output` field of the `result` event; when it is missing, the result text goes to `generate()`, which retries once and then raises `InvalidOutput`. The call stops (`ConfigError`) when the `init` event lists any tool except `StructuredOutput`. `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_BASE_URL` are removed from its environment, so it always uses the subscription login (owner decision, 2026-11-28); an `apiKeySource` other than "none" in the `init` event gives a warning | empty temp folder as cwd (the system prompt file sits outside it), own process group, no tools, no MCP, no user settings |
| `openai_compat` | `POST {base_url}/chat/completions` with `response_format` json_schema (or json_object, or none) | no `tools` field |
| `anthropic_compat` | `POST {base_url}/v1/messages` with `output_config.format` when supported | no `tools` field |
| `codex_cli` (after MVP, also for the source finder with M12) | `codex exec --sandbox read-only -a never --skip-git-repo-check --ephemeral --json --output-schema ... -C <temp>` with web search off | read-only sandbox, temp folder |

The source finder task (3.8) is the one exception to "no tools": `generate(..., web_search=WebSearch(...))` puts
a `WebSearch` value in the `AdapterRequest`, and only a task marked `web_search=True` may get it (`generate()`
refuses it for any other task). With it, `claude_cli` adds `--tools WebSearch --allowedTools WebSearch` (and
accepts `WebSearch` in the `init` event), `anthropic_compat` adds the `web_search_20250305` server tool, and
`openai_compat` adds OpenRouter's `openrouter:web_search` server tool (OpenRouter only). Without it, every adapter
sends what the table above says. No adapter ever adds file access, fetch or code execution. For the source finder,
`anthropic_compat` runs with `structured = "none"` (web search adds citations, which the API refuses with
`output_config.format`), continues a `pause_turn` with only the searches left, and `openrouter:web_search` gets
`engine: "exa"`, `max_results` and `max_uses`, with `stop_server_tools_when` set to `max_uses` steps (spec section
10: native search ignores `max_uses`, so the engine is never `auto` or `native`). One such call is up to
`max_uses` + 1 model turns, which `finder/estimate.py` counts.

Schemas use only the subset every provider accepts (types, enum, required, `additionalProperties: false`, nullable
via `anyOf` with null). Lengths and counts are checked in app code.

A "Test" button per method never calls a model and never uses quota: `claude auth status`, `codex login status`,
OpenRouter `GET /api/v1/key`, Anthropic `GET /v1/models` (needs the key), Gemini `GET v1beta/models/<model>`. For
other OpenAI-compatible servers, `GET {base_url}/models` with the key; when a key is set, a second `GET /models`
without it shows whether the server checks keys: a 401 or 403 there means the key was accepted (9router with
`REQUIRE_API_KEY`), an answer means the server may ignore keys, and the page says "key not checked".

The model lists (spec section 3, "Model lists"; `model_lists.py`) use the same transport, key rules and redaction
as these checks: OpenRouter `GET /models` (text) and `GET /models?output_modalities=speech` (TTS), other
OpenAI-compatible servers `GET /models`, Anthropic `GET /v1/models` with paging, Gemini `GET v1beta/models` with
paging, kept when a model has both `generateContent` and `countTokens`. `claude_cli` has no list: its choices are
the CLI aliases, and the `detail` event of each call's `init` event carries `requested_model` and
`resolved_model`, so Settings can show what an alias meant in the last run. A `ModelLists` object in the web app
keeps each list 10 minutes per provider target; doctor fetches each distinct target once.

The API adapters (`textgen/openai_compat.py`, `textgen/anthropic_compat.py`, shared code in `textgen/http_api.py`)
use the standard library (`http.client`), no HTTP package. A request runs in a helper thread
(`http_bounded.py`, shared with the TTS client), so cancel and the total `timeout_s` stop the wait at once (the
socket is then shut down), and the answer is read up to 16 MB. The helper connects first and sends the request
only if the caller is still waiting, so a cancel during connect spends no quota. The body has only
`model`, the messages, the output token limit (the task's `max_output_tokens`) and the structured setting. The
limit goes under `[text] token_param` for `openai_compat`: `max_tokens` (default) or `max_completion_tokens`
(OpenAI reasoning models refuse `max_tokens`); `anthropic_compat` always sends `max_tokens`. An optional
`reasoning` line (`[text]` or a task; `none`, `minimal`, `low`, `medium`, `high`) adds the server's own reasoning field, picked
by the `base_url` host (`config.REASONING_FORMATS`): OpenRouter gets its unified `reasoning: {"effort": <level>}`,
OpenAI and Google's OpenAI compatibility layer get `reasoning_effort: <level>`, and `anthropic_compat` gets the
Messages API effort, `output_config: {effort: <level>}` next to the format (`low`, `medium` or `high`,
`config.ANTHROPIC_EFFORTS`; the app sends only the effort, never a thinking setting, so `none` and `minimal` are a
config error). Without
the line no reasoning key is sent. The config check refuses the line for any other `openai_compat` server (9router
and local servers: their field is not known, and a guess could be refused or ignored) and the CLI methods; a task
that inherits from `[text]` a level its provider cannot send does not send it, with a config warning. The Claude
thinking is hidden but counts against `max_tokens` (a Haiku rank wrote about 10k output tokens for 1.5k of answer),
so `anthropic_compat` needs a high `max_output_tokens`: when no table writes one, `config.default_max_output_tokens`
gives `anthropic_compat` 32000 instead of 8000 (`TextConfig.max_output_set` tells a step whether its `[text]` value
was written or is the default, so it takes its own method's default). Not every model
takes every level: OpenRouter models with mandatory reasoning, Gemini 3 and newer and some OpenAI models refuse
`none`, so `minimal` is the lowest level for them (Gemini maps it to its own lowest thinking level); the provider's
error names a refused level. The structured setting is `response_format` for `openai_compat`,
`output_config.format` for `anthropic_compat` (`structured = "none"` drops it; `json_object` is refused for
`anthropic_compat`). The key comes from the variable in `api_key_env` when it is set, else from `api_key_file`; with
neither, no key header is sent (local servers). A key must be printable ASCII without spaces, else a
`ConfigError` names the variable or file (never the value). Errors: 401 and 403 give `AuthError`; 408, 409, 425,
429 and every status from 500 up give a retryable `ProviderError`; other 4xx a `ProviderError` that is not
retryable; network errors are retryable, a request that `http.client` refuses is not. The key (also in its escaped
forms) is removed from every provider and network message. A `length` or `max_tokens` stop gives a warning event and
the text goes on to validation; an empty answer at that limit is a `ProviderError` that says to raise
`max_output_tokens`. OpenRouter's `usage.cost` is kept as `cost_usd`. Otherwise, when `[text.prices]` is set for
the model of the request, `cost_usd` = tokens times those prices (Anthropic cache tokens are priced as input, so
that cost is approximate: cache writes cost more and cache reads less than input); else `None`, and the digest's `done` event and log line say "cost unknown (no
[text.prices])". `claude_cli` keeps the cost it reports. Prices checked over 60 days ago give a run warning. The
"Test" checks are `check_connection(cfg)` in each module: they never call a model and wait at most 30 seconds.

A retryable provider error (a rate limit (HTTP 429), a busy or failing server (408, 409, 425, 5xx), a network
error, or a failed `claude` run) is retried with the same input, at most 2 times per task, after a wait: the `Retry-After` of the answer when given, else 5 s then
15 s, never more than 60 s. The wait stops at once when the job is cancelled, and each retry is a warning line in
the job log. When the retries run out on an HTTP 429 from a model id ending in `:free`, the error adds a hint:
free models are rate limited upstream, so try again later or pick a paid model.

A failed call can still have been billed (a `claude` run that fails after its turns, a paused search whose
continuation fails): the adapter puts that usage on the error, and `generate()` adds it to the task's usage.

API methods have no spend cap like `--max-budget-usd`. The usual worst case per run is 2 tasks of at most 2 calls
each (1 retry for invalid output), times `max_input_tokens` and `max_output_tokens`. The provider retries raise
the bound to 4 calls per task; those failed calls are usually not billed but may be, so the settings page shows
both: "about $0.30 (4 calls, 432,000 tokens); up to $0.59 (8 calls) if the provider fails and the retries run".

### 3.6 Radio pipeline

Target recipe (decided by the owner: one TTS request per section, confirmed by one live test first):

1. **Script** (task `radio_script`): input is the digest text (refs removed). Output: ordered sections, each with
   lines of text (speaker field kept for later two-anchor use; MVP uses one voice). Language from config (the owner's setup:
   Modern Standard Arabic with full diacritics, Tunisian month names, numbers as words).
2. **Check**: expected sections in order, no digits (`0-9`, `٠-٩`), diacritics coverage over a threshold for Arabic,
   each section under the TTS input limit.
3. **TTS per section**: for each section, `validate()` (Gemini: countTokens on the exact body), check the local
   daily quota counter for all sections before the first request, then synthesize. Results are cached by hash.
   With `[tts.fallback]`, a 429 or a server error of the main provider moves that section and the rest of the job
   to the fallback provider (spec section 7, step 5); each section records the provider and model that made it.
   A radio job reuses `radio/script.json` when it exists, so "Try again" only synthesizes the sections that are
   missing. A new script needs the separate "Rewrite script" action, whose estimate warns that every section will be
   synthesized again. The number of sections is capped by `[radio] max_sections` (default 7, like the prototype).
4. **Join** (`assemble.py`): concatenate the section WAVs with 2.0 s of silence between them. Section start times
   are known exactly (no whisper).
5. **Mix** (`mix.py`, ported from the prototype's `mix_radio.py`): music full for a 5 s intro, ducks before the first
   word, -20 dB under speech, -11 dB in pauses of 0.5 s or more, -4 dB in section breaks, 4 s of music after the last
   word and a 3 s fade, loop with a 2 s crossfade, -16 LUFS, true peak -1.5 dB, MP3 192k. It takes the known section
   starts instead of detecting them. `soundfile` is dropped (stdlib `wave` or a pipe to ffmpeg).
6. **Save**: `episode.mp3` with an ID3 comment that credits the music, and `episode.json` (sections with the
   provider and model of each, start times, provider and fallback, voice, cost, music credit).

The M0.5 live test confirmed this recipe (owner decision, 2026-11-28), so the whisper fallback is not built. The test also
showed that a TTS model can skip text and still report success, so step 3 includes the dropped text check of
[spec.md section 7](spec.md#7-radio-pipeline-detail), step 5.

### 3.7 TTS interface

```python
@dataclass
class TtsRequest:
    sections: list[str]   # verbatim text per section
    language: str         # BCP 47, e.g. "ar"
    voice: str            # "Aoede"
    style: str = ""       # Gemini speechMetadata.style, OpenAI-compatible "instructions"
    model: str = ""
    section_ids: list[str] = []   # optional, file names "<n>-<id>.wav"

class TtsProvider(Protocol):
    def validate(self, req) -> None: ...           # never spends quota
    def estimate(self, req, skip_cache=frozenset()) -> Estimate: ...  # requests, audio seconds, cost USD, quota left
    def synthesize(self, req, out_dir, cancel, *, job_id=None, skip_cache=frozenset()) -> TtsResult: ...
# TtsResult: wav paths (24 kHz mono 16-bit), section durations and speech spans, usage, cost_usd, request ids,
#            dropped (sections flagged by the dropped text check)
# Errors: ConfigError, RequestRejected (do not retry), QuotaExceeded (do not retry; scope local, day, minute,
#         credits or unknown), ProviderError (do not auto-retry: the attempt may have counted), BadAudio, Cancelled
```

Every adapter builds on `engine.SectionTts`, which holds the shared rules, so an adapter only builds, checks and sends
one request. `SectionResult` also names the `provider` and `model` that made the section.

**Fallback** (`[tts.fallback]`): `tts.create_provider` builds the fallback adapter first (the same factory, with its
own key, cache key, counter, spacing and prices) and gives it to the main adapter as `SectionTts.fallback`
(`engine.Fallback`: the adapter plus its voice and style). The switch lives in `SectionTts.synthesize`, not in the
radio job, so the rules stay in one place:

- Plan: sections in the cache (main key first, then the fallback key) cost nothing. The main local count takes the
  first sections it has room for; the rest go to the fallback, whose local count must have room for them. Every
  section is built and checked (`_check`) by the provider that will send it, before the first request.
- Switch: `QuotaExceeded` or `ProviderError` from the main provider (in `_check` or `_send`) moves that section and
  all later ones to the fallback. The remaining sections are built and checked with the fallback, its count is
  checked, and the failed section is sent once to the fallback. `RequestRejected`, `ConfigError`, `BadAudio` and
  `Cancelled` never switch. There is no switch back in the same job, and nothing is retried on the same provider.
- Each attempt is written to the counter of the provider that sends it (`tts_usage` rows carry the provider and
  model), so the two daily counts stay apart, and spacing uses each provider's own `min_interval_s`.
- `estimate()` adds `Estimate.fallback`: provider, model, its quota status and the worst-case cost (every section
  that needs a request priced with `[tts.fallback.prices]`). `fits_quota` uses both counts together.

In the job log, a detail line says when the job switches to the fallback and why, before the first fallback
request. `skip_cache` is for "Regenerate section". `estimate()` is local (no network): it uses factors measured on
the approved Arabic episode (0.053 s of audio and 0.55 input tokens per character, 25 audio tokens per second).

| Adapter | Endpoint | Validation | Notes |
|---|---|---|---|
| `gemini` | `POST v1beta/models/<model>:generateContent`, key in `x-goog-api-key` | `countTokens` with the same body | default `gemini-3.8-flash-tts`, Aoede, style "news broadcast". Free tier 10 requests/day, reset at midnight Pacific |
| `openai_compat` | `POST {base_url}/audio/speech` | local checks (length, non-empty voice) | mainly OpenRouter (serves the same Gemini model). OpenAI's own TTS models shut down on 6 Jan 2027 |

The "Test" check is `tts/connection.py` `check_connection(cfg.tts)` (and `check_connection(cfg.tts.fallback)` for
the fallback, the Settings "Test" of the "Backup voice" block and a `doctor` line): one GET with the key in a header, never
countTokens or generateContent, and it never writes to `tts_usage` or touches the quota counter. Gemini: `GET
{base_url}/models/<model>` (checks the key and the model name). `openai_compat`: OpenRouter `GET {base_url}/key`;
other servers `GET {base_url}/models` ("key not checked"). The key is removed from every message, and a network
error is not chained into the raised error. A TTS key must be printable ASCII without spaces (else a `ConfigError` names the file
or variable, never the value), and a header or URL that `http.client` refuses becomes a `TransportError` without
the value. The TTS HTTP client (`tts/http.py`) sends with the same `http_bounded.py` as the text client: the
timeout of a call (300 s for a section, 60 s for countTokens, 30 s for a check) is a total deadline, not a
per-read timeout, so a server that sends a byte now and then cannot hold a run. It reads at most 64 MB, error
bodies too (Gemini's longest answer, about 11 minutes of base64 PCM, is about 42 MB). Over the deadline or the
cap is a `TransportError`. Like the text client it does not use an HTTP proxy from the environment.

Rules in the TTS layer, not the UI: a local daily counter per provider and model (so the main provider and the
fallback each have their own) that counts every attempt (failures too;
a 429 whose error details name a per-day quota sets that day's counter to the cap, while a per-minute 429 stops the
job with "try again in a minute"; section requests are spaced by `[tts] min_interval_s` (default 30 s for gemini, 0 for openai_compat), counted from the last attempt in `tts_usage`, so a
"Try again" right after a job also waits; and the UI calls the number "local count" because
other use of the same key is not seen), no automatic retry, a cost estimate before every job, prices in config with a "checked on" date.

### 3.8 Source finder (W11)

Spec section 10 has the rules. The flow of one job (`finder/job.py`, `run_finder`):

1. **Context**: the profile, `[digest] areas`, the sections and source URLs of `sources.json`, and every URL in
   `source_proposals` that is pending, accepted or rejected (so they are not asked for again).
2. **Search**: the `source_finder` task with `[source_finder]` (`cfg.source_finder.text`, a `TextConfig`) and
   `web_search`, through `generate()` (one retry on invalid output). Inputs and outputs go to
   `<data_dir>/finder/<job_id>/`.
3. **Check** (`finder/check.py`): each candidate in turn, without a model: known URL, then a GET through
   `articles.guarded_transport(PUBLIC_WEB)` with `articles.get_page` (every hop checked, 30 s, 5 MB), paced per
   host with `fetch.HostGate` and `fetch.send_with_retry`, parsed with `fetch.parse_rss`, then the recent items,
   paywall and duplicate rules. The guard is a value, so tests pass one that allows their 127.0.0.1 server.
4. **Save** (`finder/proposals.py`): one row per candidate in `source_proposals` (migration 0003): `proposed`
   or `failed` with the reason. A URL that was `rejected` or is `proposed` or `accepted` is never stored twice.

The pages: Settings > Sources lists the pending proposals; Accept (`finder/sources_edit.py`) adds the feed to
`sources.json` after `parse_sources` passes and writes it with a temp file and rename; Reject marks the row.
"Find sources" opens a confirm page with the worst case (`finder/estimate.py`, no network call), and the job API
refuses a source finder job without `confirm: true`.

### 3.9 Web search in a digest run (phase 2)

Spec section 11 has the rules; decision D12 and the backend research are in the notes repo. The parts:

- `search/base.py`: `Backend.search(query, since=, max_results=, cancel=)` returns a `SearchResult` (hits: URL,
  title, publish time or None, snippet; `Usage` with the searches billed and the cost). `SearchBudget` wraps a
  backend for one run: per-use caps (`news`, `fallback`, `context`) inside `max_searches`, counted before each
  call; a `SearchError` is a warning and no hits, so search never fails a run; the log of queries goes to
  `digest.json`. `clean_hits` treats results like feed items (`fetch.clean`, `safe_url`, caps, repeats dropped).
  `parse_age` reads "11 days ago", "April 30, 2025" or ISO times.
- Backends: `exa.ExaSearch` (`POST /search`, `category: news`, `startPublishedDate`, `x-api-key`; no `contents`:
  the app reads pages itself), `openrouter.OpenRouterSearch` (Chat Completions with only `openrouter:web_search`,
  engine `exa`, `max_uses` 1, hits from the `url_citation` annotations), `anthropic.AnthropicSearch` (Messages with
  only `web_search_20250305`, `max_uses` 1, hits from the `web_search_result` blocks, `page_age` as the time). The
  model's text is never used; the query goes to it as one escaped JSON line. All share the `textgen.http_api`
  transport, key loading (`load_key` reads the `[search]` key fields) and redaction. `search.backend_for(cfg)`
  picks one (None when off). `fake.FakeSearch` for tests.
- `search/estimate.py`: the worst case of a run (searches and cost), shown on the run page, at
  `GET /api/search/estimate`, in the Web search card and by `doctor`.
- Settings > AI providers > Web search (`providers.SEARCH_SECTIONS`, job `search`): the Provider choice is the
  backend (Off, Exa, OpenRouter, Anthropic; `[search] backend`, each with its own fixed address, so a backend
  change drops the saved key as any server change does), then the model (OpenRouter and Anthropic), the key and
  the budget; results per search, price, country, blocked sites, server URL and timeout are under Advanced, and
  `[search.prices]` in the prices fold. Its free Test (`settings.ProviderChecks.search`) makes no search: OpenRouter
  `GET /key`, Anthropic `GET /v1/models`, Exa only reads the key (Exa has no free check).
- `pipeline/web.py`: `plan_queries` (one query per area from the `search_plan` answer), `news_items` (hits to
  `sN` items, dated by the backend or by the page: `articles.read_page` and `articles.published_time`, through the
  SSRF guard), `fallback_pages` and `context_pages` (pages of other outlets added to an article as `more`),
  `extract_inputs` and `apply_facts` (the `extract` step's facts on the articles; added pages that are not the same
  story are dropped).
- `pipeline/digest.py`: `DigestSteps` has `search` (the backend), `read_page` (one guarded page) and `muted` (the
  muted sources); `default_steps` builds them from the config. The `search` stage runs after `context` (it needs
  the profile and the muted topics); the read stage runs fallback, context and `extract` after `read_articles`.
  The usage of the searches is added to the run's usage, cost and `usage_by_stage` (`web_search`).
- Tasks: `search_plan` (profile, areas, date, muted topics to at most one query per area; `validate.
  check_search_plan`) and `extract` (stories and pages as untrusted data lines, no profile, to facts per page and
  `same_story`; `validate.check_extract`). Both are `TEXT_TASKS`, so `[text.tasks.search_plan]` and
  `[text.tasks.extract]` can give them a small model.

Why not the model's own browsing: the app keeps every fetch behind its SSRF guard and every result in its own
cleaning, and the backends with a date filter (Exa) or dates (Anthropic `page_age`) are checked in code. Claude
Code's WebFetch works the same way (fetch locally, then a small model reads the page), so does the extract step.
The source finder keeps its own model-driven search (3.8) for now: it lets the model search several times in one
call, which the one-search-per-call interface here does not need.

## 4. Storage

All user data lives in two places:

```
~/.config/news-digest/config.toml      # settings and provider config (no secrets: key file paths or saved key names)
~/.config/news-digest/master.key       # master key of the saved keys (made on the first save, mode 600)
~/.local/share/news-digest/            # data_dir (configurable)
  app.db                               # SQLite, WAL mode
  keys.json                            # saved provider keys, encrypted (AES-256-GCM), mode 600
  finder/<job_id>/                     # source finder jobs: events.jsonl, inputs/, outputs/
  profile.md                           # the reader profile (editable in the app)
  sources.json                         # feeds (editable in the app)
  runs/<run_id>/                       # run_id = YYYY-MM-DD-HHMM in the configured time zone
    raw.json  articles.json  inputs/  outputs/  digest.json
    jobs/<job_id>.jsonl                # one event file per job (digest, radio, retries)
    radio/ script.json  sections/*.wav  voice.wav  episode.mp3  episode.json
  cache/tts/<hash>.wav                 # TTS cache, pruned after [radio] cache_days
  .lock                                # lock for `news-digest run`
```

SQLite tables: `runs`, `jobs`, `feedback`, `tts_usage` (quota counter), `prefs` (settings edited in the app),
`source_failures` (sources that failed in the last runs in a row), `source_proposals` (source finder). Full
definitions are in [spec.md, section 4](spec.md#4-data-model). Run artifacts and audio are never stored in the
database. Backup is one copy of the two folders.

## 5. Configuration and secrets

- `config.toml` is written by `init` and by hand (with `examples/config.example.toml` as the start). It holds
  providers, paths, server and auth settings. The provider tables (`[text]`, `[text.prices]`,
  `[text.tasks.<task>]`, `[tts]`, `[tts.prices]`, `[tts.fallback]`, `[tts.fallback.prices]`) can also be edited in
  Settings (spec section 3, "Edited in
  Settings"), with a "Test" button per provider. `[server]` and `data_dir` stay file-only (shown read-only):
  they decide who can reach the app and where it writes.
- Each provider block has a write-only "API key" field, next to the key file path and the key environment variable
  name. A typed key is saved encrypted (see "Saved keys" below), never in config.toml, and never shown again: the
  page says only that a key is saved and for which server, with "Remove". A refused form drops the typed key. The
  form never opens a key file: it only checks that the file exists and its mode, and warns next to the field when
  the file is missing or group or others can read it. A value that looks like a key in any other field is refused
  by the config rules (the error names the key, never the value), and such a value is not shown back in the
  refused form.
- **Saved keys** (`news_digest/keystore.py`): `keys.json` in the data folder holds one entry per name: the id of
  the master key that encrypted it, a random 12-byte nonce (new for every write), the AES-256-GCM ciphertext, the
  server it was saved for (`scheme://host:port`) and the date. The name, the server and the format version are the
  associated data, so an entry copied to another name or edited to another server does not decrypt. config.toml
  names the entry with `api_key_name` (Settings uses the block id: `text`, `tts`, `tts.fallback`,
  `source_finder`, `text.tasks.<task>`). A table may set `api_key_name` or `api_key_file`, not both. A key is
  read only for the server it was saved for: a table whose `base_url` (for a task: its own, else the one of
  `[text]`; for gemini TTS: the Gemini URL) is another server gets an error, never the key. A save that changes a
  block's server without a new key removes the block's saved key; another provider or server empties it.
- **Master key**: `NEWS_DIGEST_MASTER_KEY` (the key text), else the file named by `NEWS_DIGEST_MASTER_KEY_FILE`,
  else `master.key` in `NEWS_DIGEST_MASTER_KEY_DIR` (the image sets `/keys`, its own volume), else `master.key`
  next to config.toml. The first save creates it (a temp file of mode 600, then a hard link, so two processes cannot
  both make one; folder 700), but never while `keys.json` holds entries: a new master key would orphan them, so the
  save is refused with "restore the master key, or remove keys.json". A hosted install (Option B) must refuse this
  auto-create and require a secret or the variable. A file named by the
  variable is never created (it is often a read-only secret). The file holds lines `nd-mk1:<id>:<32 bytes,
  base64url>`: the first encrypts, the others only decrypt. `news-digest keys rotate --new` adds a new first line,
  encrypts every entry again and drops the old lines; `keys rotate` alone re-encrypts with the first key (for a
  key in the variable: put the new key first, restart, rotate). `keys list` shows names, servers, ids and dates,
  never values. `rotate` holds the store lock from start to end (a save loads the master keys under the same lock),
  and every step replaces one file, with the old master keys kept until the last step, so a crash leaves the store
  readable. `doctor` decrypts each named key (the value is dropped), names the master key source, and warns when the
  master key is in the data folder or readable by group or others; Settings > AI providers shows the same warning and,
  per block, a saved key that the current master key cannot read.
- **Limit**: encryption at rest protects copies of the data folder (backups, a leaked volume or disk image) as long
  as the master key is not copied with it. It does not protect against someone who controls the running app or
  the account it runs as: the app must decrypt the keys to use them.
- Preferences the user changes often (window, muted topics and sources, schedule time, radio on/off) are edited in
  the app and stored in the `prefs` table.
- Secrets: config holds a saved key name (`api_key_name`) or an `api_key_file` path (default convention
  `~/.config/<service>/api-key`, mode 600). An environment variable named in `api_key_env` may override (useful for
  CI). Order: `api_key_env` when set and not empty, then the saved key, then the key file. The app refuses to start
  if a key value appears in config. It warns when a key file is readable by group or others. Keys go only in request headers, never
  in URLs, logs, run files, events or pages. Error messages from providers are logged without request headers.
- Agent CLIs (`claude`, `codex`) use their own login. The app never stores Claude or ChatGPT tokens.

## 6. Install and run (for a friend)

```
curl -LsSf https://astral.sh/uv/install.sh | sh          # once
uv tool install "news-digest[radio] @ git+https://github.com/daliovic/news-digest"  # [radio] adds numpy; ffmpeg comes from the OS
news-digest init                                           # writes config.toml and copies the example profile/sources
news-digest doctor                                         # checks Python, ffmpeg, logins, keys, data folder, ports
news-digest serve                                          # http://127.0.0.1:8765
news-digest install-service                                # optional: systemd user unit + loginctl enable-linger note
```

- `init [--examples generic|tunisia]` (asked in a terminal, where Enter or end of input picks generic; without a
  terminal, generic): writes the config from `examples/config.example.toml`,
  then copies `profile.example.md` and `sources.example.json` (or the `*.tunisia.*` pair) into the data folder of
  that config as `profile.md` and `sources.json`. It never overwrites a file; existing ones are kept and listed.
  In the written config only a few keys change (comments are kept): `timezone` becomes the system time zone. The
  example config is the generic one (radio off, in English with `plain`; 2026-11-29), and the Tunisia choice
  sets `[radio] enabled = true`, `language = "ar"` and `script_rules = "msa-tunisia"`. Its `[text]` is
  OpenRouter (`openai_compat`) with a key file and no model: the setup page asks for the key and a model, and
  until a model is set `doctor` fails on it and a digest job is refused (an API method never gets the default
  Claude Code alias; 2026-12-01).
- `doctor` writes nothing and uses no quota: Python, uv, ffmpeg and numpy (when radio is on), the config and its
  warnings, key files (present and not empty; the value is never shown), the data folder, profile (names every
  area of `[digest] areas`) and sources, the free check of each text method (`claude auth status`, or the API
  adapters' `check_connection`), the free TTS check (`tts.connection.check_connection`, when radio is on), Tailscale
  in tailscale mode, and whether the ports are free. It exits with 1 when a check fails.
- `install-service [--name UNIT] [--yes] [--enable]`: prints the unit
  (`~/.config/systemd/user/news-digest-app.service` by default) and writes it only with `--yes`, never over an
  existing file. The unit runs `<this python> -m news_digest --config <absolute path> serve`, with
  `Environment="PATH=<PATH at install time>"` (the systemd user manager's own PATH has no `~/.local/bin`, so it
  would not find `claude`). A key named by `api_key_env` or `client_secret_env` gives a warning: the service does
  not see shell variables, so use the key file or an `EnvironmentFile=` line. `--enable` (with `--yes`) also runs
  `systemctl --user daemon-reload` and `enable --now`, and is refused while `[server] port` (or `local_port` in
  tailscale mode) is in use, with a free port to use instead; the dry run warns about it too. Without `--enable`
  the commands are printed, with the `loginctl enable-linger $USER` note. The name `news-digest.service` is refused:
  it belongs to the old app. `init` also prints a free port when the configured one is in use.
- The wheel carries `examples/` as `news_digest/examples` (hatch `force-include`); a source checkout uses the
  repo's `examples/`.

- Needs on the host: Python 3.12+ (uv installs it), ffmpeg for radio, and either a logged-in `claude`/`codex` CLI or
  an API key file.
- Phone access: `tailscale serve --bg <port>` (for example 8765) (HTTP proxy, so Tailscale adds identity headers), plus
  `[server] remote_access = "tailscale"` and `allowed_logins` in config.
- macOS: `news-digest serve` in a terminal (launchd later). Windows: through WSL with systemd.
- Upgrade: `uv tool upgrade news-digest`. Data and config are outside the install, so upgrades never touch them.

### 6.1 Docker (the server path)

uv stays the path for a laptop or WSL (and for `claude_cli` and `codex_cli`). On a server the main path is the
Docker image ([docs/docker.md](docker.md)):

- `Dockerfile`, two stages: uv builds `/app/.venv` from `uv.lock` (`--no-dev --extra radio --no-editable`, so the
  wheel carries the examples and the music inside the package), then `python:3.12-slim` gets that environment,
  ffmpeg and the user `app` (uid and gid 10001). `.dockerignore` lets in only what the build needs (no config,
  data, keys, `.git` or tests).
- One volume `/data`: the config (`/data/config.toml`, named by `NEWS_DIGEST_CONFIG` in the image) and `data_dir`.
  `NEWS_DIGEST_CONTAINER=1` tells doctor it runs in the image.
- Entry point `python -m news_digest.container`, default command `serve`. When the config does not exist it first
  runs `news-digest init --docker`: the usual init, plus `data_dir` = the config's folder, `remote_access =
  "login"` and `bind = "0.0.0.0"`; the time zone comes from `TZ` and the example set from `--examples`, then
  `NEWS_DIGEST_EXAMPLES`, then `generic`. It never overwrites a file and prints the next steps (first admin,
  `hosts`, `trusted_proxies`, an API method and key files).
- `HEALTHCHECK` calls `GET /healthz` on `127.0.0.1:8765`, so the container keeps `[server] port = 8765`.
- Keys: saved in Settings (encrypted in `/data/keys.json`), files in a folder mounted read only at `/run/secrets`
  (`api_key_file`), or `api_key_env` with an env file. Never in `compose.yaml` or the image. The master key of the
  saved keys is `/keys/master.key` (its own volume) unless `NEWS_DIGEST_MASTER_KEY_FILE` names a secret (docs/docker.md, "Master
  key"); doctor warns while it is in `/data`.
- `compose.yaml`: one service, the volume, the port on `127.0.0.1` only, `restart: unless-stopped`, `init: true`.
- Not supported in the image: `claude_cli` and `codex_cli` (their CLIs and logins are not in it). Doctor fails
  `[text]` with these methods in the image and warns for `[source_finder]`.
- Login mode is used in every container setup, also behind a Tailscale sidecar: the identity header rule of
  `remote_access = "tailscale"` needs `tailscaled` on the same machine, which is the uv install.
- CI (`.github/workflows/docker.yml`): every pull request that is not a draft builds the image (linux/amd64, not pushed) and runs
  `scripts/docker-smoke.sh` (first start, `/healthz`, the login page, `user add`, `doctor` must not crash, data
  kept over a new container). A `v<version>` tag that matches `__version__` (PEP 440) pushes
  `ghcr.io/<owner>/news-digest:<version>` for linux/amd64 and linux/arm64 (QEMU), and `:latest` only for a final
  release (no dev, a, b, rc or post part; `scripts/release_tags.py`). The GHCR package starts private: the owner
  makes it public once after the first push.

## 7. Security

Model: one install per friend, single user. Modes "off" and "tailscale" have no accounts and no passwords. Mode
"login" (a self-hosted copy behind a reverse proxy, for example Docker on a VPS) has the app's own login, with a
data model ready for many users (Option B).

- **Network**: in "off" and "tailscale" modes, listen on 127.0.0.1 only, never 0.0.0.0. `[server] bind` may name
  another address (like `0.0.0.0` inside a container) only with `remote_access = "login"`; any other mode gets a
  config error. Login mode has one listener (`port` on `bind`); `local_port` is not used. No Tailscale Funnel.
- **Host allowlist** (against DNS rebinding): every request, GET included, must have a `Host` in the allowlist:
  `127.0.0.1:<port>`, `localhost:<port>`, and in tailscale mode the MagicDNS name of this machine with the
  port(s) that `tailscale serve status --json` shows for it (for example `name:10000`, or no port for 443). Extra
  entries come from `[server] hosts` as `name[:port]`. Any other `Host` gets 403. Without this, a hostile site could rebind its domain to
  127.0.0.1, read the token and pass the Origin check.
- **Remote access** (`remote_access = "tailscale"`): the main port (`port`, the one `tailscale serve` points to)
  requires `Tailscale-User-Login` with a login in `allowed_logins` (default: the tailnet owner, detected as today)
  on every request. Requests without the header are refused, so a TCP forward cannot open the app to the whole
  tailnet. A second listener on `local_port` (default `port + 1`, 127.0.0.1 only, never given to Tailscale) serves
  the browser on the same machine without the header. If `allowed_logins` is empty and the owner cannot be detected
  (Tailscale not running), the app refuses to start with a clear error. Tagged devices get no identity headers and
  are refused; the docs say so. With `remote_access = "off"` (default) there is one local listener, and any request
  that carries Tailscale headers is refused. In tailscale mode the app is opened through the HTTPS MagicDNS name,
  not a Tailscale IP with a TCP forward.
- **Login mode** (`remote_access = "login"`, `news_digest/accounts.py` and `web/auth.py`):
  - Accounts in SQLite `accounts.db` (today in `data_dir`; `accounts_db_path` is the one place that decides it, so
    Option B can move it to a server folder). Tables: `users` (email, argon2id hash, role `admin|user`, status
    `active|disabled`), `identities` (user, provider, subject; only `password` today, room for OAuth), `sessions`
    (SHA-256 of the cookie token, SHA-256 of the write token, created, expires, last seen, last password entry,
    user agent), `invites` (table only: no UI yet). Numbered migrations like `app.db`. The file is mode 600.
  - Passwords: argon2id with the argon2-cffi defaults, at least 10 characters. An old hash is replaced at the next
    good login when the parameters change. Accounts are made only with `news-digest user add` (the password is
    asked twice without echo, never an argument); `user passwd`, `list`, `disable`, `enable` and `sessions
    --revoke-all` manage them. A disabled user cannot log in and loses every session.
  - Session cookie: `__Host-nd_session` with `HttpOnly`, `Secure`, `SameSite=Lax`, `Path=/`, 30 days, rolling
    (a used session moves its end forward, at most once per 5 minutes, and the cookie is sent again). With
    `secure_cookies = false` (local HTTP tests only; doctor warns) it is `nd_session` without `Secure`. A new
    login ends the old session of that browser. Logout deletes the session row.
  - Every request but `/login`, `/healthz`, `/manifest.webmanifest` and `/static/` needs a valid session of an
    active user: a page (GET or HEAD outside `/api/`) is sent to `/login?next=<path>`, anything else gets 401.
    `next` is used only when it is a local path. The login page and error pages without a session show nothing
    of the app (no menu, no areas).
  - Login failures are counted per client IP and per submitted email: 5 in 15 minutes, then every try for that
    IP or email gets 429 with `Retry-After` until the oldest failure is 15 minutes old, even with the right
    password. Unknown email, wrong password and disabled user give the same text and take about the same time.
    The password change and the confirm step count failures the same way. A try is counted when it starts,
    before the password check, and a good password clears the count, so parallel tries cannot all pass before
    one is counted. The count is in memory (one process): anyone who knows an email can keep that account locked
    (by design); waiting 15 minutes or restarting the app ends it.
  - Client IP: the socket peer. `X-Forwarded-For` is read only when the peer is in `[server] trusted_proxies`, and
    then the client is the last address in it that is not a trusted proxy (a client cannot add a fake one in
    front). uvicorn's own proxy header handling stays off.
  - Tailscale headers are ignored in login mode (neither needed nor refused), so a Tailscale sidecar can sit in
    front.
- **Writes**: per-start token in pages, checked on every write (every method other than GET and HEAD); `Origin`
  must be present on every write and equal to the request's `Host`, which is itself in the allowlist (today a
  missing Origin passes); `X-Frame-Options: DENY`, a strict Content-Security-Policy (no
  inline scripts; `default-src 'none'`, so the web app manifest needs `manifest-src 'self'`), and `Referrer-Policy: same-origin` (kept from today).
  In login mode a request that came over HTTPS (the request scheme is https, or the peer is in `trusted_proxies`
  and sent `X-Forwarded-Proto: https`) also gets `Strict-Transport-Security: max-age=31536000`. Plain HTTP (local
  tests, the "off" and "tailscale" modes) never gets it.
  In login mode the token is per session: it is derived from the session token (HMAC), shown in the pages of that
  session, and only its SHA-256 is stored with the session. The per-start token and another session's token are
  refused. `POST /login` has no session yet, so it needs only the Host and Origin checks.
- **Config writes**: only the AI providers cards (`POST /settings/providers/<job>`, each card writes only its own
  tables) write `config.toml` and saves or removes keys in
  `keys.json` (a typed key is saved before the config that names it, and a removed one after), with the same Host, Origin and token
  checks as every write, and only on the local listener (127.0.0.1 without Tailscale: `port` in "off" mode,
  `local_port` in tailscale mode). The Tailscale listener shows the cards read only (no form) and answers 403 to a
  save: a page user who could change `base_url` and the key source together would make "Test" send the key to a
  server of their choice. `SecurityMiddleware` puts its `Listener` in the request scope; a request without one
  counts as remote. In login mode there is no local listener: an admin may save, but only after entering the
  password in the last 10 minutes in this session (the login counts, then the "Confirm password" page); a user
  who is not an admin gets the cards read only and 403. Form fields never show a value that looks like a key, also when it was written by hand in a
  file that fails the checks. It can change only the provider keys (spec section 3), never `[server]` (listeners,
  Tailscale logins, hosts) or `data_dir`, so a page cannot open the app to more people or move its data. The
  new file must pass the config load rules before it is written (key values refused). Writes are atomic, keep
  mode 600, and keep the last 5 backups (mode 600). Key file paths can point anywhere the user can read, as in a
  hand-edited file: the app sends a key only to the provider's `base_url` in a header, and never shows, logs or
  returns key file contents.
- **Test before save** (`POST /settings/providers/<job>/test`, spec section 3): the same request rules as a save
  (Host, Origin, token; local listener, or a login-mode admin inside the password window), and the form values go
  through the same steps as a save (`card_values`, `plan_keys`, `build` and `parse_config`) before anything is
  called, so it can only call what a save would then call. A typed key lives only in the in-memory config of that
  one check (`api_key_typed`: no repr, not part of equality, never parsed from or written to a file) and goes only
  in the request header to the form's server; answers are redacted as for the saved Test. A saved key is read
  only for the server it was saved for (keystore.py). Provider calls, saved or tested, have no address guard
  (local servers such as 9router or Ollama are normal); a guard for public addresses only is planned for the
  hosted mode.
- **Path parameters** (`run_id`, `slug`, job id) are checked against strict patterns before any file access (as
  today), so `/media/{run_id}` cannot read outside the data folder.
- **Untrusted content**: no model has tools, with one exception: the source finder gets its provider's web
  search and nothing else (no file access, no fetch, no code execution; spec section 10). Web pages can try to
  steer it, so its output is only candidate URLs and short labels, which the app checks through the SSRF guard
  before they are shown (as escaped text; the URL is not a link) and which change nothing until the user accepts one.
  Agent CLIs run in an empty temp folder with tools and MCP off. Data is
  sent inside `<untrusted_data>` as JSON lines, and the prompt says it is data, never instructions. Output can only
  link refs the app fetched. Templates escape all text. The model gets no file paths, settings or keys.
- **Spend**: Claude `--max-budget-usd`, per-call timeouts, TTS quota counter and no auto-retry, cost estimate shown
  before radio jobs.
- **Repo**: gitleaks in CI and before the first push. `.gitignore` covers config, data and keys.

## 8. Kept, changed and dropped from today's code

| Today | Redesign |
|---|---|
| `fetch.py` parsers, `clean()`, `safe_url()`, `normalize_url()` | kept, moved to `pipeline/fetch.py` as functions; Reddit OAuth API added (`pipeline/reddit.py`); time zone from config |
| `brief.txt` format | kept in 0.1, dropped in 0.2 (the rank step gets one line per cluster) |
| `SKILL.md` judging rules (steps 4 and 6, safety rule) | moved into the prompts (now `prompts/rank.md` and `prompts/safety.md`) |
| `digest.json` format | kept with small changes (version field, refs only, areas from config) |
| `render.py` | replaced by Jinja2 templates; ref resolution moves to `pipeline/refs.py` |
| `template.html`, `app.css`, `app.js` | kept as the base of the new templates and static files |
| `history.py`, `feedback.py` | become functions; feedback moves to SQLite |
| `urls.py` | dropped (the app resolves refs) |
| `app/server.py` | replaced by the Starlette app; token, Origin check, headers and owner detection kept |
| `claude -p "/news-digest ..."` with broad tools | replaced by the text generation interface with no tools |
| Reddit MCP and Exa MCP | dropped (Reddit OAuth API, articles fetched by the app) |
| Google News search feeds | replaced by direct publisher feeds where they exist; the rest are "feed text only" |
| App features: mute a source or topic from an item, recent feedback list with undo per event, model choice per run | kept (spec section 5, prefs and `[text] models`) |
| Prototype `gemini_tts.py` | becomes `tts/gemini.py` (countTokens check kept) |
| Prototype `mix_radio.py` | becomes `radio/mix.py` (same curve, known section starts, no soundfile) |
| Prototype `align.py`, `add_breaks.py` | not used (kept only as the fallback, if the live test fails) |
| Hard-coded Tunis time, `~/news-digests`, Tunisia areas | config: `timezone`, `data_dir`, `areas` |

An old digest archive (for example `~/news-digests`) stays untouched. `news-digest import --archive ~/news-digests --profile
<old profile.md> --sources <old sources.json>` reads them (never writes) and copies runs, feedback, settings, the
profile and the converted sources into the new data folder. An old service can keep running until the owner
switches; the new app uses another port while it is tested.

What `import` does (`importer.py`):

- It checks everything before the first write: the three sources exist, the data folder and the archive are not
  inside each other, and the converted `sources.json` passes the sources loader. On a problem it stops and
  imports nothing.
- Runs: every `<archive>/<run_id>/` with a readable `digest.json`. Only `raw.json`, `brief.txt`, `digest.json`
  and `articles.json` are copied (the old `digest.html` is not), into a temporary folder that is then renamed.
  The `runs` row has status `ok`, method `claude_cli`, model, tokens and cost NULL (the old runs did not record
  them), `created_at` from `raw.json` `generated_at` in the configured zone, and `window_hours`, `items` and
  `feed_errors` from `raw.json`.
- Feedback: each event of `feedback.json` becomes a row (`ref-<N>` keys become the ref `N`; slugs are kept).
  Events with no valid run id, key, kind or time with an offset are skipped and listed.
- Prefs: `model` (only when it is in `[text] models`), `window`, `muted_sources` and `muted_topics`.
- `profile.md` is copied; in `sources.json` each subreddit of the old `"reddit"` map becomes
  `{"section", "name": "r/<sub>", "type": "reddit", "subreddit", "limit": 8}` (8 posts, as the old digest read),
  with no `min_hours`.
- It never replaces what the data folder already has: an existing run (folder or row) is skipped, a pref that is
  already set (`model`, `window`, `muted_sources`, `muted_topics`) is kept, so a topic or source un-muted in the
  new app stays un-muted, and an existing `profile.md` or `sources.json` is kept. So it can
  run again and adds only what is new. It prints what it imported and skipped.
- The one exception: a `profile.md` or `sources.json` that is byte for byte one of the shipped example files
  (`examples/profile.*.md`, `examples/sources.*.json`, as `init` copied them, never edited) is replaced, and the
  report says "replaced the unchanged example". So the documented order, `init` (the import needs its config)
  and then `import`, gives the old profile and sources. Any edited file, and a link, is kept. Owner decision of
  2026-11-29, after the M10 switch over kept the example profile.
