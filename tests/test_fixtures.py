"""The synthetic fixtures are consistent with each other and with spec 4.1 and 4.2."""

import json
import re
import xml.etree.ElementTree as ET

from news_digest.config import load_config_file

URL_IN_TEXT = re.compile(r"https?://|www\.")
TEXT_FIELDS = {"overview", "headline", "summary", "impact", "action", "basis", "note", "label"}
BRIEF_LINE = re.compile(r"^(r?\d+) \| [^|]+ \| \d\d \d\d:\d\d \| (-|\d+p/\d+c) \| [^|]+( \| .+)?$")


def load(fixtures, name):
    return json.loads((fixtures / name).read_text(encoding="utf-8"))


def text_values(node, key=None):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from text_values(v, k)
    elif isinstance(node, list):
        for v in node:
            yield from text_values(v, key)
    elif isinstance(node, str) and key in TEXT_FIELDS:
        yield node


def test_feeds_parse(fixtures):
    ET.fromstring((fixtures / "feeds" / "rss.xml").read_bytes())
    ET.fromstring((fixtures / "feeds" / "atom.xml").read_bytes())
    assert load(fixtures, "feeds/hn.json")["hits"]
    assert load(fixtures, "feeds/lobsters.json")
    assert load(fixtures, "feeds/reddit.json")["kind"] == "Listing"


def test_raw_refs_are_unique_strings(fixtures):
    refs = [i["ref"] for i in load(fixtures, "raw.json")["items"]]
    assert len(refs) == len(set(refs))
    assert all(re.fullmatch(r"r?\d+", r) for r in refs)


def test_brief_has_one_line_per_raw_item(fixtures):
    raw = load(fixtures, "raw.json")
    lines = [
        line
        for line in (fixtures / "brief.txt").read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    ]
    assert len(lines) == len(raw["items"])
    for line, item in zip(lines, raw["items"], strict=True):
        m = BRIEF_LINE.match(line)
        assert m, line
        assert m[1] == item["ref"]


def test_v2_digest_follows_spec_4_2(fixtures):
    digest = load(fixtures, "digest.v2.json")
    cfg = load_config_file(fixtures.parent.parent / "examples" / "config.example.toml")
    refs = {i["ref"] for i in load(fixtures, "raw.json")["items"]}
    refs |= {a["ref"] for a in load(fixtures, "articles.json")["articles"]}
    areas = {a.id for a in cfg.digest.areas}

    assert digest["version"] == 2
    assert len(digest["for_you"]) <= cfg.digest.for_you_max
    for_you_refs = set()
    for story in digest["for_you"]:
        assert story["area"] in areas
        assert story["status"] in {"act", "watch", "know"}
        assert re.fullmatch(r"[a-z0-9-]{1,80}", story["slug"])
        for link in story["links"]:
            assert link["ref"] in refs
            for_you_refs.add(link["ref"])
    used = []
    for section in digest["sections"]:
        assert section["id"] in areas | {"forums", "also"}
        for item in section["items"]:
            assert item["ref"] in refs
            assert item["ref"] not in for_you_refs
            used.append(item["ref"])
            if "status" in item:
                assert item["status"] in {"act", "watch", "know"}
    assert len(used) == len(set(used))
    for text in text_values(digest):
        assert not URL_IN_TEXT.search(text), text
        assert "\u2014" not in text


def test_v1_digest_has_the_old_shape(fixtures):
    digest = load(fixtures, "digest.v1.json")
    assert "version" not in digest
    assert {"title", "heading", "stats", "overview", "for_you", "sections"} <= digest.keys()
    raw_refs = {i["ref"] for i in load(fixtures, "raw.json")["items"]}
    for story in digest["for_you"]:
        for link in story["links"]:
            assert str(link["ref"]) in raw_refs


def test_no_em_dashes_in_fixtures(fixtures):
    for path in fixtures.rglob("*"):
        if path.is_file():
            assert "\u2014" not in path.read_text(encoding="utf-8"), path
