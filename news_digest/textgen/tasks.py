"""The text tasks: prompt files, schemas and app rules (architecture 3.5).

Inputs of the `rank` task (a dict): `areas` (the configured areas, a list of `config.Area`), `language` (a
language code), `profile` (the reader profile, Markdown written by the reader), `feedback` (a dict with the lists
`muted_topics`, `more_like` and `less_like`); `clusters`, the list of compact cluster lines
(`pipeline.cluster.Cluster.line`: `id`, `title`, `area`, `source`, `sources`, and `shown` when set); `per_area`,
the most stories an area section shows; `keep_max`, the most stories to return.

Inputs of the `radio_script` task (a dict):
- `plan`: the section plan, a list of `radio.script.PlanSection` (`build_plan`);
- `radio`: the `config.RadioConfig` (`script_rules`, `language`, `target_minutes`, `min_diacritics_ratio`);
- `run_date`: the `datetime.date` of the digest;
- `profile`: the reader profile (Markdown, may be empty), so the script knows who the listener is;
- `section_limit`: the per-section TTS limit check (`radio.script.provider_section_limit`).

Inputs of the `search_plan` task: `areas`, `profile`, `run_date`, `muted_topics` (feedback), `max_queries` (the
news searches of the budget) and `window_hours`.

Inputs of the `extract` task: `language`; `stories`, dicts with `id` and `title`; `pages`, dicts with `id`,
`story` (a story id), `outlet` and `text` (the page text read through the SSRF guard).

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
    FACT_CHARS,
    MAX_FACTS,
    RANK_HEADLINE_CHARS,
    RANK_NOTE_CHARS,
    SEARCH_QUERY_CHARS,
    check_extract,
    check_rank,
    check_search_plan,
)
from news_digest.radio.script import WORDS_PER_MINUTE, check_script, length_budget
from news_digest.textgen.base import Task

LANGUAGE_NAMES = {"en": "English", "fr": "French", "ar": "Arabic", "de": "German", "es": "Spanish", "it": "Italian"}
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


def data_line(value: dict[str, Any]) -> str:
    """One JSON line of untrusted data, with `<`, `>` and `&` escaped (still valid JSON)."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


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


def radio_system_prompt(inputs: dict) -> str:
    radio = inputs["radio"]
    rules = render(load_prompt(f"radio_rules_{radio.script_rules}"), {"language": language_name(radio.language)})
    target_words = radio.target_minutes * WORDS_PER_MINUTE[radio.script_rules]
    budget = length_budget(inputs["plan"], target_words)
    return render(
        load_prompt("radio_script"),
        {
            "safety": load_prompt("safety").strip(),
            "rules": rules.strip(),
            "section_ids": ", ".join(f"`{p.id}`" for p in inputs["plan"]),
            # the length the budget asks for (the sum of its parts), so the prompt never gives two totals
            "minutes": str(max(1, round(budget.words / WORDS_PER_MINUTE[radio.script_rules]))),
            "words": str(budget.words),
            "story_words": str(budget.story_words),
            "item_words": str(budget.item_words),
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


def search_plan_system_prompt(inputs: dict) -> str:
    areas = inputs["areas"]
    return render(
        load_prompt("search_plan"),
        {
            "safety": load_prompt("safety").strip(),
            "areas": "\n".join(f"- `{a.id}`: {a.title}" for a in areas),
            "area_ids": ", ".join(f"`{a.id}`" for a in areas),
            "max_queries": str(inputs["max_queries"]),
            "window_hours": str(inputs["window_hours"]),
            "query_chars": str(SEARCH_QUERY_CHARS),
        },
    )


def search_plan_user_input(inputs: dict) -> str:
    """The profile, then the date and the muted topics as untrusted data."""
    day = inputs["run_date"]
    rows: list[dict] = [{"type": "run", "date": day.isoformat(), "weekday": day.strftime("%A")}]
    rows += [{"type": "feedback", "kind": "muted_topics", "text": t} for t in inputs.get("muted_topics", [])]
    data = "\n".join(data_line(r) for r in rows)
    profile = inputs["profile"].strip() or "(no profile)"
    return f"<reader_profile>\n{profile}\n</reader_profile>\n\n<untrusted_data>\n{data}\n</untrusted_data>\n"


def extract_system_prompt(inputs: dict) -> str:
    return render(
        load_prompt("extract"),
        {
            "safety": load_prompt("safety").strip(),
            "language": language_name(inputs["language"]),
            "max_facts": str(MAX_FACTS),
            "fact_chars": str(FACT_CHARS),
        },
    )


def extract_user_input(inputs: dict) -> str:
    """The stories and the pages read, all untrusted data. No profile: the facts do not depend on the reader."""
    rows = [{"type": "story", "id": s["id"], "title": s["title"]} for s in inputs["stories"]]
    rows += [{"type": "page", **page} for page in inputs["pages"]]
    data = "\n".join(data_line(r) for r in rows)
    return f"<untrusted_data>\n{data}\n</untrusted_data>\n"


SEARCH_PLAN = Task(
    name="search_plan",
    schema=load_schema("search_plan"),
    system=search_plan_system_prompt,
    user=search_plan_user_input,
    check=lambda data, inputs: check_search_plan(data, [a.id for a in inputs["areas"]]),
)

EXTRACT = Task(
    name="extract",
    schema=load_schema("extract"),
    system=extract_system_prompt,
    user=extract_user_input,
    check=lambda data, inputs: check_extract(data, [p["id"] for p in inputs["pages"]]),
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

TASKS: dict[str, Task] = {t.name: t for t in (SEARCH_PLAN, RANK, EXTRACT, RADIO_SCRIPT, SOURCE_FINDER)}
