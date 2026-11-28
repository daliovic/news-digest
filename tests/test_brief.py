"""brief.txt format and trimming to max_input_tokens."""

import json
import re

import pytest

from news_digest.pipeline import brief

BRIEF_LINE = re.compile(r"^(r?\d+) \| [^|]+ \| \d\d \d\d:\d\d \| (-|\d+p/\d+c) \| [^|]+( \| .+)?$")


@pytest.fixture
def raw(fixtures):
    return json.loads((fixtures / "raw.json").read_text(encoding="utf-8"))


def item_lines(text):
    return [line for line in text.splitlines() if line and not line.startswith("#")]


def big_raw(raw, per_source=40):
    """Many items from three sources: scores fall within each source."""
    items, n = [], 0
    for source, scored in (("Alpha", True), ("Beta", False), ("Gamma", True)):
        for k in range(per_source if source != "Gamma" else 5):
            n += 1
            item = {
                "ref": str(n),
                "section": "tech",
                "source": source,
                "title": f"{source} story number {k} with a long enough title to cost tokens",
                "url": f"https://{source.lower()}.example.com/{k}",
                "published": f"2026-11-27T{10 + k % 10:02d}:00+00:00",
                "desc": "A description that also costs a few tokens in the brief.",
            }
            if scored:
                item.update(score=1000 - k, comments=k)
            items.append(item)
    return {**raw, "items": items, "warnings": []}


def test_fixture_brief_lines_follow_the_spec_format(raw):
    text, warning = brief.build_brief(raw, 100_000)
    assert warning is None
    lines = item_lines(text)
    assert len(lines) == len(raw["items"])
    for line, item in zip(lines, raw["items"], strict=True):
        m = BRIEF_LINE.match(line)
        assert m and m[1] == item["ref"], line
    assert text.splitlines()[1] == "# ref | source[/outlet][+also_in] | time | points/comments | title | description"


def test_warnings_are_listed_in_the_header(raw):
    raw = {**raw, "warnings": ["Reddit: 1 subreddit(s) skipped: no [reddit] table in config"]}
    text, _ = brief.build_brief(raw, 100_000)
    assert "# warnings: Reddit: 1 subreddit(s) skipped" in text


@pytest.mark.parametrize("max_tokens", [1500, 800, 400])
def test_trim_fits_and_never_cuts_a_line(raw, max_tokens):
    big = big_raw(raw)
    full, _ = brief.build_brief(big, 10**9)
    assert brief.estimate_tokens(full) > max_tokens
    text, warning = brief.build_brief(big, max_tokens)
    assert brief.estimate_tokens(text) <= max_tokens
    assert warning and f"its budget of {max_tokens} tokens (estimated)" in warning
    assert f"# warnings: {warning}" in text
    full_lines = set(item_lines(full))
    kept = item_lines(text)
    assert kept and all(line in full_lines for line in kept)  # whole lines only
    dropped = len(big["items"]) - len(kept)
    assert f": {dropped} of {len(big['items'])} items left out" in warning


def test_trim_drops_the_lowest_ranked_of_the_largest_sources_first(raw):
    big = big_raw(raw)
    text, _ = brief.build_brief(big, 1200)
    refs = [line.split(" | ")[0] for line in item_lines(text)]
    by_source = {}
    for item in big["items"]:
        by_source.setdefault(item["source"], []).append(item["ref"])
    for source, source_refs in by_source.items():
        kept = [r for r in source_refs if r in refs]
        assert kept == source_refs[: len(kept)], source  # a prefix: the best ranked stay
    assert all(r in refs for r in by_source["Gamma"])  # the small source keeps all its items
    alpha = len([r for r in by_source["Alpha"] if r in refs])
    beta = len([r for r in by_source["Beta"] if r in refs])
    assert abs(alpha - beta) <= 1


def test_trim_to_nothing_still_warns(raw):
    text, warning = brief.build_brief(big_raw(raw), 10)
    assert item_lines(text) == [] and warning


def test_write_run_files_records_the_trim_warning_and_keeps_every_item(raw, tmp_path):
    big = big_raw(raw)
    written, text = brief.write_run_files(tmp_path, big, 800)
    saved = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert saved == written
    assert len(saved["items"]) == len(big["items"])  # every ref stays valid
    assert len(saved["warnings"]) == 1 and saved["warnings"][0].startswith("brief trimmed")
    assert (tmp_path / "brief.txt").read_text(encoding="utf-8") == text
    assert not list(tmp_path.glob(".*"))  # no temp files left


def test_estimate_counts_bytes():
    assert brief.estimate_tokens("abcd" * 10) == 10
    assert brief.estimate_tokens("ب" * 10) == 5  # 2 bytes each
