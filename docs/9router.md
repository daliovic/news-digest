# Using 9router

[9router](https://github.com/decolua/9router) is a small router that you run yourself. It speaks the OpenAI
Chat Completions API, sends each request to one of the providers you set up in it, and can group several models
into a **combo**: when the first model of a combo fails (for example a 429), it tries the next one. News Digest
talks to it with the `openai_compat` method, like any OpenAI-compatible server.

This page says how to set it up for News Digest. For 9router itself (install, update, its settings), follow its
own README: <https://github.com/decolua/9router>.

What this page says about 9router's behavior was tested with 9router v0.5.123 and its Gemini (API key) provider.
9router changes often, so check again after an update.

## Which providers to put in 9router

Use only providers that you reach with an **API key** (for example the Gemini API, OpenRouter, or another paid or
free API key). 9router can also route consumer subscriptions such as Claude Pro or Max, ChatGPT (Codex) or GitHub
Copilot. We do not recommend that: sending a subscription through a proxy may break that provider's terms, and
the account can be blocked. News Digest already supports Claude Code directly with `method = "claude_cli"`.

**Anthropic models do not work through 9router with an Anthropic API key.** 9router's Anthropic provider sends the
`anthropic-beta: claude-code-20250219` header (the Claude Code flag) with every request, and the Anthropic API
does not accept it for a normal API key. Use the app's own **Anthropic API** provider (`method = "anthropic_compat"`)
with your key directly instead.

## Secure it first

9router holds your provider keys, so treat it like a key store:

- Set `REQUIRE_API_KEY=true`, then create a client key in 9router for News Digest. Without it, anyone who can
  reach the port can use your providers.
- Set a password for the 9router dashboard.
- Turn off cloud sync, so your provider keys stay on your machine.
- Never expose 9router to the internet without a key. Keep it on `localhost`, or reach it through a private
  network (for example Tailscale) or HTTPS with the key.

Put the client key in its own file with mode 600, like every key of News Digest:

```sh
mkdir -p ~/.config/9router
install -m 600 /dev/null ~/.config/9router/api-key
$EDITOR ~/.config/9router/api-key    # paste the 9router client key, save
```

## Connect News Digest

In Settings > AI providers, open the Writing card and choose the provider **9router**. The **Server URL** field is
`http://localhost:20128/v1` when left empty; for a remote 9router type its URL (for example
`https://router.example.com/v1`). Paste the 9router key in **API key** (or name the key file under Advanced). A
save writes:

```toml
[text]
method = "openai_compat"
base_url = "http://localhost:20128/v1"   # or your remote URL, ending with /v1
structured = "none"
token_param = "max_tokens"
api_key_name = "text"                    # the saved key (or your api_key_file)
```

A new provider needs a model: type the name of one of your combos (or a model like `gemini/...`) and click **Save
Writing**. Then **Refresh list** shows the models of your 9router providers (with a prefix such as `gemini/...`)
and your combos by their names; pick another one there if you like, and save again. Then click **Test**. For a remote 9router with `REQUIRE_API_KEY=true`, it says that
9router accepted the key (9router refuses remote requests without a key). A 9router on the same machine may answer
local requests without a key; then Test says "key not checked", which is expected.

### Why `structured = "none"`

9router does not pass the structured output request (`response_format`) to every provider. For the Gemini
provider it drops it without an error (still true in v0.5.123), so a `json_schema` or `json_object` setting does
nothing and nobody is told. Which provider a combo uses can change at any time, so the only setting that is right
for every route is `none`. That is safe: the prompt asks for JSON, the app checks every answer against the schema
and its own rules, and it retries once with the list of errors. Without a schema, models often wrap the JSON in a
Markdown code block (```` ```json ... ``` ````); the app reads such an answer without the fence and checks it like
any other. `news-digest doctor` warns when a server that looks like 9router (port
20128, or a model list with combos) uses another value.

### No `reasoning` line

The `reasoning` setting (`[text]` or a task) is not supported with 9router: we have not checked whether 9router
passes a reasoning field on, or in which format, to each of its providers. A save or a config load refuses the
line for a 9router server. To lower the reasoning of a model, set it in 9router itself if it can, or use the
provider directly (OpenRouter, OpenAI or Google Gemini) for that step.

## One combo per task

Make one combo in 9router for each text task, so you can change the models of a task in 9router without editing
News Digest. Use the combo name as the model of that task:

```toml
[text]
model = "news-digest-digest"
models = ["news-digest-digest"]

[text.tasks.shortlist]
model = "news-digest-shortlist"      # a fast, cheap model is enough: it only picks stories

[text.tasks.digest]
model = "news-digest-digest"

[text.tasks.radio_script]
model = "news-digest-radio"          # needs long output: keep max_output_tokens high
max_output_tokens = 16000
```

The task tables take the `[text]` server and key, so they only need the model. The tasks are `shortlist`,
`digest` and `radio_script` (see [spec.md](spec.md), section 3).

The **source finder** (`[source_finder]`) cannot use 9router: it needs a web search tool, and with
`openai_compat` the app supports only OpenRouter's web search. Keep it on `claude_cli`, OpenRouter or
`anthropic_compat`.

### Which model answered

A combo can answer with its second or third model. The job log shows the model that answered each call ("model
answered by `gemini-...`"), the "Digest saved" line names the models of the run, and each attempt's
`outputs/<task>-<attempt>.meta.json` in the run folder has `requested_model` and `answered_model`.

## Cost

9router does not send a cost. A run shows "cost unknown (no [text.prices])". You can set `[text.prices]` for the
combo name, but the prices are wrong when a fallback model with other prices answers, so check your providers'
own dashboards for the real cost.

The token counts that 9router reports include about 2000 extra prompt tokens per call (a one-line question
counted about 2000 input tokens in our test with a Gemini model). The cause is not known, so the input token counts
of a run are higher than what the app sent.

## Speech (radio)

Keep `[tts]` on Gemini or OpenRouter directly (both are in the Voice card's Provider choice). 9router does not route Gemini or
OpenRouter speech models; it only proxies self-hosted TTS servers.
