# Model lists per provider (W13)

Read on 2026-11-30. Goal: the app should offer real model ids instead of ids typed by hand, and warn about an id
that the provider does not list. Every list below is free: it never calls a model, never searches and never
counts against a TTS quota.

Sources: the OpenRouter API reference ("List all models and their properties", `GET /api/v1/models`), the
Anthropic API reference ("List Models", `GET /v1/models`), the Gemini API reference ("Models",
`GET /v1beta/models`), and the Claude Code docs ("Model configuration", model aliases).

## Live list calls made for this research

Only list calls, no generation call:

| Call | Key | Result |
|---|---|---|
| `GET https://openrouter.ai/api/v1/models` | none | 200, 469 models (text output by default) |
| `GET https://openrouter.ai/api/v1/models?output_modalities=text` | none | 200, the same 469 models |
| `GET https://openrouter.ai/api/v1/models?output_modalities=speech` | none | 200, 43 speech models |
| `GET https://openrouter.ai/api/v1/models?output_modalities=audio` | none | 200, 4 models, none of them TTS |
| `GET https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000` | Gemini key | 200, 65 models, one page |
| `GET https://api.anthropic.com/v1/models?limit=1000` | Anthropic key | 200, 14 models, `has_more` false |

The keys went only in a request header, read from their files; nothing was printed or saved. The recorded
responses in `tests/fixtures/model_lists/` are short cuts of these answers (a few entries each).

## OpenRouter (`openai_compat`, base `https://openrouter.ai/api/v1`)

- `GET {base}/models` lists models with `data[].id`. The docs say an `Authorization: Bearer` header is
  expected; the call also answered without one. The app sends the key when one is configured.
- Without `offset` and `limit`, the full list comes back in one answer (about 0.9 MB for text).
- `output_modalities` filters the list. It takes `text`, `image`, `embeddings`, `audio`, `video`, `rerank`,
  `decisions`, `speech`, `transcription` or `all`, and **defaults to `text`**. That is why the TTS models are
  not in the plain list.
- **Speech models**: `output_modalities=speech`. Each entry has `architecture.output_modalities: ["speech"]`,
  `endpoints: ["/api/v1/audio/speech"]` (the endpoint the app's TTS adapter calls) and `supported_voices`.
- Findings on the ids we typed by hand:
  - `google/gemini-3.8-flash-tts` (the live TTS fallback) **is real**: it is in the speech list, not in the text
    list.
  - `google/gemini-3-flash` (spec section 3 and the example config) **does not exist**. The text list has
    `google/gemini-3-flash-preview`, `google/gemini-3.5-flash`, `google/gemini-3.8-flash` and others.
- So the app asks `GET {base}/models` for text and `GET {base}/models?output_modalities=speech` for TTS.

## Other OpenAI-compatible servers

- `GET {base_url}/models` answers `{"object": "list", "data": [{"id": ...}, ...]}` (OpenAI, Ollama, vLLM,
  LM Studio and most others). There is no common filter for speech models, so the TTS list of such a server can
  hold text models too. Local servers may need no key; the app sends one only when configured.

## Anthropic (`anthropic_compat`)

- `GET {base_url}/v1/models` with `x-api-key` and `anthropic-version`. `limit` is 1 to 1000 (default 20).
  Paging: `has_more` and `last_id`; the next page is `after_id=<last_id>`.
- Entries have `id`, `display_name`, `lifecycle` (`active` or `deprecated`; `retired` only when asked) and more.
- The app asks `limit=1000` and follows `after_id` while `has_more` is true, at most 10 pages.

## Gemini (`tts.provider = "gemini"`)

- `GET {base}/models?pageSize=1000` with `x-goog-api-key` (base `https://generativelanguage.googleapis.com/v1beta`).
  Paging: `nextPageToken`, sent back as `pageToken`.
- Entries have `name` (`models/<id>`), `displayName`, `supportedGenerationMethods` and limits. **There is no
  output modality field**: a TTS model and a text model look the same apart from the name. Example:
  `models/gemini-3.8-flash-tts` has `["generateContent", "countTokens", "batchGenerateContent"]`, and so has
  `models/gemini-3.8-flash` (plus `createCachedContent`).
- The app keeps the models that support both `generateContent` and `countTokens` (the two methods the TTS
  adapter calls: the countTokens dry run, then generateContent) and drops the `models/` prefix. The list can
  hold text models too; the app does not guess TTS models from their names.
- `gemini-3.8-flash-tts` (the default) and `gemini-3.8-flash-lite-tts` are in the list.

## Claude Code (`claude_cli`)

- The CLI has no list command. `--model` takes an alias or a full model name. The Claude Code docs list the
  aliases `fable`, `opus`, `sonnet` and `haiku` (also `best`, `opusplan` and the `[1m]` forms, which this app
  does not need). The CLI resolves an alias to the newest model of that line for the login's provider, so the
  full id can change over time and differs between providers.
- The clean option: offer the four aliases as the choices, and do not guess full ids. Each call's `init` event
  carries the resolved `model`. The app records it in the job log (the `detail` event of the init, with the
  requested model), and Settings shows "the last run used `<id>` for `<alias>`" from the newest job that called
  the CLI.
- No list means no "unknown model" warning for `claude_cli`. `news-digest doctor` says so in an info line when
  the model is not one of the aliases.

## `codex_cli`

Not built yet (M12). No list.

## How the app uses this

See spec section 3 ("Model lists") and section 5 (`POST /api/providers/models`).
