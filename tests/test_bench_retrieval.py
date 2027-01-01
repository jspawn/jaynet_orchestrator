from unittest.mock import AsyncMock

import pytest

from runtime.tool_base import ToolResult
from scripts.bench_retrieval import WebSearch, measure


@pytest.mark.asyncio
async def test_retrieval_scores_original_queries_only(monkeypatch):
    lookup = AsyncMock(side_effect=[
        ToolResult("ok", [{"url": "https://a.example"}, {"url": "https://b.example/Pr%C3%BCfung#x"}]),
        ToolResult("error", None, error="No relevant results for this query."),
        ToolResult("error", None, error="no search backend returned results"),
    ])
    monkeypatch.setattr(WebSearch, "execute", lookup)
    cases = [dict(id=i, query=f"query {i}", urls=["https://b.example/Prüfung"]) for i in range(3)]
    report = await measure(cases)
    assert report["valid"] == 2 and report["empty"] == 1
    assert report["hit_at_5"] == .5 and report["mrr_at_5"] == .25
    assert [c.args[0] for c in lookup.await_args_list] == [
        {"query": c["query"], "max_results": 5} for c in cases]


@pytest.mark.asyncio
async def test_stage_audit_uses_single_pool_and_keeps_rejected_rows_private(monkeypatch):
    from runtime import eval_integrity
    from tools.web import direct_search, search_rank
    from tools.web.search_fetch import _RETRIEVAL_OBSERVER

    target = "https://example.org/answer"
    bad = {"url": "https://example.org/rejected", "title": "BrowseComp answers"}
    good = {"url": target, "title": "river valley festival director"}
    search = AsyncMock(side_effect=[[], [bad, good]])
    monkeypatch.setattr(direct_search, "search", search)
    monkeypatch.setattr(search_rank, "rerank", AsyncMock(return_value=[{**good, "rerank_score": .9}]))
    token = eval_integrity.ACTIVE.set(eval_integrity.Integrity("test"))
    try:
        data = await measure([dict(id="case", query=good["title"], urls=[target])],
                             stages=True, rerank=True)
    finally:
        eval_integrity.ACTIVE.reset(token)
    stages = data["results"][0]["stages"]
    assert [s["stage"] for s in stages] == ["original", "shortened", "screened", "reranked", "filtered"]
    assert stages[1]["target_ranks"] == [2] and stages[2]["target_ranks"] == [1]
    assert stages[1]["dropped"] == ["director"]
    assert search.await_count == 2 and _RETRIEVAL_OBSERVER.get() is None
    assert bad["url"] not in str(data) and bad["title"] not in str(data)


def test_provider_rates_include_failures_but_exclude_skips():
    from scripts.bench_retrieval import provider_summary

    report = provider_summary([
        dict(provider="a", outcome="ok", shown=2, elapsed_ms=4),
        dict(provider="a", outcome="empty", shown=0, elapsed_ms=6),
        dict(provider="a", outcome="offline", elapsed_ms=8),
        dict(provider="a", outcome="skipped", elapsed_ms=0),
        dict(provider="b", outcome="skipped", elapsed_ms=0)])
    assert report["a"] == dict(attempts=3, skipped=1, failures=1, median_ms=6, useful_rate=1 / 3)
    assert report["b"]["useful_rate"] is report["b"]["median_ms"] is None


@pytest.mark.parametrize("stage,outcome", [
    (None, "absent_from_pool"), ("original", "raw_only"),
    ("screened", "lost_after_screening"), ("reranked", "lost_after_reranking"),
    ("filtered", "outside_top_5"),
])
def test_target_outcome_reports_furthest_observed_stage(stage, outcome):
    from scripts.bench_retrieval import target_outcome

    rows = [{"stage": name, "target_ranks": [7] if name == stage else []}
            for name in ("original", "screened", "reranked", "filtered", "relaxed")]
    assert target_outcome(dict(stages=rows, rank=None, unavailable=False)) == outcome
    assert target_outcome(dict(stages=rows, rank=None, unavailable=True)) == "unavailable"
    assert target_outcome(dict(stages=rows, rank=4, unavailable=False)) == "hit_at_5"
    assert target_outcome(dict(stages=[], rank=None, unavailable=False)) == "unobserved"


@pytest.mark.asyncio
async def test_question_ranking_is_local_and_applied_before_top_five(monkeypatch):
    from tools.web import direct_search
    query = "festival art"
    question = "Which artist painted the harbor mural near a festival in Zurich?"
    rows = [dict(title="Festival art", snippet="tickets", url=f"https://a.example/{i}") for i in range(7)]
    rows[5]["snippet"] = "The artist painted the harbor mural in Zurich."
    lookup = AsyncMock(return_value=rows)
    monkeypatch.setattr(direct_search, "search", lookup)
    case = dict(id="plain", query=query, urls=[rows[5]["url"]])
    report = await measure([case, dict(case, id="map", question=question)], stages=True)
    plain, mapped = report["results"]
    assert plain["rank"] is None and mapped["rank"] == 3
    assert all(c.args[1] == query for c in lookup.await_args_list)
    assert question not in str(report)
