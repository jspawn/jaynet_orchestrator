"""Run-local search reuse and installation-wide Tavily credit reservations."""
from __future__ import annotations

import asyncio
import copy
import os
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime

from runtime import paths


class SearchState:
    def __init__(self):
        self.credits = 0
        self.cache = {}
        self.pending = {}

    async def get(self, key, search, ttl):
        if ttl <= 0:
            return await search()
        expires, rows = self.cache.get(key, (0, None))
        if expires > time.monotonic():
            return copy.deepcopy(rows)
        if key in self.pending:
            return copy.deepcopy(await asyncio.shield(self.pending[key]))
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
