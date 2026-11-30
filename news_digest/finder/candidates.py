"""The `source_finder` task's inputs and app rules (spec section 10).

Inputs of the task (a dict):
- `profile`: the reader profile (Markdown written by the reader);
- `areas`: the configured areas, a list of `config.Area`; `language`: the digest language code;
- `sections`: the sections of `sources.json`, a dict of id to title;
- `known_urls`: the URLs of the current sources and of every proposal already made, so they are not proposed;
- `max_candidates`: the most candidates the answer may have.

The model's output is only data for the app's feed check: URLs and short labels. Nothing here trusts it.
"""

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from news_digest.config import LANGUAGE
from news_digest.pipeline.fetch import normalize_url, safe_url
from news_digest.pipeline.validate import URL_IN_TEXT, text_errors

MAX_URL_CHARS = 500
MAX_SITE_NAME_CHARS = 80
CREDENTIALS = re.compile(r"^[a-z][a-z0-9+.-]*://[^/?#]*@", re.IGNORECASE)


@dataclass(frozen=True)
class Candidate:
    url: str
    site_name: str
    area: str
    section: str
    language: str
    reason: str

    @property
    def key(self) -> str:
        """The normalized URL: the one identity of a candidate, a source and a proposal."""
        return url_key(self.url)


def url_key(url: str) -> str:
    """The URL as compared with sources and proposals (fetch.normalize_url: no tracking parameters, fragment or
    trailing slash; scheme and host in lower case)."""
    return normalize_url(url)


def check_candidates(data: Mapping[str, Any], inputs: Mapping[str, Any]) -> list[str]:
    """App rules on top of the schema. Duplicates of known feeds are not errors: the feed check skips them."""
    errors: list[str] = []
    found = data.get("candidates", [])
    most = inputs["max_candidates"]
    if len(found) > most:
        errors.append(f"candidates: has {len(found)} candidates, the most allowed is {most}")
    areas = {a.id for a in inputs["areas"]}
    sections = set(inputs["sections"])
    seen: set[str] = set()
    for i, c in enumerate(found):
        p = f"candidates[{i}]"
        url = c["url"]
        if len(url) > MAX_URL_CHARS:
            errors.append(f"{p}.url: is longer than {MAX_URL_CHARS} characters")
        elif not safe_url(url) or safe_url(url) != url or CREDENTIALS.match(url):
            errors.append(f"{p}.url: must be an http or https URL without spaces, user name or password")
        elif url_key(url) in seen:
            errors.append(f"{p}.url: repeats an earlier candidate")
        seen.add(url_key(url))
        errors += _site_name_errors(f"{p}.site_name", c["site_name"])
        if c["area"] not in areas:
            errors.append(f"{p}.area: must be one of {', '.join(sorted(areas))}")
        if c["section"] not in sections:
            errors.append(f"{p}.section: must be one of {', '.join(sorted(sections))}")
        if not LANGUAGE.match(c["language"]):
            errors.append(f"{p}.language: must be a language code like en, fr or ar")
        errors += text_errors(f"{p}.reason", "reason", c["reason"])
    return errors


def _site_name_errors(path: str, value: str) -> list[str]:
    if not value.strip():
        return [f"{path}: must not be empty"]
    if len(value) > MAX_SITE_NAME_CHARS:
        return [f"{path}: is {len(value)} characters long, the most allowed is {MAX_SITE_NAME_CHARS}"]
    if URL_IN_TEXT.search(unicodedata.normalize("NFKC", value)):
        return [f"{path}: must be a name, not a web address"]
    return []


def candidates_of(data: Mapping[str, Any]) -> list[Candidate]:
    """The candidates of a checked answer."""
    return [
        Candidate(c["url"], c["site_name"].strip(), c["area"], c["section"], c["language"], c["reason"].strip())
        for c in data.get("candidates", [])
    ]
