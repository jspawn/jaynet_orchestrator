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


def test_exploration_reconciles_todo_snapshots_and_truncated_errors(tmp_path):
    db = tmp_path / "trace.db"
    trace = Trace(db)
    trace.start_run("run-2", "fix tests", owner="alice")
    trace.log("run-2", "todos", 0, {"items": [
        {"id": 1, "title": "inspect", "status": "working"},
        {"id": 2, "title": "patch", "status": "pending"},
        {"id": 3, "title": "obsolete", "status": "pending"},
    ]})
    trace.log("run-2", "todos", 1, {"items": [
        {"id": 1, "title": "inspect", "status": "done"},
        {"id": 2, "title": "patch", "status": "working"},
    ]})
    trace.log("run-2", "todos", 2, {"items": [
        {"id": 1, "title": "inspect", "status": "done"},
        {"id": 2, "title": "patch", "status": "done"},
    ]})
    # Truncated non-JSON result_preview still detects failed exit_code.
    trace.log("run-2", "tool_result", 1, {
        "tool": "code.run", "status": "ok",
        "result_preview": '{"status": "ok", "result": {"exit_code": 2, "stdout": "long...',
    })
    trace.finish_run("run-2", "ok", "done")
    trace.close()

    ledger = _run(TraceQuery(), {"view": "exploration", "run_id": "run-2"},
                  _ctx(db)).result
    assert ledger["summary"]["intents"] == 2
    assert ledger["summary"]["open_intents"] == 0
    assert ledger["summary"]["attempts"] == 1
    assert ledger["summary"]["failed_attempts"] == 1
    todo_nodes = [n for n in ledger["nodes"] if n.get("source") == "todo"]
    assert [n["node_id"] for n in todo_nodes] == ["todo:1", "todo:2"]
    assert all(n["status"] == "done" for n in todo_nodes)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_args", [
    {"limit": 0}, {"limit": -5}, {"limit": 101}, {"limit": None},
    {"limit": "10"}, {"limit": True}, {"max_payload_chars": 79},
    {"max_payload_chars": 4001}, {"max_payload_chars": None},
    {"max_payload_chars": "bad"},
])
async def test_trace_query_rejects_out_of_bounds_args(tmp_path, bad_args):
    db = tmp_path / "trace.db"
    t = Trace(str(db))
    t.start_run("r1", "goal msg", owner="alice")
    t.log("r1", "tool_result", 1, {"tool": "code.run", "status": "ok", "result_preview": "step 1"})
    t.finish_run("r1", "ok")
    ctx = ToolContext(request_id="b4", config={"trace": {"db_path": str(db)}},
                      budget=None, owner="alice")
    res = await TraceQuery().execute({"view": "exploration", "run_id": "r1", **bad_args}, ctx)
    assert res.status == "error" and "must be an integer between" in (res.error or "")


def test_exploration_non_positive_limit_and_parallel_invocation_correlation():
    import json

    from tools.trace import exploration
    run_row = {"id": "r1", "user_message": "goal", "status": "ok"}
    rows = [
        {"id": 1, "kind": "tool_result", "iteration": 1,
         "payload_json": json.dumps({"tool": "code.run", "status": "ok", "result_preview": "a"})},
    ]
    for lim in (0, -1, -99):
        out = exploration.build(run_row, rows, limit=lim)
        assert out["count"] == 0 and len(out["nodes"]) == 1
        assert out["nodes"][0]["node_id"] == "goal:r1"

    p_rows = [
        {"id": 10, "kind": "subagent_start", "iteration": 1,
         "payload_json": json.dumps({"name": "worker", "task": "first task",
                                     "model": "m", "invocation_id": "inv-1"})},
        {"id": 11, "kind": "subagent_start", "iteration": 1,
         "payload_json": json.dumps({"name": "worker", "task": "second task",
                                     "model": "m", "invocation_id": "inv-2"})},
        {"id": 12, "kind": "subagent_finish", "iteration": 1,
         "payload_json": json.dumps({"name": "worker", "status": "error",
                                     "sub_run_id": "child-2", "invocation_id": "inv-2"})},
        {"id": 13, "kind": "subagent_finish", "iteration": 1,
         "payload_json": json.dumps({"name": "worker", "status": "ok",
                                     "sub_run_id": "child-1", "invocation_id": "inv-1"})},
    ]
    out = exploration.build(run_row, p_rows, limit=20)
    intents = {n["title"]: n for n in out["nodes"] if n["kind"] == "intent"}
    assert intents["first task"]["status"] == "ok" and intents["first task"]["sub_run_id"] == "child-1"
    assert intents["second task"]["status"] == "error" and intents["second task"]["sub_run_id"] == "child-2"
    assert out["summary"]["open_intents"] == 0
