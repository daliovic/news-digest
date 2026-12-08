"""radio_script: the section plan and the checks on the script (spec section 7, steps 1 to 3).

Section plan (`build_plan`): `intro`, one section per configured area with stories (in the order of the areas in
config), then `outro`. The entries of an area section are the stories of its digest section: a `story` for each
story of `top` (the ones whose article was read), with its `headline`, `note`, `sources` and the `article` text (at
most RADIO_ARTICLE_CHARS, only when the article was read), and an `item` for the others (`headline`, `note`,
`sources`).

Length (`length_budget`): the script should last about `target_minutes`. The words of the target (minus
FRAME_WORDS for the intro, the transitions and the closing) are shared out in code: each `item` gets ITEM_WORDS
(one or two sentences) and each `story` the rest, up to STORY_MAX_WORDS (its article text, capped at
RADIO_ARTICLE_CHARS, gives the facts for that depth). When the rest is under STORY_MIN_WORDS per story, the
items get fewer words first (down to ITEM_MIN_WORDS), then the stories get STORY_MIN_WORDS. Without `story`
lines the items share the words, up to ITEM_MAX_WORDS each. The budget's `words` is the real sum of these parts:
a digest with little news gives a shorter script (the caps stop the model from padding), and one with many lines
a longer one. The prompt gets these numbers and that sum (and its minutes), so it never asks for two different
totals (the live test of 2026-12-08 gave 4 of 7 minutes, with the small stories packed in lists).

When the plan has more than `max_sections` sections, the two neighbouring area sections
with the smallest digest text together are merged, again and again, until the count fits. A merged section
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
OUTRO = "outro"
FIXED_IDS = (INTRO, OUTRO)  # config.RADIO_SECTION_IDS refuses these as area ids
MERGE_JOIN = "+"
MIN_SECTIONS = 3  # intro, one middle section, outro

# The digest fields a section may use. Refs, slugs, links and URLs are left out.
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

# The script length before it is written, for the estimate (no model call). The script retells the digest text
# of the plan, so its length follows that text, not `target_minutes` (a guide the model often stays under).
# Measured on the three Arabic episodes of 2026-11-30 to 2026-12-02 (gemini-text-free, msa-tunisia rules): the
# script had 1.54 to 1.66 characters per character of plan text, and the closing about 115 characters.
SCRIPT_CHARS_PER_PLAN_CHAR = 1.6
CLOSING_CHARS = 120
# The article text of a story is capped for the script input, and counts in the size as a fixed amount: the
# script retells a story in a few more sentences, not the whole article. A guess until the live comparison.
RADIO_ARTICLE_CHARS = 2500
ARTICLE_PLAN_CHARS = 300
# The length budget (module docstring), in spoken words.
FRAME_WORDS = 80  # intro preview, transitions and closing
ITEM_WORDS = 25  # one or two sentences
ITEM_MIN_WORDS = 15  # one short sentence, when the stories need the room
ITEM_MAX_WORDS = 50  # an item when the plan has no story lines
STORY_MIN_WORDS = 60
STORY_MAX_WORDS = 220  # about what a 2,500 character article can tell without repeating itself
NOT_SIZED = ("type", "article", "sources")

SectionLimit = Callable[[str], None]  # raises tts.base.TooLong when the section is over the provider limit


@dataclass(frozen=True)
class PlanSection:
    """One section of the plan: what the script must say there, and the digest text it may use."""

    id: str
    kind: str  # "intro", "area", "outro", or "merged"
    titles: tuple[str, ...]  # area titles ("introduction" and "closing" for the fixed ones)
    entries: tuple[dict[str, Any], ...] = ()  # digest text: stories and items, without refs or URLs

    @property
    def size(self) -> int:
        """Characters of digest text, used to pick the sections to merge (an article counts ARTICLE_PLAN_CHARS)."""
        text = sum(len(v) for e in self.entries for k, v in e.items() if k not in NOT_SIZED and v)
        return text + ARTICLE_PLAN_CHARS * sum(1 for e in self.entries if e.get("article"))


def build_plan(
    digest: Mapping[str, Any],
    areas: Sequence[Area],
    max_sections: int,
    texts: Mapping[str, str],
) -> list[PlanSection]:
    """The section plan of a digest, with at most `max_sections` sections. `texts`: the article text of an item
    ref (articles read `ok`). The source names come from each item's `sources`."""
    if max_sections < MIN_SECTIONS:
        raise ValueError(f"max_sections must be at least {MIN_SECTIONS}")
    top = set(digest.get("top") or [])
    items_by_area = {s["id"]: list(s.get("items") or []) for s in digest.get("sections") or []}
    plan = [PlanSection(INTRO, INTRO, ("introduction",))]
    for area in areas:
        entries = []
        for item in items_by_area.get(area.id, []):
            cid = item.get("cluster")
            entry: dict[str, Any] = {"type": "story" if cid in top else "item"}
            entry |= {k: item[k] for k in ITEM_FIELDS if item.get(k)}
            if item.get("sources"):
                entry["sources"] = [str(n) for n in item["sources"]]
            text = texts.get(str(item.get("ref"))) if cid in top else None
            if text:
                entry["article"] = text[:RADIO_ARTICLE_CHARS]
            entries.append(entry)
        if entries:
            plan.append(PlanSection(area.id, "area", (area.title,), tuple(entries)))
    plan.append(PlanSection(OUTRO, OUTRO, ("closing",)))
    return merge_to_fit(plan, max_sections)


@dataclass(frozen=True)
class LengthBudget:
    story_words: int  # words for each `story` line
    item_words: int  # words for each `item` line
    words: int  # the whole script: the sum of the parts (FRAME_WORDS, the stories and the items)


def length_budget(plan: Sequence[PlanSection], target_words: int) -> LengthBudget:
    """Words per story and per item for a script of about `target_words` (module docstring)."""
    entries = [e for p in plan for e in p.entries]
    stories = sum(1 for e in entries if e.get("type") == "story")
    items = len(entries) - stories
    room = max(target_words - FRAME_WORDS, 0)
    item_words = ITEM_WORDS
    if stories:
        story_words = (room - items * item_words) // stories
        if story_words < STORY_MIN_WORDS and items:  # short of room: the items give words first
            item_words = max((room - stories * STORY_MIN_WORDS) // items, ITEM_MIN_WORDS)
            story_words = (room - items * item_words) // stories
        story_words = min(max(story_words, STORY_MIN_WORDS), STORY_MAX_WORDS)
    else:
        story_words = STORY_MIN_WORDS
        if items:
            item_words = min(max(room // items, ITEM_WORDS), ITEM_MAX_WORDS)
    words = FRAME_WORDS + stories * story_words + items * item_words
    return LengthBudget(story_words, item_words, words)


def expected_script_chars(plan: Sequence[PlanSection]) -> float:
    """About how many characters the script of this plan will have (a guess for the estimate, see above)."""
    return sum(p.size for p in plan) * SCRIPT_CHARS_PER_PLAN_CHAR + CLOSING_CHARS


def merge_to_fit(plan: Sequence[PlanSection], max_sections: int) -> list[PlanSection]:
    """Merge the smallest neighbouring middle sections until the plan has at most `max_sections`."""
    plan = list(plan)
    while len(plan) > max_sections:
        pairs = range(1, len(plan) - 2)  # neighbouring middle sections: never intro or outro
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


def _merge(a: PlanSection, b: PlanSection) -> PlanSection:
    return PlanSection(f"{a.id}{MERGE_JOIN}{b.id}", "merged", a.titles + b.titles, a.entries + b.entries)
