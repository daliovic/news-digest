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
max_output_tokens = 8000
api_key_file = "~/.config/anthropic/api-key"
```

`codex_cli` (Codex CLI with a ChatGPT login) is planned and does not work yet.

Settings > Providers has **presets** that fill the method, server URL, structured output and key file for
OpenRouter, Google Gemini, Anthropic, 9router and a local OpenAI-compatible server. Choose one and click **Fill
fields**; nothing is saved until you click **Save providers**. A preset never picks the model: use **Fetch models**
after saving.

To spread tasks over several providers with automatic fallback, you can run [9router](9router.md) yourself
and point News Digest at it. Read [9router.md](9router.md) first: it must have a key, and it needs
`structured = "none"`.

Model ids change often, so do not guess them. In Settings > Providers, **Fetch models** (next to each model field)
asks the provider for its list of models (free: no model call) and offers the ids as choices. A saved model that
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

Keys never go in the config: the app refuses to start if it finds one there. Put each key in its own file with
mode 600 and point to it with `api_key_file`. The convention is `~/.config/<service>/api-key`:

```sh
mkdir -p ~/.config/openrouter
install -m 600 /dev/null ~/.config/openrouter/api-key
$EDITOR ~/.config/openrouter/api-key    # paste the key, save
```

The app warns when a key file can be read by group or others. `api_key_env` can name an environment variable
instead (useful for tests; the systemd service does not see your shell variables). `doctor` checks that each key
file exists, but never shows the key.
