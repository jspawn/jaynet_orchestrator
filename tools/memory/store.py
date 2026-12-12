"""Persistent memory — the orchestrator's read/write 'world model' substrate.

Unlike RAG (read-only retrieval over documents) this is state the agent
*maintains* across runs: facts it learned, decisions it made, notes to its
future self. Backed by SQLite with FTS5 full-text search (falls back to LIKE if
FTS5 isn't compiled in). Marked private — it's your accumulated knowledge and
should not auto-forward to cloud LLMs.

Pair with kg.* (entities + relations) when you want structure; use memory.* for
free-form notes and facts.

Owner scoping (audit 2026-10-05 finding 3): every entry carries the writing
run's owner; web users see only their own entries, the ownerless CLI path
sees all, and the read tools' all_owners=true is the confirmation-gated
escape — see runtime/owner_scope.py for the exact policy.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

from runtime.owner_scope import legacy_owner, owner_clause, scoped_owner
from runtime.tool_base import Tool, ToolContext, ToolResult, empty_lookup_is_private

log = logging.getLogger(__name__)

_FTS_EXPLICIT_RE = re.compile(r'["()*:^]|\b(?:AND|NOT|NEAR)\b')
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_OR_SPLIT_RE = re.compile(r"\s+OR\s+")


def _db_path(ctx: ToolContext) -> str:
    from runtime.paths import MEMORY_DB
    return (ctx.config.get("tools", {}).get("memory", {})
            .get("db_path", str(MEMORY_DB)))


def _rerank_cfg(ctx: ToolContext) -> tuple[str | None, str, str | None]:
    """Resolve reranker endpoint: tools.memory overrides tools.rag."""
    tools_cfg = ctx.config.get("tools", {}) or {}
    mem_cfg = tools_cfg.get("memory", {}) or {}
    rag_cfg = tools_cfg.get("rag", {}) or {}
    url = mem_cfg.get("rerank_url") or rag_cfg.get("rerank_url")
    model = mem_cfg.get("rerank_model") or rag_cfg.get("rerank_model", "reranker")
    key_env = mem_cfg.get("rerank_api_key_env") or rag_cfg.get("rerank_api_key_env")
    return (str(url) if url else None), str(model), (str(key_env) if key_env else None)


def _rerank_headers(url: str, ctx: ToolContext, key_env: str | None) -> dict[str, str]:
    if key_env and os.environ.get(key_env):
        return {"Authorization": "Bearer " + os.environ[key_env]}
    from runtime.paths import LITELLM_BASE
    base = str(ctx.config.get("orchestrator", {}).get("litellm_base", LITELLM_BASE))
    if url == base or url.startswith(base.rstrip("/") + "/"):
        return {"Authorization": "Bearer " + os.environ.get("LITELLM_MASTER_KEY", "")}
    return {}


async def _rerank_scored(query: str, docs: list[str],
                         ctx: ToolContext) -> list[tuple[int, float]] | None:
    """Optional local rerank returning [(index, score), ...] sorted descending.

    Fails open (returns None) when no rerank_url is configured or the endpoint
    is unreachable, so memory search never breaks if the reranker is stopped.
    """
    url, model, key_env = _rerank_cfg(ctx)
    if not url or not docs:
        return None
    headers = _rerank_headers(url, ctx, key_env)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(
                url,
                json={"model": model, "query": query, "documents": docs},
                headers=headers,
            )
            r.raise_for_status()
            data = r.json()
    except Exception as exc:
        log.debug("memory rerank skipped (%s): %s", url, exc)
        return None
    results = data.get("results") or data.get("data")
    if not isinstance(results, list) or not results:
        return None
    scored: list[tuple[int, float]] = []
    for item in results:
        if not isinstance(item, dict) or "index" not in item:
            continue
        idx = int(item["index"])
        if 0 <= idx < len(docs):
            raw_score = item.get("relevance_score")
            if raw_score is None:
                raw_score = item.get("score")
            score = float(raw_score) if raw_score is not None else 0.0
            scored.append((idx, score))
    if not scored:
        return None
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored


def _extract_plain_terms(query: str) -> list[str] | None:
    """Return deduplicated lowercase terms for plain or flat-OR queries.

    Returns None when the caller used explicit FTS5 syntax (AND/NOT/NEAR/quotes/
    parens/column prefixes) so raw FTS5 queries run verbatim.
    """
    q = (query or "").strip()
    if not q or _FTS_EXPLICIT_RE.search(q):
        return None
    parts = _OR_SPLIT_RE.split(q) if " OR " in q else [q]
    terms: list[str] = []
    for part in parts:
        for tok in _TOKEN_RE.findall(part.lower()):
            clean = tok.strip("_")
            if clean and clean not in terms:
                terms.append(clean)
    return terms if terms else None


def _term_hits(term: str, tokens: set[str]) -> bool:
    """Stem-tolerant token match (mirrors FTS5 porter stemming cheaply)."""
    if term in tokens:
        return True
    if len(term) <= 3:
        return (term + "s") in tokens
    return any(w.startswith(term) or (len(w) >= 4 and term.startswith(w))
               for w in tokens)


def _score_row_overlap(row: dict, terms: list[str]) -> tuple[int, bool]:
    """Count distinct matched query terms and detect explicit tag hits."""
    tag_tokens = {t.strip("_") for t in _TOKEN_RE.findall((row.get("tags") or "").lower())}
    body_tokens = {t.strip("_") for t in _TOKEN_RE.findall((row.get("content") or "").lower())}
    all_tokens = tag_tokens | body_tokens
    matched = sum(1 for term in terms if _term_hits(term, all_tokens))
    tag_hit = any(_term_hits(term, tag_tokens) for term in terms) if tag_tokens else False
    return matched, tag_hit


def _connect(ctx: ToolContext) -> sqlite3.Connection:
    path = _db_path(ctx)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    _ensure_schema(conn, legacy_owner(ctx.config))
    return conn


def _has_fts(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_fts'"
    ).fetchone()
    return row is not None


def _ensure_schema(conn: sqlite3.Connection, legacy: str = "") -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS memory(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            epoch REAL NOT NULL,
            kind TEXT DEFAULT 'note',
            tags TEXT DEFAULT '',
            content TEXT NOT NULL,
            source TEXT DEFAULT ''
        )
    """)
    # Migration: DBs from before owner scoping (audit finding 3). The
    # one-time UPDATE fires only inside this branch, so ownerless rows
    # written LATER by the CLI path are never re-assigned.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(memory)")}
    if "owner" not in cols:
        conn.execute("ALTER TABLE memory ADD COLUMN owner TEXT DEFAULT ''")
        if legacy:
            conn.execute("UPDATE memory SET owner = ? WHERE owner = ''",
                         (legacy,))
    # Try to build an FTS5 mirror with porter stemming. If an older DB has
    # default unicode61 without porter, rebuild the virtual table once so
    # inflections ("pick"/"picked", "server"/"servers") match cleanly.
    try:
        fts_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_fts'"
        ).fetchone()
        need_rebuild = fts_row is not None and "porter" not in (fts_row[0] or "").lower()
        if need_rebuild:
            conn.executescript("""
                DROP TRIGGER IF EXISTS memory_ai;
                DROP TRIGGER IF EXISTS memory_ad;
                DROP TRIGGER IF EXISTS memory_au;
                DROP TABLE IF EXISTS memory_fts;
            """)
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                content, tags, content='memory', content_rowid='id',
                tokenize='porter unicode61'
            )
        """)
        conn.executescript("""
            CREATE TRIGGER IF NOT EXISTS memory_ai AFTER INSERT ON memory BEGIN
                INSERT INTO memory_fts(rowid, content, tags)
                VALUES (new.id, new.content, new.tags);
            END;
            CREATE TRIGGER IF NOT EXISTS memory_ad AFTER DELETE ON memory BEGIN
                INSERT INTO memory_fts(memory_fts, rowid, content, tags)
                VALUES ('delete', old.id, old.content, old.tags);
            END;
            CREATE TRIGGER IF NOT EXISTS memory_au AFTER UPDATE ON memory BEGIN
                INSERT INTO memory_fts(memory_fts, rowid, content, tags)
                VALUES ('delete', old.id, old.content, old.tags);
                INSERT INTO memory_fts(rowid, content, tags)
                VALUES (new.id, new.content, new.tags);
            END;
        """)
        if need_rebuild:
            conn.execute("INSERT INTO memory_fts(memory_fts) VALUES('rebuild')")
    except sqlite3.OperationalError:
        pass
    conn.commit()


def _now() -> tuple[str, float]:
    t = time.time()
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), t


def delete_owner(db_path: str, owner: str) -> int:
    """Delete every memory row owned by `owner` (account deletion cleanup —
    web/routes_admin.py). No-op when the DB file doesn't exist; never creates
    it. Ownerless '' rows (the CLI path) are untouched."""
    if not Path(db_path).exists():
        return 0
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        _ensure_schema(conn)
        cur = conn.execute("DELETE FROM memory WHERE owner = ?", (owner,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def _open_for_user(db_path: str, legacy: str = "") -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    _ensure_schema(conn, legacy)
    return conn


def list_for_owner(db_path: str, owner: str, *, query: str = "",
                   kind: str = "", limit: int = 100, offset: int = 0,
                   legacy: str = "") -> dict:
    """Owner-scoped memory listing & search for the web Memory UI."""
    if not Path(db_path).exists():
        return {"items": [], "total": 0, "kinds": []}
    conn = _open_for_user(db_path, legacy)
    try:
        where = ["owner = ?"]
        params: list = [owner]
        if kind:
            where.append("kind = ?")
            params.append(kind)
        q = (query or "").strip()
        if q:
            like = f"%{q}%"
            where.append("(content LIKE ? OR tags LIKE ? OR source LIKE ?)")
            params.extend([like, like, like])
        clause = " AND ".join(where)
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM memory WHERE {clause}", params).fetchone()[0])
        rows = conn.execute(
            "SELECT id, ts, epoch, kind, tags, content, source FROM memory "
            f"WHERE {clause} ORDER BY epoch DESC LIMIT ? OFFSET ?",
            (*params, max(1, min(limit, 500)), max(0, offset)),
        ).fetchall()
        kinds = [str(r[0]) for r in conn.execute(
            "SELECT DISTINCT kind FROM memory WHERE owner = ? AND kind != '' "
            "ORDER BY kind", (owner,)).fetchall()]
        return {"items": [dict(r) for r in rows], "total": total, "kinds": kinds}
    finally:
        conn.close()


def create_for_owner(db_path: str, owner: str, *, content: str,
                     kind: str = "note", tags: str = "",
                     source: str = "user", legacy: str = "") -> dict:
    """Create one owner-scoped memory entry from the web Memory UI."""
    ts, epoch = _now()
    conn = _open_for_user(db_path, legacy)
    try:
        cur = conn.execute(
            "INSERT INTO memory(ts, epoch, kind, tags, content, source, owner) "
            "VALUES (?,?,?,?,?,?,?)",
            (ts, epoch, (kind or "note").strip()[:40] or "note",
             (tags or "").strip()[:300], content.strip()[:8000],
             (source or "user").strip()[:200], owner),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id, ts, epoch, kind, tags, content, source FROM memory "
            "WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def update_for_owner(db_path: str, owner: str, entry_id: int, *,
                     content: str, kind: str | None = None,
                     tags: str | None = None, legacy: str = "") -> dict | None:
    """Update an existing memory entry owned by `owner`. None if missing."""
    if not Path(db_path).exists():
        return None
    conn = _open_for_user(db_path, legacy)
    try:
        cur_row = conn.execute(
            "SELECT id, kind, tags FROM memory WHERE id = ? AND owner = ?",
            (entry_id, owner)).fetchone()
        if not cur_row:
            return None
        new_kind = ((kind or "note").strip()[:40] or "note") if kind is not None else cur_row["kind"]
        new_tags = (tags or "").strip()[:300] if tags is not None else cur_row["tags"]
        conn.execute(
            "UPDATE memory SET content = ?, kind = ?, tags = ? "
            "WHERE id = ? AND owner = ?",
            (content.strip()[:8000], new_kind, new_tags, entry_id, owner),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id, ts, epoch, kind, tags, content, source FROM memory "
            "WHERE id = ? AND owner = ?", (entry_id, owner)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def delete_for_owner(db_path: str, owner: str, entry_id: int,
                     legacy: str = "") -> bool:
    """Delete one memory entry owned by `owner`."""
    if not Path(db_path).exists():
        return False
    conn = _open_for_user(db_path, legacy)
    try:
        cur = conn.execute(
            "DELETE FROM memory WHERE id = ? AND owner = ?", (entry_id, owner))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


class MemoryAppend(Tool):
    name = "memory.append"
    description = ("Save a note/fact/decision to persistent memory for recall in "
                  "future runs. Use kind to categorise (note, fact, decision, todo, "
                  "config) and tags for retrieval.")
    private = True
    parameters = {
        "type": "object",
        "properties": {
            "content": {"type": "string", "description": "The text to remember."},
            "kind": {"type": "string", "default": "note",
                     "description": "note | fact | decision | todo | config | ..."},
            "tags": {"type": "string", "default": "",
                     "description": "Space- or comma-separated tags."},
            "source": {"type": "string", "default": "",
                       "description": "Where this came from (job id, url, file...)."},
        },
        "required": ["content"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        ts, epoch = _now()
        conn = _connect(ctx)
        try:
            cur = conn.execute(
                "INSERT INTO memory(ts, epoch, kind, tags, content, source, owner) "
                "VALUES (?,?,?,?,?,?,?)",
                (ts, epoch, args.get("kind", "note"), args.get("tags", ""),
                 args["content"], args.get("source", ""), scoped_owner(ctx)),
            )
            conn.commit()
            return ToolResult(status="ok", result={"id": cur.lastrowid, "ts": ts})
        finally:
            conn.close()


class MemorySearch(Tool):
    name = "memory.search"
    description = ("Full-text search persistent memory. Returns matching entries, "
                  "most relevant first. Optionally filter by kind. Scoped to YOUR "
                  "entries; all_owners=true is an admin/debug escape hatch that "
                  "searches every user's memory.")
    private = True
    read_only = True

    def result_is_private(self, result: ToolResult, args: dict,
                          context: ToolContext) -> bool:
        return empty_lookup_is_private(
            self, result, args, context, list_key="matches")

    def needs_confirmation(self, args: dict, context: ToolContext) -> bool:
        # all_owners lifts the owner filter — a cross-user read of another
        # account's notes (audit finding 3; mirrors trace.query's gate).
        return bool(args.get("all_owners"))

    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search terms (natural text or FTS5 syntax)."},
            "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
            "kind": {"type": "string", "description": "Optional kind filter."},
            "all_owners": {"type": "boolean", "default": False,
                           "description": "Admin/debug escape hatch: search all "
                                          "users' entries instead of only your own."},
            "min_overlap": {"type": "integer", "minimum": 1, "maximum": 8,
                            "description": "Minimum distinct query terms a match must cover "
                                           "(tags always qualify; ignored for explicit FTS5 syntax)."},
            "rerank": {"type": "boolean", "default": False,
                       "description": "Re-score and filter candidates with the configured local "
                                      "reranker when available."},
            "raw_query": {"type": "string",
                          "description": "Optional natural-language question for reranking."},
            "min_rerank_score": {"type": "number", "minimum": 0.0, "maximum": 1.0,
                                 "description": "Drop reranked matches below this relevance score."},
        },
        "required": ["query"],
    }

    def _fts_fetch(self, conn: sqlite3.Connection, match_expr: str,
                   ctx: ToolContext, *, all_owners: bool, kind: str | None,
                   limit: int) -> list[dict]:
        # Weight tags 2.5x above body content so tagged memories surface first.
        sql = ("SELECT m.id, m.ts, m.epoch, m.kind, m.tags, m.content, m.source, "
               "bm25(memory_fts, 1.0, 2.5) AS bm25_rank "
               "FROM memory_fts f JOIN memory m ON m.id = f.rowid "
               "WHERE memory_fts MATCH ? ")
        params: list = [match_expr]
        frag, fparams = owner_clause(ctx, all_owners, "m.owner")
        sql += frag + " "
        params += fparams
        if kind:
            sql += "AND m.kind = ? "
            params.append(kind)
        sql += "ORDER BY bm25_rank ASC, m.epoch DESC LIMIT ?"
        params.append(limit)
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        except sqlite3.OperationalError:
            return []

    def _like_fetch(self, conn: sqlite3.Connection, q: str,
                    ctx: ToolContext, *, all_owners: bool, kind: str | None,
                    limit: int) -> list[dict]:
        sql = ("SELECT id, ts, epoch, kind, tags, content, source FROM memory "
               "WHERE content LIKE ? ")
        params: list = [f"%{q}%"]
        frag, fparams = owner_clause(ctx, all_owners)
        sql += frag + " "
        params += fparams
        if kind:
            sql += "AND kind = ? "
            params.append(kind)
        sql += "ORDER BY epoch DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def _tiered_fts(self, conn: sqlite3.Connection, terms: list[str],
                    ctx: ToolContext, *, all_owners: bool, kind: str | None,
                    fetch_limit: int) -> list[tuple[dict, int, bool]]:
        """Tier 1: AND over top distinctive terms; Tier 2: oversampled OR."""
        seen: dict[int, dict] = {}
        if len(terms) >= 2:
            and_expr = " AND ".join(terms[:4])
            for row in self._fts_fetch(conn, and_expr, ctx,
                                       all_owners=all_owners, kind=kind,
                                       limit=fetch_limit):
                seen[row["id"]] = row
        if len(seen) < fetch_limit:
            or_expr = " OR ".join(terms)
            for row in self._fts_fetch(conn, or_expr, ctx,
                                       all_owners=all_owners, kind=kind,
                                       limit=fetch_limit):
                seen.setdefault(row["id"], row)
        ranked: list[tuple[dict, int, bool]] = []
        for row in seen.values():
            matched, tag_hit = _score_row_overlap(row, terms)
            ranked.append((row, matched, tag_hit))
        ranked.sort(key=lambda item: (
            -item[1], -int(item[2]),
            float(item[0].get("bm25_rank", 0.0)),
            -float(item[0].get("epoch", 0.0)),
        ))
        return ranked

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        q = args["query"]
        limit = int(args.get("limit", 10))
        kind = args.get("kind")
        all_owners = bool(args.get("all_owners"))
        min_overlap = max(1, int(args.get("min_overlap") or 1))
        want_rerank = bool(args.get("rerank", False))
        raw_query = str(args.get("raw_query") or "").strip()
        min_rerank = args.get("min_rerank_score")
        min_rerank_f = float(min_rerank) if min_rerank is not None else None
        fetch_limit = min(50, max(limit * 5, 15)) if want_rerank else min(50, max(limit * 4, 12))

        terms = _extract_plain_terms(q)
        conn = _connect(ctx)
        try:
            ranked_rows: list[tuple[dict, int, bool]] = []
            used_fts = False
            if _has_fts(conn):
                used_fts = True
                if terms:
                    ranked_rows = self._tiered_fts(
                        conn, terms, ctx, all_owners=all_owners, kind=kind,
                        fetch_limit=fetch_limit)
                else:
                    raw = self._fts_fetch(conn, q, ctx, all_owners=all_owners,
                                          kind=kind, limit=fetch_limit)
                    ranked_rows = [(r, 1, False) for r in raw]
            if not ranked_rows and not (used_fts and terms and min_overlap > 1):
                fallback = self._like_fetch(conn, q, ctx, all_owners=all_owners,
                                            kind=kind, limit=limit)
                ranked_rows = [(r, 1, False) for r in fallback]
        finally:
            conn.close()

        # Layer 3a: optional local reranker scores candidates against raw_query
        # and drops irrelevant hits below min_rerank_score. When reranker is
        # disabled or unreachable, enforce the FTS min_overlap quorum instead.
        reranked_out: list[dict] | None = None
        if want_rerank and ranked_rows:
            docs = [
                (f"[{r.get('kind') or 'note'}] ({r['tags']}) {r.get('content') or ''}"
                 if r.get("tags")
                 else f"[{r.get('kind') or 'note'}] {r.get('content') or ''}")[:1200]
                for r, _, _ in ranked_rows
            ]
            scored = await _rerank_scored(raw_query or q, docs, ctx)
            if scored is not None:
                reranked_out = []
                for idx, score in scored:
                    if min_rerank_f is not None and score < min_rerank_f:
                        continue
                    row = dict(ranked_rows[idx][0])
                    row["relevance_score"] = round(score, 4)
                    reranked_out.append(row)
                    if len(reranked_out) >= limit:
                        break

        if reranked_out is not None:
            out = reranked_out
        else:
            effective_min = min(min_overlap, len(terms)) if terms else 1
            filtered = [
                r for r, matched, tag_hit in ranked_rows
                if matched >= effective_min or tag_hit
            ]
            out = filtered[:limit]

        for r in out:
            r.pop("bm25_rank", None)
            r.pop("epoch", None)
            if len(r["content"]) > 600:
                r["content"] = r["content"][:600] + "…"
        return ToolResult(status="ok", result={"matches": out, "count": len(out)})


class MemoryGet(Tool):
    name = "memory.get"
    description = "Fetch a single memory entry by id (full content, untruncated)."
    private = True
    read_only = True
    parameters = {
        "type": "object",
        "properties": {"id": {"type": "integer"}},
        "required": ["id"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        conn = _connect(ctx)
        try:
            frag, params = owner_clause(ctx)
            row = conn.execute(
                "SELECT id, ts, kind, tags, content, source FROM memory "
                f"WHERE id = ?{frag}",
                (int(args["id"]), *params),
            ).fetchone()
            if not row:
                return ToolResult(status="error", result=None,
                                  error=f"no memory with id {args['id']}")
            return ToolResult(status="ok", result=dict(row))
        finally:
            conn.close()


class MemoryList(Tool):
    name = "memory.list"
    description = ("List recent memory entries, newest first. Optionally filter by "
                  "kind. Scoped to YOUR entries; all_owners=true is an admin/debug "
                  "escape hatch that lists every user's memory.")
    private = True
    read_only = True

    def result_is_private(self, result: ToolResult, args: dict,
                          context: ToolContext) -> bool:
        return empty_lookup_is_private(
            self, result, args, context, list_key="entries")

    def needs_confirmation(self, args: dict, context: ToolContext) -> bool:
        # all_owners lifts the owner filter (audit finding 3).
        return bool(args.get("all_owners"))

    parameters = {
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
            "kind": {"type": "string"},
            "all_owners": {"type": "boolean", "default": False,
                           "description": "Admin/debug escape hatch: list all "
                                          "users' entries instead of only your own."},
        },
        "required": [],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        conn = _connect(ctx)
        try:
            all_owners = bool(args.get("all_owners"))
            frag, params = owner_clause(ctx, all_owners)
            sql = "SELECT id, ts, kind, tags, content, source FROM memory "
            sql += f"WHERE 1=1{frag} "
            if args.get("kind"):
                sql += "AND kind = ? "
                params.append(args["kind"])
            sql += "ORDER BY epoch DESC LIMIT ?"
            params.append(int(args.get("limit", 20)))
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
            for r in rows:
                if len(r["content"]) > 300:
                    r["content"] = r["content"][:300] + "…"
            return ToolResult(status="ok", result={"entries": rows, "count": len(rows)})
        finally:
            conn.close()


class MemoryDelete(Tool):
    name = "memory.delete"
    description = "Delete a memory entry by id."
    private = True
    requires_confirmation = True
    parameters = {
        "type": "object",
        "properties": {"id": {"type": "integer"}},
        "required": ["id"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        conn = _connect(ctx)
        try:
            frag, params = owner_clause(ctx)
            cur = conn.execute(
                f"DELETE FROM memory WHERE id = ?{frag}",
                (int(args["id"]), *params))
            conn.commit()
            if cur.rowcount == 0:
                return ToolResult(status="error", result=None,
                                  error=f"no memory with id {args['id']}")
            return ToolResult(status="ok", result={"deleted": int(args["id"])})
        finally:
            conn.close()
