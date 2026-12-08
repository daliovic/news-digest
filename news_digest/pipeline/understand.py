"""Stage A of the two-stage digest: one short, profile independent note per article, cached (plan 7.2 item 2).

`[digest] pipeline = "two_stage"` adds this step between "read" and "digest" (pipeline/digest.py). For each article
that was read (`ok`), the `understand` task writes a note: `language` (of the article), `summary` (in our own
words, in the output language), `key_facts`, `entities` and `topics`. The digest task (stage B) then reads the
notes instead of the article text.

Calls: the articles that have no cached note are sent in batches of at most BATCH_MAX per call (and at most the
task's `max_input_tokens`). One run usually needs one call: a run reads at most `for_you_max` articles (8 by
default), and every call repeats the system prompt, so one call per article would pay it up to 8 times. Each
note is still cached on its own. Articles of private sources (see Privacy) are batched apart from the others, so
no cached note is written by a call that saw private text.

Cache (`article_understandings` in app.db): the key is the hash of
- the canonical URL of the article (`canonical_url`: final URL, tracking parameters, fragment and trailing slash
  removed, query sorted),
- the hash of the article text as read (`content_hash`),
- the output language (`[general] language`),
- the prompt version (`textgen.tasks.understand_prompt_version()`: any change to the prompt, the safety rule,
  the schema or the caps gives a new version, so old notes are not used).
A row keeps its provenance: method, model asked for, model that answered, created_at, and the tokens and cost
of the call that wrote it (shared by `batch_size` notes). Notes older than CACHE_DAYS are not used, and each run
deletes them.

Privacy (plan 7.3): the task input holds only the article title and text: no profile, history or feedback, so
nothing written around the reader enters the cache. An article from a private source is processed but its note
is never written to the cache (`PrivacyRule`): a source whose feed URL carries a token, or an item or article
URL that carries one (`has_token`). There is no "private" flag on sources yet. A source that is not in
sources.json any more counts as private.
"""

import datetime as dt
import hashlib
import json
import re
import sqlite3
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from news_digest.pipeline.articles import ARTICLE_TEXT_CHARS
from news_digest.pipeline.brief import estimate_tokens
from news_digest.pipeline.fetch import TITLE_CHARS, TRACKING_PARAMS, Sources, SourcesError, load_sources
from news_digest.textgen.base import MAX_ERRORS_SHOWN, TextResult, Usage, retry_input
from news_digest.textgen.tasks import NOTE_KEYS, UNDERSTAND, data_line, understand_prompt_version

CACHE_DAYS = 30  # owner decision 2026-12-02 (plan 7.5, question 3)
BATCH_MAX = 8  # articles per call
# Tracking parameters on top of fetch.TRACKING_PARAMS (which the brief dedupe uses, unchanged).
MORE_TRACKING = re.compile(r"^(mc_cid|mc_eid|igshid|_ga|_gl|ocid|smid|sr_share|spm|mkt_tok|cmp|share)$", re.IGNORECASE)
# A query parameter whose name says it carries a secret, a personal access token or a user (Reddit private RSS
# feeds are `?feed=<token>&user=<name>`). `feed` alone is not in the list: WordPress feeds use `?feed=rss2`; a
# random `feed` value is caught by RANDOM_PART.
TOKEN_PARAM = re.compile(r"token|secret|auth|sig|key|pass|session|credential|private|user|^uid$|^hash$", re.IGNORECASE)
# A part of a path segment or query value (split on "-", "_", "." and "~") that looks random: 16 or more letters
# and digits with both kinds, or 20 or more hex digits. Slugs are words, so their parts are short.
RANDOM_PART = re.compile(r"^(?=[A-Za-z0-9]*[0-9])(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{16,}$|^[0-9a-fA-F]{20,}$")
DEFAULT_PORTS = {"http": 80, "https": 443}
# The error list of a retry, at its largest (one line of 300 two-byte characters per error shown).
RETRY_RESERVE = retry_input("", ["\u0628" * 300] * MAX_ERRORS_SHOWN)


# --- URLs and keys ----------------------------------------------------------------------------------------


def canonical_url(url: str) -> str:
    """The URL as the cache knows it: lowercase scheme and host, no default port, no user info, no fragment, no
    trailing slash, no tracking parameters, and the other query parameters sorted."""
    try:
        p = urllib.parse.urlsplit(url.strip())
        port = p.port
    except ValueError:
        return url.strip()
    scheme = p.scheme.lower()
    host = (p.hostname or "").lower()
    if port is not None and port != DEFAULT_PORTS.get(scheme):
        host = f"{host}:{port}"
    query = sorted(
        (k, v)
        for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
        if not TRACKING_PARAMS.match(k) and not MORE_TRACKING.match(k)
    )
    path = p.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit((scheme, host, path, urllib.parse.urlencode(query), ""))


def has_token(url: str | None) -> bool:
    """True when the URL carries user info (`user:pass@`), a query parameter named like a token, key or user, or
    a path segment or query value that looks random (`looks_random`)."""
    if not url:
        return False
    try:
        p = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return True  # not a URL we understand: never shared
    if p.username is not None or p.password is not None:
        return True
    query = urllib.parse.parse_qsl(p.query, keep_blank_values=True)
    if any(TOKEN_PARAM.search(k) for k, _ in query):
        return True
    return any(looks_random(part) for part in [*p.path.split("/"), *(v for _, v in query)])


def looks_random(text: str) -> bool:
    """True when a part of `text` (split on "-", "_", "." and "~") looks like a token (RANDOM_PART)."""
    return any(RANDOM_PART.match(part) for part in re.split(r"[-_.~]", text))


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CacheKey:
    url: str  # canonical URL
    content_hash: str
    language: str
    prompt_version: str

    @property
    def id(self) -> str:
        parts = (self.url, self.content_hash, self.language, self.prompt_version)
        return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def cache_key(url: str, text: str, language: str, prompt_version: str | None = None) -> CacheKey:
    version = prompt_version if prompt_version is not None else understand_prompt_version()
    return CacheKey(canonical_url(url), content_hash(text), language, version)


# --- privacy ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PrivacyRule:
    """Which articles may be written to the cache. `public_sources`: names of the sources whose feed URL carries
    no token; every other source (private, or unknown) is private."""

    public_sources: frozenset[str] = frozenset()

    @classmethod
    def from_sources(cls, sources: Sources | None) -> "PrivacyRule":
        if sources is None:
            return cls()
        return cls(frozenset(s.name for s in sources.sources if not has_token(s.url)))

    @classmethod
    def from_file(cls, path: Path) -> "PrivacyRule":
        """From sources.json; a file that cannot be read makes every source private (nothing is cached)."""
        try:
            return cls.from_sources(load_sources(path))
        except SourcesError:
            return cls()

    def is_private(self, item: Mapping[str, Any] | None, article_url: str) -> bool:
        """An article is private when its item is unknown, when the item's source or any source it is also in
        is private, or when the item URL or the article URL carries a token."""
        if item is None:
            return True
        names = [str(item.get("source", "")), *(str(n) for n in item.get("also_in") or ())]
        if any(name not in self.public_sources for name in names):
            return True
        return has_token(str(item.get("url") or "")) or has_token(article_url)


# --- the cache --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Provenance:
    method: str
    model: str
    answered_model: str | None
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
    batch_size: int


class NoteCache:
    """The `article_understandings` table. `now` gives an aware datetime; notes older than `lifetime` are expired."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        now: Callable[[], dt.datetime],
        lifetime: dt.timedelta = dt.timedelta(days=CACHE_DAYS),
    ):
        self.conn = conn
        self.now = now
        self.lifetime = lifetime

    def _oldest(self) -> str:
        return _utc(self.now() - self.lifetime)

    def get(self, key: CacheKey) -> dict | None:
        row = self.conn.execute(
            "SELECT note FROM article_understandings WHERE cache_key = ? AND created_at >= ?",
            (key.id, self._oldest()),
        ).fetchone()
        return json.loads(row["note"]) if row else None

    def put(self, key: CacheKey, note: Mapping[str, Any], prov: Provenance) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO article_understandings (cache_key, url, content_hash, language, prompt_version, "
            "note, method, model, answered_model, created_at, input_tokens, output_tokens, cost_usd, batch_size) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key.id,
                key.url,
                key.content_hash,
                key.language,
                key.prompt_version,
                json.dumps({k: note[k] for k in NOTE_KEYS}, ensure_ascii=False),
                prov.method,
                prov.model,
                prov.answered_model,
                _utc(self.now()),
                prov.input_tokens,
                prov.output_tokens,
                prov.cost_usd,
                prov.batch_size,
            ),
        )

    def purge(self) -> int:
        """Delete the expired notes. Returns how many."""
        return self.conn.execute("DELETE FROM article_understandings WHERE created_at < ?", (self._oldest(),)).rowcount


def _utc(moment: dt.datetime) -> str:
    return moment.astimezone(dt.UTC).isoformat(timespec="seconds")


# --- the step ---------------------------------------------------------------------------------------------


@dataclass
class UnderstandOutcome:
    """`notes`: article ref -> note (NOTE_KEYS). `stats`: counts for the job log and digest.json."""

    notes: dict[str, dict] = field(default_factory=dict)
    usage: Usage = field(default_factory=lambda: Usage(0, 0, 0.0))
    stats: dict[str, int] = field(default_factory=dict)


Call = Callable[[dict], tuple[TextResult, str, str | None]]  # inputs -> (result, method, model asked for)


def understand_articles(
    articles: Iterable[Mapping[str, Any]],
    items: Mapping[str, Mapping[str, Any]],
    language: str,
    cache: NoteCache,
    privacy: PrivacyRule,
    call: Call,
    max_input_tokens: int,
) -> UnderstandOutcome:
    """Notes for the `ok` articles of a run: from the cache, else from the `understand` task through `call`.

    `items` are the raw.json items by ref (for the title and the privacy check). `call(inputs)` runs the task
    and returns its result with the method and model it used. New notes of public articles are written to the
    cache; notes of private ones are used for this run only.
    """
    out = UnderstandOutcome()
    cache.purge()
    version = understand_prompt_version()
    todo: list[tuple[dict, CacheKey, bool]] = []  # (task input article, key, private)
    readable = [a for a in articles if a.get("status") == "ok" and a.get("text")]
    for a in readable:
        ref, text, url = str(a["ref"]), str(a["text"]), str(a.get("url") or "")
        item = items.get(str(a.get("source_ref")))
        key = cache_key(url, text, language, version)
        private = privacy.is_private(item, url)
        note = cache.get(key)
        if note is not None:
            out.notes[ref] = note
            continue
        title = str((item or {}).get("title") or "")
        todo.append(({"ref": ref, "title": title, "text": text}, key, private))
    calls = 0
    # Private articles never share a call with public ones: a public note written next to a private text could
    # carry a fact from it into the cache.
    public = [t for t in todo if not t[2]]
    private_todo = [t for t in todo if t[2]]
    batches = _batches(public, language, max_input_tokens) + _batches(private_todo, language, max_input_tokens)
    for batch in batches:
        result, method, model = call({"language": language, "articles": [t[0] for t in batch]})
        calls += 1
        out.usage = out.usage + result.usage
        notes = {n["ref"]: n for n in result.data["articles"]}
        answered = result.answered_models[-1] if result.answered_models else None
        prov = Provenance(
            method,
            model or "",
            answered,
            result.usage.input_tokens,
            result.usage.output_tokens,
            result.usage.cost_usd,
            len(batch),
        )
        for article, key, private in batch:
            note = {k: notes[article["ref"]][k] for k in NOTE_KEYS}
            out.notes[article["ref"]] = note
            if not private:
                cache.put(key, note, prov)
    out.stats = {
        "articles": len(readable),
        "cached": len(readable) - len(todo),
        "new": len(todo),
        "private": sum(1 for t in todo if t[2]),
        "calls": calls,
    }
    return out


def _batches(
    todo: list[tuple[dict, CacheKey, bool]], language: str, max_input_tokens: int
) -> list[list[tuple[dict, CacheKey, bool]]]:
    """Batches of at most BATCH_MAX articles whose estimated input fits `max_input_tokens` (see `pack`)."""
    costs = [estimate_tokens(data_line({"type": "article", **entry[0]})) for entry in todo]
    out, start = [], 0
    for size in pack(costs, language, max_input_tokens):
        out.append(todo[start : start + size])
        start += size
    return out


def pack(costs: list[int], language: str, max_input_tokens: int) -> list[int]:
    """The sizes of the batches for articles of these estimated token `costs`, in order: at most BATCH_MAX per
    batch, and the system prompt, the rows and room for the retry's error list within `max_input_tokens`. An
    article that does not fit alone still gets its own call. The worst case estimate of Settings uses it too."""
    overhead = estimate_tokens(UNDERSTAND.system({"language": language})) + estimate_tokens(RETRY_RESERVE)
    budget = max(0, max_input_tokens - overhead)
    sizes: list[int] = []
    size = used = 0
    for cost in costs:
        if size and (size >= BATCH_MAX or used + cost > budget):
            sizes.append(size)
            size = used = 0
        size += 1
        used += cost
    if size:
        sizes.append(size)
    return sizes


def worst_case_calls(articles: int, language: str, max_input_tokens: int) -> int:
    """The most understand calls for `articles` articles of the largest size (ARTICLE_TEXT_CHARS of a two-byte
    character and a title of TITLE_CHARS), with the batching of `pack`, for the worst split between public and
    private articles (they are batched apart)."""
    wide = "\u0628"  # ARABIC LETTER BEH: 2 UTF-8 bytes, the worst case per character
    row = {"type": "article", "ref": "a99", "title": wide * TITLE_CHARS, "text": wide * ARTICLE_TEXT_CHARS}
    cost = estimate_tokens(data_line(row))
    calls = [len(pack([cost] * n, language, max_input_tokens)) for n in range(articles + 1)]
    return max(calls[n] + calls[articles - n] for n in range(articles + 1))
