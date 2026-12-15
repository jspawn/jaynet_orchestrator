"""web.search empty-result fall-through: a backend returning [] is degraded,
not "no sources" — the chain continues, and if everything comes back empty
the tool errors loudly instead of letting the model hallucinate (live
incident 2026-09-27: Tavily over quota (HTTP 432) + DDG bot-blocked → six
searches returned ok+[] → brain invented answers about military tattoos)."""

import asyncio

from runtime.tool_base import ToolContext
from tools.web.search_fetch import WebSearch


def _ctx(cfg=None):
    return ToolContext(request_id="t", config=cfg or {}, budget=None)


def _run(tool, cfg=None):
    return asyncio.run(tool.execute({"query": "q"}, _ctx(cfg)))


def test_empty_falls_through_to_next_backend(monkeypatch):
    """searXNG empty + Tavily hits → ok with Tavily's results."""
    monkeypatch.setenv("TAVILY_API_KEY", "k")
    async def _empty_searxng(self, endpoint, query, n):
        return []
    async def _tavily(self, query, n, cfg):
        return [{"title": "t", "url": "u", "snippet": "s"}]
    monkeypatch.setattr(WebSearch, "_search_searxng", _empty_searxng)
    monkeypatch.setattr(WebSearch, "_search_tavily", _tavily)
    cfg = {"tools": {"web": {"search_endpoint": "http://x/search"}}}
    r = _run(WebSearch(), cfg)
    assert r.status == "ok"
    assert r.result == [{"title": "t", "url": "u", "snippet": "s"}]


def test_all_empty_is_loud_error(monkeypatch):
    """Every backend empty/failing → error naming each backend, never ok+[]."""
    monkeypatch.setenv("TAVILY_API_KEY", "k")
    async def _empty(self, *a):
        return []
    async def _boom(self, *a, **k):
        raise RuntimeError("HTTP 432 plan limit")
    monkeypatch.setattr(WebSearch, "_search_searxng", _empty)
    monkeypatch.setattr(WebSearch, "_search_tavily", _boom)
    monkeypatch.setattr(WebSearch, "_search_ddg", _empty)
    monkeypatch.setattr(WebSearch, "_search_browser", _empty)
    cfg = {"tools": {"web": {"search_endpoint": "http://x/search"}}}
    r = _run(WebSearch(), cfg)
    assert r.status == "error"
    assert "do NOT conclude" in r.error
    assert "searxng: 0 results" in r.error
    assert "tavily: RuntimeError" in r.error
    assert "ddg: 0 results" in r.error
    assert "browser: 0 results" in r.error


def test_browser_last_resort_returns_results(monkeypatch):
    """All lightweight backends empty → browser SERP scrape saves the call."""
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    async def _empty(self, *a):
        return []
    async def _browser(self, query, n, ctx):
        return [{"title": "b", "url": "u", "snippet": "s"}]
    monkeypatch.setattr(WebSearch, "_search_ddg", _empty)
    monkeypatch.setattr(WebSearch, "_search_browser", _browser)
    r = _run(WebSearch())
    assert r.status == "ok"
    assert r.result[0]["title"] == "b"


def test_browser_search_disabled_skips_rung(monkeypatch):
    """browser_search: false → the browser is never tried."""
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    called = []

    async def _empty(self, *a):
        return []

    async def _browser(self, query, n, ctx):
        called.append(1)
        return [{"title": "b", "url": "u", "snippet": "s"}]
    monkeypatch.setattr(WebSearch, "_search_ddg", _empty)
    monkeypatch.setattr(WebSearch, "_search_browser", _browser)
    r = _run(WebSearch(), {"tools": {"web": {"browser_search": False}}})
    assert r.status == "error"
    assert called == []
    assert "browser" not in r.error


# ---- backend priority & failure fall-through ------------------------------

def _stub_backends(monkeypatch, *, searxng=None, tavily=None, ddg=None, browser=None):
    for name, result in (("searxng", searxng), ("tavily", tavily),
                         ("ddg", ddg), ("browser", browser)):
        if result is None:
            continue
        async def fake(*a, _r=result, **k):
            if isinstance(_r, Exception):
                raise _r
            return _r
        monkeypatch.setattr(WebSearch, f"_search_{name}", fake)


def test_backend_priority_and_failure_fallthrough(monkeypatch):
    cfg = {"tools": {"web": {"search_endpoint": "http://searx.local/search"}}}
    monkeypatch.setenv("TAVILY_API_KEY", "k")

    # SearxNG wins over Tavily
    _stub_backends(monkeypatch, searxng=[{"via": "searxng"}], tavily=[{"via": "tavily"}])
    res = _run(WebSearch(), cfg)
    assert res.status == "ok" and res.result == [{"via": "searxng"}]

    # SearxNG failure falls through to Tavily
    _stub_backends(monkeypatch, searxng=RuntimeError("down"), tavily=[{"via": "tavily"}])
    res = _run(WebSearch(), cfg)
    assert res.status == "ok" and res.result == [{"via": "tavily"}]

    # SearxNG + Tavily down falls through to DDG
    _stub_backends(monkeypatch, searxng=RuntimeError("down"),
                   tavily=RuntimeError("down"), ddg=[{"via": "ddg"}])
    res = _run(WebSearch(), cfg)
    assert res.status == "ok" and res.result == [{"via": "ddg"}]

    # No endpoint skips SearxNG
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    _stub_backends(monkeypatch, searxng=[{"via": "searxng"}], ddg=[{"via": "ddg"}])
    res = _run(WebSearch(), {"tools": {"web": {}}})
    assert res.status == "ok" and res.result == [{"via": "ddg"}]

    # All failing reports each backend
    _stub_backends(monkeypatch, searxng=RuntimeError("boom"),
                   ddg=RuntimeError("bust"), browser=RuntimeError("no browser"))
    res = _run(WebSearch(), cfg)
    assert res.status == "error"
    assert "searxng" in res.error and "ddg" in res.error and "browser" in res.error
