"""App rules on model output, on top of the JSON schema (spec section 4.2).

Each check returns a list of errors (empty when the data is valid). The errors are sent back to the model on
the retry, so they name the field and say what is wrong in plain words.

Rules for `rank`: known cluster ids, no kept id twice, a configured area, and a headline and a one-line note with
the text rules (`check_rank`). `same_as` is checked in `rank.ranked_stories`.

Text rules (`text_errors`): not empty, under the length cap, no web address (`http:`, `https:`, `://`, `www.`,
`mailto:`, or a host with a path like `a.example/x`, checked after NFKC normalization) and no em dash.
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

# Web addresses in text (owner decision, 2026-11-28: the stricter check). Text is NFKC-normalized first, so full-width
# letters, colons and slashes match too. HOST_WITH_PATH needs a dot, a last label that starts with a letter
# and a "/" right after it, so "Node.js", "9.1", "9.1/10", "v4.2.1" and "TCP/IP" are not hit.
URL_IN_TEXT = re.compile(r"(?i)https?:|://|www\.|mailto:")
HOST_WITH_PATH = re.compile(r"(?i)\b[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z][a-z0-9-]*/\S")
EM_DASH = "\u2014"

# Length caps per text field (characters).
TEXT_LIMITS = {
    "reason": 200,  # a source finder candidate (finder.candidates)
    "rank_note": 200,  # the prompt asks for RANK_NOTE_CHARS; the cap leaves room, so a slightly long note passes
    "rank_headline": 140,  # the prompt asks for RANK_HEADLINE_CHARS
}
RANK_NOTE_CHARS = 160
RANK_HEADLINE_CHARS = 100


def check_rank(data: Mapping[str, Any], cluster_ids: Iterable[str], area_ids: Iterable[str]) -> list[str]:
    """App rules for the `rank` answer: known cluster ids (kept and `same_as`), no kept id twice, a configured area,
    and a headline and a note with the text rules. The score range is in the schema. More entries than asked are
    not an error: the run keeps the best. `same_as` is never an error (a retry would cost a whole rank call):
    `rank.ranked_stories` ignores the ids it cannot use, with a warning, and merges the others."""
    errors: list[str] = []
    known, areas = set(cluster_ids), list(area_ids)
    seen: set[str] = set()
    for i, entry in enumerate(data.get("keep", [])):
        p = f"keep[{i}]"
        cid = entry["id"]
        if cid not in known:
            errors.append(f"{p}.id: unknown id {_q(cid)} (use only the ids of the cluster lines)")
        elif cid in seen:
            errors.append(f"{p}.id: id {_q(cid)} is repeated")
        seen.add(cid)
        if entry["area"] not in areas:
            errors.append(f"{p}.area: {_q(entry['area'])} is not one of {', '.join(areas)}")
        errors += text_errors(f"{p}.headline", "rank_headline", entry["headline"])
        errors += text_errors(f"{p}.note", "rank_note", entry["note"])
    return errors


def text_errors(path: str, kind: str, value: Any) -> list[str]:
    """A text field: a non-empty string, under its cap, with no URL and no em dash."""
    if not isinstance(value, str):
        return [f"{path}: must be text"]
    errors = []
    if not value.strip():
        errors.append(f"{path}: must not be empty")
    limit = TEXT_LIMITS[kind]
    if len(value) > limit:
        errors.append(f"{path}: is {len(value)} characters long, the most allowed is {limit}")
    match = has_web_address(value)
    if match is not None:
        errors.append(
            f"{path}: must not contain a web address ({_q(match)}); write names without '/' between them and put "
            "links in refs"
        )
    if EM_DASH in value:
        errors.append(f"{path}: must not contain an em dash; use a comma, a colon or two sentences")
    return errors


def has_web_address(text: str) -> str | None:
    """The first web address pattern found in the text (after NFKC normalization), or None."""
    normal = unicodedata.normalize("NFKC", text)
    found = URL_IN_TEXT.search(normal) or HOST_WITH_PATH.search(normal)
    return found[0] if found else None


def _q(value: Any, limit: int = 60) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 4] + "...'"


__all__ = ["TEXT_LIMITS", "check_rank", "has_web_address", "text_errors"]
