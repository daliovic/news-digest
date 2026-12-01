# Reddit setup

News Digest reads Reddit through Reddit's official OAuth API, app-only (no Reddit login of yours is used, and the
app never posts). Each user registers their own small Reddit app. Without it (no `[reddit]` table in config),
`reddit` sources are skipped quietly and everything else works: the digest shows no warning for it, and Settings and
`news-digest doctor` show one note that the subreddits are skipped, with a link to this page. With a `[reddit]`
table but no secret, the run shows one warning.

Reddit's API terms apply to your use: the [Developer Terms](https://redditinc.com/policies/developer-terms) and the
[Data API Terms](https://redditinc.com/policies/data-api-terms). Reddit may also ask you to request API access
before a new app works. News Digest reads only public listings (`/r/<sub>/top`), at most about one request a second,
for your own digest.

## 1. Register an app

Since late 2025, Reddit approves new API apps by hand, so creating one can fail (for example with a "max
clients" message, or a link to Reddit's API policy). If you already have an app at
<https://www.reddit.com/prefs/apps>, reuse its client id and secret. Otherwise, request API access from Reddit, or
leave Reddit off: the subreddits are skipped and everything else works.

1. Log in to Reddit and open <https://www.reddit.com/prefs/apps>.
2. Click "create another app" (or "are you a developer? create an app").
3. Name: for example `news-digest`. Type: **script**. Redirect URI: `http://localhost:8080` (it is not used, but
   the form needs one).
4. Click "create app". The **client id** is the short string under the app name ("personal use script"). The
   **secret** is next to "secret".

## 2. Save the secret in a file

The secret never goes into `config.toml` (the app refuses to start if it finds one there).

```sh
mkdir -p ~/.config/reddit
install -m 600 /dev/null ~/.config/reddit/client-secret
$EDITOR ~/.config/reddit/client-secret    # paste the secret, save
```

Or name an environment variable with `client_secret_env`; when that variable is set, it wins over the file.

## 3. Add a [reddit] table to config.toml

```toml
[reddit]
client_id = "your-app-client-id"
# client_secret_file = "~/.config/reddit/client-secret"   # the default
# client_secret_env = "REDDIT_CLIENT_SECRET"              # optional
user_agent_user = "your_reddit_name"                      # optional: Reddit asks for "(by /u/<name>)"
```

## 4. Add subreddits to sources.json

```json
{"section": "tech", "name": "r/homelab", "type": "reddit", "subreddit": "homelab", "limit": 5}
```

## How the app uses it

- It gets a token with the client credentials grant and keeps it in memory only, for its lifetime. The secret and
  the token are never written to disk, logs or warnings.
- It reads `https://oauth.reddit.com/r/<sub>/top?t=day` for each reddit source, one request a second, and follows
  Reddit's `X-Ratelimit-*` headers.
- Requests to Reddit never follow redirects, so the secret and the token go to Reddit only.
- A problem with one subreddit is shown as an error for that source, like a failed feed, and the other subreddits
  are still read: 403 (a private or quarantined subreddit), 404 (no such subreddit, or a banned one), a redirect
  (often a wrong name sent to the search page), or an answer that is not a listing. Check the `subreddit` names in
  `sources.json` when you see one.
- A refused token (401) gets one new token, once per run. A problem with Reddit itself stops Reddit for that run:
  a refused login (check `client_id` and the secret), a second 401, a 429 (rate limited), a rate limit that resets
  in more than a minute, a Reddit server error (5xx) or a network error. The posts already read are kept, the other
  subreddits are skipped, and the digest shows one warning.
