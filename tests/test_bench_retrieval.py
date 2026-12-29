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
