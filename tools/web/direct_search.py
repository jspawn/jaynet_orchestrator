"""Small fixed-origin adapters for reference and scholarly search."""
from __future__ import annotations

import asyncio
import html
import re
import time
from urllib.parse import quote

import httpx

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

        results = await asyncio.gather(*(fetch(p) for p in providers), return_exceptions=True)
    if all(isinstance(result, Exception) for result in results):
        raise RuntimeError("direct search providers unavailable")
    hits = {}
    for result in results:
        if isinstance(result, list):
            for row in result:
                hits.setdefault(row["url"], row)
    return list(hits.values())
