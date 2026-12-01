"""The encrypted key store (news_digest/keystore.py), its config link (`api_key_name`), the loaders, doctor and the
`keys` command. No value ever appears in a message or in the files in clear text."""

import json
import os
import stat
from pathlib import Path

import pytest

from news_digest import cli, keystore
from news_digest.config import ConfigError, TextConfig, TtsConfig, load_config_file, parse_config
from news_digest.textgen.base import ConfigError as TextConfigError
from news_digest.textgen.http_api import load_key
from news_digest.tts.base import ConfigError as TtsConfigError
from news_digest.tts.base import read_api_key

SECRET = "sk-or-v1-keystore-SECRET-do-not-leak-7f2a"
OPENROUTER = "https://openrouter.ai:443"
NO_ENV: dict[str, str] = {}


@pytest.fixture(autouse=True)
def no_master_env(monkeypatch):
    monkeypatch.delenv(keystore.ENV_MASTER_KEY, raising=False)
    monkeypatch.delenv(keystore.ENV_MASTER_KEY_FILE, raising=False)


@pytest.fixture
def paths(tmp_path):
    store = tmp_path / "data" / "keys.json"
    master = tmp_path / "conf" / "master.key"
    return store, master


def ref(paths, name="text", server=OPENROUTER):
    store, master = paths
    return keystore.KeyRef(name, store, master, server)


def test_round_trip_creates_a_private_master_key_and_never_stores_the_value(paths):
    store, master = paths
    info = keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    assert info.name == "text" and info.server == OPENROUTER and keystore.KID.fullmatch(info.kid)
    assert keystore.read_key(ref(paths), NO_ENV) == SECRET
    for path in (store, master):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(master.parent.stat().st_mode) == 0o700
    assert SECRET not in store.read_text() and SECRET not in master.read_text()
    data = json.loads(store.read_text())
    assert data["version"] == 1 and set(data["keys"]["text"]) == {"kid", "nonce", "data", "server", "saved_at"}


def test_every_write_uses_a_new_nonce(paths):
    store, master = paths
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    first = json.loads(store.read_text())["keys"]["text"]
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    second = json.loads(store.read_text())["keys"]["text"]
    assert first["nonce"] != second["nonce"] and first["data"] != second["data"]


def test_a_wrong_master_key_fails_cleanly(paths):
    store, master = paths
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    kid = master.read_text().split(":")[1]
    other = keystore.new_master_line().split(":")
    master.write_text(f"{other[0]}:{kid}:{other[2]}\n")  # same id, another key
    with pytest.raises(keystore.KeyStoreError) as e:
        keystore.read_key(ref(paths), NO_ENV)
    assert "does not decrypt" in str(e.value) and SECRET not in str(e.value)
    master.write_text(keystore.new_master_line() + "\n")  # another id
    with pytest.raises(keystore.KeyStoreError, match="does not hold"):
        keystore.read_key(ref(paths), NO_ENV)
    master.unlink()
    with pytest.raises(keystore.KeyStoreError, match="no master key"):
        keystore.read_key(ref(paths), NO_ENV)


def test_an_entry_moved_to_another_name_or_server_does_not_decrypt(paths):
    store, master = paths
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    data = json.loads(store.read_text())
    entry = data["keys"]["text"]
    data["keys"]["tts"] = dict(entry)
    data["keys"]["text"]["server"] = "https://evil.example:443"
    store.write_text(json.dumps(data))
    with pytest.raises(keystore.KeyStoreError, match="does not decrypt"):
        keystore.read_key(ref(paths, "tts"), NO_ENV)
    with pytest.raises(keystore.KeyStoreError, match="does not decrypt"):
        keystore.read_key(ref(paths, "text", "https://evil.example:443"), NO_ENV)


def test_a_key_is_only_given_to_the_server_it_was_saved_for(paths):
    store, master = paths
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    with pytest.raises(keystore.KeyStoreError) as e:
        keystore.read_key(ref(paths, server="https://evil.example:443"), NO_ENV)
    assert "is for https://openrouter.ai:443" in str(e.value) and SECRET not in str(e.value)
    assert keystore.server_of("https://openrouter.ai/api/v1") == keystore.server_of("https://OpenRouter.ai:443/x")
    assert keystore.server_of("http://openrouter.ai/api/v1") != OPENROUTER


def test_master_key_from_the_environment_or_a_named_file(paths, tmp_path):
    store, master = paths
    line = keystore.new_master_line()
    env = {keystore.ENV_MASTER_KEY: line}
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, env)
    assert not master.exists()  # the default file is not made when the variable is set
    assert keystore.read_key(ref(paths), env) == SECRET
    named = tmp_path / "secret-master"
    env_file = {keystore.ENV_MASTER_KEY_FILE: str(named)}
    with pytest.raises(keystore.KeyStoreError, match="does not exist"):
        keystore.save_key(store, master, "tts", OPENROUTER, SECRET, env_file)  # never created at a named path
    named.write_text(f"# my master key\n{line}\n")
    assert keystore.read_key(ref(paths), env_file) == SECRET
    assert keystore.master_source(master, env).describe() == "the environment variable NEWS_DIGEST_MASTER_KEY"


@pytest.mark.parametrize(
    "text, message",
    [
        ("", "holds no master key"),
        ("nd-mk1:zz:abc", "not a master key file"),
        ("nd-mk1:0011aabb:YWJj", "must be 32 bytes"),
    ],
)
def test_bad_master_key_files(text, message):
    with pytest.raises(keystore.KeyStoreError, match=message):
        keystore.parse_master(text, "test")


def test_rotate_with_a_new_master_key(paths):
    store, master = paths
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    keystore.save_key(store, master, "tts", "https://generativelanguage.googleapis.com:443", "AIza-tts", NO_ENV)
    old_kid = master.read_text().split(":")[1]
    report = keystore.rotate(store, master, NO_ENV, new=True)
    assert report.new_kid and report.new_kid != old_kid and report.dropped == [old_kid]
    assert sorted(report.reencrypted) == ["text", "tts"]
    assert master.read_text().count("nd-mk1:") == 1 and report.new_kid in master.read_text()
    assert stat.S_IMODE(master.stat().st_mode) == 0o600
    assert {k.kid for k in keystore.list_keys(store)} == {report.new_kid}
    assert keystore.read_key(ref(paths), NO_ENV) == SECRET


def test_rotate_from_an_old_key_in_the_environment(paths):
    store, master = paths
    old = keystore.new_master_line()
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, {keystore.ENV_MASTER_KEY: old})
    new = keystore.new_master_line()
    env = {keystore.ENV_MASTER_KEY: f"{new} {old}"}  # the new key first, the old one to read
    with pytest.raises(keystore.KeyStoreError, match="put a new key first"):
        keystore.rotate(store, master, env, new=True)
    keystore.rotate(store, master, env)
    assert keystore.read_key(ref(paths), {keystore.ENV_MASTER_KEY: new}) == SECRET


def test_remove_and_list_never_show_values(paths):
    store, master = paths
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    assert [k.name for k in keystore.list_keys(store)] == ["text"]
    assert keystore.remove_key(store, "text") and not keystore.remove_key(store, "text")
    assert keystore.list_keys(store) == []


@pytest.mark.parametrize("value", ["", "two words", "é-key", "x" * 5000])
def test_bad_values_are_refused_without_echo(paths, value):
    store, master = paths
    with pytest.raises(keystore.KeyStoreError) as e:
        keystore.save_key(store, master, "text", OPENROUTER, value, NO_ENV)
    assert value.strip() == "" or value not in str(e.value)


# --- config and loaders --------------------------------------------------------------------------------------


def write_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "conf" / "config.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(f'data_dir = "{tmp_path / "data"}"\ntimezone = "UTC"\n{body}')
    return path


TEXT = '[text]\nmethod = "openai_compat"\nbase_url = "https://openrouter.ai/api/v1"\nmodel = "m"\n'


def test_api_key_name_binds_the_store_the_master_and_the_server(tmp_path):
    path = write_config(
        tmp_path, TEXT + 'api_key_name = "text"\n[text.tasks.digest]\nbase_url = "https://x.example/v1"\n'
    )
    cfg = load_config_file(path)
    saved = cfg.text.api_key_saved
    assert saved == keystore.KeyRef("text", tmp_path / "data" / "keys.json", path.parent / "master.key", OPENROUTER)
    # a task with its own server inherits the name, but for its own server: the key is refused there
    assert cfg.text_for("digest").api_key_saved.server == "https://x.example:443"
    keystore.save_key(saved.store, saved.master_default, "text", OPENROUTER, SECRET, NO_ENV)
    assert load_key(cfg.text, NO_ENV) == SECRET
    with pytest.raises(TextConfigError, match=r"is for https://openrouter\.ai:443"):
        load_key(cfg.text_for("digest"), NO_ENV)
    assert load_key(cfg.text, {"MY_KEY": "from-env"}) == SECRET  # no api_key_env set: the variable is not read
    env_path = write_config(tmp_path, TEXT + 'api_key_name = "text"\napi_key_env = "MY_KEY"\n')
    assert load_key(load_config_file(env_path).text, {"MY_KEY": "from-env"}) == "from-env"  # the variable wins


def test_api_key_name_and_file_in_one_table_are_refused(tmp_path):
    path = write_config(tmp_path, TEXT + 'api_key_name = "text"\napi_key_file = "/k"\n')
    with pytest.raises(ConfigError, match="cannot both be set"):
        load_config_file(path)
    with pytest.raises(ConfigError, match="saved key name"):
        load_config_file(write_config(tmp_path, TEXT + 'api_key_name = "Bad Name"\n'))
    # a task that sets a key file does not keep the [text] saved key
    cfg = load_config_file(
        write_config(tmp_path, TEXT + 'api_key_name = "text"\n[text.tasks.digest]\napi_key_file = "/k"\n')
    )
    assert cfg.text_for("digest").api_key_saved is None and cfg.text_for("digest").api_key_file == Path("/k")


def test_tts_saved_key_uses_the_gemini_server_by_default(tmp_path):
    cfg = load_config_file(write_config(tmp_path, '[tts]\nprovider = "gemini"\napi_key_name = "tts"\n'))
    saved = cfg.tts.api_key_saved
    assert saved.server == "https://generativelanguage.googleapis.com:443"
    keystore.save_key(saved.store, saved.master_default, "tts", saved.server, SECRET, NO_ENV)
    assert read_api_key(None, None, NO_ENV, "tts", saved) == SECRET
    with pytest.raises(TtsConfigError) as e:
        read_api_key(None, None, NO_ENV, "tts", keystore.KeyRef("nope", saved.store, saved.master_default, ""))
    assert "no saved key 'nope'" in str(e.value)


def test_defaults_have_no_saved_key():
    assert TextConfig().api_key_saved is None and TtsConfig().api_key_saved is None
    cfg = parse_config({"text": {"method": "claude_cli"}}, Path("/tmp/x/config.toml"))
    assert cfg.text.api_key_saved is None


# --- doctor and the keys command -----------------------------------------------------------------------------


def doctor_lines(path: Path, env: dict[str, str]) -> str:
    from news_digest import doctor
    from tests.test_doctor import Calls, output, probes

    return output(doctor.run_doctor(str(path), probes(Calls(), environ=env)))


def test_doctor_checks_the_saved_key_and_the_master_key_place(tmp_path):
    path = write_config(tmp_path, TEXT + 'api_key_name = "text"\n')
    cfg = load_config_file(path)
    text = doctor_lines(path, NO_ENV)
    assert "no saved key 'text'" in text and "the master key is made on the first save" in text
    keystore.save_key(cfg.text.api_key_saved.store, path.parent / "master.key", "text", OPENROUTER, SECRET, NO_ENV)
    text = doctor_lines(path, NO_ENV)
    assert "saved key 'text' (encrypted, for https://openrouter.ai:443)" in text
    assert f"{path.parent / 'master.key'}, 1 saved key" in text and SECRET not in text
    # Docker layout: the config (and so the default master key) in the data folder
    docker = tmp_path / "docker"
    docker.mkdir()
    dpath = docker / "config.toml"
    dpath.write_text(f'data_dir = "{docker}"\ntimezone = "UTC"\n{TEXT}api_key_name = "text"\n')
    keystore.save_key(docker / "keys.json", docker / "master.key", "text", OPENROUTER, SECRET, NO_ENV)
    assert "is in the data folder" in doctor_lines(dpath, NO_ENV)
    os.chmod(docker / "master.key", 0o644)
    assert "chmod 600" in doctor_lines(dpath, NO_ENV)


def test_keys_command_lists_and_rotates_without_values(tmp_path, capsys):
    path = write_config(tmp_path, TEXT + 'api_key_name = "text"\n')
    keystore.save_key(tmp_path / "data" / "keys.json", path.parent / "master.key", "text", OPENROUTER, SECRET, NO_ENV)
    assert cli.main(["--config", str(path), "keys", "list"]) == 0
    out = capsys.readouterr().out
    assert "text  https://openrouter.ai:443  master key" in out and SECRET not in out
    assert cli.main(["--config", str(path), "keys", "rotate", "--new"]) == 0
    out = capsys.readouterr().out
    assert "new master key" in out and "encrypted again: text" in out and "old master keys removed" in out
    target = tmp_path / "new.key"
    assert cli.main(["keys", "new-master", str(target)]) == 0
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert cli.main(["keys", "new-master", str(target)]) == 1
    assert "already exists" in capsys.readouterr().err


def test_install_service_warns_about_a_master_key_from_the_shell(monkeypatch):
    from news_digest.service import env_key_warnings

    cfg = parse_config({}, Path("/tmp/nd-test/config.toml"))
    assert env_key_warnings(cfg) == []
    monkeypatch.setenv(keystore.ENV_MASTER_KEY_FILE, "/run/secrets/master.key")
    assert "NEWS_DIGEST_MASTER_KEY_FILE is set in your shell" in env_key_warnings(cfg)[0]


# --- review fixes (PR #7) -------------------------------------------------------------------------------------


def test_a_missing_master_key_is_never_replaced_while_keys_are_saved(paths):
    store, master = paths
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    master.unlink()
    with pytest.raises(keystore.KeyStoreError) as e:
        keystore.save_key(store, master, "tts", OPENROUTER, SECRET, NO_ENV)
    assert "keys.json holds 1 saved key but there is no master key" in str(e.value) and "restore" in str(e.value)
    assert not master.exists() and [k.name for k in keystore.list_keys(store)] == ["text"]
    status = keystore.key_status(store, master, "text", NO_ENV)
    assert status.info.server == OPENROUTER and "no master key" in status.problem
    store.unlink()  # the way out the message names
    keystore.save_key(store, master, "tts", OPENROUTER, SECRET, NO_ENV)
    assert keystore.key_status(store, master, "tts", NO_ENV).problem is None


def test_key_status_reports_an_entry_the_current_master_cannot_read(paths):
    store, master = paths
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    assert keystore.key_status(store, master, "nope", NO_ENV) is None
    master.write_text(keystore.new_master_line() + "\n")
    status = keystore.key_status(store, master, "text", NO_ENV)
    assert "does not hold" in status.problem and SECRET not in status.problem


def test_the_first_master_key_is_made_once_and_never_half_written(paths, monkeypatch):
    store, master = paths
    master.parent.mkdir(parents=True)
    master.write_text(keystore.new_master_line() + "\n")  # made by another process in the meantime
    before = master.read_text()
    with pytest.raises(FileExistsError):
        keystore._write_private(master, keystore.new_master_line() + "\n", exclusive=True)
    assert master.read_text() == before and not [p for p in master.parent.iterdir() if p.name.startswith(".")]
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)  # uses the existing one
    assert master.read_text() == before


def test_the_default_master_folder_can_be_moved_by_a_variable(tmp_path):
    config = tmp_path / "data" / "config.toml"
    assert keystore.default_master_path(config, {}) == tmp_path / "data" / "master.key"
    env = {keystore.ENV_MASTER_KEY_DIR: str(tmp_path / "keys")}
    assert keystore.default_master_path(config, env) == tmp_path / "keys" / "master.key"
    assert keystore.master_note(tmp_path / "keys" / "master.key", tmp_path / "data", {}) is None
    keystore.save_key(tmp_path / "data" / "keys.json", tmp_path / "data" / "master.key", "text", OPENROUTER, SECRET, {})
    assert "is in the data folder" in keystore.master_note(tmp_path / "data" / "master.key", tmp_path / "data", {})


def test_a_crash_in_the_middle_of_a_rotation_leaves_a_readable_store(paths, monkeypatch):
    store, master = paths
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    real = keystore._write_store

    def crash(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(keystore, "_write_store", crash)
    with pytest.raises(keystore.KeyStoreError, match="No space left"):
        keystore.rotate(store, master, NO_ENV, new=True)
    assert master.read_text().count("nd-mk1:") == 2  # the new key first, the old one still there
    assert keystore.read_key(ref(paths), NO_ENV) == SECRET
    monkeypatch.setattr(keystore, "_write_store", real)
    report = keystore.rotate(store, master, NO_ENV, new=True)  # running it again finishes it
    assert len(report.dropped) == 2 and master.read_text().count("nd-mk1:") == 1
    assert keystore.read_key(ref(paths), NO_ENV) == SECRET


def test_rotate_maps_a_master_write_error(paths, monkeypatch):
    store, master = paths
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    real = keystore._write_private
    calls = []

    def fail_last(path, text, **kwargs):
        calls.append(path)
        if path == master and len(calls) > 1:
            raise OSError(13, "Permission denied")
        return real(path, text, **kwargs)

    monkeypatch.setattr(keystore, "_write_private", fail_last)
    with pytest.raises(keystore.KeyStoreError, match="cannot write the master key"):
        keystore.rotate(store, master, NO_ENV, new=True)
    monkeypatch.setattr(keystore, "_write_private", real)
    assert keystore.read_key(ref(paths), NO_ENV) == SECRET


def test_a_save_waits_for_a_rotation(paths):
    """The rotation holds the store lock from start to end; a save takes the same lock before it reads the master
    keys, so it can never write an entry with a master key that the rotation then drops."""
    import threading

    store, master = paths
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    done = []
    with keystore._locked(store):  # stands for a running rotation
        t = threading.Thread(
            target=lambda: done.append(keystore.save_key(store, master, "tts", OPENROUTER, SECRET, NO_ENV))
        )
        t.start()
        t.join(0.5)
        assert not done
        master.write_text(keystore.new_master_line() + "\n" + master.read_text())  # the rotation adds a key
    t.join(5)
    assert done and done[0].kid == master.read_text().split(":")[1]  # the save used the new first key


def test_rotate_new_never_replaces_a_missing_master_key_while_keys_are_saved(paths):
    store, master = paths
    keystore.save_key(store, master, "text", OPENROUTER, SECRET, NO_ENV)
    kept = master.read_text()
    master.unlink()
    with pytest.raises(keystore.KeyStoreError, match="restore that file"):
        keystore.rotate(store, master, NO_ENV, new=True)
    assert not master.exists()  # nothing written, so a save keeps refusing too
    with pytest.raises(keystore.KeyStoreError, match="restore that file"):
        keystore.save_key(store, master, "tts", OPENROUTER, SECRET, NO_ENV)
    master.write_text(kept)
    assert keystore.read_key(ref(paths), NO_ENV) == SECRET
