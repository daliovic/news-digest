"""The radio job (radio/episode.py and its hook in jobs.py), with FakeText and FakeTTS (no network).

The rule tests (retry, quota, rewrite, Regenerate section, estimate, retention, cancel) use a stub of the mix, so
they run without ffmpeg. The tests that check the real MP3 use the `real_cfg` fixture and need ffmpeg.
"""

import dataclasses
import datetime as dt
import json
import os
import threading
import time

import pytest

from news_digest.jobs import JobError, JobRunner, event_text
from news_digest.radio import RadioError, mix, retention
from news_digest.radio.episode import (
    estimate,
    load_digest,
    plan_for_run,
    run_radio,
    script_chars_guess,
    section_title,
)
from news_digest.radio.script import WORDS_PER_MINUTE, expected_script_chars, length_budget, section_text
from news_digest.store import db
from news_digest.textgen.base import Cancelled, Usage
from news_digest.textgen.fake import FakeText
from news_digest.tts import audio
from news_digest.tts.base import ProviderError, QuotaExceeded, RequestRejected
from news_digest.tts.engine import AUDIO_S_PER_CHAR
from tests.radio_helpers import (
    RUN,
    TtsFactory,
    fake_text,
    has_ffmpeg,
    plan_ids,
    probe,
    radio_config,
    script_answer,
    with_fallback,
)

needs_ffmpeg = pytest.mark.skipif(not has_ffmpeg(), reason="ffmpeg and ffprobe are needed for the real mix")
WAIT_S = 60.0


def stub_mix(voice_path, music_path, out_mp3, *, breaks_s=(), tags=None, chapters=(), cancel=None, **_):
    """The mix without ffmpeg: a small file, and the length the real mix gives (intro, voice, outro)."""
    if cancel is not None and cancel.is_set():
        raise mix.MixError("cancelled while mixing")
    voice_s = audio.wav_info(voice_path.read_bytes()).duration_s
    out_mp3.write_bytes(b"ID3 stub mix")
    total = mix.INTRO + voice_s + mix.OUTRO_FULL + mix.OUTRO_FADE
    return mix.MixResult(out_mp3, total, mix.INTRO, 0, len(breaks_s), (5,) * mix.WAVE_BARS)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """The radio config, with the mix stubbed (no ffmpeg needed)."""
    monkeypatch.setattr(mix, "mix", stub_mix)
    monkeypatch.setattr(mix, "ffmpeg_path", lambda: "ffmpeg")
    return radio_config(tmp_path)


@pytest.fixture
def real_cfg(tmp_path):
    """The radio config with the real mix (ffmpeg)."""
    return radio_config(tmp_path)


def connect(cfg):
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    return db.connect(cfg.data_dir / db.DB_NAME)


def radio_dir(cfg, run_id=RUN):
    return cfg.data_dir / "runs" / run_id / "radio"


def episode_json(cfg, run_id=RUN) -> dict:
    return json.loads((radio_dir(cfg, run_id) / "episode.json").read_text(encoding="utf-8"))


def script_texts(cfg) -> list[str]:
    return [section_text(s) for s in script_answer(cfg)["sections"]]


class Job:
    """A radio job for the runner that uses FakeText for the script and records its events."""

    def __init__(self, fake: FakeText):
        self.fake = fake
        self.events: list[dict] = []

    def __call__(self, cfg, run_id, conn, on_event, cancel, *, provider, job_id, rewrite_script, section):
        def both(event):
            self.events.append(event)
            on_event(event)

        run_radio(
            cfg,
            run_id,
            conn,
            both,
            cancel,
            provider=provider,
            job_id=job_id,
            rewrite_script=rewrite_script,
            section=section,
            adapter=self.fake,
        )


def runner_for(cfg, job: Job, factory: TtsFactory) -> JobRunner:
    return JobRunner(cfg, radio_job=job, tts_provider=factory)


def run_job(runner: JobRunner, **options):
    job = runner.start("radio", "manual", run_id=RUN, **options)
    assert runner.wait(job.id, WAIT_S)
    return runner.get(job.id)


# --- end to end ------------------------------------------------------------------------------------------


@needs_ffmpeg
def test_end_to_end_with_sine_sections_gives_the_expected_mp3_and_chapters(real_cfg):
    cfg = real_cfg
    conn = connect(cfg)
    conn.execute("INSERT INTO runs (id, created_at, status) VALUES (?, '2026-11-28T08:03:00+01:00', 'ok')", (RUN,))
    factory = TtsFactory()
    provider = factory(cfg, conn)
    events: list[dict] = []
    episode = run_radio(cfg, RUN, conn, events.append, threading.Event(), provider=provider, adapter=fake_text(cfg))

    ids = plan_ids(cfg)
    assert ids == ["intro", "money", "security", "work", "life", "outro"]
    texts = script_texts(cfg)
    assert provider.sent == texts  # one request per section, in order
    folder = radio_dir(cfg)
    assert json.loads((folder / "script.json").read_text())["sections"][0]["id"] == "intro"
    assert sorted(p.name for p in (folder / "sections").iterdir()) == [f"{n}-{i}.wav" for n, i in enumerate(ids, 1)]

    # Expected length: each FakeTTS section is 0.055 s per character plus 0.2 s of silence on both sides,
    # 2.0 s breaks between them, then the 5 s music intro and 4 + 3 s after the last word.
    lengths = [0.055 * len(t) + 0.4 for t in texts]
    voice = sum(lengths) + 2.0 * (len(texts) - 1)
    total = mix.INTRO + voice + mix.OUTRO_FULL + mix.OUTRO_FADE
    assert episode["duration_s"] == pytest.approx(total, abs=0.01)
    info = probe(folder / "episode.mp3")
    assert float(info["format"]["duration"]) == pytest.approx(total, abs=0.1)

    starts, at = [0.0], mix.INTRO
    for length in lengths[:-1]:
        at += length + 2.0
        starts.append(at)
    assert [s["start_s"] for s in episode["sections"]] == pytest.approx(starts, abs=0.001)
    assert [float(c["start_time"]) for c in info["chapters"]] == pytest.approx(starts, abs=0.001)
    assert [c["tags"]["title"] for c in info["chapters"]][:3] == [
        "Introduction",
        "Money & banks",
        "Security & privacy",
    ]
    assert info["format"]["tags"]["comment"] == (
        'Music: "Breaking News - News" by NastelBom (Pixabay Content License), https://pixabay.com/music/main-title-breaking-news-news-629327/'
    )

    assert episode["music"] == {
        "file": "nastelbom-breaking-news-news-629327.mp3",
        "title": "Breaking News - News",
        "author": "NastelBom",
        "source_url": "https://pixabay.com/music/main-title-breaking-news-news-629327/",
        "license": "Pixabay Content License",
    }
    assert episode["tts"]["requests"] == 6 and episode["tts"]["provider"] == "fake"
    assert episode["dropped"] == [] and episode["language"] == "en"
    assert episode_json(cfg) == episode
    assert conn.execute("SELECT has_radio FROM runs WHERE id = ?", (RUN,)).fetchone()[0] == 1
    stages = [e["stage"] for e in events if e["type"] == "stage" and e["stage"] != "validate"]
    assert stages == ["script", "tts", "join", "mix", "save"]
    done = [e for e in events if e["type"] == "done"]
    assert done and event_text(done[0]).startswith("Episode saved: ")
    assert any("section 3 of 6: sending one request" in str(e.get("detail")) for e in events)


@needs_ffmpeg
def test_the_music_pref_picks_the_track(real_cfg):
    cfg = real_cfg
    conn = connect(cfg)
    other = "music/krasnoshchok-news-breaking-news-607255.mp3"
    episode = run_radio(
        cfg,
        RUN,
        conn,
        lambda e: None,
        threading.Event(),
        provider=TtsFactory()(cfg, conn),
        adapter=fake_text(cfg),
        music=other,
    )
    assert episode["music"]["author"] == "Krasnoshchok"
    comment = probe(radio_dir(cfg) / "episode.mp3")["format"]["tags"]["comment"]
    assert comment.startswith('Music: "News - Breaking News"')


# --- retry, rewrite and quota ----------------------------------------------------------------------------


def test_retry_after_a_mid_job_failure_sends_only_the_missing_sections_and_keeps_the_script(cfg):
    fake = fake_text(cfg)
    job = Job(fake)
    failing = TtsFactory(fail={3: ProviderError("server error 500")})
    first = run_job(runner_for(cfg, job, failing))
    assert first.status == "failed" and "server error 500" in first.error
    texts = script_texts(cfg)
    assert failing.sent == texts[:4]  # sections 1 to 3 worked, section 4 failed; nothing was retried
    assert not (radio_dir(cfg) / "episode.mp3").exists()

    working = TtsFactory()
    second = run_job(runner_for(cfg, job, working))
    assert second.status == "ok", second.error
    assert working.sent == texts[3:]  # only the missing sections
    assert len(fake.calls("radio_script")) == 1  # "Try again" never runs the script task again
    assert any("reusing radio/script.json" in str(e.get("detail")) for e in job.events)
    ep = episode_json(cfg)
    assert ep["tts"]["requests"] == 7  # every attempt of both jobs counts: 4 + 3
    conn = connect(cfg)
    assert conn.execute("SELECT COUNT(*) FROM tts_usage WHERE kind = 'request'").fetchone()[0] == 7


def test_a_per_day_429_sets_the_count_to_the_cap_and_the_next_job_sends_nothing(cfg):
    job = Job(fake_text(cfg))
    day = TtsFactory(fail={1: QuotaExceeded("Daily quota used up", scope="day")})
    first = run_job(runner_for(cfg, job, day))
    assert first.status == "failed" and "Daily quota" in first.error
    conn = connect(cfg)
    assert TtsFactory()(cfg, conn).quota_status().used == cfg.tts.daily_request_cap
    again = TtsFactory()
    second = run_job(runner_for(cfg, job, again))
    assert second.status == "failed" and "left today (local count)" in second.error
    assert again.sent == [] and again.made[0].checked == []  # refused before any check or request
    conn.close()


def test_a_per_minute_429_leaves_the_count(cfg):
    job = Job(fake_text(cfg))
    minute = TtsFactory(fail={0: QuotaExceeded("Per-minute limit: try again in a minute", scope="minute")})
    first = run_job(runner_for(cfg, job, minute))
    assert first.status == "failed" and "try again in a minute" in first.error
    conn = connect(cfg)
    assert TtsFactory()(cfg, conn).quota_status().used == 1
    conn.close()


def test_a_failed_script_call_logs_what_it_spent(cfg):
    fake = FakeText({"radio_script": ["not json", "still not json"]}, usage=Usage(500, 100, 0.01))
    job = Job(fake)
    factory = TtsFactory()
    result = run_job(runner_for(cfg, job, factory))
    assert result.status == "failed" and "invalid model output" in result.error and factory.sent == []
    spent = next(e for e in job.events if e["type"] == "spent")
    assert (spent["job"], spent["input_tokens"], spent["output_tokens"]) == ("radio", 1000, 200)
    assert event_text(spent) == "Spent before the job ended: 1000 tokens in, 200 out, $0.02"


def test_a_tts_failure_after_the_script_logs_what_the_script_spent(cfg):
    fake = FakeText({"radio_script": [script_answer(cfg)]}, usage=Usage(5_168, 2_346, 0.01))
    job = Job(fake)
    result = run_job(runner_for(cfg, job, TtsFactory(fail={1: ProviderError("server error 500")})))
    assert result.status == "failed" and "server error 500" in result.error
    spent = next(e for e in job.events if e["type"] == "spent")
    assert (spent["job"], spent["input_tokens"], spent["output_tokens"], spent["cost_usd"]) == (
        "radio",
        5_168,
        2_346,
        0.01,
    )
    # a retry reuses the saved script: no model call, so nothing is logged as spent
    retry = Job(FakeText({}))
    assert run_job(runner_for(cfg, retry, TtsFactory(fail={1: ProviderError("HTTP 503")}))).status == "failed"
    assert not any(e["type"] == "spent" for e in retry.events)


def test_a_cancel_after_the_script_logs_what_the_script_spent(cfg):
    cancel = threading.Event()

    def answer(request):
        cancel.set()  # the user cancels while the model writes the script: the job stops after it
        return script_answer(cfg)

    conn = connect(cfg)
    conn.execute("INSERT INTO runs (id, created_at, status) VALUES (?, '2026-11-28T08:03:00+01:00', 'ok')", (RUN,))
    factory = TtsFactory()
    events: list[dict] = []
    fake = FakeText({"radio_script": [answer]}, usage=Usage(5_168, 2_346, 0.01))
    try:
        with pytest.raises(Cancelled):
            run_radio(cfg, RUN, conn, events.append, cancel, provider=factory(cfg, conn), adapter=fake)
    finally:
        conn.close()
    assert factory.sent == []
    spent = next(e for e in events if e["type"] == "spent")
    assert (spent["input_tokens"], spent["output_tokens"], spent["cost_usd"]) == (5_168, 2_346, 0.01)


def test_not_enough_quota_stops_before_the_script_is_written(cfg):
    cfg = dataclasses.replace(cfg, tts=dataclasses.replace(cfg.tts, daily_request_cap=5))
    fake = fake_text(cfg)
    job = Job(fake)
    factory = TtsFactory()
    result = run_job(runner_for(cfg, job, factory))
    assert result.status == "failed" and "so the script is not written" in result.error
    assert fake.requests == [] and factory.sent == []
    assert not (radio_dir(cfg) / "script.json").exists()


def test_rewrite_script_runs_the_task_again_and_reads_every_section_again(cfg):
    cfg = dataclasses.replace(cfg, tts=dataclasses.replace(cfg.tts, daily_request_cap=20))
    other = tuple(
        f"Second take, part {w}, read again." for w in ("one", "two", "three", "four", "five", "six", "seven")
    )
    fake = FakeText({"radio_script": [script_answer(cfg), script_answer(cfg, lines=other)]})
    job = Job(fake)
    assert run_job(runner_for(cfg, job, TtsFactory())).status == "ok"
    again = TtsFactory()
    result = run_job(runner_for(cfg, job, again), rewrite_script=True)
    assert result.status == "ok", result.error
    assert len(fake.calls("radio_script")) == 2
    assert len(again.sent) == 6 and again.sent[0].startswith("Second take")
    assert json.loads((radio_dir(cfg) / "script.json").read_text())["sections"][0]["lines"][0]["text"] == other[0]


# --- dropped text and Regenerate section -----------------------------------------------------------------


def test_dropped_text_is_flagged_and_regenerate_section_sends_one_request(cfg):
    job = Job(fake_text(cfg))
    cut = TtsFactory(cut_short={1: 0.5})
    assert run_job(runner_for(cfg, job, cut)).status == "ok"
    ep = episode_json(cfg)
    assert [d["id"] for d in ep["dropped"]] == ["money"]
    assert ep["sections"][1]["dropped"] is True and ep["warnings"]
    assert any(e["type"] == "warning" and "Regenerate section" in e["message"] for e in job.events)

    conn = connect(cfg)
    est = estimate(cfg, RUN, TtsFactory()(cfg, conn), section="money")
    assert (est.requests, est.cached, est.script) == (1, 5, "reuse")
    conn.close()

    fixed = TtsFactory()
    result = run_job(runner_for(cfg, job, fixed), section="money")
    assert result.status == "ok", result.error
    assert fixed.sent == [script_texts(cfg)[1]]  # one request, the cache is skipped for that section only
    ep = episode_json(cfg)
    assert ep["dropped"] == [] and ep["tts"]["requests"] == 7


def test_radio_off_in_config_refuses_every_radio_job(cfg):
    off = dataclasses.replace(cfg, radio=dataclasses.replace(cfg.radio, enabled=False))
    runner = runner_for(off, Job(fake_text(off)), TtsFactory())
    for options in ({}, {"rewrite_script": True}, {"section": "intro"}):
        with pytest.raises(JobError) as e:
            runner.start("radio", "manual", run_id=RUN, **options)
        assert e.value.status == 400 and str(e.value) == "radio is off in config ([radio] enabled)"
    assert runner.recent() == []


def test_bad_radio_options_are_refused_before_the_job_starts(cfg, tmp_path):
    runner = runner_for(cfg, Job(fake_text(cfg)), TtsFactory())
    with pytest.raises(JobError) as e:
        runner.start("radio", "manual", run_id=RUN, section="security")
    assert e.value.status == 400 and "no radio script yet" in str(e.value)
    with pytest.raises(JobError) as e:
        runner.start("radio", "manual", run_id="2026-01-01-0000")
    assert e.value.status == 404
    with pytest.raises(JobError) as e:
        runner.start("radio", "manual", run_id="2026-11-22-0800")  # a digest of an older app version
    assert e.value.status == 400 and "older app version" in str(e.value)
    with pytest.raises(JobError) as e:
        runner.start("radio", "manual", run_id=RUN, rewrite_script=True, section="intro")
    assert e.value.status == 400
    with pytest.raises(JobError) as e:
        runner.start("radio", "manual", run_id=RUN, section="../x")
    assert e.value.status == 400
    assert runner.recent() == []


def test_the_script_task_gets_the_reader_profile(cfg):
    fake = fake_text(cfg)
    run_radio(
        cfg,
        RUN,
        connect(cfg),
        lambda e: None,
        threading.Event(),
        provider=TtsFactory()(cfg, connect(cfg)),
        adapter=fake,
    )
    profile = (cfg.data_dir / "profile.md").read_text(encoding="utf-8").strip()
    assert fake.calls("radio_script")[0].user.startswith(f"<reader_profile>\n{profile}\n</reader_profile>\n")


def test_section_titles_of_fixed_areas_and_merged_sections(cfg):
    assert section_title("intro", cfg) == "Introduction"
    assert section_title("outro", cfg) == "Closing"
    assert section_title("money+work", cfg) == "Money & banks + Work & tech stack"


def test_a_broken_script_json_asks_for_rewrite(cfg):
    folder = radio_dir(cfg)
    folder.mkdir(parents=True)
    (folder / "script.json").write_text('{"language": "en", "sections": [{"id": "../x", "lines": []}]}')
    conn = connect(cfg)
    with pytest.raises(RadioError, match="Rewrite script"):
        run_radio(cfg, RUN, conn, lambda e: None, threading.Event(), provider=TtsFactory()(cfg, conn))


def done_event(cfg, factory: TtsFactory) -> dict:
    conn = connect(cfg)
    events: list[dict] = []
    run_radio(cfg, RUN, conn, events.append, threading.Event(), provider=factory(cfg, conn), adapter=fake_text(cfg))
    return next(e for e in events if e["type"] == "done")


def test_the_done_line_gives_the_cost_and_the_model_the_answers_name(cfg):
    done = done_event(cfg, TtsFactory(answered_model="fake-tts-002"))
    assert done["tts_cost_usd"] is not None and done["tts_cost_note"] is None
    assert (done["tts_answered_models"], done["tts_asked_models"]) == (["fake-tts-002"], [])
    text = event_text(done)
    assert f"${done['tts_cost_usd']:.2f}" in text and text.endswith("answered by fake-tts-002")


def test_the_done_line_says_the_cost_is_unknown_without_tts_prices(cfg):
    cfg = dataclasses.replace(cfg, tts=dataclasses.replace(cfg.tts, prices=None))
    done = done_event(cfg, TtsFactory())
    assert done["tts_cost_usd"] is None and done["tts_cost_note"] == "cost unknown (no [tts.prices])"
    # The fake answers name no model, like OpenAI-compatible /audio/speech: the model asked for is given instead.
    assert (done["tts_answered_models"], done["tts_asked_models"]) == ([], ["fake-tts"])
    text = event_text(done)
    assert "cost unknown (no [tts.prices])" in text
    assert text.endswith("model asked for: fake-tts (the answer does not name the model)")


def test_the_done_line_says_why_with_prices_but_no_token_counts(cfg):
    class NoTokens(TtsFactory):
        def __call__(self, cfg, conn):
            provider = super().__call__(cfg, conn)
            send = provider._send
            provider._send = lambda prepared, model: dataclasses.replace(
                send(prepared, model), input_tokens=None, output_tokens=None
            )
            provider._check = lambda prepared, model: None
            return provider

    done = done_event(cfg, NoTokens())
    assert done["tts_cost_note"] == "cost unknown (fake sends no token counts)"


def test_the_done_line_names_the_fallback_prices_when_a_fallback_section_has_none(cfg):
    cfg = with_fallback(cfg)  # [tts.prices] set, [tts.fallback.prices] not
    assert cfg.tts.prices is not None and cfg.tts.fallback.prices is None
    done = done_event(cfg, TtsFactory(fail={2: QuotaExceeded("Daily quota used up", scope="day")}))
    assert done["tts_cost_usd"] is None
    assert done["tts_cost_note"] == "cost unknown (no [tts.fallback.prices])"


# --- estimate --------------------------------------------------------------------------------------------


def test_estimate_before_and_after_an_episode(cfg):
    conn = connect(cfg)
    provider = TtsFactory()(cfg, conn)
    first = estimate(cfg, RUN, provider)
    assert (first.script, first.requests, first.sections, first.quota_left) == ("write", 6, 6, 10)
    plan = plan_for_run(cfg, RUN, load_digest(cfg, RUN))
    assert first.audio_s == pytest.approx(script_chars_guess(cfg, plan) * AUDIO_S_PER_CHAR)
    assert first.cost_usd is not None
    assert first.fits
    run_radio(cfg, RUN, conn, lambda e: None, threading.Event(), provider=provider, adapter=fake_text(cfg))
    reuse = estimate(cfg, RUN, provider)
    assert (reuse.script, reuse.requests, reuse.cached, reuse.quota_left) == ("reuse", 0, 6, 4)
    rewrite = estimate(cfg, RUN, provider, rewrite_script=True)
    assert (rewrite.script, rewrite.requests) == ("rewrite", 6)
    assert not rewrite.fits
    assert any("all 6 sections are read again" in w for w in rewrite.warnings)
    with pytest.raises(RadioError):
        estimate(cfg, RUN, provider, section="nope")


def test_estimate_before_the_script_follows_the_length_budget(cfg):
    """The script now follows `target_minutes` (length_budget), within what the news of the plan can carry: the
    estimate is the larger of the plan text guess and the budget, and a longer target stops at the story caps."""
    provider = TtsFactory()(cfg, connect(cfg))
    plan = plan_for_run(cfg, RUN, load_digest(cfg, RUN))
    wpm = WORDS_PER_MINUTE[cfg.radio.script_rules]
    first = estimate(cfg, RUN, provider)
    budget = length_budget(plan, cfg.radio.target_minutes * wpm)
    assert first.audio_s == pytest.approx(max(expected_script_chars(plan) * AUDIO_S_PER_CHAR, budget.words / wpm * 60))
    longer = dataclasses.replace(cfg, radio=dataclasses.replace(cfg.radio, target_minutes=60))
    capped = length_budget(plan, 60 * wpm).words
    assert estimate(longer, RUN, provider).audio_s == pytest.approx(
        max(expected_script_chars(plan) * AUDIO_S_PER_CHAR, capped / wpm * 60)
    )
    assert capped < 60 * wpm  # the plan cannot carry an hour: no padding


# --- TTS fallback ----------------------------------------------------------------------------------------


def test_a_429_at_section_3_moves_the_rest_to_the_fallback_and_episode_json_records_it(cfg):
    cfg = with_fallback(cfg)
    job = Job(fake_text(cfg))
    factory = TtsFactory(fail={2: QuotaExceeded("Daily quota used up", scope="day")})
    result = run_job(runner_for(cfg, job, factory))
    assert result.status == "ok", result.error
    texts = script_texts(cfg)
    assert factory.sent == texts[:3]  # 1 and 2 are never sent again; 3 is not retried on the main provider
    assert factory.fallback_sent == texts[2:]
    ep = episode_json(cfg)
    made = [(s["provider"], s["model"]) for s in ep["sections"]]
    assert made == [("fake", "fake-tts")] * 2 + [("fake_fb", "fake-fb-tts")] * 4
    assert (ep["tts"]["provider"], ep["tts"]["model"]) == ("fake", "fake-tts")
    fallback = {"provider": "fake_fb", "model": "fake-fb-tts", "voice": "Aoede", "style": "news broadcast"}
    assert ep["tts"]["fallback"] == fallback
    assert ep["tts"]["requests"] == 7  # both providers: 3 on the main one (one failed), 4 on the fallback
    details = [str(e.get("detail")) for e in job.events]
    assert any("fallback fake_fb fake-fb-tts" in d and "used only when" in d for d in details)
    assert any("failed (Daily quota used up)" in d for d in details)


def test_a_server_error_switches(cfg):
    cfg = with_fallback(cfg)
    server = TtsFactory(fail={4: ProviderError("HTTP 503")})
    assert run_job(runner_for(cfg, Job(fake_text(cfg)), server)).status == "ok"
    assert len(server.sent) == 5 and len(server.fallback_sent) == 2


def test_a_rejected_request_does_not_switch(cfg):
    cfg = with_fallback(cfg)
    rejected = TtsFactory(fail={0: RequestRejected("HTTP 400 bad request")})
    result = run_job(runner_for(cfg, Job(fake_text(cfg)), rejected))
    assert result.status == "failed" and "HTTP 400" in result.error
    assert rejected.fallback_sent == [] and rejected.fallbacks[0].checked == []


def test_the_fallback_failing_too_fails_the_job_and_keeps_the_sections_done(cfg):
    cfg = with_fallback(cfg)
    job = Job(fake_text(cfg))
    factory = TtsFactory(fail={2: ProviderError("HTTP 500")}, fallback={"fail": {4: ProviderError("HTTP 502 fb")}})
    result = run_job(runner_for(cfg, job, factory))
    assert result.status == "failed" and "HTTP 502 fb" in result.error
    assert not (radio_dir(cfg) / "episode.mp3").exists()
    conn = connect(cfg)
    rows = conn.execute(
        "SELECT provider, ok, COUNT(*) FROM tts_usage WHERE kind = 'request' GROUP BY provider, ok ORDER BY 1, 2"
    ).fetchall()
    assert [tuple(r) for r in rows] == [("fake", 0, 1), ("fake", 1, 2), ("fake_fb", 0, 1), ("fake_fb", 1, 2)]
    conn.close()
    again = TtsFactory()
    assert run_job(runner_for(cfg, job, again)).status == "ok"
    texts = script_texts(cfg)
    assert again.sent == texts[4:]  # the 4 sections done (2 main, 2 fallback) come from the cache
    assert [s["provider"] for s in episode_json(cfg)["sections"]] == ["fake"] * 2 + ["fake_fb"] * 2 + ["fake"] * 2


def test_the_estimate_shows_the_main_provider_and_the_fallback_worst_case(cfg):
    prices = cfg.tts.prices
    cfg = with_fallback(cfg, daily_request_cap=5, prices=dataclasses.replace(prices, input=1.0, output=20.0))
    cfg = dataclasses.replace(cfg, tts=dataclasses.replace(cfg.tts, daily_request_cap=4))
    conn = connect(cfg)
    provider = TtsFactory()(cfg, conn)
    first = estimate(cfg, RUN, provider)
    assert (first.provider, first.model) == ("fake", "fake-tts")
    fb = first.fallback
    assert (fb.provider, fb.model, fb.quota_left, fb.quota_cap) == ("fake_fb", "fake-fb-tts", 5, 5)
    assert fb.cost_usd > first.cost_usd  # the worst case: every section on the dearer fallback
    assert first.fits  # 6 requests fit in 4 + 5
    assert any("2 section(s) will use the fallback" in w for w in first.warnings)
    data = first.as_dict()
    assert data["fallback"]["provider"] == "fake_fb" and data["fits"] is True
    run_radio(cfg, RUN, conn, lambda e: None, threading.Event(), provider=provider, adapter=fake_text(cfg))
    rewrite = estimate(cfg, RUN, TtsFactory()(cfg, conn), rewrite_script=True)
    assert rewrite.quota_left == 0 and rewrite.fallback.quota_left == 3 and not rewrite.fits
    conn.close()


def test_the_script_is_written_when_both_counts_together_have_room(cfg):
    cfg = with_fallback(cfg, daily_request_cap=3)
    cfg = dataclasses.replace(cfg, tts=dataclasses.replace(cfg.tts, daily_request_cap=4))
    factory = TtsFactory()
    assert run_job(runner_for(cfg, Job(fake_text(cfg)), factory)).status == "ok"
    assert len(factory.sent) == 4 and len(factory.fallback_sent) == 2


# --- retention -------------------------------------------------------------------------------------------


def test_retention_deletes_old_wavs_and_cache_but_keeps_the_episode(cfg):
    conn = connect(cfg)
    run_radio(
        cfg, RUN, conn, lambda e: None, threading.Event(), provider=TtsFactory()(cfg, conn), adapter=fake_text(cfg)
    )
    folder = radio_dir(cfg)
    created = dt.datetime.fromisoformat(episode_json(cfg)["created_at"])

    soon = retention.prune(cfg, created + dt.timedelta(days=cfg.radio.keep_wav_days - 1))
    assert soon.wav_files == 0 and (folder / "voice.wav").exists()

    later = created + dt.timedelta(days=cfg.radio.keep_wav_days + 1)
    cache = cfg.data_dir / "cache" / "tts"
    old = (later - dt.timedelta(days=cfg.radio.cache_days + 1)).timestamp()
    for entry in list(cache.glob("*.wav"))[:2]:
        os.utime(entry, (old, old))
    pruned = retention.prune(cfg, later)
    assert (pruned.wav_runs, pruned.wav_files, pruned.cache_entries) == (1, 7, 2)
    assert not (folder / "voice.wav").exists() and not (folder / "sections").exists()
    for kept in ("episode.mp3", "episode.json", "script.json"):
        assert (folder / kept).is_file()
    assert len(list(cache.glob("*.wav"))) == 4


# --- cancel and shutdown ---------------------------------------------------------------------------------


def test_shutdown_cancels_a_radio_job_waiting_between_requests(cfg):
    cfg = dataclasses.replace(cfg, tts=dataclasses.replace(cfg.tts, min_interval_s=30.0))
    job = Job(fake_text(cfg))
    factory = TtsFactory()
    runner = runner_for(cfg, job, factory)
    started = runner.start("radio", "manual", run_id=RUN)
    deadline = time.monotonic() + WAIT_S
    while not any("waiting" in str(e.get("detail")) for e in list(job.events)):
        assert time.monotonic() < deadline, "the job never reached the wait between requests"
        time.sleep(0.05)
    runner.shutdown()
    assert runner.wait(started.id, WAIT_S)
    assert runner.get(started.id).status == "cancelled"
    assert len(factory.sent) == 1  # the wait was cut short, nothing more was sent
    with pytest.raises(JobError) as e:
        runner.start("radio", "manual", run_id=RUN)
    assert e.value.status == 503


def test_the_rule_tests_never_need_ffmpeg(cfg, monkeypatch):
    """The stub replaces the whole mix, so a machine without ffmpeg still runs the retry and quota tests."""
    monkeypatch.setenv("PATH", "")
    conn = connect(cfg)
    episode = run_radio(
        cfg, RUN, conn, lambda e: None, threading.Event(), provider=TtsFactory()(cfg, conn), adapter=fake_text(cfg)
    )
    assert (radio_dir(cfg) / "episode.mp3").read_bytes() == b"ID3 stub mix"
    assert len(episode["sections"]) == 6
