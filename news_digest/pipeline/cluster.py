"""Group the items of a run into stories, in code (the v2 flow, architecture 3.4 "Flow v2").

No model and no embeddings: two items are the same story when

1. their links have the same canonical URL (`urls.canonical_url`, on the item URL, so a Reddit or Hacker News
   post that links an article joins the feed item of that article; an item without a URL never matches by URL),
   or
2. their titles are close (`similar`): after `title_words` (lowercase words, punctuation and a small list of
   English, French and Arabic stop words and Hacker News prefixes removed; a number such as "9.1" or
   "CVE-2026-1234" is one word), they share at least MIN_SHARED words, and
   - when the shorter title has at most SHORT_TITLE_EXACT words, all its words are in the longer one ("Apple
     releases iOS update" and "Apple releases macOS update" are two stories);
   - when it has at most SHORT_TITLE words, all of them but one are ("Tunisia central bank cuts key rate to 7%"
     and "Tunisia's central bank lowers key interest rate to 7%" are one story; two same-day headlines on one
     decision, such as "raises" and "keeps" the rate, are one event too);
   - else at least OVERLAP of the shorter title is in the longer one, or the Jaccard index is at least JACCARD.
   When both titles have numbers and share none ("version 9.1" and "version 9.2"), they are different stories.

An item joins a cluster by URL, or by title when its title is close both to an item of the cluster and to the
cluster's first item, so a chain of titles that each look like the next one does not become one story.

Each cluster (`Cluster`) has an id ("c1", "c2", ... in the order of its first item in raw.json), the refs of its
items, a title (`primary`: the first item that is neither a Reddit post nor a Google News item, else the first
item), its sources (with the `also_in` sources of the fetch dedupe), the canonical URLs, the area (the section of
a source when it is a configured area id, else None) and the newest time.

`drop_shown` uses the stories shown in the last runs (`ShownStory`, from `history.shown_stories`): a cluster is
dropped when one of its URLs was shown. A cluster whose title is only close to a shown headline (rule 2, on the
cluster title) is kept with that earlier headline in `shown` (the closest one): it may be a follow-up, so the rank
step decides, and its line says `"shown": "<earlier headline>"` so the model can see what is new.
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from news_digest.pipeline.urls import canonical_url

MIN_SHARED = 3  # words two titles must share to match by title
SHORT_TITLE_EXACT = 4  # a title of at most this many words matches only when all its words are in the other title
SHORT_TITLE = 6  # up to this many words, all of them but one must be in the other title
JACCARD = 0.5  # shared words / all words of both titles (longer titles)
OVERLAP = 0.8  # shared words / words of the shorter title (longer titles)
WORD = re.compile(r"\w+(?:[.\-]\w+)*", re.UNICODE)  # "9.1", "cve-2026-1234" and "e-mail" stay one word
# Words that say nothing about the story: English, French and Arabic (the languages of the example sources), and
# the prefixes of Hacker News posts ("Show HN:", "Ask HN:", "Launch HN:").
STOP_TEXT = """
a an and are as at be by for from has have how in into is it its new of on or over says the this to up was what
when why will with after amid about than that their they you your not now more out off
le la les un une des du de d l et en au aux pour par sur dans avec est sont ce cette ces qui que qu se sa son ses
plus pas ne il elle ils elles on nous vous leur leurs
hn show ask launch tell
في من على إلى الى عن أن ان مع هذا هذه ذلك التي الذي الذين بعد قبل حول خلال بين كما لا ما هل قد
"""
STOP_WORDS = frozenset(STOP_TEXT.split())


@dataclass(frozen=True)
class ShownStory:
    """A story shown in an earlier run: its canonical URLs and its headline."""

    run_id: str
    urls: frozenset[str]
    headline: str


@dataclass
class Cluster:
    id: str
    refs: list[str]
    title: str
    primary: str  # the ref the title comes from
    sources: list[str]
    urls: list[str]  # canonical, in item order, without repeats
    area: str | None
    published: str  # the newest item time (ISO), or ""
    shown: str = ""  # the closest earlier headline when the title is close to one (`drop_shown`): maybe a follow-up

    def line(self) -> dict:
        """The compact line the rank task gets: no URL, no description. `shown` only when it is set."""
        line = {"id": self.id, "title": self.title, "area": self.area, "source": self.sources[0]}
        line["sources"] = len(self.sources)
        return line | ({"shown": self.shown} if self.shown else {})


def title_words(title: str) -> frozenset[str]:
    """The words of a title that can tell two stories apart: lowercase (NFKC), no stop words, no one letter word."""
    text = unicodedata.normalize("NFKC", title).casefold()
    return frozenset(w for w in WORD.findall(text) if len(w) > 1 and w not in STOP_WORDS)


def similar(a: frozenset[str], b: frozenset[str]) -> bool:
    """Rule 2 of the module docstring."""
    shared = len(a & b)
    if shared < MIN_SHARED:
        return False
    numbers_a, numbers_b = {w for w in a if _has_digit(w)}, {w for w in b if _has_digit(w)}
    if numbers_a and numbers_b and not numbers_a & numbers_b:
        return False
    shorter = min(len(a), len(b))
    if shorter <= SHORT_TITLE_EXACT:
        return shared == shorter
    if shorter <= SHORT_TITLE:
        return shared >= shorter - 1
    return shared / shorter >= OVERLAP or shared / len(a | b) >= JACCARD


def cluster_items(items: Sequence[Mapping], area_ids: Iterable[str]) -> list[Cluster]:
    """The clusters of the items of raw.json, in the order of their first item."""
    areas = set(area_ids)
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        a, b = find(i), find(j)
        if a != b:
            parent[max(a, b)] = min(a, b)  # the root is the first item, so clusters keep raw.json order

    by_url: dict[str, int] = {}
    words = [title_words(str(item.get("title") or "")) for item in items]
    for i, item in enumerate(items):
        url = _url(item)
        if url and url in by_url:
            union(i, by_url[url])
        elif url:
            by_url[url] = i
        for j in range(i):
            first = find(j)  # the first item of j's cluster
            if find(i) != first and similar(words[i], words[j]) and similar(words[i], words[first]):
                union(i, j)

    groups: dict[int, list[int]] = {}
    for i in range(len(items)):
        groups.setdefault(find(i), []).append(i)
    out = []
    for n, members in enumerate(sorted(groups.values(), key=lambda m: m[0]), start=1):
        out.append(_cluster(f"c{n}", [items[i] for i in members], areas))
    return out


def drop_shown(clusters: Sequence[Cluster], shown: Sequence[ShownStory]) -> tuple[list[Cluster], list[Cluster]]:
    """(kept, dropped): a cluster that shares a URL with a shown story is dropped; a kept cluster whose title is
    close to a shown headline gets that headline in `shown` (the one that shares the most words; the rank step
    keeps the story only when it adds something to it)."""
    urls = {u for s in shown for u in s.urls}
    headlines = [(title_words(s.headline), s.headline) for s in shown]
    kept, dropped = [], []
    for c in clusters:
        if any(u in urls for u in c.urls):
            dropped.append(c)
            continue
        words = title_words(c.title)
        close = [(len(words & h), text) for h, text in headlines if similar(words, h)]
        c.shown = max(close, key=lambda m: m[0])[1] if close else ""  # the first of a tie: the newest run
        kept.append(c)
    return kept, dropped


def _cluster(cid: str, items: list[Mapping], areas: set[str]) -> Cluster:
    main = next((i for i in items if not _is_forum_or_gnews(i)), items[0])
    sources: list[str] = []
    for item in [main, *items]:
        for name in [_source(item), *item.get("also_in", [])]:
            if name and name not in sources:
                sources.append(name)
    urls: list[str] = []
    for item in items:
        url = _url(item)
        if url and url not in urls:
            urls.append(url)
    area = next((s for s in [main.get("section"), *(i.get("section") for i in items)] if s in areas), None)
    times = [str(i["published"]) for i in items if i.get("published")]
    return Cluster(
        id=cid,
        refs=[str(i["ref"]) for i in items],
        title=str(main.get("title") or ""),
        primary=str(main["ref"]),
        sources=sources,
        urls=urls,
        area=area,
        published=max(times, default=""),
    )


def _url(item: Mapping) -> str:
    """The canonical URL of an item, or "" when it has none (an empty URL would give "/" and join every such item)."""
    url = str(item.get("url") or "").strip()
    return canonical_url(url) if url else ""


def _has_digit(word: str) -> bool:
    return any(ch.isdigit() for ch in word)


def _source(item: Mapping) -> str:
    return str(item.get("outlet") or item.get("source") or "")


def _is_forum_or_gnews(item: Mapping) -> bool:
    url = str(item.get("url") or "")
    return str(item.get("ref", "")).startswith("r") or bool(item.get("via_google_news")) or "news.google.com" in url
