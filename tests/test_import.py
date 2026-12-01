"""`news-digest import` on the synthetic old-format archive (tests/fixtures/v1)."""

import hashlib
import json
import shutil
import stat

import pytest
from starlette.testclient import TestClient

from news_digest import cli
from news_digest.importer import ImportFailed, convert_sources, import_archive, item_key
from news_digest.init import CONFIG_EXAMPLE, EXAMPLE_SETS, init_files
from news_digest.pipeline.fetch import parse_sources
from news_digest.pipeline.history import recent_history
from news_digest.resources import examples_dir
from news_digest.store import db as store_db
from news_digest.store.prefs import get_pref, set_pref
from news_digest.web import app as web_app
from tests.digest_helpers import FIXTURES, ROOT, example_config
from tests.web_data import make_config

V1 = FIXTURES / "v1"
RUNS = ("2026-11-22-0800", "2026-11-23-0800")


def tree_hash(*roots):
    """sha256 over every path and file under the roots (names, contents and modes)."""
    h = hashlib.sha256()
    for root in roots:
        paths = [root] if root.is_file() else sorted(root.rglob("*"))
        for p in paths:
            h.update(str(p).encode())
            h.update(oct(p.stat().st_mode).encode())
            if p.is_file():
                h.update(p.read_bytes())
    return h.hexdigest()


def set_writable(root, writable):
    for p in [root, *root.rglob("*")]:
        if p.is_dir():
            p.chmod(0o755 if writable else 0o555)
        else:
            p.chmod(0o644 if writable else 0o444)


@pytest.fixture
def old(tmp_path):
    """A read-only copy of the old archive, profile and sources (a write to them fails)."""
    src = tmp_path / "old"
    shutil.copytree(V1, src)
    set_writable(src, False)
    yield src
    set_writable(src, True)


@pytest.fixture
def cfg(tmp_path):
    return example_config(tmp_path / "data")


@pytest.fixture
def conn(cfg):
    cfg.data_dir.mkdir()
    c = store_db.connect(cfg.data_dir / store_db.DB_NAME)
    yield c
    c.close()


def run_import(cfg, conn, old):
    return import_archive(cfg, conn, old / "archive", old / "profile.md", old / "sources.json")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_sources_are_unchanged_after_import(cfg, conn, old):
    before = tree_hash(old)
    run_import(cfg, conn, old)
    assert tree_hash(old) == before


def test_runs_are_copied_with_their_files(cfg, conn, old):
    report = run_import(cfg, conn, old)
    assert report.runs == list(RUNS)
    for run_id in RUNS:
        folder = cfg.data_dir / "runs" / run_id
        assert sorted(p.name for p in folder.iterdir()) == ["brief.txt", "digest.json", "raw.json"]
        for name in ("brief.txt", "digest.json", "raw.json"):
            assert (folder / name).read_bytes() == (old / "archive" / run_id / name).read_bytes()
        assert folder.stat().st_mode & 0o777 == 0o700
    assert not list((cfg.data_dir / "runs").glob(".*"))  # no temporary folder left


def test_runs_rows(cfg, conn, old):
    run_import(cfg, conn, old)
    rows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM runs")}
    assert sorted(rows) == list(RUNS)
    row = rows["2026-11-23-0800"]
    raw = load(old / "archive" / "2026-11-23-0800" / "raw.json")
    assert row == {
        "id": "2026-11-23-0800",
        "created_at": "2026-11-23T08:00:00+01:00",  # raw.json generated_at 07:00 UTC, in Africa/Tunis
        "status": "ok",
        "method": "claude_cli",
        "model": None,
        "window_hours": 24,
        "items": len(raw["items"]),
        "feed_errors": len(raw["errors"]),
        "input_tokens": None,
        "output_tokens": None,
        "cost_usd": None,
        "error": None,
        "has_radio": 0,
    }


def test_feedback_events_become_rows(cfg, conn, old):
    report = run_import(cfg, conn, old)
    assert report.feedback == 4
    rows = [dict(r) for r in conn.execute("SELECT * FROM feedback ORDER BY id")]
    assert [(r["run_id"], r["item_key"], r["kind"]) for r in rows] == [
        ("2026-11-22-0800", "examplia-bank-skimming", "up"),
        ("2026-11-23-0800", "5", "down"),  # ref-5 becomes the ref 5
        ("2026-11-23-0800", "examplia-bank-skimming", "done"),
        ("2026-11-23-0800", "sample-nas-vendor-ends-updates-for-older-models", "up"),  # headline slug kept
    ]
    first = rows[0]
    assert first["created_at"] == "2026-11-22T09:15:02+00:00"
    assert first["headline"] == "Fictional Bank of Examplia checks reports of copied cards"
    assert (first["source"], first["area"], first["undone_at"]) == ("Example Security Wire", "security", None)


def test_item_key():
    assert item_key("ref-12") == "12"
    assert item_key("ref-x") == "ref-x"
    assert item_key("referendum-result") == "referendum-result"


def test_settings_become_prefs(cfg, conn, old):
    report = run_import(cfg, conn, old)
    assert get_pref(conn, "model") is None  # not a preference any more: runs use [text] model
    assert "settings.json model: model is not a preference any more: not imported" in report.notes
    assert get_pref(conn, "window") == "24h"
    assert get_pref(conn, "muted_sources") == ["Example Noisy Feed"]
    assert get_pref(conn, "muted_topics") == ["celebrity gossip"]
    assert sorted(report.prefs) == ["muted_sources", "muted_topics", "window"]


def test_existing_prefs_are_kept_and_mutes_not_merged(cfg, conn, old):
    set_pref(conn, "muted_topics", ["sports"])  # "celebrity gossip" was un-muted in the new app
    set_pref(conn, "muted_sources", [])  # every source was un-muted
    report = run_import(cfg, conn, old)
    assert get_pref(conn, "muted_topics") == ["sports"]
    assert get_pref(conn, "muted_sources") == []
    assert report.prefs_kept == ["muted_sources", "muted_topics"]
    assert report.prefs == ["window"]


def test_muted_lists_lose_repeats(cfg, conn, tmp_path):
    old = tmp_path / "old2"
    shutil.copytree(V1, old)
    settings = {"muted_topics": ["Sports", " sports ", "", 3, "celebrity gossip"]}
    (old / "archive" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    run_import(cfg, conn, old)
    assert get_pref(conn, "muted_topics") == ["Sports", "celebrity gossip"]
    assert get_pref(conn, "muted_sources") is None  # not in settings.json: no pref is made


def test_a_bad_window_is_not_imported(cfg, conn, tmp_path):
    old = tmp_path / "old2"
    shutil.copytree(V1, old)
    (old / "archive" / "settings.json").write_text('{"model": "gpt-9", "window": "99x"}', encoding="utf-8")
    report = run_import(cfg, conn, old)
    assert get_pref(conn, "model") is None and get_pref(conn, "window") is None
    assert any("99x" in n for n in report.notes) and not any("gpt-9" in n for n in report.notes)


def test_profile_is_copied_and_sources_converted(cfg, conn, old):
    report = run_import(cfg, conn, old)
    assert (cfg.data_dir / "profile.md").read_bytes() == (old / "profile.md").read_bytes()
    assert stat.S_IMODE((cfg.data_dir / "profile.md").stat().st_mode) == 0o600
    new = load(cfg.data_dir / "sources.json")
    assert "reddit" not in new
    reddit = [s for s in new["sources"] if s["type"] == "reddit"]
    assert reddit == [
        {"section": "tech", "name": "r/examplehomelab", "type": "reddit", "subreddit": "examplehomelab", "limit": 8},
        {
            "section": "tech",
            "name": "r/exampleprogramming",
            "type": "reddit",
            "subreddit": "exampleprogramming",
            "limit": 8,
        },
        {
            "section": "security",
            "name": "r/examplesecurity",
            "type": "reddit",
            "subreddit": "examplesecurity",
            "limit": 8,
        },
    ]
    old_sources = load(old / "sources.json")
    assert new["sources"][: len(old_sources["sources"])] == old_sources["sources"]
    assert new["sections"] == old_sources["sections"]
    parsed = parse_sources(new)
    assert len(parsed.sources) == len(old_sources["sources"]) + 3
    assert (report.profile, report.sources) == ("copied", "converted")


def test_a_second_import_adds_nothing(cfg, conn, old):
    run_import(cfg, conn, old)
    (cfg.data_dir / "profile.md").write_text("edited in the new app\n", encoding="utf-8")
    report = run_import(cfg, conn, old)
    assert report.runs == [] and len(report.runs_skipped) == 2
    assert report.feedback == 0
    assert conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 2
    assert (cfg.data_dir / "profile.md").read_text(encoding="utf-8") == "edited in the new app\n"
    assert report.profile.startswith("kept") and report.sources.startswith("kept")
    assert report.prefs == []


@pytest.mark.parametrize("set_name", sorted(EXAMPLE_SETS))
def test_unchanged_example_files_are_replaced(cfg, conn, old, set_name):
    # What `news-digest init` copied and nobody edited: the import brings the old files instead.
    profile, sources = EXAMPLE_SETS[set_name]
    shutil.copyfile(examples_dir() / profile, cfg.data_dir / "profile.md")
    shutil.copyfile(examples_dir() / sources, cfg.data_dir / "sources.json")
    report = run_import(cfg, conn, old)
    assert (cfg.data_dir / "profile.md").read_bytes() == (old / "profile.md").read_bytes()
    assert "r/examplehomelab" in (cfg.data_dir / "sources.json").read_text(encoding="utf-8")
    assert report.profile == "copied (replaced the unchanged example)"
    assert report.sources == "converted (replaced the unchanged example)"
    for name in ("profile.md", "sources.json"):
        assert stat.S_IMODE((cfg.data_dir / name).stat().st_mode) == 0o600  # as `init` writes them
    # Run again: the files are now the imported ones, so they are kept.
    again = run_import(cfg, conn, old)
    assert again.profile.startswith("kept") and again.sources.startswith("kept")


def test_an_edited_example_file_is_kept(cfg, conn, old):
    edited = (examples_dir() / "profile.example.md").read_bytes() + b"- I read the news in the morning.\n"
    (cfg.data_dir / "profile.md").write_bytes(edited)
    shutil.copyfile(examples_dir() / "sources.example.json", cfg.data_dir / "sources.json")
    report = run_import(cfg, conn, old)
    assert (cfg.data_dir / "profile.md").read_bytes() == edited
    assert report.profile == "kept (already there)"
    assert report.sources == "converted (replaced the unchanged example)"


def test_a_link_to_an_example_file_is_kept(cfg, conn, old):
    (cfg.data_dir / "profile.md").symlink_to(examples_dir() / "profile.example.md")
    report = run_import(cfg, conn, old)
    assert (cfg.data_dir / "profile.md").is_symlink() and report.profile == "kept (already there)"


def test_init_then_import_gives_the_old_profile_and_sources(tmp_path, old, capsys):
    # The README order: `init`, then `import`. The examples are the real shipped files.
    data = tmp_path / "data"
    examples = tmp_path / "examples"
    examples.mkdir()
    for name in {n for pair in EXAMPLE_SETS.values() for n in pair}:
        shutil.copyfile(examples_dir() / name, examples / name)
    config = write_config(tmp_path, data)
    (examples / CONFIG_EXAMPLE).write_text(config.read_text(encoding="utf-8"), encoding="utf-8")
    config.unlink()
    init_files(config, "generic", examples, timezone="Africa/Tunis")
    assert (data / "profile.md").read_bytes() == (examples_dir() / "profile.example.md").read_bytes()
    assert cli.main(cli_args(config, old)) == 0
    out = capsys.readouterr().out
    assert "profile.md: copied (replaced the unchanged example)" in out
    assert "sources.json: converted (replaced the unchanged example)" in out
    assert (data / "profile.md").read_bytes() == (old / "profile.md").read_bytes()


def test_a_second_import_adds_only_the_new_run(cfg, conn, tmp_path):
    old = tmp_path / "old2"
    shutil.copytree(V1, old)
    run_import(cfg, conn, old)
    shutil.copytree(old / "archive" / "2026-11-23-0800", old / "archive" / "2026-11-24-0800")
    report = run_import(cfg, conn, old)
    assert report.runs == ["2026-11-24-0800"]
    assert report.runs_skipped == [f"{r}: already in the data folder" for r in RUNS]
    assert [r[0] for r in conn.execute("SELECT id FROM runs ORDER BY id")] == [*RUNS, "2026-11-24-0800"]
    assert (cfg.data_dir / "runs" / "2026-11-24-0800" / "digest.json").is_file()
    assert report.feedback == 0


def test_a_failed_copy_rolls_back_everything(cfg, conn, old, monkeypatch):
    real_copyfile = shutil.copyfile
    copies = []

    def copyfile(src, dst, *args, **kwargs):
        copies.append(src)
        if "2026-11-23-0800" in str(src):  # the second run
            raise OSError("disk full (test)")
        return real_copyfile(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copyfile", copyfile)
    with pytest.raises(OSError, match="disk full"):
        run_import(cfg, conn, old)
    assert any("2026-11-22-0800" in str(c) for c in copies)  # the first run was copied before the failure
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM prefs").fetchone()[0] == 0
    assert list((cfg.data_dir / "runs").iterdir()) == []  # no run folders and no .<id>.import folders
    assert not (cfg.data_dir / "profile.md").exists() and not (cfg.data_dir / "sources.json").exists()


def test_runs_without_a_digest_and_extra_files(cfg, conn, tmp_path):
    old = tmp_path / "old2"
    shutil.copytree(V1, old)
    (old / "archive" / "2026-11-23-0800" / "digest.html").write_text("<html>", encoding="utf-8")
    failed = old / "archive" / "2026-11-24-0800"
    failed.mkdir()
    (failed / "raw.json").write_text("{}", encoding="utf-8")
    (old / "archive" / "index.html").write_text("<html>", encoding="utf-8")
    report = run_import(cfg, conn, old)
    assert report.runs == list(RUNS)
    assert report.runs_skipped == ["2026-11-24-0800: no readable digest.json"]
    assert report.files_skipped == ["digest.html"]
    assert not (cfg.data_dir / "runs" / "2026-11-23-0800" / "digest.html").exists()


def test_bad_feedback_events_are_skipped(cfg, conn, tmp_path):
    old = tmp_path / "old2"
    shutil.copytree(V1, old)
    events = load(old / "archive" / "feedback.json")
    events += [
        {"run": "not-a-run", "key": "x", "kind": "up", "ts": "2026-11-23T08:00:00+00:00"},
        {"run": "2026-11-23-0800", "key": "x", "kind": "mute", "ts": "2026-11-23T08:00:00+00:00"},
        {"run": "2026-11-23-0800", "key": "x", "kind": "up", "ts": "2026-11-23T08:00:00"},
        "not an object",
    ]
    (old / "archive" / "feedback.json").write_text(json.dumps(events), encoding="utf-8")
    report = run_import(cfg, conn, old)
    assert report.feedback == 4
    assert len(report.feedback_skipped) == 4


def test_bad_sources_stop_the_import_before_any_write(cfg, conn, tmp_path):
    old = tmp_path / "old2"
    shutil.copytree(V1, old)
    sources = load(old / "sources.json")
    sources["reddit"]["tech"].append("r/bad name")
    (old / "sources.json").write_text(json.dumps(sources), encoding="utf-8")
    with pytest.raises(ImportFailed) as exc:
        run_import(cfg, conn, old)
    assert any("subreddit" in e for e in exc.value.errors)
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0] == 0
    assert not (cfg.data_dir / "runs").exists() or not list((cfg.data_dir / "runs").iterdir())
    assert not (cfg.data_dir / "profile.md").exists()


def test_convert_sources_refuses_a_bad_reddit_map():
    with pytest.raises(ImportFailed):
        convert_sources({"sources": [], "reddit": {"tech": "homelab"}})
    with pytest.raises(ImportFailed):
        convert_sources({"sections": {}})
    assert convert_sources({"sections": {}, "sources": []}) == {"sections": {}, "sources": []}


def test_history_reads_the_imported_runs(cfg, conn, old):
    run_import(cfg, conn, old)
    entries = recent_history(cfg.data_dir, 5)
    assert {(e.run, e.slug) for e in entries} >= {
        ("2026-11-23-0800", "examplia-bank-skimming"),
        ("2026-11-22-0800", "examplia-bank-skimming"),
    }


def write_config(tmp_path, data_dir):
    text = (ROOT / "examples" / "config.example.toml").read_text(encoding="utf-8")
    text = text.replace('data_dir = "~/.local/share/news-digest"', f'data_dir = "{data_dir}"', 1)
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def cli_args(config, old):
    return [
        "--config", str(config), "import",
        "--archive", str(old / "archive"), "--profile", str(old / "profile.md"), "--sources", str(old / "sources.json"),
    ]  # fmt: skip


def test_cli_import(tmp_path, old, capsys):
    data = tmp_path / "data"
    assert cli.main(cli_args(write_config(tmp_path, data), old)) == 0
    out = capsys.readouterr().out
    assert "runs imported: 2" in out and "feedback events imported: 4" in out
    assert (data / "runs" / "2026-11-23-0800" / "digest.json").is_file()


def test_cli_refuses_a_data_folder_inside_the_archive(tmp_path, capsys):
    old = tmp_path / "old2"
    shutil.copytree(V1, old)
    before = tree_hash(old)
    data = old / "archive" / "new-data"
    assert cli.main(cli_args(write_config(tmp_path, data), old)) == 1
    assert "must not be inside each other" in capsys.readouterr().err
    assert not data.exists()
    assert tree_hash(old) == before


def test_cli_reports_missing_inputs(tmp_path, capsys):
    config = write_config(tmp_path, tmp_path / "data")
    missing = tmp_path / "missing"
    assert cli.main(cli_args(config, missing)) == 1
    err = capsys.readouterr().err
    assert "archive folder not found" in err and "profile not found" in err and "sources file not found" in err


def test_the_archive_page_lists_the_imported_runs(tmp_path):
    """The T3.1 web app over a data folder made only by the import."""
    data = tmp_path / "data"
    data.mkdir()
    cfg = make_config(data)
    conn = store_db.connect(data / store_db.DB_NAME)
    try:
        import_archive(cfg, conn, V1 / "archive", V1 / "profile.md", V1 / "sources.json")
    finally:
        conn.close()
    [(_, app)] = web_app.listener_apps(cfg, "tok")
    site = TestClient(app, base_url="http://127.0.0.1:8790")

    r = site.get("/archive")
    assert r.status_code == 200
    text = " ".join(r.text.split())
    assert "2 runs" in text
    assert text.index("Mon 23 Nov") < text.index("Sun 22 Nov")
    assert 'href="/r/2026-11-23-0800"' in r.text and 'href="/r/2026-11-22-0800"' in r.text
    assert "claude_cli" in text  # the method comes from the imported runs row
    # W6: each number shows once, from the imported runs row (raw.json: 5 items, 1 feed error); the v1 digest's
    # own stats strings ("5 items", "4 feeds, 1 error") are not added to the row again
    assert text.count("5 items") == 1 and text.count("1 feed error") == 1 and "4 feeds, 1 error" not in text
    home = " ".join(site.get("/").text.split())
    recent = home.split('id="runs-h"', 1)[1]
    assert recent.count("5 items") == 1 and "4 feeds, 1 error" not in recent

    page = site.get("/r/2026-11-23-0800")
    assert page.status_code == 200
    assert "Monday, 23 November 2026" in page.text
    assert "Fictional Bank of Examplia finds card skimmers on 12 machines" in page.text
    assert 'href="https://security.example.com/2026/11/router-patch"' in page.text  # int ref from the old raw.json
