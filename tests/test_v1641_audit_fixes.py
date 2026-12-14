"""Regression tests for the 2026-12-14 v1.64.0 audit findings (B1–B9)."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from runtime.budget import Budget
from runtime.loop import _can_run_parallel
from runtime.run_setup import format_output_spec_requirement
from runtime.spawn_service import SpawnService
from runtime.todos import MAX_REQ, TodoList
from runtime.tool_base import Tool, ToolContext, ToolResult
from tools.job.runner import JobStart, _tail
from tools.model import catalog as MC
from tools.model import measure as MM
from tools.specialist import delegate as DEL


def _budget() -> Budget:
    return Budget(max_iterations=10, max_wall_clock_s=60.0,
                  max_cost_usd=1.0, max_total_tokens=100_000)


def _measure_ctx(tmp_path: Path) -> ToolContext:
    cfg = {
        "models": {
            "db": str(tmp_path / "presets.db"),
            "presets": {
                "specialist": {
                    "alias": "local-specialist",
                    "preset": str(tmp_path / "specialist.conf"),
                    "gpu": "0",
                    "port": 8081,
                },
            },
        },
        "tools": {"serve": {"state_dir": str(tmp_path / "serve")}},
    }
    return ToolContext(request_id="req-b1", config=cfg, budget=_budget())


# --------------------------------------------------------------------------- #
# B1 — model.measure post-eviction restoration across settling, baseline, probe
# --------------------------------------------------------------------------- #

def test_b1_cancel_during_settling_restores_evicted_without_stopping_server(
    monkeypatch, tmp_path,
):
    ctx = _measure_ctx(tmp_path)
    evicted = [{"kind": "slot", "slot": "brain", "preset": "qwen4"}]
    calls = {"restore": [], "stop": 0}

    monkeypatch.setattr(MC, "_gpus", lambda _ctx: ["0", "1"])

    async def fake_plan(_ctx, _pseudo, include_brain=False):
        return list(evicted)

    async def fake_evict(_ctx, plan):
        return list(plan), []

    async def fake_restore(_ctx, stopped):
        calls["restore"].append(list(stopped))
        return ["brain: back"]

    async def fake_stop(_ctx, rec):
        calls["stop"] += 1

    async def cancel_sleep(_secs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(MC, "plan_eviction", fake_plan)
    monkeypatch.setattr(MC, "evict_records", fake_evict)
    monkeypatch.setattr(MC, "restore_evicted", fake_restore)
    monkeypatch.setattr(MC, "_stop_serve_record", fake_stop)
    monkeypatch.setattr(MM.asyncio, "sleep", cancel_sleep)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(MM.ModelMeasure().execute({"preset": "specialist"}, ctx))

    assert calls["restore"] == [evicted]
    assert calls["stop"] == 0


def test_b1_baseline_failure_restores_evicted_and_returns_error(
    monkeypatch, tmp_path,
):
    ctx = _measure_ctx(tmp_path)
    evicted = [{"kind": "slot", "slot": "brain", "preset": "qwen4"}]
    calls = {"restore": [], "stop": 0}

    monkeypatch.setattr(MC, "_gpus", lambda _ctx: ["0"])

    async def fake_plan(_ctx, _pseudo, include_brain=False):
        return list(evicted)

    async def fake_evict(_ctx, plan):
        return list(plan), []

    async def fake_restore(_ctx, stopped):
        calls["restore"].append(list(stopped))
        return ["brain: back"]

    async def fake_stop(_ctx, rec):
        calls["stop"] += 1

    async def instant_sleep(_secs):
        return None

    async def boom_used(_ctx):
        raise RuntimeError("rocm-smi failed")

    monkeypatch.setattr(MC, "plan_eviction", fake_plan)
    monkeypatch.setattr(MC, "evict_records", fake_evict)
    monkeypatch.setattr(MC, "restore_evicted", fake_restore)
    monkeypatch.setattr(MC, "_stop_serve_record", fake_stop)
    monkeypatch.setattr(MM.asyncio, "sleep", instant_sleep)
    monkeypatch.setattr(MM.ModelMeasure, "_used_map", staticmethod(boom_used))

    res = asyncio.run(MM.ModelMeasure().execute({"preset": "specialist"}, ctx))
    assert res.status == "error"
    assert "rocm-smi failed" in (res.error or "")
    assert calls["restore"] == [evicted]
    assert calls["stop"] == 0


def test_b1_cancel_during_probe_still_restores_even_when_shutdown_fails(
    monkeypatch, tmp_path,
):
    ctx = _measure_ctx(tmp_path)
    evicted = [{"kind": "slot", "slot": "brain", "preset": "qwen4"}]
    order: list[str] = []

    monkeypatch.setattr(MC, "_gpus", lambda _ctx: ["0"])

    async def fake_plan(_ctx, _pseudo, include_brain=False):
        return list(evicted)

    async def fake_evict(_ctx, plan):
        return list(plan), []

    async def fake_restore(_ctx, stopped):
        order.append("restore")
        assert stopped == evicted
        return ["brain: back"]

    async def failing_stop(_ctx, rec):
        order.append("stop")
        raise RuntimeError("stop failed")

    async def instant_sleep(_secs):
        return None

    async def ok_used(_ctx):
        return {"0": 1.0}

    async def cancel_load(self, *args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(MC, "plan_eviction", fake_plan)
    monkeypatch.setattr(MC, "evict_records", fake_evict)
    monkeypatch.setattr(MC, "restore_evicted", fake_restore)
    monkeypatch.setattr(MC, "_stop_serve_record", failing_stop)
    monkeypatch.setattr(MM.asyncio, "sleep", instant_sleep)
    monkeypatch.setattr(MM.ModelMeasure, "_used_map", staticmethod(ok_used))
    monkeypatch.setattr(MC, "_mem_available_gib", lambda: 64.0)
    monkeypatch.setattr(MM.ModelMeasure, "_load_and_measure", cancel_load)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(MM.ModelMeasure().execute({"preset": "specialist"}, ctx))

    assert order == ["stop", "restore"]


# --------------------------------------------------------------------------- #
# B2 — GPU-exclusive tool serialization (including model.measure & declarative)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("lifecycle_tool", [
    "model.measure",
    "model.use",
    "serve.start",
    "serve.stop",
    "specialist.delegate",
    "code.delegate",
    "image.generate",
    "audio.speak",
])
def test_b2_lifecycle_tools_serialize_against_inference_siblings(lifecycle_tool):
    pending = [{"name": lifecycle_tool}, {"name": "agent.fanout"}]
    assert _can_run_parallel({"enabled": True}, pending) is False


def test_b2_readonly_control_and_declarative_gpu_exclusive_attribute():
    assert _can_run_parallel(
        {"enabled": True}, [{"name": "fs.read"}, {"name": "agent.fanout"}],
    ) is True

    class _CustomGpuTool(Tool):
        name = "custom.gpu_op"
        gpu_exclusive = True
        description = "custom gpu tool"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, args, context):
            return ToolResult(status="ok", result={})

    reg = {"custom.gpu_op": _CustomGpuTool()}
    assert _can_run_parallel(
        {"enabled": True},
        [{"name": "custom.gpu_op"}, {"name": "fs.read"}],
        registry=reg,
    ) is False


# --------------------------------------------------------------------------- #
# B3 — isolated specialist resume keeps the original worktree
# --------------------------------------------------------------------------- #

def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
    (repo / "README.md").write_text("base\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


def _make_spawn_service(repo: Path, runtime_stub) -> SpawnService:
    rs = SimpleNamespace(
        budget=_budget(),
        allowed=["fs.read", "fs.write"],
        private_taint=False,
        todo_list=TodoList(),
    )

    async def _emit(*_a, **_kw):
        return None

    return SpawnService(
        runtime=runtime_stub,
        run_config={"models": {}},
        rs=rs,
        emit=_emit,
        depth=0,
        max_depth=3,
        brain_gate=False,
        agent_cfg={"default_sub_iterations": 5},
        run_overrides={},
        run_id="run-b3",
        confirm_provider=None,
        ask_provider=None,
        share_private=False,
        auto_confirm=True,
        disabled_tools=None,
        work_root=str(repo),
        extra_roots=[],
        run_tmp=str(repo / ".tmp"),
        project_id=None,
        owner="admin",
        is_admin=True,
        think=False,
    )


def test_b3_isolated_resume_reuses_same_worktree_and_sees_turn1_file(
    monkeypatch, tmp_path,
):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    seen_roots: list[str] = []
    seen_histories: list[list | None] = []

    class _FakeRuntime:
        model = "local-orchestrator"

        async def run(self, task, **kw):
            wr = Path(kw["work_root"])
            seen_roots.append(str(wr))
            seen_histories.append(kw.get("history"))
            if len(seen_roots) == 1:
                (wr / "note.txt").write_text("from-turn-1\n")
                return {"status": "ok", "answer": "wrote note.txt", "budget": {}}
            content = (wr / "note.txt").read_text().strip()
            return {"status": "ok", "answer": f"read:{content}", "budget": {}}

    svc = _make_spawn_service(repo, _FakeRuntime())
    ctx = ToolContext(
        request_id="req-b3",
        config={"tools": {"code": {"delegate": {"auto_verify": False}}},
                "agent": {"verify_delegate_authored_check": False}},
        budget=_budget(),
        work_root=str(repo),
        spawn=svc.spawn,
    )

    # Bypass live-slot / strength routing so the test stays deterministic offline
    async def _no_route(self, run):
        return None

    monkeypatch.setattr(DEL.SpecialistDelegate, "_route_model", _no_route)

    wt_calls = 0
    real_make_wt = DEL._make_worktree

    async def _counting_make_wt(c):
        nonlocal wt_calls
        wt_calls += 1
        return await real_make_wt(c)

    monkeypatch.setattr(DEL, "_make_worktree", _counting_make_wt)

    tool = DEL.SpecialistDelegate()
    r1 = asyncio.run(tool.execute({"task": "write note.txt", "isolated": True}, ctx))
    assert r1.status == "ok", r1.error
    cid = r1.result["child_id"]
    wt_path = r1.result["isolation"]["worktree"]
    assert wt_calls == 1
    assert not (repo / "note.txt").exists()          # isolated from main tree

    r2 = asyncio.run(tool.execute(
        {"task": "read note.txt", "isolated": True, "resume_id": cid}, ctx,
    ))
    assert r2.status == "ok", r2.error
    assert wt_calls == 1                             # never provisioned a second worktree
    assert seen_roots == [wt_path, wt_path]
    assert r2.result["answer"] == "read:from-turn-1"
    assert r2.result["isolation"]["worktree"] == wt_path
    assert seen_histories[1] is not None and len(seen_histories[1]) == 2


def test_b3_isolated_resume_reports_recovery_when_worktree_cleaned_or_removed(
    monkeypatch, tmp_path,
):
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    class _NoopRuntime:
        model = "local-orchestrator"

        async def run(self, task, **kw):
            return {"status": "ok", "answer": "nothing changed", "budget": {}}

    svc = _make_spawn_service(repo, _NoopRuntime())
    ctx = ToolContext(
        request_id="req-b3-clean",
        config={"tools": {"code": {"delegate": {"auto_verify": False}}},
                "agent": {"verify_delegate_authored_check": False}},
        budget=_budget(),
        work_root=str(repo),
        spawn=svc.spawn,
    )

    async def _no_route(self, run):
        return None

    monkeypatch.setattr(DEL.SpecialistDelegate, "_route_model", _no_route)

    tool = DEL.SpecialistDelegate()
    # Turn 1 makes no edits -> _worktree_report cleans up the worktree
    r1 = asyncio.run(tool.execute({"task": "inspect only", "isolated": True}, ctx))
    assert r1.status == "ok", r1.error
    assert r1.result["isolation"] == {"cleaned_up": True}
    cid = r1.result["child_id"]

    # Turn 2 with resume_id must fail loudly with recovery guidance, not spawn work-B
    r2 = asyncio.run(tool.execute(
        {"task": "continue", "isolated": True, "resume_id": cid}, ctx,
    ))
    assert r2.status == "error"
    assert "cleaned up" in (r2.error or "")
    assert "without resume_id" in (r2.error or "")

    # Also cover external deletion of a previously dirty worktree
    class _DirtyRuntime:
        model = "local-orchestrator"

        async def run(self, task, **kw):
            (Path(kw["work_root"]) / "dirty.txt").write_text("x\n")
            return {"status": "ok", "answer": "edited", "budget": {}}

    svc2 = _make_spawn_service(repo, _DirtyRuntime())
    ctx2 = ToolContext(
        request_id="req-b3-gone",
        config=ctx.config, budget=_budget(), work_root=str(repo), spawn=svc2.spawn,
    )
    r3 = asyncio.run(tool.execute({"task": "edit", "isolated": True}, ctx2))
    assert r3.status == "ok"
    wt_dir = Path(r3.result["isolation"]["worktree"])
    shutil.rmtree(wt_dir)

    r4 = asyncio.run(tool.execute(
        {"task": "follow up", "resume_id": r3.result["child_id"]}, ctx2,
    ))
    assert r4.status == "error"
    assert "no longer exists" in (r4.error or "")


# --------------------------------------------------------------------------- #
# B4 — "Inspect & continue" preserves draft, attachments, and pinned skill
# --------------------------------------------------------------------------- #

def test_b4_inspect_and_continue_preserves_composer_state():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    app_js = Path(__file__).resolve().parent.parent / "web" / "static" / "app.js"
    harness = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");

function extractFn(name) {
  const idx = src.indexOf("function " + name + "(");
  const aidx = src.indexOf("async function " + name + "(");
  const start = (aidx !== -1 && (idx === -1 || aidx < idx)) ? aidx : idx;
  if (start === -1) throw new Error("missing " + name);
  let depth = 0, inStr = null, esc = false, started = false, inLineComment = false;
  for (let i = start; i < src.length; i++) {
    const ch = src[i];
    if (inLineComment) {
      if (ch === "\n") inLineComment = false;
      continue;
    }
    if (inStr) {
      if (esc) { esc = false; continue; }
      if (ch === "\\") { esc = true; continue; }
      if (ch === inStr) inStr = null;
      continue;
    }
    if (ch === "/" && src[i + 1] === "/") { inLineComment = true; i++; continue; }
    if (ch === '"' || ch === "'" || ch === "`") { inStr = ch; continue; }
    if (ch === "{") { depth++; started = true; }
    else if (ch === "}") {
      depth--;
      if (started && depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error("unclosed " + name);
}

const sendNowSrc = extractFn("sendNow");
const pollJobsSrc = extractFn("pollJobs");

const store = { "jaynet.jobSeen": JSON.stringify({ _primed: true }) };
const inputEl = { innerHTML: "unsent draft line", textContent: "unsent draft line" };
const chipsEl = { innerHTML: '<div class="chip">report.pdf</div>' };
const capturedBtns = [];
const fetchCalls = [];
let composerCleared = false;

const ctx = {
  JOB_SEEN_KEY: "jaynet.jobSeen",
  sending: false, chatEpoch: 0,
  currentRun: null,
  cur: null,
  pending: null,
  stickBottom: false,
  chat: { turns: [] },
  activeProject: null,
  CHAT_MODE: false,
  temporaryChat: false,
  _activePersona: null,
  _pinnedSkill: "research",
  pendingAttachments: [{ id: "att-1", name: "report.pdf", kind: "file", size: 123 }],
  sendQueue: [],
  _histIdx: 1,
  _histPush: () => {},
  composerClear: () => { composerCleared = true; inputEl.innerHTML = ""; },
  setStatus: () => {},
  sep: () => {},
  turnLabel: () => "",
  startResponse: () => ({ root: { querySelector: () => null, remove: () => {} } }),
  openStream: () => {},
  renderChips: () => {},
  renderQueue: () => {},
  budgetOverrides: () => null,
  compactionOverride: () => null,
  parallelOverride: () => null,
  samplingOverride: () => null,
  subBudgetOverride: () => null,
  archThreshold: () => null,
  archMode: () => null,
  ensureCid: () => "cid-1",
  stick: () => {},
  lsGet: (k, d) => (k in store ? JSON.parse(store[k]) : d),
  lsSet: (k, v) => { store[k] = JSON.stringify(v); },
  $: (sel) => (sel === "#input" ? inputEl : sel === "#chips" ? chipsEl : null),
  addMsg: () => ({
    appendChild: (b) => capturedBtns.push(b),
  }),
  document: {
    createElement: () => ({
      style: {},
      _listeners: {},
      addEventListener(ev, fn) { this._listeners[ev] = fn; },
    }),
  },
  fetch: async (url, opts) => {
    fetchCalls.push({ url, opts });
    if (url === "/api/jobs/finished") {
      return {
        ok: true,
        json: async () => ({
          jobs: [{ job_id: "j-42", name: "build", state: "succeeded", exit_code: 0, log_tail: "ok" }],
        }),
      };
    }
    return { ok: true, json: async () => ({ run_id: "run-99" }) };
  },
};

vm.runInNewContext(extractFn("postTurn") + "\n" + sendNowSrc + "\n" + pollJobsSrc, ctx);
(async () => {
  await ctx.pollJobs();
  if (capturedBtns.length !== 1) throw new Error("expected 1 button, got " + capturedBtns.length);
  await capturedBtns[0]._listeners.click();
  // let async sendNow settle
  await new Promise(r => setImmediate(r));
  const chatCall = fetchCalls.find(c => c.url === "/api/chat");
  if (!chatCall) throw new Error("no /api/chat request");
  const body = JSON.parse(chatCall.opts.body);
  console.log(JSON.stringify({
    message: body.message,
    attachments: body.attachments,
    draft: inputEl.innerHTML,
    chips: chipsEl.innerHTML,
    pendingAttachments: ctx.pendingAttachments,
    pinnedSkill: ctx._pinnedSkill,
    composerCleared,
  }));
})().catch(e => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(
        [node, "-e", harness, str(app_js)],
        capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert 'Background job "build" (j-42) succeeded (exit 0).' in data["message"]
    assert not data["message"].startswith("/skill ")
    assert data["attachments"] == []
    assert data["draft"] == "unsent draft line"
    assert "report.pdf" in data["chips"]
    assert len(data["pendingAttachments"]) == 1
    assert data["pinnedSkill"] == "research"
    assert data["composerCleared"] is False


# --------------------------------------------------------------------------- #
# B5 & B6 — atomic, identity-consistent todo batch updates & transition checks
# --------------------------------------------------------------------------- #

def test_b5_initial_batch_update_preserves_identity_across_reversed_omitted_and_dup_titles():
    # Reversed caller IDs must not swap statuses
    tl = TodoList()
    res = tl.apply({
        "action": "update",
        "items": [
            {"id": 2, "title": "Scan", "status": "done"},
            {"id": 1, "title": "Write", "status": "pending"},
        ],
    })
    assert res["status"] == "ok"
    by_title = {it["title"]: it["status"] for it in res["items"]}
    assert by_title == {"Scan": "done", "Write": "pending"}

    # Duplicate titles on initial creation get distinct items with their own statuses
    tl_dup = TodoList()
    res_dup = tl_dup.apply({
        "action": "update",
        "items": [
            {"title": "Check", "status": "done"},
            {"title": "Check", "status": "pending"},
        ],
    })
    assert res_dup["status"] == "ok"
    assert [(it["id"], it["status"]) for it in res_dup["items"]] == [
        (1, "done"), (2, "pending"),
    ]
    # Later ambiguous title update without id is rejected without mutating
    err_amb = tl_dup.apply({"action": "update", "title": "Check", "status": "failed"})
    assert err_amb["status"] == "error"
    assert "ambiguous" in err_amb["error"]
    assert [it["status"] for it in tl_dup.items] == ["done", "pending"]

    # Existing list rejects conflicting id vs title before mutating anything
    err_conflict = tl.apply({
        "action": "update",
        "items": [
            {"id": 2, "title": "Scan", "status": "failed"},
            {"id": 1, "title": "Write", "status": "done"},
        ],
    })
    assert err_conflict["status"] == "error"
    assert "conflicting identity" in err_conflict["error"]
    assert {it["title"]: it["status"] for it in tl.items} == {
        "Scan": "done", "Write": "pending",
    }

    # Ordinary sequential IDs on existing list work cleanly
    res_ok = tl.apply({
        "action": "update",
        "items": [
            {"id": 1, "title": "Scan", "status": "done"},
            {"id": 2, "title": "Write", "status": "done"},
        ],
    })
    assert res_ok["status"] == "ok"
    assert [it["status"] for it in res_ok["items"]] == ["done", "done"]


def test_b6_batch_atomicity_and_check_transition_preservation():
    # Title-only entry during initial seeding explicitly means pending
    tl_init = TodoList()
    res_init = tl_init.apply({
        "action": "update",
        "items": [
            {"title": "Scan", "status": "done", "check": "true"},
            {"title": "Write"},
        ],
    })
    assert res_init["status"] == "ok"
    assert [(i["title"], i["status"]) for i in res_init["items"]] == [
        ("Scan", "done"), ("Write", "pending"),
    ]
    assert len(res_init.get("checks_due") or []) == 1
    assert res_init["checks_due"][0]["title"] == "Scan"

    # Existing list: failed batch rolls back completely (status, notes, checks)
    tl = TodoList()
    tl.apply({"action": "set", "items": [{"title": "Scan"}, {"title": "Write"}]})
    tl.apply({"action": "update", "id": 1, "note": "prior-note"})

    bad = tl.apply({
        "action": "update",
        "items": [
            {"title": "Scan", "status": "done", "check": "true", "note": "should-rollback"},
            {"title": "Write"},  # noop on existing item -> error
        ],
    })
    assert bad["status"] == "error"
    assert tl.items[0]["status"] == "pending"
    assert tl.items[0]["info"] == ["prior-note"]
    assert "check" not in tl.items[0]

    # Corrected retry emits checks_due exactly once
    retry = tl.apply({
        "action": "update",
        "items": [
            {"title": "Scan", "status": "done", "check": "true"},
            {"title": "Write", "status": "pending"},
        ],
    })
    assert retry["status"] == "ok"
    assert len(retry.get("checks_due") or []) == 1
    assert retry["checks_due"][0]["title"] == "Scan"

    # Subsequent unchanged update emits no duplicate checks_due
    again = tl.apply({
        "action": "update",
        "items": [
            {"title": "Scan", "status": "done"},
            {"title": "Write", "status": "pending"},
        ],
    })
    assert again["status"] == "ok"
    assert not again.get("checks_due")


# --------------------------------------------------------------------------- #
# B7 & B8 — job.start hint reflects notify=false & _tail respects max_bytes
# --------------------------------------------------------------------------- #

def test_b7_job_start_hint_reflects_notify_flag(tmp_path):
    cfg = {"tools": {"job": {"jobs_root": str(tmp_path / "jobs"),
                             "default_cwd": str(tmp_path)}}}
    ctx = ToolContext(request_id="req-b7", config=cfg, budget=_budget(), owner="admin")
    tool = JobStart()

    r_muted = asyncio.run(tool.execute(
        {"command": "echo hi", "name": "quiet", "notify": False, "source_env": False},
        ctx,
    ))
    assert r_muted.status == "ok"
    assert r_muted.result["notify"] is False
    assert "disabled" in r_muted.result["hint"]

    r_on = asyncio.run(tool.execute(
        {"command": "echo hi", "name": "loud", "notify": True, "source_env": False},
        ctx,
    ))
    assert r_on.status == "ok"
    assert r_on.result["notify"] is True
    assert "notify automatically" in r_on.result["hint"]


def test_b8_tail_respects_byte_budget_on_newline_free_log(tmp_path):
    log_file = tmp_path / "stdout.log"
    # 200 KiB with no newlines at all
    log_file.write_bytes(b"A" * 200_000 + b"TAIL_END")
    out = _tail(log_file, 10, max_bytes=4096)
    assert out.endswith("TAIL_END")
    assert len(out) <= 4096


# --------------------------------------------------------------------------- #
# B9 — scale-accurate output-format examples (singular + plural, no rounding)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("prompt,expected_ok,expected_not", [
    ("How many hundreds are in 42,100?", "for 4,200 -> OK: 42 (count of hundreds)", "NOT: 4200"),
    ("How many hundred meters?", "for 4,200 -> OK: 42 (count of hundreds)", "NOT: 4200"),
    ("How many thousands are in 42,100?", "for 42,000 -> OK: 42 (count of thousands)", "NOT: 42000"),
    ("How many thousand hours?", "for 42,000 -> OK: 42 (count of thousands)", "NOT: 42000"),
    ("How many millions are in 42,100?", "for 42,000,000 -> OK: 42 (count of millions)", "NOT: 42000000"),
    ("How many million dollars?", "for 42,000,000 -> OK: 42 (count of millions)", "NOT: 42000000"),
    ("How many billions are in 42,100?", "for 42,000,000,000 -> OK: 42 (count of billions)", "NOT: 42000000000"),
    ("How many billion?", "for 42,000,000,000 -> OK: 42 (count of billions)", "NOT: 42000000000"),
])
def test_b9_scale_specific_output_spec_examples(prompt, expected_ok, expected_not):
    req = format_output_spec_requirement(prompt)
    assert req is not None
    assert expected_ok in req
    assert expected_not in req
    assert "42,100" not in req
    assert len(req) <= MAX_REQ
