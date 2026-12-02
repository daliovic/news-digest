# Find new sources

The [README](../README.md#find-new-sources) has the short version.

Settings > Sources has a **Find sources** button. A model with web search looks for RSS or Atom feeds that fit
your profile and decision areas, and the app (not the model) checks each one: a public address only, a real feed
the app can read, at least 3 items in the last 14 days, not paywall only, and not a feed you have. The feeds that
pass show under Sources; **Accept** adds one to `sources.json` (in the section you choose), **Reject** means it is
never proposed again.

It costs money or plan usage, so it runs only when you start it: the button first shows the worst case and asks
you to confirm. It never runs on a schedule. The provider is set in `[source_finder]` (also in Settings > AI
providers, with a free "Test" button):

```toml
[source_finder]
method = "openai_compat"                # or claude_cli (the default) or anthropic_compat
base_url = "https://openrouter.ai/api/v1"   # openai_compat works with OpenRouter only (its web search tool)
model = "anthropic/claude-sonnet-5.5"
api_key_file = "~/.config/openrouter/api-key"
max_candidates = 10                     # feeds asked for per search
```

With `openai_compat`, OpenRouter searches with Exa, not the model's own search: only then does OpenRouter stop at
`search_max_uses` searches. Leave `search_price_usd` unset there: the app uses Exa's price, 0.007 USD per search
plus 0.001 USD per result above 10 (`search_max_results`). One call can then make up to
`search_max_uses` + 1 model turns, and the confirm page counts the token limits once per turn. If a job still goes past the worst case it showed
(more searches, output tokens or cost), the job log says so in a warning.

The search count is not a hard cap the app can hold inside one call: the provider reports the searches only when
the call ends. OpenRouter's docs say it runs at most `search_max_uses` searches per call and answers further search
requests with an error. The count it reports can be higher: on 2026-12-02 one job reported 13 searches with a cap of
3 and was billed for 3. So with OpenRouter the app counts at most `search_max_uses` per call, and a call that
reports more gives a warning in the job log. Before each further call (a retry), the app adds up the searches
counted so far, and once they reach the "Up to N web searches" of the confirm page it makes no more calls: the job
stops there. One call can still go past that number, since the app never stops a call.

The job log always gives the number of web searches. When the model made none, the job ends with a warning ("Job
finished with 1 warning"): the model may not support the web search tool, so its feeds come only from what it
knew already. Try another model. A job that fails after a model call (for example a reasoning model that used all
`max_output_tokens` before it wrote the answer) still logs what it spent: "Spent before the job ended: tokens,
web searches, cost". It does so too when the job fails or is cancelled after the model call, while it checks the
feeds. Digest and radio jobs log the same line (radio also when TTS or the mix fails after the script was written).

With `anthropic_compat`, leave `structured` unset (it means `none` there): web search adds citations, which the
Anthropic API refuses together with `json_schema` output. The app checks the JSON answer either way.

This is the one place where a model gets a tool: its provider's web search, and nothing else (no files, no page
fetch, no code). Web pages could try to steer it, so the app treats what it returns as untrusted: only URLs and
short labels, checked before you see them and shown as plain text.
