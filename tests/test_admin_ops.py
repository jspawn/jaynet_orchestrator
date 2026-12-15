"""Admin operational endpoints: status/version, nested config updates, budget
defaults (0 = unlimited), usage aggregation, service restarts, and backup/restore."""
import asyncio
import io
import json
import sqlite3
import subprocess
import tarfile

import pytest

import runtime
from web.routes_admin import _set_nested

# ---- status / version / fallbacks -----------------------------------------

@pytest.mark.asyncio
async def test_admin_status_reports_version(web_app, web_client):
    app = web_app()
    async with web_client(app) as c:
        r = await c.get("/api/admin/status")
        assert r.status_code == 200
        assert r.json()["process"]["version"] == runtime.__version__


@pytest.mark.asyncio
async def test_admin_status_exposes_fallbacks_without_eval_tag(web_app, web_client):
    app = web_app()
    app.state.runtime._served_model_log = [{
        "ts": 123.0, "requested": "local-specialist",
        "served": "local-orchestrator", "tag": "internal-eval-tag",
    }]
    async with web_client(app) as c:
        r = await c.get("/api/admin/status")
    assert r.status_code == 200
    assert r.json()["model_fallbacks"] == [{
        "ts": 123.0, "requested": "local-specialist",
        "served": "local-orchestrator",
    }]


# ---- nested config & budget defaults --------------------------------------

def test_set_nested_replaces_null_intermediate():
    config = {"tools": None}
    _set_nested(config, "tools.mcp.servers", {"local": {"url": "http://x"}})
    assert config == {"tools": {"mcp": {"servers": {"local": {"url": "http://x"}}}}}


@pytest.mark.asyncio
async def test_budget_defaults_zero_sticks_and_persists_for_all_ceilings(
        web_app, web_client, tmp_path):
    """Explicit 0 means 'off / unlimited' for every ceiling and must stick in
    memory and on disk instead of being dropped as v <= 0."""
    app = web_app()
    async with web_client(app) as c:
        r = await c.put("/api/admin/budget-defaults",
                        json={"max_wall_clock_s": 600})
        assert r.status_code == 200 and r.json()["max_wall_clock_s"] == 600
        r = await c.put("/api/admin/budget-defaults",
                        json={"max_iterations": 0, "max_wall_clock_s": 0,
                              "max_cost_usd": 0, "max_total_tokens": 0})
        assert r.status_code == 200
        r = await c.get("/api/admin/budget-defaults")
        assert r.json() == {"max_iterations": 0, "max_wall_clock_s": 0,
                            "max_cost_usd": 0, "max_total_tokens": 0}
    store = tmp_path / "budget-defaults.json"
    assert json.loads(store.read_text())["max_wall_clock_s"] == 0


# ---- usage aggregation ----------------------------------------------------

def _seed_trace(db_path):
    conn = sqlite3.connect(db_path)
    rows = [
        (100.0, {"tool": "fs.read"}),
        (200.0, {"tool": "fs.read"}),
        (300.0, {"tool": "skill.load", "args": {"name": "j-space"}}),
        (400.0, {"tool": "code.run"}),
    ]
    for ts, payload in rows:
        conn.execute("INSERT INTO events (run_id, ts, kind, iteration,"
                     " payload_json) VALUES ('r', ?, 'tool_result', 1, ?)",
                     (ts, json.dumps(payload)))
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_usage_tools_aggregates_counts_and_last_used(
        web_app, web_client, tmp_path):
    app = web_app()
    _seed_trace(tmp_path / "trace.db")
    async with web_client(app) as c:
        r = await c.get("/api/admin/usage/tools")
    assert r.status_code == 200
    d = r.json()
    tools = {t["name"]: t for t in d["tools"]}
    assert tools["fs.read"]["uses"] == 2
    assert tools["fs.read"]["last_used"] == 200.0
    assert tools["code.run"]["uses"] == 1
    assert tools["fs.read"]["registered"] is False
    skills = {s["name"]: s for s in d["skills"]}
    assert skills["j-space"]["uses"] == 1
    assert skills["j-space"]["last_used"] == 300.0


@pytest.mark.asyncio
async def test_usage_tools_empty_without_trace_db(web_app, web_client):
    app = web_app()
    async with web_client(app) as c:
        r = await c.get("/api/admin/usage/tools")
    assert r.status_code == 200
    d = r.json()
    assert all(t["uses"] == 0 for t in d["tools"])
    assert all(s["uses"] == 0 for s in d["skills"])


# ---- service restarts -----------------------------------------------------

@pytest.mark.asyncio
async def test_restart_rejects_unknown_service(web_app, web_client):
    app = web_app()
    async with web_client(app) as c:
        r = await c.post("/api/admin/services/restart",
                         json={"service": "nginx"})
        assert r.status_code == 400
        assert "not restartable" in r.json()["detail"]


@pytest.mark.asyncio
async def test_restart_litellm_awaits_systemctl(web_app, web_client, monkeypatch):
    calls = []

    class _Proc:
        returncode = 0

        async def wait(self):
            return 0

    async def fake_exec(*args, **kw):
        calls.append(args)
        return _Proc()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    app = web_app()
    async with web_client(app) as c:
        r = await c.post("/api/admin/services/restart",
                         json={"service": "litellm-proxy"})
        assert r.status_code == 200 and r.json()["ok"] is True
    assert calls == [("systemctl", "--user", "restart", "litellm-proxy")]


@pytest.mark.asyncio
async def test_restart_litellm_failure_502s(web_app, web_client, monkeypatch):
    class _Proc:
        returncode = 4

        async def wait(self):
            return 4

    async def fake_exec(*args, **kw):
        return _Proc()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    app = web_app()
    async with web_client(app) as c:
        r = await c.post("/api/admin/services/restart",
                         json={"service": "litellm-proxy"})
        assert r.status_code == 502


@pytest.mark.asyncio
async def test_restart_self_is_detached_and_delayed(web_app, web_client, monkeypatch):
    popen = []

    class _P:
        def __init__(self, *a, **kw):
            popen.append((a, kw))
    monkeypatch.setattr(subprocess, "Popen", _P)
    app = web_app()
    async with web_client(app) as c:
        r = await c.post("/api/admin/services/restart",
                         json={"service": "jaynet-web"})
        assert r.status_code == 200
        assert "reload" in r.json()["note"]
    (args, kw), = popen
    cmd = args[0][2]
    assert cmd.startswith("sleep 1; ")
    assert "systemctl --user restart jaynet-web" in cmd
    assert "orchestrator-web" in cmd
    assert kw.get("start_new_session") is True


# ---- backup / restore -----------------------------------------------------

def _targz(names: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in names.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.mark.asyncio
async def test_backup_returns_targz_with_stores(web_app, web_client, tmp_path):
    app = web_app()
    async with web_client(app) as c:
        r = await c.get("/api/admin/backup")
    assert r.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(r.content), mode="r:gz") as tar:
        names = tar.getnames()
        assert "users.db" in names and "chats.db" in names
        assert not any(n.endswith(("-wal", "-shm")) for n in names)
        tar.extract("users.db", tmp_path)
    conn = sqlite3.connect(tmp_path / "users.db")
    try:
        rows = conn.execute("SELECT username FROM users").fetchall()
    finally:
        conn.close()
    assert ("admin",) in rows


@pytest.mark.asyncio
async def test_restore_rejects_garbage(web_app, web_client):
    app = web_app()
    async with web_client(app) as c:
        r = await c.post("/api/admin/restore",
                         files={"file": ("x.tar.gz", b"definitely not a tarball",
                                         "application/gzip")})
        assert r.status_code == 400
        r = await c.post("/api/admin/restore",
                         files={"file": ("x.tar.gz", _targz({"readme.txt": b"hi"}),
                                         "application/gzip")})
        assert r.status_code == 400


@pytest.mark.asyncio
async def test_restore_swaps_store_and_requires_restart(web_app, web_client, tmp_path):
    app = web_app()
    async with web_client(app) as c:
        r = await c.get("/api/admin/backup")
        assert r.status_code == 200
        r = await c.post("/api/admin/restore",
                         files={"file": ("backup.tar.gz", r.content,
                                         "application/gzip")})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "restart_required": True}
    assert (tmp_path / "users.db").exists()
    assert not list(tmp_path.glob("*.restore-tmp"))


def test_backup_includes_and_restores_user_custom(tmp_path):
    from runtime import backup as backup_mod
    from web.routes_admin import _restore_backup_archive

    assert "user-custom" in backup_mod.BACKUP_DIRS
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
