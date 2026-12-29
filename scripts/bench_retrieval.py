"""Run with python -m scripts.bench_retrieval. Sends only public fixture queries."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from urllib.parse import unquote

from runtime.tool_base import ToolContext
from tools.web.search_fetch import WebSearch

FIXTURE = Path(__file__).with_name("retrieval_queries.json")


def key(url):
    return unquote(url.split("#", 1)[0]).rstrip("/").replace(" ", "_")


async def measure(cases, *, rerank=False, mwmbl=False):
    """One direct-only search per query. Labels never enter the search context."""
    if not cases or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("Expected a nonempty fixture with unique ids")
    web = dict(direct_search=True, research_relevance=True, mwmbl_enabled=mwmbl,
               searxng_enabled=False, ddg_enabled=False, tavily_enabled=False, browser_search=False)
    rag = {"rerank_url": "http://127.0.0.1:8096/v1/rerank"} if rerank else {}
    ctx = ToolContext("retrieval", {"tools": {"web": web, "rag": rag}}, None)
    rows = []
    for case in cases:
        targets = {key(url) for url in case["urls"]}
        if not targets or not case["query"].strip():
            raise ValueError("Each query needs at least one target URL")
        result = await WebSearch().execute({"query": case["query"], "max_results": 5}, ctx)
        hits = (result.result or [])[:5]
        urls = [hit["url"] for hit in hits]
        rank = next((i for i, url in enumerate(urls, 1) if key(url) in targets), None)
        unavailable = result.status != "ok" and not (result.error or "").startswith("No relevant results")
        rows.append(dict(id=case["id"], rank=rank, urls=urls, unavailable=unavailable,
                         reranked=any("rerank_score" in hit for hit in hits)))
    valid = [row for row in rows if not row["unavailable"]]
    ranks = [r["rank"] for r in valid if r["rank"]]
    return dict(mwmbl=mwmbl, requested_rerank=rerank, queries=len(rows), valid=len(valid),
                hit_at_5=len(ranks) / len(valid) if valid else None,
                mrr_at_5=sum(1 / rank for rank in ranks) / len(valid) if valid else None,
                empty=sum(not row["urls"] for row in valid), results=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=FIXTURE, help="Public queries only")
    parser.add_argument("--rerank", action="store_true", help="Request the local reranker on port 8096")
    parser.add_argument("--mwmbl", action="store_true", help="Include Mwmbl alongside reference indexes")
    args = parser.parse_args()
    cases = json.loads(args.fixture.read_text(encoding="utf-8"))
    report = asyncio.run(measure(cases, rerank=args.rerank, mwmbl=args.mwmbl))
    print(json.dumps(report, indent=2))
    return int(report["valid"] != report["queries"])


if __name__ == "__main__":
    raise SystemExit(main())
