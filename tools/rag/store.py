"""RAG tools — local retrieval over your own documents (the read side of the
'world model').

Storage is SQLite (one more DB alongside trace/memory/kg) with embeddings kept
as float32 blobs; search is brute-force cosine in numpy. That's plenty for a
single-user corpus up to tens of thousands of chunks and keeps the stack
consistent and serverless. For a much larger corpus, swap the search backend
for qdrant/hnsw later — the tool interface stays the same.

Embeddings come from any OpenAI-compatible /v1/embeddings endpoint
(tools.rag.embed_url + embed_model) — point it at your Qwen3-Embedding server or
let it default to the LiteLLM proxy. An optional reranker (tools.rag.rerank_url,
e.g. your bge-reranker) re-orders candidates when configured.

Marked private. NOTE: the embedding/rerank HTTP calls could not be exercised in
the build sandbox; the chunking, storage and cosine ranking were tested with a
deterministic stub embedder.

Owner scoping (audit 2026-10-05 finding 3): chunks carry the writing run's
owner; web users index into and search only their own rows (same collection
name under two accounts is two collections), the ownerless CLI path sees
all, and the read tools' all_owners=true is the confirmation-gated escape —
see runtime/owner_scope.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import httpx
import numpy as np

from runtime.owner_scope import legacy_owner, owner_clause, scoped_owner
from runtime.tool_base import (
    Tool,
    ToolContext,
    ToolResult,
    empty_lookup_is_private,
    resolve_in_roots,
    work_roots,
)

_MAX_RAG_CHARS = 500_000
_MAX_RAG_CHUNKS = 500


def _cfg(ctx: ToolContext) -> dict:
    return ctx.config.get("tools", {}).get("rag", {})


def _db(ctx: ToolContext) -> sqlite3.Connection:
    from runtime.paths import RAG_DB
    path = _cfg(ctx).get("db_path", str(RAG_DB))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rag_doc(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collection TEXT NOT NULL,
            source TEXT DEFAULT '',
            chunk_idx INTEGER DEFAULT 0,
            text TEXT NOT NULL,
            dim INTEGER NOT NULL,
            embedding BLOB NOT NULL,
            ts TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rag_coll ON rag_doc(collection)")
    # Content-hash dedup for rag.index (re-indexing identical text must not
    # re-embed or double-store). Migrate DBs that predate the column — NULL
    # hashes simply never match and get re-embedded once.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(rag_doc)")}
    if "hash" not in cols:
        conn.execute("ALTER TABLE rag_doc ADD COLUMN hash TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rag_hash ON rag_doc(collection, hash)")
    # Migration: DBs from before owner scoping (audit finding 3). The
    # one-time UPDATE fires only inside this branch, so ownerless rows
    # written LATER by the CLI path are never re-assigned.
    if "owner" not in cols:
        conn.execute("ALTER TABLE rag_doc ADD COLUMN owner TEXT DEFAULT ''")
        legacy = legacy_owner(ctx.config)
        if legacy:
            conn.execute("UPDATE rag_doc SET owner = ? WHERE owner = ''",
                         (legacy,))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rag_owner ON rag_doc(owner, collection)")
    conn.commit()
    return conn


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def delete_owner(db_path: str, owner: str) -> int:
    """Delete every chunk owned by `owner` (account deletion cleanup —
    web/routes_admin.py). No-op when the DB file doesn't exist; ownerless ''
    rows (the CLI path) are untouched. Returns chunks removed."""
    if not Path(db_path).exists():
        return 0
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        try:
            cur = conn.execute("DELETE FROM rag_doc WHERE owner = ?", (owner,))
            conn.commit()
            return cur.rowcount
        except sqlite3.OperationalError:
            return 0      # table (or owner column) not created yet
    finally:
        conn.close()


def list_collections_for_owner(db_path: str, owner: str) -> list[dict]:
    """List RAG collections belonging to `owner` with chunk & source counts."""
    if not Path(db_path).exists():
        return []
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        try:
            rows = conn.execute(
                "SELECT collection, COUNT(*) AS chunks, "
                "COUNT(DISTINCT source) AS sources, MAX(ts) AS last_updated "
                "FROM rag_doc WHERE owner = ? "
                "GROUP BY collection ORDER BY collection",
                (owner,),
            ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()


def list_sources_for_owner(db_path: str, owner: str, collection: str) -> list[dict]:
    """List indexed document sources inside one owner-scoped collection."""
    if not Path(db_path).exists():
        return []
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        try:
            rows = conn.execute(
                "SELECT source, COUNT(*) AS chunks, MAX(ts) AS last_updated "
                "FROM rag_doc WHERE owner = ? AND collection = ? "
                "GROUP BY source ORDER BY last_updated DESC",
                (owner, collection),
            ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()


def delete_collection_for_owner(db_path: str, owner: str, collection: str) -> int:
    if not Path(db_path).exists():
        return 0
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        try:
            cur = conn.execute(
                "DELETE FROM rag_doc WHERE owner = ? AND collection = ?",
                (owner, collection),
            )
            conn.commit()
            return cur.rowcount
        except sqlite3.OperationalError:
            return 0
    finally:
        conn.close()


def delete_source_for_owner(db_path: str, owner: str, collection: str,
                            source: str) -> int:
    if not Path(db_path).exists():
        return 0
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        try:
            cur = conn.execute(
                "DELETE FROM rag_doc WHERE owner = ? AND collection = ? AND source = ?",
                (owner, collection, source),
            )
            conn.commit()
            return cur.rowcount
        except sqlite3.OperationalError:
            return 0
    finally:
        conn.close()


def _chunk(text: str, size: int, overlap: int) -> list[str]:
    text = text.strip()
    if len(text) <= size:
        return [text] if text else []
    step = max(1, size - overlap)
    return [text[i:i + size] for i in range(0, len(text), step)]


def _llm_headers(url: str, base: str, key_env: str | None) -> dict[str, str]:
    """Credentials only for our proxy or an explicitly named endpoint key."""
    if key_env and os.environ.get(key_env):
        return {"Authorization": "Bearer " + os.environ[key_env]}
    if url == base or url.startswith(base.rstrip("/") + "/"):
        return {"Authorization": "Bearer " + os.environ.get("LITELLM_MASTER_KEY", "")}
    return {}


async def _embed(texts: list[str], ctx: ToolContext) -> list[list[float]]:
    """Call an OpenAI-compatible /v1/embeddings endpoint. Mockable in tests."""
    cfg = _cfg(ctx)
    from runtime.paths import LITELLM_BASE
    base = ctx.config.get("orchestrator", {}).get("litellm_base", LITELLM_BASE)
    url = cfg.get("embed_url") or f"{base}/v1/embeddings"
    model = cfg.get("embed_model", "embedding")
    headers = _llm_headers(url, str(base), cfg.get("embed_api_key_env"))
    out: list[list[float]] = []
    async with httpx.AsyncClient(timeout=120) as client:
        for i in range(0, len(texts), 64):
            batch = texts[i:i + 64]
            r = await client.post(url, json={"model": model, "input": batch}, headers=headers)
            r.raise_for_status()
            data = r.json()
            out.extend(item["embedding"] for item in data["data"])
    return out


async def _rerank(query: str, docs: list[str], ctx: ToolContext) -> list[int] | None:
    """Optional rerank via a configured endpoint. Returns doc order (indices) or None."""
    cfg = _cfg(ctx)
    from runtime.paths import LITELLM_BASE
    base = ctx.config.get("orchestrator", {}).get("litellm_base", LITELLM_BASE)
    url = cfg.get("rerank_url")
    if not url:
        return None
    model = cfg.get("rerank_model", "reranker")
    headers = _llm_headers(url, str(base), cfg.get("rerank_api_key_env"))
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(url, json={"model": model, "query": query, "documents": docs},
                              headers=headers)
        r.raise_for_status()
        data = r.json()
    # Accept Cohere/Jina-style {"results":[{"index":i,"relevance_score":s},...]}
    results = data.get("results") or data.get("data")
    if not results:
        return None
    results = sorted(results, key=lambda x: x.get("relevance_score", x.get("score", 0)),
                     reverse=True)
    return [int(x["index"]) for x in results]


class RagIndex(Tool):
    name = "rag.index"
    description = ("Embed and store text into a named collection for later retrieval. "
                  "Provide raw `text` or a `path` to a text file. Chunks long input "
                  "automatically.")
    private = True
    parameters = {
        "type": "object",
        "properties": {
            "collection": {"type": "string", "description": "Collection name to add to."},
            "text": {"type": "string", "description": "Raw text to index."},
            "path": {"type": "string", "description": "Path to a text file to index."},
            "source": {"type": "string", "description": "Label for provenance (url/file/note)."},
        },
        "required": ["collection"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        cfg = _cfg(ctx)
        text = args.get("text")
        source = args.get("source", "")
        if args.get("path"):
            # Confine exactly like the fs.* tools: only files under this run's
            # work roots may be indexed. Without this, rag.index could chunk and
            # embed ~/.ssh/id_rsa into the store, where rag.search would serve it.
            try:
                p = resolve_in_roots(work_roots(ctx), args["path"])
            except (PermissionError, FileNotFoundError) as e:
                return ToolResult(status="error", result=None, error=str(e))
            if p.suffix.lower() in (".pdf", ".xlsx", ".docx"):
                # Documents convert to text first (doc.extract's light lane) —
                # offloaded to a worker thread with bounded extraction caps.
                try:
                    from tools.doc.extract import extract_text
                    text, meta = await asyncio.to_thread(
                        extract_text, p, max_chars=_MAX_RAG_CHARS)
                except ValueError as e:
                    return ToolResult(status="error", result=None, error=str(e))
                if meta.get("warning"):
                    return ToolResult(status="error", result=None,
                                      error=meta["warning"])
            else:
                def _read_bounded(path: Path) -> str:
                    with path.open("rb") as f:
                        return f.read(_MAX_RAG_CHARS + 1).decode("utf-8", errors="replace")
                text = await asyncio.to_thread(_read_bounded, p)
            source = source or str(p)
        if not text:
            return ToolResult(status="error", result=None, error="provide text or path")
        text_truncated = len(text) > _MAX_RAG_CHARS
        if text_truncated:
            text = text[:_MAX_RAG_CHARS]

        chunks = _chunk(text, int(cfg.get("chunk_size", 1200)), int(cfg.get("chunk_overlap", 150)))
        if not chunks:
            return ToolResult(status="error", result=None, error="nothing to index")
        if len(chunks) > _MAX_RAG_CHUNKS:
            chunks = chunks[:_MAX_RAG_CHUNKS]
            text_truncated = True

        # Dedup by content hash BEFORE embedding: re-indexing identical text
        # must not burn CPU embed calls or store duplicate rows. (Rows from
        # before the hash column have NULL and simply never match.)
        hashes = [hashlib.sha256(c.encode("utf-8")).hexdigest() for c in chunks]
        conn = _db(ctx)
        try:
            frag, fparams = owner_clause(ctx)
            existing = {r[0] for r in conn.execute(
                "SELECT hash FROM rag_doc WHERE collection = ? "
                f"AND hash IS NOT NULL{frag}",
                (args["collection"], *fparams))}
            seen: set[str] = set()
            keep: list[int] = []
            for i, h in enumerate(hashes):
                if h in existing or h in seen:
                    continue
                seen.add(h)
                keep.append(i)
            skipped = len(chunks) - len(keep)
            if not keep:
                return ToolResult(status="ok", result={
                    "collection": args["collection"], "chunks_indexed": 0,
                    "skipped_duplicates": skipped, "source": source,
                    "note": "all chunks already present in this collection"})
            try:
                vecs = await _embed([chunks[i] for i in keep], ctx)
            except Exception as e:
                return ToolResult(status="error", result=None, error=f"embed failed: {e}")

            ts = _now()
            owner = scoped_owner(ctx)
            for i, vec in zip(keep, vecs):
                arr = np.asarray(vec, dtype=np.float32)
                conn.execute(
                    "INSERT INTO rag_doc(collection, source, chunk_idx, text, dim,"
                    " embedding, ts, hash, owner)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (args["collection"], source, i, chunks[i], arr.shape[0],
                     arr.tobytes(), ts, hashes[i], owner),
                )
            conn.commit()
            return ToolResult(status="ok", result={
                "collection": args["collection"], "chunks_indexed": len(keep),
                "skipped_duplicates": skipped,
                "truncated": text_truncated,
                "source": source, "dim": int(np.asarray(vecs[0]).shape[0])})
        finally:
            conn.close()


class RagSearch(Tool):
    name = "rag.search"
    description = ("Retrieve the most relevant chunks for a query from a collection "
                  "(or all collections). Returns text + similarity score + source. "
                  "Set rerank=true to re-order with the configured reranker, or "
                  "min_score to reject weak evidence and require abstention. "
                  "Nothing relevant in the chunks → say exactly that the "
                  "collection does not cover it — do not interpolate. Scoped to "
                  "YOUR chunks; all_owners=true is an admin/debug escape hatch "
                  "that searches every user's collections.")
    private = True
    read_only = True

    def result_is_private(self, result: ToolResult, args: dict,
                          context: ToolContext) -> bool:
        return empty_lookup_is_private(
            self, result, args, context, list_key="matches",
            extra_leak_check=lambda p: (
                bool(p.get("graph_excerpt"))
                or "Available collections:" in str(p.get("note") or "")
            ))

    def needs_confirmation(self, args: dict, context: ToolContext) -> bool:
        # all_owners lifts the owner filter (audit finding 3).
        return bool(args.get("all_owners"))

    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "collection": {"type": "string", "description": "Restrict to this collection. "
                           "Omit to search all."},
            "top_k": {"type": "integer", "default": 5, "minimum": 1, "maximum": 30},
            "rerank": {"type": "boolean", "default": False},
            "min_score": {"type": "number", "default": -1, "minimum": -1, "maximum": 1,
                          "description": "Optional minimum cosine score. If no chunk "
                                         "passes, abstain instead of inferring an answer."},
            "all_owners": {"type": "boolean", "default": False,
                           "description": "Admin/debug escape hatch: search all "
                                          "users' chunks instead of only your own."},
        },
        "required": ["query"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        # Check the collection FIRST — if there's nothing to search, say so without
        # ever calling the embedder (a missing collection must not 400 on embed).
        all_owners = bool(args.get("all_owners"))
        frag, fparams = owner_clause(ctx, all_owners)
        conn = _db(ctx)
        try:
            if args.get("collection"):
                rows = conn.execute(
                    "SELECT id, collection, source, dim, embedding FROM rag_doc "
                    f"WHERE collection = ?{frag}",
                    (args["collection"], *fparams)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, collection, source, dim, embedding FROM rag_doc "
                    f"WHERE 1=1{frag}", fparams).fetchall()
            if not rows:
                avail = [r[0] for r in conn.execute(
                    "SELECT DISTINCT collection FROM rag_doc "
                    f"WHERE 1=1{frag} ORDER BY collection", fparams).fetchall()]
        finally:
            conn.close()

        if not rows:
            if not avail:
                note = ("no collections have been indexed yet — nothing to search. "
                        "Use rag.index first, or rely on the conversation/web instead.")
            elif args.get("collection"):
                note = (f"collection '{args['collection']}' not found. "
                        f"Available collections: {', '.join(avail)}.")
            else:
                note = "no matching documents."
            return ToolResult(status="ok", result={"matches": [], "count": 0, "note": note})

        # Only now do we need the embedder.
        try:
            qvec = (await _embed([args["query"]], ctx))[0]
        except Exception as e:
            return ToolResult(status="error", result=None, error=(
                f"the embedding server call failed ({e}). The RAG embedder may not be "
                f"running — start one with serve.start(kind='embedding', wire_rag=true), "
                f"or check tools.rag.embed_url. (rag.* needs an embedding server.)"))
        q = np.asarray(qvec, dtype=np.float32)
        qn = q / (np.linalg.norm(q) + 1e-8)
        rows = [r for r in rows if int(r["dim"]) == q.size]
        if not rows:
            return ToolResult(status="ok", result={
                "matches": [], "count": 0,
                "note": "no chunks match the query embedding dimension"})

        mat = np.stack([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows])
        norms = np.linalg.norm(mat, axis=1, keepdims=True) + 1e-8
        sims = (mat / norms) @ qn
        top_k = min(int(args.get("top_k", 5)), len(rows))
        min_score = float(args.get("min_score", -1))
        # Threshold before reranking: a reranker must not resurrect weak evidence.
        eligible = [i for i in np.argsort(-sims) if sims[i] >= min_score]
        below_threshold = len(rows) - len(eligible)
        # over-fetch when reranking so the reranker has candidates to work with
        fetch = min(len(eligible), top_k * 4 if args.get("rerank") else top_k)
        order = eligible[:fetch]

        cand_ids = [int(rows[i]["id"]) for i in order]
        text_by_id = {}
        if cand_ids:
            conn = _db(ctx)
            try:
                marks = ",".join("?" for _ in cand_ids)
                text_by_id = {int(r["id"]): r["text"] for r in conn.execute(
                    f"SELECT id, text FROM rag_doc WHERE id IN ({marks})", cand_ids)}
            finally:
                conn.close()
        cand = [{"id": int(rows[i]["id"]), "collection": rows[i]["collection"],
                 "source": rows[i]["source"], "score": round(float(sims[i]), 4),
                 "text": text_by_id.get(int(rows[i]["id"]), "")} for i in order]

        if args.get("rerank") and cand:
            try:
                new_order = await _rerank(args["query"], [c["text"] for c in cand], ctx)
                if new_order:
                    cand = [cand[i] for i in new_order if 0 <= i < len(cand)]
            except Exception:
                pass  # reranker optional; fall back to cosine order
        cand = cand[:top_k]
        for c in cand:
            if len(c["text"]) > 800:
                c["text"] = c["text"][:800] + "…"
        result = {"query": args["query"], "count": len(cand), "matches": cand}
        if "min_score" in args:
            result["min_score"] = min_score
            result["below_threshold"] = below_threshold
            if not cand:
                result["note"] = (
                    f"no chunks met min_score={min_score}; the collection does not "
                    "cover this query at the requested confidence — do not infer an answer.")
        # Knowledge-surface bridge: a project-bound run lets plugins (the
        # graphify project graph) attach a compact excerpt of project-local
        # structure related to the hits. owner/pid/projects_dir come from the
        # run context, never from args — cross-user scoping holds by
        # construction. No plugin → fire returns [] → plain chunk hits.
        pid = getattr(ctx, "project_id", None)
        if pid and cand:
            from runtime import hooks
            projects_dir = (ctx.config.get("web") or {}).get("projects_dir")
            if not projects_dir:
                from runtime.paths import PROJECTS_DIR
                projects_dir = str(PROJECTS_DIR)
            excerpts = [t for t in hooks.fire("rag_excerpt", ctx.owner, pid,
                                              cand, projects_dir) if t]
            if excerpts:
                result["graph_excerpt"] = "\n".join(excerpts)
        return ToolResult(status="ok", result=result)


class RagCollections(Tool):
    name = "rag.collections"
    description = ("List indexed collections with chunk counts. Scoped to YOUR "
                  "chunks; all_owners=true is an admin/debug escape hatch that "
                  "lists every user's collections.")
    private = True
    read_only = True

    def result_is_private(self, result: ToolResult, args: dict,
                          context: ToolContext) -> bool:
        return empty_lookup_is_private(
            self, result, args, context, list_key="collections",
            extra_leak_check=lambda p: (
                bool(p.get("graph_excerpt"))
                or "Available collections:" in str(p.get("note") or "")
            ))

    def needs_confirmation(self, args: dict, context: ToolContext) -> bool:
        # all_owners lifts the owner filter (audit finding 3).
        return bool(args.get("all_owners"))

    parameters = {
        "type": "object",
        "properties": {
            "all_owners": {"type": "boolean", "default": False,
                           "description": "Admin/debug escape hatch: list all "
                                          "users' collections instead of only "
                                          "your own."},
        },
        "required": [],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        conn = _db(ctx)
        try:
            frag, params = owner_clause(ctx, bool(args.get("all_owners")))
            rows = conn.execute(
                "SELECT collection, COUNT(*) AS chunks, COUNT(DISTINCT source) AS sources "
                f"FROM rag_doc WHERE 1=1{frag} "
                "GROUP BY collection ORDER BY collection", params).fetchall()
            return ToolResult(status="ok", result={"collections": [dict(r) for r in rows]})
        finally:
            conn.close()


class RagDelete(Tool):
    name = "rag.delete"
    description = "Delete an entire collection (all its chunks)."
    private = True
    requires_confirmation = True
    parameters = {
        "type": "object",
        "properties": {"collection": {"type": "string"}},
        "required": ["collection"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        conn = _db(ctx)
        try:
            frag, params = owner_clause(ctx)
            cur = conn.execute(
                f"DELETE FROM rag_doc WHERE collection = ?{frag}",
                (args["collection"], *params))
            conn.commit()
            return ToolResult(status="ok", result={"collection": args["collection"],
                                                    "deleted_chunks": cur.rowcount})
        finally:
            conn.close()
