"""Edit config.toml from the app: change some keys, keep the rest of the file, write it safely.

Used by the Settings provider form (spec section 3, "Edited in Settings"). This module knows nothing about
forms: it gets dotted key paths and Python values.

- `tomlkit` keeps comments, key order and formatting. Only the changed keys are touched; a new key goes at the
  end of its table.
- `save_config` copies the current file to `<name>.bak-<UTC time>` (mode 600, last `BACKUP_KEEP` kept), then
  writes a temp file in the same folder, `fsync`s it and renames it over the file (mode 600). When the path is a
  symbolic link, its target is written, so the link stays.
- Nothing here checks the values: the caller runs `config.parse_config` on the result before it saves.
"""

import datetime as dt
import hashlib
import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import tomlkit
from tomlkit.exceptions import TOMLKitError
from tomlkit.toml_document import TOMLDocument

BACKUP_KEEP = 5
BACKUP_STAMP = "%Y%m%dT%H%M%S%fZ"
BACKUP_NAME = re.compile(r"\.bak-\d{8}T\d{12}Z$")
FILE_MODE = 0o600

MISSING: Any = object()


class EditError(Exception):
    """The file cannot be read, parsed or changed as asked (the message never holds a value from the file)."""


def file_sha(raw: bytes) -> str:
    """The hash the form carries, so a save over a file that changed on disk is refused."""
    return hashlib.sha256(raw).hexdigest()


def real_path(path: Path) -> Path:
    """The file to write: the target when `path` is a symbolic link."""
    return Path(os.path.realpath(path))


def read_document(path: Path) -> tuple[bytes, TOMLDocument]:
    """The file's bytes and its tomlkit document. Raises EditError."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise EditError(f"{path}: config file not found") from None
    except OSError as e:
        raise EditError(f"{path}: cannot read config file ({e.strerror})") from None
    try:
        return raw, tomlkit.parse(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise EditError(f"{path}: config file is not valid UTF-8") from None
    except TOMLKitError as e:
        raise EditError(f"{path}: invalid TOML ({e})") from None


def get_value(doc: TOMLDocument, key: tuple[str, ...]) -> Any:
    """The plain Python value at `key`, or MISSING (also when a parent is not a table)."""
    node: Any = doc
    for part in key:
        if not isinstance(node, dict) or part not in node:
            return MISSING
        node = node[part]
    return node.unwrap() if hasattr(node, "unwrap") else node


def set_value(doc: TOMLDocument, key: tuple[str, ...], value: Any) -> None:
    """Set `key`, creating missing tables. Raises EditError when a parent is not a table."""
    node: Any = doc
    for depth, part in enumerate(key[:-1]):
        if part not in node:
            # a table that only holds tables ([text.tasks]) is written as a header-less "super table"
            node[part] = tomlkit.table(is_super_table=depth + 2 < len(key))
        node = node[part]
        if not isinstance(node, dict):
            raise EditError(f"{'.'.join(key[: depth + 1])}: is not a table in the file; edit it by hand")
    try:
        node[key[-1]] = value
    except (TOMLKitError, TypeError, ValueError) as e:
        raise EditError(f"{'.'.join(key)}: cannot be changed in this file ({type(e).__name__}); edit it by hand") from e


def remove_value(doc: TOMLDocument, key: tuple[str, ...], prune_from: int = 2) -> None:
    """Remove `key` when it is there. Tables at depth `prune_from` or deeper that are left empty are removed too
    (a task override or a prices table with no keys), so the defaults apply again."""
    parents: list[Any] = [doc]
    for part in key[:-1]:
        node = parents[-1].get(part) if isinstance(parents[-1], dict) else None
        if not isinstance(node, dict):
            return
        parents.append(node)
    if key[-1] not in parents[-1]:
        return
    del parents[-1][key[-1]]
    for depth in range(len(key) - 1, 0, -1):
        if depth < prune_from or len(parents[depth]) > 0:
            break
        del parents[depth - 1][key[depth - 1]]


def toml_value(value: Any) -> Any:
    """A Python value as tomlkit writes it (lists stay on one line)."""
    if isinstance(value, list):
        array = tomlkit.array()
        array.extend(value)
        return array
    return value


def dumps(doc: TOMLDocument) -> str:
    return tomlkit.dumps(doc)


def save_config(path: Path, text: str, *, now: Callable[[], dt.datetime] | None = None) -> Path | None:
    """Back up the current file, then replace it with `text` at once. Returns the backup path (None when there
    was no file). The new file and the backup have mode 600."""
    target = real_path(path)
    if target.exists() and not target.is_file():
        raise EditError(f"{path}: is not a regular file")
    stamp = (now or (lambda: dt.datetime.now(dt.UTC)))().astimezone(dt.UTC).strftime(BACKUP_STAMP)
    backup = None
    if target.exists():
        backup = target.with_name(f"{target.name}.bak-{stamp}")
        _write_new(backup, target.read_bytes())
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(text.encode("utf-8"))
            f.flush()
            os.fchmod(f.fileno(), FILE_MODE)
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    _fsync_dir(target.parent)
    prune_backups(target)
    return backup


def backups(target: Path) -> list[Path]:
    """The backups of `target`, oldest first (the names sort by time)."""
    return sorted(p for p in target.parent.glob(f"{target.name}.bak-*") if BACKUP_NAME.search(p.name))


def prune_backups(target: Path, keep: int = BACKUP_KEEP) -> list[Path]:
    """Delete all but the newest `keep` backups. Returns the deleted ones."""
    found = backups(target)
    gone = found[: max(0, len(found) - keep)]
    for p in gone:
        p.unlink(missing_ok=True)
    return gone


def _write_new(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def _fsync_dir(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
