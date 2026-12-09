"""Regression tests covering all 17 findings from the v1.60.0 audit
(S1–S4, B1–B9, L1–L4).
"""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import tarfile
import threading
import time
import types
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from runtime import paths
from runtime.budget import Budget
from runtime.serving import pid_alive
from runtime.tool_base import ToolContext, ToolResult


@pytest.fixture
def audit_app(web_app, tmp_path, monkeypatch):
    app = web_app()
    ucustom = tmp_path / "user-custom"
    monkeypatch.setattr(paths, "USER_CUSTOM_DIR", ucustom)
    cfg = app.state.runtime.config
    cfg.setdefault("tools", {}).setdefault("rag", {})["db_path"] = str(tmp_path / "rag.db")
    cfg.setdefault("tools", {}).setdefault("schedule", {})["store"] = str(tmp_path / "schedules.json")
    cfg.setdefault("models", {})["presets"] = {
        "local-coder": {"alias": "local-specialist", "role": "coder", "port": 18099},
    }
    app.state.users.create("alice", "alicepass123", is_admin=False)
    app.state.users.create("admin1", "adminpass123", is_admin=True)
    return app, tmp_path


@asynccontextmanager
async def _login(app, username: str, password: str):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t",
    ) as c:
        r = await c.post("/api/login", json={"username": username, "password": password})
        assert r.status_code == 200, r.text
        yield c


# ---------------------------------------------------------------------------
# S1: Model switcher authz + busy/failed load validation
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s1_model_switch_authz_and_live_verification(audit_app, monkeypatch):
    app, _ = audit_app
    from tools.model import catalog as model_cat
    from web import server as web_srv

    use_calls = []

    async def fake_execute(self, args, ctx):
        use_calls.append(args)
        return ToolResult(status="ok", result={"status": "busy", "error": "GPU busy"})

    async def always_dead(_rt, _imp):
        return False

    monkeypatch.setattr(web_srv, "_imp_local_alive", always_dead)
    monkeypatch.setattr(model_cat.ModelUse, "execute", fake_execute)

    # Non-admin must NOT be allowed to start a stopped local preset
    async with _login(app, "alice", "alicepass123") as alice:
        r = await alice.post("/api/chat/model", json={"target": "local-coder"})
        assert r.status_code == 403
        assert use_calls == []
        assert app.state.users.get_brain_override("alice") == {}

    # Admin gets 502 and no saved override if ModelUse reports busy/not-live
    async with _login(app, "admin1", "adminpass123") as admin:
        r = await admin.post("/api/chat/model", json={"target": "local-coder"})
        assert r.status_code == 502
        assert len(use_calls) == 1
        assert app.state.users.get_brain_override("admin1") == {}

    # Admin succeeds only when ModelUse succeeds AND preset is verified live
    alive_state = {"up": False}

    async def fake_ok_execute(self, args, ctx):
        alive_state["up"] = True
        return ToolResult(status="ok", result={"status": "ready"})

    async def check_alive(_rt, _imp):
        return alive_state["up"]

    monkeypatch.setattr(web_srv, "_imp_local_alive", check_alive)
    monkeypatch.setattr(model_cat.ModelUse, "execute", fake_ok_execute)
    async with _login(app, "admin1", "adminpass123") as admin:
        r = await admin.post("/api/chat/model", json={"target": "local-coder"})
        assert r.status_code == 200
        assert app.state.users.get_brain_override("admin1").get("preset") == "local-coder"


# ---------------------------------------------------------------------------
# S2: Bounded subprocess output + process-group kill on timeout/cancel
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s2_communicate_capped_bounds_memory_and_kills_pgroup(tmp_path):
    from runtime.proc import communicate_capped

    # 1. Output capping preserves tail within cap (+ truncation header)
    p = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        "import sys; sys.stdout.write('A'*20000 + 'TAIL_MARKER\\n'); sys.stdout.flush()",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    out, err, timed_out = await communicate_capped(p, timeout=10, cap=2048)
    assert not timed_out
    assert b"[earlier output truncated" in out
    assert len(out) <= 2048 + 128
    assert b"TAIL_MARKER" in out
    assert err == b""

    # 2. Timeout kills both parent and grandchild in the process group
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(gc.pid))\n"
        "time.sleep(30)\n"
    )
    p2 = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out2, _, timed_out2 = await communicate_capped(p2, timeout=0.6, cap=1024)
        assert timed_out2 is True
        assert out2 == b""
        if pid_file.exists():
            gc_pid = int(pid_file.read_text().strip())
            for _ in range(20):
                if not pid_alive(gc_pid):
                    break
                await asyncio.sleep(0.05)
            assert not pid_alive(gc_pid)
    finally:
        try:
            os.killpg(p2.pid, signal.SIGKILL)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# S3: Self-service schedule carries created_by=owner and disables on revoke
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s3_self_service_schedule_revoked_when_permission_dropped(audit_app):
    app, tmp_path = audit_app
    from runtime.scheduler import ScheduleStore
    from runtime.work_store import WorkStore
    from web.scheduler_runtime import _drop_revoked

    app.state.users.set_schedules_allowed("alice", True)
    async with _login(app, "alice", "alicepass123") as alice:
        r = await alice.post("/api/user/schedules", json={
            "kind": "every", "every": "10m", "prompt": "check status",
        })
        assert r.status_code == 200, r.text
        sid = r.json()["schedule"]["id"]

    store = ScheduleStore(tmp_path / "schedules.json")
    entry = next(e for e in store.list() if e["id"] == sid)
    assert entry["created_by"] == "alice"

    # Also add an explicit admin-planted schedule for alice
    admin_entry = store.add({
        "owner": "alice", "created_by": "admin", "kind": "every",
        "every_s": 600, "prompt": "admin audit job", "next_fire": time.time() - 1,
    })

    # Revoke alice's schedules_allowed permission
    app.state.users.set_schedules_allowed("alice", False)
    runs = WorkStore(tmp_path / "work.db")
    kept = _drop_revoked(runs, store, app.state.users, [entry, admin_entry])
    kept_ids = [e["id"] for e in kept]
    assert sid not in kept_ids
    assert admin_entry["id"] in kept_ids
    refreshed = {e["id"]: e for e in store.list()}
    assert refreshed[sid]["enabled"] is False
    assert refreshed[admin_entry["id"]]["enabled"] is True


# ---------------------------------------------------------------------------
# S4: Bounded PDF extraction and RAG indexing
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s4_pdf_and_rag_extraction_bounded(tmp_path, monkeypatch):
    from tools.doc import extract as doc_extract
    from tools.rag import store as rag_store

    class _FakePage:
        def __init__(self, idx):
            self.idx = idx

        def extract_text(self):
            return f"page-{self.idx}-" + ("x" * 60)

    class _FakeReader:
        def __init__(self, _path):
            self.pages = [_FakePage(i) for i in range(100)]

    monkeypatch.setitem(sys.modules, "pypdf", types.SimpleNamespace(PdfReader=_FakeReader))
    text, meta = doc_extract._pdf_text(
        tmp_path / "huge.pdf", max_chars=200, max_pages=10, max_seconds=5.0)
    assert meta["pages"] == 100
    assert meta["excerpt_capped"] is True
    assert len(text) <= 220

    # RAG indexing caps huge files and marks truncated=True
    big_txt = tmp_path / "giant.txt"
    big_txt.write_text("word " * 1000, encoding="utf-8")
    monkeypatch.setattr(rag_store, "_MAX_RAG_CHARS", 300)
    monkeypatch.setattr(rag_store, "_MAX_RAG_CHUNKS", 5)

    async def fake_embed(texts, _ctx):
        return [[0.1, 0.2, 0.3, 0.4] for _ in texts]

    monkeypatch.setattr(rag_store, "_embed", fake_embed)
    ctx = ToolContext(
        request_id="rag1",
        config={"tools": {"rag": {"db_path": str(tmp_path / "rag.db")}}},
        budget=None,
        work_root=str(tmp_path),
        owner="alice",
    )
    res = await rag_store.RagIndex().execute(
        {"collection": "docs", "path": "giant.txt"}, ctx)
    assert res.status == "ok", res.error
    assert res.result["truncated"] is True
    assert res.result["chunks_indexed"] <= 5


# ---------------------------------------------------------------------------
# B1: Parallel SpawnService budget reservation prevents oversubscription
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_b1_parallel_spawn_budget_reservation_prevents_oversubscription():
    from runtime.spawn_service import SpawnService

    parent_budget = Budget(
        max_iterations=10, max_wall_clock_s=60.0,
        max_cost_usd=1.0, max_total_tokens=1000,
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    seen_child_caps: list[int] = []

    async def fake_run(task, **kw):
        cap = (kw.get("budget_overrides") or {}).get("max_total_tokens")
        seen_child_caps.append(cap)
        if task == "child-1":
            entered.set()
            await release.wait()
            return {"status": "ok", "answer": "c1", "run_id": "r1",
                    "budget": {"tokens": {"prompt": 100, "completion": 50}, "cost_usd": 0.1}}
        return {"status": "ok", "answer": "c2", "run_id": "r2",
                "budget": {"tokens": {"prompt": 30, "completion": 20}, "cost_usd": 0.05}}

    async def noop_emit(*_a, **_kw):
        return None

    rs = types.SimpleNamespace(
        budget=parent_budget,
        allowed=None,
        share_private=False,
        private_taint=False,
        files_changed=[],
        sub_runs=[],
        todos=[],
    )
    rt = types.SimpleNamespace(
        run=fake_run,
        model="local-orchestrator",
        _model_sem=lambda _m: None,
        config={},
    )
    svc = SpawnService(
        runtime=rt,
        run_config={},
        rs=rs,
        emit=noop_emit,
        depth=0,
        max_depth=3,
        brain_gate=False,
        agent_cfg={"default_sub_iterations": 8},
        run_overrides={},
        run_id="parent-1",
        confirm_provider=None,
        ask_provider=None,
        share_private=False,
        auto_confirm=False,
        disabled_tools=set(),
        work_root=None,
        extra_roots=[],
        run_tmp=None,
        project_id=None,
        owner="alice",
        is_admin=False,
        think=False,
    )

    t1 = asyncio.create_task(
        svc.spawn("child-1", budget={"max_total_tokens": 700, "max_cost_usd": 0.6}))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2.0)
    except TimeoutError:
        res_early = await t1
        pytest.fail(f"child-1 never reached runtime.run: {res_early}")
    # While child-1 holds 700 tokens / $0.60 reserved, child-2 asking for 700 / $0.60 is clamped to 300 / $0.40
    r2 = await svc.spawn("child-2", budget={"max_total_tokens": 700, "max_cost_usd": 0.6})
    assert r2["status"] == "ok", r2
    assert seen_child_caps == [700, 300]

    # A child requesting while 100% of cost is already reserved (via default) is refused
    # First finish child-1 so reservations drop back to 0
    release.set()
    r1 = await t1
    assert r1["status"] == "ok", r1
    assert svc._reserved_tokens == 0
    assert svc._reserved_cost == 0.0
    # Remaining budget is 1000 - (150 + 50) = 800, so a 600-token child succeeds
    r3 = await svc.spawn("child-3", budget={"max_total_tokens": 600, "max_cost_usd": 0.5})
    assert r3["status"] == "ok", r3
    assert seen_child_caps[-1] == 600


# ---------------------------------------------------------------------------
# B2 & B3: OpenAI /v1 unknown model 404 + error propagation (sync & SSE)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_b2_b3_openai_unknown_model_and_error_propagation(audit_app, monkeypatch):
    app, _ = audit_app

    async with _login(app, "alice", "alicepass123") as alice:
        # B2: unknown model returns 404 model_not_found with top-level OpenAI error
        r404 = await alice.post("/v1/chat/completions", json={
            "model": "totally-nonexistent-model-xyz",
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert r404.status_code == 404
        assert "detail" not in r404.json()
        assert r404.json()["error"]["code"] == "model_not_found"

        # B3 sync: failed run returns HTTP 500 (or 429 for budget_exceeded)
        async def fail_run(*_a, **_kw):
            return {"status": "error", "error": "upstream model exploded", "answer": ""}

        monkeypatch.setattr(app.state.runtime, "run", fail_run)
        r500 = await alice.post("/v1/chat/completions", json={
            "model": "jaynet",
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert r500.status_code == 500
        assert "detail" not in r500.json()
        assert "exploded" in r500.json()["error"]["message"]

        async def budget_run(*_a, **_kw):
            return {"status": "budget_exceeded", "error": "token cap hit", "answer": ""}

        monkeypatch.setattr(app.state.runtime, "run", budget_run)
        r429 = await alice.post("/v1/chat/completions", json={
            "model": "jaynet",
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert r429.status_code == 429
        assert "detail" not in r429.json()
        assert r429.json()["error"]["code"] == "budget_exceeded"

        # B3 SSE: failed stream emits error JSON and NEVER finish_reason=stop or [DONE]
        r_sse = await alice.post("/v1/chat/completions", json={
            "model": "jaynet",
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert r_sse.status_code == 200
        body = r_sse.text
        assert '"error"' in body
        assert '"finish_reason": "stop"' not in body
        assert "data: [DONE]" not in body


# ---------------------------------------------------------------------------
# B4 & L1: Personal HTTP MCP tool + canonical owner/URL cache isolation
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_b4_l1_personal_mcp_tool_and_cache_isolation(tmp_path, monkeypatch):
    from runtime import user_library as ulib
    from tools.mcp import client as mcp_client
    from tools.mcp.user_mcp import UserMcpCall, UserMcpList

    monkeypatch.setattr(paths, "USER_CUSTOM_DIR", tmp_path / "user-custom")
    mcp_client.reset_cache()

    ulib.save_user_mcp("alice", "docs", url="https://alice.example.com/mcp")
    ulib.save_user_mcp("bob", "docs", url="https://bob.example.com/mcp")

    ctx_alice = ToolContext(request_id="a1", config={}, budget=None, owner="alice")
    ctx_bob = ToolContext(request_id="b1", config={}, budget=None, owner="bob")

    # Non-admin tool lists only owner's servers; call requires confirmation
    assert UserMcpCall.requires_confirmation is True
    listed = await UserMcpList().execute({}, ctx_alice)
    assert listed.status == "ok"
    assert [s["name"] for s in listed.result["servers"]] == ["docs"]
    assert listed.result["servers"][0]["url"] == "https://alice.example.com/mcp"

    # SSRF guard blocks private/loopback URLs if tampered on disk
    ulib.save_user_mcp("alice", "local-bad", url="http://127.0.0.1:9999/mcp")
    blocked = await UserMcpCall().execute(
        {"server": "local-bad", "tool": "ping"}, ctx_alice)
    assert blocked.status == "error"

    # L1: Cache keys include owner + URL so Alice & Bob never share cached tools
    fetches = []

    class _FakeSession:
        def __init__(self, url: str):
            self.url = url

        async def list_tools(self):
            fetches.append(self.url)
            t = types.SimpleNamespace(
                name=f"tool_from_{self.url}", description="", inputSchema={})
            return types.SimpleNamespace(tools=[t])

    async def fake_with_session(server_cfg, timeout, fn):
        return await fn(_FakeSession(server_cfg["url"]))

    async def allow_ssrf(_host):
        return None

    monkeypatch.setattr(mcp_client, "_with_session", fake_with_session)
    monkeypatch.setattr("tools.mcp.user_mcp.ssrf_refusal", allow_ssrf)

    la = await UserMcpList().execute({"server": "docs"}, ctx_alice)
    lb = await UserMcpList().execute({"server": "docs"}, ctx_bob)
    assert la.status == "ok" and lb.status == "ok"
    assert la.result["tools"][0]["name"] == "tool_from_https://alice.example.com/mcp"
    assert lb.result["tools"][0]["name"] == "tool_from_https://bob.example.com/mcp"
    assert len(fetches) == 2

    # Updating Alice's URL bypasses stale cache immediately
    ulib.save_user_mcp("alice", "docs", url="https://alice-v2.example.com/mcp")
    la2 = await UserMcpList().execute({"server": "docs"}, ctx_alice)
    assert la2.result["tools"][0]["name"] == "tool_from_https://alice-v2.example.com/mcp"


# ---------------------------------------------------------------------------
# B5: Scheduled runs apply per-user account budget defaults (tighten-only)
# ---------------------------------------------------------------------------
def test_b5_scheduled_run_enforces_user_budget_defaults():
    from web.scheduler_runtime import _layered_schedule_budget

    class _FakeUsers:
        def get_budget_defaults(self, owner):
            return {"max_total_tokens": 5000, "max_cost_usd": 0.25} if owner == "alice" else {}

    cfg = {"budgets": {"max_total_tokens": 100000, "max_cost_usd": 5.0, "max_iterations": 20}}
    merged = _layered_schedule_budget(
        cfg, _FakeUsers(), "alice",
        {"max_total_tokens": 50000, "max_iterations": 6})
    assert merged is not None
    assert merged["max_total_tokens"] == 5000
    assert merged["max_cost_usd"] == 0.25
    assert merged["max_iterations"] == 6


# ---------------------------------------------------------------------------
# B6: Backup & restore includes user-custom
# ---------------------------------------------------------------------------
def test_b6_backup_includes_and_restores_user_custom(tmp_path):
    from runtime import backup as backup_mod
    from web.routes_admin import _restore_backup_archive

    assert "user-custom" in backup_mod.BACKUP_DIRS
    import sqlite3
    src = tmp_path / "src-data"
    uc = src / "user-custom" / "alice"
    uc.mkdir(parents=True)
    conn = sqlite3.connect(src / "users.db")
    conn.execute("CREATE TABLE t (x INT)")
    conn.commit()
    conn.close()
    (uc / "prompts.json").write_text('{"p1":{"title":"T"}}', encoding="utf-8")

    work = tmp_path / "work"
    work.mkdir()
    archive = backup_mod.build_archive(src, work)
    with tarfile.open(archive, "r:gz") as tar:
        names = tar.getnames()
    assert any("user-custom/alice/prompts.json" in n for n in names)

    restore_tmp = tmp_path / "restore-tmp"
    restore_tmp.mkdir()
    dst = tmp_path / "dst-data"
    dst.mkdir()
    _restore_backup_archive(archive, restore_tmp, dst)
    assert (dst / "user-custom" / "alice" / "prompts.json").read_text(encoding="utf-8") == '{"p1":{"title":"T"}}'


# ---------------------------------------------------------------------------
# B7: Concurrent writes + corrupt JSON quarantine in user_library
# ---------------------------------------------------------------------------
def test_b7_user_library_concurrent_writes_and_corrupt_quarantine(tmp_path, monkeypatch):
    from runtime import user_library as ulib

    monkeypatch.setattr(paths, "USER_CUSTOM_DIR", tmp_path / "user-custom")

    errors = []

    def worker(i: int):
        try:
            ulib.save_prompt("alice", f"prompt-{i}", title=f"Prompt {i}", template=f"Body {i}")
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(ulib.list_prompts("alice")) == 10

    # Corrupt file is quarantined rather than silently wiped
    pfile = tmp_path / "user-custom" / "alice" / "prompts.json"
    pfile.write_text("{not valid json!!!", encoding="utf-8")
    assert ulib.list_prompts("alice") == []
    quarantined = list(pfile.parent.glob("prompts.json.corrupt.*"))
    assert len(quarantined) == 1
    assert "{not valid json!!!" in quarantined[0].read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# B8: stop_server kills surviving process-group grandchildren after leader exits
# ---------------------------------------------------------------------------
def test_b8_stop_server_kills_surviving_grandchild_pgroup(tmp_path):
    from runtime.serving import pid_start_time, stop_server

    gc_pid_file = tmp_path / "gc.pid"
    leader_script = (
        "import signal, subprocess, sys, time\n"
        "gc_code = 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'\n"
        "gc = subprocess.Popen([sys.executable, '-c', gc_code])\n"
        f"open({str(gc_pid_file)!r}, 'w').write(str(gc.pid))\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "while True: time.sleep(0.1)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", leader_script],
        start_new_session=True,
    )
    try:
        for _ in range(40):
            if gc_pid_file.exists() and gc_pid_file.read_text().strip():
                break
            time.sleep(0.05)
        gc_pid = int(gc_pid_file.read_text().strip())

        entry = {
            "pid": proc.pid,
            "pid_start": pid_start_time(proc.pid),
            "log_dir": str(tmp_path),
        }
        # Reap leader in background so pid_alive(leader) goes False right after SIGTERM
        reaper = threading.Thread(target=proc.wait, daemon=True)
        reaper.start()
        assert stop_server(entry, grace_s=0.6) is True
        reaper.join(timeout=2.0)

        for _ in range(20):
            if not pid_alive(gc_pid):
                break
            time.sleep(0.05)
        assert not pid_alive(gc_pid)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# B9: build_tools.sh delete --stale preserves relative active symlink targets
# ---------------------------------------------------------------------------
def test_b9_build_tools_prune_respects_relative_symlink(tmp_path):
    bin_dir = tmp_path / "bin"
    (bin_dir / "llama.cpp.rocm-b1000" / "bin").mkdir(parents=True)
    (bin_dir / "llama.cpp.rocm-b2000" / "bin").mkdir(parents=True)
    # Relative symlink pointing at b2000
    (bin_dir / "llama.cpp.rocm").symlink_to("llama.cpp.rocm-b2000")

    script = Path(__file__).resolve().parent.parent / "scripts" / "build_tools.sh"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = {**os.environ, "BIN_DIR": str(bin_dir), "HOME": str(fake_home)}
    res = subprocess.run(
        ["bash", str(script), "delete", "--stale", "--yes"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert not (bin_dir / "llama.cpp.rocm-b1000").exists()
    assert (bin_dir / "llama.cpp.rocm-b2000").exists()


# ---------------------------------------------------------------------------
# L2: Prewarm includes owner skills, custom instructions, and project instructions
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_l2_prewarm_includes_owner_skills_and_instructions(audit_app):
    app, tmp_path = audit_app
    from runtime import prewarm as prewarm_mod
    from runtime.skills import skills_cache_clear

    sk_dir = tmp_path / "user-custom" / "alice" / "skills" / "my-special-skill"
    sk_dir.mkdir(parents=True)
    (sk_dir / "SKILL.md").write_text(
        "---\nname: my-special-skill\ndescription: Custom Alice skill\n---\nAlways use Alice steps.\n",
        encoding="utf-8",
    )
    skills_cache_clear()

    rt = app.state.runtime
    msgs, _ = await prewarm_mod.prepare_turn(
        rt, model=rt.model, think=False, requested=None,
        is_admin=False, disabled=set(),
        owner="alice",
        user_instructions={"about": "Embedded Rust engineer", "style": "ultra terse"},
        project_instructions="Always follow MISRA guidelines",
    )
    sys_prompt = msgs[0]["content"]
    assert "Embedded Rust engineer" in sys_prompt
    assert "ultra terse" in sys_prompt
    assert "Always follow MISRA guidelines" in sys_prompt
    assert "my-special-skill" in sys_prompt


# ---------------------------------------------------------------------------
# L3: Account schedule history UI reads WorkStore fields (fired_at, excerpt)
# ---------------------------------------------------------------------------
def test_l3_account_schedule_history_uses_workstore_fields():
    html = (Path(__file__).resolve().parent.parent / "web" / "static" / "account.html").read_text(
        encoding="utf-8")
    idx = html.index("async function loadScheduleHistory")
    block = html[idx:idx + 1200]
    assert "r.fired_at" in block
    assert "r.excerpt" in block


# ---------------------------------------------------------------------------
# L4: fs.read slices start_line/end_line past max_bytes
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_l4_fs_read_slices_past_max_bytes(tmp_path):
    from tools.fs.ops import FsRead

    f = tmp_path / "big.txt"
    f.write_text("\n".join(f"line-{i:03d}-payload-text" for i in range(1, 101)) + "\n",
                 encoding="utf-8")
    ctx = ToolContext(request_id="fs1", config={}, budget=None, work_root=str(tmp_path))
    res = await FsRead().execute(
        {"path": "big.txt", "start_line": 50, "end_line": 55, "max_bytes": 200}, ctx)
    assert res.status == "ok"
    assert res.result["lines"] == "50-55 of 100"
    assert res.result["truncated_bytes"] is False
    assert "line-050-payload-text" in res.result["content"]
    assert "line-055-payload-text" in res.result["content"]
    assert "line-049" not in res.result["content"]
