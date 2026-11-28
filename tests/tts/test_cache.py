import os
import time

import pytest

from news_digest.tts.base import TtsRequest
from news_digest.tts.cache import RECIPE_VERSION, TtsCache, cache_key
from news_digest.tts.fake import FakeTTS

BASE = {
    "provider": "gemini",
    "model": "gemini-3.8-flash-tts",
    "voice": "Aoede",
    "style": "news broadcast",
    "language": "ar",
    "text": "مَرْحَبًا",
    "output_format": "wav-24000-mono-s16",
}


def test_key_is_sha256_hex():
    key = cache_key(**BASE)
    assert len(key) == 64 and all(c in "0123456789abcdef" for c in key)
    assert key == cache_key(**BASE)


@pytest.mark.parametrize("field", sorted(BASE))
def test_key_changes_with_every_input(field):
    changed = dict(BASE, **{field: BASE[field] + "x"})
    assert cache_key(**changed) != cache_key(**BASE)


def test_key_changes_with_the_recipe_version():
    assert cache_key(**BASE, recipe_version=RECIPE_VERSION + 1) != cache_key(**BASE)


def test_fields_cannot_run_into_each_other():
    a = cache_key(**dict(BASE, voice="ab", style="c"))
    b = cache_key(**dict(BASE, voice="a", style="bc"))
    assert a != b


def test_put_get_and_prune(tmp_path):
    cache = TtsCache(tmp_path / "c")
    key = cache_key(**BASE)
    assert cache.get(key) is None
    path = cache.put(key, b"RIFF....")
    assert cache.get(key) == path and path.read_bytes() == b"RIFF...."
    assert list(cache.folder.iterdir()) == [path]  # no temporary file left
    old = time.time() - 15 * 86400
    os.utime(path, (old, old))
    assert cache.prune(14) == 1
    assert cache.get(key) is None


def test_bad_key_is_refused(tmp_path):
    with pytest.raises(ValueError):
        TtsCache(tmp_path).path("../etc/passwd")


def req(sections, **kw):
    return TtsRequest(sections=sections, language="en", voice="Aoede", style="calm", **kw)


def test_second_job_reuses_the_cache(common, tmp_path):
    sections = ["first section text", "second section text"]
    tts = FakeTTS(**common)
    tts.synthesize(req(sections), tmp_path / "a")
    again = FakeTTS(**common)
    result = again.synthesize(req(sections), tmp_path / "b")
    assert again.sent == [] and again.checked == []
    assert [s.cached for s in result.sections] == [True, True]
    assert result.requests == 0
    assert (tmp_path / "b" / "1.wav").read_bytes() == (tmp_path / "a" / "1.wav").read_bytes()


def test_a_changed_section_is_the_only_one_sent(common, tmp_path):
    tts = FakeTTS(**common)
    tts.synthesize(req(["one one one", "two two two"]), tmp_path / "a")
    again = FakeTTS(**common)
    again.synthesize(req(["one one one", "two two TWO"]), tmp_path / "b")
    assert again.sent == ["two two TWO"]


def test_a_changed_voice_sends_everything_again(common, tmp_path):
    FakeTTS(**common).synthesize(req(["one one one"]), tmp_path / "a")
    again = FakeTTS(**common)
    again.synthesize(TtsRequest(sections=["one one one"], language="en", voice="Kore", style="calm"), tmp_path / "b")
    assert again.sent == ["one one one"]


def test_skip_cache_sends_that_section_again(common, tmp_path):
    sections = ["first section text", "second section text"]
    FakeTTS(**common).synthesize(req(sections), tmp_path / "a")
    again = FakeTTS(**common)
    result = again.synthesize(req(sections), tmp_path / "b", skip_cache=frozenset({1}))
    assert again.sent == ["second section text"]
    assert [s.cached for s in result.sections] == [True, False]


def test_files_are_named_by_section_id(common, tmp_path):
    result = FakeTTS(**common).synthesize(req(["a b c", "d e f"], section_ids=["intro", "outro"]), tmp_path / "o")
    assert [p.name for p in result.wav_paths] == ["1-intro.wav", "2-outro.wav"]
