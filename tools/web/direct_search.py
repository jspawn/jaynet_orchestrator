"""Small fixed-origin adapters for reference and scholarly search."""
from __future__ import annotations

import asyncio
import html
import re
import time
from urllib.parse import quote

import httpx

from . import search_services

SOURCES = ("wikipedia", "wikidata", "crossref", "openalex", "mwmbl")
_next_mwmbl = 0.0
_SCHOLARLY = re.compile(r"\b(doi|journal|paper|papers|publication|study|studies|research|trial|meta-analysis|citation|arxiv)\b", re.I)


def sources(query, selected, mwmbl):
    if selected != "auto":
        return (selected,)
    general = ("mwmbl",) if mwmbl else ()
    if re.search(r"(?i)\b(site|filetype):", query):
        return general
    if _SCHOLARLY.search(query):
        return ("openalex", "crossref") + general
    return general + ("wikipedia", "wikidata")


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
    }[provider]


def _row(provider, item):
    if provider == "mwmbl":
        return item["title"], item["url"], item.get("content")
    if provider == "wikipedia":
        return (item["title"], "https://en.wikipedia.org/wiki/" + quote(item["key"]),
                item.get("excerpt") or item.get("description"))
    if provider == "wikidata":
        return item["label"], "https://www.wikidata.org/wiki/" + quote(item["id"]), item.get("description")
    if provider == "crossref":
        journal = (item.get("container-title") or [""])[0]
        year = item.get("published", {}).get("date-parts", [[""]])[0][0]
        return item["title"][0], "https://doi.org/" + quote(item["DOI"]), f"{journal} {year}"
    source = (item.get("primary_location") or {}).get("source") or {}
    return (item["title"], item.get("doi") or item["id"],
            f"{source.get('display_name', '')} {item.get('publication_year') or ''}")


def parse(provider, data):
    if provider == "crossref":
        items = data.get("message", {}).get("items")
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


async def search(providers, query, limit, user_agent):
    async with httpx.AsyncClient(timeout=6, headers={"User-Agent": user_agent}) as client:
        async def fetch(provider):
            global _next_mwmbl
            if provider == "mwmbl":
                # Reserve before yielding. Queue one quick retry, bound swarm delays.
                now = time.monotonic()
                slot = max(now, _next_mwmbl)
                if slot - now > 1.1:
                    raise RuntimeError("Mwmbl busy")
                _next_mwmbl = slot + 1.05
                if slot > now:
                    await asyncio.sleep(slot - now)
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
                hits.setdefault(row["url"], row)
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
        # Coverage separates saturated reranker scores. Names and years get
        # extra weight but never serve as a veto on their own.
        matched = self.overlap(row)
        coverage = (len(matched) + len(matched & self.anchors)) / max(1, len(self.terms) + len(self.anchors))
        return coverage + (row["rerank_score"] if probabilities else 0)

    def narrower(self, rows):
        """Refocus a broad query on missing details without inventing keywords."""
        if not (5 if rows else 4) <= len(self.terms) <= 24 or re.search(
                r'["“”:()|+*]|(?:^|\s)-|\b(?:OR|AND|NOT)\b', self.query):
            return None
        overlaps = [self.overlap(row) for row in rows]
        if any(len(hit) * 2 >= len(self.terms) and self.supported(hit, None) for hit in overlaps):
            return None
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
