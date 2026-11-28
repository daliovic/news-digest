"""Reddit through its official OAuth API, app-only (task T1.1, Daly 2026-11-28).

Each user registers their own Reddit app (docs/reddit-setup.md). The app gets a token with the client
credentials grant, then reads `/r/<sub>/top?t=day` from oauth.reddit.com with a User-Agent in the form Reddit
asks for. Scores and comment counts come from the listing.

Rules:
- The client secret is read only here, when Reddit is fetched, and the token is kept in memory only (for its
  lifetime). Neither one is written to disk, to a log, to a warning or to an exception message.
- Requests are spaced by MIN_INTERVAL_S and follow the X-Ratelimit-Remaining and X-Ratelimit-Reset headers.
- A 401 gets one new token, once per run. A 403, a 429 or any other error stops Reddit: the run goes on
  without Reddit posts (none at all, also from subreddits read before the error) and records one warning.
- No [reddit] table or no secret: reddit sources are skipped with one warning.
"""

import base64
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from news_digest import __version__
from news_digest.config import RedditConfig
from news_digest.pipeline.fetch import Request, Response, Source, Transport, clean, keep_fresh, make_item

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
API_URL = "https://oauth.reddit.com"
WEB_URL = "https://www.reddit.com"
MIN_INTERVAL_S = 1.0  # the OAuth API allows about 100 requests a minute; one a second stays well under it
MAX_RESET_WAIT_S = 60.0  # when the rate limit is used up, wait for its reset only if it comes this soon
TOKEN_MARGIN_S = 60.0  # get a new token this long before the old one expires
EXTRA_POSTS = 5  # ask for a few more posts than `limit`, since pinned and NSFW posts are dropped
SETUP_HINT = "see docs/reddit-setup.md"


def user_agent(cfg: RedditConfig) -> str:
    """Reddit's form: <platform>:<app id>:<version> (by /u/<user name>)."""
    ua = f"{sys.platform}:news-digest:{__version__}"
    return f"{ua} (by /u/{cfg.user_agent_user})" if cfg.user_agent_user else ua


def read_secret(cfg: RedditConfig, environ: Mapping[str, str] | None = None) -> tuple[str | None, str]:
    """(secret, "") or (None, why not). `client_secret_env` wins over the file when the variable is set."""
    env = os.environ if environ is None else environ
    if cfg.client_secret_env and env.get(cfg.client_secret_env, "").strip():
        return env[cfg.client_secret_env].strip(), ""
    try:
        secret = cfg.client_secret_file.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None, f"no client secret file at {cfg.client_secret_file}"
    except (OSError, UnicodeDecodeError) as e:
        return None, f"cannot read the client secret file {cfg.client_secret_file} ({type(e).__name__})"
    if not secret:
        return None, f"the client secret file {cfg.client_secret_file} is empty"
    return secret, ""


@dataclass
class _Token:
    value: str
    expires_at: float  # on the `clock` of the client that got it


class TokenCache:
    """App-only tokens in memory, by client id, shared by the runs of one app process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokens: dict[str, _Token] = {}

    def get(self, client_id: str, now: float) -> str | None:
        with self._lock:
            token = self._tokens.get(client_id)
            return token.value if token and token.expires_at - TOKEN_MARGIN_S > now else None

    def put(self, client_id: str, value: str, expires_at: float) -> None:
        with self._lock:
            self._tokens[client_id] = _Token(value, expires_at)

    def drop(self, client_id: str) -> None:
        with self._lock:
            self._tokens.pop(client_id, None)


TOKENS = TokenCache()


class RedditStop(Exception):
    """Reddit cannot be read in this run. The message never holds the secret or the token."""


@dataclass
class RedditResult:
    results: list[tuple[Source, list[dict]]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def fetch_reddit(
    sources: list[Source],
    since: datetime,
    cfg: RedditConfig | None,
    transport: Transport,
    *,
    environ: Mapping[str, str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    tokens: TokenCache | None = None,
) -> RedditResult:
    """Read every reddit source in order. All or nothing: on a stop, no source has posts."""
    if not sources:
        return RedditResult()
    empty = [(s, []) for s in sources]
    skipped = f"Reddit: {len(sources)} subreddit(s) skipped"
    if cfg is None:
        return RedditResult(empty, [f"{skipped}: no [reddit] table in config ({SETUP_HINT})"])
    secret, why = read_secret(cfg, environ)
    if secret is None:
        return RedditResult(empty, [f"{skipped}: {why} ({SETUP_HINT})"])
    client = _Client(cfg, secret, transport, sleep, clock, tokens if tokens is not None else TOKENS)
    results = []
    try:
        for source in sources:
            results.append((source, keep_fresh(client.top(source), since, source.limit)))
    except RedditStop as e:
        return RedditResult(empty, [f"Reddit: {e}; this run has no Reddit posts"])
    return RedditResult(results)


def parse_listing(source: Source, data: bytes) -> list[dict]:
    """A Reddit listing as raw.json items. Pinned and NSFW posts are dropped."""
    listing = json.loads(data)
    if not isinstance(listing, dict) or listing.get("kind") != "Listing":
        raise ValueError("the answer is not a Reddit listing")
    out = []
    for child in listing.get("data", {}).get("children", []):
        d = child.get("data", {}) if isinstance(child, dict) else {}
        if child.get("kind") != "t3" or d.get("stickied") or d.get("over_18"):
            continue
        permalink = d.get("permalink") or ""
        discussion = WEB_URL + permalink if isinstance(permalink, str) and permalink.startswith("/r/") else None
        created = d.get("created_utc")
        published = datetime.fromtimestamp(created, tz=UTC) if isinstance(created, int | float) else None
        url = d.get("url") if isinstance(d.get("url"), str) and d["url"].startswith(("https://", "http://")) else None
        item = make_item(
            source,
            d.get("title"),
            url or discussion,
            published,
            d.get("selftext") if isinstance(d.get("selftext"), str) else "",
            score=d.get("score"),
            comments=d.get("num_comments"),
            discussion=discussion,
        )
        item["subreddit"] = source.subreddit
        out.append(item)
    return out


class _Client:
    def __init__(
        self,
        cfg: RedditConfig,
        secret: str,
        transport: Transport,
        sleep: Callable[[float], None],
        clock: Callable[[], float],
        tokens: TokenCache,
    ):
        self.cfg = cfg
        self._basic = base64.b64encode(f"{cfg.client_id}:{secret}".encode()).decode("ascii")
        self.transport = transport
        self.sleep = sleep
        self.clock = clock
        self.tokens = tokens
        self.user_agent = user_agent(cfg)
        self.last_request: float | None = None
        self.remaining: float | None = None
        self.reset_at: float | None = None
        self.renewed = False  # a 401 gets one new token, once per run

    # --- requests ---

    def _wait(self) -> None:
        now = self.clock()
        if self.remaining is not None and self.remaining < 1 and self.reset_at is not None and self.reset_at > now:
            wait = self.reset_at - now
            if wait > MAX_RESET_WAIT_S:
                raise RedditStop(f"the API rate limit is used up for {wait:.0f} s")
            self.sleep(wait)
            self.remaining = None
        elif self.last_request is not None and now - self.last_request < MIN_INTERVAL_S:
            self.sleep(MIN_INTERVAL_S - (now - self.last_request))

    def _send(self, req: Request) -> Response:
        self._wait()
        try:
            resp = self.transport(req)
        except urllib.error.HTTPError as e:
            self._note_limits(e.headers)
            raise
        finally:
            self.last_request = self.clock()
        self._note_limits(resp.headers)
        return resp

    def _note_limits(self, headers: Any) -> None:
        remaining = _float_header(headers, "x-ratelimit-remaining")
        reset = _float_header(headers, "x-ratelimit-reset")
        if remaining is not None:
            self.remaining = remaining
        if reset is not None:
            self.reset_at = self.clock() + reset

    # --- token ---

    def _token(self) -> str:
        cached = self.tokens.get(self.cfg.client_id, self.clock())
        if cached:
            return cached
        req = Request(
            TOKEN_URL,
            method="POST",
            headers={
                "User-Agent": self.user_agent,
                "Authorization": f"Basic {self._basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode("ascii"),
        )
        try:
            resp = self._send(req)
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403):
                raise RedditStop(
                    f"login failed (HTTP {e.code}); check reddit.client_id and the client secret ({SETUP_HINT})"
                ) from None
            raise RedditStop(f"the token request failed (HTTP {e.code})") from None
        except Exception as e:
            raise RedditStop(f"the token request failed ({_short_error(e)})") from None
        try:
            data = json.loads(resp.body)
            value, expires_in = data["access_token"], data.get("expires_in", 3600)
            if not isinstance(value, str) or not value or str(data.get("token_type", "")).lower() != "bearer":
                raise ValueError
            if not isinstance(expires_in, int | float) or expires_in <= 0:
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError):
            raise RedditStop("the token answer has no bearer access token") from None
        self.tokens.put(self.cfg.client_id, value, self.clock() + float(expires_in))
        return value

    # --- listing ---

    def top(self, source: Source) -> list[dict]:
        sub = source.subreddit or ""
        query = urllib.parse.urlencode({"t": "day", "limit": min(100, source.limit + EXTRA_POSTS), "raw_json": 1})
        url = f"{API_URL}/r/{sub}/top?{query}"
        resp = self._listing(url, sub)
        try:
            items = parse_listing(source, resp.body)
        except (ValueError, AttributeError, TypeError) as e:
            raise RedditStop(f"r/{sub}: bad answer ({_short_error(e)})") from None
        return items

    def _listing(self, url: str, sub: str) -> Response:
        while True:
            req = Request(url, headers={"User-Agent": self.user_agent, "Authorization": f"bearer {self._token()}"})
            try:
                return self._send(req)
            except urllib.error.HTTPError as e:
                if e.code == 401 and not self.renewed:
                    self.renewed = True
                    self.tokens.drop(self.cfg.client_id)
                    continue
                reason = {401: "the token was refused", 403: "access refused", 429: "rate limited"}.get(e.code, "")
                raise RedditStop(f"r/{sub}: HTTP {e.code}" + (f" ({reason})" if reason else "")) from None
            except RedditStop:
                raise
            except Exception as e:
                raise RedditStop(f"r/{sub}: {_short_error(e)}") from None


def _float_header(headers: Any, name: str) -> float | None:
    if headers is None:
        return None
    value = None
    for k, v in headers.items():
        if k.lower() == name:
            value = v
            break
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def _short_error(e: BaseException) -> str:
    return clean(f"{type(e).__name__}: {str(e)[:120]}")
