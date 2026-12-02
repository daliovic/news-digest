# Remote access

The app listens on this machine only. There are two ways to open it from another device: Tailscale (for a
machine you use yourself, like a laptop or a home server) and login mode (for a server behind a reverse proxy).
The [README](../README.md#remote-access) has the short version, and [docker.md](docker.md) the Docker setups.

## Tailscale (phone)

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
devices are refused: [architecture.md, section 7](architecture.md#7-security).

The local listener trusts every request it gets. If you forward `local_port` to other devices (for example a
`tailscale serve --tcp` forward from a Windows host), each device that reaches it can do what this machine can,
including saving providers. Forward it only on a tailnet with your own devices.

The archive is at `/archive` and the run page at `/run`. Bookmarks of the old `/runs` and `/jobs` still work
(they redirect).

## Add to the home screen

The app has a web app manifest and icons, so you can add it to the phone home screen. It then opens in its own
window, without the browser bar. Open the HTTPS MagicDNS name first (the `tailscale serve` URL, not the
`127.0.0.1` one), then:

- **Android (Chrome)**: menu (three dots), then "Add to Home screen" (or "Install app").
- **iPhone (Safari)**: the Share button, then "Add to Home Screen".

There is no offline mode and no service worker: the app needs Tailscale to be on, like in the browser. The
manifest and the icons pass the same checks as every page (Host allowlist and Tailscale login).

## Login mode (your own server)

To run the app on a server without Tailscale (for example on a VPS behind Caddy or another reverse proxy), use the
app's own login. The [Docker image](docker.md) sets it up on its first start; for the uv install, set it by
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

- Over HTTPS the app sends `Strict-Transport-Security: max-age=31536000`, so browsers use HTTPS only for a year.
  Behind a proxy it knows the request was HTTPS from `X-Forwarded-Proto`, read only from a proxy in
  `trusted_proxies`. Plain HTTP never gets it.
- Sessions last 30 days and are extended while you use them. The Account page changes the password and signs out
  the other sessions.
- After 5 failed logins in 15 minutes from one address or for one email, the login waits for a while (up to 15
  minutes), even with the right password. So anyone who knows your email can keep you locked out by trying wrong
  passwords. To get back in, wait 15 minutes, or restart the app (`news-digest serve`): the count is kept in
  memory only.
- Saving providers in Settings > AI providers (or on the setup page) needs an admin who entered the password in
  the last 10 minutes, because a changed server URL and key file could send a key to another server.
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
[architecture.md, section 7](architecture.md#7-security).
