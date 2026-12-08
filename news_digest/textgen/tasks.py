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

Inputs of the `rank` task (the v2 flow, a dict): `areas`, `language`, `profile` and `feedback` as above; `clusters`,
the list of compact cluster lines (`pipeline.cluster.Cluster.line`: `id`, `title`, `area`, `source`, `sources`,
and `shown` when set); `per_area`, the stories each area section shows; `keep_max`, the most stories to return.

Inputs of the `radio_script` task (a dict):
- `plan`: the section plan, a list of `radio.script.PlanSection` (`build_plan`);
- `radio`: the `config.RadioConfig` (`script_rules`, `language`, `target_minutes`, `min_diacritics_ratio`);
- `run_date`: the `datetime.date` of the digest;
- `flow`: "classic" or "v2" (the data part of the prompt; default "classic");
- `profile`: the reader profile (Markdown, may be empty), so the script knows who the listener is;
- `section_limit`: the per-section TTS limit check (`radio.script.provider_section_limit`).

Inputs of the `source_finder` task: see `finder/candidates.py`.

Fetched content goes inside `<untrusted_data>` as JSON lines. `<`, `>` and `&` are escaped in those lines, so
an item can never close the block or open a new one.
"""

import json
import re
from functools import cache
from importlib import resources
from typing import Any

from news_digest.finder.candidates import check_candidates
from news_digest.pipeline.validate import (
    RANK_HEADLINE_CHARS,
    RANK_NOTE_CHARS,
    check_digest,
    check_rank,
    check_shortlist,
    dropped_sections,
)
from news_digest.radio.script import WORDS_PER_MINUTE, check_script
from news_digest.textgen.base import Task

LANGUAGE_NAMES = {"en": "English", "fr": "French", "ar": "Arabic", "de": "German", "es": "Spanish", "it": "Italian"}
ARTICLE_KEYS = ("ref", "source_ref", "status", "text")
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


def system_prompt(name: str, inputs: dict) -> str:
    """The system prompt of `shortlist` or `digest`."""
    areas = inputs["areas"]
    return render(
        load_prompt(name),
        {
            "safety": load_prompt("safety").strip(),
            "language": language_name(inputs["language"]),
            "for_you_max": str(inputs["for_you_max"]),
            "areas": "\n".join(f"- `{a.id}`: {a.title}" for a in areas),
            "area_ids": ", ".join(f"`{a.id}`" for a in areas),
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


def user_input(inputs: dict, *, with_articles: bool) -> str:
    """The user input of `shortlist` and `digest`."""
    rows = brief_lines(inputs["brief"])
    if with_articles:
        rows += [{"type": "shortlist", "ref": p["ref"], "reason": p["reason"]} for p in inputs["shortlist"]]
        rows += [{"type": "article", **{k: a[k] for k in ARTICLE_KEYS}} for a in inputs["articles"]]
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


def rank_system_prompt(inputs: dict) -> str:
    areas = inputs["areas"]
    return render(
        load_prompt("rank"),
        {
            "safety": load_prompt("safety").strip(),
            "language": language_name(inputs["language"]),
            "areas": "\n".join(f"- `{a.id}`: {a.title}" for a in areas),
            "area_ids": ", ".join(f"`{a.id}`" for a in areas),
            "keep_max": str(inputs["keep_max"]),
            "per_area": str(inputs["per_area"]),
            "headline_chars": str(RANK_HEADLINE_CHARS),
            "note_chars": str(RANK_NOTE_CHARS),
        },
    )


def rank_user_input(inputs: dict) -> str:
    """The profile, then the cluster lines and the feedback as untrusted data. No history: the flow drops the
    stories already shown in code."""
    rows = [{"type": "cluster", **line} for line in inputs["clusters"]]
    feedback = inputs["feedback"]
    for kind in ("muted_topics", "more_like", "less_like"):
        rows += [{"type": "feedback", "kind": kind, "text": text} for text in feedback.get(kind, [])]
    data = "\n".join(data_line(r) for r in rows)
    profile = inputs["profile"].strip() or "(no profile)"
    return f"<reader_profile>\n{profile}\n</reader_profile>\n\n<untrusted_data>\n{data}\n</untrusted_data>\n"


# The `data` part of the radio prompt: the digest text of a classic run, or the stories of a v2 run.
RADIO_DATA_LINES = {
    "classic": (
        "- The other lines are the text of the digest, each with the `section` that may use it: the `overview` of "
        "the day\n  (for `intro`), `story` lines (a `headline`, a `summary`, the `impact` on the listener, an "
        "`action` they could\n  take and a `basis` that names the sources) and `item` lines (a `headline` and "
        "sometimes a `note`)."
    ),
    "v2": """- The other lines are today's stories, each with the `section` that may use it. `story` lines are the main
  stories: a `headline`, a `note` on why it matters to the listener, the `sources` that report it and, when the
  app could read it, the `article` text: take the facts of the story from it. `item` lines are shorter: a
  `headline`, a `note` and the `sources`. There is no `overview`: `intro` previews the main stories.""",
}


def radio_system_prompt(inputs: dict) -> str:
    radio = inputs["radio"]
    rules = render(load_prompt(f"radio_rules_{radio.script_rules}"), {"language": language_name(radio.language)})
    return render(
        load_prompt("radio_script"),
        {
            "safety": load_prompt("safety").strip(),
            "rules": rules.strip(),
            "data_lines": RADIO_DATA_LINES[inputs.get("flow", "classic")],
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

RANK = Task(
    name="rank",
    schema=load_schema("rank"),
    system=rank_system_prompt,
    user=rank_user_input,
    check=lambda data, inputs: check_rank(data, [c["id"] for c in inputs["clusters"]], [a.id for a in inputs["areas"]]),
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

TASKS: dict[str, Task] = {t.name: t for t in (SHORTLIST, DIGEST, RANK, RADIO_SCRIPT, SOURCE_FINDER)}
