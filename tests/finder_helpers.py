"""Helpers for the source finder tests: synthetic feeds, a local feed server and a FakeText answer."""

import datetime as dt
import shutil
from email.utils import format_datetime
from pathlib import Path

from news_digest.config import parse_config
from news_digest.pipeline.articles import ALLOWED_PORTS, Guard
from tests.local_http import base_url, loopback_guard, names

FIXTURES = Path(__file__).resolve().parent / "fixtures"
NOW = dt.datetime(2026, 11, 30, 12, 0, tzinfo=dt.UTC)
SUMMARY = "A readable summary of the story, long enough to count as text the digest can use for the reader. " * 2


def rss(recent: int, old: int = 0, *, title: str = "Example Feed", desc: str = SUMMARY, prefix: str = "") -> bytes:
    """An RSS 2.0 feed with `recent` items in the last days and `old` items from two months ago."""
    items = []
    for i in range(recent + old):
        when = NOW - (dt.timedelta(days=i % 10 + 1) if i < recent else dt.timedelta(days=60 + i))
        items.append(
            f"<item><title>{prefix}Story {i}</title><link>https://news.example/{i}</link>"
            f"<pubDate>{format_datetime(when)}</pubDate><description>{desc}</description></item>"
        )
    body = f'<?xml version="1.0"?><rss version="2.0"><channel><title>{title}</title>{"".join(items)}</channel></rss>'
    return body.encode()


def atom(recent: int) -> bytes:
    entries = "".join(
        f"<entry><title>Post {i}</title><link href='https://blog.example/{i}'/>"
        f"<updated>{(NOW - dt.timedelta(days=i + 1)).isoformat()}</updated><summary>{SUMMARY}</summary></entry>"
        for i in range(recent)
    )
    return f'<feed xmlns="http://www.w3.org/2005/Atom"><title>Atom Blog</title>{entries}</feed>'.encode()


XML = {"Content-Type": "application/rss+xml"}


def guard_for(server, private: dict[str, list[str]] | None = None):
    """The test guard: the production rule (ports 80 and 443 too) plus the local server; `private` names resolve
    to those addresses, so a refusal comes from the address rule."""
    local = loopback_guard(server, resolve=names(private or {}))
    return Guard(ports=local.ports | ALLOWED_PORTS, allow=local.allow, resolve=local.resolve)


def feed_url(server, path: str) -> str:
    return f"{base_url(server)}{path}"


def candidate(url: str, name: str = "Example News", *, area: str = "security", section: str = "security") -> dict:
    return {"url": url, "site_name": name, "area": area, "section": section, "language": "en",
            "reason": "Covers security news for the tools in the profile."}  # fmt: skip


def finder_data_dir(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURES / "v1" / "profile.md", root / "profile.md")
    shutil.copy(FIXTURES / "sources.json", root / "sources.json")
    return root


def finder_config(data_dir: Path, **finder):
    data = {
        "data_dir": str(data_dir),
        "timezone": "Africa/Tunis",
        "server": {"port": 8790},
        "text": {"method": "claude_cli", "model": "sonnet", "models": ["haiku", "sonnet", "opus"]},
        "source_finder": finder,
    }
    return parse_config(data, data_dir / "config.toml")
