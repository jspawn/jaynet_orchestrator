"""Short-lived limits shared by one turn and its descendants on the same loop."""
from __future__ import annotations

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
    if set(args) - {"url", "offset", "max_chars", "timeout_s", "method"}:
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


class RunTree:
    def __init__(self, config):
        guard = config.get("loop_guard") or {}
        self.cooldown = guard.get("research_cooldown_s", 60)
        self.threshold = guard.get("research_failures", 3)
        self.pending: set[bytes] = set()
        self.failures: dict = {}
        self.failed_reads: dict[bytes, float] = {}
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
        key = _digest((name, args))
        enabled = self.cooldown > 0 and self.threshold > 0
        if enabled and (key in self.pending or self._blocked(endpoint)
                        or self.failed_reads.get(key, 0) > time.monotonic()):
            return ToolResult(status="error", result=None, tool_name=name,
                              error="Duplicate read in progress or source temporarily paused "
                                    "after a failed read. Use another source or summarize "
                                    "the evidence and remaining gaps.")
        self.pending.add(key)
        try:
            result = await tool.execute(args, ctx)
            if endpoint == "search":
                _searches.append((time.monotonic(), bool(result.status == "ok" and result.result)))
                if result.status == "ok" or (result.error or "").startswith("no search backend"):
                    self._observe(key, endpoint, result.status != "ok")
            elif name == "web.fetch":
                if result.status == "ok" and isinstance(result.result, dict):
                    self._observe(key, endpoint, bool(result.result.get("thin")))
                elif (result.error or "").startswith("fetch failed: HTTP"):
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


class SearchControl:
    """Optional suite-only check of the configured search engine, never case text."""

    def __init__(self, config, interval):
        self.endpoint = ((config.get("tools") or {}).get("web") or {}).get("search_endpoint")
        self.interval = interval
        self.count = 0
        self.failed = False

    async def skip(self, case):
        if self.interval <= 0 or not self.endpoint:
            return False
        from .eval_privacy import research_case
        if not research_case(case):
            return False
        if self.count % self.interval == 0:
            self.failed = not await self.probe()
        self.count += 1
        return self.failed

    async def probe(self):
        import asyncio
        import logging

        import httpx

        from tools.web.search_fetch import WebSearch
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(2)
            try:
                hits = await WebSearch()._search_searxng(self.endpoint, "Python official documentation", 8)
                if any(urlsplit(hit["url"]).hostname in {"docs.python.org", "www.python.org", "python.org"}
                       for hit in hits):
                    return True
            except (httpx.HTTPError, ValueError, TypeError, AttributeError, KeyError):
                pass
        logging.getLogger(__name__).warning("Eval search control missed twice, skipping research until next probe")
        return False
