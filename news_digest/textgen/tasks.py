"""The text tasks: prompt files, schemas and app rules (architecture 3.5).

Inputs of the `shortlist` and `digest` tasks (a dict):
- `context`: the `pipeline.validate.RunContext` the output is checked against;
- `areas`: the configured areas, a list of `config.Area`; `for_you_max`: int; `language`: a language code;
- `profile`: the reader profile (Markdown written by the reader);
- `brief`: the text of `brief.txt`;
- `history`: a list of dicts with `run`, `slug`, `area`, `status`, `headline`;
- `feedback`: a dict with the lists `muted_topics`, `more_like` and `less_like`;
- `digest` only: `shortlist` (the list of `{ref, reason}` picks) and `articles` (the list of
  `{ref, source_ref, status, text}` from `articles.json`, without URLs).
- `DIGEST_TWO_STAGE` (stage B of the two-stage digest, also named `digest`): the same inputs, but each entry of
  `articles` has the note of stage A (`language`, `summary`, `key_facts`, `entities`, `topics`) instead of
  `text`. An article without text (not `ok`) has only `ref`, `source_ref` and `status`.

Inputs of the `understand` task (stage A, profile independent): `language` (the output language code) and
`articles`, a list of `{ref, title, text}`. Nothing about the reader goes in: its notes are cached
(`pipeline.understand`). `UNDERSTAND_PROMPT_VERSION` names the prompt and schema it uses; it is part of the
cache key, so any change to them makes new notes.

Inputs of the `radio_script` task (a dict):
- `plan`: the section plan, a list of `radio.script.PlanSection` (`build_plan`);
- `radio`: the `config.RadioConfig` (`script_rules`, `language`, `target_minutes`, `min_diacritics_ratio`);
- `run_date`: the `datetime.date` of the digest;
- `profile`: the reader profile (Markdown, may be empty), so the script knows who the listener is;
- `section_limit`: the per-section TTS limit check (`radio.script.provider_section_limit`).

Inputs of the `source_finder` task: see `finder/candidates.py`.

Fetched content goes inside `<untrusted_data>` as JSON lines. `<`, `>` and `&` are escaped in those lines, so
an item can never close the block or open a new one.
"""

import hashlib
import json
import re
from functools import cache
from importlib import resources
from typing import Any

from news_digest.finder.candidates import check_candidates
from news_digest.pipeline.validate import (
    TEXT_LIMITS,
    UNDERSTAND_MAX_ENTITIES,
    UNDERSTAND_MAX_FACTS,
    UNDERSTAND_MAX_TOPICS,
    check_digest,
    check_shortlist,
    check_understand,
    dropped_sections,
)
from news_digest.radio.script import WORDS_PER_MINUTE, check_script
from news_digest.textgen.base import Task

LANGUAGE_NAMES = {"en": "English", "fr": "French", "ar": "Arabic", "de": "German", "es": "Spanish", "it": "Italian"}
ARTICLE_KEYS = ("ref", "source_ref", "status", "text")
NOTE_KEYS = ("language", "summary", "key_facts", "entities", "topics")  # a stage A note, without its ref
# The `article` lines and the security rule of the digest prompt: the article text (one-stage digest), or the
# notes of stage A (two-stage digest).
ARTICLE_LINES = {
    "text": """- `article` lines: articles the app read for the shortlisted stories, each with its own `aN` ref, the
  `source_ref` of the brief item it was read from, a `status` and the text. `ok` means the text was read;
  `paywall`, `failed` and `feed_only` mean only the feed text is known.""",
    "notes": """- `article` lines: articles the app read for the shortlisted stories, each with its own `aN` ref, the
  `source_ref` of the brief item it was read from and a `status`. An `ok` article has a note written from its
  text: `language` (of the article), `summary`, `key_facts`, `entities` and `topics`. `paywall`, `failed` and
  `feed_only` mean only the feed text is known.""",
}
SECURITY_HINT = {
    "text": """6. For security stories, look in the article for the affected products and versions, and whether a fix
   exists: that is what the reader needs to act.""",
    "notes": """6. For security stories, look in the article's key facts for the affected products and versions, and
   whether a fix exists: that is what the reader needs to act.""",
}
# Bump UNDERSTAND_VERSION when the meaning of a note changes without a prompt or schema change (for example new
# input fields); any change to the prompt, the safety rule or the schema already gives a new version.
UNDERSTAND_VERSION = 1
PLACEHOLDER = re.compile(r"\{\{([a-z_]+)\}\}")


@cache
def _read(folder: str, name: str) -> str:
    return resources.files("news_digest.textgen").joinpath(folder, name).read_text(encoding="utf-8")


def load_prompt(name: str) -> str:
    return _read("prompts", f"{name}.md")


@cache
def load_schema(name: str) -> dict:
    return json.loads(_read("schemas", f"{name}.json"))


def render(template: str, values: dict[str, str]) -> str:
    """Fill `{{name}}` placeholders. A placeholder without a value is an error."""

    def fill(m: re.Match) -> str:
        if m[1] not in values:
            raise KeyError(f"prompt placeholder without a value: {m[1]}")
        return values[m[1]]

    return PLACEHOLDER.sub(fill, template)


def language_name(code: str) -> str:
    base = code.split("-", 1)[0]
    return LANGUAGE_NAMES.get(base, f"the language with code {code}")


def system_prompt(name: str, inputs: dict, articles: str = "text") -> str:
    """The system prompt of `shortlist` or `digest`. `articles` says what the `article` lines hold: "text" or
    "notes" (stage B of the two-stage digest)."""
    areas = inputs["areas"]
    return render(
        load_prompt(name),
        {
            "safety": load_prompt("safety").strip(),
            "language": language_name(inputs["language"]),
            "for_you_max": str(inputs["for_you_max"]),
            "areas": "\n".join(f"- `{a.id}`: {a.title}" for a in areas),
            "area_ids": ", ".join(f"`{a.id}`" for a in areas),
            "article_lines": ARTICLE_LINES[articles],
            "security_hint": SECURITY_HINT[articles],
        },
    )


def data_line(value: dict[str, Any]) -> str:
    """One JSON line of untrusted data, with `<`, `>` and `&` escaped (still valid JSON)."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


def brief_lines(brief: str) -> list[dict]:
    lines = []
    for line in brief.splitlines():
        if not line or line.startswith("# "):
            continue
        if line.startswith("## "):
            lines.append({"type": "group", "name": line[3:].strip()})
        elif not line.startswith("#"):
            lines.append({"type": "brief", "ref": line.split(" | ", 1)[0].strip(), "line": line})
    return lines


def user_input(inputs: dict, *, with_articles: bool, notes: bool = False) -> str:
    """The user input of `shortlist` and `digest`. `notes`: the `article` rows hold the notes of stage A
    instead of the text (stage B of the two-stage digest)."""
    rows = brief_lines(inputs["brief"])
    if with_articles:
        rows += [{"type": "shortlist", "ref": p["ref"], "reason": p["reason"]} for p in inputs["shortlist"]]
        rows += [_article_row(a, notes) for a in inputs["articles"]]
    rows += [
        {"type": "history", **{k: h.get(k) for k in ("run", "slug", "area", "status", "headline")}}
        for h in inputs["history"]
    ]
    feedback = inputs["feedback"]
    for kind in ("muted_topics", "more_like", "less_like"):
        rows += [{"type": "feedback", "kind": kind, "text": text} for text in feedback.get(kind, [])]
    data = "\n".join(data_line(r) for r in rows)
    profile = inputs["profile"].strip() or "(no profile)"
    return f"<reader_profile>\n{profile}\n</reader_profile>\n\n<untrusted_data>\n{data}\n</untrusted_data>\n"


def _article_row(article: dict, notes: bool) -> dict:
    if not notes:
        return {"type": "article", **{k: article[k] for k in ARTICLE_KEYS}}
    row = {"type": "article", **{k: article[k] for k in ("ref", "source_ref", "status")}}
    row.update({k: article[k] for k in NOTE_KEYS if k in article})
    return row


def understand_system_prompt(inputs: dict) -> str:
    return render(load_prompt("understand"), _understand_values(inputs["language"]))


def _understand_values(language: str) -> dict[str, str]:
    return {
        "safety": load_prompt("safety").strip(),
        "language": language_name(language),
        "max_facts": str(UNDERSTAND_MAX_FACTS),
        "max_entities": str(UNDERSTAND_MAX_ENTITIES),
        "max_topics": str(UNDERSTAND_MAX_TOPICS),
        "summary_chars": str(TEXT_LIMITS["article_summary"]),
        "fact_chars": str(TEXT_LIMITS["key_fact"]),
        "entity_chars": str(TEXT_LIMITS["entity"]),
        "topic_chars": str(TEXT_LIMITS["topic"]),
    }


def understand_user_input(inputs: dict) -> str:
    """Only the articles: no profile, history or feedback (the notes are profile independent and cached)."""
    rows = [{"type": "article", "ref": a["ref"], "title": a["title"], "text": a["text"]} for a in inputs["articles"]]
    data = "\n".join(data_line(r) for r in rows)
    return f"<untrusted_data>\n{data}\n</untrusted_data>\n"


@cache
def understand_prompt_version() -> str:
    """`<UNDERSTAND_VERSION>-<hash>`: the hash covers the prompt template, the safety rule, the schema and the
    length caps, so a change to any of them gives a new version (and new cache keys)."""
    parts = [
        load_prompt("understand"),
        load_prompt("safety"),
        json.dumps(load_schema("understand"), sort_keys=True),
        json.dumps(_understand_values("en"), sort_keys=True),
    ]
    digest = hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()
    return f"{UNDERSTAND_VERSION}-{digest[:12]}"


def radio_system_prompt(inputs: dict) -> str:
    radio = inputs["radio"]
    rules = render(load_prompt(f"radio_rules_{radio.script_rules}"), {"language": language_name(radio.language)})
    return render(
        load_prompt("radio_script"),
        {
            "safety": load_prompt("safety").strip(),
            "rules": rules.strip(),
            "section_ids": ", ".join(f"`{p.id}`" for p in inputs["plan"]),
            "target_minutes": str(radio.target_minutes),
            "target_words": str(radio.target_minutes * WORDS_PER_MINUTE[radio.script_rules]),
        },
    )


def radio_user_input(inputs: dict) -> str:
    day = inputs["run_date"]
    rows: list[dict] = [{"type": "run", "date": day.isoformat(), "weekday": day.strftime("%A")}]
    for p in inputs["plan"]:
        rows.append({"type": "section", "id": p.id, "kind": p.kind, "titles": list(p.titles)})
    for p in inputs["plan"]:
        rows += [{**entry, "section": p.id} for entry in p.entries]
    data = "\n".join(data_line(r) for r in rows)
    profile = inputs["profile"].strip() or "(no profile)"
    return f"<reader_profile>\n{profile}\n</reader_profile>\n\n<untrusted_data>\n{data}\n</untrusted_data>\n"


def radio_check(data: Any, inputs: dict) -> list[str]:
    radio = inputs["radio"]
    return check_script(
        data,
        inputs["plan"],
        rules=radio.script_rules,
        min_diacritics_ratio=radio.min_diacritics_ratio,
        section_limit=inputs["section_limit"],
    )


def finder_system_prompt(inputs: dict) -> str:
    areas, sections = inputs["areas"], inputs["sections"]
    return render(
        load_prompt("source_finder"),
        {
            "language": language_name(inputs["language"]),
            "max_candidates": str(inputs["max_candidates"]),
            "areas": "\n".join(f"- `{a.id}`: {a.title}" for a in areas),
            "area_ids": ", ".join(f"`{a.id}`" for a in areas),
            "sections": "\n".join(f"- `{k}`: {v}" for k, v in sections.items()),
            "section_ids": ", ".join(f"`{k}`" for k in sections),
        },
    )


def finder_user_input(inputs: dict) -> str:
    """The profile and the known feed URLs (escaped JSON lines, like untrusted data, so no URL can close the
    block). The section titles come from sources.json and are in the system prompt."""
    profile = inputs["profile"].strip() or "(no profile)"
    known = "\n".join(data_line({"url": url}) for url in inputs["known_urls"])
    return f"<reader_profile>\n{profile}\n</reader_profile>\n\n<known_feeds>\n{known}\n</known_feeds>\n"


SHORTLIST = Task(
    name="shortlist",
    schema=load_schema("shortlist"),
    system=lambda inputs: system_prompt("shortlist", inputs),
    user=lambda inputs: user_input(inputs, with_articles=False),
    check=lambda data, inputs: check_shortlist(data, inputs["context"]),
)

DIGEST = Task(
    name="digest",
    schema=load_schema("digest"),
    system=lambda inputs: system_prompt("digest", inputs),
    user=lambda inputs: user_input(inputs, with_articles=True),
    check=lambda data, inputs: check_digest(data, inputs["context"]),
    retry_warnings=lambda previous, data, inputs: dropped_sections(previous, data, inputs["context"]),
)

# Stage B of the two-stage digest: the digest task over the notes of stage A. Its name is `digest`, so it uses
# the [text.tasks.digest] config and writes the same run files; it is not in TASKS (`generate` gets the object).
DIGEST_TWO_STAGE = Task(
    name="digest",
    schema=load_schema("digest"),
    system=lambda inputs: system_prompt("digest", inputs, articles="notes"),
    user=lambda inputs: user_input(inputs, with_articles=True, notes=True),
    check=lambda data, inputs: check_digest(data, inputs["context"]),
    retry_warnings=lambda previous, data, inputs: dropped_sections(previous, data, inputs["context"]),
)

UNDERSTAND = Task(
    name="understand",
    schema=load_schema("understand"),
    system=understand_system_prompt,
    user=understand_user_input,
    check=lambda data, inputs: check_understand(data, [a["ref"] for a in inputs["articles"]]),
)

RADIO_SCRIPT = Task(
    name="radio_script",
    schema=load_schema("radio_script"),
    system=radio_system_prompt,
    user=radio_user_input,
    check=radio_check,
)

SOURCE_FINDER = Task(
    name="source_finder",
    schema=load_schema("source_finder"),
    system=finder_system_prompt,
    user=finder_user_input,
    check=check_candidates,
    web_search=True,  # the one task that may get the provider's web search tool (spec section 10)
)

TASKS: dict[str, Task] = {t.name: t for t in (SHORTLIST, DIGEST, UNDERSTAND, RADIO_SCRIPT, SOURCE_FINDER)}
