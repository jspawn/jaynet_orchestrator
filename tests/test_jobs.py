"""Detached background jobs: job.wait blocking & poll-safe declarations,
job.start notify hints, /api/jobs/finished feed, and composer preservation."""
import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from runtime.budget import Budget
from runtime.tool_base import ToolContext
from tests.conftest import run as _run
from tools.job.runner import JobCancel, JobList, JobLogs, JobStart, JobStatus, JobWait, _tail

# ---- job.wait & poll-safe declarations ------------------------------------

def _job_ctx(tmp_path):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()
    return ToolContext(
        request_id="t",
        config={"tools": {"job": {"jobs_root": str(jobs),
                                   "default_cwd": str(cwd)}}},
        budget=None, work_root=str(ws))


def test_job_wait_blocks_until_finish(tmp_path):
    ctx = _job_ctx(tmp_path)
    r = _run(JobStart().execute(
        {"name": "s", "command": "bash -lc 'sleep 0.2; echo done'"}, ctx))
    jid = r.result["job_id"]
    w = _run(JobWait().execute({"job_id": jid, "timeout_s": 10}, ctx))
    assert w.result["state"] == "succeeded"
    assert w.result["exit_code"] == 0
    assert "done" in w.result["stdout"]


def test_job_wait_returns_running_note_on_timeout(tmp_path):
    ctx = _job_ctx(tmp_path)
    r = _run(JobStart().execute(
        {"name": "s", "command": "bash -lc 'sleep 3'"}, ctx))
    jid = r.result["job_id"]
    try:
        w = _run(JobWait().execute({"job_id": jid, "timeout_s": 1}, ctx))
        assert w.result["state"] == "running"
        assert "again" in w.result.get("note", "")
    finally:
        _run(JobCancel().execute({"job_id": jid}, ctx))


def test_status_and_wait_tools_are_poll_safe():
    assert JobStatus.poll_safe and JobLogs.poll_safe
    assert JobList.poll_safe and JobWait.poll_safe


# ---- /api/jobs/finished feed & notify flag --------------------------------

def _mkjob(root, jid, name, exit_code=None, owner=None, *,
           notify=..., mtime=None, stdout=None):
    d = root / jid
    d.mkdir()
    meta = {"job_id": jid, "name": name, "pid": 999999,
            "started_at_epoch": time.time() - 60, "owner": owner}
    if notify is not ...:
        meta["notify"] = notify
    (d / "meta.json").write_text(json.dumps(meta))
    if stdout is not None:
        (d / "stdout.log").write_text(stdout)
    if exit_code is not None:
        ec = d / "exit_code"
        ec.write_text(str(exit_code))
        if mtime is not None:
            os.utime(ec, (mtime, mtime))
    return d


@pytest.mark.asyncio
async def test_jobs_finished_feed(web_app, web_client, tmp_path, monkeypatch):
    monkeypatch.setattr("runtime.paths.JOBS_DIR", tmp_path)
    _mkjob(tmp_path, "job-ok", "test-suite", exit_code=0, owner="admin", notify=True)
    _mkjob(tmp_path, "job-bad", "train", exit_code=1, owner="admin")
    _mkjob(tmp_path, "job-muted", "quiet", exit_code=0, owner="admin", notify=False)
    _mkjob(tmp_path, "job-legacy", "unknown-owner", exit_code=0)
    _mkjob(tmp_path, "job-ended", "crashed", owner="admin")
    _mkjob(tmp_path, "job-other", "not-yours", exit_code=0,
           owner="someone-else")

    app = web_app()
    async with web_client(app) as c:
        r = await c.get("/api/jobs/finished")
        assert r.status_code == 200, r.text
        jobs = {j["job_id"]: j for j in r.json()["jobs"]}

    assert jobs["job-ok"]["state"] == "succeeded"
    assert jobs["job-ok"]["exit_code"] == 0
    assert jobs["job-ok"]["finished_at"] is not None
    assert jobs["job-bad"]["state"] == "failed"
    assert "job-muted" not in jobs
    assert "job-ended" not in jobs
    assert "job-other" not in jobs
    assert "job-legacy" not in jobs


@pytest.mark.asyncio
async def test_jobs_finished_limits_before_tail_reads_and_orders_newest_first(
    web_app, web_client, tmp_path, monkeypatch,
):
    import tools.job.runner as runner

    monkeypatch.setattr("runtime.paths.JOBS_DIR", tmp_path)
    base = time.time() - 1000
    for i in range(24):
        _mkjob(
            tmp_path, f"job-{i:02d}", f"task-{i:02d}",
            exit_code=0, owner="admin", notify=True,
            mtime=base + i * 10,
            stdout=f"line-{i}\n" if i % 2 else None,
        )
    for i in range(4):
        _mkjob(
            tmp_path, f"muted-{i}", f"muted-{i}",
            exit_code=0, owner="admin", notify=False,
            mtime=base + 500 + i * 10,
            stdout="should not be read\n",
        )

    tailed: list[str] = []
    real_tail = runner.job_log_tail

    def _spy_tail(jdir, **kw):
        tailed.append(jdir.name)
        return real_tail(jdir, **kw)

    monkeypatch.setattr(runner, "job_log_tail", _spy_tail)

    app = web_app()
    async with web_client(app) as c:
        r = await c.get("/api/jobs/finished")
        assert r.status_code == 200, r.text
        rows = r.json()["jobs"]

    assert len(rows) == 20
    assert len(tailed) == 20
    expected_ids = [f"job-{i:02d}" for i in range(23, 3, -1)]
    assert [j["job_id"] for j in rows] == expected_ids
    assert rows[0]["log_tail"] == "line-23"
    assert rows[1]["log_tail"] == ""


def test_job_start_hint_reflects_notify_flag_and_tail_byte_budget(tmp_path):
    cfg = {"tools": {"job": {"jobs_root": str(tmp_path / "jobs"),
                             "default_cwd": str(tmp_path)}}}
    ctx = ToolContext(request_id="req-b7", config=cfg,
                      budget=Budget(10, 60.0, 1.0, 100_000), owner="admin")
    tool = JobStart()
    r_muted = asyncio.run(tool.execute(
        {"command": "echo hi", "name": "quiet", "notify": False, "source_env": False}, ctx))
    assert r_muted.status == "ok" and r_muted.result["notify"] is False
    assert "disabled" in r_muted.result["hint"]
    r_on = asyncio.run(tool.execute(
        {"command": "echo hi", "name": "loud", "notify": True, "source_env": False}, ctx))
    assert r_on.status == "ok" and r_on.result["notify"] is True
    assert "notify automatically" in r_on.result["hint"]

    log_file = tmp_path / "stdout.log"
    log_file.write_bytes(b"A" * 200_000 + b"TAIL_END")
    out = _tail(log_file, 10, max_bytes=4096)
    assert out.endswith("TAIL_END") and len(out) <= 4096


def test_inspect_and_continue_preserves_composer_state():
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
    if (inLineComment) { if (ch === "\n") inLineComment = false; continue; }
    if (inStr) {
      if (esc) { esc = false; continue; }
      if (ch === "\\") { esc = true; continue; }
      if (ch === inStr) inStr = null;
      continue;
    }
    if (ch === "/" && src[i + 1] === "/") { inLineComment = true; i++; continue; }
    if (ch === '"' || ch === "'" || ch === "`") { inStr = ch; continue; }
    if (ch === "{") { depth++; started = true; }
    else if (ch === "}") { depth--; if (started && depth === 0) return src.slice(start, i + 1); }
  }
  throw new Error("unclosed " + name);
}
const store = { "jaynet.jobSeen": JSON.stringify({ _primed: true }) };
const inputEl = { innerHTML: "unsent draft line", textContent: "unsent draft line" };
const chipsEl = { innerHTML: '<div class="chip">report.pdf</div>' };
const capturedBtns = [], fetchCalls = [];
let composerCleared = false;
const ctx = {
  JOB_SEEN_KEY: "jaynet.jobSeen", sending: false, chatEpoch: 0,
  currentRun: null, cur: null, pending: null, stickBottom: false,
  chat: { turns: [] }, activeProject: null, modelScope: "local",
  temporaryChat: false, _activePersona: null, _pinnedSkill: "research",
  pendingAttachments: [{ id: "att-1", name: "report.pdf", kind: "file", size: 123 }],
  sendQueue: [], _histIdx: 1, _histPush: () => {},
  composerClear: () => { composerCleared = true; inputEl.innerHTML = ""; },
  setStatus: () => {}, sep: () => {}, turnLabel: () => "",
  startResponse: () => ({ root: { querySelector: () => null, remove: () => {} } }),
  openStream: () => {}, renderChips: () => {}, renderQueue: () => {},
  budgetOverrides: () => null, compactionOverride: () => null,
  parallelOverride: () => null, samplingOverride: () => null,
  subBudgetOverride: () => null, archThreshold: () => null, archMode: () => null,
  ensureCid: () => "cid-1", stick: () => {},
  lsGet: (k, d) => (k in store ? JSON.parse(store[k]) : d),
  lsSet: (k, v) => { store[k] = JSON.stringify(v); },
  $: (sel) => (sel === "#input" ? inputEl : sel === "#chips" ? chipsEl : null),
  addMsg: () => ({ appendChild: (b) => capturedBtns.push(b) }),
  document: { createElement: () => ({ style: {}, _listeners: {},
    addEventListener(ev, fn) { this._listeners[ev] = fn; } }) },
  fetch: async (url, opts) => {
    fetchCalls.push({ url, opts });
    if (url === "/api/jobs/finished") {
      return { ok: true, json: async () => ({ jobs: [{ job_id: "j-42", name: "build",
        state: "succeeded", exit_code: 0, log_tail: "ok" }] }) };
    }
    return { ok: true, json: async () => ({ run_id: "run-99" }) };
  },
};
vm.runInNewContext(extractFn("postTurn") + "\n" + extractFn("sendNow") + "\n" + extractFn("pollJobs"), ctx);
(async () => {
  await ctx.pollJobs();
  await capturedBtns[0]._listeners.click();
  await new Promise(r => setImmediate(r));
  const body = JSON.parse(fetchCalls.find(c => c.url === "/api/chat").opts.body);
  console.log(JSON.stringify({
    scope: body.model_scope, mode: body.mode,
    message: body.message, attachments: body.attachments, draft: inputEl.innerHTML,
    chips: chipsEl.innerHTML, pendingAttachments: ctx.pendingAttachments,
    pinnedSkill: ctx._pinnedSkill, composerCleared,
  }));
})().catch(e => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run([node, "-e", harness, str(app_js)],
                          capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert 'Background job "build" (j-42) succeeded (exit 0).' in data["message"]
    assert data["scope"] == "local" and data["mode"] == "orch"
    assert not data["message"].startswith("/skill ") and data["attachments"] == []
    assert data["draft"] == "unsent draft line" and "report.pdf" in data["chips"]
    assert len(data["pendingAttachments"]) == 1 and data["pinnedSkill"] == "research"
    assert data["composerCleared"] is False
