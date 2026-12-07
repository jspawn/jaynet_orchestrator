"""Exploration ledger: a bounded, owner-scoped projection of raw trace events."""
import asyncio

import pytest

from runtime.tool_base import ToolContext
from runtime.trace import Trace
from tools.trace.query import TraceQuery


def _ctx(db, owner="alice"):
    return ToolContext(request_id="run-1", budget=None,
                       config={"trace": {"db_path": str(db)}},
                       owner=owner, is_admin=True)


def _run(tool, args, ctx):
    return asyncio.run(tool.execute(args, ctx))


@pytest.fixture
def traced(tmp_path):
    db = tmp_path / "trace.db"
    trace = Trace(db)
    trace.start_run("run-1", "prove the model card claim", owner="alice")
    trace.log("run-1", "todos", 0, {"items": [
        {"id": 1, "title": "read the card", "status": "done"},
        {"id": 2, "title": "verify the claim", "status": "pending"},
    ]})
    trace.log("run-1", "subagent_start", 1,
              {"name": "research", "task": "find primary evidence", "model": "local"})
    trace.log("run-1", "tool_result", 1,
              {"tool": "web.search", "status": "error", "error": "timeout"})
    trace.log("run-1", "tool_result", 2, {
        "tool": "code.check", "status": "ok",
        "result_preview": {"result": {"exit_code": 1, "stderr": "assertion failed"}}})
    trace.log("run-1", "tool_result", 3, {
        "tool": "kg.add_relation", "status": "ok",
        "args": {"src": "model-x", "rel": "supports", "dst": "128k",
                 "evidence": [{"quote": "128K context"}]},
        "result_preview": {"edge": "model-x -[supports]-> 128k"}})
    trace.log("run-1", "verify", 4, {"ok": True, "report": "source quote matched"})
    trace.log("run-1", "subagent_finish", 4,
              {"name": "research", "status": "ok", "sub_run_id": "child-1"})
    trace.finish_run("run-1", "ok", "done")
    trace.close()
    return db


def test_exploration_projects_coverage_lineage_and_failures(traced):
    result = _run(TraceQuery(), {"view": "exploration"}, _ctx(traced))
    assert result.status == "ok"
    ledger = result.result
    assert ledger["run_id"] == "run-1"
    assert ledger["summary"] == {
        "intents": 3, "open_intents": 1, "attempts": 3, "failed_attempts": 2,
        "facts": 1, "findings": 1, "verified_findings": 1,
    }
    nodes = ledger["nodes"]
    assert sum(n["kind"] == "goal" for n in nodes) == 1
    child = next(n for n in nodes if n["kind"] == "intent"
                 and n.get("source") == "subagent")
    assert child["status"] == "ok" and child["sub_run_id"] == "child-1"
    fact = next(n for n in nodes if n["kind"] == "fact")
    assert fact["evidence_count"] == 1
    assert fact["derived_from"].startswith("attempt:")
    assert any(n["kind"] == "finding" and n["status"] == "verified" for n in nodes)
    assert any(n["kind"] == "attempt" and n["status"] == "failed"
               and "assertion failed" in n["summary"] for n in nodes)


def test_exploration_limit_keeps_root_and_full_summary(traced):
    ledger = _run(TraceQuery(), {"view": "exploration", "run_id": "run-1",
                                 "limit": 2}, _ctx(traced)).result
    assert ledger["count"] == 2
    assert len(ledger["nodes"]) == 3
    assert ledger["nodes"][0]["kind"] == "goal"
    assert ledger["summary"]["attempts"] == 3


def test_exploration_respects_run_ownership(traced):
    denied = _run(TraceQuery(), {"view": "exploration", "run_id": "run-1"},
                  _ctx(traced, owner="bob"))
    assert denied.status == "error"
    assert "not owned" in denied.error
