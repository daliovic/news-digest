# Test fixtures

Every name, story, number and URL here is made up. There is no real news, no real feed data and no real
feedback or profile text.

New format (one run, 2026-11-28-0800):

- `feeds/`: one saved response per source type: `rss.xml`, `atom.xml`, `gnews.xml` (a Google News search feed
  with a `<source>` outlet), `hn.json` (Algolia search), `lobsters.json`, `reddit.json` (a Reddit listing, the shape
  of the OAuth API's `/r/<sub>/top`), `reddit-token.json` (an app-only token answer with a fake token).
- `sources.json`: the sources those feeds come from, in the new format (spec 4.5, Reddit as `"type": "reddit"`).
- `raw.json` (`"version": 2`, string refs, `source_types` for every active source), `brief.txt`: what a fetch over
  these feeds writes (spec 4.1). Item `10` is a Google News item with an `outlet`; `r3` is a Reddit post with
  score 0 and 0 comments (they must stay in raw.json and the brief). `tests/test_fetch.py` checks that a fetch of
  `feeds/` with `sources.json` at 2026-11-28 07:00 UTC writes exactly these two files.
- `articles.json`: articles read for the run (spec 4.1), one per status: `ok`, `paywall`, `failed`, `feed_only`.
- `digest.v2.json`: a digest in the new format (spec 4.2), with refs from `raw.json` and `articles.json`, a
  `"thread": true` link and a `previous` that points to the earlier run below.
- `runs/2026-11-27-0800/`: a small earlier run in the new format (history for `previous`).
- `injection/`: a run (`raw.json`, `brief.txt`, `articles.json`) with a prompt-injection item and article: they
  ask the model to add a URL, an unknown ref and a secret, and try to close the `<untrusted_data>` block.

- `radio/script_ar.sample.json`: a short synthetic radio script in the `script.json` shape (spec 4.1), in Modern
  Standard Arabic with full diacritics and numbers as words, about a made-up bank. It is not the real prototype
  script. The `radio_script` tests use it as a script that passes every check, and strip its diacritics to get one
  that fails.

- `textgen/`: recorded HTTP responses for the API text adapters, built by hand from the API references
  (`{status, headers, body}` or `body_text` for a non-JSON body). `openai_*` are Chat Completions answers and errors
  (`openai_error_401.json` echoes the key as `{{key}}`, so tests can check it is removed), `openrouter_*` the
  OpenRouter `GET /key` check, `anthropic_*` Messages answers, errors (including 529 overloaded) and
  `GET /v1/models`, and `gateway_502.html.json` an HTML error page from a proxy.
- `model_lists/`: recorded model list answers (W13), cut from real free list calls of 2026-11-30 to a few entries:
  OpenRouter `GET /models` (text) and `?output_modalities=speech`, Anthropic `GET /v1/models` in two pages, and
  Gemini `GET v1beta/models` in two pages (with live and native audio models that the filter drops). The two
  error answers echo the key as `{{key}}`, so tests can check it is removed. Model ids are public data.

Old format (today's `~/news-digests` archive, for the v1 renderer and `news-digest import`):

- `v1/archive/<run_id>/`: `raw.json` (int `id`, no `ref`, `outlet`, `via_google_news`, a top-level `reddit` map),
  `brief.txt` and a version 1 `digest.json` (int refs, `meta`, Reddit items with `url`). Two runs, the second
  with a `previous` that points to the first.
- `v1/archive/feedback.json`: feedback events (`id`, `ts`, `run`, `key`, `kind`, `headline`, `source`, `area`).
  `key` has the three shapes the old app writes (render.py `fb_attrs`): the story slug when there is one,
  `ref-<N>` for an item with a brief ref and no slug, and a slug of the headline for an item with only a URL
  (a Reddit post). `news-digest import` turns `ref-<N>` into the ref `N` and keeps the other two as they are.
- `v1/archive/settings.json`: `model`, `window`, `muted_sources`, `muted_topics`.
- `v1/sources.json`: old sources format with a separate `"reddit": {section: [subreddits]}` map.
- `v1/profile.md`: a synthetic reader profile.
