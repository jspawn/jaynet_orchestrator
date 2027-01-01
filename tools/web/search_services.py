"""Run-local search reuse and installation-wide Tavily credit reservations."""
from __future__ import annotations

import asyncio
import copy
import os
import sqlite3
import time
from contextlib import closing
from contextvars import ContextVar
from datetime import UTC, datetime

import httpx

from runtime import paths


class SearchState:
    def __init__(self):
        self.credits = 0
        self.cache = {}
        self.pending = {}
        self.unavailable = set()
        self.mwmbl_queue = asyncio.Lock()

    async def get(self, key, search, ttl):
        if ttl <= 0:
            return await search()
        expires, rows = self.cache.get(key, (0, None))
        if expires > time.monotonic():
            return copy.deepcopy(rows)
        if key in self.pending:
            try:
                return copy.deepcopy(await asyncio.shield(self.pending[key]))
            except asyncio.CancelledError:
                # A leader's deadline must not cancel the waiting worker.
                if asyncio.current_task().cancelling():
                    raise
                raise RuntimeError("shared search interrupted") from None
        task = asyncio.create_task(search())
        self.pending[key] = task
        try:
            rows = await task
            if rows:
                self.cache.pop(key, None)
                if len(self.cache) >= 64:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[key] = time.monotonic() + ttl, copy.deepcopy(rows)
            return rows
        finally:
            self.pending.pop(key, None)


ACTIVE_SEARCH: ContextVar[SearchBudget | None] = ContextVar("active_search", default=None)


class Deferred(RuntimeError):
    """Local scheduling prevented dispatch. No network request occurred."""


class ProviderBlocked(ValueError):
    """An explicit access challenge, independent of the search terms."""


def _offline(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in {401, 403, 429, 502, 503, 504}
    return isinstance(exc, (ProviderBlocked, httpx.NetworkError, httpx.TimeoutException, TimeoutError))


class DirectPool(list):
    """Preserve the supplying query across cache copies without changing any hit."""

    def __init__(self, rows, extra, shorter):
        super().__init__(rows)
        seen = {row["url"] for row in rows}
        self.shortened = {}
        for row in extra:
            url = row["url"]
            if url not in seen:
                self.append(row)
                self.shortened[url] = shorter
                seen.add(url)


class SearchBudget:
    """One deadline per tool call. Only provider health crosses calls in the tree."""

    def __init__(self, state, seconds):
        self.state = state
        self.deadline = asyncio.get_running_loop().time() + seconds
        self.attempts = []
        self.relaxed: str | None = None
        self.shortened: dict[str, str] = {}
        self.urls = []

    async def request(self, provider, search):
        # Both SearXNG engine sets contact the same service.
        service = provider.removesuffix(" fallback")
        record = {"provider": provider, "outcome": "skipped", "elapsed_ms": 0}
        self.attempts.append(record)
        if service in self.state.unavailable:
            raise RuntimeError("provider unavailable for this run")
        started = time.monotonic()
        record["outcome"] = "interrupted"
        try:
            # Keep room for subsequent providers on a slow network.
            async with asyncio.timeout(5 if service in {"ddg", "searxng"} else None):
                rows = await search()
            record.update(outcome="ok" if rows else "empty", raw=len(rows or []))
            self.urls.append((record, {r.get("url") for r in rows or [] if isinstance(r, dict)}))
            return rows
        except Deferred:
            record["outcome"] = "skipped"
            record["reason"] = "local_queue"
            raise
        except Exception as exc:
            record.update(outcome="error", error_type=type(exc).__name__)
            if isinstance(exc, httpx.HTTPStatusError):
                record["http_status"] = exc.response.status_code
            if _offline(exc) and service != "direct":
                self.state.unavailable.add(service)
                record["outcome"] = "offline"
            raise
        finally:
            record["elapsed_ms"] = round((time.monotonic() - started) * 1000)

    def finish(self, result):
        shown = {r.get("url") for r in result.result or [] if isinstance(r, dict)}
        for record, urls in self.urls:
            record["shown"] = len(shown & urls)
        result.routing["search_providers"] = self.attempts
        return result


async def reference(provider, fetch):
    budget = ACTIVE_SEARCH.get()
    if budget is None:
        return await fetch(provider)
    return await budget.request(provider, lambda: fetch(provider))


def _limit(cfg, key, default):
    value = cfg.get(key, default)
    return min(value, 1000) if type(value) is int and value >= 0 else 0


def _ledger(cost, limit):
    path = paths.DATA / "search_credits.db"
    if not cost and path.parent.exists() and not path.parent.is_dir():
        raise NotADirectoryError("Search ledger directory is unavailable")
    if not cost and not path.exists():
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS credits(month TEXT PRIMARY KEY, used INTEGER NOT NULL)")
        if cost:
            db.execute("BEGIN IMMEDIATE")
        month = datetime.now(UTC).strftime("%Y-%m")
        row = db.execute("SELECT used FROM credits WHERE month=?", (month,)).fetchone()
        used = row[0] if row else 0
        if cost:
            if used + cost > limit:
                raise RuntimeError("Tavily monthly credit limit reached")
            db.execute("INSERT OR REPLACE INTO credits VALUES(?,?)", (month, used + cost))
        return used + cost


async def reserve(cfg, state):
    depth = cfg.get("tavily_depth", "basic")
    if depth not in ("basic", "advanced"):
        raise ValueError("unsupported Tavily depth")
    cost = 2 if depth == "advanced" else 1
    if state.credits + cost > _limit(cfg, "tavily_task_credits", 3):
        raise RuntimeError("Tavily task credit limit reached")
    # Claim synchronously before yielding to other workers on the same loop.
    # An interrupted or ambiguously billed request still counts against the cap.
    state.credits += cost
    await asyncio.to_thread(_ledger, cost, _limit(cfg, "tavily_monthly_credits", 950))


async def budget_status(config):
    cfg = config.get("tools", {}).get("web", {})
    if not cfg.get("tavily_enabled", True) or not os.getenv("TAVILY_API_KEY"):
        return None
    limit = _limit(cfg, "tavily_monthly_credits", 950)
    try:
        used = await asyncio.to_thread(_ledger, 0, limit)
    except (OSError, sqlite3.Error):
        return {"unavailable": True}
    return {"reserved": used, "limit": limit, "remaining": max(0, limit - used)}
