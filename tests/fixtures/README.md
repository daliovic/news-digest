# Test fixtures

Every name, story, number and URL here is made up. There is no real news and no real feed data.

- `feeds/`: one saved response per source type: `rss.xml`, `atom.xml`, `hn.json` (Algolia search),
  `lobsters.json`, `reddit.json` (a Reddit JSON listing).
- `sources.json`: the sources those feeds come from, in the new format (spec 4.5).
- `raw.json`, `brief.txt`: what a fetch over these feeds writes (spec 4.1).
- `articles.json`: articles read for the run (spec 4.1).
- `digest.v1.json`: a digest in today's format (version 1, as written by the old skill).
- `digest.v2.json`: a digest in the new format (spec 4.2), with refs from `raw.json` and `articles.json`.
