"""A recorded-response transport for fetch tests. No test opens a network connection."""

import email.message
import urllib.error
from collections.abc import Callable
from pathlib import Path

from news_digest.pipeline.fetch import Request, Response

FEEDS = Path(__file__).resolve().parent / "fixtures" / "feeds"
TOKEN_URL = "https://www.reddit.com/api/v1/access_token"

# A part of the URL -> fixture file, for the sources in tests/fixtures/sources.json.
FIXTURE_ROUTES = {
    "https://security.example.com/feed.xml": "rss.xml",
    "https://blog.example.org/atom.xml": "atom.xml",
    "https://hn.algolia.com/": "hn.json",
    "https://lobste.rs/hottest.json": "lobsters.json",
    "https://news.google.com/rss/search": "gnews.xml",
    "https://oauth.reddit.com/r/examplehomelab/top": "reddit.json",
    TOKEN_URL: "reddit-token.json",
}

Reply = Response | Exception | Callable[[Request], Response]


def http_error(url: str, code: int, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    reasons = {401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 429: "Too Many Requests", 500: "Error"}
    return urllib.error.HTTPError(url, code, reasons.get(code, "Error"), msg, None)


class FakeTransport:
    """Answers by URL prefix (the longest matching one). `routes` values: a fixture file name, a Response, an
    exception, or a list of those (one per call, the last one repeats). Unknown URLs get a 404. Every request
    is recorded."""

    def __init__(self, routes: dict[str, object] | None = None):
        self.routes = dict(FIXTURE_ROUTES if routes is None else routes)
        self.requests: list[Request] = []
        self._calls: dict[str, int] = {}

    def __call__(self, req: Request) -> Response:
        self.requests.append(req)
        for prefix, reply in sorted(self.routes.items(), key=lambda kv: -len(kv[0])):  # the longest prefix wins
            if req.url.startswith(prefix):
                if isinstance(reply, list):
                    n = self._calls.get(prefix, 0)
                    self._calls[prefix] = n + 1
                    reply = reply[min(n, len(reply) - 1)]
                return self._answer(req, reply)
        raise http_error(req.url, 404)

    def _answer(self, req: Request, reply: object) -> Response:
        if isinstance(reply, str):
            return Response(200, {}, (FEEDS / reply).read_bytes())
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, Response):
            return reply
        return reply(req)

    def urls(self, prefix: str = "") -> list[str]:
        return [r.url for r in self.requests if r.url.startswith(prefix)]
