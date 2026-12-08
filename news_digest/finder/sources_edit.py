"""Accept: add a proposed feed to sources.json (spec section 10).

The file must pass `parse_sources` before and after the change. The new file is written at once (a temp file in
the same folder, then rename). The new source goes after the last source of its section. The file is written as
JSON with each source on one line; the top keys (`_comment`, `sections`) and their order are kept, other formatting
by hand (blank lines) is not.
"""

import json
from pathlib import Path
from typing import Any

from news_digest.finder.candidates import url_key
from news_digest.pipeline.collect import write_atomic
from news_digest.pipeline.fetch import SourcesError, parse_sources

DEFAULT_LIMIT = 10  # items kept per run from an added feed


class AcceptError(Exception):
    """The feed cannot be added (sources.json has problems, the section is unknown, or the feed is there)."""


def add_feed(path: Path, *, url: str, name: str, section: str) -> str:
    """Add an rss source to sources.json. Returns the name used (made unique). Raises AcceptError."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise AcceptError("sources.json does not exist yet; save your sources first") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise AcceptError(f"sources.json cannot be read ({type(e).__name__}); fix it in the editor first") from None
    try:
        sources = parse_sources(data, "sources.json")
    except SourcesError as e:
        raise AcceptError(f"sources.json has problems; fix them in the editor first ({e.errors[0]})") from None
    if section not in sources.sections:
        raise AcceptError(f"the section {section!r} is not in sources.json; choose one of its sections")
    key = url_key(url)
    for s in sources.sources:
        if s.url and url_key(s.url) == key:
            raise AcceptError(f"sources.json already has this feed (as {s.name})")
    name = unique_name(name, {s.name.lower() for s in sources.sources})
    entry = {"section": section, "name": name, "type": "rss", "limit": DEFAULT_LIMIT, "url": url}
    data["sources"] = insert_in_section(data["sources"], entry)
    text = dump_sources(data)
    try:
        parse_sources(json.loads(text), "sources.json")
    except SourcesError as e:  # the entry itself is refused (a bad URL): nothing is written
        raise AcceptError(f"the new entry does not pass the checks ({e.errors[0]})") from None
    write_atomic(path, text)
    return name


def insert_in_section(sources: list[dict], entry: dict) -> list[dict]:
    """The list with `entry` after the last source of its section (at the end when the section has none), so a
    file grouped by hand stays grouped."""
    last = max((i for i, s in enumerate(sources) if s.get("section") == entry["section"]), default=len(sources) - 1)
    return [*sources[: last + 1], entry, *sources[last + 1 :]]


def unique_name(name: str, taken: set[str]) -> str:
    """The name, or the name with " (2)", " (3)", ... when a source has it already (case-insensitive)."""
    name = " ".join(name.split()) or "New feed"
    if name.lower() not in taken:
        return name
    n = 2
    while f"{name} ({n})".lower() in taken:
        n += 1
    return f"{name} ({n})"


def dump_sources(data: dict[str, Any]) -> str:
    """sources.json as text: the top keys in their order, each source on one line."""
    parts = []
    for key, value in data.items():
        if key == "sources" and isinstance(value, list) and value:
            body = "[\n" + ",\n".join("    " + json.dumps(s, ensure_ascii=False) for s in value) + "\n  ]"
        else:
            body = json.dumps(value, ensure_ascii=False, indent=2).replace("\n", "\n  ")
        parts.append(f"  {json.dumps(key, ensure_ascii=False)}: {body}")
    return "{\n" + ",\n".join(parts) + "\n}\n"
