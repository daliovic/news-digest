"""Group the items of a run into stories, in code (architecture 3.4, the cluster step).

No model and no embeddings: two items are the same story when

1. their links have the same canonical URL (`urls.canonical_url`, on the item URL, so a Reddit or Hacker News
   post that links an article joins the feed item of that article; an item without a URL never matches by URL),
   or
2. their titles are close (`similar`): after `title_words` (lowercase words, punctuation and a small list of
   English, French and Arabic stop words and Hacker News prefixes removed; a number such as "9.1", "5,6" (made
   "5.6", so a French decimal comma never gives two one digit words), "2,300" (an English thousands comma: made
   "2300", but "5,700 dinars" is 5.7: Tunisian prices have 3 decimals) or "CVE-2026-1234" is one word, and a one
   digit number such as the "3" of "Nano Banana 3" is kept; a word of at least PLURAL_MIN letters that ends in a
   Latin "s" (not "ss") loses it, so "claims" and "claim" or "réserves" and "réserve" match), they share at
   least MIN_SHARED words, and
   - when the shorter title has at most SHORT_TITLE_EXACT words, all its words are in the longer one ("Apple
     releases iOS update" and "Apple releases macOS update" are two stories);
   - when it has at most SHORT_TITLE words, all of them but one are ("Tunisia central bank cuts key rate to 7%"
     and "Tunisia's central bank lowers key interest rate to 7%" are one story; two same-day headlines on one
     decision, such as "raises" and "keeps" the rate, are one event too);
   - else at least OVERLAP of the shorter title is in the longer one, or the Jaccard index is at least JACCARD.
   When both titles have numbers and none match ("version 9.1" and "version 9.2", "5,6 %" and "6,5 %"), they are
   different stories. A whole number matches an amount with the same whole part ("31 milliards" and "31,1
   milliards", "$31 billion" and "$31.1 billion"), but not a decimal that is not an amount, which is often a
   version ("Python 3" and "Python 3.14" are two stories; `_number` says which decimals are amounts).

An item joins a cluster by URL, or by title when its title is close both to an item of the cluster and to the
cluster's first item, so a chain of titles that each look like the next one does not become one story.

Each cluster (`Cluster`) has an id ("c1", "c2", ... in the order of its first item in raw.json), the refs of its
items, a title (`primary`: the first item that is neither a Reddit post nor a Google News item, else the first
item), the titles of all its items, its sources (`source_names`), the canonical URLs, the area (the section of the
`primary` item when it is a configured area id, else None: a broad feed such as a Google News search in the money
section says little about the other stories it carries) and the newest time.

`source_names`: the outlet (or source) of each item, then the `also_in` sources of the fetch dedupe, once per
outlet: names that differ only in case, accents or punctuation ("Mosaïque FM" and "Mosaique FM") count once. The
`also_in` names of a Google News item are left out: they are other Google News feeds that carried the same
article, not other outlets.

`drop_shown` uses the stories shown in the last runs (`ShownStory`, from `history.shown_stories`), with the source
titles of their items (any language) next to the headline the digest showed (often in another language):

- a cluster is dropped when one of its URLs was shown, or when each of its item titles has the same words
  (`title_words`) as a source title of a shown story and those titles have at least DROP_MIN_WORDS words (the
  same article again, from another link). A short title ("Coupure d'eau à Tunis") or a cluster with another,
  new title is only marked `shown` (below): a recurring title can be a new event, so the rank step decides;
- a kept cluster whose item titles are the same as, or near, a shown story's source titles or headline gets that
  earlier headline in `shown` (the story that shares the most words): it may be a follow-up, so the rank step
  decides, and its line says `"shown": "<earlier headline>"` so the model can see what is new. "Near" (`near_shown`) is
  looser than rule 2, because a mark drops nothing: at least MIN_SHARED shared words that are at least
  SHOWN_OVERLAP of the shorter title, with the number rule of rule 2. Two outlets rarely word one story the same
  way ("Devises : 86 jours d'importation en réserve" and "Réserves en devises : la Tunisie passe sous le seuil
  des trois mois d'importations" share 3 of 5 words).
"""

import datetime as dt
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from news_digest.pipeline.urls import canonical_url

MIN_SHARED = 3  # words two titles must share to match by title
SHORT_TITLE_EXACT = 4  # a title of at most this many words matches only when all its words are in the other title
SHORT_TITLE = 6  # up to this many words, all of them but one must be in the other title
JACCARD = 0.5  # shared words / all words of both titles (longer titles)
OVERLAP = 0.8  # shared words / words of the shorter title (longer titles)
SHOWN_OVERLAP = 0.5  # `near_shown`: shared words / words of the shorter title
PLURAL_MIN = 4  # a Latin word of at least this many letters loses a final "s" (not "ss")
# Numbers are one word first: an English number with thousands commas ("2,300", "1,250,000.5": a comma followed by
# exactly 3 digits and no more), then a number with points or commas ("5,6", "9.1", "3.14.1"), then "cve-2026-1234"
# and "e-mail" stay one word.
THOUSANDS = re.compile(r"\d{1,3}(?:,\d{3})+(?!\d)(?:\.\d+)?")
WORD = re.compile(THOUSANDS.pattern + r"|\d+(?:[.,]\d+)+|\w+(?:[.\-]\w+)*", re.UNICODE)
DECIMAL = re.compile(r"\d+(?:[.,]\d+)+")
AMOUNT = re.compile(r"\d+,\d+")  # one decimal comma: a French amount ("31,1 milliards", "5,6 %")
POINT_DECIMAL = re.compile(r"(\d+)\.\d+")  # one point: an amount or a version ("31.1 billion", "Python 3.14")
DINAR_PRICE = re.compile(r"\d{1,3},\d{3}")  # "5,700 dinars": Tunisian prices have 3 decimals, not thousands
NEXT_WORD = re.compile(r"\s*(%|\w+)")
# The word after a number that makes it an amount. Dinar prices are written with 3 decimals after a comma.
DINAR_UNITS = frozenset({"dinar", "dinars", "dt", "tnd", "millime", "millimes", "دينار", "دنانير", "مليم"})
AMOUNT_UNITS = DINAR_UNITS | frozenset(
    {"%", "percent", "pct", "billion", "billions", "bn", "million", "millions", "mn", "trillion", "milliard"}
    | {"milliards", "mrd", "thousand", "mille", "dollar", "dollars", "usd", "euro", "euros", "eur"}
)
CURRENCY_SIGNS = "$€£"
DROP_MIN_WORDS = 5  # a title repeat drops a story only when the title has at least this many words (else: mark)
NOT_NAME = re.compile(r"[^a-z0-9]+")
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
    """A story shown in an earlier run: its canonical URLs, the headline the digest showed and the titles of the
    items it linked (from that run's raw.json)."""

    run_id: str
    urls: frozenset[str]
    headline: str
    titles: tuple[str, ...] = ()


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
    titles: list[str] = field(default_factory=list)  # the titles of all its items, in item order, without repeats
    shown: str = ""  # the closest earlier headline when the title is close to one (`drop_shown`): maybe a follow-up

    def line(self) -> dict:
        """The compact line the rank task gets: no URL, no description. `shown` only when it is set."""
        line = {"id": self.id, "title": self.title, "area": self.area, "source": self.sources[0]}
        line["sources"] = len(self.sources)
        return line | ({"shown": self.shown} if self.shown else {})


class Amount(str):
    """A decimal that is an amount, which matches its whole part ("31 milliards" and "31,1 milliards", "$31 billion"
    and "$31.1 billion", see `_same_number`). It is equal to the same text, so "5,6" and "5.6" are still one shared
    word. A decimal that is not an amount ("Python 3.14": one digit before the point and no unit) is often a
    version, and never matches a whole number ("Python 3" and "Python 3.14" are different stories)."""


def title_words(title: str) -> frozenset[str]:
    """The words of a title that can tell two stories apart: lowercase (NFKC), no stop words, no one letter word
    (a one digit number stays), a final "s" off a long Latin word, numbers as one word (`_number`)."""
    text = unicodedata.normalize("NFKC", title).casefold()
    words = set()
    for m in WORD.finditer(text):
        w = m[0]
        if (len(w) == 1 and not w.isdigit()) or w in STOP_WORDS:
            continue
        if DECIMAL.fullmatch(w):
            unit = NEXT_WORD.match(text, m.end())
            sign = m.start() > 0 and text[m.start() - 1] in CURRENCY_SIGNS
            words.add(_number(w, unit[1] if unit else "", sign))
        else:
            words.add(_singular(w))
    return frozenset(words)


def _number(word: str, unit: str = "", sign: bool = False) -> str:
    """A number as one word. "2,300" is 2300 (thousands commas), but "5,700 dinars" is the amount 5.7 (Tunisian
    prices have 3 decimals). "31,1" is the amount 31.1. A decimal with a point is an amount when a unit follows
    ("31.1 billion", "5.6%"), a currency sign is before it ("$1.5"), or its whole part has 2 or more digits
    ("31.1"); else it stays as it is ("9.1", "3.14", "3.14.1": versions)."""
    if DINAR_PRICE.fullmatch(word) and unit in DINAR_UNITS:
        return _amount(word.replace(",", "."))
    if THOUSANDS.fullmatch(word):
        return word.replace(",", "")
    if AMOUNT.fullmatch(word):
        return _amount(word.replace(",", "."))
    point = POINT_DECIMAL.fullmatch(word)
    if point and (unit in AMOUNT_UNITS or sign or len(point[1]) >= 2):
        return _amount(word)
    return word.replace(",", ".")


def _amount(number: str) -> str:
    """An `Amount` without trailing zeros ("5.700" is 5.7); a whole number when nothing is left ("5.000" is 5)."""
    whole, fraction = number.split(".")
    fraction = fraction.rstrip("0")
    return Amount(f"{whole}.{fraction}") if fraction else whole


def _singular(word: str) -> str:
    if len(word) >= PLURAL_MIN and word.endswith("s") and not word.endswith("ss") and word.isalpha():
        return word[:-1]
    return word


def similar(a: frozenset[str], b: frozenset[str]) -> bool:
    """Rule 2 of the module docstring."""
    shared = len(a & b)
    if shared < MIN_SHARED:
        return False
    if _numbers_differ(a, b):
        return False
    shorter = min(len(a), len(b))
    if shorter <= SHORT_TITLE_EXACT:
        return shared == shorter
    if shorter <= SHORT_TITLE:
        return shared >= shorter - 1
    return shared / shorter >= OVERLAP or shared / len(a | b) >= JACCARD


def _numbers_differ(a: frozenset[str], b: frozenset[str]) -> bool:
    """Both titles have numbers and none of them match (`_same_number`): "9.1" and "9.2" differ, "31" and "31,1
    milliards" match, "Python 3" and "Python 3.14" differ."""
    numbers_a, numbers_b = {w for w in a if _has_digit(w)}, {w for w in b if _has_digit(w)}
    if not numbers_a or not numbers_b:
        return False
    return not any(_same_number(x, y) for x in numbers_a for y in numbers_b)


def _same_number(x: str, y: str) -> bool:
    """Equal, or a whole number and an amount (`Amount`) with that whole part. A number with a point never matches
    a whole number: "3" and "3.14" are often two versions."""
    if x == y:
        return True
    whole, other = (x, y) if x.isdigit() else (y, x)
    return whole.isdigit() and isinstance(other, Amount) and other.split(".")[0] == whole


def near_shown(a: frozenset[str], b: frozenset[str]) -> bool:
    """A title near a shown title (module docstring, `drop_shown`): looser than `similar`, only to mark."""
    shared = len(a & b)
    if shared < MIN_SHARED:
        return False
    if _numbers_differ(a, b):
        return False
    return shared / min(len(a), len(b)) >= SHOWN_OVERLAP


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
    """(kept, dropped), by the rules of the module docstring. `shown` is newest run first, so on a tie the newest
    earlier story names the follow-up."""
    urls = {u for s in shown for u in s.urls}
    same = {w for s in shown for t in s.titles if len(w := title_words(t)) >= DROP_MIN_WORDS}
    earlier = [(s.headline, [title_words(t) for t in (*s.titles, s.headline) if t]) for s in shown]
    kept, dropped = [], []
    for c in clusters:
        words = [w for w in (title_words(t) for t in c.titles or [c.title]) if w]
        if any(u in urls for u in c.urls) or (words and all(w in same for w in words)):
            dropped.append(c)
            continue
        best, best_shared = "", 0
        for headline, shown_words in earlier:
            shared = max((len(w & h) for w in words for h in shown_words if w == h or near_shown(w, h)), default=0)
            if shared > best_shared:
                best, best_shared = headline, shared
        c.shown = best
        kept.append(c)
    return kept, dropped


def merge_clusters(main: Cluster, others: Sequence[Cluster]) -> Cluster:
    """`main` with the items of `others` (the same story, as the rank step says): their refs, titles, sources and
    URLs are added after its own, and the newest time is kept. The id, title, primary item and area stay."""
    out = Cluster(
        id=main.id,
        refs=list(main.refs),
        title=main.title,
        primary=main.primary,
        sources=list(main.sources),
        urls=list(main.urls),
        area=main.area,
        published=main.published,
        titles=list(main.titles),
        shown=main.shown,
    )
    keys = {_name_key(n) for n in out.sources}
    for other in others:
        out.refs += [r for r in other.refs if r not in out.refs]
        out.titles += [t for t in other.titles if t not in out.titles]
        out.urls += [u for u in other.urls if u not in out.urls]
        for name in other.sources:
            if _name_key(name) not in keys:
                keys.add(_name_key(name))
                out.sources.append(name)
        if _time_key(other.published) > _time_key(out.published):
            out.published = other.published
    return out


def source_names(items: Sequence[Mapping]) -> list[str]:
    """The source names of a story's items, once per outlet (module docstring)."""
    names: list[str] = []
    keys: set[str] = set()
    for item in items:
        also = [] if _is_gnews(item) else [str(n) for n in item.get("also_in") or []]
        for name in [_source(item), *also]:
            key = _name_key(name)
            if key and key not in keys:
                keys.add(key)
                names.append(name)
    return names


def _cluster(cid: str, items: list[Mapping], areas: set[str]) -> Cluster:
    main = next((i for i in items if not _is_forum_or_gnews(i)), items[0])
    sources = source_names([main, *items])
    titles: list[str] = []
    for item in items:
        title = str(item.get("title") or "")
        if title and title not in titles:
            titles.append(title)
    urls: list[str] = []
    for item in items:
        url = _url(item)
        if url and url not in urls:
            urls.append(url)
    area = main.get("section") if main.get("section") in areas else None
    times = sorted((str(i["published"]) for i in items if i.get("published")), key=_time_key)
    return Cluster(
        id=cid,
        refs=[str(i["ref"]) for i in items],
        title=str(main.get("title") or ""),
        primary=str(main["ref"]),
        sources=sources,
        urls=urls,
        area=area,
        published=times[-1] if times else "",
        titles=titles,
    )


def _url(item: Mapping) -> str:
    """The canonical URL of an item, or "" when it has none (an empty URL would give "/" and join every such item)."""
    url = str(item.get("url") or "").strip()
    return canonical_url(url) if url else ""


def _has_digit(word: str) -> bool:
    return any(ch.isdigit() for ch in word)


def _source(item: Mapping) -> str:
    return str(item.get("outlet") or item.get("source") or "")


def _name_key(name: str) -> str:
    """A source name without case, accents and punctuation: "Mosaïque FM" and "mosaique-fm" are one outlet."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").lower()
    return NOT_NAME.sub("", ascii_name) or name.strip().casefold()


def _time_key(iso: str) -> float:
    try:
        return dt.datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return 0.0


def _is_gnews(item: Mapping) -> bool:
    return bool(item.get("via_google_news")) or "news.google.com" in str(item.get("url") or "")


def _is_forum_or_gnews(item: Mapping) -> bool:
    return str(item.get("ref", "")).startswith("r") or _is_gnews(item)
