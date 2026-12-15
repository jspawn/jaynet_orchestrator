"""Owner scoping for the knowledge stores (audit 2026-10-05 finding 3).

memory/kg/rag rows carry the writing run's owner: one account's reads never
return another's entries, all_owners=true is the ADMIN-ONLY escape (same
mechanics as trace.query/trace.mine — a non-admin ctx is refused with
PermissionError), the ownerless CLI path is unfiltered, and rows from before
the owner column migrate to the first admin account in the users DB.
pageindex storage is per-account.
"""
import asyncio
import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

from runtime.owner_scope import legacy_owner
from runtime.tool_base import ToolContext
from tools.kg.graph import (
    KgAddRelation,
    KgAlias,
    KgAssociate,
    KgNeighbors,
    KgQuery,
    KgUpsertEntity,
    delete_owner,
)
from tools.memory.store import (
    MemoryAppend,
    MemoryDelete,
    MemoryGet,
    MemoryList,
    MemorySearch,
)
from tools.rag import store as rag_store
from tools.rag.store import RagCollections, RagDelete, RagIndex, RagSearch


def _run(tool, args, ctx):
    return asyncio.run(tool.execute(args, ctx))


def _ctx(tmp_path, owner=None, extra_cfg=None, is_admin=True):
    cfg = {"tools": {"memory": {"db_path": str(tmp_path / "mem.db")},
                     "rag": {"db_path": str(tmp_path / "rag.db")}}}
    cfg.update(extra_cfg or {})
    return ToolContext(request_id="t", budget=None, config=cfg, owner=owner,
                       is_admin=is_admin)


def _users_db(tmp_path, admin="root"):
    db = tmp_path / "users.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE users(username TEXT, is_admin INTEGER)")
    conn.execute("INSERT INTO users VALUES ('root', 1)")
    conn.execute("INSERT INTO users VALUES ('bob', 0)")
    conn.commit()
    conn.close()
    return db


# ---- memory ---------------------------------------------------------------

def test_memory_owner_isolation_and_escape(tmp_path):
    alice = _ctx(tmp_path, "alice")
    bob = _ctx(tmp_path, "bob")
    cli = _ctx(tmp_path)
    aid = _run(MemoryAppend(), {"content": "alice secret note"}, alice).result["id"]
    _run(MemoryAppend(), {"content": "bob note"}, bob)

    # Each sees only their own; the ownerless path sees everything.
    assert _run(MemorySearch(), {"query": "secret"}, bob).result["count"] == 0
    assert _run(MemorySearch(), {"query": "secret"}, alice).result["count"] == 1
    assert _run(MemoryList(), {}, bob).result["count"] == 1
    assert _run(MemoryList(), {}, cli).result["count"] == 2
    # all_owners is the escape hatch.
    r = _run(MemorySearch(), {"query": "secret", "all_owners": True}, bob)
    assert r.result["count"] == 1
    # get/delete are owner-filtered too (no id-fishing across accounts).
    assert _run(MemoryGet(), {"id": aid}, bob).status == "error"
    assert _run(MemoryDelete(), {"id": aid}, bob).status == "error"
    assert _run(MemoryGet(), {"id": aid}, alice).status == "ok"


def test_all_owners_is_confirmation_gated():
    from tools.trace.mine import TraceMine
    from tools.trace.query import TraceQuery
    for tool in (MemorySearch(), MemoryList(), KgQuery(), KgNeighbors(),
                 RagSearch(), RagCollections(), TraceQuery(), TraceMine()):
        assert tool.needs_confirmation({"all_owners": True}, None) is True
        assert tool.needs_confirmation({}, None) is False


def test_all_owners_is_admin_only(tmp_path):
    """A non-admin ctx passing all_owners=true is refused in every store —
    the confirmation gate alone would let a web user approve their own
    cross-user read (claude audit 2026-10-06 'fix first')."""
    alice = _ctx(tmp_path, "alice")
    bob = _ctx(tmp_path, "bob", is_admin=False)
    _run(MemoryAppend(), {"content": "alice secret note"}, alice)
    _run(KgUpsertEntity(), {"name": "secret-model"}, alice)
    with pytest.raises(PermissionError):
        _run(MemorySearch(), {"query": "secret", "all_owners": True}, bob)
    with pytest.raises(PermissionError):
        _run(MemoryList(), {"all_owners": True}, bob)
    with pytest.raises(PermissionError):
        _run(KgQuery(), {"name": "secret", "all_owners": True}, bob)
    with pytest.raises(PermissionError):
        _run(KgNeighbors(), {"name": "secret-model", "all_owners": True}, bob)


def test_all_owners_is_admin_only_rag(rag):
    bob = _ctx(rag, "bob", is_admin=False)
    with pytest.raises(PermissionError):
        _run(RagSearch(), {"query": "x", "all_owners": True}, bob)
    with pytest.raises(PermissionError):
        _run(RagCollections(), {"all_owners": True}, bob)


def test_all_owners_is_admin_only_trace():
    from tools.trace.owner import events_clause, runs_clause

    class _Ctx:
        owner = "bob"
        is_admin = False

    with pytest.raises(PermissionError):
        runs_clause(_Ctx(), True)
    with pytest.raises(PermissionError):
        events_clause(_Ctx(), True)


# ---- kg -------------------------------------------------------------------

def test_kg_same_name_entities_are_per_owner(tmp_path):
    alice = _ctx(tmp_path, "alice")
    bob = _ctx(tmp_path, "bob")
    _run(KgUpsertEntity(), {"name": "model-x", "attrs": {"v": 1}}, alice)
    _run(KgUpsertEntity(), {"name": "model-x", "attrs": {"v": 2}}, bob)
    _run(KgAddRelation(), {"src": "model-x", "rel": "runs_on",
                           "dst": "gpu0"}, alice)

    qa = _run(KgQuery(), {"name": "model-x"}, alice).result["entities"]
    qb = _run(KgQuery(), {"name": "model-x"}, bob).result["entities"]
    assert qa[0]["attrs"]["v"] == 1 and qb[0]["attrs"]["v"] == 2
    # A's edge is invisible to B's traversal; all_owners lifts it.
    na = _run(KgNeighbors(), {"name": "model-x"}, alice).result
    nb = _run(KgNeighbors(), {"name": "model-x"}, bob).result
    assert na["edge_count"] == 1 and nb["edge_count"] == 0
    nall = _run(KgNeighbors(), {"name": "model-x", "all_owners": True}, bob)
    assert nall.result["edge_count"] == 1


def test_kg_aliases_associations_and_delete_are_per_owner(tmp_path):
    alice = _ctx(tmp_path, "alice")
    bob = _ctx(tmp_path, "bob")
    for ctx, gpu in ((alice, "gpu-a"), (bob, "gpu-b")):
        _run(KgUpsertEntity(), {"name": "model-x"}, ctx)
        _run(KgAlias(), {"alias": "mx", "target": "model-x"}, ctx)
        _run(KgAssociate(), {"entities": ["mx", gpu]}, ctx)

    assert _run(KgQuery(), {"name": "mx"}, alice).result["count"] == 1
    assert _run(KgNeighbors(), {"name": "mx"}, alice).result["related"] == [
        {"name": "gpu-a", "weight": 1.0}]
    assert _run(KgNeighbors(), {"name": "mx"}, bob).result["related"] == [
        {"name": "gpu-b", "weight": 1.0}]

    db = str(tmp_path / "mem.db")
    assert delete_owner(db, "alice") == 4  # entity, GPU stub, alias, association
    assert _run(KgQuery(), {"name": "mx"}, alice).result["count"] == 0
    assert _run(KgQuery(), {"name": "mx"}, bob).result["count"] == 1
    conn = sqlite3.connect(db)
    assert [r[0] for r in conn.execute("SELECT owner FROM kg_alias")] == ["bob"]
    assert [r[0] for r in conn.execute("SELECT owner FROM kg_association")] == ["bob"]
    conn.close()


# ---- rag ------------------------------------------------------------------

@pytest.fixture
def rag(tmp_path, monkeypatch):
    async def fake_embed(texts, _ctx):
        return [[1.0, 0.0] for _ in texts]
    monkeypatch.setattr(rag_store, "_embed", fake_embed)
    return tmp_path


def test_rag_owner_isolation_and_escape(rag):
    alice = _ctx(rag, "alice")
    bob = _ctx(rag, "bob")
    r = _run(RagIndex(), {"collection": "notes", "text": "alice chunk"}, alice)
    assert r.status == "ok" and r.result["chunks_indexed"] == 1

    assert _run(RagCollections(), {}, bob).result["collections"] == []
    rb = _run(RagSearch(), {"query": "chunk", "collection": "notes"}, bob)
    assert rb.result["count"] == 0
    ra = _run(RagSearch(), {"query": "chunk", "collection": "notes"}, alice)
    assert ra.result["count"] == 1
    rall = _run(RagSearch(), {"query": "chunk", "all_owners": True}, bob)
    assert rall.result["count"] == 1
    # delete is owner-filtered: bob can't wipe alice's collection.
    rd = _run(RagDelete(), {"collection": "notes"}, bob)
    assert rd.result["deleted_chunks"] == 0
    assert _run(RagCollections(), {}, alice).result["collections"] != []


# ---- legacy migration ------------------------------------------------------

def test_memory_legacy_rows_migrate_to_first_admin(tmp_path):
    users = _users_db(tmp_path)
    db = tmp_path / "mem.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE memory("
                 "id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,"
                 "epoch REAL NOT NULL, kind TEXT DEFAULT 'note',"
                 "tags TEXT DEFAULT '', content TEXT NOT NULL,"
                 "source TEXT DEFAULT '')")
    conn.execute("INSERT INTO memory(ts, epoch, content) "
                 "VALUES ('2026-01-01', 0, 'legacy fact')")
    conn.commit()
    conn.close()

    cfg = {"web": {"users_db": str(users)}}
    root = _ctx(tmp_path, "root", cfg)
    bob = _ctx(tmp_path, "bob", cfg)
    # The pre-scoping row lands with the first admin — reachable by that
    # user, invisible to others.
    contents = [e["content"] for e in
                _run(MemoryList(), {}, root).result["entries"]]
    assert "legacy fact" in contents
    assert _run(MemorySearch(), {"query": "legacy"}, bob).result["count"] == 0


def test_kg_legacy_tables_rebuild_with_owner(tmp_path):
    users = _users_db(tmp_path)
    db = tmp_path / "mem.db"   # kg defaults to the memory DB path
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE kg_entity(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL, type TEXT DEFAULT '',
            attrs TEXT DEFAULT '{}', ts TEXT NOT NULL);
        CREATE TABLE kg_relation(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            src TEXT NOT NULL, rel TEXT NOT NULL, dst TEXT NOT NULL,
            attrs TEXT DEFAULT '{}', ts TEXT NOT NULL,
            UNIQUE(src, rel, dst));
        INSERT INTO kg_entity(name, ts) VALUES ('legacy-model', '2026-01-01');
    """)
    conn.commit()
    conn.close()

    cfg = {"web": {"users_db": str(users)}}
    root = _ctx(tmp_path, "root", cfg)
    bob = _ctx(tmp_path, "bob", cfg)
    ents = _run(KgQuery(), {"name": "legacy"}, root).result["entities"]
    assert len(ents) == 1
    assert _run(KgQuery(), {"name": "legacy"}, bob).result["count"] == 0
    # Per-owner uniqueness after the rebuild: bob can create the same name
    # (the old GLOBAL unique would have raised or merged into root's row).
    r = _run(KgUpsertEntity(), {"name": "legacy-model"}, bob)
    assert r.status == "ok"


def test_rag_legacy_rows_migrate_to_first_admin(tmp_path):
    users = _users_db(tmp_path)
    db = tmp_path / "rag.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE rag_doc("
                 "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                 "collection TEXT NOT NULL, source TEXT DEFAULT '',"
                 "chunk_idx INTEGER DEFAULT 0, text TEXT NOT NULL,"
                 "dim INTEGER NOT NULL, embedding BLOB NOT NULL,"
                 "ts TEXT NOT NULL, hash TEXT)")
    conn.execute("INSERT INTO rag_doc(collection, text, dim, embedding, ts, hash)"
                 " VALUES ('legacy', 'old chunk', 1, x'0000803f', '2026-01-01', 'h1')")
    conn.commit()
    conn.close()

    cfg = {"web": {"users_db": str(users)}}
    root = _ctx(tmp_path, "root", cfg)
    bob = _ctx(tmp_path, "bob", cfg)
    cols = _run(RagCollections(), {}, root).result["collections"]
    assert [c["collection"] for c in cols] == ["legacy"]
    assert _run(RagCollections(), {}, bob).result["collections"] == []


def test_legacy_owner_helper(tmp_path):
    users = _users_db(tmp_path)
    assert legacy_owner({"web": {"users_db": str(users)}}) == "root"
    # Undeterminable (no users DB at the configured path) -> ''.
    assert legacy_owner({"web": {"users_db": str(tmp_path / "nope.db")}}) == ""


# ---- pageindex storage scoping ---------------------------------------------

PI_DIR = Path(__file__).resolve().parent.parent / "plugins" / "pageindex"


def _load_client():
    name = "pageindex_client_scope"
    spec = importlib.util.spec_from_file_location(name, PI_DIR / "client.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_pageindex_storage_is_per_owner(monkeypatch, tmp_path):
    from runtime import paths
    monkeypatch.setattr(paths, "DATA", tmp_path)
    mod = _load_client()
    assert mod.settings({}, owner="alice")["storage_path"] == \
        str(tmp_path / "pageindex" / "alice")
    assert mod.settings({})["storage_path"] == str(tmp_path / "pageindex")
    # A path-hostile owner is sanitized to a single safe segment.
    p = mod.settings({}, owner="../e v i l")["storage_path"]
    assert Path(p).parent == tmp_path / "pageindex"
    assert ".." not in Path(p).name
    # An explicit storage_path always wins (operator choice).
    s = mod.settings({"plugins": {"pageindex": {"storage_path": "/tmp/pi"}}},
                     owner="alice")
    assert s["storage_path"] == "/tmp/pi"
    sys.modules.pop("pageindex_client_scope", None)


def test_kg_evidence_stays_owner_scoped(tmp_path):
    extra = {"kg": {"db_path": str(tmp_path / "kg.db")}}
    alice = _ctx(tmp_path, "alice", extra_cfg=extra)
    bob = _ctx(tmp_path, "bob", extra_cfg=extra)
    for context, quote in ((alice, "alice source"), (bob, "bob source")):
        _run(KgUpsertEntity(), {"name": "model-x",
                                "evidence": [{"quote": quote}]}, context)
    qa = _run(KgQuery(), {"name": "model-x"}, alice).result["entities"][0]
    qb = _run(KgQuery(), {"name": "model-x"}, bob).result["entities"][0]
    assert [e["quote"] for e in qa["evidence"]] == ["alice source"]
    assert [e["quote"] for e in qb["evidence"]] == ["bob source"]
    all_rows = _run(KgQuery(), {"name": "model-x", "all_owners": True}, alice)
    per_row = [[e["quote"] for e in row["evidence"]]
               for row in all_rows.result["entities"]]
    assert sorted(per_row) == [["alice source"], ["bob source"]]

    # Same-named relations across owners keep their receipts separate too.
    for context, quote in ((alice, "alice edge"), (bob, "bob edge")):
        _run(KgAddRelation(), {"src": "model-x", "rel": "runs_on", "dst": "gpu-0",
                               "evidence": [{"quote": quote}]}, context)
    neigh = _run(KgNeighbors(), {"name": "model-x", "all_owners": True}, alice)
    edge_quotes = sorted([e["quote"] for e in edge.get("evidence", [])]
                         for edge in neigh.result["edges"])
    assert edge_quotes == [["alice edge"], ["bob edge"]]


# ---- trace.query / trace.mine owner scoping ---------------------------------

def _seed_trace(tmp_path):
    import json
    import sqlite3
    import time
    db = tmp_path / "trace.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, started_at REAL, finished_at REAL,"
        " owner TEXT, user_message TEXT, final_answer TEXT, status TEXT, error TEXT,"
        " total_tokens INTEGER, cost_usd REAL, summary_json TEXT);"
        "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT,"
        " ts REAL, kind TEXT, iteration INTEGER, payload_json TEXT);"
    )
    now = time.time()
    for rid, owner, msg in (("R-ALICE", "alice", "alice secret prompt"),
                            ("R-BOB", "bob", "bob secret prompt"),
                            ("R-BOB2", "bob", "bob second run"),
                            ("R-SYS", None, "system prompt")):
        conn.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (rid, now, now, owner, msg, "done", "ok", None, 1, 0.0, None))
        conn.execute("INSERT INTO events (run_id, ts, kind, iteration, payload_json)"
                     " VALUES (?,?,?,?,?)",
                     (rid, now, "tool_call", 1,
                      json.dumps({"tool": "fs.read", "args": f"{owner} args"})))
        conn.execute("INSERT INTO events (run_id, ts, kind, iteration, payload_json)"
                     " VALUES (?,?,?,?,?)",
                     (rid, now, "error", 1,
                      json.dumps({"error": f"{owner} boom"})))
    conn.commit()
    conn.close()
    return {"tools": {}, "trace": {"db_path": str(db)}}


def test_trace_query_and_mine_owner_scoping(tmp_path, ctx):
    from conftest import run

    from tools.trace.mine import TraceMine
    from tools.trace.query import TraceQuery
    cfg = _seed_trace(tmp_path)
    # Runs scoped to caller; all_owners escape requires admin; ownerless unfiltered.
    r = run(TraceQuery().execute({"view": "runs"}, ctx(config=cfg, owner="alice")))
    assert [x["run_id"] for x in r.result["runs"]] == ["R-ALICE"]
    r = run(TraceQuery().execute({"view": "runs", "all_owners": True},
                                 ctx(config=cfg, owner="alice", is_admin=True)))
    assert sorted(x["run_id"] for x in r.result["runs"]) == [
        "R-ALICE", "R-BOB", "R-BOB2", "R-SYS"]
    with pytest.raises(PermissionError):
        run(TraceQuery().execute({"view": "runs", "all_owners": True},
                                 ctx(config=cfg, owner="alice")))
    with pytest.raises(PermissionError):
        run(TraceMine().execute({"min_count": 1, "all_owners": True},
                                ctx(config=cfg, owner="alice")))
    assert run(TraceQuery().execute({"view": "runs"}, ctx(config=cfg))).result["count"] == 4
    # Events and failures scoped.
    assert run(TraceQuery().execute({"view": "events", "run_id": "R-BOB"},
                                    ctx(config=cfg, owner="alice"))).result["count"] == 0
    assert run(TraceQuery().execute({"view": "events", "run_id": "R-BOB", "all_owners": True},
                                    ctx(config=cfg, owner="alice", is_admin=True))).result["count"] == 2
    assert run(TraceQuery().execute({"view": "events", "run_id": "R-ALICE"},
                                    ctx(config=cfg, owner="alice"))).result["count"] == 2
    f = run(TraceQuery().execute({"view": "failures"}, ctx(config=cfg, owner="bob")))
    assert f.result["count"] == 2 and all("bob boom" in str(x["error"]) for x in f.result["failures"])
    assert run(TraceQuery().execute({"view": "failures", "all_owners": True},
                                    ctx(config=cfg, owner="bob", is_admin=True))).result["count"] == 4
    # trace.mine scoped, explicit owner cannot pivot without all_owners.
    assert run(TraceMine().execute({"min_count": 1},
                                   ctx(config=cfg, owner="alice"))).result["runs_analyzed"] == 1
    assert run(TraceMine().execute({"min_count": 1, "owner": "bob"},
                                   ctx(config=cfg, owner="alice"))).result["runs_analyzed"] == 1
    assert run(TraceMine().execute({"min_count": 1, "owner": "bob", "all_owners": True},
                                   ctx(config=cfg, owner="alice", is_admin=True))).result["runs_analyzed"] == 2
    assert run(TraceMine().execute({"min_count": 1, "all_owners": True},
                                   ctx(config=cfg, owner="alice", is_admin=True))).result["runs_analyzed"] == 4
