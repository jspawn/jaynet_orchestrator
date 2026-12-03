"""Saved-chat store for the web console.

Deliberately simple: a chat exists in the `chat` table *only* if the user
explicitly saved it. "Mark to be saved" -> upsert; "remove to be saved" ->
delete. There is no `saved` flag because presence is the flag.

The one exception is `current_chat`: exactly one row per owner holding the
*active* (possibly unsaved) chat snapshot, so the same session follows the
user across browsers/devices. It is not a saved chat — it never shows in the
list and is replaced on every change (last writer wins).

Same shape as the other JayNet SQLite stores (trace/memory/kg/rag).
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_private_store(db_path: str) -> None:
    """Best-effort 0700 on the store's dir and 0600 on the file. Outside
    systemd's UMask=0077 (e.g. quickstart's start.sh from a user shell) the
    process umask would leave password hashes, TOTP seeds and chat content
    world-readable on a multi-user box (audit B15)."""
    try:
        os.chmod(Path(db_path).parent, 0o700)
    except OSError:
        pass
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass


class ChatStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._store_ready = False
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS chat(
                    id TEXT PRIMARY KEY,
                    title TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_turn(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    user_message TEXT NOT NULL,
                    answer TEXT DEFAULT '',
                    run_id TEXT,
                    status TEXT,
                    events TEXT DEFAULT '[]',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_turn_chat ON chat_turn(chat_id);
                CREATE TABLE IF NOT EXISTS current_chat(
                    owner TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    active_run TEXT,
                    updated_at TEXT NOT NULL
                );
            """)
            # Migration: per-user ownership. Legacy rows keep owner NULL.
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(chat)")]
            if "owner" not in cols:
                conn.execute("ALTER TABLE chat ADD COLUMN owner TEXT")
            if "project_id" not in cols:
                conn.execute("ALTER TABLE chat ADD COLUMN project_id TEXT")
            for col_name, decl in (
                ("pinned", "INTEGER NOT NULL DEFAULT 0"),
                ("archived", "INTEGER NOT NULL DEFAULT 0"),
                ("folder", "TEXT NOT NULL DEFAULT ''"),
                ("tags", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE chat ADD COLUMN {col_name} {decl}")
            # Migration: per-turn attachments ([{id,name,kind}] as JSON) so a
            # saved chat still shows its images/files on replay; per-turn
            # client timestamp for the separator label.
            tcols = [r["name"] for r in
                     conn.execute("PRAGMA table_info(chat_turn)")]
            if "atts" not in tcols:
                conn.execute("ALTER TABLE chat_turn ADD COLUMN atts TEXT")
            if "time" not in tcols:
                conn.execute("ALTER TABLE chat_turn ADD COLUMN time TEXT")

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        if not self._store_ready:
            conn.execute("PRAGMA journal_mode=WAL")
            ensure_private_store(self.db_path)
            self._store_ready = True
        return conn

    def list(self, owner: str | None = None, *,
             include_archived: bool = False) -> list[dict]:
        with self._conn() as conn:
            clauses = []
            args = []
            if owner is not None:
                clauses.append("c.owner=?")
                args.append(owner)
            if not include_archived:
                clauses.append("COALESCE(c.archived,0)=0")
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = conn.execute(
                "SELECT c.id, c.title, c.created_at, c.updated_at, c.project_id, "
                "  COALESCE(c.pinned,0) AS pinned, COALESCE(c.archived,0) AS archived, "
                "  COALESCE(c.folder,'') AS folder, COALESCE(c.tags,'') AS tags, "
                "  (SELECT COUNT(*) FROM chat_turn t WHERE t.chat_id=c.id) AS turns "
                f"FROM chat c {where} ORDER BY COALESCE(c.pinned,0) DESC, c.updated_at DESC",
                args).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["pinned"] = bool(d["pinned"])
                d["archived"] = bool(d["archived"])
                out.append(d)
            return out

    def update_meta(self, chat_id: str, owner: str | None = None, *,
                    pinned: bool | None = None, archived: bool | None = None,
                    folder: str | None = None, tags: str | None = None,
                    is_admin: bool = False) -> dict | None:
        """Update pin/archive/folder/tags metadata on a saved chat."""
        sets = []
        params: tuple = ()
        if pinned is not None:
            sets.append("pinned=?")
            params += (1 if pinned else 0,)
        if archived is not None:
            sets.append("archived=?")
            params += (1 if archived else 0,)
        if folder is not None:
            sets.append("folder=?")
            params += (str(folder).strip()[:60],)
        if tags is not None:
            sets.append("tags=?")
            params += (str(tags).strip()[:200],)
        if not sets:
            return None
        with self._conn() as conn:
            where = "WHERE id=?"
            params += (chat_id,)
            if owner is not None and not is_admin:
                where += " AND owner=?"
                params += (owner,)
            cur = conn.execute(f"UPDATE chat SET {', '.join(sets)} {where}", params)
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT id, title, pinned, archived, folder, tags FROM chat WHERE id=?",
                (chat_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["pinned"] = bool(d["pinned"])
            d["archived"] = bool(d["archived"])
            return d

    def search(self, owner: str | None, query: str, *,
               include_archived: bool = False, limit: int = 40):
        """Full-text search across chat titles, folders/tags, and turn messages."""
        q = (query or "").strip()
        if not q:
            return self.list(owner=owner, include_archived=include_archived)[:limit]
        like = f"%{q}%"
        with self._conn() as conn:
            clauses = ["(c.title LIKE ? OR COALESCE(c.folder,'') LIKE ? "
                       "OR COALESCE(c.tags,'') LIKE ? "
                       "OR EXISTS(SELECT 1 FROM chat_turn t WHERE t.chat_id=c.id "
                       "AND (t.user_message LIKE ? OR t.answer LIKE ?)))"]
            args: tuple = (like, like, like, like, like)
            if owner is not None:
                clauses.append("c.owner=?")
                args += (owner,)
            if not include_archived:
                clauses.append("COALESCE(c.archived,0)=0")
            rows = conn.execute(
                "SELECT c.id, c.title, c.created_at, c.updated_at, c.project_id, "
                "  COALESCE(c.pinned,0) AS pinned, COALESCE(c.archived,0) AS archived, "
                "  COALESCE(c.folder,'') AS folder, COALESCE(c.tags,'') AS tags, "
                "  (SELECT COUNT(*) FROM chat_turn t WHERE t.chat_id=c.id) AS turns, "
                "  (SELECT CASE WHEN t.user_message LIKE ? THEN t.user_message ELSE t.answer END "
                "     FROM chat_turn t WHERE t.chat_id=c.id "
                "     AND (t.user_message LIKE ? OR t.answer LIKE ?) LIMIT 1) AS hit_text "
                f"FROM chat c WHERE {' AND '.join(clauses)} "
                "ORDER BY COALESCE(c.pinned,0) DESC, c.updated_at DESC LIMIT ?",
                (like, like, like, *args, max(1, min(limit, 100)))).fetchall()
            out = []
            ql = q.lower()
            for r in rows:
                d = dict(r)
                d["pinned"] = bool(d["pinned"])
                d["archived"] = bool(d["archived"])
                ht = str(d.pop("hit_text", None) or "")
                snippet = ""
                if ht:
                    pos = ht.lower().find(ql)
                    if pos >= 0:
                        lo = max(0, pos - 35)
                        hi = min(len(ht), pos + len(q) + 65)
                        snippet = ("…" if lo > 0 else "") + ht[lo:hi].replace("\n", " ") + ("…" if hi < len(ht) else "")
                d["snippet"] = snippet
                out.append(d)
            return out

    def get(self, chat_id: str, owner: str | None = None) -> dict | None:
        with self._conn() as conn:
            c = conn.execute("SELECT * FROM chat WHERE id=?", (chat_id,)).fetchone()
            if not c:
                return None
            if owner is not None and c["owner"] != owner:
                return None  # not yours; legacy owner-NULL rows are not shared
            turns = conn.execute(
                "SELECT idx, user_message, answer, run_id, status, events, atts, "
                "time FROM chat_turn WHERE chat_id=? ORDER BY idx", (chat_id,)).fetchall()
            out = dict(c)
            out["turns"] = []
            for t in turns:
                d = dict(t)
                try:
                    d["events"] = json.loads(d["events"] or "[]")
                except Exception:
                    d["events"] = []
                try:
                    d["atts"] = json.loads(d["atts"] or "[]")
                except Exception:
                    d["atts"] = []
                out["turns"].append(d)
            return out

    def upsert(self, chat_id: str | None, title: str | None,
               turns: list[dict], owner: str | None = None,
               project_id: str | None = None) -> dict | None:
        """Create or replace a saved chat. Turns are fully replaced each save so a
        saved chat stays in sync as the conversation grows. `owner` is set on
        create and preserved on update. Returns None without touching anything
        when the id already belongs to a different owner. Legacy owner-NULL rows
        cannot be read or claimed by an authenticated owner; admins may still
        curate them through the explicit admin paths."""
        cid = chat_id or uuid.uuid4().hex
        now = _now()
        if not title:
            first = turns[0]["user_message"] if turns else "(empty)"
            title = (first[:57] + "…") if len(first) > 60 else first
        with self._conn() as conn:
            exists = conn.execute("SELECT created_at, owner FROM chat WHERE id=?",
                                  (cid,)).fetchone()
            if exists and owner is not None and exists["owner"] != owner:
                return None  # not yours; never claim a legacy owner-NULL row
            created = exists["created_at"] if exists else now
            owner_val = exists["owner"] if exists else owner
            conn.execute(
                "INSERT INTO chat(id,title,created_at,updated_at,owner,project_id) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET title=excluded.title, "
                "updated_at=excluded.updated_at, owner=excluded.owner, "
                "project_id=excluded.project_id",
                (cid, title, created, now, owner_val, project_id))
            conn.execute("DELETE FROM chat_turn WHERE chat_id=?", (cid,))
            for i, t in enumerate(turns):
                conn.execute(
                    "INSERT INTO chat_turn(chat_id,idx,user_message,answer,run_id,"
                    "status,events,atts,time,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (cid, i, t.get("user_message", ""), t.get("answer", ""),
                     t.get("run_id"), t.get("status"),
                     json.dumps(t.get("events") or []),
                     json.dumps(t.get("atts") or []), t.get("time"), now))
        return {"id": cid, "title": title, "created_at": created, "updated_at": now,
                "turns": len(turns)}

    def append_scheduled_turn(self, owner: str | None, prompt: str,
                              turn: dict) -> dict:
        """Append one scheduled result without replacing concurrent completions.

        The write lock covers chat lookup/create, run_id dedupe, and MAX(idx)+1.
        A crash after this commit but before outbox acknowledgement is therefore
        safe: retrying the same run_id is a successful no-op.
        """
        run_id = turn.get("run_id")
        if not run_id:
            raise ValueError("scheduled chat turn requires run_id")
        now = _now()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            chat = conn.execute(
                "SELECT * FROM chat WHERE owner=? AND title=? "
                "ORDER BY updated_at DESC LIMIT 1",
                (owner, "⏰ Scheduled runs")).fetchone()
            cid = chat["id"] if chat else uuid.uuid4().hex
            created = chat["created_at"] if chat else now
            if chat is None:
                conn.execute(
                    "INSERT INTO chat(id,title,created_at,updated_at,owner) "
                    "VALUES (?,?,?,?,?)",
                    (cid, "⏰ Scheduled runs", created, now, owner))
            duplicate = conn.execute(
                "SELECT 1 FROM chat_turn WHERE chat_id=? AND run_id=? LIMIT 1",
                (cid, run_id)).fetchone()
            if duplicate is None:
                idx = conn.execute(
                    "SELECT COALESCE(MAX(idx),-1)+1 AS n FROM chat_turn WHERE chat_id=?",
                    (cid,)).fetchone()["n"]
                conn.execute(
                    "INSERT INTO chat_turn(chat_id,idx,user_message,answer,run_id,"
                    "status,events,atts,time,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (cid, idx, turn.get("user_message", f"⏰ {prompt}"),
                     turn.get("answer", ""), run_id, turn.get("status"),
                     json.dumps(turn.get("events") or []),
                     json.dumps(turn.get("atts") or []), turn.get("time"), now))
                conn.execute("UPDATE chat SET updated_at=? WHERE id=?", (now, cid))
            count = conn.execute("SELECT COUNT(*) AS n FROM chat_turn WHERE chat_id=?",
                                 (cid,)).fetchone()["n"]
        return {"id": cid, "title": "⏰ Scheduled runs", "created_at": created,
                "updated_at": now, "turns": count, "duplicate": bool(duplicate)}

    def rename(self, chat_id: str, title: str, owner: str | None = None,
               is_admin: bool = False) -> bool:
        # Legacy owner-NULL rows are shared read-only history: only their owner
        # can rename — and they have none, so rename is admin-only until an
        # upsert claims the row.
        with self._conn() as conn:
            if owner is not None and not is_admin:
                cur = conn.execute(
                    "UPDATE chat SET title=?, updated_at=? WHERE id=? AND owner=?",
                    (title, _now(), chat_id, owner))
            else:
                cur = conn.execute("UPDATE chat SET title=?, updated_at=? WHERE id=?",
                                   (title, _now(), chat_id))
            return cur.rowcount > 0

    def delete(self, chat_id: str, owner: str | None = None,
               is_admin: bool = False) -> bool:
        with self._conn() as conn:
            if owner is not None and not is_admin:
                # Same rule as rename: owner-NULL legacy rows are admin-only.
                owned = conn.execute(
                    "SELECT 1 FROM chat WHERE id=? AND owner=?",
                    (chat_id, owner)).fetchone()
                if not owned:
                    return False
            conn.execute("DELETE FROM chat_turn WHERE chat_id=?", (chat_id,))
            cur = conn.execute("DELETE FROM chat WHERE id=?", (chat_id,))
            return cur.rowcount > 0

    def delete_owner(self, owner: str) -> int:
        """Delete every chat (and its turns) owned by `owner` — user deletion."""
        with self._conn() as conn:
            ids = [r["id"] for r in conn.execute(
                "SELECT id FROM chat WHERE owner=?", (owner,)).fetchall()]
            for cid in ids:
                conn.execute("DELETE FROM chat_turn WHERE chat_id=?", (cid,))
            conn.execute("DELETE FROM current_chat WHERE owner=?", (owner,))
            cur = conn.execute("DELETE FROM chat WHERE owner=?", (owner,))
            return cur.rowcount

    # ---- current (unsaved) chat: one row per owner, last writer wins --------
    def get_current(self, owner: str) -> dict | None:
        """The owner's active-chat snapshot, or None if never synced/cleared."""
        with self._conn() as conn:
            r = conn.execute(
                "SELECT payload, active_run, updated_at FROM current_chat "
                "WHERE owner=?", (owner,)).fetchone()
            if not r:
                return None
            try:
                chat = json.loads(r["payload"])
            except Exception:
                return None
            return {"chat": chat, "active_run": r["active_run"],
                    "updated_at": r["updated_at"]}

    def set_current(self, owner: str, payload: dict,
                    active_run: str | None = None) -> dict:
        """Replace the owner's active-chat snapshot (full replace, no merge)."""
        now = _now()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO current_chat(owner,payload,active_run,updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(owner) DO UPDATE SET "
                "payload=excluded.payload, active_run=excluded.active_run, "
                "updated_at=excluded.updated_at",
                (owner, json.dumps(payload), active_run, now))
        return {"ok": True, "updated_at": now}

    def clear_current(self, owner: str) -> bool:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM current_chat WHERE owner=?", (owner,))
            return cur.rowcount > 0


class FlagStore:
    """User-flagged sessions for admin debugging.

    A flag says "something went wrong in this chat" and points at the run ids
    involved (trace DB rows). Only the structural log is ever shown to the
    admin — sanitizing happens at read time in the server, so no content
    (messages, tool args/results) is copied here at all. The flag itself is
    just metadata plus the user's own comment.

    Lives in the same SQLite file as ChatStore (same shape as the other
    JayNet stores).
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._store_ready = False
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS flag(
                    id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    conversation_id TEXT,
                    chat_title TEXT,
                    comment TEXT DEFAULT '',
                    run_ids TEXT NOT NULL,      -- JSON array of trace run ids
                    created_at TEXT NOT NULL,
                    resolved INTEGER DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_flag_created ON flag(created_at);
            """)
            # Migration: user opt-in to share run content with the admin
            # (default stays privacy-safe structural logs only).
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(flag)")]
            if "include_private" not in cols:
                conn.execute("ALTER TABLE flag ADD COLUMN include_private "
                             "INTEGER NOT NULL DEFAULT 0")

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        if not self._store_ready:
            conn.execute("PRAGMA journal_mode=WAL")
            ensure_private_store(self.db_path)
            self._store_ready = True
        return conn

    @staticmethod
    def _row(r: sqlite3.Row) -> dict:
        d = dict(r)
        try:
            d["run_ids"] = json.loads(d["run_ids"] or "[]")
        except Exception:
            d["run_ids"] = []
        d["resolved"] = bool(d["resolved"])
        d["include_private"] = bool(d.get("include_private"))
        return d

    def create(self, owner: str, run_ids: list[str], comment: str = "",
               conversation_id: str | None = None,
               chat_title: str | None = None,
               include_private: bool = False) -> dict:
        fid = uuid.uuid4().hex
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO flag(id,owner,conversation_id,chat_title,comment,"
                "run_ids,created_at,include_private) VALUES (?,?,?,?,?,?,?,?)",
                (fid, owner, conversation_id, chat_title, comment,
                 json.dumps(run_ids), _now(), 1 if include_private else 0))
        return self.get(fid)

    def get(self, flag_id: str) -> dict | None:
        with self._conn() as conn:
            r = conn.execute("SELECT * FROM flag WHERE id=?",
                             (flag_id,)).fetchone()
            return self._row(r) if r else None

    def list(self, include_resolved: bool = True) -> list[dict]:
        with self._conn() as conn:
            where = "" if include_resolved else "WHERE resolved=0"
            rows = conn.execute(
                f"SELECT * FROM flag {where} ORDER BY created_at DESC").fetchall()
            return [self._row(r) for r in rows]

    def set_resolved(self, flag_id: str, resolved: bool) -> bool:
        with self._conn() as conn:
            cur = conn.execute("UPDATE flag SET resolved=? WHERE id=?",
                               (1 if resolved else 0, flag_id))
            return cur.rowcount > 0

    def delete(self, flag_id: str) -> bool:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM flag WHERE id=?", (flag_id,))
            return cur.rowcount > 0

    def delete_owner(self, owner: str) -> int:
        """Delete every flag owned by `owner` — user deletion."""
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM flag WHERE owner=?", (owner,))
            return cur.rowcount


class FeedbackStore:
    """Per-message thumbs up/down feedback stored in chats.db (owner-scoped)."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._store_ready = False
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS feedback(
                    run_id TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    rating TEXT NOT NULL,
                    note TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, owner)
                );
            """)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        if not self._store_ready:
            conn.execute("PRAGMA journal_mode=WAL")
            ensure_private_store(self.db_path)
            self._store_ready = True
        return conn

    def set_rating(self, run_id: str, owner: str, rating: str,
                   note: str = "") -> dict:
        clean = (rating or "").strip().lower()
        with self._conn() as conn:
            if not clean:
                conn.execute("DELETE FROM feedback WHERE run_id=? AND owner=?",
                             (run_id, owner))
                return {"run_id": run_id, "rating": ""}
            now = _now()
            conn.execute(
                "INSERT INTO feedback(run_id, owner, rating, note, created_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(run_id, owner) DO UPDATE SET "
                "rating=excluded.rating, note=excluded.note, created_at=excluded.created_at",
                (run_id, owner, clean, (note or "").strip()[:500], now))
            return {"run_id": run_id, "rating": clean, "created_at": now}

    def list_for_owner(self, owner: str, limit: int = 200) -> dict[str, str]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT run_id, rating FROM feedback WHERE owner=? "
                "ORDER BY created_at DESC LIMIT ?", (owner, limit)).fetchall()
            return {str(r["run_id"]): str(r["rating"]) for r in rows}

    def delete_owner(self, owner: str) -> int:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM feedback WHERE owner=?", (owner,))
            return cur.rowcount


class ReportStore:
    """Watchdog post-mortem reports (web/watchdog.py), admin-only.

    One report per run: the coroner's local-brain analysis of a distressed
    run (stuck/error/stalled, heavy loop-guard churn) or a user-flagged one.
    Lives in the same SQLite file as ChatStore/FlagStore.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._store_ready = False
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS report(
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL UNIQUE,   -- one report per run
                    owner TEXT NOT NULL,
                    trigger TEXT NOT NULL,         -- stuck|error|stalled|guard churn|user flag
                    status TEXT NOT NULL,          -- the run's end status
                    guard_rejections INTEGER DEFAULT 0,
                    report TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_report_created ON report(created_at);
            """)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        if not self._store_ready:
            conn.execute("PRAGMA journal_mode=WAL")
            ensure_private_store(self.db_path)
            self._store_ready = True
        return conn

    def create(self, *, run_id: str, owner: str, trigger: str, status: str,
               guard_rejections: int, report: str) -> dict | None:
        """Insert a report; None if this run already has one (UNIQUE)."""
        rid = uuid.uuid4().hex
        with self._conn() as conn:
            try:
                conn.execute(
                    "INSERT INTO report(id,run_id,owner,trigger,status,"
                    "guard_rejections,report,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (rid, run_id, owner, trigger, status, guard_rejections,
                     report, _now()))
            except sqlite3.IntegrityError:
                return None
        return self.get(rid)

    def get(self, report_id: str) -> dict | None:
        with self._conn() as conn:
            r = conn.execute("SELECT * FROM report WHERE id=?",
                             (report_id,)).fetchone()
            return dict(r) if r else None

    def for_run(self, run_id: str) -> dict | None:
        with self._conn() as conn:
            r = conn.execute("SELECT * FROM report WHERE run_id=?",
                             (run_id,)).fetchone()
            return dict(r) if r else None

    def for_runs(self, run_ids: list[str]) -> list[dict]:
        if not run_ids:
            return []
        q = ",".join("?" * len(run_ids))
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM report WHERE run_id IN ({q})", run_ids).fetchall()
            return [dict(r) for r in rows]

    def list(self, limit: int = 100) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM report ORDER BY created_at DESC LIMIT ?",
                (limit,)).fetchall()
            return [dict(r) for r in rows]

    def count_today(self) -> int:
        with self._conn() as conn:
            return conn.execute(
                "SELECT COUNT(*) AS c FROM report WHERE created_at >= ?",
                (_now()[:10],)).fetchone()["c"]

    def delete(self, report_id: str) -> bool:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM report WHERE id=?", (report_id,))
            return cur.rowcount > 0

    def delete_owner(self, owner: str) -> int:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM report WHERE owner=?", (owner,))
            return cur.rowcount


_KEEP_PER_SCHEDULE = 50    # history rows kept per schedule (newest win)


class ScheduleRunStore:
    """Per-schedule firing history for the prompt scheduler
    (web/routes_procs): one row per fired run — status, duration, the first
    chars of the answer — so the admin Schedules tab can show what a schedule
    did. Lives in the same SQLite file as ChatStore/FlagStore/ReportStore.

    Deliberately capped: only the latest _KEEP_PER_SCHEDULE rows per schedule
    survive (a chatty cron entry must not grow the DB without bound); the
    full answer still lands in the owner's 'Scheduled runs' chat.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._store_ready = False
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS schedule_runs(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    schedule_id TEXT NOT NULL,
                    owner TEXT,
                    run_id TEXT,
                    fired_at REAL,
                    duration_s REAL,
                    status TEXT,
                    excerpt TEXT,
                    tokens INTEGER
                );
                CREATE INDEX IF NOT EXISTS idx_schedrun_sched
                    ON schedule_runs(schedule_id);
            """)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        if not self._store_ready:
            conn.execute("PRAGMA journal_mode=WAL")
            ensure_private_store(self.db_path)
            self._store_ready = True
        return conn

    def add(self, schedule_id: str, owner: str | None, run_id: str | None,
            status: str, duration_s: float | None, excerpt: str,
            tokens: int | None) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO schedule_runs(schedule_id,owner,run_id,fired_at,"
                "duration_s,status,excerpt,tokens) VALUES (?,?,?,?,?,?,?,?)",
                (schedule_id, owner, run_id, time.time(), duration_s, status,
                 excerpt, tokens))
            conn.execute(
                "DELETE FROM schedule_runs WHERE schedule_id=? AND id NOT IN "
                "(SELECT id FROM schedule_runs WHERE schedule_id=? "
                "ORDER BY id DESC LIMIT ?)",
                (schedule_id, schedule_id, _KEEP_PER_SCHEDULE))

    def history(self, schedule_id: str | None = None, owner: str | None = None,
                limit: int = 100) -> list[dict]:
        """Newest first; filter by schedule and/or owner."""
        where, args = [], []
        if schedule_id is not None:
            where.append("schedule_id=?")
            args.append(schedule_id)
        if owner is not None:
            where.append("owner=?")
            args.append(owner)
        sql = "SELECT * FROM schedule_runs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        with self._conn() as conn:
            rows = conn.execute(sql, (*args, limit)).fetchall()
            return [dict(r) for r in rows]

    def remove_owner(self, owner: str) -> int:
        """Delete every history row owned by `owner` — user deletion wipes
        the trail along with the schedule entries themselves."""
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM schedule_runs WHERE owner=?",
                               (owner,))
            return cur.rowcount
