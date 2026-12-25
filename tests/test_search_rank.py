"""SearXNG parsing, local-only ranking and public research filtering."""
from unittest.mock import AsyncMock

import httpx
import pytest

from runtime import eval_integrity
from runtime.tool_base import ToolContext
from tools.web import search_rank
from tools.web.search_fetch import WebSearch, _searx_rows

ENDPOINT = "http://127.0.0.1:8096/v1/rerank"


def context(*, url=ENDPOINT, research=True):
    return ToolContext("test", {"tools": {
        "web": {"search_endpoint": "http://search.example", "research_relevance": research,
                "tavily_enabled": False, "browser_search": False},
        "rag": {"rerank_url": url},
    }}, None)


def test_entity_summary_official_link_and_duplicate_article():
    url = "https://en.wikipedia.org/wiki/Example"
    data = {"infoboxes": [
        None, {"id": "javascript:fake", "infobox": "junk", "urls": 3},
        {"infobox": "Example", "id": url, "content": "An encyclopedia summary",
         "engine": "wikipedia", "urls": [
             {"official": True, "url": "https://example.org"},
             {"official": True, "url": "https://user:pass@example.org"},
             {"url": "https://unrelated.example"}]}],
        "results": [{"url": url + "#History", "title": "Example"},
                    {"url": "https://another.example", "title": "Another"}]}
    rows = _searx_rows(data, 3)
    assert [r["url"] for r in rows] == [url, "https://example.org", "https://another.example"]
    assert rows[0]["snippet"] == "An encyclopedia summary"
    assert rows[1]["snippet"] == ""
    assert _searx_rows(data, 1) == rows[:1]


@pytest.mark.parametrize("url", ["https://search.example", "http://192.168.1.3",
                                  "http://127.0.0.1.example.org", "http://localhost",
                                  "http://user@127.0.0.1", "file:///tmp/test", "http://[invalid"])
def test_only_numeric_loopback_is_allowed(url):
    assert search_rank.local_endpoint(context(url=url).config) is None


def test_numeric_loopback_and_explicit_disable():
    ctx = context(url="http://[::1]/v1/rerank")
    assert search_rank.local_endpoint(ctx.config) == "http://[::1]/v1/rerank"
    ctx.config["tools"]["web"]["local_rerank"] = False
    assert search_rank.local_endpoint(ctx.config) is None


def hit(i, title="museum"):
    return {"title": title, "url": f"https://example.org/{i}", "snippet": ""}


@pytest.mark.asyncio
async def test_rank_before_limit_screen_before_rank(monkeypatch):
    search = WebSearch()
    rows = [hit(1), hit(2), hit(3, "gallery")]
    rows[1]["url"] = "https://huggingface.co/datasets/example/observation-masking-eval-logs"
    backend = AsyncMock(return_value=rows)
    monkeypatch.setattr(search, "_search_searxng", backend)

    async def post(client, url, *, json):
        assert url == ENDPOINT
        assert not client.follow_redirects and not client.trust_env
        assert json["documents"] == ["museum ", "gallery "]
        return httpx.Response(200, request=httpx.Request("POST", url), json={"results": [
            {"index": 1, "relevance_score": 0.98}, {"index": 0, "relevance_score": 0.001}]})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    state = eval_integrity.Integrity("example")
    token = eval_integrity.ACTIVE.set(state)
    try:
        out = await search.execute({"query": "museum", "max_results": 1}, context())
    finally:
        eval_integrity.ACTIVE.reset(token)
    assert backend.await_args.args[2] == 25
    assert state.blocked["search_hits"] == 1
    assert len(out.result) == 1 and out.result[0]["title"] == "gallery"
    assert out.result[0]["matched_terms"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    None, {"results": [{"index": 1, "score": 1}]},
    {"data": [{"index": 0, "score": 1}, {"index": 0, "score": 2}]},
    {"results": [{"index": 2, "score": 1}, {"index": 0, "score": 2}]},
    {"results": [{"index": 0, "score": 1}, {"index": 1, "score": "2"}]},
])
async def test_reranker_failure_preserves_lexical_fallback(monkeypatch, response):
    search = WebSearch()
    monkeypatch.setattr(search, "_search_searxng", AsyncMock(return_value=[
        hit(1, "unrelated"), hit(2)]))

    async def post(*args, **kwargs):
        if response is None:
            raise httpx.ReadTimeout("offline")
        return httpx.Response(200, request=httpx.Request("POST", ENDPOINT), json=response)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    out = await search.execute({"query": "museum", "max_results": 1}, context())
    assert out.status == "ok" and out.result[0]["url"].endswith("/2")
    assert "rerank_score" not in out.result[0]


@pytest.mark.asyncio
async def test_saturated_scores_preserve_search_order_without_suppressing_clear_winner(monkeypatch):
    search = WebSearch()
    rows = [hit(i) for i in range(4)]
    monkeypatch.setattr(search, "_search_searxng", AsyncMock(return_value=rows))

    async def post(*args, **kwargs):
        result = [{"index": i, "score": score} for i, score in enumerate(
            [0.04, 0.9981, 0.7, 0.9999])]
        return httpx.Response(200, request=httpx.Request("POST", ENDPOINT), json={"data": result})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    out = await search.execute({"query": "museum"}, context())
    assert [item["url"] for item in out.result] == [rows[i]["url"] for i in (1, 3, 2)]
    plain = await search.execute({"query": "museum"}, context(research=False))
    assert len(plain.result) == 4


@pytest.mark.asyncio
async def test_generated_listing_urls_removed_before_ranking(monkeypatch):
    post = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    rows = [{**hit(i), "url": f"https://example.org/{path}/museum"}
            for i, path in enumerate(("search-documents", "photos-images"))]
    assert await search_rank.rerank(ENDPOINT, "local", "museum", rows, research=True) == []
    post.assert_not_awaited()
