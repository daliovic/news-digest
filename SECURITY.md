# Security policy

## Reporting a vulnerability

Please do not open a public issue for a security problem. Report it privately through GitHub's private
vulnerability reporting: on the repository page, open the **Security** tab and choose **Report a vulnerability**.

Please include what you found, the steps to reproduce it, and the version (`news-digest --version`). Never send
real API keys or personal data in a report.

You will get an answer as soon as possible. This is a personal project with one maintainer, so please allow some
days. When a fix is ready, it is released and the report is credited, unless you ask otherwise.

## Supported versions

Only the latest release gets security fixes.

## Scope

News Digest is a personal app. It runs on your own machine (uv install), or on your own server in login mode
(uv or Docker), where a few trusted accounts share one data folder. These parts matter most:

- The web app listens on 127.0.0.1 only, except in login mode, where `[server] bind` may name another address.
  Every request must have an allowed `Host`, and every write needs the page token and a matching `Origin`. With
  `remote_access = "tailscale"`, the main port also needs an allowed Tailscale login, and the second listener
  (`local_port`, 127.0.0.1 only) trusts every request it gets, so it must not be forwarded to other devices.
- With `remote_access = "login"`, every page but the login page, `/healthz`, the web app manifest and static files
  needs a session.
  Passwords are hashed with argon2id, session tokens are stored only as hashes, the session cookie is `HttpOnly`,
  `Secure` and `SameSite=Lax`, and the write token is per session. Logins are rate limited per IP and per email,
  and the error never says whether an email exists. `X-Forwarded-For` is trusted only from `[server]
  trusted_proxies`. Saving providers (in Settings or on the first-run page `/setup`) needs an admin who entered
  the password in the last 10 minutes. In tailscale mode, providers can be saved only from the local listener.
  Known limit, by design: the per-email limit lets anyone who knows an email lock that account out (5 wrong tries
  every 15 minutes). The way back in is to wait 15 minutes or to restart the app (the count is in memory only).
  An account that is not an admin is not read only: it can start runs (which spend provider quota) and edit the
  profile, sources and preferences.
- Feed and article text is untrusted. The model has no tools and gets no file paths, settings or keys. Output can
  only link to items the app fetched.
- The source finder is the one model call with a tool: the provider's web search, and nothing else (no file
  access, fetch or code execution). Web pages can try to steer it, so its output is only candidate feed URLs and
  short labels. The app checks each URL through the same guard as articles before it is shown, shows it as
  escaped text, and adds nothing to `sources.json` until you accept it.
- Keys live in key files (mode 600), environment variables, or the encrypted key store (`keys.json`, AES-256-GCM,
  for keys typed in Settings), never in the config file. A saved key is write only in the pages and is used only for
  the server it was saved for. Keys must never show up in logs, run files, events or pages. The store's master key
  is kept outside the data folder (next to `config.toml` for a uv install, in its own `/keys` volume in Docker),
  and `doctor` and Settings warn when it is not. Known limit: encryption at rest protects copies of the data folder,
  not a running app or account that an attacker controls.
- The Docker image runs as a non-root user (uid 10001). `compose.yaml` publishes its port on `127.0.0.1` only and
  mounts key files read only at `/run/secrets`.
- The app fetches article pages, so it must refuse loopback, private and link-local addresses (also after a
  redirect).

Out of scope:

- Problems that need an attacker who can already run code as your user, read your files, or control the
  container or the host.
- What an account you created can do in login mode (it can spend provider quota), and the per-email lockout
  described above.
- Tailscale Funnel (the app does not support it), and a reverse proxy or tailnet that you set up to expose more
  than the docs say.
- Bugs in the providers, in Reddit, or in 9router and other software you run next to the app.
