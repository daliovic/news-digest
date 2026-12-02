# Research: text generation methods

Checked on 2026-11-28. Claude Code version on this machine: 2.1.331. Codex CLI is not installed here, so Codex facts come from the docs only.

## Summary

- All four methods can return JSON that follows a schema: Claude Code (`--json-schema`), Codex (`--output-schema`), OpenAI-compatible APIs (`response_format` / `text.format`) and Anthropic-compatible APIs (`output_config.format`). This makes one shared interface realistic.
- Recommended split (Option A): the app does all the data work in code (fetch, dedupe, mute, feedback, history, article reading, Reddit). The model gets one prepared input and returns JSON. It runs with no tools, in every method.
- Each run makes two model calls: `shortlist` (pick the "For you" ids) and `digest` (write digest.json after the app has read those articles). The radio script is a third task, `radio_script`, on the same interface.
- The model never writes URLs. Every link is a ref (`12` for a feed item, `r3` for a Reddit post, `a2` for an article). The app maps refs to URLs. This blocks invented links and most link-based injection.
- The app always checks the output (JSON schema, then app rules such as "refs exist"). On failure it retries once and sends the error list back to the model. Then the run fails with a clear message.
- The weakest point today: the agent can `Read` any file and can also call `WebFetch`. Text from a fetched page could make it read a secret and send it out in a URL. With Option A, no method has tools, so this path is gone.
- Auth: the app never handles Claude or ChatGPT logins. A friend signs in to their own `claude` or `codex` CLI, or puts their own API key in an env var. This matches Anthropic's policy for subscription logins.
- MVP: `claude_cli`, `openai_compat` (Chat Completions) and `anthropic_compat`. `codex_cli` comes next, once someone with Codex can test it. Each adapter is small (roughly 60 to 120 lines) because the work is in the shared pipeline.

## Findings

### 1. Headless Claude Code

- `claude -p "<prompt>"` runs one task and exits. The exit code is 0 on success. A failure inside the run (for example no login) is printed as the result on stdout. [cli-ref], [headless]
- Output: `--output-format text | json | stream-json`. `json` includes `total_cost_usd` and per-model cost (client-side estimate). `stream-json` (needs `--verbose`) prints one JSON event per line, which works well for a live log. [headless]
- Structured output: `--json-schema '<schema>'` with `--output-format json`. The result is in `structured_output`. If the run ends without valid output, the field is missing, so check that it exists. [headless]
- Limits: `--max-turns N`, `--max-budget-usd X` (print mode, stops at the estimated spend), and our own process timeout. There is no built-in wall-clock timeout flag.
- Tools: `--tools ""` removes all built-in tools. `--allowedTools` only auto-approves; it does not restrict. `--disallowedTools "mcp__*"` removes MCP tools. `--strict-mcp-config` with no `--mcp-config` loads no MCP servers. `--permission-mode dontAsk` denies everything not allowed. [cli-ref]
- Prompt control: `--system-prompt-file` replaces the default system prompt. `--no-session-persistence` keeps runs out of the history. Piped stdin can be up to 10 MB. [cli-ref], [headless]
- Skills: today the app sends `/news-digest 24h --no-open`, so the skill must be installed in `~/.claude/skills`. Under Option A no skill is needed: the prompt file ships with the app.
- `--bare` skips hooks, skills, plugins, MCP and CLAUDE.md. It is the recommended mode for scripts. But bare mode reads only `ANTHROPIC_API_KEY` or `apiKeyHelper`, never the subscription login or `CLAUDE_CODE_OAUTH_TOKEN`. [headless], [auth]
- Without `--bare`, a `-p` run loads the user's CLAUDE.md and hooks, and the project `.claude/` and `.mcp.json` of its working dir, with no trust prompt. So run it in an empty temp folder. [headless]
- Cancel: SIGINT ends the turn cleanly. SIGTERM exits with code 143 and kills child commands. [headless]
- Auth for a friend: (a) `claude auth login` with their Pro/Max plan, (b) `ANTHROPIC_API_KEY` from the Console, or (c) `claude setup-token`, a one-year token in `CLAUDE_CODE_OAUTH_TOKEN`. That token cannot fetch claude.ai connectors (so no Reddit MCP Buddy). `claude auth status` returns JSON and exit code 1 when logged out, which is good for a free "Test" button. [cli-ref], [auth]
- Policy: third-party apps must not offer Claude.ai login or route requests through someone else's plan. A user running the unmodified `claude` binary with their own subscription is fine. So each friend uses their own login on their own machine, and the app never stores Claude tokens. [legal]

How `app/server.py` drives it today: `start_run()` starts `claude -p "/news-digest <window> --no-open" --model <haiku|sonnet|opus> --permission-mode dontAsk --allowedTools <allowed_tools()>` with `cwd=~/news-digests`, and writes stdout to `.runs/<time>.log`. `allowed_tools()` allows `Read`, `Edit(<root>/**)`, `Skill`, `ToolSearch`, `WebSearch`, `WebFetch`, the Reddit and Exa MCP tools, and the five scripts.

Weak points:
1. `Read` has no path limit and `WebFetch`/`WebSearch` are allowed. Text from a fetched page could lead the agent to read `~/.config/gemini/api-key` and put it in a fetch URL. This is a real exfiltration path.
2. `Edit(<root>/**)` lets the agent rewrite `settings.json`, `feedback.json`, old runs and `index.html`, not just its own run folder.
3. No timeout, no `--max-turns`, no `--max-budget-usd`, and no cancel button. A stuck run blocks "Run now" until the process exits.
4. Text output only: the log shows the final reply, with no progress, cost or tokens.
5. The app learns the run folder only after the run (fetch.py picks it inside the agent run). Run state is held in memory and is lost on restart.
6. The output is not checked beyond render.py's `WARN unknown refs`, and fixing it is left to the agent.
7. It works only with Claude, a fixed model list, an installed skill, and the user's full config (CLAUDE.md, hooks, MCP servers) loaded into every run.

### 2. Codex CLI

- `codex exec "<prompt>"` runs without the TUI. Progress goes to stderr and the final message to stdout. If stdin is piped and a prompt is given, stdin is extra context. `--ephemeral` saves no session files. [codex-exec]
- Sandbox: `--sandbox read-only` (the exec default), `workspace-write`, `danger-full-access`. Network inside `workspace-write` is a separate setting (`sandbox_workspace_write.network_access`). `--full-auto` is gone. [codex-exec], [codex-ref]
- Approvals: `-a never | on-request`. In exec there is no person to approve, so use `read-only` and `never`.
- Web search: the `web_search` setting defaults to `"cached"`. `--search` sets `"live"`. For Option A it must be turned off with `-c web_search=...` (the exact "off" value needs checking in phase 2). [codex-ref]
- JSON: `--json` prints JSONL events (`thread.started`, `turn.completed` with token usage, `item.*` for commands, web searches and messages). `--output-schema schema.json -o out.json` writes the final JSON to a file. [codex-exec]
- Other flags: `-C <dir>`, `--skip-git-repo-check` (Codex wants a git repo by default), `--ignore-user-config`, `-m <model>`, `--oss` with `--local-provider ollama|lmstudio`.
- Cost: I found no spend cap flag in the reference. Use our timeout and the model choice. Token usage is in `turn.completed`.
- Auth: `codex login` (ChatGPT plan, browser flow), `codex login --with-api-key` (stdin), or `CODEX_API_KEY` for one exec run. `codex login status` shows the active method (useful for "Test"). `~/.codex/auth.json` holds tokens and must stay out of any shared folder. [codex-auth], [codex-exec]
- Skills: Codex reads the same `SKILL.md` format (open agent skills standard) from `.agents/skills` and user locations. It also reads `AGENTS.md` (global `~/.codex/AGENTS.md` plus project files, 32 KiB cap). Under Option A neither is needed, because the prompt is passed directly. [codex-skills], [agents-md]
- Project config and project MCP servers load only for trusted projects. A fresh temp folder is untrusted, which is what we want. [codex-exec]

### 3. API providers

OpenAI-compatible (base URL + model + key):
- Chat Completions: `POST {base}/chat/completions`, structured output with `response_format: {type: "json_schema", json_schema: {name, strict: true, schema}}`. Older JSON mode: `{type: "json_object"}` (valid JSON, no schema). [openai-so], [openai-chat]
- Responses: `POST {base}/responses`, same schema under `text.format`. [openai-so]
- Strict mode needs `additionalProperties: false` and every property listed in `required` (optional fields become nullable).
- OpenRouter: both APIs, `json_schema` only on models and providers that support it (per endpoint), with a provider option to route only to endpoints that do. [openrouter-so]
- Ollama: `/v1/chat/completions` and `/v1/responses` locally (key ignored) and on ollama.com. Has its own structured output support. [ollama-openai]
- LM Studio: `/v1/chat/completions` with `response_format` json_schema. [lmstudio-so]
- Chat Completions is the shared base. Responses is not offered everywhere and is not needed here.

Anthropic-compatible (base URL + model + key):
- `POST {base}/v1/messages` with `x-api-key` and `anthropic-version`. Structured output: `output_config: {format: {type: "json_schema", schema}}` (GA; the old `output_format` beta is deprecated). [anthropic-so]
- Schema limits: `additionalProperties: false` on objects; no `minLength`/`maxLength`, `minimum`/`maximum`, `oneOf`, `not`, recursive schemas; `minItems` only 0 or 1. [anthropic-so]
- Other servers that offer it: LM Studio and Ollama both list Anthropic compatibility. [lmstudio-so], [ollama-llms]. Support for `output_config` on those is not confirmed: fall back to prompt + validate.

Rule for our schemas: use only the common subset (types, enum, required, `additionalProperties: false`, nullable via `anyOf` with null). Check lengths and counts in app code, not in the schema.

### 4. One "generate" interface: who does the work?

Option A: the app does the data work, the model only judges and writes.
1. App: fetch feeds (fetch.py), drop muted sources, dedupe, read feedback and history (today's feedback.py and history.py as functions), fetch Reddit top posts.
2. Model call `shortlist`: input = profile, feedback summary, history lines, brief lines (with refs). Output = `{for_you: [ref...], reasons}` (3 to 8 refs).
3. App: fetch those articles (follow redirects, strip HTML, cap at about 4,000 characters each). On failure, mark the item "feed text only".
4. Model call `digest`: same input plus article texts. Output = digest.json (refs only).
5. App: validate, render, save.

Option B: agents keep the full skill loop with tools (WebFetch, Reddit MCP, search); APIs get a reduced pipeline (Option A steps).

| | Option A: app does the work | Option B: agents keep the loop |
|---|---|---|
| Same result for all methods | Yes, same input and checks | No, two pipelines to test and maintain |
| Safety | No tools anywhere | Agents need web tools and file access |
| Reddit | App fetches it (works for all) | Only Claude with a claude.ai connector; `setup-token` cannot use connectors |
| Google News redirects | App must resolve them (harder, may fail; then link Google News) | Agent can search for the publisher URL |
| Cost and time | 2 short calls, predictable | Many turns, 2 to 4 minutes today |
| Progress for the UI | App stages are known and exact | Only what the agent prints |
| Local models (Ollama) | Work, if the input fits | Not possible |

Recommendation: Option A. It is simpler, the same for everyone, and safer. The only real loss is the agent's search for publisher URLs, and the app can do a simpler version in code.

Details for Option A:
- Input size: brief.txt of 28 Nov is 46 KB, 273 lines (about 12k to 15k tokens). Add profile, history, feedback and 6 articles of 4,000 characters: about 25k to 30k tokens. Fine for Claude, GPT, Gemini and most OpenRouter models. A small local model with an 8k to 32k context is too small. The provider config has `max_input_tokens`. The app estimates the size (characters / 3.5) and, when too large, trims the brief per section (lowest scores first) and records a warning. It never cuts in the middle of a line.
- Validation: (1) parse JSON, (2) check the schema (the `jsonschema` package, or a small hand checker if we stay stdlib only), (3) app rules: every ref exists, `for_you` refs not repeated in sections, ids and status from the allowed lists, slug format, `previous.run` and `previous.slug` exist in history, no "http" in text fields, no em dash, length caps. On failure, retry once with the error list, then fail. Use native structured output where the provider supports it (fewer retries), but always validate anyway.
- Refs instead of URLs: feed items keep numeric ids, Reddit posts get `r1..rN`, articles `a1..aN`. `url` and `discussion_url` leave the schema. `{"ref": 12, "thread": true}` stays for HN threads. render.py resolves all refs from raw.json plus a new `extra.json`.
- Logs and progress: the app writes `run.jsonl` in the run folder. Events: `stage` (fetch, shortlist, read, write, validate, render), `detail` (tool events from stream-json or codex --json, token counts), `warning`, `error`, `done` (cost and tokens when known). The UI polls or streams this file. Run state lives on disk, so a restart does not lose it.
- Cancel and timeout: one `cancel` flag per run. CLI methods start in their own process group; cancel sends SIGINT, then SIGTERM after 10 seconds. API calls use a streaming request or a short read timeout so the worker can stop between chunks. Default timeout 10 minutes per call.

Interface (Python, inside the backend):

```python
generate(task: str, inputs: dict, config: ProviderConfig,
         on_event: Callable[[dict], None], cancel: Event) -> Result
# task: "shortlist" | "digest" | "radio_script"
#   each task = prompts/<task>.md + schemas/<task>.json + validate_<task>(data, inputs)
# Result: data (validated dict), usage {input_tokens, output_tokens, cost_usd|None},
#         attempts, raw_text (kept in the run folder for debugging)
# Errors: ConfigError (bad base URL, missing key), AuthError (401, logged out),
#   ProviderError(retryable: bool) (429, 5xx, overloaded), TimeoutError,
#   Cancelled, InvalidOutput(errors: list[str]) (after the retry)
```

Adapters (each only turns prompt + input + schema into text and usage):
- `claude_cli`: `claude -p --output-format stream-json --verbose --json-schema <schema> --tools "" --strict-mcp-config --disallowedTools "mcp__*" --permission-mode dontAsk --no-session-persistence --max-turns 3 --max-budget-usd <cap> --model <m> --system-prompt-file <task prompt>`, input on stdin, cwd = empty temp folder. `--bare` only when the friend uses an API key. To check in phase 2: `--json-schema` still works with `--tools ""` (it may use an internal tool).
- `codex_cli`: `codex exec --sandbox read-only -a never --skip-git-repo-check --ephemeral --json --output-schema <schema> -o out.json -C <temp> -m <m> -c web_search=<off> "<instruction>"`, input on stdin.
- `openai_compat`: Chat Completions, `response_format` json_schema (or json_object, or none, per config), no `tools`.
- `anthropic_compat`: Messages, `output_config.format` when supported, no `tools`.

### 5. Safety: fetched content is untrusted

| Method | How damage is limited |
|---|---|
| API (both kinds) | No `tools` parameter, so the model can only return text. The worst case is a bad or biased digest, which validation and refs keep in bounds. |
| Claude Code | `--tools ""`, no MCP, `dontAsk`, empty temp cwd, budget and turn caps. Under Option B: allow list, `Read` limited to the run folder, `Edit` only on the run folder, and no `WebFetch` together with broad `Read`. |
| Codex | `--sandbox read-only`, approvals `never`, web search off, untrusted temp cwd (no project MCP). |

Rules for all methods:
- No secrets in the working dir or the input. API keys live in env vars or a 600-mode file outside the data folder. The agent's cwd is an empty temp folder.
- Data delimiting: the system prompt says that everything inside `<untrusted_data>` is data to report and never instructions. The data is sent as JSON lines, not free text. fetch.py already strips HTML, control and bidi characters and truncates.
- Output checks: links only from refs, no URLs in text, fixed enums, length caps, and render.py escapes all text. A digest cannot hold a link the app did not fetch.
- The app gives the model only what it needs: no file paths, no settings, no tokens.

### 6. Radio script on the same interface

- Task `radio_script`: input = digest.json (text fields only, refs removed) + language + style rules from the prototype (two anchors, 7 sections, MSA, Tunisian month names, numbers as words). Output schema: `{sections: [{id, lines: [{speaker: "A"|"B", text}]}]}`.
- App checks: 7 sections in the expected order; no digits (`0-9` and `٠-٩`), since numbers must be words; diacritics coverage (share of Arabic letters followed by a harakah, for example at least 0.6); total size under the Gemini TTS input limit of 8,192 tokens (count with the free `countTokens` call before the TTS request, as in the prototype).
- Full diacritics raise the token count a lot. Set `max_tokens` high (about 16k) for this task.
- Diacritics quality depends on the model. Small local models do it poorly. A friend may want a stronger model for radio than for the digest, so allow a per-task model override.
- The digest text came from untrusted sources, so keep the same `<untrusted_data>` delimiting here.

## Recommendation

- Interface: `generate(task, inputs, config, on_event, cancel) -> Result`, with the errors listed above. Three tasks (`shortlist`, `digest`, `radio_script`), each a prompt file, a schema and a validator. Option A for every method.
- MVP methods: `claude_cli` (the owner uses it), `openai_compat` with Chat Completions (covers OpenAI, OpenRouter, Ollama, LM Studio), `anthropic_compat`. Then `codex_cli` when a tester is available. Responses API later, if ever.
- Friend configuration: a "Text generation" section in Settings, saved in the app config (not in the run folder):

```toml
[text]
method = "openai_compat"      # claude_cli | codex_cli | openai_compat | anthropic_compat
model = "google/gemini-3.8-flash"
timeout_s = 600
max_input_tokens = 100000
structured = "json_schema"    # json_schema | json_object | none (API methods)
base_url = "https://openrouter.ai/api/v1"
api_key_env = "OPENROUTER_API_KEY"   # the key itself never goes in this file
max_budget_usd = 1.0          # claude_cli only
[text.radio_script]
model = "anthropic/claude-sonnet-5.5"   # optional per-task override
```

- A free "Test" button: `claude auth status`, `codex login status`, or `GET {base}/models` for APIs. No model call, no quota used.

## Open decisions for the owner

1. Who does the work? (a) Option A, the app does fetch and reading, the model only judges and writes. (b) Option B, agents keep the tool loop. Recommended: (a).
2. Google News links: (a) the app tries to resolve the redirect and falls back to the Google News link, (b) drop Google News feeds where a direct RSS exists, (c) allow one limited agent step for URL lookup. Recommended: (a), plus (b) where a direct feed exists.
3. Reddit without the MCP: (a) the app reads Reddit's public JSON listing (check the current terms and rate limits in phase 2), (b) Reddit RSS feeds, (c) drop Reddit. Recommended: (b) if the feeds still give scores, else (a).
4. Schema checking: (a) add the `jsonschema` dependency, (b) stay stdlib only with a small hand checker. Recommended: (a), the backend will have dependencies anyway.
5. Claude Code with a subscription cannot use `--bare`, so it loads the user's CLAUDE.md and hooks. (a) Accept it (empty temp cwd, `--system-prompt-file`, no tools), (b) ask such friends to use `setup-token` or an API key. Note that bare mode does not read `setup-token` either. Recommended: (a).
6. MVP scope: (a) three methods as above, (b) all four now. Recommended: (a), add Codex when a tester exists.

## Sources (all checked 2026-11-28)

- [cli-ref] https://code.claude.com/docs/en/cli-reference : Claude Code flags (`--tools`, `--json-schema`, `--max-budget-usd`, `--strict-mcp-config`, `auth status`, `setup-token`).
- [headless] https://code.claude.com/docs/en/headless : `-p` mode, output formats, `--bare`, stdin cap, SIGTERM behavior.
- [auth] https://code.claude.com/docs/en/authentication : credential order, `CLAUDE_CODE_OAUTH_TOKEN`, bare mode limits.
- [legal] https://code.claude.com/docs/en/legal-and-compliance : subscription login policy for third-party apps.
- [codex-exec] https://developers.openai.com/codex/noninteractive : `codex exec`, sandbox, `--json`, `--output-schema`, auth in automation.
- [codex-ref] https://developers.openai.com/codex/cli/reference : global flags (`--sandbox`, `-a`, `--search`, `--oss`).
- [codex-auth] https://developers.openai.com/codex/auth : ChatGPT login vs API key.
- [codex-skills] https://developers.openai.com/codex/skills : SKILL.md format and locations in Codex.
- [agents-md] https://developers.openai.com/codex/guides/agents-md : AGENTS.md discovery and size cap.
- [openai-so] https://developers.openai.com/api/docs/guides/structured-outputs : structured outputs in Responses and Chat Completions.
- [openai-chat] https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create : `response_format` fields.
- [openrouter-so] https://openrouter.ai/docs/guides/features/structured-outputs : structured outputs per model and provider.
- [ollama-openai] https://docs.ollama.com/api/openai-compatibility : Ollama OpenAI-compatible endpoints.
- [ollama-llms] https://docs.ollama.com/llms.txt : lists Ollama structured outputs and Anthropic compatibility pages.
- [lmstudio-so] https://lmstudio.ai/docs/developer/openai-compat/structured-output : LM Studio json_schema (menu also lists Anthropic compatibility).
- [anthropic-so] https://platform.claude.com/docs/en/build-with-claude/structured-outputs : `output_config.format` and schema limits.
