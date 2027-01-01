"""Run with python -m scripts.bench_retrieval. Sends only public fixture queries."""
from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median
from urllib.parse import unquote

from runtime.discovery import Discovery
from runtime.run_tree import RunTree
from runtime.tool_base import ToolContext
from tools.web.direct_search import Relevance
from tools.web.search_fetch import _RETRIEVAL_OBSERVER, WebSearch

FIXTURE = Path(__file__).with_name("retrieval_queries.json")


def key(url):
    return unquote(url.split("#", 1)[0]).rstrip("/").replace(" ", "_")


class Stages:
    """Keep target positions and counts only. Never export rejected results."""

    def __init__(self, query, targets):
        self.original = Relevance(query)
        self.targets = targets
        self.rows = []

    def __call__(self, name, query, hits):
        row = dict(stage=name, count=len(hits),
                   target_ranks=[i for i, hit in enumerate(hits, 1) if key(hit["url"]) in self.targets],
                   engines=dict(Counter(h.get("engine", "unknown") for h in hits)))
        if name in {"shortened", "relaxed"}:
            kept = Relevance(query).terms
            row.update(query=query, dropped=sorted(self.original.terms - kept),
                       dropped_anchors=sorted(self.original.anchors - kept))
        self.rows.append(row)


def target_outcome(row):
    """Deepest observed position of any labeled URL across attempts."""
    if row["unavailable"]:
        return "unavailable"
    if row["rank"]:
        return "hit_at_5"
    seen = {s["stage"] for s in row["stages"] if s["target_ranks"]}
    if "filtered" in seen:
        return "outside_top_5"
    if "reranked" in seen:
        return "lost_after_reranking"
    if "screened" in seen:
        return "lost_after_screening"
    if seen:
        return "raw_only"
    if any(s["stage"] in {"original", "shortened", "relaxed"} for s in row["stages"]):
        return "absent_from_pool"
    return "unobserved"


def provider_summary(attempts):
    """Count actual attempts only. Direct aggregates its parallel reference sources."""
    groups = defaultdict(list)
    for row in attempts:
        groups[row["provider"]].append(row)
    report = {}
    for name, records in groups.items():
        tried = [r for r in records if r["outcome"] != "skipped"]
        useful = sum(bool(r.get("shown")) for r in tried)
        report[name] = dict(attempts=len(tried), skipped=len(records) - len(tried),
                            failures=sum(r["outcome"] not in {"ok", "empty"} for r in tried),
                            median_ms=median(r["elapsed_ms"] for r in tried) if tried else None,
                            useful_rate=useful / len(tried) if tried else None)
    return report


async def measure(cases, *, rerank=False, mwmbl=False, stages=False):
    """One direct-only search per query. Labels never enter the search context."""
    if not cases or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("Expected a nonempty fixture with unique ids")
    web = dict(direct_search=True, research_relevance=True, mwmbl_enabled=mwmbl,
               searxng_enabled=False, ddg_enabled=False, tavily_enabled=False, browser_search=False)
    rag = {"rerank_url": "http://127.0.0.1:8096/v1/rerank"} if rerank else {}
    config = {"tools": {"web": web, "rag": rag}}
    rows = []
    attempts = []
    for case in cases:
        tree = RunTree(config)
        if question := case.get("question"):
            tree.discovery = Discovery(question, {"web.search"}, public=True)
        ctx = ToolContext("retrieval", config, None, run_tree=tree)
        targets = {key(url) for url in case["urls"]}
        if not targets or not case["query"].strip():
            raise ValueError("Each query needs at least one target URL")
        audit = Stages(case["query"], targets) if stages else None
        token = _RETRIEVAL_OBSERVER.set(audit)
        try:
            result = await WebSearch().execute({"query": case["query"], "max_results": 5}, ctx)
        finally:
            _RETRIEVAL_OBSERVER.reset(token)
        attempts.extend(result.routing.get("search_providers", []))
        hits = (result.result or [])[:5]
        urls = [hit["url"] for hit in hits]
        rank = next((i for i, url in enumerate(urls, 1) if key(url) in targets), None)
        unavailable = result.status != "ok" and not (result.error or "").startswith("No relevant results")
        rows.append(dict(id=case["id"], rank=rank, urls=urls, unavailable=unavailable,
                         reranked=any("rerank_score" in hit for hit in hits)))
        if audit:
            rows[-1]["stages"] = audit.rows
            rows[-1]["target_outcome"] = target_outcome(rows[-1])
    valid = [row for row in rows if not row["unavailable"]]
    ranks = [r["rank"] for r in valid if r["rank"]]
    report = dict(
        providers=provider_summary(attempts), mwmbl=mwmbl, requested_rerank=rerank,
        queries=len(rows), valid=len(valid),
        hit_at_5=len(ranks) / len(valid) if valid else None,
        mrr_at_5=sum(1 / rank for rank in ranks) / len(valid) if valid else None,
        empty=sum(not row["urls"] for row in valid), results=rows)
    if stages:
        report["target_outcomes"] = dict(Counter(row["target_outcome"] for row in rows))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=FIXTURE, help="Public queries only")
    parser.add_argument("--rerank", action="store_true", help="Request the local reranker on port 8096")
    parser.add_argument("--mwmbl", action="store_true", help="Include Mwmbl alongside reference indexes")
    parser.add_argument("--stages", action="store_true", help="Show target positions and query changes")
    args = parser.parse_args()
    cases = json.loads(args.fixture.read_text(encoding="utf-8"))
    report = asyncio.run(measure(cases, rerank=args.rerank, mwmbl=args.mwmbl, stages=args.stages))
    print(json.dumps(report, indent=2))
    return int(report["valid"] != report["queries"])


if __name__ == "__main__":
    raise SystemExit(main())
