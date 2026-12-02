# Research: open-source readiness

Checked on 2026-11-28. This is research for the redesign, not legal advice. Licenses and terms change; re-check them before the first public release.

## Summary

- **License: MIT.** Short, well known, friends can do what they want. Apache-2.0 is the runner-up if the owner wants an explicit patent grant. AGPL-3.0 protects against closed hosted forks, but that risk is very small for a personal digest app and it adds friction.
- **The Pixabay tracks are not code and cannot be under MIT.** They stay under the Pixabay Content License and need their own notice file.
- **Pixabay forbids "Standalone" distribution** of a file in "substantially the same form". Shipping the original MP3 in a public repo, where anyone can download the file alone, is a grey area. Pixabay's FAQ says incorporation into "a greater work (e.g. adding it to a book, app, game)" is fine, which supports bundling.
- **Music recommendation: bundle the preferred track inside the app, with a MUSIC.md notice and a clear "not under MIT" line, and let users replace it with their own file.** Decision for the owner (see below), because the safest option (no bundled music) loses the out-of-the-box sound.
- "Download on first run from Pixabay" is not a clean option: the Pixabay API covers images and videos only, not music, so it would mean scraping download links.
- **Personal data:** profile.md, sources.json (Tunisia feeds and r/Tunisia), the Tunis UTC+1 offset in 3 files, `~/news-digests` and `~/.claude/skills/news-digest` paths, the Tailscale owner check, the SKILL.md description. All become example files or per-user config.
- **Git history:** 2 commits, no secrets found. The only personal item is the author email in commit metadata. **Recommendation: start the public repo from a fresh, squashed history** after the redesign, with a public author email.
- **Secrets rule:** keys are read from files (`~/.config/<service>/api-key`, mode 600) whose paths are in config; an env var may override. Keys are never logged, never written to digest or run files, never sent to the frontend. Gitleaks runs before publishing and in CI.
- **Repo basics:** README, LICENSE, MUSIC.md, short CONTRIBUTING.md and SECURITY.md, one CI workflow (lint + tests), SemVer tags with a CHANGELOG. No issue templates for now.
- **Third-party content:** the app stores headlines, short summaries and links for the user's own reading. Do not ship any fetched articles or digests in the repo. Add a short note in the README.

## Findings

### 1. License

| | MIT | Apache-2.0 | GPL-3.0 | AGPL-3.0 |
|---|---|---|---|---|
| Length / ease | Very short | Long | Long | Long |
| Patent grant | No (implicit at best) | Yes, explicit | Yes | Yes |
| Changes must be shared | No | No (must mark changed files) | Yes, when distributing binaries/code | Yes, also when users use it over a network |
| Fit for "the owner and a few friends" | Good | Good | Over the top | Over the top |
| Friction for contributors / reuse | None | Low (NOTICE file rules) | Medium | High (some companies ban AGPL) |

- The app is a small self-hosted tool. Friends run their own copy. Nobody sells it as a service.
- AGPL exists for the case "someone hosts a modified copy for others and keeps the changes closed". That case does not matter here.
- MIT is used by most small Python and JS tools, so friends will recognise it. Copyright line: `Copyright (c) 2026 <name the owner wants public>`.
- Apache-2.0 adds a patent grant and a patent termination clause. Useful for bigger projects with company contributors. Not needed here.
- The license covers code and docs only. Music is a separate license (section 2).

### 2. Music (Pixabay)

What the Pixabay Content License says (Terms of Service, section 5, last updated 20 Oct 2026):

- You get a free, worldwide, non-exclusive right "to download, use, copy, modify or adapt the Content for commercial or non-commercial purposes".
- Prohibited: "sell or distribute the Content ... on a Standalone basis ... as an image, audio, video ... or other digital file". Standalone means "no creative effort has been applied to the Content and it remains in substantially the same form as it exists on the Service".
- Using the content "in its original form" or only resized or cropped "remains Standalone use". Combining it with other media "so long as the combined effect is to make a 'new' creative work" is not standalone.
- Attribution is not required. Suggested format: "by [Contributor] via Pixabay" (section 6).
- You must not give "the impression that Content was created by you", or claim ownership or exclusive rights.
- The FAQ lists "Incorporation into a greater work (e.g. adding it to a book, app, game)" as a significant change. It also allows Pixabay music "as background or intro/outro music in podcasts", if it is "not offered on its own".
- Some contributors register their tracks with YouTube Content ID. Episodes posted on YouTube could get automatic claims even when the use is legal. Check each track page for a Content ID mark.
- Content published before 9 Jan 2019 is CC0. Both tracks are recent (IDs 607255 and 629327), so they are under the Pixabay Content License, not CC0.

Answers:

- **Can the files be inside an open-source repo?** Probably yes, as part of the app (the "app" example in the FAQ), and other public repos do this with a separate credits file (see Sources). But a raw MP3 in a public repo can be downloaded on its own, in its original form. A strict reading could call that standalone distribution. Pixabay gives no explicit answer for source repos.
- **Can they be under the repo's code license?** No. MIT would let anyone redistribute the file alone, which Pixabay forbids. The repo must say clearly that `music/` is under the Pixabay Content License and is excluded from MIT.
- **Standalone redistribution of the file:** not allowed. The generated episodes are fine: speech mixed over ducked, looped, faded music is a new creative work, like a podcast intro.

Options:

| Option | Pros | Cons |
|---|---|---|
| A. Bundle in the repo + MUSIC.md notice | Works out of the box. Simple. Matches the approved recipe. Common practice. | Grey area for "standalone" (file is downloadable alone). Adds 2 to 6.6 MB to the repo forever (history). |
| A2. Bundle only the preferred track (1:06, 2.1 MB) | Same as A, smaller repo, one notice entry | Second track becomes "bring your own" |
| B. Download on first run from Pixabay | Repo holds no media | No official music API (Pixabay API is images and videos only). Scraping download URLs is fragile and against the API spirit. Needs network at setup. Not clean. |
| C. User brings their own music (setup tells them which Pixabay page to download) | No licensing question at all. User agrees to Pixabay terms themselves. | One manual step for each friend. Radio sounds different until they do it. |
| A + C (recommended) | Default track works out of the box; any user file in config overrides it | Still the grey area of A |

**Choice for the owner: A2 + C** (bundle the preferred track with MUSIC.md, config `radio.music_file` lets anyone use their own). If the owner wants zero risk, pick C only. Avoid B. Do not re-encode or trim the file to "make it non-standalone"; that is a workaround, and cropping counts as standalone anyway.

How to show attribution (the owner gives the links):

1. **MUSIC.md** at the repo root (or a `NOTICE` section), and a short `music/README.md` next to the file:
   ```
   music/nastelbom-breaking-news-news-629327.mp3
     "Breaking News - News" by NastelBom via Pixabay
     Source: <Pixabay track URL from the owner>
     License: Pixabay Content License, https://pixabay.com/service/license-summary/
     Not covered by this repository's MIT license. Do not redistribute this
     file on its own; use it only as part of the app's radio episodes.
   ```
2. **README**: one "Credits" line pointing to MUSIC.md, and the line "Code is MIT. Music in music/ is under the Pixabay Content License (see MUSIC.md)."
3. **App about page** (or footer of the radio player): "Music: Breaking News by NastelBom via Pixabay" with the link.
4. **Episode notes**: each episode's JSON / show notes list the music credit. Cheap and accurate if users share an episode.
5. **Audio metadata** (optional): when writing the MP3, set ID3 `TCOP` or `COMM` to "Music: Breaking News by NastelBom via Pixabay". The voice and script belong to the user, so do not set the music artist as `TPE1`.

The bundled MP3 files today have no ID3 title, artist or comment tags (checked with ffprobe).

### 3. Personal data

| Item | Where | Proposal |
|---|---|---|
| Reader profile (Tunisia, the owner's tools and services) | `profile.md` | Ship `examples/profile.example.md` (generic, with TODO lines). Real profile lives in the user data dir, git ignored. Optionally keep the owner's as `examples/profile.tunisia.md` if the owner wants to share it. |
| Tunisia feeds, French/Arabic Google News queries, `r/Tunisia` | `sources.json` | Split: `examples/sources.example.json` (global tech, security, world feeds) plus optional region packs (`examples/sources.tunisia.json`). User copy in data dir. |
| Section "tunisia" and area `life` = "Daily life in Tunisia" | `sources.json`, `render.py:23`, `SKILL.md`, `template.html:11` | Areas and their titles come from the profile/config (`areas: [{id, title}]`), not code. |
| Tunis time zone (fixed UTC+1) | `fetch.py:178,224`, `render.py:21`, `app/server.py:38` | Config `timezone: "Africa/Tunis"` (IANA name) and `zoneinfo` in code. Default to the system time zone. Run folder names in local time of that zone. |
| Archive path `~/news-digests` | `fetch.py`, `feedback.py`, `history.py`, `app/server.py` | One `data_dir` setting (default from XDG, e.g. `~/.local/share/news-digest`, or `--data-dir`). |
| Skill path `~/.claude/skills/news-digest`, skill name and Tunisia description | `SKILL.md`, `app/server.py:96-102` | Skill becomes a generic provider adapter (see text generation research). Description without Tunisia. Paths computed from install dir, no hard-coded home path. |
| Tailscale owner check (`tailscale status --json`, `Tailscale-User-Login`) | `app/server.py:82-90, 310-315` | Keep as an optional auth mode (`auth: tailscale`), with an allow list of logins in config instead of "owner only". Off by default, documented. |
| Model list `haiku, sonnet, opus` | `app/server.py:36` | Comes from the provider config. |
| Mentions of the owner's MCP tools (Reddit MCP Buddy, Exa) | `SKILL.md`, `app/server.py:99-100` | Optional tools in provider config. Not personal, but specific to the owner's setup. |
| Fetched data and digests | `~/news-digests/` (outside repo) | Never commit. Fixtures for tests must be synthetic. |
| Radio prototype files (Arabic script of a real digest, the approved episode, preview page) | prototype folder (outside repo) | Do not copy into the repo. Use a short synthetic script for tests. |

Git history check (`git log -p --all`, 2 commits, 19a6c38 and b13f6bd):

- No API keys, tokens or private keys (grep for key patterns, `sk-`, `AIza`, `ghp_`, `PRIVATE KEY`: nothing). Only the app's random per-start CSRF token code.
- No deleted files with secrets (only one commit touches files after import).
- Personal: author `<owner name> <personal Gmail address>` on both commits, plus the personal content above (profile, Tunisia feeds), which stays in history even after cleanup.
- **Recommendation:** after the redesign, publish from a new repo with one squashed initial commit (or `git checkout --orphan`), authored with the email the owner wants public (for example a GitHub `noreply` address). The current history is small, so nothing of value is lost. Keep the private history locally.

### 4. Secrets

Rules for the app:

- **Keys come from files, paths in config.** Example:
  ```toml
  [tts.gemini]
  api_key_file = "~/.config/gemini/api-key"
  [text.openai_compatible]
  base_url = "https://openrouter.ai/api/v1"
  api_key_file = "~/.config/openrouter/api-key"
  ```
  An env var (e.g. `GEMINI_API_KEY`) may override, which helps Docker and CI. Files are the default because that is how the owner stores keys today and because env vars leak more easily (child processes, `ps e`, crash dumps).
- The config file holds paths, never key values. If a key value is found in the config, refuse to start and say why.
- On read: warn if the key file is readable by group or others (mode not 600). Strip whitespace. Read when needed, keep in memory only.
- **Never log keys.** Send keys only in headers (`x-goog-api-key`, `Authorization`). Never put them in URLs (logs and errors print URLs). Redact headers in debug logs. Error messages from providers are logged without the request headers.
- **Never send keys to the frontend.** The settings API returns `{"configured": true, "file": "~/.config/gemini/api-key"}`, never the value. The frontend never calls providers directly.
- **Child agents (claude, codex):** they use their own login. Do not pass extra keys in their env unless that provider needs it.
- **.gitignore:** `config.toml` (user copy), `data/`, `*.local.*`, `.env`, `*.key`, `api-key`, `__pycache__/`, `audio/` output, `node_modules/` if any. Only `*.example.*` config files are committed.
- **Secret scan:** run `gitleaks git` on the full history and `gitleaks dir` on the tree before the first push (gitleaks is not installed on this machine yet). In CI, run the gitleaks GitHub Action on every push. An optional pre-commit hook for the owner. TruffleHog is an alternative that also verifies keys live; gitleaks is enough here.

### 5. Repo basics

Keep it light:

- **README.md**: what it is (one screenshot), quick start (install, copy example config, set key file paths, first run), providers supported, radio feature, credits and licenses, "personal use of news" note.
- **LICENSE**: MIT text.
- **MUSIC.md**: as in section 2.
- **CONTRIBUTING.md** (10 to 20 lines): how to run tests and lint, small PRs, simple English in docs, never commit keys or real digests.
- **SECURITY.md** (short): how to report (GitHub private vulnerability reporting or an email), what is in scope (the web app, key handling, prompt injection from feeds). Worth having because the app runs agents on untrusted web content.
- **Issue templates:** not needed now. GitHub's blank issue is fine for a few friends. Add later if needed.
- **CI:** one GitHub Actions workflow: lint (`ruff check`, plus a frontend linter only if there is a JS build), tests (`pytest`), gitleaks. No live provider calls in CI; use recorded or fake responses.
- **Versioning:** SemVer tags (`v0.1.0` first), `0.x` while config may change. A short CHANGELOG.md (Keep a Changelog style). Tag releases; no packages to publish at first.
- Optional later: Dependabot for the few dependencies, a `CODE_OF_CONDUCT.md` (not needed for a friends-sized project).

### 6. Third-party content

- Feed items, articles and Reddit posts are copyrighted by their publishers and authors. Each user's app fetches them for that user's own reading.
- What the app does: stores headlines, links, short summaries written in the model's own words, and audio of those summaries for the user. It links to the source. It does not republish full articles.
- The repo must not include real fetched data, digests or episodes (examples use made-up stories).
- Episodes are generated per user. If a user shares an episode publicly, that is their choice; the README should say so.
- Sources have their own terms: Reddit has API terms, Google News feeds are for personal use, some publishers forbid automated fetching. Users choose their own sources.
- Suggested README note: "This app fetches public feeds and articles for your own reading. Content belongs to its publishers. Digests contain short summaries and links. Check each source's terms before you share digests or episodes publicly."

## Recommendation

1. **License:** MIT for code and docs. Music excluded and under its own notice.
2. **Music:** bundle only the preferred track (`nastelbom-breaking-news-news-629327.mp3`) in `music/`, with MUSIC.md, credits in the README, the about page and episode notes. Config lets each user point to their own file. No download-on-first-run.
3. **Cleanup list:** profile.md and sources.json become examples; areas, time zone, data dir, models and allowed tools come from config; Tailscale check becomes an optional auth mode with an allow list; no real digests or prototype audio in the repo; publish from a fresh squashed history with a public email.
4. **Secrets rule:** key file paths in config (env var override allowed), keys only in request headers, never in logs, URLs, run files or the frontend, warn on weak file mode, gitleaks before the first push and in CI.

## Open decisions for the owner

1. **License.** Options: MIT, Apache-2.0, AGPL-3.0. Recommended: **MIT**.
2. **Music handling.** Options: (a) bundle the preferred track + user override, (b) bundle both tracks + user override, (c) no bundled music, each user downloads from Pixabay. Recommended: **(a)**. Pick (c) if the owner wants zero licensing doubt.
3. **Attribution text and links.** The owner provides the two Pixabay track URLs and confirms the credit line format "Title by Contributor via Pixabay".
4. **The owner's own profile and Tunisia sources.** Options: (a) ship them as a named example (`examples/*.tunisia.*`), (b) keep them private, ship only generic examples. Recommended: **(a)** if the owner is fine sharing them; they are a good real example and contain no secrets.
5. **Git history.** Options: (a) fresh squashed history for the public repo, (b) publish current history after rewriting the author email. Recommended: **(a)**.
6. **Public author identity.** Which name and email to use in LICENSE and commits (for example a GitHub noreply address).
7. **Security contact.** GitHub private vulnerability reporting or an email in SECURITY.md. Recommended: GitHub private reporting.

## Sources (all checked 2026-11-28)

- https://pixabay.com/service/terms/ : Terms of Service (updated 20 Oct 2026), section 5 Content License, Standalone definition, section 6 attribution, section 4 CC0 cut-off date.
- https://pixabay.com/service/license-summary/ : short Content License summary; only the full license is binding.
- https://pixabay.com/service/faq/ : "greater work (e.g. ... app, game)", music in podcasts, Content ID claims.
- https://pixabay.com/api/docs/ : API covers images and videos only (no music endpoint).
- https://pixabay.com/music/search/nastelbom%20breaking%20news/ : track listing ("Breaking News - News", NastelBom, 1:05).
- https://github.com/Joenasriani/kids-happy-collector/blob/main/AUDIO_CREDITS.md : example of a public repo bundling Pixabay music with a separate credits file and "not MIT" note.
- https://github.com/EasyModules/EasyTrials/blob/main/THIRD_PARTY_NOTICES.md : another example of a Pixabay third-party notice.
- https://choosealicense.com/licenses/ : plain comparison of MIT, Apache-2.0, GPL-3.0, AGPL-3.0.
- https://www.gnu.org/licenses/why-affero-gpl.html : purpose of AGPL network clause.
- https://github.com/gitleaks/gitleaks : gitleaks secret scanner (CLI and GitHub Action).
- https://docs.github.com/en/code-security/security-advisories/working-with-repository-security-advisories/configuring-private-vulnerability-reporting-for-a-repository : private vulnerability reporting for SECURITY.md.
- https://semver.org/ and https://keepachangelog.com/ : versioning and changelog style.
