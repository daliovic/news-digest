# Research: stack and packaging for a few friends

Checked on 2026-11-28. Scope: backend, frontend, storage, scheduling, install, auth, and running on a
home machine or WSL. Phase 1 research only, nothing is implemented.

## Summary

- **Backend:** keep Python. Move from hand-written `http.server` to **Starlette + Jinja2 + uvicorn**. The radio
  feature already needs third-party packages (numpy, soundfile, faster-whisper), so "zero dependencies" ends
  anyway. Once there are dependencies, a small framework costs little and removes a lot of hand-written code.
- **Background jobs:** no queue, no Redis. One job at a time, run as a subprocess (agent CLI, TTS, ffmpeg) by
  the app, with a log file per job. The UI follows the log with Server-Sent Events (SSE).
- **Frontend:** server-rendered HTML plus small vanilla JS, like today. No SPA and no build step. htmx is
  optional (one vendored file). The native `<audio>` element is enough for the radio episode.
- **Storage:** keep **files on disk** for each run (digest.json, HTML, audio, logs). Use **SQLite** (Python
  standard library) for feedback, run and job history. Keep settings and the profile as files people can edit.
- **Scheduling:** a **built-in daily scheduler** in the app, with a catch-up run on start. Also ship a
  `news-digest run` command so anyone can use cron or a systemd timer instead.
- **Install:** **`uv tool install git+<repo>`** is the one primary path. Docker is not the primary path,
  because Claude Code and Codex must be installed and logged in on the host.
- **Auth model:** **one install per friend**, single user. Listen on 127.0.0.1 only. Remote access through
  `tailscale serve` (HTTP proxy) with an allowlist of Tailscale logins. No passwords, no user accounts.
- **WSL:** works today with `systemd=true` and a systemd user service. Keep that, and add `loginctl
  enable-linger` to the install notes.

## Findings

### 1. Backend

Today `app/server.py` is 440 lines of standard library code: routing by hand, form parsing, a CSRF token,
an Origin check, a run lock, and a log tail polled by `app.js`. It works, but every new page (providers,
TTS settings, radio, job history) adds more hand-written HTTP code.

The deciding fact: the radio prototype needs `numpy`, `soundfile` and `faster-whisper` (see
`news-digest-radio-prototype/src/align.py`), and the TTS and LLM providers are easiest with `httpx` or the
standard `urllib`. So the redesigned app has dependencies no matter which web layer we pick.

| Option | Deps added | Good | Bad |
| --- | --- | --- | --- |
| Standard library only | 0 | Nothing to install, today's code | Hand-written routing, forms, SSE, security headers. Harder to test (no test client) |
| **Starlette** + uvicorn + Jinja2 | ~6 small (anyio, h11, click, markupsafe) | Small, async, `StreamingResponse` for SSE, `TestClient`, forms, static files | Less "batteries" than FastAPI, fewer tutorials |
| FastAPI | Starlette + pydantic (with a compiled core) | Well known, native SSE (`fastapi.sse`, since 0.135), validation | Pydantic is heavy for a few forms. API-first style, we mostly serve HTML |
| Flask | ~5 (werkzeug, jinja2, click, itsdangerous, blinker) | Very well known, simple | WSGI: SSE ties up one thread per open stream. Fine at this scale, but less natural |
| Litestar | more (msgspec, etc.) | Fast, complete | More concepts and deps than needed |
| Node + Hono | npm tree | Small, fast | Rewrite of fetch/render/radio code that is all Python. Two runtimes |
| Go | 0 at run time | Single binary, very easy install | Full rewrite. Audio code (numpy, whisper) has no simple Go equivalent |

Background jobs: a digest run (2 to 4 minutes) and a TTS + mix run (about 1 minute for the API call, plus
whisper alignment and ffmpeg) are long but rare. A job runner inside the app is enough:

- One job at a time (a lock, like `RUN` today). Each job is a subprocess with stdout to `runs/<id>/job.log`.
- Job state (queued, running, done, failed, exit code) is a row in SQLite, so it survives an app restart.
  On start, any job left in "running" is marked "failed (app restarted)".
- The UI streams the log with SSE (`text/event-stream`). With Starlette this is an async generator that reads
  the log file. No Celery, RQ or Redis.

Testability: Starlette's `TestClient` lets us test pages, the token check and the job API without a real
server. The pipeline steps (fetch, render, mix) stay plain functions or scripts, tested on their own.

### 2. Frontend

The app is a reader: digest pages, an archive, a story timeline, search, settings, a run page, and now an
audio player. This is document-like content. Server-rendered HTML fits it well.

- **Server-rendered + small JS (recommended).** Jinja2 templates replace the string building in
  `server.py`. Keep `app.js` for feedback buttons and the run log. No build step, works without JS for
  reading. Easy RTL: `<html lang>` and `dir` per digest language, `dir="auto"` on user text, and CSS
  logical properties (`margin-inline-start`, not `margin-left`) so one stylesheet works for both directions.
- **htmx (optional).** One file, vendored in the repo (no CDN, no npm). Useful for "click Up, swap the
  button" and for the SSE log (`htmx-ext-sse`). Note: htmx 2 and htmx 4 use different SSE syntax. It is a
  nice-to-have, not needed: today's 126 lines of vanilla JS already do this.
- **SPA (React, Vue, Svelte).** Needs Node and a build step, a JSON API for every page, and client routing.
  More work and more moving parts, for no gain at this scale.

Audio player: the native `<audio controls preload="metadata" src="/r/<run>/radio.mp3">` plays MP3 on all
mobile browsers, supports seeking (if the server answers HTTP Range requests, which Starlette's
`FileResponse` does) and the lock screen controls. Section chapters can be simple buttons that set
`audio.currentTime` from the break times we already compute in `add_breaks.py`.

Mobile: today's template is already a single column. Keep it.

### 3. Storage

| Data | Today | Proposal |
| --- | --- | --- |
| Run output (raw.json, brief.txt, digest.json, digest.html) | one folder per run | **Keep as files.** They are artifacts, easy to inspect, copy and delete |
| Audio (voice WAV, final MP3, script, transcript) | prototype folder | **Files** in the run folder. Never in a database |
| Job logs | `.runs/*.log` | **Files** in the run folder |
| Feedback | `feedback.json`, rewritten whole under a lock | **SQLite** table. Small but grows forever, and toggles and undo are simple SQL |
| Run and job history (status, provider, model, cost, duration) | derived from folder names | **SQLite** table. Lets the UI show failed runs too |
| Settings, providers, schedule | `settings.json` | **TOML or JSON file.** Easy to edit and back up. No secrets in it |
| Profile | `profile.md` in the skill folder | **File** in the data folder (not the code folder, so upgrades do not overwrite it) |
| API keys | (none, Claude CLI login) | Environment variables or a `secrets.env` file with mode 600, never in settings |

SQLite comes with Python (`sqlite3`), so it adds no dependency. Use WAL mode so the job runner can write
while pages read. One writer at a time is fine here. A full search index (SQLite FTS5) is possible later,
but today's scan over digest.json files is fast enough for years of daily runs.

All data goes in one folder (default `~/news-digest/` or `$XDG_DATA_HOME/news-digest/`), so a backup is one
copy.

### 4. Scheduling

| Option | Good | Bad |
| --- | --- | --- |
| **Built-in scheduler** (a small loop in the app) | Time set in the UI. Same on Linux, macOS, WSL. Uses the same job runner and log | Runs only while the app runs. Must catch up a missed run on start |
| systemd user timer | Robust. `Persistent=true` runs a missed job after boot | Linux only. Needs `loginctl enable-linger`. A second place to configure. A run outside the app needs locking with the app |
| cron | Everywhere on Linux and macOS | No catch-up when the machine was off. Minimal PATH, so `claude` or `codex` is often not found |

The app has to run all day anyway (to read digests on a phone). So the built-in scheduler is the simplest
for a friend. Rule: at the set time, start a run if none ran today. On start, if the set time has passed
and there is no run today, start one. Also ship `news-digest run [--window 24h]` for people who prefer cron
or a timer, using the same lock as the app (a lock file in the data folder).

### 5. Install for a friend

Things a friend needs on the host: Python (uv can install it), ffmpeg, and, if they use one, the Claude Code
or Codex CLI, installed and logged in. API-only friends need only a key.

| Option | Good | Bad |
| --- | --- | --- |
| **`uv tool install git+<repo>`** | One command, isolated env, uv downloads the right Python. Upgrade with `uv tool upgrade`. No PyPI needed at first | Friend installs uv first (one curl command) |
| `pipx install` | Same idea, well known | Needs a system Python of the right version. Slower |
| `uv run` from a clone | Good for development | Friends must clone and keep a checkout |
| Docker / compose | ffmpeg and Python inside the image. Same on every OS | Agent CLIs must be inside the image and logged in there. Claude docs suggest logging in inside the container or a `CLAUDE_CODE_OAUTH_TOKEN`; mounting the host `~/.claude` has reported problems. Codex needs `~/.codex/auth.json` copied in or device login. Docker on WSL and macOS adds a VM layer. Tailscale identity must cross the container boundary |

Recommendation: `uv tool install` is the primary and documented path. It gives a `news-digest` command with
`serve`, `run` and `doctor` sub-commands. `doctor` checks ffmpeg, the agent CLIs (`claude --version`,
`codex --version`, logged in or not), API keys present, and Tailscale. A Dockerfile can come later for
API-only users, as a second, unsupported path.

Heavy optional part: `faster-whisper` (with CTranslate2 and a model download of a few hundred MB) is only
needed for the radio section breaks. Put it in an extra: `uv tool install "news-digest[radio] @ git+..."`.
Whether we need whisper at all depends on the TTS research (one request plus alignment, versus one request per
section and simple joins). See open decisions.

### 6. Auth and access

Who runs what decides most of this. Claude Code and Codex use the logged-in user's own plan. A shared server
would run every friend's digest on one person's subscription and keys, mix their costs and data, and need
real user accounts. So **one install per friend** is the natural model. Each friend owns their keys, plan,
profile and feedback. Nothing is shared, so there is no multi-user code.

Access options for one install:

| Option | Security | Effort |
| --- | --- | --- |
| **Localhost only (default)** | Only this machine. The CSRF token and Origin check (kept from today) stop other web pages from starting runs | None |
| **`tailscale serve` HTTP proxy + login allowlist** | Only tailnet devices. Serve adds `Tailscale-User-Login` and strips spoofed copies. The app must listen on 127.0.0.1 only, or anyone on the LAN could send the header | Small: a setting `allowed_logins`, default the tailnet owner (today's `detect_owner()`) |
| Simple password | Needs HTTPS, a session cookie, rate limits, a reset story. Easy to get wrong. A password on a page that starts an agent with tools is a weak point | Medium |
| Per-user accounts | Only needed for a shared server | Large, out of scope |

Security notes for the redesign:

- This app can start an agent with tools and spend money on APIs. Treat every write as sensitive. Keep the
  token, the Origin check and `X-Frame-Options`. Never bind `0.0.0.0`. Never use Tailscale Funnel (public,
  no identity headers).
- Today a request with **no** `Tailscale-User-Login` header is allowed (treated as local). That is only safe
  while every remote path adds the header. A **TCP** forward (`tailscale serve --tcp`, which the owner uses for
  other projects and on the Windows side) adds no headers, so every tailnet device, including shared-in
  users, would pass. Clean fix: a setting `remote_access = "tailscale"` that makes the app require an allowed
  login on every request except from a separate localhost-only port, or that refuses to start when it detects
  a TCP forward. Checked today: the owner's app is served as an HTTP proxy (`https://my-machine.example-tailnet.ts.net:10000` to
  `127.0.0.1:8765`), so it is safe now.
- Identity headers are empty for tagged devices. If a friend tags their phone, it will be refused. Document it.

### 7. Home machine, Tailscale and WSL

- Linux home machine: a systemd **user** service (`~/.config/systemd/user/news-digest.service`, like today)
  with `Restart=on-failure`, plus `loginctl enable-linger $USER` so it runs without a login session. Set
  `Environment=PATH=...` to include `~/.local/bin` so `claude`, `codex` and `uv` tools are found (today's unit
  already does this). `news-digest install-service` can write the unit file.
- WSL (the owner's machine): `/etc/wsl.conf` already has `[boot] systemd=true`, and the user service runs today. WSL can stop
  the distro when Windows sleeps or after an idle time with no open terminal, so a missed daily run is
  likely. The scheduler catch-up rule (question 4) covers it.
- Tailscale on WSL: `tailscale serve` inside WSL works for HTTP (as today). Running it on the Windows side
  with a TCP forward drops identity headers (see question 6).
- macOS friends: no systemd. `news-digest serve` in a terminal, or a launchd plist later. The built-in
  scheduler keeps this the same as Linux.

## Options compared (final picks)

| Area | Pick | Runner-up |
| --- | --- | --- |
| Backend | Starlette + Jinja2 + uvicorn | FastAPI |
| Jobs | In-app runner, subprocess, SSE log, SQLite job rows | systemd units per job |
| Frontend | Server HTML + vanilla JS (htmx optional) | htmx everywhere |
| Storage | Files for runs and audio, SQLite for feedback and history | Files only |
| Schedule | Built-in with catch-up, plus `news-digest run` | systemd user timer |
| Install | `uv tool install git+...` | Docker for API-only users |
| Auth | One install per friend, localhost + Tailscale allowlist | Password |

## Recommendation

- **Stack: Python, Starlette, Jinja2, uvicorn, server-rendered HTML with small JS.** Fewest moving parts that
  still give SSE, a test client and templates. All existing pipeline code stays Python.
- **Storage: files per run, SQLite for feedback and job history, settings in a file.** Artifacts stay
  readable on disk. Only the small, growing, edited data moves to SQLite, with no new dependency.
- **Install: `uv tool install` from the git repo, with a `[radio]` extra and a `doctor` command.** It matches
  the hard requirement that agent CLIs run on the host, logged in as the friend.
- **Auth: one install per friend, localhost by default, Tailscale HTTP serve with a login allowlist for the
  phone.** No passwords to leak, and Tailscale already does the hard part (device and user identity).

## Open decisions for the owner

1. **Web layer.** (a) Starlette, (b) FastAPI, (c) stay on the standard library.
   Recommended: (a). FastAPI is fine too if you prefer the more known name; it adds pydantic.
2. **Feedback and history in SQLite or JSON files.** (a) SQLite, (b) keep JSON files.
   Recommended: (a), small cost and cleaner undo, history and failed-run tracking.
3. **Scheduler.** (a) built-in with catch-up, (b) systemd user timer only, (c) both.
   Recommended: (a), with `news-digest run` available for people who want (b).
4. **Docker.** (a) no Docker in v1, (b) a Dockerfile for API-only users, (c) Docker as the main path.
   Recommended: (a), maybe (b) later if a friend asks.
5. **Whisper for radio breaks.** (a) keep faster-whisper as an optional `[radio]` extra, (b) drop it and make
   one TTS request per section (more requests: about 7 instead of 1, which matters with 10 free Gemini TTS
   requests per day), (c) decide after the TTS research. Recommended: (c), and (a) if one request stays.
6. **Requests without a Tailscale header.** (a) add a `remote_access` setting that requires an allowed login
   when on, (b) keep today's rule (no header means local). Recommended: (a). (b) silently opens the app to
   the whole tailnet if someone uses a TCP forward.
7. **Distribution.** (a) git URL only, (b) also publish to PyPI. Recommended: (a) for now.

## Sources (all checked 2026-11-28)

- https://docs.astral.sh/uv/guides/tools/ : `uv tool install`, isolated envs, install from git, `--with`, upgrade.
- https://docs.astral.sh/uv/concepts/tools/ : how uv tools and their executables are installed.
- https://docs.astral.sh/uv/getting-started/installation/ : the one-line uv installer.
- https://fastapi.tiangolo.com/tutorial/server-sent-events/ : native SSE in FastAPI (added in 0.135.0).
- https://fastapi.tiangolo.com/reference/sse/ : `EventSourceResponse` is built on Starlette `StreamingResponse`.
- https://pypi.org/project/sse-starlette/ : SSE helper for Starlette, notes it does not work with GZipMiddleware.
- https://htmx.org/extensions/sse/ : htmx 2 SSE extension (`hx-ext="sse"`, `sse-connect`).
- https://four.htmx.org/docs/extensions/sse : htmx 4 uses a different SSE syntax (`hx-sse:connect`).
- https://www.sqlite.org/wal.html : WAL mode, readers and one writer at the same time.
- https://wiki.archlinux.org/title/Systemd/Timers : `Persistent=true`, user timers need a session or linger.
- https://wiki.archlinux.org/title/Systemd/User : `loginctl enable-linger` for user services at boot.
- https://learn.microsoft.com/windows/wsl/systemd : enabling systemd in WSL with `/etc/wsl.conf`.
- https://learn.microsoft.com/windows/wsl/wsl-config : WSL configuration, including idle and boot settings.
- https://tailscale.com/kb/1312/serve : Serve identity headers, stripped when spoofed, not for tagged devices or Funnel, listen on localhost.
- https://tailscale.com/docs/concepts/tailscale-identity : Tailscale identity model.
- https://code.claude.com/docs/en/devcontainer : Claude Code in containers: log in inside, or use `CLAUDE_CODE_OAUTH_TOKEN`.
- https://developers.openai.com/codex/auth : Codex login, `codex login --device-auth`, `~/.codex/auth.json`, copying it into Docker.
- Local: `app/server.py`, `news-digest-radio-prototype/README.md` and `src/align.py`, `~/.config/systemd/user/news-digest.service`, `/etc/wsl.conf`, `tailscale serve status` (read only).
