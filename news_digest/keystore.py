"""Saved provider keys, encrypted at rest (AES-256-GCM).

A key entered in the web UI is never written to config.toml. It goes into `keys.json` in the data folder,
encrypted with a master key that lives outside the data folder. config.toml names the entry with
`api_key_name`.

Files:
- `<data_dir>/keys.json` (mode 600): `{"version": 1, "keys": {name: entry}}`. An entry holds `kid` (the id of the
  master key that encrypted it), `nonce` (12 random bytes, new for every write), `data` (the ciphertext with its
  tag), `server` (the server the key was saved for, as `scheme://host:port`) and `saved_at`. The name, the server
  and the format version are the associated data of the encryption, so an entry moved to another name or edited
  to another server does not decrypt.
- The master key file (mode 600): one line per master key, `nd-mk1:<kid>:<32 bytes in base64url>`. The first line
  encrypts new entries; the other lines only decrypt old ones (rotation). `#` starts a comment line.

Where the master key comes from (the first that is set):
1. `NEWS_DIGEST_MASTER_KEY`: the text of a master key file (lines, or several keys separated by spaces).
2. `NEWS_DIGEST_MASTER_KEY_FILE`: the path of a master key file (a Docker secret, for example).
3. `master.key` in the folder named by `NEWS_DIGEST_MASTER_KEY_DIR`, else next to config.toml
   (`~/.config/news-digest/master.key` by default). It is created on the first save when it does not exist and no
   key is saved yet. The Docker image sets `NEWS_DIGEST_MASTER_KEY_DIR=/keys`, its own volume, so a backup of the
   `/data` volume never holds it. `doctor` and Settings warn when it sits in the data folder. A hosted install
   (Option B, later) must refuse this auto-create and require a secret or the variable.

A save never makes a new master key while `keys.json` holds entries: that would orphan them. It refuses with an
error that says to restore the master key (or remove `keys.json` and enter the keys again).

A saved key is used only for the server it was saved for: a config whose `base_url` points elsewhere gets an error,
not the key. Encryption at rest protects copies of the data folder (backups, a leaked volume). It does not protect
against someone who controls the running app or can read the master key.

Values never appear in messages: errors name the entry, the file or the variable only.
"""

import base64
import binascii
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import secrets
import stat
import tempfile
import urllib.parse
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENV_MASTER_KEY = "NEWS_DIGEST_MASTER_KEY"
ENV_MASTER_KEY_FILE = "NEWS_DIGEST_MASTER_KEY_FILE"
ENV_MASTER_KEY_DIR = "NEWS_DIGEST_MASTER_KEY_DIR"  # where the default master.key goes (the image: /keys)
MASTER_FILE_NAME = "master.key"
STORE_NAME = "keys.json"
MASTER_PREFIX = "nd-mk1"
FORMAT_VERSION = 1
NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
KID = re.compile(r"^[0-9a-f]{8}$")
MAX_KEY_CHARS = 4096
FILE_MODE = 0o600
DIR_MODE = 0o700


class KeyStoreError(Exception):
    """A saved key or the master key cannot be used. The message never holds a key."""


@dataclass(frozen=True)
class KeyRef:
    """Where one table's saved key is: the entry `name` in `store`, the master key's default path, and the server
    the table sends the key to (the entry must have been saved for the same server)."""

    name: str
    store: Path
    master_default: Path
    server: str


@dataclass(frozen=True)
class KeyInfo:
    """An entry without its value (for pages, `doctor` and `keys list`)."""

    name: str
    server: str
    kid: str
    saved_at: str


@dataclass(frozen=True)
class MasterSource:
    """Where the master key comes from: `env`, `file` (NEWS_DIGEST_MASTER_KEY_FILE) or `default`."""

    kind: str
    path: Path | None

    def describe(self) -> str:
        if self.kind == "env":
            return f"the environment variable {ENV_MASTER_KEY}"
        if self.kind == "file":
            return f"{self.path} ({ENV_MASTER_KEY_FILE})"
        return str(self.path)


@dataclass(frozen=True)
class KeyStatus:
    """A saved entry for a page: its info without the value, and why it cannot be used now (or None)."""

    info: KeyInfo
    problem: str | None = None


@dataclass
class RotateReport:
    reencrypted: list[str] = field(default_factory=list)
    new_kid: str | None = None  # the master key made by `--new`
    dropped: list[str] = field(default_factory=list)  # old master key ids removed from the file


# --- servers ------------------------------------------------------------------------------------------------


def server_of(url: str | None) -> str:
    """Where a key goes: `scheme://host:port` (the effective port, so `https://h` equals `https://h:443`). An empty
    URL gives "" (a provider whose server is fixed by its method, such as `claude_cli`)."""
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url.strip())
        scheme = parts.scheme.lower()
        port = parts.port or {"https": 443, "http": 80}.get(scheme, "")
        host = (parts.hostname or "").lower()
    except ValueError:
        return f"unknown:{url}"
    return f"{scheme}://{host}:{port}"


def default_master_path(config_path: Path, environ: Mapping[str, str] | None = None) -> Path:
    """`master.key` in NEWS_DIGEST_MASTER_KEY_DIR when it is set, else next to config.toml."""
    env = os.environ if environ is None else environ
    folder = env.get(ENV_MASTER_KEY_DIR, "").strip()
    return (Path(folder).expanduser() if folder else config_path.parent) / MASTER_FILE_NAME


def store_path(data_dir: Path) -> Path:
    return data_dir / STORE_NAME


# --- the master key -----------------------------------------------------------------------------------------


def master_source(default: Path, environ: Mapping[str, str] | None = None) -> MasterSource:
    env = os.environ if environ is None else environ
    if env.get(ENV_MASTER_KEY, "").strip():
        return MasterSource("env", None)
    named = env.get(ENV_MASTER_KEY_FILE, "").strip()
    if named:
        return MasterSource("file", Path(named).expanduser())
    return MasterSource("default", default)


def new_master_line() -> str:
    """A new master key line (a random 256-bit key and a random id)."""
    kid = secrets.token_hex(4)
    key = base64.urlsafe_b64encode(AESGCM.generate_key(bit_length=256)).decode("ascii").rstrip("=")
    return f"{MASTER_PREFIX}:{kid}:{key}"


def parse_master(text: str, where: str) -> list[tuple[str, bytes]]:
    """The (kid, key) pairs of a master key text, the current one first. Raises KeyStoreError."""
    out: list[tuple[str, bytes]] = []
    for raw in text.split():
        if raw.startswith("#"):
            continue
        parts = raw.split(":")
        if len(parts) != 3 or parts[0] != MASTER_PREFIX or not KID.fullmatch(parts[1]):
            raise KeyStoreError(f"{where} is not a master key file (lines of {MASTER_PREFIX}:<id>:<key>)")
        try:
            key = base64.urlsafe_b64decode(parts[2] + "=" * (-len(parts[2]) % 4))
        except (binascii.Error, ValueError):
            raise KeyStoreError(f"{where}: master key {parts[1]} is not valid base64url") from None
        if len(key) != 32:
            raise KeyStoreError(f"{where}: master key {parts[1]} must be 32 bytes")
        if any(kid == parts[1] for kid, _ in out):
            raise KeyStoreError(f"{where}: master key {parts[1]} is listed twice")
        out.append((parts[1], key))
    if not out:
        raise KeyStoreError(f"{where} holds no master key")
    return out


def _strip_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.strip().startswith("#"))


def load_master(source: MasterSource, environ: Mapping[str, str] | None = None) -> list[tuple[str, bytes]] | None:
    """The master keys, or None when the file of a `file` or `default` source does not exist."""
    env = os.environ if environ is None else environ
    if source.kind == "env":
        return parse_master(env[ENV_MASTER_KEY], source.describe())
    assert source.path is not None
    try:
        text = source.path.read_text(encoding="ascii")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as e:
        raise KeyStoreError(f"cannot read the master key {source.describe()} ({type(e).__name__})") from None
    return parse_master(_strip_comments(text), source.describe())


def _write_private(path: Path, text: str, *, exclusive: bool = False) -> None:
    """Write `text` to `path` with mode 600 (a new folder gets mode 700). `exclusive`: fail when it exists.
    Both ways write a temp file (mode 600, fsync) first, so a reader never sees a half-written file. `exclusive`
    links it to `path` (fails when `path` exists, so two processes cannot both make one); otherwise it replaces
    `path` in one step."""
    path.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, FILE_MODE)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if exclusive:
            os.link(tmp, path)
            os.unlink(tmp)
        else:
            os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def master_for_write(
    default: Path, environ: Mapping[str, str] | None = None, *, saved: int = 0
) -> list[tuple[str, bytes]]:
    """The master keys for a save (call it under the store lock). The default file is created when it does not
    exist and no key is saved yet (`saved`: the entries in the store). A missing file named by
    NEWS_DIGEST_MASTER_KEY_FILE is an error (it is often a read-only secret), and so is a missing master key
    while entries exist: a new one would make them unreadable."""
    source = master_source(default, environ)
    keys = load_master(source, environ)
    if keys is not None:
        return keys
    if source.kind != "default":
        raise KeyStoreError(f"the master key file {source.describe()} does not exist")
    if saved:
        raise _missing_master(source, saved)
    assert source.path is not None
    try:
        _write_private(source.path, new_master_line() + "\n", exclusive=True)
    except FileExistsError:
        pass  # made by another save in the meantime
    except OSError as e:
        raise KeyStoreError(f"cannot create the master key {source.path} ({e.strerror})") from None
    keys = load_master(source, environ)
    if keys is None:
        raise KeyStoreError(f"the master key {source.path} disappeared")
    return keys


def _missing_master(source: MasterSource, saved: int) -> KeyStoreError:
    """The error when saved keys exist but their master key does not: a new master key would orphan them."""
    return KeyStoreError(
        f"keys.json holds {saved} saved key{'s' if saved != 1 else ''} but there is no master key at "
        f"{source.describe()}: restore that file (or set {ENV_MASTER_KEY_FILE}), or remove keys.json and enter "
        "the keys again"
    )


def write_new_master(path: Path) -> str:
    """`keys new-master PATH`: write a new master key file (it must not exist). Returns the key id."""
    line = new_master_line()
    try:
        _write_private(path, line + "\n", exclusive=True)
    except FileExistsError:
        raise KeyStoreError(f"{path} already exists; it was not changed") from None
    except OSError as e:
        raise KeyStoreError(f"cannot write {path} ({e.strerror})") from None
    return line.split(":")[1]


# --- the store ----------------------------------------------------------------------------------------------


@contextlib.contextmanager
def _locked(store: Path) -> Iterator[None]:
    """One writer at a time (the web app and a CLI command), with a lock file next to the store."""
    store.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    fd = os.open(store.with_name(store.name + ".lock"), os.O_RDWR | os.O_CREAT, FILE_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _read_store(store: Path) -> dict[str, dict]:
    try:
        raw = store.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as e:
        raise KeyStoreError(f"cannot read {store} ({type(e).__name__})") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise KeyStoreError(f"{store} is not valid JSON") from None
    if not isinstance(data, dict) or data.get("version") != FORMAT_VERSION or not isinstance(data.get("keys"), dict):
        raise KeyStoreError(f"{store} is not a key store of version {FORMAT_VERSION}")
    entries = {}
    for name, entry in data["keys"].items():
        fields = ("kid", "nonce", "data", "server", "saved_at")
        if not isinstance(entry, dict) or not all(isinstance(entry.get(k), str) for k in fields):
            raise KeyStoreError(f"{store}: the entry {name!r} is damaged")
        entries[name] = entry
    return entries


def _write_store(store: Path, entries: Mapping[str, dict]) -> None:
    text = json.dumps({"version": FORMAT_VERSION, "keys": dict(sorted(entries.items()))}, indent=2) + "\n"
    _write_private(store, text)


def _aad(name: str, server: str) -> bytes:
    return json.dumps({"v": FORMAT_VERSION, "name": name, "server": server}, sort_keys=True).encode("utf-8")


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _encrypt(master: tuple[str, bytes], name: str, server: str, value: str) -> dict:
    kid, key = master
    nonce = secrets.token_bytes(12)
    data = AESGCM(key).encrypt(nonce, value.encode("ascii"), _aad(name, server))
    saved_at = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()
    return {"kid": kid, "nonce": _b64(nonce), "data": _b64(data), "server": server, "saved_at": saved_at}


def _decrypt(entry: Mapping[str, str], name: str, masters: list[tuple[str, bytes]], where: str) -> str:
    key = dict(masters).get(entry["kid"])
    if key is None:
        raise KeyStoreError(
            f"the saved key {name!r} was encrypted with master key {entry['kid']}, which {where} does not hold; "
            "enter the key again"
        )
    try:
        nonce, data = base64.b64decode(entry["nonce"]), base64.b64decode(entry["data"])
        plain = AESGCM(key).decrypt(nonce, data, _aad(name, entry["server"]))
        return plain.decode("ascii")
    except (InvalidTag, binascii.Error, ValueError, UnicodeError):
        raise KeyStoreError(
            f"the saved key {name!r} does not decrypt with master key {entry['kid']} of {where} (a changed master "
            "key or a damaged entry); enter the key again"
        ) from None


def check_value(value: str) -> str:
    """A key as typed: one line of printable ASCII without spaces (so it cannot break a header)."""
    value = value.strip()
    if not value:
        raise KeyStoreError("the key is empty")
    if len(value) > MAX_KEY_CHARS:
        raise KeyStoreError(f"the key is longer than {MAX_KEY_CHARS} characters")
    if not all("!" <= c <= "~" for c in value):
        raise KeyStoreError("a key holds only printable ASCII, on one line, without spaces")
    return value


def save_key(
    store: Path,
    master_default: Path,
    name: str,
    server: str,
    value: str,
    environ: Mapping[str, str] | None = None,
) -> KeyInfo:
    """Encrypt `value` for `server` and save it as `name` (replacing an entry of that name)."""
    if not NAME.fullmatch(name):
        raise KeyStoreError(f"{name!r} is not a valid key name")
    value = check_value(value)
    with _locked(store):  # the masters are read under the lock, so a rotation cannot change them meanwhile
        entries = _read_store(store)
        masters = master_for_write(master_default, environ, saved=len(entries))
        entries[name] = _encrypt(masters[0], name, server, value)
        _write_store(store, entries)
    e = entries[name]
    return KeyInfo(name, e["server"], e["kid"], e["saved_at"])


def remove_key(store: Path, name: str) -> bool:
    with _locked(store):
        entries = _read_store(store)
        if name not in entries:
            return False
        del entries[name]
        _write_store(store, entries)
    return True


def list_keys(store: Path) -> list[KeyInfo]:
    return [KeyInfo(n, e["server"], e["kid"], e["saved_at"]) for n, e in sorted(_read_store(store).items())]


def key_info(store: Path, name: str) -> KeyInfo | None:
    """The entry without its value, or None. A damaged store reads as no entry (the page still shows)."""
    try:
        entries = _read_store(store)
    except KeyStoreError:
        return None
    e = entries.get(name)
    return KeyInfo(name, e["server"], e["kid"], e["saved_at"]) if e else None


def key_status(
    store: Path, master_default: Path, name: str, environ: Mapping[str, str] | None = None
) -> KeyStatus | None:
    """The entry for a page, or None when there is none. It is decrypted (the value is dropped) to tell whether the
    current master key reads it."""
    try:
        entry = _read_store(store).get(name)
    except KeyStoreError as e:
        return KeyStatus(KeyInfo(name, "", "", ""), str(e))
    if entry is None:
        return None
    info = KeyInfo(name, entry["server"], entry["kid"], entry["saved_at"])
    source = master_source(master_default, environ)
    try:
        masters = load_master(source, environ)
        if masters is None:
            return KeyStatus(info, f"no master key at {source.describe()}, so it cannot be read")
        _decrypt(entry, name, masters, source.describe())
    except KeyStoreError as e:
        return KeyStatus(info, str(e))
    return KeyStatus(info)


def master_note(master_default: Path, data_dir: Path, environ: Mapping[str, str] | None = None) -> str | None:
    """A warning about where the master key is (for doctor and Settings), or None. Only a file source is checked:
    a master key in the data folder is copied with every backup of it, and a file group or others can read."""
    source = master_source(master_default, environ)
    if source.path is None or not source.path.exists():
        return None
    try:
        mode = stat.S_IMODE(source.path.stat().st_mode)
        where, data = source.path.resolve(), data_dir.resolve()
    except OSError:
        return None
    if mode & 0o077:
        return f"Group or others can read the master key {source.path}. Run: chmod 600 {source.path}"
    if where.parent == data or data in where.parents:
        return (
            f"The master key {source.path} is in the data folder, so a copy of the data folder holds the saved keys "
            'and the key that opens them. Move it out (docs/docker.md, "Master key").'
        )
    return None


def read_key(ref: KeyRef, environ: Mapping[str, str] | None = None) -> str:
    """The saved key of `ref`. Raises KeyStoreError when it is missing, was saved for another server, or does not
    decrypt."""
    entries = _read_store(ref.store)
    entry = entries.get(ref.name)
    if entry is None:
        raise KeyStoreError(f"no saved key {ref.name!r} in {ref.store}; enter the key in Settings > AI providers")
    if entry["server"] != ref.server:
        raise KeyStoreError(
            f"the saved key {ref.name!r} is for {entry['server'] or 'another provider'}, not "
            f"{ref.server or 'this provider'}; enter the key again for the new server"
        )
    source = master_source(ref.master_default, environ)
    masters = load_master(source, environ)
    if masters is None:
        raise KeyStoreError(f"no master key at {source.describe()}, so the saved key {ref.name!r} cannot be read")
    return check_value(_decrypt(entry, ref.name, masters, source.describe()))


def rotate(
    store: Path, master_default: Path, environ: Mapping[str, str] | None = None, *, new: bool = False
) -> RotateReport:
    """Re-encrypt every entry with the current (first) master key.

    `new`: first add a new master key at the top of the master key file, and after the re-encryption remove the
    old keys from it. Only for a file source (default or NEWS_DIGEST_MASTER_KEY_FILE); with the environment
    variable, put the new key first in the variable, restart, and run `rotate` without `new`.

    The whole rotation holds the store lock, so a save cannot write an entry with an old master key meanwhile.
    Each step replaces one file in one step and the old master keys stay until the last step, so a crash at any
    point leaves every entry readable; running `rotate` again finishes it."""
    report = RotateReport()
    source = master_source(master_default, environ)
    if new and source.kind == "env":
        raise KeyStoreError(
            f"the master key comes from {ENV_MASTER_KEY}: put a new key first in it (make one with "
            "`news-digest keys new-master PATH`), then run `news-digest keys rotate` without --new"
        )
    with _locked(store):
        entries = _read_store(store)
        if new:
            assert source.path is not None
            old = load_master(source, environ)
            if old is None and entries:  # a new master key alone would orphan the saved keys
                raise _missing_master(source, len(entries))
            old = old or []
            line = new_master_line()
            report.new_kid = line.split(":")[1]
            lines = [line] + [f"{MASTER_PREFIX}:{kid}:{_b64url(key)}" for kid, key in old]
            _write_master(source, "\n".join(lines) + "\n")
        masters = load_master(source, environ)
        if masters is None:
            raise KeyStoreError(f"no master key at {source.describe()}")
        for name, entry in entries.items():
            value = _decrypt(entry, name, masters, source.describe())
            entries[name] = _encrypt(masters[0], name, entry["server"], value)
            report.reencrypted.append(name)
        if entries:
            try:
                _write_store(store, entries)
            except OSError as e:
                raise KeyStoreError(f"cannot write {store} ({e.strerror})") from None
        if new and len(masters) > 1:
            report.dropped = [kid for kid, _ in masters[1:]]
            kid, key = masters[0]
            _write_master(source, f"{MASTER_PREFIX}:{kid}:{_b64url(key)}\n")
    return report


def _write_master(source: MasterSource, text: str) -> None:
    assert source.path is not None
    try:
        _write_private(source.path, text)
    except OSError as e:
        raise KeyStoreError(f"cannot write the master key {source.describe()} ({e.strerror})") from None


def _b64url(key: bytes) -> str:
    return base64.urlsafe_b64encode(key).decode("ascii").rstrip("=")
