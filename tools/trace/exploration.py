"""Compact exploration ledger projected from a run's existing trace events.

The raw event stream remains the source of truth. Todos become planned intents,
sub-agent launches become executed intents, tool results become attempts, and KG
writes/verification events become facts/findings linked back to their event IDs.
No model write-back or duplicate transcript is required.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict

_BOOKKEEPING = {"todos", "note.set", "run.badge", "context.pin"}
_FACT_TOOLS = {"kg.upsert_entity", "kg.add_relation"}
_FAILED_EXIT_RE = re.compile(r'"exit_code"\s*:\s*(-?[1-9]\d*)')
_FAILED_BOOL_RE = re.compile(r'"(?:ok|passed)"\s*:\s*false\b', re.IGNORECASE)


def _dict(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _clip(value, limit: int = 300) -> str:
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, default=str)
    value = value.strip()
    return value if len(value) <= limit else value[:limit] + "…"


def _node(kind: str, node_id: str, title: str, status: str, **extra) -> dict:
    return {"node_id": node_id, "kind": kind, "title": _clip(title, 240),
            "status": status, **extra}


def _attempt_error(payload: dict) -> str:
    if payload.get("status") == "error":
        return _clip(payload.get("error") or "unknown tool error")
    raw_preview = payload.get("result_preview")
    preview = _dict(raw_preview)
    if not preview and isinstance(raw_preview, str) and raw_preview.strip():
        # result_preview is clipped at preview_cap in loop.py; truncated JSON
        # still carries exit_code / ok=false markers when present in the slice.
        m = _FAILED_EXIT_RE.search(raw_preview)
        if m:
            return f"command exited {m.group(1)}"
        if _FAILED_BOOL_RE.search(raw_preview):
            return "tool returned a failed result"
        return ""
    result = preview.get("result")
    result = result if isinstance(result, dict) else {}
    if result.get("ok") is False or result.get("passed") is False:
        return _clip(result.get("stderr") or result.get("error")
                     or "tool returned a failed result")
    code = result.get("exit_code")
    if isinstance(code, int) and code != 0:
        return _clip(result.get("stderr") or f"command exited {code}")
    return ""


def _fact(tool: str, args: dict, event_id: int) -> dict | None:
    if tool == "kg.upsert_entity":
        title = f"entity: {args.get('name', '?')}"
    elif tool == "kg.add_relation":
        title = f"relation: {args.get('src', '?')} -[{args.get('rel', '?')}]-> {args.get('dst', '?')}"
    else:
        return None
    return _node("fact", f"fact:{event_id}", title, "captured",
                 event_id=event_id, derived_from=f"attempt:{event_id}",
                 evidence_count=len(args.get("evidence") or []))


def _apply_todos(nodes: list[dict], todo_nodes: dict[str, dict],
                 items, event_id: int, root_id: str) -> None:
    """Reconcile a full todos snapshot in place so repeated updates do not
    duplicate intents or leave superseded pending/working rows open."""
    seen: set[str] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id", "?")
        tid = str(item_id)
        seen.add(tid)
        title = _clip(item.get("title") or "untitled intent", 240)
        status = str(item.get("status") or "pending")
        existing = todo_nodes.get(tid)
        if existing is not None:
            existing["title"] = title
            existing["status"] = status
            existing["event_id"] = event_id
        else:
            node = _node(
                "intent", f"todo:{tid}", title, status,
                event_id=event_id, parent_id=root_id,
                source="todo", todo_id=item_id)
            todo_nodes[tid] = node
            nodes.append(node)
    removed = [tid for tid in todo_nodes if tid not in seen]
    if removed:
        drop = {id(todo_nodes.pop(tid)) for tid in removed}
        nodes[:] = [n for n in nodes if id(n) not in drop]


def build(run: dict, rows, limit: int) -> dict:
    """Build a bounded node list plus full-run coverage counters."""
    run_id = str(run["id"])
    root_id = f"goal:{run_id}"
    nodes = [_node("goal", root_id, run["user_message"] or "(content stripped)",
                   run["status"] or "unknown")]
    todo_nodes: dict[str, dict] = {}
    active_children: dict[str, list[dict]] = defaultdict(list)
    active_by_invocation: dict[str, dict] = {}
    attempts = 0
    failed_attempts = 0

    for row in rows:
        kind = row["kind"]
        event_id = int(row["id"])
        payload = _dict(row["payload_json"])
        iteration = row["iteration"]
        if kind == "todos":
            _apply_todos(nodes, todo_nodes, payload.get("items"), event_id, root_id)
        elif kind == "subagent_start":
            name = str(payload.get("name") or "sub-agent")
            inv_id = str(payload.get("invocation_id") or "").strip()
            child = _node("intent", f"subagent:{event_id}",
                          payload.get("task") or name, "running",
                          event_id=event_id, parent_id=root_id,
                          source="subagent", name=name,
                          model=payload.get("model") or "")
            active_children[name].append(child)
            if inv_id:
                active_by_invocation[inv_id] = child
            nodes.append(child)
        elif kind == "subagent_finish":
            name = str(payload.get("name") or "sub-agent")
            inv_id = str(payload.get("invocation_id") or "").strip()
            matched: dict | None = (
                active_by_invocation.pop(inv_id, None) if inv_id else None
            )
            pending = active_children.get(name) or []
            if matched is not None:
                try:
                    pending.remove(matched)
                except ValueError:
                    pass
            elif pending:
                matched = pending.pop(0)
            if matched is not None:
                matched["status"] = str(payload.get("status") or "unknown")
                matched["sub_run_id"] = payload.get("sub_run_id")
        elif kind == "tool_result":
            tool = str(payload.get("tool") or "")
            if not tool or tool in _BOOKKEEPING:
                continue
            attempts += 1
            error = _attempt_error(payload)
            failed_attempts += bool(error)
            status = "failed" if error else "ok"
            nodes.append(_node(
                "attempt", f"attempt:{event_id}", tool, status,
                event_id=event_id, parent_id=root_id, iteration=iteration,
                summary=_clip(error or payload.get("result_preview") or "", 300)))
            if not error:
                fact = _fact(tool, _dict(payload.get("args")), event_id)
                if fact is not None:
                    nodes.append(fact)
        elif kind == "verify":
            ok = payload.get("ok") is True
            nodes.append(_node(
                "finding", f"finding:{event_id}", "verification",
                "verified" if ok else "failed", event_id=event_id,
                parent_id=root_id,
                summary=_clip(payload.get("report") or payload.get("error") or "")))

    intents = [n for n in nodes if n["kind"] == "intent"]
    facts = [n for n in nodes if n["kind"] == "fact"]
    findings = [n for n in nodes if n["kind"] == "finding"]
    summary = {
        "intents": len(intents),
        "open_intents": sum(n["status"] not in (
            "done", "ok", "verified", "failed", "blocked", "cancelled",
            "error", "stalled", "budget_exceeded") for n in intents),
        "attempts": attempts,
        "failed_attempts": failed_attempts,
        "facts": len(facts),
        "findings": len(findings),
        "verified_findings": sum(n["status"] == "verified" for n in findings),
    }
    # Keep the goal plus the newest nodes; counters still describe the whole run.
    if limit < 1:
        selected = [nodes[0]]
    elif len(nodes) <= limit + 1:
        selected = nodes
    else:
        selected = [nodes[0], *nodes[-limit:]]
    return {"view": "exploration", "run_id": run_id, "summary": summary,
            "count": len(selected) - 1, "nodes": selected}
