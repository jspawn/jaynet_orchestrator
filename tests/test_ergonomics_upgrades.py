"""Unit tests for the 3 ergonomics upgrades:
1. Scoped workspace-edit and prefix-matched command auto-approval policy.
2. Resumable / steerable subagents (`child_id` + `resume_id`).
3. Non-blocking reactive background job completion notifications.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from runtime.budget import Budget
from runtime.confirm_policy import matches_auto_approval
from runtime.loop import _deliver_finished_jobs
from runtime.run_state import RunState
from runtime.spawn_service import SpawnService
from runtime.tool_base import ToolContext
from tools.job.runner import poll_watched_jobs

# ---- 1. Scoped & prefix auto-approval policy ---------------------------------


def test_workspace_edit_auto_approval_confines_strictly_to_work_root(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    link = ws / "escape.txt"
    link.symlink_to(outside)

    cfg = {"confirmation": {"enabled": True, "auto_approve_workspace_edits": True}}
    ctx = ToolContext(request_id="r1", config=cfg, budget=None, work_root=str(ws))

    # Inside workspace -> auto-approved
    assert matches_auto_approval("fs.write", {"path": "a/b.py"}, ctx, cfg) == "workspace_edit"
    assert matches_auto_approval("fs.edit", {"path": str(ws / "foo.py")}, ctx, cfg) == "workspace_edit"

    # Outside workspace, traversal, or symlink escape -> NOT auto-approved
    assert matches_auto_approval("fs.write", {"path": "../outside.txt"}, ctx, cfg) is None
    assert matches_auto_approval("fs.write", {"path": str(outside)}, ctx, cfg) is None
    assert matches_auto_approval("fs.edit", {"path": "escape.txt"}, ctx, cfg) is None

    # code.patch checks every touched diff header path
    good_diff = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x\n+y\n"
    bad_diff = "--- a/../outside.txt\n+++ b/../outside.txt\n@@ -1 +1 @@\n-x\n+y\n"
    assert matches_auto_approval("code.patch", {"diff": good_diff}, ctx, cfg) == "workspace_edit"
    assert matches_auto_approval("code.patch", {"diff": bad_diff}, ctx, cfg) is None

    # Disabled by default -> None
    cfg_off = {"confirmation": {"enabled": True, "auto_approve_workspace_edits": False}}
    assert matches_auto_approval("fs.write", {"path": "a.py"}, ctx, cfg_off) is None

    # Never auto-approves non-edit or destructive tools
    assert matches_auto_approval("git.push", {"remote": "origin"}, ctx, cfg) is None
    assert matches_auto_approval("llm.call", {"model": "claude"}, ctx, cfg) is None


def test_command_prefix_auto_approval_rejects_metacharacters(tmp_path, monkeypatch):
    cfg = {
        "confirmation": {
            "enabled": True,
            "allow_command_prefixes": ["pytest", "ruff check", "git diff"],
        }
    }
    ctx = ToolContext(request_id="r2", config=cfg, budget=None, work_root=str(tmp_path))
    monkeypatch.setattr("tools.code.run.sandbox_missing", lambda prefix: None)

    # Clean single commands match token-for-token
    assert matches_auto_approval("code.run", {"command": "pytest tests/ -q"}, ctx, cfg) == "command_prefix:pytest"
    assert matches_auto_approval("ops.run", {"command": "ruff check runtime"}, ctx, cfg) is None
    assert matches_auto_approval("test.run", {"command": "git diff --stat"}, ctx, cfg) is None
    for field in ({"env": {"LANG": "C"}}, {"network": True}, {"cwd": str(tmp_path.parent)}):
        assert matches_auto_approval("code.run", {"command": "pytest", **field}, ctx) is None
    assert matches_auto_approval("ops.run", {"command": "git diff $FILE"}, ctx) is None

    # Prefix boundary: "pytest-evil" must NOT match "pytest"
    assert matches_auto_approval("code.run", {"command": "pytest-evil"}, ctx, cfg) is None
    # Shell chaining, piping, substitution, redirections -> rejected
    for bad in (
        "pytest && rm -rf /",
        "pytest; id",
        "pytest | cat",
        "pytest $(whoami)",
        "pytest `whoami`",
        "pytest > /tmp/x",
        "pytest\nrm -rf /",
        "pytest &",
    ):
        assert matches_auto_approval("code.run", {"command": bad}, ctx, cfg) is None, bad

    cfg["tools"] = {"code": {"run": {"sandbox_prefix": []}}}
    assert matches_auto_approval("code.run", {"command": "pytest"}, ctx) is None

    # Non-shell code.run (language=python) is never matched by shell prefixes
    assert matches_auto_approval("code.run", {"command": "pytest", "language": "python"}, ctx, cfg) is None


# ---- 2. Resumable / steerable subagents --------------------------------------


class _FakeRuntime:
    model = "local-orchestrator"

    def __init__(self):
        self.calls: list[dict] = []

    async def run(self, task: str, **kwargs):
        self.calls.append({"task": task, **kwargs})
        n = len(self.calls)
        return {
            "status": "ok",
            "answer": f"reply-{n}: {task}",
            "run_id": f"sub-{n}",
            "budget": {"cost_usd": 0.0, "total_tokens": 100, "iterations": 1},
            "files_changed": [],
            "private_tainted": n == 1,  # first turn introduces taint
        }


def test_spawn_service_resume_preserves_history_and_monotonic_taint():
    rt = _FakeRuntime()
    rs = RunState(budget=Budget(
        max_iterations=20, max_wall_clock_s=60.0, max_cost_usd=1.0, max_total_tokens=10000))
    events: list[tuple] = []

    async def emit(kind, it, payload):
        events.append((kind, it, payload))

    svc = SpawnService(
        runtime=rt, run_config={"models": {}}, rs=rs, emit=emit,
        depth=0, max_depth=3, brain_gate=False, agent_cfg={}, run_overrides={},
        run_id="parent-1", confirm_provider=None, ask_provider=None,
        share_private=False, auto_confirm=False, disabled_tools=None,
        work_root="/tmp/ws", extra_roots=None, run_tmp=Path("/tmp"),
        project_id=None, owner="u", is_admin=True, think=True,
    )

    c1 = asyncio.run(svc.spawn("first task", tools=["fs.read"], name="worker"))
    assert c1["status"] == "ok"
    cid = c1["child_id"]
    assert cid and len(cid) == 8
    assert rt.calls[0]["history"] is None
    assert rt.calls[0]["initial_private_taint"] is False
    assert rs.private_taint

    # Resume same child_id -> receives turn-1 history, same tools/name, and monotonic taint
    c2 = asyncio.run(svc.spawn("follow-up steering", resume_id=cid))
    assert c2["status"] == "ok"
    assert c2["child_id"] == cid
    assert rt.calls[1]["history"] == [
        {"role": "user", "content": "first task"},
        {"role": "assistant", "content": "reply-1: first task"},
    ]
    assert rt.calls[1]["tools"] == ["fs.read"]
    assert rt.calls[1]["initial_private_taint"] is True

    # Unknown resume_id fails cleanly with active sessions hint
    bad = asyncio.run(svc.spawn("oops", resume_id="deadbeef"))
    assert bad["status"] == "error"
    assert cid in bad["error"]


# ---- 3. Non-blocking reactive background job notifications -------------------


def test_deliver_finished_jobs_injects_notification_and_pops_watched(tmp_path):
    jobs_root = tmp_path / "jobs"
    jdir = jobs_root / "20261213-build"
    jdir.mkdir(parents=True)
    (jdir / "meta.json").write_text(json.dumps({
        "job_id": "20261213-build",
        "name": "nightly-build",
        "pid": 999999,
        "owner": "u",
    }))
    (jdir / "stdout.log").write_text("line1\nbuild succeeded\n")
    (jdir / "exit_code").write_text("0\n")

    cfg = {"tools": {"job": {"jobs_root": str(jobs_root)}}}
    ctx = ToolContext(request_id="r3", config=cfg, budget=None)

    watched = ["20261213-build"]
    done = poll_watched_jobs(ctx, watched)
    assert len(done) == 1
    assert done[0]["state"] == "succeeded"
    assert done[0]["exit_code"] == 0
    assert "build succeeded" in done[0]["log_tail"]
    assert watched == []

    # End-to-end _deliver_finished_jobs emits progress + system message + taints
    rs = RunState(budget=Budget(
        max_iterations=5, max_wall_clock_s=60.0, max_cost_usd=1.0, max_total_tokens=10000))
    rs.watched_jobs = ["20261213-build"]
    emitted: list[tuple] = []

    async def emit(kind, it, data):
        emitted.append((kind, it, data))

    asyncio.run(_deliver_finished_jobs(ctx, rs, emit))
    assert rs.watched_jobs == []
    assert any(k == "progress" and "nightly-build" in d.get("label", "") for k, _, d in emitted)
    assert len(rs.messages) == 1
    assert rs.messages[0]["role"] == "system"
    assert "build succeeded" in rs.messages[0]["content"]
    assert 0 in rs.private_taint


def test_patch_approval_uses_effective_paths(tmp_path):
    ws = tmp_path / "project"
    ws.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    (ws / "linked").symlink_to(other, target_is_directory=True)
    ctx = ToolContext(request_id="patch", budget=None, work_root=str(ws),
                      extra_roots=[str(other)],
                      config={"confirmation": {"auto_approve_workspace_edits": True}})

    def approval(diff, strip=1):
        return matches_auto_approval("code.patch", {"diff": diff, "strip": strip}, ctx)

    assert approval("--- note\n+++ note\n@@ -1 +1 @@\n-a\n+b\n", 0)
    assert approval("--- a/src/note\n+++ b/src/note\n", 2)
    assert not approval("--- a/src/linked/item\n+++ b/src/linked/item\n", 2)
    assert not approval("--- note\n+++ note\n@@ -1,9 +1,9 @@\n-a\n+b\n"
                        "--- linked/item\n+++ linked/item\n@@ -1 +1 @@\n-x\n+y\n", 0)
    assert not approval("--- linked/item\n+++ linked/item\n", 0)
    for kind in ("rename", "copy"):
        assert not approval(f"{kind} from note\n{kind} to linked/item\n")
        assert approval(f"{kind} from note\n{kind} to new-note\n")
    assert not approval("new file mode 120000\n--- /dev/null\n+++ b/note\n")
    assert not approval("--- a/note\n+++ b/note\n", -1)
    assert approval("--- a/note\n+++ b/note\n@@ -1 +1 @@\n--- old text\n+++ new text\n")
