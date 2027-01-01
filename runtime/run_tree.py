"""Short-lived limits shared by one turn and its descendants on the same loop."""
from __future__ import annotations

import copy
import hashlib
import json
import time
from collections import deque
from urllib.parse import urlsplit

from runtime.tool_base import ToolResult

_searches: deque[tuple[float, bool]] = deque(maxlen=50)


def search_health() -> dict:
    cutoff = time.monotonic() - 900
    recent = [ok for ts, ok in _searches.copy() if ts >= cutoff]
    return {"calls": len(recent), "with_results": sum(recent)}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).digest()


def _endpoint(name, args):
    if name == "web.search":
        return "search"
    if name not in ("web.request", "web.fetch"):
        return None
    allowed = {"url", "offset", "max_chars", "timeout_s", "method"}
    if name == "web.fetch":
        allowed.add("find")
        if not args.get("js"):
            allowed.add("js")
    if set(args) - allowed:
        return None
    if str(args.get("method", "GET")).upper() != "GET":
        return None
    try:
        url = urlsplit(str(args.get("url", "")))
        if url.hostname and url.username is None:
            return _digest((url.hostname, url.port, url.path or "/"))
    except ValueError:
        pass
    return None


def _unusable_read(name, args, result):
    from .eval_privacy import active_research
    if (name not in ("web.fetch", "web.request") or result.status != "ok"
            or result.private or not isinstance(result.result, dict) or not active_research()):
        return ""
    from tools.web.quality import retrieval_error
    return retrieval_error(args["url"], result.result)


def _article_key(ctx, args):
    from .eval_privacy import current
    policy = current()
    if (not policy or not policy.research or policy.blocked or policy.first
            or "web.fetch" not in policy.allowed or not getattr(ctx, "request_id", None)
            or ctx.private_taint):
        return None
    return _digest((ctx.request_id, str(args["url"]).split("#", 1)[0],
                    int(args.get("offset", 0) or 0),
                    int(args.get("max_chars", 20000) or 20000),
                    str(args.get("find") or "").strip()[:200]))


class RunTree:
    def __init__(self, config):
        guard = config.get("loop_guard") or {}
        self.cooldown = guard.get("research_cooldown_s", 60)
        self.threshold = guard.get("research_failures", 3)
        from .strategies import StrategyBoard
        self.strategy_board = StrategyBoard()
        self.discovery = None
        self.pending: set[bytes] = set()
        self.failures: dict = {}
        self.failed_reads: dict[bytes, float] = {}
        self.articles: dict[bytes, dict] = {}
        self.sections: dict[tuple, tuple[str, str, bool]] = {}
        self.search_state = None
        self.active = 0
        self.concurrent = (config.get("agent") or {}).get("max_active_children", 20)
        self.children = 0
        self.limit = (config.get("agent") or {}).get("max_children_per_run", 24)

    def claim_child(self):
        if self.limit > 0 and self.children >= self.limit:
            return False
        if self.concurrent > 0 and self.active >= self.concurrent:
            return False
        self.active += 1
        self.children += 1
        return True

    def _blocked(self, key):
        n, until = self.failures.get(key, (0, 0))
        return n >= self.threshold and until > time.monotonic()

    def _record(self, key, failed):
        now = time.monotonic()
        n, until = self.failures.pop(key, (0, 0))
        if failed:
            if len(self.failures) >= 512:
                self.failures.pop(next(iter(self.failures)))
            self.failures[key] = (n + 1 if until > now else 1, now + self.cooldown)

    def _observe(self, key, endpoint, failed):
        self._record(endpoint, failed)
        self.failed_reads.pop(key, None)
        if failed:
            if len(self.failed_reads) >= 512:
                self.failed_reads.pop(next(iter(self.failed_reads)))
            self.failed_reads[key] = time.monotonic() + self.cooldown

    async def execute(self, name, tool, args, ctx):
        endpoint = _endpoint(name, args)
        if endpoint is None:
            return await tool.execute(args, ctx)
        article = _article_key(ctx, args) if name == "web.fetch" else None
        if article and article in self.articles:
            return ToolResult("ok", copy.deepcopy(self.articles[article]), tool_name=name,
                              routing={"reused_article": True})
        result = await self._read(name, tool, args, ctx, endpoint, article)
        if (article and result.status == "ok" and not result.private and isinstance(result.result, dict)
                and result.result.get("content") and not result.result.get("thin")):
            if len(self.articles) >= 16:
                self.articles.pop(next(iter(self.articles)))
            self.articles[article] = copy.deepcopy(result.result)
        return result

    async def _read(self, name, tool, args, ctx, endpoint, article):
        key = article or _digest((name, args))
        enabled = self.cooldown > 0 and self.threshold > 0
        sharing = endpoint == "search" and getattr(tool, "shares_search", False) and (
            ctx.config.get("tools", {}).get("web", {}).get("search_cache_s", 0) > 0)
        if enabled and ((key in self.pending and not sharing) or self._blocked(endpoint)
                        or self.failed_reads.get(key, 0) > time.monotonic()):
            return ToolResult(status="error", result=None, tool_name=name,
                              error="Duplicate read in progress or source temporarily paused "
                                    "after a failed read. Use another source or summarize "
                                    "the evidence and remaining gaps.")
        self.pending.add(key)
        try:
            result = await tool.execute(args, ctx)
            if name in ("web.request", "web.fetch"):
                from .eval_integrity import screen_result
                result = screen_result(name, result)
            if reason := _unusable_read(name, args, result):
                self._observe(key, endpoint, True)
                return ToolResult(status="error", result=None, tool_name=name,
                                  error=f"Unusable research response ({reason}). Try an independent source.")
            if endpoint == "search":
                _searches.append((time.monotonic(), bool(result.status == "ok" and result.result)))
                if result.status == "ok" or (result.error or "").startswith("no search backend"):
                    self._observe(key, endpoint, result.status != "ok")
            elif name == "web.fetch":
                if result.status == "ok" and isinstance(result.result, dict):
                    self._observe(key, endpoint, bool(result.result.get("thin")))
                elif (result.error or "").startswith(("fetch failed: HTTP", "Unusable research response")):
                    self._observe(key, endpoint, True)
            elif isinstance(result.result, dict):
                code = result.result.get("status_code")
                if isinstance(code, int):
                    self._observe(key, endpoint, code >= 400)
            return result
        finally:
            self.pending.discard(key)


async def execute_tool(name, tool, args, ctx):
    tree = getattr(ctx, "run_tree", None)
    if tree is None:
        return await tool.execute(args, ctx)
    return await tree.execute(name, tool, args, ctx)


def needs_search(case):
    """Offline research fixtures and direct fetches require no search service."""
    required = getattr(case, "requires_tools", None) or []
    expected = (getattr(case, "expect", None) or {}).get("must_use_tools") or []
    return (bool(getattr(case, "public_digest", None)) or "browsecomp" in case.tags
            or "web.search" in required or "web.search" in expected
            or ("research" in case.tags and not getattr(case, "project", None)))


class SearchControl:
    """Check known destinations without sending case material to any backend."""

    def __init__(self, config, interval):
        self.config = config
        self.interval = interval
        self.groups: dict[bool, tuple[int, bool]] = {}
        self.public = False

    async def skip(self, case):
        if self.interval <= 0 or not needs_search(case):
            return False
        self.public = bool(getattr(case, "public_digest", None))
        count, failed = self.groups.get(self.public, (0, False))
        if count % self.interval == 0:
            failed = not await self.probe()
        self.groups[self.public] = count + 1, failed
        return failed

    async def probe(self):
        import asyncio
        import logging

        from tools.web.search_fetch import WebSearch

        from .eval_privacy import public_web_config
        from .tool_base import ToolContext

        tools = dict(self.config.get("tools") or {})
        web = dict(tools.get("web") or {})
        web["tavily_enabled"] = False  # readiness probes never consume credits
        if self.public:
            web.update(public_web_config(self.config))
        tools["web"] = web
        ctx = ToolContext(request_id="search-control", budget=None,
                          config={**self.config, "tools": tools})
        for attempt, (query, hosts) in enumerate((
            ("Python official documentation", {"docs.python.org", "www.python.org", "python.org"}),
            ("National Park Service Yellowstone", {"nps.gov", "www.nps.gov", "home.nps.gov"}),
        )):
            if attempt:
                await asyncio.sleep(2)
            try:
                async with asyncio.timeout(45):
                    result = await WebSearch().execute({"query": query, "max_results": 8}, ctx)
                if result.status == "ok" and any(urlsplit(hit["url"]).hostname in hosts
                                                 for hit in result.result):
                    return True
            except (TimeoutError, ValueError, TypeError, AttributeError, KeyError):
                continue
        logging.getLogger(__name__).warning("Eval search control missed twice, skipping until next probe")
        return False
