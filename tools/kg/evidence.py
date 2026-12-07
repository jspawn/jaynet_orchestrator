"""Evidence receipts for curated KG facts.

Receipts are deliberately separate from entity/relation attributes: attributes
say what is known; a receipt says which run, source and verbatim quote support
it. The model supplies observations, so a receipt is provenance, not an automatic
verification verdict.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime

SCHEMA = """
    CREATE TABLE IF NOT EXISTS kg_evidence(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner TEXT NOT NULL DEFAULT '',
        target_kind TEXT NOT NULL,
        target_key TEXT NOT NULL,
        run_id TEXT NOT NULL DEFAULT '',
        event_id INTEGER NOT NULL DEFAULT 0,
        source TEXT NOT NULL DEFAULT '',
        quote TEXT NOT NULL DEFAULT '',
        quote_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(owner, target_kind, target_key, run_id, event_id, source,
               quote_sha256)
    );
    CREATE INDEX IF NOT EXISTS idx_kg_evidence_target
        ON kg_evidence(owner, target_kind, target_key, id);
"""

_SOURCE_CAP = 2000
_QUOTE_CAP = 4000
_QUERY_QUOTE_CAP = 600


def entity_key(name: str) -> str:
    return name


def relation_key(src: str, rel: str, dst: str) -> str:
    return json.dumps([src, rel, dst], ensure_ascii=False, separators=(",", ":"))


def _clip(value, cap: int) -> str:
    return str(value or "").strip()[:cap]


def bind(conn: sqlite3.Connection, items, *, owner: str, kind: str, key: str,
         run_id: str) -> int:
    """Attach up to ten receipts to one canonical entity or relation."""
    if items in (None, ""):
        return 0
    if not isinstance(items, list):
        raise ValueError("evidence must be a list of objects")
    if len(items) > 10:
        raise ValueError("at most 10 evidence receipts per write")
    stored = 0
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("each evidence receipt must be an object")
        source = _clip(item.get("source"), _SOURCE_CAP)
        quote = _clip(item.get("quote"), _QUOTE_CAP)
        raw_eid = item.get("event_id")
        if isinstance(raw_eid, bool):
            raise ValueError("evidence event_id must be an integer")
        try:
            event_id = int(raw_eid or 0)
        except (TypeError, ValueError) as e:
            raise ValueError("evidence event_id must be an integer") from e
        if event_id < 0:
            raise ValueError("evidence event_id cannot be negative")
        if not (source or quote or event_id):
            raise ValueError("evidence needs source, quote, or event_id")
        digest = hashlib.sha256(quote.encode()).hexdigest()
        cur = conn.execute(
            "INSERT OR IGNORE INTO kg_evidence(owner, target_kind, target_key, "
            "run_id, event_id, source, quote, quote_sha256, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (owner, kind, key, run_id, event_id, source, quote, digest,
             datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")))
        stored += cur.rowcount
    return stored


def for_targets(conn: sqlite3.Connection, kind: str, keys: list[str], *,
                owner: str | None, per_target: int = 3) -> dict[str, list[dict]]:
    """Return the newest few receipts per target, with bounded display quotes."""
    if not keys:
        return {}
    out: dict[str, list[dict]] = {key: [] for key in keys}
    # Chunking keeps deep graph walks below SQLite's host-variable limit.
    for start in range(0, len(keys), 400):
        chunk = keys[start:start + 400]
        marks = ",".join("?" * len(chunk))
        sql = (f"SELECT target_key, id, run_id, event_id, source, quote, "
               f"quote_sha256, created_at FROM kg_evidence WHERE target_kind=? "
               f"AND target_key IN ({marks})")
        params: list = [kind, *chunk]
        if owner is not None:
            sql += " AND owner=?"
            params.append(owner)
        sql += " ORDER BY id DESC"
        for row in conn.execute(sql, params):
            key = row[0]
            if len(out[key]) >= per_target:
                continue
            out[key].append({
                "id": row[1], "run_id": row[2], "event_id": row[3] or None,
                "source": row[4], "quote": _clip(row[5], _QUERY_QUOTE_CAP),
                "quote_sha256": row[6], "captured_at": row[7],
            })
    return out


def for_owner_targets(conn: sqlite3.Connection, kind: str,
                      targets: list[tuple[str, str]], *,
                      per_target: int = 3) -> dict[tuple[str, str], list[dict]]:
    """Owner-scoped receipt lookup for all_owners=true queries so same-named
    entities/relations from different users never share receipts."""
    by_owner: dict[str, list[str]] = {}
    for owner, key in targets:
        by_owner.setdefault(owner, []).append(key)
    out: dict[tuple[str, str], list[dict]] = {}
    for owner, keys in by_owner.items():
        for key, rows in for_targets(
                conn, kind, keys, owner=owner, per_target=per_target).items():
            out[(owner, key)] = rows
    return out


def move(conn: sqlite3.Connection, old: str, new: str, *, owner: str,
         kind: str) -> None:
    """Re-point receipts after an alias merge, dropping exact duplicates."""
    if old == new:
        return
    conn.execute(
        "UPDATE OR IGNORE kg_evidence SET target_key=? "
        "WHERE owner=? AND target_kind=? AND target_key=?",
        (new, owner, kind, old))
    conn.execute(
        "DELETE FROM kg_evidence WHERE owner=? AND target_kind=? AND target_key=?",
        (owner, kind, old))


def remove(conn: sqlite3.Connection, key: str, *, owner: str, kind: str) -> None:
    conn.execute(
        "DELETE FROM kg_evidence WHERE owner=? AND target_kind=? AND target_key=?",
        (owner, kind, key))
