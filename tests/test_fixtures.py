"""The synthetic fixtures are consistent with each other and with spec 4.1 and 4.2.

Layout:
- `raw.json`, `articles.json`, `digest.json`: one run in the current format (2026-11-28-0800).
- `runs/2026-11-27-0800/`: a run with a digest of an older version (the classic flow), for the older digest page.
- `v1/`: the old archive format (old raw.json with int ids, old sources.json, feedback.json, settings.json).
"""

import json
import re
import xml.etree.ElementTree as ET

from news_digest.config import load_config_file

URL_IN_TEXT = re.compile(r"https?://|www\.")
TEXT_FIELDS = {"overview", "headline", "summary", "impact", "action", "basis", "note", "label"}
ARTICLE_STATUSES = {"ok", "paywall", "failed", "feed_only"}


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def text_values(node, key=None):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from text_values(v, k)
    elif isinstance(node, list):
        for v in node:
            yield from text_values(v, key)
    elif isinstance(node, str) and key in TEXT_FIELDS:
        yield node


def brief_lines(path):
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]


# --- feeds -----------------------------------------------------------------------------------------------


def test_feeds_parse(fixtures):
    for name in ("rss.xml", "atom.xml", "gnews.xml"):
        ET.fromstring((fixtures / "feeds" / name).read_bytes())
    assert load(fixtures / "feeds/hn.json")["hits"]
    assert load(fixtures / "feeds/lobsters.json")
    assert load(fixtures / "feeds/reddit.json")["kind"] == "Listing"


def test_gnews_feed_has_an_outlet(fixtures):
    item = ET.fromstring((fixtures / "feeds" / "gnews.xml").read_bytes()).find("channel/item")
    assert item.findtext("source") == "Sampleton Times"
    assert item.findtext("title").endswith(" - Sampleton Times")


# --- new format run --------------------------------------------------------------------------------------


def test_raw_is_version_2_with_unique_string_refs(fixtures):
    raw = load(fixtures / "raw.json")
    assert raw["version"] == 2
    refs = [i["ref"] for i in raw["items"]]
    assert len(refs) == len(set(refs))
    assert all(re.fullmatch(r"r?\d+", r) for r in refs)


def test_raw_has_a_google_news_item_with_outlet(fixtures):
    items = [i for i in load(fixtures / "raw.json")["items"] if i.get("via_google_news")]
    assert len(items) == 1 and items[0]["outlet"] == "Sampleton Times"


def test_articles_cover_every_status(fixtures):
    raw_refs = {i["ref"] for i in load(fixtures / "raw.json")["items"]}
    articles = load(fixtures / "articles.json")["articles"]
    assert {a["status"] for a in articles} == ARTICLE_STATUSES
    for a in articles:
        assert re.fullmatch(r"a\d+", a["ref"])
        assert a["source_ref"] in raw_refs
        assert bool(a["text"]) == (a["status"] == "ok")


def test_digest_follows_spec_4_2(fixtures):
    cfg = load_config_file(fixtures.parent.parent / "examples" / "config.example.toml")
    digest = load(fixtures / "digest.json")
    raw = {i["ref"] for i in load(fixtures / "raw.json")["items"]}
    assert digest["version"] == 3 and "for_you" not in digest and "flow" not in digest
    assert [s["id"] for s in digest["sections"]] == [a.id for a in cfg.digest.areas]
    clusters = []
    for section in digest["sections"]:
        for item in section["items"]:
            assert item["ref"] in raw and set(item["refs"]) <= raw and item["ref"] in item["refs"]
            assert re.fullmatch(r"[a-z0-9-]{1,80}", item["slug"]) and 1 <= item["score"] <= 5
            clusters.append(item["cluster"])
    assert len(clusters) == len(set(clusters)) and set(digest["top"]) <= set(clusters)
    for text in text_values(digest):
        assert not URL_IN_TEXT.search(text), text


def test_earlier_run_has_an_older_digest(fixtures):
    digest = load(fixtures / "runs" / "2026-11-27-0800" / "digest.json")
    assert digest["version"] == 2 and digest["for_you"]  # the classic flow before 0.2


# --- v1 archive (today's format) --------------------------------------------------------------------------


def test_v1_raw_has_the_old_shape(fixtures):
    for run in sorted((fixtures / "v1" / "archive").iterdir()):
        if not run.is_dir():
            continue
        raw = load(run / "raw.json")
        assert "version" not in raw
        assert isinstance(raw["reddit"], dict) and isinstance(raw["window_hours"], float)
        ids = [i["id"] for i in raw["items"]]
        assert all(isinstance(i, int) for i in ids) and ids == list(range(1, len(ids) + 1))
        assert all("ref" not in i for i in raw["items"])
        assert len(brief_lines(run / "brief.txt")) == len(ids)


def test_v1_digests_use_int_refs_of_their_run(fixtures):
    archive = fixtures / "v1" / "archive"
    runs = {p.name for p in archive.iterdir() if p.is_dir()}
    for run in runs:
        digest = load(archive / run / "digest.json")
        assert "version" not in digest
        assert {"title", "heading", "stats", "overview", "for_you", "sections"} <= digest.keys()
        ids = {i["id"] for i in load(archive / run / "raw.json")["items"]}
        refs = [link["ref"] for s in digest["for_you"] for link in s["links"] if "ref" in link]
        for section in digest["sections"]:
            for item in section.get("items", []) + [i for g in section.get("groups", []) for i in g["items"]]:
                if "ref" in item:
                    refs.append(item["ref"])
                else:
                    assert item["url"].startswith("https://")
        assert refs and all(isinstance(r, int) and r in ids for r in refs)
        for story in digest["for_you"]:
            if "previous" in story:
                assert story["previous"]["run"] in runs
    assert any(
        i.get("via_google_news") and i.get("outlet") for i in load(archive / "2026-11-23-0800/raw.json")["items"]
    )


def test_v1_sources_feedback_and_settings(fixtures):
    v1 = fixtures / "v1"
    sources = load(v1 / "sources.json")
    assert isinstance(sources["reddit"], dict)
    assert all(isinstance(subs, list) for subs in sources["reddit"].values())
    assert all(s["type"] in {"rss", "hn", "lobsters"} for s in sources["sources"])
    runs = {p.name for p in (v1 / "archive").iterdir() if p.is_dir()}
    events = load(v1 / "archive" / "feedback.json")
    assert {e["kind"] for e in events} == {"up", "down", "done"}
    for e in events:
        assert set(e) == {"id", "ts", "run", "key", "kind", "headline", "source", "area"}
        assert e["run"] in runs
    settings = load(v1 / "archive" / "settings.json")
    assert set(settings) == {"model", "window", "muted_sources", "muted_topics"}
    assert (v1 / "profile.md").read_text(encoding="utf-8").startswith("# Reader profile")


def old_feedback_keys(digest):
    """The keys the old app gives digest items (render.py fb_attrs): slug, else ref-<N>, else slug(headline)."""
    keys = set()
    items = list(digest["for_you"])
    for section in digest["sections"]:
        items += section.get("items", []) + [i for g in section.get("groups", []) for i in g["items"]]
    for item in items:
        first = item if "ref" in item or "url" in item else (item.get("links") or [{}])[0]
        if item.get("slug"):
            keys.add(item["slug"])
        elif "ref" in first:
            keys.add(f"ref-{first['ref']}")
        else:
            keys.add(re.sub(r"[^a-z0-9-]+", "-", item["headline"].lower()).strip("-")[:60])
    return keys


def test_v1_feedback_keys_match_the_old_app(fixtures):
    archive = fixtures / "v1" / "archive"
    events = load(archive / "feedback.json")
    shapes = set()
    for e in events:
        assert e["key"] in old_feedback_keys(load(archive / e["run"] / "digest.json")), e["key"]
        shapes.add("ref" if re.fullmatch(r"ref-\d+", e["key"]) else "slug")
    assert shapes == {"ref", "slug"}
    assert "sample-nas-vendor-ends-updates-for-older-models" in {e["key"] for e in events}  # Reddit item, URL only


def test_no_em_dashes_in_fixtures(fixtures):
    for path in fixtures.rglob("*"):
        if path.is_file():
            assert "\u2014" not in path.read_text(encoding="utf-8"), path
