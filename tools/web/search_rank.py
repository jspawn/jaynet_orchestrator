"""Bounded, optional semantic ranking for SearXNG using a local RAG reranker."""
from __future__ import annotations

import asyncio
import ipaddress
import math

import httpx

from .quality import query_echo

POOL = 25


def local_endpoint(config: dict) -> str | None:
    tools = config.get("tools") or {}
    if not (tools.get("web") or {}).get("local_rerank", True):
        return None
    raw = (tools.get("rag") or {}).get("rerank_url")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        url = httpx.URL(raw)
        if (url.scheme in ("http", "https") and not url.userinfo
                and ipaddress.ip_address(url.host).is_loopback):
            return str(url)
    except (ValueError, httpx.InvalidURL):
        pass
    return None


def _scores(data, size):
    # Only trust complete permutations. Partial responses must not drop hits.
    if not isinstance(data, dict):
        return None
    results = data.get("results") or data.get("data")
    if not isinstance(results, list) or len(results) != size:
        return None
    scores = {}
    for item in results:
        if not isinstance(item, dict):
            return None
        idx = item.get("index")
        score = item.get("relevance_score", item.get("score"))
        if (type(idx) is not int or not 0 <= idx < size or idx in scores
                or type(score) not in (float, int) or not math.isfinite(score)):
            return None
        scores[idx] = score
    return scores


async def rerank(endpoint, model, query, rows, *, research):
    """Keep server order on ties. Return None for lexical fallback."""
    pool = [r for r in rows if not research or not query_echo(r["url"])][:POOL]
    if not pool:
        return []
    payload = {"model": model, "query": query[:1000],
               "documents": [f"{r['title']} {r['snippet']}" for r in pool]}
    try:
        async with asyncio.timeout(6), httpx.AsyncClient(
                timeout=5, trust_env=False, follow_redirects=False) as client:
            response = await client.post(endpoint, json=payload)
            response.raise_for_status()
            scores = _scores(response.json(), len(pool))
    except (TimeoutError, httpx.HTTPError, ValueError, OverflowError):
        return None
    if scores is None:
        return None
    # Qwen frequently returns a cluster of scores above .99. Retain the
    # original metasearch order inside each one-percentage-point band.
    bounded = all(0 <= value <= 1 for value in scores.values())

    def order(i):
        return -min(99, int(scores[i] * 100)) if bounded else -scores[i]

    return [{**pool[i], "rerank_score": scores[i]} for i in sorted(range(len(pool)), key=order)]
