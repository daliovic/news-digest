"""radio_script: the section plan and the checks on the script (spec section 7, steps 1 to 3).

Section plan (`build_plan`), in this order:
- `intro`: greeting, date and overview (the digest overview);
- `act`: only when "For you" has stories with status `act`;
- one section per configured area with content (its "For you" stories that are not `act`, then its section
  items), in the order of the areas in config;
- `world`: the "Also happening" headlines, if any;
- `outro`.
Forum posts (section `forums`) are not part of the radio: they are discussions, not news to read out.

When the plan has more than `max_sections` sections, the two neighbouring content sections (areas and `world`)
with the smallest digest text together are merged, again and again, until the count fits. This gives the
prototype's 7 sections (intro, act, Tunisia life, money, work + security + stack, life + world, outro). Only when
no content pair is left (a very small `max_sections`) is `act` merged with its neighbour too. A merged section
keeps the order of its parts and has the id `<id>+<id>`.

Checks on the script (`check_script`), each error naming the section:
- the section ids and their order match the plan;
- no digits (ASCII, Arabic-Indic or Persian): numbers are written as words;
- for the `msa-tunisia` rules, at least `min_diacritics_ratio` of the Arabic letters of each section carry a
  diacritic;
- each section fits the limit of the TTS provider (`section_limit`, see `provider_section_limit`). It runs only
  when the other checks pass, so a script that is retried anyway costs no countTokens call.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from news_digest.config import Area
from news_digest.tts.base import TooLong, TtsProvider, TtsRequest

INTRO = "intro"
ACT = "act"
WORLD = "world"
OUTRO = "outro"
FIXED_IDS = (INTRO, ACT, WORLD, OUTRO)  # config.RADIO_SECTION_IDS refuses these as area ids
MERGE_JOIN = "+"
MIN_SECTIONS = 3  # intro, one middle section, outro

# The digest fields a section may use (the overview goes to `intro`). Refs, slugs, links and URLs are left out.
STORY_FIELDS = ("headline", "summary", "impact", "action", "basis")
ITEM_FIELDS = ("headline", "note")

# Digits the script must not contain: ASCII, Arabic-Indic and Extended Arabic-Indic (Persian).
DIGIT = re.compile(r"[0-9\u0660-\u0669\u06f0-\u06f9]")
# Arabic letters (hamza to yeh, tatweel excluded) and the marks that count as a diacritic on them: tanween,
# short vowels, shadda, sukun, the other combining marks of the block, and the superscript alef.
ARABIC_LETTER = re.compile(r"[\u0621-\u063f\u0641-\u064a\u0671]")
DIACRITIC = re.compile(r"[\u064b-\u065f\u0670]")

# Words per minute of speech, for the length target. msa-tunisia: the approved prototype episode had about 740
# words in 6:39 of voice (gemini-3.8-flash-tts, Aoede). plain: a usual news reading pace in English.
WORDS_PER_MINUTE = {"msa-tunisia": 110, "plain": 150}

SectionLimit = Callable[[str], None]  # raises tts.base.TooLong when the section is over the provider limit


@dataclass(frozen=True)
class PlanSection:
    """One section of the plan: what the script must say there, and the digest text it may use."""

    id: str
    kind: str  # "intro", "act", "area", "world", "outro", or "merged"
    titles: tuple[str, ...]  # area titles ("act now", "also happening" for the fixed ones)
    entries: tuple[dict[str, Any], ...] = ()  # digest text: stories and items, without refs or URLs

    @property
    def size(self) -> int:
        """Characters of digest text, used to pick the sections to merge."""
        return sum(len(v) for e in self.entries for k, v in e.items() if k not in ("type", "status") and v)


def build_plan(digest: Mapping[str, Any], areas: Sequence[Area], max_sections: int) -> list[PlanSection]:
    """The section plan of a digest (digest.json v2), with at most `max_sections` sections."""
    if max_sections < MIN_SECTIONS:
        raise ValueError(f"max_sections must be at least {MIN_SECTIONS}")
    for_you = list(digest.get("for_you") or [])
    items_by_area = {s["id"]: list(s.get("items") or []) for s in digest.get("sections") or []}

    overview = digest.get("overview") or ""
    plan = [PlanSection(INTRO, INTRO, ("introduction",), ({"type": "overview", "text": overview},) if overview else ())]
    act = [_story(s) for s in for_you if s.get("status") == "act"]
    if act:
        plan.append(PlanSection(ACT, ACT, ("act now",), tuple(act)))
    for area in areas:
        entries = [_story(s) for s in for_you if s.get("area") == area.id and s.get("status") != "act"]
        entries += [_item(i) for i in items_by_area.get(area.id, [])]
        if entries:
            plan.append(PlanSection(area.id, "area", (area.title,), tuple(entries)))
    also = [_item(i) for i in items_by_area.get("also", [])]
    if also:
        plan.append(PlanSection(WORLD, WORLD, ("also happening",), tuple(also)))
    plan.append(PlanSection(OUTRO, OUTRO, ("closing",)))
    return merge_to_fit(plan, max_sections)


def merge_to_fit(plan: Sequence[PlanSection], max_sections: int) -> list[PlanSection]:
    """Merge the smallest neighbouring middle sections until the plan has at most `max_sections`."""
    plan = list(plan)
    while len(plan) > max_sections:
        pairs = [i for i in range(1, len(plan) - 2) if ACT not in (plan[i].id, plan[i + 1].id)]
        if not pairs:  # only act and one content section are left between intro and outro
            pairs = list(range(1, len(plan) - 2))
        if not pairs:
            raise ValueError(f"the plan cannot have fewer than {len(plan)} sections")
        i = min(pairs, key=lambda k: plan[k].size + plan[k + 1].size)  # the first pair wins a tie
        plan[i : i + 2] = [_merge(plan[i], plan[i + 1])]
    return plan


def section_text(section: Mapping[str, Any]) -> str:
    """The text of one script section, as the TTS layer gets it: its lines, one per line."""
    return "\n".join(line["text"].strip() for line in section["lines"])


def diacritics_ratio(text: str) -> float | None:
    """The share of Arabic letters followed by a diacritic, or None when the text has no Arabic letter."""
    letters = marked = 0
    for m in ARABIC_LETTER.finditer(text):
        letters += 1
        if DIACRITIC.match(text, m.end()):
            marked += 1
    return marked / letters if letters else None


def check_script(
    data: Mapping[str, Any],
    plan: Sequence[PlanSection],
    *,
    rules: str,
    min_diacritics_ratio: float,
    section_limit: SectionLimit,
) -> list[str]:
    """The rule errors of a radio script (empty when it is valid). `data` already passed the schema."""
    errors: list[str] = []
    sections = list(data["sections"])
    got = [s["id"] for s in sections]
    want = [p.id for p in plan]
    if got != want:
        errors.append(f"sections: the ids must be exactly {', '.join(want)} in this order, got {', '.join(got)}")

    for n, section in enumerate(sections):
        where = f"sections[{n}] ({section['id']})"
        for k, line in enumerate(section["lines"]):
            text = line["text"]
            if not text.strip():
                errors.append(f"{where}.lines[{k}].text: is empty")
            digits = sorted(set(DIGIT.findall(text)))
            if digits:
                errors.append(f"{where}.lines[{k}].text: has digits ({' '.join(digits)}); write numbers as words")
        if rules == "msa-tunisia":
            ratio = diacritics_ratio(section_text(section))
            if ratio is None:
                errors.append(f"{where}: has no Arabic text")
            elif ratio < min_diacritics_ratio:
                errors.append(
                    f"{where}: only {ratio:.0%} of the Arabic letters carry a diacritic, at least "
                    f"{min_diacritics_ratio:.0%} are needed; write full diacritics on every word"
                )
    if errors:
        return errors

    for n, section in enumerate(sections):
        try:
            section_limit(section_text(section))
        except TooLong as e:
            errors.append(f"sections[{n}] ({section['id']}): too long for the voice provider ({e}); make it shorter")
    return errors


def provider_section_limit(
    provider: TtsProvider, *, language: str, voice: str, style: str = "", model: str = ""
) -> SectionLimit:
    """The per-section limit check of the TTS layer, for one section at a time.

    It runs the provider's `validate()` (Gemini: countTokens on the exact request body, which spends no TTS
    quota; OpenAI-compatible: the character limit). Only `TooLong` is a script error. Other TTS errors (a
    rejected voice or style field, no key, provider down) are not about the script, so they pass through and
    stop the task instead of asking the model to rewrite.
    """

    def check(text: str) -> None:
        provider.validate(TtsRequest(sections=[text], language=language, voice=voice, style=style, model=model))

    return check


def _story(story: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": "story", "status": story.get("status")} | {k: story[k] for k in STORY_FIELDS if story.get(k)}


def _item(item: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": "item", "status": item.get("status")} | {k: item[k] for k in ITEM_FIELDS if item.get(k)}


def _merge(a: PlanSection, b: PlanSection) -> PlanSection:
    return PlanSection(f"{a.id}{MERGE_JOIN}{b.id}", "merged", a.titles + b.titles, a.entries + b.entries)
