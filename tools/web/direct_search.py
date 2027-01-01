"""Small fixed-origin adapters for reference and scholarly search."""
from __future__ import annotations

import asyncio
import html
import re
import time
from urllib.parse import quote, unquote

import httpx

from . import relations, search_services

SOURCES = ("wikipedia", "wikidata", "crossref", "openalex", "archive", "openlibrary", "mwmbl")
_next_mwmbl = 0.0
_SCHOLARLY = re.compile(
    r"\b(doi|journal|paper|papers|publication|study|studies|research|trial|"
    r"meta-analysis|citation|arxiv|thesis|dissertation|monograph|proceedings|"
    r"preprint|university)\b", re.I)
_ARCHIVE = re.compile(
    r"\b(thesis|dissertation|archive|archived|manuscript|chronicle|monument|"
    r"historical|history|newspaper|magazine|pamphlet|census|almanac|catalogue|"
    r"catalog|proceedings)\b", re.I)
_BOOKS = re.compile(
    r"\b(novel|novelist|author|book|books|memoir|biography|autobiography|"
    r"isbn|publisher|anthology|playwright|poet)\b", re.I)


def _entity(query):
    text = query.strip()
    quoted = len(text) > 2 and text.startswith('"') and text.endswith('"')
    words = text.strip('"').split()
    if not 1 <= len(words) <= 5 or re.search(r'[?:|"]', text.strip('"')):
        return False
    if quoted or re.fullmatch(r"Q[1-9]\d*", text):
        return True
    if relations.kinds(text) or any(w.isdigit() for w in words):
        return False
    return words[0][0].isupper() and all(
        w[0].isupper() or w in {"de", "of", "the", "and", "van", "von", "&"} for w in words)


def sources(query, selected, mwmbl):
    if selected != "auto":
        return (selected,)
    general = ("mwmbl",) if mwmbl else ()
    if re.search(r"(?i)\b(site|filetype):", query):
        return general
    if _SCHOLARLY.search(query):
        extra = ("archive",) if _ARCHIVE.search(query) else ()
        return ("openalex", "crossref") + extra + general
    refs = ("wikipedia", "wikidata") if _entity(query) else ("wikipedia",)
    if _ARCHIVE.search(query):
        refs = refs + ("archive",)
    if _BOOKS.search(query):
        refs = refs + ("openlibrary",)
    return general + refs


def request(provider, query, limit):
    return {
        "mwmbl": ("https://api.mwmbl.org/api/v2/search/", {"q": query}),
        "wikipedia": ("https://en.wikipedia.org/w/rest.php/v1/search/page",
                      {"q": query, "limit": limit}),
        "wikidata": ("https://www.wikidata.org/w/api.php",
                     {"action": "wbsearchentities", "language": "en", "format": "json",
                      "search": query, "limit": limit}),
        "crossref": ("https://api.crossref.org/works",
                     {"query.bibliographic": query, "rows": limit,
                      "select": "title,DOI,container-title,published"}),
        "openalex": ("https://api.openalex.org/works",
                     {"search": query, "per_page": limit,
                      "select": "id,title,doi,publication_year,primary_location"}),
        "archive": ("https://archive.org/advancedsearch.php",
                    {"q": query, "fl[]": ["identifier", "title", "description", "creator", "year"],
                     "rows": limit, "output": "json"}),
        "openlibrary": ("https://openlibrary.org/search.json",
                        {"q": query, "limit": limit,
                         "fields": "key,title,author_name,first_publish_year,subject"}),
    }[provider]


def _canonical_url(url):
    return unquote(url.split("#", 1)[0]).rstrip("/")


def _row(provider, item):
    if provider == "mwmbl":
        return item["title"], item["url"], item.get("content")
    if provider == "wikipedia":
        desc = (item.get("description") or "").strip()
        excerpt = (item.get("excerpt") or "").strip()
        snippet = f"{desc} — {excerpt}" if desc and excerpt else (desc or excerpt)
        return (item["title"], "https://en.wikipedia.org/wiki/" + quote(item["key"], safe="/:_()-,'"),
                snippet)
    if provider == "wikidata":
        return item["label"], "https://www.wikidata.org/wiki/" + quote(item["id"]), item.get("description")
    if provider == "crossref":
        journal = (item.get("container-title") or [""])[0]
        year = item.get("published", {}).get("date-parts", [[""]])[0][0]
        return item["title"][0], "https://doi.org/" + quote(item["DOI"]), f"{journal} {year}"
    if provider == "archive":
        ident = item.get("identifier")
        title = item.get("title")
        if isinstance(title, list):
            title = title[0] if title else ""
        desc = item.get("description")
        if isinstance(desc, list):
            desc = " ".join(str(x) for x in desc[:2])
        creator = item.get("creator")
        if isinstance(creator, list):
            creator = ", ".join(str(x) for x in creator[:2])
        year = item.get("year") or ""
        parts = [str(p).strip() for p in (creator, year, desc) if p]
        return title, (f"https://archive.org/details/{quote(str(ident), safe='/:_-.,')}" if ident else ""), " — ".join(parts)
    if provider == "openlibrary":
        key = item.get("key")
        authors = ", ".join(str(a) for a in (item.get("author_name") or [])[:3])
        year = item.get("first_publish_year") or ""
        subjects = ", ".join(str(s) for s in (item.get("subject") or [])[:4])
        parts = [str(p).strip() for p in (authors, year, subjects) if p]
        return item.get("title"), (f"https://openlibrary.org{key}" if key else ""), " — ".join(parts)
    source = (item.get("primary_location") or {}).get("source") or {}
    return (item["title"], item.get("doi") or item["id"],
            f"{source.get('display_name', '')} {item.get('publication_year') or ''}")


def parse(provider, data):
    if provider == "crossref":
        items = data.get("message", {}).get("items")
    elif provider == "archive":
        items = data.get("response", {}).get("docs")
    elif provider == "openlibrary":
        items = data.get("docs")
    else:
        items = data.get({"wikipedia": "pages", "wikidata": "search"}.get(provider, "results"))
    from .search_fetch import _usable_search_url
    for item in items or ():
        try:
            title, url, text = _row(provider, item)
            if title and _usable_search_url(url):
                snippet = html.unescape(re.sub(r"<[^>]+>", "", str(text or "")))
                yield {"title": str(title)[:200], "url": url, "engine": provider,
                       "snippet": snippet.strip()[:300]}
        except (IndexError, KeyError, TypeError, AttributeError):
            continue


async def _pace_mwmbl():
    """Wait in order, leaving room for the HTTP call and ranking. Never reserve a cancelled slot."""
    global _next_mwmbl
    loop = asyncio.get_running_loop()
    budget = search_services.ACTIVE_SEARCH.get()
    lock = budget.state.mwmbl_queue if budget else asyncio.Lock()
    until = min(loop.time() + 4.5, budget.deadline - 2) if budget else loop.time() + 4.5
    try:
        async with asyncio.timeout_at(until):
            async with lock:
                while (delay := _next_mwmbl - time.monotonic()) > 0:
                    if loop.time() + delay >= until:
                        raise search_services.Deferred("Mwmbl queue full")
                    await asyncio.sleep(delay)
                if loop.time() >= until:
                    raise search_services.Deferred("Mwmbl deadline")
                _next_mwmbl = time.monotonic() + 1.05
    except TimeoutError:
        raise search_services.Deferred("Mwmbl queue full") from None


async def search(providers, query, limit, user_agent):
    async with httpx.AsyncClient(timeout=6, headers={"User-Agent": user_agent}) as client:
        async def fetch(provider):
            global _next_mwmbl
            if provider == "mwmbl":
                await _pace_mwmbl()
            url, params = request(provider, query, min(10, limit))
            async with asyncio.timeout(8):
                response = await client.get(url, params=params)
                if provider == "mwmbl" and response.status_code == 429:
                    _next_mwmbl = time.monotonic() + 60
                response.raise_for_status()
                return list(parse(provider, response.json()))[:limit]

        results = await asyncio.gather(*(search_services.reference(p, fetch) for p in providers),
                                       return_exceptions=True)
    if all(isinstance(result, Exception) for result in results):
        raise RuntimeError("direct search providers unavailable")
    hits = {}
    for result in results:
        if isinstance(result, list):
            for row in result:
                key = _canonical_url(row["url"])
                existing = hits.get(key)
                if existing is None or (existing.get("engine") == "mwmbl" and row.get("engine") == "wikipedia"):
                    hits[key] = row
    return list(hits.values())


_WORD = re.compile(r"[^\W_]+")
QUERY_NOISE = frozenset(
    "what where when which with about this that their from born after before between "
    "into year years were have they and the who how for search find".split())


class Relevance:
    """Compare title and snippet evidence against the original query, even on retry."""

    def __init__(self, query):
        plain = re.sub(r"(?i)\b(?:site|filetype):\S+", "", query)
        self.tokens = {}
        for word in _WORD.findall(plain):
            key = word.casefold()
            if (len(key) >= 3 and key not in QUERY_NOISE) or (len(key) >= 2 and word.isupper()):
                self.tokens.setdefault(key, word)
        self.terms = set(self.tokens)
        self.words = {key for key in self.terms if key.isalpha() and len(key) >= 3}
        self.anchors = {key for key, word in self.tokens.items()
                        if any(c.isdigit() for c in word) or word[0].isupper()}
        self.query = query

    def supported(self, matched, probability):
        """Long queries need multiple clues even if the model is very confident."""
        size = len(self.terms)
        if size < 5:
            return True
        count = len(matched)
        # Dates and short acronyms often co-occur in unrelated timelines.
        # Require context for partial matches unless the reranker is confident.
        if (probability is None or probability < 0.5) and len(self.words) >= 3:
            if len(self.words & matched) < 2:
                return False
        if probability is not None and probability < 0.2:
            return count >= min(6, (size + 1) // 2)
        return count >= min(4, (size + 2) // 3)

    def overlap(self, row):
        text = f"{row.get('title', '')} {row.get('snippet', '')}"
        return self.terms.intersection(_WORD.findall(text.casefold()))

    def score(self, row, probabilities):
        # Coverage separates saturated reranker scores without overriding
        # a meaningful semantic reranker margin.
        matched = self.overlap(row)
        coverage = (len(matched) + len(matched & self.anchors)) / max(1, len(self.terms) + len(self.anchors))
        if probabilities:
            return row["rerank_score"] + 0.25 * coverage
        return coverage

    def narrower(self, rows):
        """Refocus a broad query on missing details without inventing keywords."""
        if not (5 if rows else 4) <= len(self.terms) <= 24 or re.search(
                r'["“”:()|+*]|(?:^|\s)-|\b(?:OR|AND|NOT)\b', self.query):
            return None
        overlaps = [self.overlap(row) for row in rows]
        if any(len(hit) * 2 >= len(self.terms) and self.supported(hit, None) for hit in overlaps):
            return None
        # Leave ambiguous timelines to the date-aware fallback below.
        relation = None if sum(k.isdigit() for k in self.terms) > 1 else relations.relationship(self.query)
        if relation and set(_WORD.findall(relation[1].casefold())) < set(_WORD.findall(self.query.casefold())):
            return relation[1]
        missing = self.terms.difference(*overlaps)
        keys = list(self.tokens)
        # Preserve a phrase instead of combining isolated high-scoring words.
        # A complete miss benefits from a single short phrase. Keep four
        # terms when partial hits already identify a plausible subject.
        width = 4 if rows else 3
        windows = [keys[i:i + width] for i in range(len(keys) - width + 1)]

        def priority(window):
            names = sum(key in self.anchors and key.isalpha() and len(key) >= 3 for key in window)
            context = sum(key in self.words for key in window)
            # A pair of dates rarely identifies the subject. Prefer a phrase
            # with an entity, or retain the original subject on a tie.
            return (context >= width - 1, names, keys[0] in window,
                    len(missing.intersection(window)), len(self.anchors.intersection(window)))

        best = max(windows, key=priority)
        if sum(key in self.words for key in best) < 2:
            return None
        return " ".join(self.tokens[key] for key in best)


def compact_miss(query):
    """Pick one short, ordered clue for a public no-hit retry without new terms."""
    if re.search(r'[:()|+*]|(?:^|\s)-|\bNOT\b', query):
        return None
    plain = re.sub(r'["“”]|\b(?:OR|AND)\b', ' ', query)
    relevance = Relevance(plain)
    if not 6 <= len(relevance.terms) <= 32:
        return None
    # Keep names intact, including short initials. Prefer a name paired with
    # a role over an arbitrary sequence of places or speculative dates.
    tokens = [w for w in plain.split() if len(w) >= 2 and w.casefold() not in QUERY_NOISE
              and any(c.isalpha() for c in w)]
    if len(tokens) < 4:
        return None

    def score(window):
        names = sum(w[0].isupper() for w in window)
        actions = bool(relations.kinds(" ".join(window)))
        return (names > 0 and actions, min(names, 2), actions, sum(len(w) >= 6 for w in window))

    windows = [tokens[i:i + 3] for i in range(len(tokens) - 2)]
    best = max(windows, key=score)
    return " ".join(best) if len(set(best)) >= 2 else None
