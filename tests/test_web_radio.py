"""Radio pages and API (spec 5 and 6): player, episode audio with Range, estimate, radio jobs from the page."""

import dataclasses
import datetime as dt
import json
import os
import re
import shutil

import pytest
from starlette.testclient import TestClient

from news_digest.jobs import JobRunner
from news_digest.radio.episode import run_radio, tts_request
from news_digest.store import db
from news_digest.tts import create_provider
from news_digest.web import app as web_app
from tests.job_helpers import WAIT_S, Clock
from tests.radio_helpers import RUN, TtsFactory, fake_text, has_ffmpeg, with_fallback
from tests.web_data import OLD_RUN, V1_RUNS, make_config, make_data_dir

BASE = "http://127.0.0.1:8790"
TOKEN = "tok"
GOOD = {"Origin": BASE, "X-ND-Token": TOKEN}
FORM = {"Origin": BASE, "Content-Type": "application/x-www-form-urlencoded"}
MP3 = bytes(range(256)) * 40  # 10,240 bytes; the page tests only need a file to serve


@pytest.fixture
def data_dir(tmp_path):
    return make_data_dir(tmp_path / "data")


class Site:
    def __init__(self, data_dir, tts_provider=None, script_fake=None, enabled=True, fallback=None):
        cfg = make_config(data_dir)
        self.cfg = dataclasses.replace(
            cfg,
            radio=dataclasses.replace(cfg.radio, enabled=enabled),
            tts=dataclasses.replace(cfg.tts, min_interval_s=0.0),
        )
        if fallback is not None:
            self.cfg = with_fallback(self.cfg, **fallback)
        self.factory = TtsFactory()
        fake = script_fake

        def radio_job(cfg, run_id, conn, on_event, cancel, *, provider, job_id, rewrite_script, section):
            run_radio(
                cfg,
                run_id,
                conn,
                on_event,
                cancel,
                provider=provider,
                job_id=job_id,
                rewrite_script=rewrite_script,
                section=section,
                adapter=fake,
            )

        self.runner = JobRunner(
            self.cfg,
            radio_job=radio_job,
            tts_provider=tts_provider or self.factory,
            now=Clock(dt.datetime(2026, 11, 28, 8, 0, tzinfo=dt.UTC)),
        )
        [(_, app)] = web_app.listener_apps(self.cfg, TOKEN, runner=self.runner)
        self.client = TestClient(app, base_url=BASE)


def write_episode(data_dir, run_id=RUN, *, language="en", dropped=False, fallback_from=None):
    """A hand-written episode (no ffmpeg needed): episode.json, script.json and a small file as the MP3."""
    folder = data_dir / "runs" / run_id / "radio"
    folder.mkdir(parents=True, exist_ok=True)
    text = "مَرْحَبًا بِكُمْ" if language == "ar" else "Good morning."
    script = {
        "language": language,
        "sections": [
            {"id": "intro", "lines": [{"speaker": "A", "text": text}]},
            {"id": "security", "lines": [{"speaker": "A", "text": "Security news."}]},
            {"id": "outro", "lines": [{"speaker": "A", "text": "Thank you for listening."}]},
        ],
    }
    episode = {
        "run_id": RUN,
        "language": language,
        "duration_s": 432.0,
        "sections": [
            {"id": "intro", "title": "Introduction", "start_s": 0.0, "duration_s": 30.0, "dropped": False},
            {"id": "security", "title": "Security & privacy", "start_s": 41.5, "duration_s": 90.0, "dropped": dropped},
            {"id": "outro", "title": "Closing", "start_s": 408.0, "duration_s": 12.0, "dropped": False},
        ],
        "tts": {
            "provider": "fake",
            "model": "fake-tts",
            "voice": "Aoede",
            "style": "",
            "requests": 3,
            "cost_usd": 0.04,
        },
        "music": {
            "file": "nastelbom-breaking-news-news-629327.mp3",
            "title": "Breaking News - News",
            "author": "NastelBom",
            "source_url": "https://pixabay.com/music/main-title-breaking-news-news-629327/",
            "license": "Pixabay Content License",
        },
        "dropped": [{"index": 1, "id": "security", "ratio": 0.6}] if dropped else [],
        "warnings": [],
        "wave": [((n * 7) % 10) + 1 for n in range(72)],
        "created_at": "2026-11-28T09:00:00+01:00",
    }
    for n, section in enumerate(episode["sections"]):
        by_fallback = fallback_from is not None and n >= fallback_from
        section["provider"] = "openai_compat" if by_fallback else "fake"
        section["model"] = "google/gemini-3.8-flash-tts" if by_fallback else "fake-tts"
    if fallback_from is not None:
        episode["tts"]["fallback"] = {"provider": "openai_compat", "model": "google/gemini-3.8-flash-tts"}
    (folder / "script.json").write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")
    (folder / "episode.json").write_text(json.dumps(episode), encoding="utf-8")
    (folder / "episode.mp3").write_bytes(MP3)
    # The sections are in the cache already, so Regenerate costs one request (FakeTTS cache keys).
    return folder


# --- player page -----------------------------------------------------------------------------------------


def test_player_without_episode_shows_the_estimate_and_a_confirm_form(data_dir):
    site = Site(data_dir)
    html = site.client.get(f"/r/{RUN}/radio").text
    assert "Make the radio episode" in html
    assert (
        "<strong>6</strong> TTS requests" in html
        and "10 of 10 requests left today on fake · fake-tts (local count" in html
    )
    assert 'name="kind" value="radio"' in html and f'name="run_id" value="{RUN}"' in html
    assert "Rewrite script" not in html  # no script yet


def test_player_with_an_episode(data_dir):
    write_episode(data_dir)
    site = Site(data_dir)
    html = site.client.get(f"/r/{RUN}/radio").text
    assert f'src="/media/{RUN}/episode.mp3"' in html and "controls" in html  # works without JS
    assert html.count('class="chip') == 3 and 'data-start="41.5"' in html and "<time>0:41</time>" in html
    assert "Arabic" not in html and "English · 7 min 12 s · 3 chapters" in html
    assert "Music: &#34;Breaking News - News&#34; by NastelBom (Pixabay Content License)" in html
    assert 'href="https://pixabay.com/music/main-title-breaking-news-news-629327/"' in html
    assert "Voice: Aoede · fake-tts" in html and "3 requests · $0.04" in html
    assert "Rewrite script" in html and "all 3 sections are read again" not in html  # the plan has 6
    assert "Thank you for listening." in html
    assert 'class="lv-' in html and 'style="' not in html  # no inline styles (CSP)
    assert "Regenerate section" not in html


def test_player_shows_the_dropped_text_warning_and_regenerate_with_its_estimate(data_dir):
    write_episode(data_dir, dropped=True)
    site = Site(data_dir)
    html = site.client.get(f"/r/{RUN}/radio").text
    assert "Section 2 (Security &amp; privacy) may be missing part of its text." in html
    form = re.search(
        r'<form action="/api/jobs" method="post" class="btn-row">'
        r'((?:(?!</form>).)*name="section"(?:(?!</form>).)*)</form>',
        html,
        re.S,
    )
    assert form and 'value="security"' in form[1] and "Regenerate section" in form[1]
    assert "<strong>3</strong> TTS requests" in html  # the hand-written sections are not in the cache
    assert "2 other section(s) are no longer in the cache" in html


def test_arabic_script_is_rtl(data_dir):
    write_episode(data_dir, language="ar")
    html = Site(data_dir).client.get(f"/r/{RUN}/radio").text
    assert 'class="card card-pad script" lang="ar" dir="rtl"' in html
    assert "Arabic · 7 min 12 s" in html


def test_player_of_an_older_digest_says_it_cannot_get_an_episode(data_dir):
    html = Site(data_dir).client.get(f"/r/{V1_RUNS[0]}/radio").text
    assert "made by an older version of the app" in html and 'name="kind" value="radio"' not in html


def test_an_older_run_keeps_its_episode_playable(data_dir):
    write_episode(data_dir, OLD_RUN)
    client = Site(data_dir).client
    assert f'href="/r/{OLD_RUN}/radio"' in client.get("/radio").text
    html = client.get(f"/r/{OLD_RUN}/radio").text
    assert f'src="/media/{OLD_RUN}/episode.mp3"' in html and "made by an older version" in html


def test_without_a_tts_key_the_page_explains_and_the_button_is_off(data_dir):
    site = Site(data_dir, tts_provider=create_provider)  # the real factory: make_config has no TTS key file
    html = site.client.get(f"/r/{RUN}/radio").text
    assert "no TTS key" in html
    assert re.search(r"<button[^>]*disabled[^>]*>.*Make radio episode", html)


def test_home_radio_and_run_pages_link_the_episode(data_dir):
    write_episode(data_dir)
    site = Site(data_dir)
    home = site.client.get("/").text
    assert f'<a href="/r/{RUN}/radio">Radio, Saturday 28 November</a>' in home and "data-player" in home
    radio = site.client.get("/radio").text
    assert f'href="/r/{RUN}/radio"' in radio
    r = site.client.get(f"/radio?run={RUN}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/r/{RUN}/radio"
    jobs = site.client.get("/run").text
    assert 'action="/radio" method="get"' in jobs and f'<option value="{RUN}">' in jobs
    digest = site.client.get(f"/r/{RUN}").text
    assert f'href="/r/{RUN}/radio"' in digest
    about = site.client.get("/about").text
    assert '"Breaking News - News" by NastelBom' in about and '"News - Breaking News" by Krasnoshchok' in about
    assert 'href="https://pixabay.com/music/main-title-news-breaking-news-607255/"' in about


def test_home_without_an_episode_offers_make_radio_through_the_confirm_step(data_dir):
    """W5: the radio card and the radio tile open the run's radio page (estimate and confirm), never a job."""
    site = Site(data_dir)
    home = site.client.get("/").text
    assert f'<a class="btn btn-primary player-action" href="/r/{RUN}/radio" data-make-radio>' in home
    assert "Make radio episode</a>" in home
    tile = home.split('data-tile="make-radio"', 1)[0].rsplit("<a ", 1)[1]
    assert f'href="/r/{RUN}/radio"' in tile
    assert 'data-tile="listen"' not in home and "disabled" not in home.split('class="tiles"', 1)[1].split("</nav>")[0]
    assert 'name="kind" value="radio"' not in home  # Home never starts a radio job itself
    assert not site.runner.recent()


def test_home_with_an_episode_has_listen_and_no_make_radio(data_dir):
    write_episode(data_dir)
    home = Site(data_dir).client.get("/").text
    assert f'<a class="tile is-primary" href="/r/{RUN}/radio" data-tile="listen">' in home
    assert "data-make-radio" not in home and 'data-tile="make-radio"' not in home


def test_home_with_radio_off_has_no_radio_buttons(data_dir):
    home = Site(data_dir, enabled=False).client.get("/").text
    assert "data-make-radio" not in home and 'data-tile="make-radio"' not in home
    assert 'data-tile="listen"' not in home and f'href="/r/{RUN}/radio"' not in home
    assert "Radio is off in config ([radio] enabled)." in home
    write_episode(data_dir)  # an episode made before still plays (spec 1, radio switch)
    home = Site(data_dir, enabled=False).client.get("/").text
    assert 'data-tile="listen"' in home and "data-make-radio" not in home


def test_home_without_a_current_digest_has_no_radio(data_dir):
    shutil.rmtree(data_dir / "runs" / RUN)  # only older digests are left: Home shows the first run page
    home = Site(data_dir).client.get("/").text
    assert "data-make-radio" not in home and 'data-tile="make-radio"' not in home and 'data-tile="listen"' not in home


# --- episode audio ---------------------------------------------------------------------------------------


def test_media_serves_the_mp3_with_range_requests(data_dir):
    write_episode(data_dir)
    client = Site(data_dir).client
    full = client.get(f"/media/{RUN}/episode.mp3")
    assert full.status_code == 200 and full.headers["content-type"] == "audio/mpeg"
    assert full.headers["accept-ranges"] == "bytes" and full.content == MP3
    part = client.get(f"/media/{RUN}/episode.mp3", headers={"Range": "bytes=100-199"})
    assert part.status_code == 206 and part.content == MP3[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(MP3)}"
    tail = client.get(f"/media/{RUN}/episode.mp3", headers={"Range": "bytes=-50"})
    assert tail.status_code == 206 and tail.content == MP3[-50:]
    bad = client.get(f"/media/{RUN}/episode.mp3", headers={"Range": f"bytes={len(MP3) + 10}-"})
    assert bad.status_code == 416
    head = client.head(f"/media/{RUN}/episode.mp3")
    assert head.status_code == 200 and head.headers["content-length"] == str(len(MP3))
    assert "content-security-policy" in full.headers


def test_media_refuses_bad_or_missing_runs(data_dir):
    client = Site(data_dir).client
    assert client.get(f"/media/{RUN}/episode.mp3").status_code == 404
    assert client.get("/media/..%2F..%2Fapp.db/episode.mp3").status_code == 404
    assert client.get("/media/2026-11-28-08000/episode.mp3").status_code == 404


# --- estimate API ----------------------------------------------------------------------------------------


def test_estimate_api(data_dir):
    client = Site(data_dir).client
    r = client.get(f"/api/radio/estimate?run_id={RUN}")
    assert r.status_code == 200
    data = r.json()
    assert (data["script"], data["requests"], data["quota_left"], data["fits"]) == ("write", 6, 10, True)
    assert client.get("/api/radio/estimate?run_id=x").status_code == 400
    assert client.get("/api/radio/estimate?run_id=2026-01-01-0000").status_code == 404
    v1 = client.get(f"/api/radio/estimate?run_id={V1_RUNS[0]}")
    assert v1.status_code == 400 and "older app version" in v1.json()["error"]
    assert client.get(f"/api/radio/estimate?run_id={RUN}&section=../x").status_code == 400
    write_episode(data_dir)
    one = client.get(f"/api/radio/estimate?run_id={RUN}&section=outro").json()
    assert one["section"] == "outro" and one["requests"] == 3
    rewrite = client.get(f"/api/radio/estimate?run_id={RUN}&rewrite_script=1").json()
    assert rewrite["script"] == "rewrite" and any("read again" in w for w in rewrite["warnings"])


# --- radio jobs from the page ----------------------------------------------------------------------------


def test_radio_job_api_refuses_bad_bodies(data_dir):
    client = Site(data_dir).client
    for body, status in (
        ({"kind": "radio"}, 400),
        ({"kind": "radio", "run_id": RUN, "rewrite_script": "yes"}, 400),
        ({"kind": "radio", "run_id": RUN, "section": 3}, 400),
        ({"kind": "radio", "run_id": "2026-01-01-0000"}, 404),
        ({"kind": "radio", "run_id": V1_RUNS[0]}, 400),
    ):
        r = client.post("/api/jobs", headers=GOOD, json=body)
        assert r.status_code == status, body
    assert client.post("/api/jobs", headers={"Origin": BASE}, json={"kind": "radio", "run_id": RUN}).status_code == 403


@pytest.mark.skipif(not has_ffmpeg(), reason="ffmpeg is needed for the mix")
def test_the_confirm_form_starts_the_job_and_the_player_shows_the_episode(data_dir):
    site = Site(data_dir, script_fake=fake_text(make_config(data_dir)))  # default radio rules: plain English
    r = site.client.post(
        "/api/jobs", headers=FORM, content=f"token={TOKEN}&kind=radio&run_id={RUN}", follow_redirects=False
    )
    assert r.status_code == 303, r.text
    job_id = int(r.headers["location"].rsplit("=", 1)[1])
    assert site.runner.wait(job_id, 6 * WAIT_S)
    job = site.runner.get(job_id)
    assert job.status == "ok", job.error
    assert (job.kind, job.run_id) == ("radio", RUN)
    html = site.client.get(f"/r/{RUN}/radio").text
    assert "6 chapters" in html and f'src="/media/{RUN}/episode.mp3"' in html
    page = site.client.get(f"/run?job={job_id}").text
    assert "data-open-episode" in page and "Mix with the music" in page and "Episode saved:" in page
    assert site.client.get(f"/media/{RUN}/episode.mp3", headers={"Range": "bytes=0-9"}).status_code == 206


# --- Try again after a failed Rewrite script ---------------------------------------------------------------


def test_an_episode_older_than_its_script_offers_try_again(data_dir):
    folder = write_episode(data_dir)
    site = Site(data_dir)
    html = site.client.get(f"/r/{RUN}/radio").text
    assert "data-try-again" not in html  # the script and the episode belong together
    # A Rewrite script that failed after writing the new script: the episode is older than script.json.
    script = json.loads((folder / "script.json").read_text(encoding="utf-8"))
    script["sections"][1]["lines"][0]["text"] = "New security text from the rewrite."
    (folder / "script.json").write_text(json.dumps(script), encoding="utf-8")
    stamp = (folder / "episode.json").stat().st_mtime
    os.utime(folder / "script.json", (stamp + 10, stamp + 10))
    html = site.client.get(f"/r/{RUN}/radio").text
    assert 'data-try-again="true"' in html and "The episode above is older than the script" in html
    assert "<strong>3</strong> TTS requests" in html  # none of the new sections is in the cache
    form = re.search(r'<section class="card card-pad" aria-labelledby="make-h".*?</section>', html, re.S)
    assert form and 'name="run_id"' in form[0] and "Try again" in form[0] and 'name="section"' not in form[0]
    assert "New security text from the rewrite." in html


def test_try_again_shows_when_the_newer_script_is_fully_cached(data_dir, tmp_path):
    """A Rewrite script that read every section but failed in join or mix: Try again only joins and mixes."""
    folder = write_episode(data_dir)
    site = Site(data_dir)
    script = json.loads((folder / "script.json").read_text(encoding="utf-8"))
    conn = db.connect(data_dir / db.DB_NAME)
    try:
        site.factory(site.cfg, conn).synthesize(tts_request(site.cfg, script), tmp_path / "sections")
    finally:
        conn.close()
    stamp = (folder / "episode.json").stat().st_mtime
    os.utime(folder / "script.json", (stamp + 10, stamp + 10))
    html = site.client.get(f"/r/{RUN}/radio").text
    assert 'data-try-again="true"' in html and "The episode above is older than the script" in html
    assert "<strong>0</strong> TTS requests · 3 from the cache" in html
    card = re.search(r'<section class="card card-pad" aria-labelledby="make-h".*?</section>', html, re.S)
    assert card and re.search(r"<button[^>]*>.*Try again</button>", card[0])
    assert "disabled" not in re.search(r"<button[^>]*>", card[0].split("<form", 1)[1])[0]


# --- [radio] enabled = false ---------------------------------------------------------------------------


def test_radio_off_hides_every_job_form_and_refuses_jobs(data_dir):
    write_episode(data_dir, dropped=True)
    site = Site(data_dir, enabled=False)
    html = site.client.get(f"/r/{RUN}/radio").text
    assert "data-radio-off" in html and f'src="/media/{RUN}/episode.mp3"' in html  # old episodes still play
    assert 'name="kind" value="radio"' not in html
    assert "Regenerate section" not in html and "Rewrite script" not in html and "data-try-again" not in html
    jobs = site.client.get("/run").text
    assert "data-radio-off" in jobs and 'action="/radio"' not in jobs
    digest = site.client.get(f"/r/{RUN}").text
    assert "Listen</a>" in digest  # the episode still plays
    (data_dir / "runs" / RUN / "radio" / "episode.json").unlink()
    digest = site.client.get(f"/r/{RUN}").text
    assert f'href="/r/{RUN}/radio"' not in digest and "Radio is off in config" in digest
    assert "data-radio-off" in site.client.get("/radio").text
    est = site.client.get(f"/api/radio/estimate?run_id={RUN}")
    assert est.status_code == 400 and est.json() == {"error": "radio is off in config ([radio] enabled)"}
    r = site.client.post("/api/jobs", headers=GOOD, json={"kind": "radio", "run_id": RUN})
    assert r.status_code == 400 and r.json()["error"] == "radio is off in config ([radio] enabled)"


# --- W4b: TTS fallback -----------------------------------------------------------------------------------


def test_player_names_the_fallback_and_the_sections_it_made(data_dir):
    write_episode(data_dir, fallback_from=1)
    html = Site(data_dir).client.get(f"/r/{RUN}/radio").text
    assert "Voice: Aoede · fake-tts" in html
    assert "Fallback: openai_compat · google/gemini-3.8-flash-tts, sections 2 to 3" in html
    assert html.count('data-made-by="openai_compat · google/gemini-3.8-flash-tts"') == 2
    assert "Made by the fallback: openai_compat · google/gemini-3.8-flash-tts." in html


def test_player_without_fallback_sections_shows_no_fallback_line(data_dir):
    write_episode(data_dir)
    html = Site(data_dir).client.get(f"/r/{RUN}/radio").text
    assert "Fallback:" not in html and "data-made-by" not in html


def test_estimate_shows_the_main_provider_and_the_fallback_worst_case(data_dir):
    site = Site(data_dir, fallback={"daily_request_cap": 4})
    html = site.client.get(f"/r/{RUN}/radio").text
    assert "10 of 10 requests left today on fake · fake-tts (local count" in html
    assert "data-estimate-fallback" in html and "Fallback fake_fb · fake-fb-tts" in html
    assert "cost not known if every section above uses it; 4 of 4 left today" in html
    body = site.client.get(f"/api/radio/estimate?run_id={RUN}").json()
    assert (body["provider"], body["model"]) == ("fake", "fake-tts")
    assert body["fallback"]["provider"] == "fake_fb" and body["fallback"]["quota_left"] == 4
    assert body["fallback"]["cost_usd"] is None and body["fits"] is True


def test_estimate_without_fallback_has_no_fallback_line(data_dir):
    site = Site(data_dir)
    assert "data-estimate-fallback" not in site.client.get(f"/r/{RUN}/radio").text
    assert site.client.get(f"/api/radio/estimate?run_id={RUN}").json()["fallback"] is None
