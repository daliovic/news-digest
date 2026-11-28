# Research: direct feeds to replace Google News sources

Checked on 2026-11-28, between about 20:00 and 20:30 UTC, from Daly's machine (WSL). Part of plan T1.2. Research
only, no app code.

Spec section 1 says Google News links are not resolved. So the Tunisia example sources should use direct publisher
feeds where they exist, and the rest stay as Google News "feed text only" sources (or are dropped).

Source of the old entries: `sources.json` in the old repo at commit `b13f6bd`. It has 9 `news.google.com` entries.

## Method

- One plain `curl` GET per feed URL (Firefox User-Agent, `-L`, 15 s timeout), 3 s apart. A few site home pages were
  fetched once to find `<link rel="alternate">` feed links. One feed (ilboursa) was fetched twice by mistake.
- A feed is "checked OK" when it answers 200, parses as RSS or Atom with Python's strict `xml.etree.ElementTree`
  (the parser the old `fetch.py` uses), and has items from the last 3 days.
- "Last 3 days" counts items with a date after 2026-11-25 20:30 UTC. Dates are shown in UTC.

## Summary

- **Replaced (6 of 9):** Business News (direct site feed), and the five keyword searches (banks and scams, dinar and
  BCT, daily life, general FR, general AR) by topic or general Tunisian publisher feeds.
- **No direct feed (3 of 9):** Reuters, Anthropic news, TAP. Details below.
- Keyword searches have no exact direct match. Google News OR searches have no equal on publisher sites. WordPress
  search feeds (`?s=word&feed=rss2`) work on several Tunisian sites, but they take one word (no OR) and are slow
  (often 0 or 1 item in 3 days). The proposal uses broad economy and general feeds instead, and lets the model pick
  the relevant stories (the profile already says what matters).
- **Side finding:** La Presse (`https://www.lapresse.tn/feed/`, already a direct source in the old file) refused the
  connection on port 443 during this check (two tries plus a TCP test). It may be a short outage. Not changed here.

## Table

| Old Google News entry | Proposed feed URL(s) | Status | Items in last 3 days | Newest item (UTC) | Language | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| Tunisia banks & scams (FR): `(banque OR piratage OR cyberattaque OR arnaque) Tunisie` | `https://africanmanager.com/feed/` | checked OK | 100 of 100 | 2026-11-28 10:50 | FR | Economy and banks, very busy feed (100 items in under 3 days). Covers banks well. |
| | `https://www.tekiano.com/feed/` | checked OK | 10 of 10 | 2026-11-27 15:27 | FR | Tunisian tech site, covers digital security and scams (e.g. CNIPE child online safety campaign). |
| | `https://kapitalis.com/tunisie/?s=cyberattaque&feed=rss2` | works, stale | 0 of 10 | 2026-11-16 07:16 | FR | WordPress search feed. Not proposed: too slow. Shows that no fresh cyber-only Tunisian feed was found. |
| Tunisia dinar & BCT (FR): `(dinar OR BCT OR inflation OR "taux directeur") Tunisie` | `https://www.ilboursa.com/rss/actualites_bourse_tunisie` | fails strict XML | 18 of 30 | 2026-11-27 16:36 | FR | Market and bank news, the best topic match. Feed has a raw `&` in a title, so `ElementTree` fails (line 16). Count is from a copy with `&` escaped. Use only if T1.2's parser is lenient (or escapes bare `&`). |
| | `https://kapitalis.com/tunisie/category/economie/feed/` | checked OK | 10 of 10 | 2026-11-28 11:01 | FR | Kapitalis economy section. The old file only has the general Kapitalis feed. |
| | `https://africanmanager.com/feed/` | checked OK | 100 of 100 | 2026-11-28 10:50 | FR | Same feed as above, add once. |
| | `https://businessnews.com.tn/tag/bct/feed/` | checked OK, slow | 1 of 10 | 2026-11-26 09:44 | FR | WordPress tag feed. Exact BCT topic but about 2 items a week. Optional, with `min_hours: 72`. |
| | `https://africanmanager.com/?s=BCT&feed=rss2` | checked OK | 5 of 100 | 2026-11-27 12:32 | FR | Search feed. Not proposed: African Manager full feed already has these items. |
| Reuters: `site:reuters.com` | none | none | | | EN | Reuters stopped its public RSS in 2020. `https://www.reutersagency.com/feed/` answers 404. Keep the Google News entry (feed text only) or drop it. Other world and money feeds (BBC, Al Jazeera, France 24, Guardian) already carry most Reuters stories. |
| Anthropic: `site:anthropic.com/news` | none | none | | | EN | No feed: `https://www.anthropic.com/rss.xml` and `/news/rss.xml` answer 404, and the news page has no feed link. Keep the Google News entry (feed text only). Claude Code releases already have a direct Atom feed. |
| Business News: `site:businessnews.com.tn` | `https://businessnews.com.tn/feed/` | checked OK | 10 of 10 | 2026-11-28 18:21 | FR | Direct site feed. Only the 10 newest items, so it covers about 1 day. `/category/economie/feed/` answers 404. |
| TAP: `site:tap.info.tn` | none | none (unreachable) | | | FR, AR, EN | `www.tap.info.tn` (and `tap.info.tn`) timed out on every try: home page, `/fr/rss`, `/en`, plus a TCP test on port 443. Could be down or blocking. Whether a feed exists is unknown. Keep the Google News entry (feed text only) and check again later. |
| Daily life (FR): `(STEG OR SONEDE OR grève OR carburant OR prix) Tunisie` | `https://realites.com.tn/fr/feed/` | checked OK | 25 of 25 | 2026-11-28 19:46 | FR | General news, includes social and daily life. |
| | (already in the file) Webdo, Mosaïque FM FR, Business News | checked OK (Webdo) | Webdo 20 of 20 | 2026-11-28 12:04 | FR | Webdo carries UGTT strike news, prices and services. Mosaïque FR not rechecked (unchanged). |
| | `https://businessnews.com.tn/?s=STEG&feed=rss2` | checked OK, slow | 1 of 10 | 2026-11-27 11:02 | FR | Exact STEG topic but slow. Optional with `min_hours: 72`. Not in the snippet, to keep the list short. |
| Google News (FR): `Tunisie` | `https://realites.com.tn/fr/feed/` | checked OK | 25 of 25 | 2026-11-28 19:46 | FR | Same as above, add once. |
| | `https://news.gnet.tn/feed/` | checked OK | 10 of 10 | 2026-11-28 15:10 | FR | General news but many sport items. Optional. |
| | `https://www.leaders.com.tn/rss` | checked, slow | 1 of 20 | 2026-11-26 09:51 | FR | Mostly opinion and long articles. Optional with `min_hours: 72`. |
| | `https://www.tunisienumerique.com/feed/` | none | | | FR | Redirects to the HTML home page, no feed. |
| Google News (AR): `تونس` | `https://www.mosaiquefm.net/ar/rss` | checked OK | 40 of 40 | 2026-11-28 20:12 | AR | Mosaïque FM Arabic, national and regional news. |
| | `https://www.babnet.net/feed.php` | checked OK | 69 of 70 | 2026-11-28 20:25 | AR | Babnet, Arabic general news with TAP style dispatches. |
| | `https://www.alchourouk.com/rss` | checked OK | 10 of 10 | 2026-11-28 22:14 | AR | Newest date is in the future (feed says `+0000` but seems to be local time, maybe off by 1 to 2 hours). Only 10 items. Optional. |

Other feeds tried and rejected: `https://www.espacemanager.com/rss.xml` (410 Gone),
`https://businessnews.com.tn/category/economie/feed/` (404), `https://www.lapresse.tn/category/economie/feed/`
(connection refused, same as La Presse above).

## Proposed snippet for `examples/sources.tunisia.json`

These entries replace the 9 Google News entries. Field names follow the old file (`section`, `name`, `type`,
`limit`, `min_hours`, `url`). The three entries with no direct feed are kept as Google News sources, so they stay
"feed text only"; T1.2 can drop them instead. ilboursa is included but marked by name; remove it if the parser stays
strict.

```json
    {"section": "security", "name": "African Manager", "type": "rss", "limit": 15,
     "url": "https://africanmanager.com/feed/"},
    {"section": "security", "name": "Tekiano", "type": "rss", "limit": 8, "min_hours": 72,
     "url": "https://www.tekiano.com/feed/"},

    {"section": "money", "name": "ilboursa (needs lenient XML)", "type": "rss", "limit": 12,
     "url": "https://www.ilboursa.com/rss/actualites_bourse_tunisie"},
    {"section": "money", "name": "Kapitalis Économie", "type": "rss", "limit": 10,
     "url": "https://kapitalis.com/tunisie/category/economie/feed/"},
    {"section": "money", "name": "Business News BCT", "type": "rss", "limit": 3, "min_hours": 72,
     "url": "https://businessnews.com.tn/tag/bct/feed/"},
    {"section": "money", "name": "Reuters (Google News, feed text only)", "type": "rss", "limit": 15,
     "url": "https://news.google.com/rss/search?q=site:reuters.com+when:1d&hl=en-US&gl=US&ceid=US:en"},

    {"section": "stack", "name": "Anthropic (Google News, feed text only)", "type": "rss", "limit": 5, "min_hours": 72,
     "url": "https://news.google.com/rss/search?q=site:anthropic.com/news+when:3d&hl=en-US&gl=US&ceid=US:en"},

    {"section": "tunisia", "name": "Business News", "type": "rss", "limit": 10,
     "url": "https://businessnews.com.tn/feed/"},
    {"section": "tunisia", "name": "TAP (Google News, feed text only)", "type": "rss", "limit": 10,
     "url": "https://news.google.com/rss/search?q=site:tap.info.tn+when:1d&hl=fr&gl=TN&ceid=TN:fr"},
    {"section": "tunisia", "name": "Réalités", "type": "rss", "limit": 15,
     "url": "https://realites.com.tn/fr/feed/"},
    {"section": "tunisia", "name": "Mosaïque FM (AR)", "type": "rss", "limit": 20,
     "url": "https://www.mosaiquefm.net/ar/rss"},
    {"section": "tunisia", "name": "Babnet (AR)", "type": "rss", "limit": 15,
     "url": "https://www.babnet.net/feed.php"}
```

Notes for T1.2:

- African Manager is in `security` because it replaces the banks entry; it is an economy feed, so `money` also fits.
  Keep it in one section only, or it shows twice.
- The old banks entry was mostly about bank fraud and cyber attacks. No fresh Tunisian cyber-only feed exists, so this
  need now rests on the model reading African Manager, Tekiano and the general feeds, plus the world security feeds.
- Old Google News `limit` values were kept where the new feed is as busy (African Manager, Babnet, Mosaïque AR).
- Optional extras if the Tunisia section looks thin: Gnet (`https://news.gnet.tn/feed/`, many sport items), Leaders
  (`https://www.leaders.com.tn/rss`, slow, use `min_hours: 72`), Al Chourouk AR (`https://www.alchourouk.com/rss`,
  dates look off by 1 to 2 hours).
- Recheck La Presse and TAP before shipping the example. Both were unreachable on 2026-11-28.

## Outcome (T1.2)

`examples/sources.tunisia.json` now uses the snippet above, with two changes: ilboursa is left out (the feed
parser is strict `xml.etree.ElementTree` and has no lenient mode, so its raw `&` fails every fetch), and the Reddit
entries are in the new format (`"type": "reddit"`, `limit` 8 as in the old skill). Reuters, Anthropic and TAP stay
as Google News sources, "feed text only".

La Presse and TAP were not checked again in T1.2 (the task makes no live calls). Daly checks both before the
example is released.
