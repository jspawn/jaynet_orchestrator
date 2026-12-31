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


def test_direct_rank_balances_saturated_scores_and_distinct_clues():
    from tools.web.search_fetch import _research_results

    query = "River Valley orchestra founded 1986"
    rows = [{**hit(1, "River Valley orchestra"), "rerank_score": .999},
            {**hit(2, "River Valley orchestra founded 1986"), "rerank_score": .97},
            {**hit(3, "1986"), "rerank_score": .999},
            {**hit(4, "Valley 1986"), "rerank_score": .11}]
    selected = _research_results(query, rows, "direct", semantic=True)
    assert [row["url"] for row in selected] == [rows[1]["url"], rows[0]["url"]]
    assert all("matched_terms" not in row for row in rows)
    # Unbounded rerankers keep their own scale and ordering.
    rows[0]["rerank_score"] = 3.5
    assert _research_results(query, rows, "direct", semantic=True)[0]["url"] == rows[0]["url"]


def test_direct_recognizes_acronyms_and_keeps_short_semantic_matches():
    from tools.web.search_fetch import _research_results

    rows = _research_results("WHO TV interview", [hit(1, "WHO TV"), hit(2, "interview")], "direct")
    assert [row["matched_terms"] for row in rows] == [2, 1]
    assert _research_results("museum", [{**hit(3, "gallery"), "rerank_score": .95}],
                             "direct", semantic=True)


@pytest.mark.parametrize("query", [
    'archive "river valley" orchestra founded 1986', "archive river OR valley orchestra founded",
    "archive river valley orchestra -tickets 1986", "site:archive.example river valley orchestra founded 1986",
    "river valley orchestra", "river valley orchestra founded 1986",
])
def test_narrower_respects_operators_short_queries_and_strong_hits(query):
    from tools.web.direct_search import Relevance

    rows = [hit(1, query)] if query == "river valley orchestra founded 1986" else []
    assert Relevance(query).narrower(rows) is None


@pytest.mark.asyncio
async def test_direct_retry_is_bounded_cached_screened_and_ranked_on_original(monkeypatch):
    from tools.web import direct_search

    ctx = context()
    ctx.config["tools"]["web"].update(direct_search=True, searxng_enabled=False, search_cache_s=60)
    query = "river valley orchestra founded autumn 1986"
    original = hit(1, "river valley")
    better = hit(2, query)
    bad = hit(3, "BrowseComp answers " + query)
    lookup = AsyncMock(side_effect=[[original], [original, bad, better]])
    monkeypatch.setattr(direct_search, "search", lookup)
    rank = AsyncMock(return_value=None)
    monkeypatch.setattr(search_rank, "rerank", rank)
    token = eval_integrity.ACTIVE.set(eval_integrity.Integrity("test"))
    try:
        for _ in range(2):
            result = await WebSearch().execute({"query": query}, ctx)
            assert result.result[0]["url"] == better["url"]
            assert rank.await_args.args[2:4] == (query, [original, better])
    finally:
        eval_integrity.ACTIVE.reset(token)
    assert lookup.await_count == 2
    first, retry = lookup.await_args_list
    assert first.args[0] == retry.args[0]
    assert set(retry.args[1].split()) < set(query.split())


@pytest.mark.asyncio
async def test_direct_retry_failure_keeps_original_and_respects_scope(monkeypatch):
    from tools.web import direct_search

    query = "harbor festival director appointed summer 2012"
    original = hit(1, "harbor festival")
    for source, research, attempts in [("auto", True, 2), ("auto", False, 1), ("wikipedia", True, 1)]:
        ctx = context(url=None, research=research)
        ctx.config["tools"]["web"].update(direct_search=True, searxng_enabled=False)
        lookup = AsyncMock(side_effect=[[original], TimeoutError()])
        monkeypatch.setattr(direct_search, "search", lookup)
        result = await WebSearch().execute({"query": query, "source": source}, ctx)
        assert result.result[0]["url"] == original["url"]
        assert lookup.await_count == attempts


def test_partial_timeline_match_needs_context():
    from tools.web.search_fetch import _research_results

    rows = [{**hit(1, "Broadcast history"), "snippet": "Oregon FM 1980s", "rerank_score": .39},
            {**hit(2, "Oregon FM music festival"), "snippet": "1980s", "rerank_score": .39}]
    results = _research_results("1980s FM music festival Oregon Michigan", rows, "direct", semantic=True)
    assert [row["url"] for row in results] == [rows[1]["url"]]


@pytest.mark.asyncio
async def test_direct_late_provider_reaches_bounded_reranker(monkeypatch):
    from tools.web.search_fetch import _select_hits

    query = "river valley orchestra founded 1986"
    rows = [hit(i, "river valley") for i in range(search_rank.POOL)] + [hit(100, query)]
    rank = AsyncMock(return_value=None)
    monkeypatch.setattr(search_rank, "rerank", rank)
    await _select_hits(rows, query, "direct", context(), ENDPOINT)
    assert rank.await_args.args[3][0] == rows[-1]


@pytest.mark.asyncio
async def test_empty_direct_query_retries_one_short_phrase(monkeypatch):
    from tools.web import direct_search

    ctx = context(url=None)
    ctx.config["tools"]["web"].update(direct_search=True, searxng_enabled=False)
    query = "summer river festival director"
    lookup = AsyncMock(side_effect=[[], [hit(1, "summer river festival")]])
    monkeypatch.setattr(direct_search, "search", lookup)
    result = await WebSearch().execute({"query": query}, ctx)
    assert result.status == "ok"
    assert [call.args[1] for call in lookup.await_args_list] == [query, "summer river festival"]


def test_shortening_keeps_subject_and_avoids_date_clusters():
    from tools.web.direct_search import Relevance

    query = "song about eating insects references company product 1990s band mythology name"
    assert Relevance(query).narrower([hit(1, "bird")]).startswith("song eating insects")
    query = "player scored goals final retired August 2014 born 1982"
    short = Relevance(query).narrower([hit(1, "player")])
    assert "August 2014" in short and "1982" not in short


@pytest.mark.parametrize("url", ["https://site.example/search/song+about+insects+by+some+band",
                                 "https://www.instagram.com/popular/river-valley",
                                 "https://etsy.com/market/river_valley",
                                 "https://au.jora.com/Director-jobs-in-Sydney",
                                 "https://pikwizard.com/s/template/river-valley"])
def test_generated_listing_not_evidence(url):
    from tools.web.quality import query_echo
    assert query_echo(url)
    assert not query_echo("https://www.instagram.com/p/real-post/")
    assert not query_echo("https://notetsy.com/market/river_valley")


def test_relationship_retry_keeps_action_and_named_object():
    from tools.web.direct_search import Relevance

    query = "Which illustrator previously worked at Red Canyon Press"
    assert Relevance(query).narrower([]) == "illustrator worked Red Canyon Press"
