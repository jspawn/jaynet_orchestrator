"""No network or real credentials in these tests."""
import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from runtime import eval_integrity, paths
from runtime.run_tree import RunTree
from runtime.tool_base import ToolContext
from tools.browser import jaynet
from tools.web import direct_search, search_services
from tools.web.search_fetch import WebFetch, WebSearch

HIT = {"url": "https://example.org/", "title": "Museum", "snippet": "A museum"}


def context(**web):
    cfg = {"tools": {"web": {"ddg_enabled": False, "search_cache_s": 300, **web}}}
    return ToolContext("root", cfg, None, run_tree=RunTree(cfg))


@pytest.fixture
def paid(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "DATA", tmp_path)
    monkeypatch.setenv("TAVILY_API_KEY", "test-only")
    send = AsyncMock(return_value=httpx.Response(
        200, request=httpx.Request("POST", "https://example.org"), json={"results": [HIT]}))
    monkeypatch.setattr(httpx.AsyncClient, "post", send)
    return send


@pytest.mark.asyncio
async def test_shared_cache_and_task_cap(paid):
    ctx = context(tavily_task_credits=1)
    child = ToolContext("child", ctx.config, None, run_tree=ctx.run_tree)
    tool = WebSearch()

    async def search(c):
        return await ctx.run_tree.execute("web.search", tool, {"query": "museum"}, c)
    first, second = await asyncio.gather(search(ctx), search(child))
    assert first.status == second.status == "ok"
    first.result.clear()
    assert (await search(ctx)).result
    blocked = await tool.execute({"query": "football"}, child)
    assert "task credit limit" in blocked.error
    assert paid.await_count == 1
    assert (await search_services.budget_status(ctx.config))["reserved"] == 1


@pytest.mark.asyncio
async def test_global_limit_is_atomic_and_counts_advanced(paid):
    async def run():
        return await WebSearch().execute({"query": "museum"}, context(
            tavily_depth="advanced", tavily_monthly_credits=3))
    results = await asyncio.gather(*(run() for _ in range(5)))
    assert sum(r.status == "ok" for r in results) == 1
    assert paid.await_count == 1
    assert search_services._ledger(0, 0) == 2


@pytest.mark.asyncio
async def test_ambiguous_billing_and_privacy(paid):
    paid.side_effect = TimeoutError
    ctx = context(tavily_task_credits=1)
    tool = WebSearch()
    assert (await tool.execute({"query": "museum"}, ctx)).status == "error"
    assert search_services._ledger(0, 0) == 1
    ctx = context()
    ctx.private_taint = True
    await tool.execute({"query": "private"}, ctx)
    token = eval_integrity.ACTIVE.set(eval_integrity.Integrity("case"))
    try:
        await tool.execute({"query": "benchmark"}, context())
    finally:
        eval_integrity.ACTIVE.reset(token)
    assert paid.await_count == 1


@pytest.mark.asyncio
async def test_single_source_stays_scoped(monkeypatch, paid):
    ctx = context(direct_search=True, search_endpoint="http://unused")
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(direct_search, "search", search)
    searx = AsyncMock()
    monkeypatch.setattr(WebSearch, "_search_searxng", searx)
    await WebSearch().execute({"query": "museum", "source": "wikidata"}, ctx)
    assert search.await_args.args[0] == ("wikidata",)
    searx.assert_not_called()
    paid.assert_not_called()


@pytest.mark.asyncio
async def test_reference_search_before_paid(monkeypatch, paid):
    ctx = context(direct_search=True, searxng_enabled=False, search_endpoint="http://unused")
    search = AsyncMock(return_value=[HIT])
    monkeypatch.setattr(direct_search, "search", search)
    res = await WebSearch().execute({"query": "museum"}, ctx)
    assert res.result[0]["url"] == HIT["url"]
    assert search.await_count == 1
    paid.assert_not_called()


@pytest.mark.parametrize("provider,data,host", [
    ("wikipedia", {"pages": [{"title": "Museum", "key": "A B", "excerpt": "<span>Visit</span>"}]}, "wikipedia.org"),
    ("wikidata", {"search": [{"label": "Museum", "id": "Q1"}]}, "wikidata.org"),
    ("crossref", {"message": {"items": [{"title": ["Study"], "DOI": "10.1/test"}]}}, "doi.org"),
    ("openalex", {"results": [{"title": "Study", "id": "https://openalex.org/W1"}]}, "openalex.org"),
    ("mwmbl", {"results": [HIT, {"url": "javascript:bad", "title": "bad"}]}, "example.org"),
])
def test_direct_adapters(provider, data, host):
    rows = list(direct_search.parse(provider, data))
    assert len(rows) == 1 and host in rows[0]["url"]
    assert "<span>" not in rows[0]["snippet"]


@pytest.mark.asyncio
async def test_browser_adapter_isolation(monkeypatch, paid):
    monkeypatch.setattr(jaynet.shutil, "which", lambda exe: "/bin/" + exe)
    calls = []

    async def command(binary, env, verb, *args):
        calls.append(verb)
        assert "TAVILY_API_KEY" not in env
        if verb == "open":
            assert "--no-loopback" in args
        return "Rendered text"

    monkeypatch.setattr(jaynet, "_command", command)
    monkeypatch.setattr("tools.web.render.ssrf_refusal", AsyncMock(return_value=None))
    ctx = context(render={"backend": "jaynet"})
    result = await WebFetch().execute({"url": HIT["url"], "js": True, "wait_selector": "h1"}, ctx)
    assert result.result["content"] == "Rendered text"
    assert calls == ["open", "wait-for", "snapshot", "close"]
    token = eval_integrity.ACTIVE.set(eval_integrity.Integrity("case"))
    try:
        assert jaynet.resolve({"backend": "jaynet"}, {}, {}) is None
    finally:
        eval_integrity.ACTIVE.reset(token)


@pytest.mark.asyncio
async def test_cache_expiry_and_failed_calls(monkeypatch):
    state = search_services.SearchState()
    clock = [100]
    monkeypatch.setattr(search_services, "time", type("Clock", (), {"monotonic": lambda: clock[0]}))
    search = AsyncMock(side_effect=[[], [HIT], [HIT]])
    assert not await state.get("key", search, 5)
    assert await state.get("key", search, 5)
    assert await state.get("key", search, 5)
    assert search.await_count == 2
    clock[0] += 6
    assert await state.get("key", search, 5)
    assert search.await_count == 3


@pytest.mark.asyncio
async def test_fallback_and_disabled_searx(monkeypatch, paid):
    tool = WebSearch()
    monkeypatch.setattr(direct_search, "search", AsyncMock(return_value=[]))
    local = AsyncMock(return_value=[HIT])
    monkeypatch.setattr(tool, "_search_searxng", local)
    ctx = context(direct_search=True, search_endpoint="http://local/search")
    assert (await tool.execute({"query": "museum"}, ctx)).status == "ok"
    assert local.await_count == 1
    ctx.config["tools"]["web"]["searxng_enabled"] = False
    await tool.execute({"query": "museum"}, ctx)
    assert local.await_count == 1 and paid.await_count == 1


@pytest.mark.asyncio
async def test_browser_cleanup_on_timeout(monkeypatch):
    command = AsyncMock(side_effect=["", TimeoutError(), ""])
    monkeypatch.setattr(jaynet, "_command", command)
    with pytest.raises(TimeoutError):
        await jaynet.snapshot("jaynet-browser", {}, HIT["url"], 1000, None, 0)
    assert [call.args[2] for call in command.await_args_list] == ["open", "snapshot", "close"]


@pytest.mark.asyncio
async def test_ledger_failure_does_not_dispatch(monkeypatch, paid):
    monkeypatch.setattr(paths, "DATA", paths.DATA / "file")
    paths.DATA.touch()
    result = await WebSearch().execute({"query": "museum"}, context())
    assert result.status == "error"
    paid.assert_not_called()
    assert (await search_services.budget_status(context().config))["unavailable"]


@pytest.mark.asyncio
async def test_remaining_monthly_allowance(paid):
    ctx = context(tavily_monthly_credits=2)
    await WebSearch().execute({"query": "museum"}, ctx)
    assert await search_services.budget_status(ctx.config) == {"reserved": 1, "limit": 2, "remaining": 1}
    await WebSearch().execute({"query": "museum"}, context(tavily_monthly_credits=0))
    assert paid.await_count == 1


@pytest.mark.asyncio
async def test_browser_temp_home_preserves_user_local_agent_browser(tmp_path, monkeypatch):
    import shutil

    from plugins.h5i.backend import browser_env

    agent = tmp_path / ".local" / "bin" / "agent-browser"
    agent.parent.mkdir(parents=True)
    agent.touch(mode=0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    command = AsyncMock(return_value="snapshot")
    monkeypatch.setattr(jaynet, "_command", command)
    await jaynet.snapshot("jaynet-browser", {}, HIT["url"], 1000, None, 0)
    for call in command.await_args_list:
        env = call.args[1]
        assert env["HOME"] != str(tmp_path)
        assert env["PATH"] == browser_env()["PATH"]
        assert env["PATH"].startswith("/usr/bin:/bin:")
        assert shutil.which("agent-browser", path=env["PATH"]) == str(agent)


@pytest.mark.asyncio
async def test_transport_outage_skips_engine_fallback_and_children_only_this_run(monkeypatch):
    tool = WebSearch()
    opts = dict(search_endpoint="http://local/search", searxng_fallback_engines="bing",
                tavily_enabled=False, ddg_enabled=True, browser_search=False)
    ctx = context(**opts)
    child = ToolContext("child", ctx.config, None, run_tree=ctx.run_tree)
    searx = AsyncMock(side_effect=httpx.ConnectError("private diagnostic"))
    ddg = AsyncMock(return_value=[HIT])
    monkeypatch.setattr(tool, "_search_searxng", searx)
    monkeypatch.setattr(tool, "_search_ddg", ddg)
    first = await tool.execute({"query": "museum"}, ctx)
    second = await tool.execute({"query": "different"}, child)
    assert first.status == second.status == "ok" and searx.await_count == 1
    assert "private diagnostic" not in str(first.routing) and "museum" not in str(first.routing)
    attempts = first.routing["search_providers"]
    assert [a["outcome"] for a in attempts] == ["offline", "skipped", "ok"]
    assert attempts[-1]["shown"] == 1
    await tool.execute({"query": "museum"}, context(**opts))
    assert searx.await_count == 2
    assert search_services.ACTIVE_SEARCH.get() is None


@pytest.mark.asyncio
async def test_empty_cache_and_irrelevant_are_not_outages(monkeypatch):
    tool = WebSearch()
    ctx = context(search_endpoint="http://local/search", tavily_enabled=False)
    search = AsyncMock(side_effect=[[], [HIT]])
    monkeypatch.setattr(tool, "_search_searxng", search)
    assert (await tool.execute({"query": "nothing"}, ctx)).status == "error"
    assert (await tool.execute({"query": "museum"}, ctx)).status == "ok"
    cached = await tool.execute({"query": "museum"}, ctx)
    assert cached.status == "ok" and search.await_count == 2
    assert cached.routing["search_providers"] == []


@pytest.mark.asyncio
async def test_one_deadline_preserves_held_results_and_skips_paid_retry(monkeypatch, paid):
    ctx = context(direct_search=True, search_endpoint="http://local/search",
                  search_timeout_s=.05, research_relevance=True)
    tool = WebSearch()
    monkeypatch.setattr(tool, "_direct", AsyncMock(return_value=[HIT]))
    monkeypatch.setattr("tools.web.search_fetch._compare_provider", lambda *args: True)

    async def slow(*args):
        await asyncio.sleep(5)

    monkeypatch.setattr(tool, "_search_searxng", slow)
    async with asyncio.timeout(1):
        result = await tool.execute({"query": "museum"}, ctx)
    assert result.status == "ok" and result.result[0]["url"] == HIT["url"]
    assert not ctx.run_tree.search_state.unavailable and not paid.await_count
    assert result.routing["search_providers"][-1]["outcome"] == "interrupted"


@pytest.mark.asyncio
async def test_direct_index_outage_does_not_disable_siblings(monkeypatch):
    calls = []

    async def get(self, url, **kwargs):
        calls.append(url)
        if "wikidata" in url:
            raise httpx.ConnectTimeout("unreachable")
        return httpx.Response(200, request=httpx.Request("GET", url), json={})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    monkeypatch.setattr(direct_search, "parse", lambda provider, data: [{**HIT, "engine": provider}])
    ctx = context(direct_search=True, tavily_enabled=False)
    for query in ["Museum", "Museum Guide"]:
        result = await WebSearch().execute({"query": query}, ctx)
        assert result.status == "ok"
    assert sum("wikidata" in url for url in calls) == 1
    assert sum("wikipedia" in url for url in calls) == 2
    assert ctx.run_tree.search_state.unavailable == {"wikidata"}


@pytest.mark.asyncio
async def test_cancelled_cache_leader_does_not_cancel_waiter():
    state = search_services.SearchState()
    started = asyncio.Event()

    async def slow():
        started.set()
        await asyncio.sleep(5)

    leader = asyncio.create_task(state.get("same", slow, 30))
    await started.wait()
    waiter = asyncio.create_task(state.get("same", slow, 30))
    await asyncio.sleep(0)
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    with pytest.raises(RuntimeError, match="interrupted"):
        await waiter
    assert not state.pending


@pytest.mark.asyncio
async def test_ddg_challenge_stops_retries_but_no_results_does_not(monkeypatch):
    def page(text):
        return httpx.Response(200, request=httpx.Request("POST", "https://example.org"), text=text)
    post = AsyncMock(side_effect=[page("no results found"), page("<title>CAPTCHA</title>")])
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    ctx = context(ddg_enabled=True, tavily_enabled=False, browser_search=False)
    tool = WebSearch()
    result = await tool.execute({"query": '"test query"'}, ctx)
    assert [a["outcome"] for a in result.routing["search_providers"]] == ["error", "offline"]
    result = await tool.execute({"query": "other"}, ctx)
    assert post.await_count == 2 and result.routing["search_providers"][0]["outcome"] == "skipped"


@pytest.mark.asyncio
async def test_deadline_includes_relaxed_retry(monkeypatch):
    deadlines = []

    async def search(*args):
        deadlines.append(search_services.ACTIVE_SEARCH.get().deadline)
        if len(deadlines) > 1:
            await asyncio.sleep(5)
        return []

    ctx = context(search_endpoint="http://local/search", tavily_enabled=False, search_timeout_s=.05)
    tool = WebSearch()
    monkeypatch.setattr(tool, "_search_searxng", search)
    async with asyncio.timeout(1):
        result = await tool.execute({"query": '"test query"'}, ctx)
    assert len(deadlines) == 2 and deadlines[0] == deadlines[1]
    assert "deadline reached" in result.error and not ctx.run_tree.search_state.unavailable


@pytest.mark.parametrize("query", ["Ada Lovelace", "New York City", "Q42", '"blue mountain"'])
def test_wikidata_for_entity_queries(query):
    assert "wikidata" in direct_search.sources(query, "auto", True)


@pytest.mark.parametrize("query", ["artist born in Rome", "Life of Pi director",
                                   "Museum Founded Paris", "world cup 1994", "site:example.org Ada"])
def test_broad_queries_skip_wikidata_unless_explicit(query):
    assert "wikidata" not in direct_search.sources(query, "auto", True)
    assert direct_search.sources(query, "wikidata", True) == ("wikidata",)


@pytest.mark.asyncio
async def test_mwmbl_waits_for_a_third_request_and_accounts_locally(monkeypatch):
    # A queued request may wait longer than the old single-slot threshold.
    budget = search_services.SearchBudget(search_services.SearchState(), 10)
    token = search_services.ACTIVE_SEARCH.set(budget)
    now = [10.]
    sleeps = []
    monkeypatch.setattr(direct_search, "_next_mwmbl", 12.1)
    monkeypatch.setattr(direct_search, "time", type("Clock", (), {"monotonic": lambda: now[0]}))

    async def wait(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(asyncio, "sleep", wait)
    try:
        await direct_search._pace_mwmbl()
        assert sleeps == pytest.approx([2.1])
        direct_search._next_mwmbl = 70
        with pytest.raises(search_services.Deferred):
            await budget.request("mwmbl", direct_search._pace_mwmbl)
        assert budget.attempts[-1]["outcome"] == "skipped"
        assert not budget.state.unavailable and direct_search._next_mwmbl == 70
    finally:
        search_services.ACTIVE_SEARCH.reset(token)


@pytest.mark.asyncio
async def test_mwmbl_cancelled_wait_does_not_consume_a_slot(monkeypatch):
    budget = search_services.SearchBudget(search_services.SearchState(), 12)
    token = search_services.ACTIVE_SEARCH.set(budget)
    pending = direct_search.time.monotonic() + 2
    monkeypatch.setattr(direct_search, "_next_mwmbl", pending)
    try:
        task = asyncio.create_task(direct_search._pace_mwmbl())
        await asyncio.sleep(0)
        assert budget.state.mwmbl_queue.locked()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not budget.state.mwmbl_queue.locked()
        assert direct_search._next_mwmbl == pending
    finally:
        search_services.ACTIVE_SEARCH.reset(token)


def test_wikipedia_row_keeps_description_and_canonical_url():
    rows = list(direct_search.parse("wikipedia", {"pages": [{
        "title": "Jørn Utzon",
        "key": "Jørn_Utzon_(architect)",
        "description": "Danish architect (1918–2008)",
        "excerpt": "designed the <span>Sydney</span> Opera House",
    }]}))
    assert len(rows) == 1
    assert rows[0]["url"] == "https://en.wikipedia.org/wiki/J%C3%B8rn_Utzon_(architect)"
    assert rows[0]["snippet"].startswith("Danish architect (1918–2008) — ")
    assert "Sydney Opera House" in rows[0]["snippet"]


def test_direct_sources_include_archive_openlibrary_and_thesis():
    assert "openalex" in direct_search.sources("alloy thesis 2018", "auto", True)
    assert "archive" in direct_search.sources("alloy thesis 2018", "auto", True)
    assert "archive" in direct_search.sources("stone monument 1924", "auto", True)
    assert "openlibrary" in direct_search.sources("Kenyan novelist autobiography", "auto", True)
    assert direct_search.sources("anything", "archive", False) == ("archive",)
    assert direct_search.sources("anything", "openlibrary", False) == ("openlibrary",)


def test_archive_and_openlibrary_parsers():
    arch = list(direct_search.parse("archive", {"response": {"docs": [{
        "identifier": "thesis-1988", "title": "Alloy Studies",
        "creator": ["Ada Smith"], "year": "1988", "description": "Master thesis",
    }]}}))
    assert arch[0]["url"] == "https://archive.org/details/thesis-1988"
    assert "Ada Smith" in arch[0]["snippet"] and "1988" in arch[0]["snippet"]

    ol = list(direct_search.parse("openlibrary", {"docs": [{
        "key": "/works/OL1W", "title": "Siku Njema",
        "author_name": ["Ken Walibora"], "first_publish_year": 1996,
    }]}))
    assert ol[0]["url"] == "https://openlibrary.org/works/OL1W"
    assert "Ken Walibora" in ol[0]["snippet"] and "1996" in ol[0]["snippet"]


def test_relevance_score_keeps_reranker_lead_over_lexical_noise():
    rel = direct_search.Relevance("Four Seasons Italian composer")
    vivaldi = {"title": "Antonio Vivaldi", "snippet": "Italian composer and violinist",
               "rerank_score": 0.82}
    noise = {"title": "List of Italian-American entertainers",
             "snippet": "Four Seasons Italian composer entertainers", "rerank_score": 0.63}
    assert rel.score(vivaldi, True) > rel.score(noise, True)


def test_compare_provider_merges_reference_only_and_weak_web_pools():
    from tools.web import search_fetch

    query = "Ken Walibora probation officer years"
    ref_only = [
        {"url": "https://en.wikipedia.org/wiki/Ken_Walibora", "rerank_score": 0.91, "matched_terms": 4},
        {"url": "https://openlibrary.org/works/OL1W", "rerank_score": 0.72, "matched_terms": 3},
    ]
    assert search_fetch._compare_provider(ref_only, query)
    assert not search_fetch._compare_provider(ref_only, "site:en.wikipedia.org " + query)

    weak_mixed = [
        {"url": "https://en.wikipedia.org/wiki/Ken_Walibora", "rerank_score": 0.62, "matched_terms": 3},
        {"url": "https://blog.example/post", "rerank_score": 0.48, "matched_terms": 2},
    ]
    assert search_fetch._compare_provider(weak_mixed, query)

    strong_web = [
        {"url": "https://en.wikipedia.org/wiki/Ken_Walibora", "rerank_score": 0.85, "matched_terms": 4},
        {"url": "https://news.example/walibora-probation", "rerank_score": 0.88, "matched_terms": 4},
    ]
    assert not search_fetch._compare_provider(strong_web, query)
