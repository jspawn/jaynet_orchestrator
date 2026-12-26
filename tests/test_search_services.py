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
