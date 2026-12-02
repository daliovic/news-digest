# Research: text-to-speech providers

Checked on 2026-11-28. TTS APIs change often, so check the dates below again before implementation.
No TTS or countTokens calls were made for this research. Only public docs and the public, keyless
OpenRouter model list (`GET /api/v1/audio/speech/models`) were read.

## Summary

- **Gemini stays the main provider.** `gemini-3.8-flash-tts` is the model the owner approved. It is stable (not preview),
  supports Standard Arabic, and costs about **$0.09 per 6:39 episode** on the paid tier today. The price
  **doubles on 1 January 2027** (about $0.18 per episode).
- **OpenAI's own `/v1/audio/speech` is ending.** `tts-1`, `tts-1-hd` and all `gpt-4o-mini-tts` versions shut down on
  **6 January 2027**. The replacement (`gpt-realtime-2.1-mini`) only works over the Realtime API, not `/v1/audio/speech`.
  Building for OpenAI's own TTS now means building for a dead endpoint.
- **The OpenAI-compatible adapter is still worth it**, because OpenRouter (and local servers) speak the same
  `/v1/audio/speech` shape. OpenRouter serves `google/gemini-3.8-flash-tts` with all 30 Gemini voices, at the same price
  as Google, with `instructions` mapped to Gemini's `speech_metadata.style`. OpenRouter lists no OpenAI TTS models today.
- **Use `generateContent`, not the Interactions API, for now.** Interactions is Google's recommended new API, but
  `generateContent` is "legacy, fully supported", it is what the prototype proved, and `countTokens` validates exactly
  that request body. Keep it behind the provider interface so a later switch touches one file.
- **One interface for all providers**: sections in, one 24 kHz mono 16-bit WAV out, plus `estimate()` and `validate()`
  that never spend quota.
- **One request vs one request per section is the main open decision.** Per section drops faster-whisper and the
  alignment code, makes the 2 s breaks exact and lets the cache reuse sections, but uses 7 of the 10 free requests per
  episode and voice consistency across requests is not tested yet.
- **Cost and quota control is app logic**: a local daily request counter (failed requests count), no automatic retries,
  an audio cache keyed by a hash of everything that changes the audio, and a cost estimate shown before every run.
- **The mix stays as in the prototype** (ffmpeg plus numpy). `soundfile` can be dropped easily. faster-whisper can be
  dropped only if the section-break decision allows it. Radio should be an optional install extra.

## Findings

### 1. Gemini TTS

- **Models** (speech-generation docs): `gemini-3.8-flash-tts` (best quality, "long-form stability") and
  `gemini-3.8-flash-lite-tts` (cheaper, high volume). Both share one schema, so the model is a config value.
  Older: `gemini-3.1-flash-tts-preview`, `gemini-2.5-pro-preview-tts`.
- **Limits** (model page): input 8,192 tokens, output 16,384 tokens per request. Audio is 25 tokens per second, so one
  request gives at most about **10 min 55 s** of audio. The approved episode used 4,112 input and 9,970 output tokens
  (6:39, 38 s to generate). A digest about 60% longer than today's would not fit in one request.
- **Free tier**: 10 requests per day for this model on the owner's project (prototype README; Google's rate-limit page
  points to AI Studio for per-model numbers). Failed requests count. Daily quotas reset at **midnight Pacific time**
  and apply **per project**, not per key.
- **Paid pricing, Flash TTS, standard tier**: input $0.50 per 1M text tokens, output $9.00 per 1M audio tokens
  ($0.00225 per 10 s) until 31 Dec 2026; $1.00 and $18.00 from 1 Jan 2027. Flash-Lite TTS: $0.50 in, $6.00 out
  (doubling the same way). Batch and Flex tiers are half price but are not useful here (Batch is not on the free tier
  and adds delay). Paid projects can set a monthly **project spend cap** in AI Studio.
- **Voices**: 30 prebuilt voices (Aoede is "Breezy"), an extended voice library (`GET /v1beta/voices`), and voice
  design or replication that returns a stored `voice_...` ID (200 per project, 1 year TTL from last use).
  For the app, prebuilt voices are enough.
- **Style control**: the text is read **verbatim**. Sustained delivery goes in `speech_metadata.style`
  (camelCase `speechMetadata.style` in `generateContent`). Point events go inline with angle brackets:
  `<short pause>`, `<long pause>`, `<breath>`. `systemInstruction` is rejected for this model (prototype README).
- **Multi-speaker**: up to 2 speakers with prebuilt voices in one request. The owner preferred one voice, so the MVP can
  ignore multi-speaker, but the interface should not block it.
- **Arabic**: "Standard Arabic (Arab script)" and "Egyptian Arabic" are listed for both 3.8 models. The approved
  episode is Arabic with full diacritics, so quality is proven for the owner's main use.
- **Response format**: unary requests return a complete WAV (RIFF header, 24 kHz, mono, 16-bit). Streaming returns
  raw `audio/l16`. The format can be forced (`AUDIO_L16` in `generateContent`, `response_format.mime_type` in
  Interactions). The adapter should accept both (check for `RIFF`), as the prototype already does.
- **generateContent vs Interactions API**:

| | generateContent | Interactions (`/v1beta/interactions`) |
|---|---|---|
| Status | "legacy", "remains fully supported" | GA since June 2026, recommended for new projects |
| Proven in prototype | yes | no |
| Dry run with countTokens | yes, same body inside `generateContentRequest` | no documented equivalent for the full body |
| Server-side storage | none | `store=true` by default (1 day free tier, 55 days paid); must send `store=false` |
| Batch API | yes | not yet |

  Recommendation: `generateContent` in the MVP, behind the adapter. Revisit when Google announces a shutdown date.

- **countTokens validation**: `POST v1beta/models/<model>:countTokens` with body
  `{"generateContentRequest": {"model": "models/<model>", ...the exact generateContent body...}}`. It parses the whole
  request, rejects unknown fields by name, returns `totalTokens` for the input, and generates no audio (prototype
  README: it does not use TTS quota). How the app should use it, before **every** real Gemini call:
  1. Build the final body once. Send that same object to countTokens and then to generateContent (never rebuild it).
  2. If countTokens fails, stop and show the error. Nothing was spent.
  3. If `totalTokens > 8192`, stop (or split, see question 4).
  4. Estimate output tokens from the text (see question 5). If above about 15,000 (a margin under 16,384), stop or split.
  5. Only then check the daily counter, increase it, and send the real request.
  Limit: countTokens checks the shape. It is not confirmed that it catches every runtime error (for example a wrong
  voice name), so the voice list should also be checked locally.

### 2. OpenAI-compatible `/v1/audio/speech`

- **OpenAI itself**: models `tts-1`, `tts-1-hd`, `gpt-4o-mini-tts` (and dated versions). Body: `model`, `input`
  (max **4,096 characters**), `voice` (13 built-in: alloy, ash, ballad, coral, echo, fable, nova, onyx, sage, shimmer,
  verse, marin, cedar; marin and cedar recommended), `instructions` (max 4,096 chars, not for tts-1), `response_format`
  (mp3 default, opus, aac, flac, wav, pcm = raw 24 kHz 16-bit), `speed` 0.25 to 4. Pricing: gpt-4o-mini-tts $0.60 per
  1M text tokens in, $12 per 1M audio tokens out; tts-1 $15 and tts-1-hd $30 per 1M characters. Arabic is "supported"
  (follows Whisper languages) but voices are "optimized for English". Not tested by us.
  **All of these shut down on 6 January 2027.** The replacement is the Realtime API (WebSocket, different protocol).
- **OpenRouter** `POST https://openrouter.ai/api/v1/audio/speech`, OpenAI-SDK compatible, returns raw audio bytes
  (JSON only on errors) plus an `X-Generation-Id` header. 39 speech models today, including
  `google/gemini-3.8-flash-tts`, `google/gemini-3.8-flash-lite-tts`, ElevenLabs, Microsoft MAI-Voice, Fish Audio,
  Kokoro, Qwen, xAI. No OpenAI TTS models listed. For Gemini on OpenRouter:
  - `instructions` becomes `speech_metadata.style`; `input` can be a list of turns for multi-speaker.
  - `response_format`: `pcm` (default) or `wav` (24 kHz mono, up to 32 MiB). `mp3` returns 400.
  - Price equals Google's paid price ($0.50 in, $9.00 out per 1M). No free tier; OpenRouter credits are used.
  - No dry-run endpoint like countTokens. Validation must be local (length, voice in the published list).
  - OpenRouter shows `context_length` 32,768, but Google's own limit is 8,192 input tokens. Use Google's numbers.
  - `GET /api/v1/audio/speech/models` (no key) lists voices and formats per model. The app can use it to fill the
    voice dropdown and validate settings.
- **Local servers** (brief): Kokoro-FastAPI and Speaches expose `/v1/audio/speech`. The owner already rejected Kokoro,
  Piper and similar local voices for quality, so they are "works if a friend wants it", not a target.

### 3. One TTS interface

```python
@dataclass
class TtsRequest:
    sections: list[str]       # verbatim text per section, already diacritized for Arabic
    language: str             # "ar", "en" (BCP 47); used for checks and cache key, Gemini auto-detects
    voice: str                # "Aoede"
    style: str = ""           # "news broadcast"; Gemini speech_metadata.style, OpenAI-compatible "instructions"
    model: str = ""           # provider default if empty

class TtsProvider(Protocol):
    def validate(self, req) -> None: ...      # never spends quota; Gemini: countTokens; others: local checks
    def estimate(self, req) -> Estimate: ...  # requests, input units, audio seconds, cost USD, quota requests
    def synthesize(self, req, out_dir) -> TtsResult: ...

@dataclass
class TtsResult:
    wav_path: str             # always 24 kHz, mono, 16-bit PCM WAV (adapter converts if needed)
    section_starts: list[float] | None   # seconds, known when sections were sent separately
    usage: dict               # tokens or characters as reported by the provider
    cost_usd: float           # from usage and the price table in config
    request_ids: list[str]
```

- **Errors** (one small set, mapped by each adapter): `ConfigError` (no key, unknown voice), `RequestRejected`
  (400, countTokens failure, too long: do not retry), `QuotaExceeded` (429 or local cap: do not retry, show reset
  time), `ProviderError` (5xx, timeout: do not retry automatically, because the attempt may already count),
  `BadAudio` (empty or unreadable audio).
- **Prices live in config**, not in code, with a "checked on" date, because they change (Gemini doubles on 1 Jan 2027).
- Two adapters cover the brief: `gemini` (generateContent) and `openai_compatible` (base URL + key + model:
  OpenRouter, local servers, and OpenAI until January).

### 4. Long scripts: one request vs one per section

Today's Arabic script: 7 sections, 280 to 1,549 characters each, 7,553 characters in total.

| | A. One request + whisper (approved today) | B. One request per section | C. One request + `<long pause>` tags |
|---|---|---|---|
| Requests per episode | 1 | 7 | 1 |
| Free tier (10/day) | 10 tries per day | 1 episode, 3 spare tries | 10 tries per day |
| Cost (paid) | same tokens | same tokens (tiny overhead) | same tokens |
| Section breaks | faster-whisper alignment + fuzzy Arabic word match (fragile: the "و" split) | exact: insert 2.0 s between files | detect the tagged pause with numpy, stretch to 2.0 s |
| Extra deps | faster-whisper, ctranslate2, model download (hundreds of MB), CPU time | none | none |
| Voice consistency | best (one take) | **not tested**: pace or energy may shift between sections | best (one take) |
| Long digests (> ~10:55 audio) | must split anyway | fine | must split anyway |
| OpenAI-compatible providers | OpenAI: no (4,096 chars max) | yes, every section fits | provider must support tags |
| Cache | whole episode only | per section (changed section only) | whole episode only |
| Status | proven, approved | needs one test (7 requests) | needs one test (1 request); the model may add other long pauses |

Notes:
- With B the whisper step is not needed at all. `section_starts` comes from the file lengths, and `mix_radio.py`
  still finds the 2 s breaks by silence, so the mix code does not change.
- The section change is the place where the music rises to -4 dB. A small change in delivery there is less audible than
  in the middle of a section. This is a guess until it is tested.
- B is one code path for every provider. With A or C, the app still needs a split path for long digests and for
  OpenAI-compatible providers with short limits, so it ends up with two paths.
- **This is a decision for the owner** (see below). It needs one live test that uses quota.

### 5. Cost and quota control

- **Estimate before every run** and show it in the UI ("1 request, about 6:40 of audio, about $0.09, 3 of 10 free
  requests left today"). Gemini: input tokens from countTokens; output from the text. The approved Arabic episode gives
  about 1.32 audio tokens per character (9,970 / 7,553), so about 0.053 s of audio per character. Keep the factor per
  language in config and update it from the real `usageMetadata` after each run.
- **Daily cap per provider**, stored locally: count every attempt, including failures, timeouts and rejected requests.
  Reset at midnight Pacific for Gemini, at local midnight for others. Default cap 10 for Gemini free tier, set by the
  user. Refuse a run that would pass the cap before sending anything.
- **Never retry automatically.** Show the error and a "Try again" button with the cost of the retry.
  A timeout is the most dangerous case: the request may have run and counted.
- **Cache audio by hash** of provider, model, voice, style, language, exact section text, output format and a recipe
  version number. Re-rendering a page or changing the music never calls TTS again. With option B, a fixed typo in one
  section only regenerates that section.
- **Keys**: read from `~/.config/<service>/api-key` (mode 600), send only in the header (`x-goog-api-key` or
  `Authorization: Bearer`), never in URLs or logs.
- **Paid users**: suggest a Gemini project spend cap (AI Studio) and OpenRouter credit limits as a second guard.

### 6. The music mix

- **ffmpeg plus the prototype's approach is the right base.** The owner approved the sound ("it sounds amazing"). The
  ducking curve (look-ahead, -20 / -11 / -4 dB levels, attack and release, loop crossfade, -16 LUFS) is specific and
  hard to reproduce with ffmpeg's `sidechaincompress` filter, which ducks like a compressor and would sound different.
  An ffmpeg-only mix is possible but would need new listening tests. Keep the numpy version.
- **Dependencies for a friend's install**:

| Dependency | Why | Can it go? |
|---|---|---|
| ffmpeg (system binary) | decode MP3 music, loudnorm, encode MP3 | No. It is in every package manager and in a Docker image. Check it at startup with a clear message. |
| numpy (pip wheel) | envelope and gain curve on millions of samples | Not cleanly. Pure Python is far too slow for this. Small wheel, no system libs. |
| soundfile (needs libsndfile) | writes one temporary WAV in `mix_radio.py` | Yes, easily: pipe float32 to ffmpeg stdin, or use the stdlib `wave` module. |
| faster-whisper (+ ctranslate2, model download) | section-break alignment only | Yes, if option B or C is chosen. It is the heaviest dependency by far. |

- Today's app is standard-library Python. Make radio an optional extra (for example `pip install .[radio]` plus
  ffmpeg), so a friend who only wants the text digest installs nothing new.

## Options compared (providers)

| | Gemini direct | OpenRouter (Gemini model) | OpenAI direct | Local OpenAI-compatible |
|---|---|---|---|---|
| Approved voice (Aoede, 3.8 Flash) | yes | yes | no | no |
| Free tier | 10 requests/day | no | no | free, own hardware |
| Price per 6:39 episode | ~$0.09 (~$0.18 from 1 Jan 2027) | same as Google | ~$0.10 (gpt-4o-mini-tts) | 0 |
| Dry-run validation | countTokens | local checks only | local checks only | local checks only |
| Max per request | 8,192 in / ~10:55 audio | same (Google limits) | 4,096 characters | server dependent |
| Lifetime | stable model | follows Google | **ends 6 Jan 2027** | n/a |

## Recommendation

1. Ship two adapters: `gemini` (generateContent, countTokens before every call) and `openai_compatible`
   (tested against OpenRouter). Default: Gemini, `gemini-3.8-flash-tts`, Aoede, style "news broadcast".
2. Do not add special support for OpenAI's own TTS. Document that it ends on 6 Jan 2027. A Realtime API adapter is
   "later, if a friend asks".
3. Pick the section-break approach after one test (decision 1). My recommendation is B (one request per section),
   because it gives one code path for all providers, drops faster-whisper, and makes breaks exact.
4. Build cost and quota control into the TTS layer, not the UI: estimate, local daily counter, no auto retry, cache.
5. Keep `mix_radio.py` almost as is (drop `soundfile`), behind an optional `radio` extra that needs ffmpeg and numpy.

## Open decisions for the owner

1. **Section breaks: one request or one per section?**
   Options: A (keep one request + whisper), B (one request per section), C (one request + pause tags, untested).
   Recommended: **B**, after one test: generate today's 7 sections as 7 requests (7 of the 10 free requests, on a day
   with no other TTS use) and compare with the approved episode. If the voice shifts audibly, keep A, or test C.
2. **OpenAI's own TTS.** Options: (a) only OpenAI-compatible via OpenRouter and local servers, no OpenAI-specific
   work; (b) also build a Realtime API adapter for `gpt-realtime-2.1-mini`. Recommended: **(a)**.
3. **Gemini API surface.** Options: generateContent (proven, countTokens works) or Interactions (Google's
   recommended new API, no countTokens dry run, stores requests by default). Recommended: **generateContent** now.
4. **Default model for friends.** Options: `gemini-3.8-flash-tts` (approved quality) or `gemini-3.8-flash-lite-tts`
   (cheaper output, $6 vs $9 per 1M). Recommended: **Flash TTS**; Lite as a setting.
5. **Retry policy.** Options: never retry automatically, or one retry on 5xx only. Recommended: **never**, show a
   "Try again" button with the cost.

## Sources (all checked 2026-11-28)

- https://ai.google.dev/gemini-api/docs/speech-generation : 3.8 TTS models, style and tags, WAV output, voices, languages, limits.
- https://ai.google.dev/gemini-api/docs/models/gemini-3.8-flash-tts : input 8,192 / output 16,384 tokens.
- https://ai.google.dev/gemini-api/docs/pricing : TTS prices, doubling on 1 Jan 2027, 25 audio tokens per second.
- https://ai.google.dev/gemini-api/docs/rate-limits : limits per project, RPD reset at midnight Pacific.
- https://ai.google.dev/gemini-api/docs/billing : project spend caps in AI Studio.
- https://ai.google.dev/gemini-api/docs/interactions : Interactions API GA and recommended, generateContent legacy but supported, `store` default.
- https://ai.google.dev/gemini-api/docs/tokens : count_tokens counts input only.
- https://developers.openai.com/api/docs/guides/text-to-speech : OpenAI TTS models, voices, formats, languages, deprecation notice.
- https://developers.openai.com/api/reference/resources/audio/subresources/speech/methods/create : 4,096 character input limit, parameters.
- https://developers.openai.com/api/docs/deprecations : shutdown of tts-1, tts-1-hd, gpt-4o-mini-tts on 6 Jan 2027.
- https://developers.openai.com/api/docs/pricing : gpt-4o-mini-tts and tts-1 prices.
- https://openrouter.ai/docs/guides/overview/multimodal/tts : OpenRouter speech endpoint, Gemini mapping, formats.
- https://openrouter.ai/api/v1/audio/speech/models : public list of speech models, voices and formats.
- https://openrouter.ai/api/v1/models?output_modalities=speech : OpenRouter prices for Gemini TTS models.
- https://github.com/remsky/Kokoro-FastAPI and https://github.com/speaches-ai/speaches : local OpenAI-compatible TTS servers.
- The radio prototype (`news-digest-radio-prototype`, not published): README.md and src/ : approved recipe, countTokens notes, mix.
