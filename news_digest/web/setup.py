"""The first-run setup page (A2): what "set up" means, and the hints the page shows.

"Set up" is read from the files and the config only, never from a network call (architecture section 7):

- the profile: `profile.md` in the data folder holds some text;
- the sources: `sources.json` exists in the data folder;
- the text provider (`[text]`): `claude_cli` and `codex_cli` need their command on the PATH (never in the Docker
  image); an API method needs its key source to be there: the key variable is set, or the saved key
  (`api_key_name`) is in the key store for the same server and the current master key reads it (decrypted, the
  value is dropped), or the key file is a non-empty regular file. An API method with no key source at all counts
  as set up (a local server that needs no key), as in `doctor`. The provider is not called: "Test and list
  models" on the page does that.

The home page sends the browser to `/setup` only while there is no digest yet and one of the two is missing, so a
working install never sees it unless it opens `/setup` itself.

The key goes through the write-only API key field of Settings > Providers (`providers.plan_keys`, saved encrypted
by `keystore.py`); a key file path or a key variable name is the advanced path.
"""

import os
import shutil
import stat
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from news_digest import keystore
from news_digest.config import ENV_IN_CONTAINER, Config
from news_digest.web import providers as pv

# The example sets of `news-digest init` (init.EXAMPLE_SETS), as the page offers them.
EXAMPLES = (
    ("generic", "Generic example", "A general profile and a short list of world, tech and science feeds."),
    ("tunisia", "Tunisia example", "A profile for someone in Tunisia, with Tunisian and regional feeds."),
)
CLI_COMMANDS = {"claude_cli": "claude", "codex_cli": "codex"}
PROVIDER_FIELDS = ("preset", "preset_url", "api_key_file", "api_key_env")
KEY_FIELD = pv.SECRET_PREFIX + "text"  # the write-only key field, named as in Settings


@dataclass(frozen=True)
class SetupState:
    """What is missing. `profile` and `provider` are None when that part is set up, else a short reason."""

    profile: str | None
    sources: str | None
    provider: str | None

    @property
    def done(self) -> bool:
        return self.profile is None and self.sources is None and self.provider is None


def in_container(environ: Mapping[str, str] | None = None) -> bool:
    return (os.environ if environ is None else environ).get(ENV_IN_CONTAINER) == "1"


def setup_state(
    cfg: Config,
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    *,
    decrypt: bool = True,
) -> SetupState:
    """`decrypt`: open a saved key with the master key to tell whether it can be used (the setup page). Home passes
    False: it only checks that an entry exists for the same server, so no page load before the first digest reads
    the master key."""
    which = which or shutil.which
    sources = None if (cfg.data_dir / "sources.json").exists() else "No sources.json in the data folder yet"
    provider = _provider_problem(cfg, environ, which, decrypt) or _model_problem(cfg)
    return SetupState(_profile_problem(cfg.data_dir / "profile.md"), sources, provider)


def _profile_problem(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "No profile.md in the data folder yet"
    except (OSError, UnicodeDecodeError):
        return "profile.md cannot be read"
    return None if text.strip() else "profile.md is empty"


def _provider_problem(
    cfg: Config, environ: Mapping[str, str] | None, which: Callable[[str], str | None], decrypt: bool
) -> str | None:
    environ = os.environ if environ is None else environ
    tc = cfg.text
    if tc.method in CLI_COMMANDS:
        command = CLI_COMMANDS[tc.method]
        if in_container(environ):
            return f"[text] uses {tc.method}, and the Docker image has no {command} command"
        return None if which(command) else f"[text] uses {tc.method}, but the {command} command is not installed"
    if tc.api_key_env and environ.get(tc.api_key_env, "").strip():
        return None
    if tc.api_key_saved is not None:
        ref = tc.api_key_saved
        if decrypt:
            status = keystore.key_status(ref.store, ref.master_default, ref.name, environ)
            info, problem = (status.info, status.problem) if status else (None, None)
        else:
            info, problem = keystore.key_info(ref.store, ref.name), None
        if info is None:
            return "No API key saved yet"
        if info.server != ref.server:
            return "The saved API key is for another server; enter it again"
        if problem:
            return f"The saved API key cannot be used: {problem}"
        return None
    if tc.api_key_file is None:
        if tc.api_key_env:
            return f"The key variable {tc.api_key_env} of [text] is not set"
        return None  # a local server without a key
    try:
        info = tc.api_key_file.stat()
    except FileNotFoundError:
        return f"No key file at {tc.api_key_file} yet"
    except OSError as e:
        return f"The key file {tc.api_key_file} cannot be checked ({e.strerror})"
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        return f"The key file {tc.api_key_file} is empty or not a regular file"
    return None


def _model_problem(cfg: Config) -> str | None:
    """An API method needs a model picked for it: `[text] model` written in the file. A provider change on this
    page removes `model` and `models` (`provider_values`), so the setup is not done until step 3 saves a model from
    the new provider's list (the default model is a Claude alias, which other providers do not have)."""
    if cfg.text.method in CLI_COMMANDS:
        return None
    try:
        data = tomllib.loads(cfg.path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return None  # the config check reports it
    text = data.get("text")
    if isinstance(text, dict) and "model" in text:
        return None
    return "Pick a model from the provider's list (step 3)"


def current_preset(values: Mapping[str, str]) -> str:
    """The id of the `[text]` preset that matches the file's method and server, or "" (for the select)."""
    method = values.get("text.method", "").strip()
    server = keystore.server_of(values.get("text.base_url", "").strip())
    for preset in pv.TEXT_PRESETS:
        url = preset.values.get("base_url", "")
        if url and preset.values["method"] == method and keystore.server_of(url) == server:
            return preset.id
    return ""


def provider_values(
    file_values: Mapping[str, str], typed: Mapping[str, str], key: str
) -> tuple[dict[str, str], dict[str, list[str]], list[str]]:
    """The provider values to save from the setup form, the write-only key part of the form for
    `providers.plan_keys`, and errors.

    The preset fills `[text]` (`providers.apply_preset`: the key source stays only when the method and the server
    stay the same). Then the typed API key wins; else a typed key file or key variable (and a saved key of
    `[text]` is removed, since a table uses one of the two); else the key source must already be there, unless the
    preset needs no key (a local server)."""
    preset = pv.find_preset("text", typed.get("preset", ""))
    if preset is None:
        return {}, {}, ["Choose a provider"]
    result = pv.apply_preset(file_values, "text", preset.id, typed.get("preset_url", ""))
    if result.errors:
        return {}, {}, result.errors
    values = result.values
    old_server = (file_values.get("text.method", "").strip(), keystore.server_of(file_values.get("text.base_url", "")))
    new_server = (values.get("text.method", "").strip(), keystore.server_of(values.get("text.base_url", "")))
    if old_server != new_server:  # another provider: its model is picked in step 3, from its own list
        values["text.model"] = ""
        values["text.models"] = ""
    key_form: dict[str, list[str]] = {}
    key_file, key_env = typed.get("api_key_file", ""), typed.get("api_key_env", "")
    if key.strip():
        key_form[KEY_FIELD] = [key]
    elif key_file or key_env:
        values["text.api_key_file"] = key_file
        values["text.api_key_env"] = key_env
        if values.get("text.api_key_name", "").strip():
            key_form[pv.REMOVE_PREFIX + "text"] = ["on"]
    elif preset.key_file and not _has_key_source(values):
        return {}, {}, [f"Paste the API key of {preset.label}, or give a key file or key variable"]
    return values, key_form, []


def _has_key_source(values: Mapping[str, str]) -> bool:
    """A kept saved key or key variable, or a key file that exists (the preset's suggestion may not)."""
    if values.get("text.api_key_name", "").strip() or values.get("text.api_key_env", "").strip():
        return True
    raw = values.get("text.api_key_file", "").strip()
    try:
        return bool(raw) and Path(raw).expanduser().is_file()
    except RuntimeError:
        return False


def own_task_models(cfg: Config) -> list[tuple[str, str]]:
    """Task overrides that keep a model of their own on the `[text]` provider (like the example's
    `radio_script = "opus"`): after a provider change that model may not exist there."""
    out = []
    for task, tc in cfg.text_tasks.items():
        same_provider = (tc.method, tc.base_url) == (cfg.text.method, cfg.text.base_url)
        if same_provider and tc.model != cfg.text.model:
            out.append((task, tc.model))
    return out
