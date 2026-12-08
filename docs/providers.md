# Providers and keys

How to set the text model and where to keep the API keys. The short version is in the
[README](../README.md#providers).

## Text model

Set `[text] method` in the config. Each block below is a complete `[text]` table.

**`claude_cli`**: uses Claude Code (`claude -p`) with your Claude subscription. Install Claude Code and log in
once; the app never stores your Claude login. `max_budget_usd` is the most one call may spend.

```toml
[text]
method = "claude_cli"
model = "sonnet"
models = ["haiku", "sonnet", "opus"]   # the choices on the run page
max_budget_usd = 1.0
```

**`openai_compat`**: any OpenAI-compatible API, for example OpenRouter or a local server. `base_url` includes `/v1`.

```toml
[text]
method = "openai_compat"
base_url = "https://openrouter.ai/api/v1"
model = "google/gemini-3.8-flash"
api_key_file = "~/.config/openrouter/api-key"
```

**`anthropic_compat`**: the Anthropic Messages API, or a server that speaks it. `base_url` has no `/v1`.

```toml
[text]
method = "anthropic_compat"
base_url = "https://api.anthropic.com"
model = "claude-sonnet-5-5"
api_key_file = "~/.config/anthropic/api-key"
```

Without a `max_output_tokens` line, `anthropic_compat` gets 32000 (other methods 8000): Claude's hidden thinking
counts as output, and a radio script needs about that much. A value you write always wins.

`codex_cli` (Codex CLI with a ChatGPT login) is planned and does not work yet.

In Settings > AI providers each job (Writing, Voice and Finding sources) has its own card and Save, and starts with
a **Provider** choice: Claude Code, Codex CLI, OpenRouter, Google Gemini, Anthropic API, 9router, or another
OpenAI- or Anthropic-compatible server. It sets the method and the server URL (and, for 9router and other
servers, structured answers off), and shows only the fields that provider needs. The rest (Run page choices,
timeout, token limits, structured answers, key file and key variable) is under **Advanced**. Without JavaScript,
press **Apply** next to the choice to see the fields of the new provider; nothing is saved until **Save**.
**Test these settings** (inside the form) checks what is in the form before you save, with a key you just pasted:
the key is used once and not saved. It is free: no model call.

Changing the provider clears the model, because model ids differ between providers: the save asks for a model
of the new provider. Type its id (from the provider's page), save, then use **Refresh list** to pick from the
list.

To spread tasks over several providers with automatic fallback, you can run [9router](9router.md) yourself
and point News Digest at it. Read [9router.md](9router.md) first: it must have a key, and it needs
`structured = "none"`.

Model ids change often, so do not guess them. In Settings > AI providers, **Refresh list** (next to each model field)
asks the provider for its list of models (free: no model call) and puts the ids in the model's list, with an
**Other model id** field for an id that is not in the list. The Writing list also fills the "Different model per
step" lists of the steps that use the Writing provider. A saved model that
the list does not name gets a warning, and `news-digest doctor` checks every configured model the same way. For
`claude_cli` the choices are the Claude Code aliases (`fable`, `opus`, `sonnet`, `haiku`), which the CLI resolves
itself; after a run, the button also shows which full model id an alias meant.

One task can use another model, for example a stronger one for the radio script:

```toml
[text.tasks.radio_script]
model = "opus"
max_output_tokens = 16000
```

## Where keys live

Keys never go in the config: the app refuses to start if it finds one there. There are three ways to give a key,
and the app uses the first one that is set: `api_key_env`, then a saved key, then `api_key_file`.

**Saved in the browser (the simplest).** Paste the key in the write-only API key field of a provider block in
Settings > AI providers, or on the setup page. The app saves it encrypted (AES-256-GCM) in `keys.json` in the data
folder, names it in the config with `api_key_name`, and never shows it again. A saved key is used only for the
server it was saved for: a block whose server changes loses it. The master key that opens the saved keys is
`master.key` next to `config.toml` (made on the first save), or comes from `NEWS_DIGEST_MASTER_KEY` or
`NEWS_DIGEST_MASTER_KEY_FILE`. `news-digest keys list` shows the saved keys (never their values), and
`news-digest keys rotate --new` changes the master key. The limit: it protects a copy of the data folder (a backup, a
moved disk), not someone who can read your files or control the running app, because the app must decrypt the
keys to use them. Docker: see [docker.md, Master key](docker.md#master-key). Details: [SECURITY.md](../SECURITY.md).

**Key files.** Put each key in its own file with mode 600 and point to it with `api_key_file`. The convention is
`~/.config/<service>/api-key`:

```sh
mkdir -p ~/.config/openrouter
install -m 600 /dev/null ~/.config/openrouter/api-key
$EDITOR ~/.config/openrouter/api-key    # paste the key, save
```

The app warns when a key file can be read by group or others.

**Environment variables.** `api_key_env` can name an environment variable instead (useful for tests; the systemd
service does not see your shell variables).

`doctor` checks that each key file exists and that each saved key can be opened, but never shows a key.
