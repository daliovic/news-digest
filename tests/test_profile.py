"""The profile area check shared by `news-digest doctor` and Settings (spec 4.5)."""

from pathlib import Path

import pytest

from news_digest.config import Area
from news_digest.profile import missing_areas
from news_digest.web.settings import area_note
from tests.web_data import make_config

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
AREAS = (Area("money", "Money & banks"), Area("security", "Security & privacy"), Area("life", "Daily life"))


def test_an_area_is_named_by_its_id_in_backticks_or_its_title():
    assert missing_areas("Watch `money` and DAILY LIFE.", AREAS) == ["security"]


def test_a_bare_id_does_not_name_an_area():
    assert missing_areas("- money: banks\n- security: accounts\n- life: prices\n", AREAS) == [
        "money",
        "security",
        "life",
    ]


@pytest.mark.parametrize("name", ["profile.example.md", "profile.tunisia.md"])
def test_the_example_profiles_name_every_area(name, tmp_path):
    cfg = make_config(tmp_path)
    text = (EXAMPLES / name).read_text(encoding="utf-8")
    assert [a.id for a in cfg.digest.areas] == ["money", "security", "work", "life"]
    assert missing_areas(text, cfg.digest.areas) == []
    assert area_note(text, cfg) == "All 4 areas of the config are named in the profile"


def test_area_note_names_the_missing_areas(tmp_path):
    note = area_note("Only `money` here.", make_config(tmp_path))
    assert note.startswith("Areas of the config not named in the profile: security, work, life ")
