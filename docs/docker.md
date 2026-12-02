# Docker

The Docker image is the install path for a server (a VPS, a home server, Coolify). On a laptop or in WSL, use the
uv install of the [README](../README.md#a-uv-laptop-wsl) instead.

The image runs the app in login mode (`[server] remote_access = "login"`): the app's own accounts and passwords,
behind a reverse proxy that gives HTTPS. See [Login mode](remote-access.md#login-mode-your-own-server).

What is in the image:

- Python 3.12 (Debian slim), ffmpeg, and the app with the `[radio]` extra, installed with uv from `uv.lock`.
- A non-root user `app` (uid and gid 10001).
- Two volumes. `/data` holds everything the app keeps: `config.toml`, the accounts, the runs, the episodes, the
  caches and the saved keys (encrypted). `NEWS_DIGEST_CONFIG=/data/config.toml`, so every `news-digest` command in
  the container finds it. `/keys` holds only the master key of the saved keys (see "Master key").
- A health check on `GET /healthz` (port 8765). The bundled music and the example profiles and sources.
- No key and no config. Keys are typed in Settings > AI providers (saved encrypted in `/data`), or come from files
  that you mount, or from environment variables.

Not in the image: `claude_cli` and `codex_cli`. The Claude Code and Codex CLIs and their logins are not in it, so
`[text] method = "claude_cli"` or `"codex_cli"` does not work there (`news-digest doctor` says so). Use an API
method (`openai_compat` or `anthropic_compat`, see [Text model](providers.md#text-model)), or use the uv install
for those methods. The same goes for `[source_finder]`: its default method is `claude_cli`, so set it to an API
method too if you want "Find sources".

## First start

You need Docker with the compose plugin. With the published image, a server needs only `compose.yaml`:

```sh
mkdir news-digest && cd news-digest
curl -fsSLO https://raw.githubusercontent.com/daliovic/news-digest/main/compose.yaml
mkdir -m 700 secrets                 # key files go here (see "Keys" below)
docker compose pull && docker compose up -d
docker compose logs app              # shows the next steps
```

CI pushes the image to `ghcr.io/daliovic/news-digest` on each version tag (`:<version>`, and `:latest` for a final
release). To pin a version, change `:latest` in `compose.yaml` to that version, for example `:0.1.0`.

`compose.yaml` has both `image: ghcr.io/daliovic/news-digest:latest` and `build: .`. Once the image is pulled,
`docker compose up -d` uses it and does not build. To build the image yourself instead, run this in a checkout of
this repo (it has the `Dockerfile`):

```sh
mkdir -m 700 secrets
docker compose up -d --build         # builds the image from the checkout, tags it with that name, then starts it
```

On the first start (no `/data/config.toml` yet), the container runs `news-digest init --docker`. It writes:

- `/data/config.toml` from the example config, with `data_dir = "/data"`, `remote_access = "login"`,
  `bind = "0.0.0.0"`, and `timezone` from the `TZ` variable of `compose.yaml`.
- `/data/profile.md` and `/data/sources.json`: the generic examples, or the Tunisia ones when the environment
  has `NEWS_DIGEST_EXAMPLES: tunisia`.

It never overwrites a file. A later start sees the config and starts the app directly.

Then:

1. Add the first admin. The password is asked twice and is never an argument:

   ```sh
   docker compose exec app news-digest user add --email you@example.com --admin
   ```

2. Edit `[server]` in the config: `hosts` (the public name the browser uses) and `trusted_proxies` (the reverse
   proxy's address). The sections below give the values for each setup.
3. `[text]` starts as OpenRouter with no model. Set its key and a model, or another API method, with a key file in
   `/run/secrets` (see "Keys" below), and `[tts]` too if you want the radio. An admin can also do this in the
   browser, on the setup page or in Settings > AI providers. Until `[text]` has a model, `doctor` fails on it and
   no digest runs.
4. Restart and check:

   ```sh
   docker compose restart app
   docker compose exec app news-digest doctor
   ```

### Edit the config

The image has no text editor. Copy the config out, edit it, and copy it back with `cat` (not `docker compose cp`:
it would give the file to your own user id, and the app could not read it any more):

```sh
docker compose exec -T app cat /data/config.toml > config.toml
# edit config.toml (it holds no keys)
docker compose exec -T app sh -c 'cat > /data/config.toml' < config.toml
docker compose restart app
```

Settings > AI providers edits the provider tables (`[text]`, `[tts]` and the others) from the browser.

## Keys

Never write a key in `compose.yaml` or in `config.toml` (the app refuses a key value in the config). Three ways:

**Saved in the browser (the simplest).** An admin pastes the key in the API key field of a provider block in Settings > AI
providers. The app saves it encrypted in `/data/keys.json` and never shows it again. It is used only for the
server it was saved for. Read "Master key" below: the key that opens them is in the `keys` volume.

**Key files (recommended).** `compose.yaml` mounts `./secrets` read only at `/run/secrets`. Put one key per file
there, readable only by the container's user (uid 10001). Copy a key file you already have, rather than typing the
key in a command (it would stay in your shell history). `install` copies the file and sets its owner and mode in
one step, so it works also after the folder belongs to uid 10001:

```sh
sudo install -m 600 -o 10001 -g 10001 ~/.config/openrouter/api-key secrets/openrouter-api-key
sudo chown 10001:10001 secrets       # once: the folder (mode 700) belongs to the container's user
```

To add or replace a key later, run the same `sudo install` line with the new file. To look at the folder, use
`sudo ls -l secrets` (your own user cannot read it any more).

Then point the config at it:

```toml
[text]
method = "openai_compat"
base_url = "https://openrouter.ai/api/v1"
model = "google/gemini-3.8-flash"
models = ["google/gemini-3.8-flash"]
api_key_file = "/run/secrets/openrouter-api-key"
```

**Environment variables.** Put the keys in a `.env` file next to `compose.yaml` (mode 600, never committed),
uncomment `env_file: .env` in `compose.yaml`, and name the variable in the config with
`api_key_env = "OPENROUTER_API_KEY"`. Anyone who can run `docker inspect` on the host can read these variables,
so key files are better.

## Master key

Saved keys are encrypted with a master key. The image keeps it in its own volume, `/keys`
(`NEWS_DIGEST_MASTER_KEY_DIR=/keys`): the first save creates `/keys/master.key` (mode 600), and `compose.yaml`
mounts the named volume `keys` there. So a backup of the `data` volume holds the encrypted keys but not the key
that opens them. Back up the `keys` volume too, but keep that copy apart from the data backups: without the master
key the saved keys cannot be read and must be typed again. The app refuses to make a new master key while
`keys.json` holds saved keys, so a lost `keys` volume gives a clear error, not silently unreadable keys.

`docker compose exec app news-digest doctor` names the master key source, and Settings > AI providers warns when the
master key in use sits in the data folder (for example `NEWS_DIGEST_MASTER_KEY_FILE` pointing into `/data`).

Upgrading from a pre-release image that kept the master key at `/data/master.key`: the new image looks for
`/keys/master.key`, so until you move the old file the saved keys cannot be read (Settings and doctor say so):

```sh
docker compose exec app mv /data/master.key /keys/
```

To keep the master key in a Docker secret instead:

1. Copy it out of the volume, into the `secrets` folder:

   ```sh
   docker compose exec -T app cat /keys/master.key > master.key
   sudo install -m 600 -o 10001 -g 10001 master.key secrets/master.key
   rm master.key
   ```

   No key saved yet? Make a new one first: `docker compose exec app news-digest keys new-master /keys/master.key`.
2. Uncomment `NEWS_DIGEST_MASTER_KEY_FILE: /run/secrets/master.key` under `environment:` in `compose.yaml`, run
   `docker compose up -d`, and check with `docker compose exec app news-digest doctor`.
3. Remove the old copy: `docker compose exec app rm /keys/master.key`.

To change the master key: when the app can write the master key file (the default `/keys/master.key`), run
`docker compose exec app news-digest keys rotate --new`. For a secret file: put the new key on the first line and
the old key on the second (`news-digest keys new-master PATH` writes a new key file), run `docker compose exec app
news-digest keys rotate`, then remove the old line. `news-digest keys list` shows the saved keys (never their
values).

What it protects: a copy of the `data` volume without the master key (a backup, a moved disk). What it does not:
someone who controls the running container or the host account can read the keys, because the app must decrypt
them to use them.

A hosted version for many users (Option B, later) must not create the master key by itself: it must refuse to
save keys until a secret or `NEWS_DIGEST_MASTER_KEY` is set.

## Setup A: Caddy on a VPS

Caddy runs on the host and gives HTTPS. The app's port is published on `127.0.0.1` only (as in `compose.yaml`),
so only Caddy reaches it.

Caddyfile:

```
news.example.com {
	reverse_proxy 127.0.0.1:8765
}
```

Caddy keeps the `Host` header and adds `X-Forwarded-For`. Connections from the host into a container come from the
gateway of the Docker network (for example `172.18.0.1`), not from `127.0.0.1`. Find it in the log, which shows
the address of each request (`172.18.0.1:51234 - "GET /login HTTP/1.1"`), with `docker compose logs app`. Then:

```toml
[server]
remote_access = "login"
bind = "0.0.0.0"
hosts = ["news.example.com"]
trusted_proxies = ["172.18.0.1"]     # the gateway seen in the log; the network's subnet (172.18.0.0/16) works too
secure_cookies = true
```

## Setup B: Coolify or Traefik

Traefik reaches the container over a Docker network, so do not publish the port at all: remove the `ports:` lines.

### Coolify

This runs the published image, so the server needs no checkout of this repo and builds nothing.

1. Make the host folders before the first deploy. They belong to the container's user (uid 10001), mode 700, and
   each key file is mode 600. Keep `data` and `keys` in separate folders (see "Master key"):

   ```sh
   sudo mkdir -p /srv/news-digest/data /srv/news-digest/keys /srv/news-digest/secrets
   sudo chmod 700 /srv/news-digest/data /srv/news-digest/keys /srv/news-digest/secrets
   sudo install -m 600 -o 10001 -g 10001 ~/openrouter-api-key /srv/news-digest/secrets/openrouter-api-key
   sudo chown 10001:10001 /srv/news-digest/data /srv/news-digest/keys /srv/news-digest/secrets
   ```

2. Point the DNS A record of the domain (for example `news.example.com`) to the server.
3. In Coolify, create a "Docker Compose Empty" resource (Coolify calls it a service) with this compose file. It has
   no `ports:` and no `build:`, and Coolify keeps absolute host paths as they are:

   ```yaml
   services:
     app:
       image: ghcr.io/daliovic/news-digest:0.1.0   # pin a version
       restart: unless-stopped
       init: true
       environment:
         - SERVICE_FQDN_APP_8765                     # Coolify: the domain of "app", container port 8765
         - TZ=UTC                                    # your time zone, written into the first config
       volumes:
         - /srv/news-digest/data:/data
         - /srv/news-digest/keys:/keys
         - /srv/news-digest/secrets:/run/secrets:ro
   ```

4. `SERVICE_FQDN_APP_8765` gives the `app` service a domain field. Set it to `https://news.example.com:8765`: the
   `:8765` tells Coolify the container port (Coolify then shows the domain without it). Coolify writes the Traefik
   labels and gets a Let's Encrypt certificate. Deploy.

**trusted_proxies with Coolify.** Coolify puts each compose resource on its own network, named after the resource
uuid, and attaches its proxy container (`coolify-proxy`) to it. Requests reach the app from the proxy's address on
that network, not on the `coolify` network. So `trusted_proxies` is the subnet of the resource network. The uuid
is in the container name, `app-<uuid>` (see `docker ps`):

```sh
docker network inspect <uuid> --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}'
```

```toml
[server]
remote_access = "login"
bind = "0.0.0.0"
hosts = ["news.example.com"]
trusted_proxies = ["10.0.5.0/24"]    # the subnet of the resource network (an example: use your own)
secure_cookies = true
```

The subnet stays the same when Coolify restarts the resource.

**Commands with Coolify.** There is no compose project folder of yours, so `docker compose exec app ...` in this
page does not work. Use `docker exec` with the container name `app-<uuid>`, or the Terminal tab of the resource in
Coolify:

- `docker compose exec app ...` becomes `docker exec app-<uuid> ...`.
- Add a user with `docker exec -it app-<uuid> news-digest user add --email you@example.com --admin`: the password
  is asked with no echo, so it needs `-it`.
- Edit the config:

  ```sh
  docker exec app-<uuid> cat /data/config.toml > config.toml
  # edit config.toml
  docker exec -i app-<uuid> sh -c 'cat > /data/config.toml' < config.toml
  ```

- Then restart: Restart in Coolify, or `docker restart app-<uuid>`.

A Restart in Coolify makes a new container. The data, the accounts, the config and `/keys/master.key` stay, since
they are in the host folders.

Backup: stop the resource in Coolify (or `docker stop app-<uuid>`), since `/data` holds SQLite files. Copy the
`data` folder and, apart, the `keys` folder, then start the resource again:

```sh
sudo tar -C /srv/news-digest/data -cf news-digest-data.tar .
sudo tar -C /srv/news-digest/keys -cf news-digest-keys.tar .   # keep this copy apart from the data backups
```

**Check.** `docker exec app-<uuid> news-digest doctor` shows `server.trusted_proxies` and `server.hosts` as ok. It
also warns that port 8765 is in use on `127.0.0.1`: that is expected while the app runs. Then check that the login
limit sees the real client addresses: 5 wrong logins from one machine give 429 on the 6th try, while a try from
another address still gets 401. If every address gets 429 together, `trusted_proxies` is wrong (the app sees only
the proxy). The access log shows the proxy's address on each line (`10.0.5.3:47900 - "GET /login HTTP/1.1"`): that
is normal, the login limit reads `X-Forwarded-For`.

### Traefik with labels

Without Coolify, on a network Traefik is attached to:

```yaml
services:
  app:
    # ... as in compose.yaml, without ports:
    networks: [proxy]
    labels:
      - traefik.enable=true
      - traefik.http.routers.news.rule=Host(`news.example.com`)
      - traefik.http.routers.news.entrypoints=websecure
      - traefik.http.routers.news.tls.certresolver=letsencrypt
      - traefik.http.services.news.loadbalancer.server.port=8765

networks:
  proxy:
    external: true
```

Traefik keeps the `Host` header and adds `X-Forwarded-For`. `trusted_proxies` is Traefik's address on that network,
or the network's subnet. Find it with `docker network inspect proxy` (with Coolify, use the resource network
instead, see above):

```toml
[server]
remote_access = "login"
bind = "0.0.0.0"
hosts = ["news.example.com"]
trusted_proxies = ["10.0.1.0/24"]    # the subnet of the shared network (an example: use your own)
secure_cookies = true
```

## Setup C: Tailscale sidecar

Not tested live yet: this setup is written from the Tailscale and Docker docs, and has not been run end to end.

A Tailscale container joins your tailnet and serves the app over HTTPS with `tailscale serve`. The app shares its
network, so nothing is published on the host.

The sidecar runs in kernel mode (`TS_USERSPACE: "false"`, with `NET_ADMIN` and `/dev/net/tun`), and the app
listens on `127.0.0.1` only. Why: in the default userspace mode, a tailnet peer could reach the app's port directly
and send a made-up `X-Forwarded-For` from the trusted `127.0.0.1`, which gets around the login limit per IP. With a
real network interface and the app on `127.0.0.1`, only what `tailscale serve` exposes (HTTPS on 443) is reachable
from the tailnet.

Login mode is still used here. The Tailscale identity headers (`remote_access = "tailscale"`) are only for the uv
install, where the app runs next to `tailscaled` on the same machine. In login mode the app ignores those headers,
so a sidecar in front is fine.

The files are in this repo: [deploy/tailscale/compose.yaml](../deploy/tailscale/compose.yaml) (the auth key comes
from `.env`, as `TS_AUTHKEY=...`, never from that file) and
[deploy/tailscale/tailscale/serve.json](../deploy/tailscale/tailscale/serve.json), which makes `tailscale serve`
send HTTPS on port 443 to `http://127.0.0.1:8765`. The README has the commands to
[download and start them](../README.md#c-docker-with-a-tailscale-sidecar-phone-access-no-open-port). To build the
app image from a checkout instead, run `docker build -t ghcr.io/daliovic/news-digest:latest .` first.

`tailscale serve` connects from `127.0.0.1` and adds `X-Forwarded-For`. The first start writes
`bind = "0.0.0.0"`: change it to `127.0.0.1` (see "Edit the config" above) and restart the app before you add the
first admin, so that nothing but `tailscale serve` reaches the app. Until then nobody can log in (there is no
account yet). The sidecar cannot simply stay stopped: the app runs in its network, so compose starts both. The config then reads:

```toml
[server]
remote_access = "login"
bind = "127.0.0.1"                   # only tailscale serve, in the same network namespace, reaches the app
hosts = ["news.your-tailnet.ts.net"]  # the MagicDNS name of the sidecar
trusted_proxies = ["127.0.0.1"]
secure_cookies = true
```

As extra defense, let the tailnet policy allow only port 443 to this node. For example, tag the sidecar
(`TS_EXTRA_ARGS: --advertise-tags=tag:news`, with an auth key that may use the tag) and allow only:

```json
{ "action": "accept", "src": ["autogroup:member"], "dst": ["tag:news:443"] }
```

## Port and hosts

- Keep `[server] port = 8765` in the config: the health check and the examples use it. To use another port on the
  host, change only the left side of `ports:` (for example `"127.0.0.1:9000:8765"`).
- The app answers only the `Host` names it knows: `127.0.0.1:8765`, `localhost:8765` and `[server] hosts`. To open
  the app straight from the host on another port (a test without the proxy), add that name too, for example
  `hosts = ["127.0.0.1:9000"]`. On plain HTTP, browsers still keep the Secure cookie for `127.0.0.1` and
  `localhost`, so `secure_cookies` can stay `true` for such a test.

## Upgrade, backup and logs

- Upgrade: `git pull && docker compose up -d --build` for an image built from the checkout, or
  `docker compose pull && docker compose up -d` for the published image. The data and the config are in the
  volume.
- Backup: stop the app, then copy the volume:

  ```sh
  docker compose stop app
  docker compose run --rm -T --no-deps --entrypoint tar app -C /data -cf - . > news-digest-data.tar
  docker compose start app
  ```

- Logs: `docker compose logs -f app`. Health: `docker compose ps` shows `healthy` once `/healthz` answers.
- To keep the data in a folder on the host instead of a named volume, use `./data:/data` and give that folder to
  the container's user first: `mkdir -m 700 data && sudo chown 10001:10001 data`.
