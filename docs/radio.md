# Radio

The [README](../README.md#radio) has the short version.

The radio is optional. It turns a digest into a short spoken episode (about 7 minutes by default), one TTS
request per section, mixed with music. The generic example starts with it off: to use it, set
`[radio] enabled = true` and add a TTS key (below). While it is off, `doctor` skips the radio checks.

```toml
[radio]
enabled = true
language = "en"            # or "ar"
script_rules = "plain"     # "msa-tunisia" for Modern Standard Arabic with full diacritics (needs language "ar")
max_sections = 7           # one TTS request per section
```

Before an episode you start (on a digest page or with `news-digest radio`), the app shows the number of
requests, the minutes, the cost and the quota left, and asks. It never retries a TTS request on its own, and it
counts every request (failed ones too) against `[tts] daily_request_cap`. The automatic episode after the daily
digest (turned on in Settings > General) does not ask, but it has the same cap. With a `[tts.fallback]`, each provider has
its own cap, and on automatic runs the fallback's `daily_request_cap` is the only limit on paid fallback requests:
set it to the number of sections (about 7).

**Recommended for a daily 7-section episode: Gemini direct, with OpenRouter as the fallback.** Gemini's free
tier is enough for one episode a day, and the fallback covers the days it is not.

**Gemini direct** (`provider = "gemini"`): a key from Google AI Studio. Each section is first checked with
`countTokens`, which is free and makes no audio, so a bad request fails before it uses quota.

```toml
[tts]
provider = "gemini"
model = "gemini-3.8-flash-tts"
voice = "Aoede"
api_key_file = "~/.config/gemini/api-key"
daily_request_cap = 10              # the free tier: 10 requests a day per model
min_interval_s = 35                 # wait between sections, for the free-tier per-minute limit
quota_reset = "America/Los_Angeles" # Gemini resets at midnight Pacific
```

The free tier limit, as Google reported it on 2026-11-30: `GenerateRequestsPerDayPerProjectPerModel-FreeTier`,
10 requests a day per model. A 7-section episode needs 7, so one episode a day fits, with little room for "Try
again" or "Regenerate section". Free tiers change without notice, so a day can still run out.

**OpenRouter as the fallback** (`[tts.fallback]`), paid with its credits. It is used only when Gemini fails a
section with a 429 (quota) or a server error: that section and the rest of the episode are then read by the
fallback. A rejected request (another 4xx) or broken audio does not switch. A section is never sent twice to the
same provider. Each provider has its own local count and cap, and the player shows which sections the fallback
read.

```toml
[tts.fallback]
provider = "openai_compat"
base_url = "https://openrouter.ai/api/v1"
model = "google/gemini-3.8-flash-tts"   # the same voice model, served by OpenRouter
api_key_file = "~/.config/openrouter/api-key"
daily_request_cap = 7               # the only limit on paid requests in the automatic episode

[tts.fallback.prices]               # USD per 1M tokens, for the cost estimate
checked = 2026-11-30
input = 0.50
output = 9.00
```

The fallback takes the same keys as `[tts]`; `provider` and `model` are required, and the voice and style default
to the `[tts]` ones. Before an episode, the estimate also shows the fallback and its worst-case cost (every
section read by it). Settings > AI providers turns it on with the switch "Use a backup voice when the main one fails" in the Voice
card, which has its own "Test" button. A
`[tts.fallback]` whose key cannot be read stops radio jobs until it is fixed or removed.

**OpenRouter only** (`provider = "openai_compat"` in `[tts]`) also works, without a fallback:

```toml
[tts]
provider = "openai_compat"
base_url = "https://openrouter.ai/api/v1"
model = "google/gemini-3.8-flash-tts"
voice = "Aoede"
api_key_file = "~/.config/openrouter/api-key"
```

The `[tts]` limit `daily_request_cap` (default 10) still applies on this route; raise it if your plan allows more.
`min_interval_s` (the wait between sections) is 0 by default on this route, so set it only if your provider has
a per-minute limit.

Add `[tts.prices]` (USD per 1M tokens, with the date you checked them) to see a cost in the estimate. The full
list of keys, with comments, is in [examples/config.example.toml](../examples/config.example.toml).
