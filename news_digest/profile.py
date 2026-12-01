"""Checks on `profile.md` shared by `news-digest doctor` and the Settings page (spec 4.5)."""

from collections.abc import Iterable

from news_digest.config import Area


def missing_areas(text: str, areas: Iterable[Area]) -> list[str]:
    """Ids of the areas the profile does not name. An area is named by its id in backticks (`` `money` ``) or by
    its title (any case)."""
    lower = text.lower()
    return [a.id for a in areas if f"`{a.id}`" not in text and a.title.lower() not in lower]
