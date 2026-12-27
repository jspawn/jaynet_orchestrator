"""End-to-end tests for the user-facing standards wave:
- Chat pins, folders, archive, bulk actions, full-text message search
- Per-message thumbs up/down feedback
- User RAG / Knowledge collections UI API (owner isolation + upload + delete)
- Self-service user Schedules API (permission gating + owner isolation)
- Prompt templates, Personas, and SSRF-checked personal HTTP MCP servers
- 1-click Model Switcher (local + cloud confirmation gate)
- OpenAI-compatible /v1/models and /v1/chat/completions (sync + SSE streaming)
- Temporary chat & per-chat disabled_tools & persona application
"""
from __future__ import annotations

from contextlib import asynccontextmanager

import httpx
import pytest

from runtime import paths
from web.routes_run import _apply_persona, _expand_disabled_patterns


@pytest.fixture
def env_app(web_app, tmp_path, monkeypatch):
    app = web_app()
    ucustom = tmp_path / "user-custom"
    monkeypatch.setattr(paths, "USER_CUSTOM_DIR", ucustom)
    cfg = app.state.runtime.config
    cfg.setdefault("tools", {}).setdefault("rag", {})["db_path"] = str(tmp_path / "rag.db")
    cfg.setdefault("tools", {}).setdefault("schedule", {})["store"] = str(tmp_path / "schedules.json")
    cfg.setdefault("models", {})["presets"] = {
        "local-coder": {"alias": "local-specialist", "role": "coder"},
    }
    app.state.runtime.cost_table = {"claude-sonnet": {"input": 3.0, "output": 15.0}}

    users = app.state.users
    users.create("alice", "alicepass123", is_admin=False)
    users.create("bob", "bobpass1234", is_admin=False)
    return app, tmp_path


@asynccontextmanager
async def _login(app, username: str, password: str):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as c:
        r = await c.post("/api/login", json={"username": username, "password": password})
        assert r.status_code == 200, r.text
        yield c


@pytest.mark.asyncio
async def test_chat_pins_folders_archive_bulk_search_and_feedback(env_app):
    app, _ = env_app
    async with _login(app, "alice", "alicepass123") as alice, \
               _login(app, "bob", "bobpass1234") as bob:
        c1 = (await alice.post("/api/chats", json={
            "title": "Alpha design",
            "turns": [{"user_message": "How do we calibrate the gyroscope?",
                       "answer": "Use a 6-axis Allan variance sweep."}],
        })).json()
        c2 = (await alice.post("/api/chats", json={
            "title": "Beta notes",
            "turns": [{"user_message": "Shopping list", "answer": "Coffee and oats"}],
        })).json()
        await bob.post("/api/chats", json={
            "title": "Bob private",
            "turns": [{"user_message": "Allan variance secret", "answer": "Bob only"}],
        })

        # Pin c2 + assign folder; Bob cannot mutate Alice's chat
        assert (await bob.patch(f"/api/chats/{c2['id']}/meta", json={"pinned": True})).status_code == 404
        pm = await alice.patch(f"/api/chats/{c2['id']}/meta", json={"pinned": True, "folder": "work"})
        assert pm.status_code == 200 and pm.json()["pinned"] is True and pm.json()["folder"] == "work"

        listed = (await alice.get("/api/chats")).json()["chats"]
        assert listed[0]["id"] == c2["id"]  # pinned floats to top

        # Full-text search matches turn content (not just title) and stays owner-scoped
        hits = (await alice.get("/api/chats/search", params={"q": "Allan variance"})).json()["chats"]
        assert len(hits) == 1 and hits[0]["id"] == c1["id"]
        assert "Allan variance" in hits[0]["snippet"]

        # Bulk archive hides from default list, visible with include_archived=true
        bk = await alice.post("/api/chats/bulk", json={"ids": [c1["id"]], "action": "archive"})
        assert bk.status_code == 200 and bk.json()["affected"] == 1
        assert len((await alice.get("/api/chats")).json()["chats"]) == 1
        assert len((await alice.get("/api/chats", params={"include_archived": "true"})).json()["chats"]) == 2

        # Per-message thumbs up/down feedback
        rid = "a" * 32
        fb = await alice.post("/api/feedback", json={"run_id": rid, "rating": "up"})
        assert fb.status_code == 200 and fb.json()["rating"] == "up"
        assert (await alice.get("/api/feedback")).json()["ratings"][rid] == "up"
        assert rid not in (await bob.get("/api/feedback")).json()["ratings"]
        # Clear feedback
        await alice.post("/api/feedback", json={"run_id": rid, "rating": ""})
        assert rid not in (await alice.get("/api/feedback")).json()["ratings"]


@pytest.mark.asyncio
async def test_user_rag_manager_owner_scoped(env_app, monkeypatch):
    app, _ = env_app

    async def fake_embed(texts, ctx):
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    monkeypatch.setattr("tools.rag.store._embed", fake_embed)
    async with _login(app, "alice", "alicepass123") as alice, \
               _login(app, "bob", "bobpass1234") as bob:
        r = await alice.post("/api/user/rag/index", data={
            "collection": "handbook",
            "source": "guide.md",
            "text": "JayNet runs local LLMs on ROCm GPUs with zero cloud leakage.",
        })
        assert r.status_code == 200, r.text
        assert r.json()["chunks_indexed"] >= 1

        acols = (await alice.get("/api/user/rag/collections")).json()["collections"]
        bcols = (await bob.get("/api/user/rag/collections")).json()["collections"]
        assert len(acols) == 1 and acols[0]["collection"] == "handbook"
        assert bcols == []

        srcs = (await alice.get("/api/user/rag/collections/handbook")).json()["sources"]
        assert len(srcs) == 1 and srcs[0]["source"] == "guide.md"

        # Bob cannot delete Alice's collection
        d_bob = (await bob.delete("/api/user/rag/collections/handbook")).json()
        assert d_bob["deleted_chunks"] == 0
        assert len((await alice.get("/api/user/rag/collections")).json()["collections"]) == 1

        # Alice deletes her own source
        d_src = (await alice.delete("/api/user/rag/source",
                                    params={"collection": "handbook", "source": "guide.md"})).json()
        assert d_src["deleted_chunks"] >= 1
        assert (await alice.get("/api/user/rag/collections")).json()["collections"] == []


@pytest.mark.asyncio
async def test_user_schedules_gating_and_isolation(env_app):
    app, _ = env_app
    async with _login(app, "alice", "alicepass123") as alice, \
               _login(app, "bob", "bobpass1234") as bob:
        # Initially disallowed for non-admin
        r0 = await alice.get("/api/user/schedules")
        assert r0.status_code == 200 and r0.json()["allowed"] is False
        assert (await alice.post("/api/user/schedules", json={
            "kind": "every", "every": "1h", "prompt": "Check status",
        })).status_code == 403

        # Grant Alice schedules permission
        app.state.users.set_schedules_allowed("alice", True)
        me = (await alice.get("/api/me")).json()
        assert me["schedules_allowed"] is True

        cr = await alice.post("/api/user/schedules", json={
            "kind": "every", "every": "1h", "prompt": "Morning summary",
        })
        assert cr.status_code == 200, cr.text
        sid = cr.json()["schedule"]["id"]

        # Bob sees none and cannot delete/toggle Alice's schedule
        assert (await bob.get("/api/user/schedules")).json()["schedules"] == []
        assert (await bob.delete(f"/api/user/schedules/{sid}")).status_code == 404

        # Alice pauses, views history, and deletes her schedule
        assert (await alice.put(f"/api/user/schedules/{sid}", json={"enabled": False})).status_code == 200
        assert (await alice.get(f"/api/user/schedules/{sid}/history")).status_code == 200
        assert (await alice.delete(f"/api/user/schedules/{sid}")).status_code == 200


@pytest.mark.asyncio
async def test_prompts_personas_and_mcp_ssrf(env_app):
    app, _ = env_app
    async with _login(app, "alice", "alicepass123") as alice, \
               _login(app, "bob", "bobpass1234") as bob:
        # Prompt template with variables
        rp = await alice.put("/api/user/prompts/review", json={
            "description": "Code review",
            "template": "Review {{lang}} snippet:\n{{code}}",
        })
        assert rp.status_code == 200
        assert rp.json()["prompt"]["variables"] == ["lang", "code"]
        assert (await bob.get("/api/user/prompts")).json()["prompts"] == []

        # Persona
        rpe = await alice.put("/api/user/personas/rust-dev", json={
            "title": "Rust Dev", "icon": "🦀",
            "instructions": "Think in lifetimes.",
            "model": "local-coder",
            "skills": ["coding"],
            "tools": ["fs.read"],
        })
        assert rpe.status_code == 200
        ex_sys, m_ov, r_tools = _apply_persona(
            "alice", "rust-dev", app.state.runtime,
            extra_system=None, model_override=None, req_tools=None)
        assert ex_sys and "Think in lifetimes." in ex_sys
        assert m_ov == "local-specialist"
        assert r_tools == ["fs.read"]

        # Personal MCP: SSRF blocks localhost/private IPs for non-admin
        bad = await alice.put("/api/user/mcp/local-bad", json={"url": "http://127.0.0.1:8000/mcp"})
        assert bad.status_code == 400
        good = await alice.put("/api/user/mcp/public-ok", json={"url": "https://1.1.1.1/mcp"})
        assert good.status_code == 200
        assert len((await alice.get("/api/user/mcp")).json()["servers"]) == 1
        assert (await bob.get("/api/user/mcp")).json()["servers"] == []


@pytest.mark.asyncio
async def test_model_switcher_and_openai_v1_api(env_app, monkeypatch):
    app, _ = env_app

    async def fake_alive(runtime, spec):
        return True

    monkeypatch.setattr("web.server._imp_local_alive", fake_alive)

    async with _login(app, "alice", "alicepass123") as alice:
        # Local preset switch
        rl = await alice.post("/api/chat/model", json={"target": "local-coder"})
        assert rl.status_code == 200, rl.text
        assert rl.json()["override"]["preset"] == "local-coder"

        # Cloud requires explicit confirm (409 otherwise)
        rc0 = await alice.post("/api/chat/model", json={"target": "claude-sonnet"})
        assert rc0.status_code == 409
        rc1 = await alice.post("/api/chat/model", json={"target": "claude-sonnet", "confirm": True})
        assert rc1.status_code == 200 and rc1.json()["override"]["kind"] == "cloud"

        # Reset back to default brain
        rd = await alice.post("/api/chat/model", json={"target": ""})
        assert rd.status_code == 200 and rd.json()["override"] == {}

        # Create a per-user jn_ token and call OpenAI-compatible /v1/* endpoints!
        tok = (await alice.post("/api/account/tokens", json={"name": "ide"})).json()["token"]

    # Unauthenticated /v1/models returns JSON 401 (not 302 redirect)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as raw:
        unauth = await raw.get("/v1/models")
        assert unauth.status_code == 401

        hdrs = {"Authorization": f"Bearer {tok}"}
        ms = await raw.get("/v1/models", headers=hdrs)
        assert ms.status_code == 200
        ids = [m["id"] for m in ms.json()["data"]]
        assert "jaynet" in ids and "jaynet-chat" in ids and "local-coder" in ids

        # Sync completion
        comp = await raw.post("/v1/chat/completions", headers=hdrs, json={
            "model": "jaynet",
            "messages": [{"role": "user", "content": "Hello OpenAI API"}],
        })
        assert comp.status_code == 200, comp.text
        body = comp.json()
        assert body["object"] == "chat.completion"
        assert body["choices"][0]["message"]["role"] == "assistant"

        # A chat request may not silently use the orchestrator model.
        async def live_chat(config):
            return {"target": "local-chat"}
        monkeypatch.setattr("runtime.chat_mode.live_chat_preset", live_chat)
        # Streaming SSE completion
        st = await raw.post("/v1/chat/completions", headers=hdrs, json={
            "model": "jaynet-chat",
            "stream": True,
            "messages": [{"role": "user", "content": "Stream test"}],
        })
        assert st.status_code == 200
        assert "chat.completion.chunk" in st.text
        assert "data: [DONE]" in st.text


def test_expand_disabled_patterns_wildcards():
    class _T:
        def __init__(self, name):
            self.name = name
    class _Reg:
        def all(self):
            return [_T("web.search"), _T("web.fetch"), _T("code.run"), _T("memory.append")]
    out = _expand_disabled_patterns(["web.*", "memory.append"], _Reg())
    assert out == {"web.search", "web.fetch", "memory.append"}


def test_resolve_v1_target_uses_exact_preset_alias():
    from types import SimpleNamespace

    from web.routes_openai import _resolve_v1_target
    rt = SimpleNamespace(
        model="local-orchestrator",
        config={
            "models": {
                "presets": {
                    "brain-a": {"alias": "local-orchestrator"},
                    "brain-b": {"alias": "local-orchestrator"},
                    "coder-a": {"alias": "local-specialist"},
                    "coder-b": {"alias": "local-specialist"},
                },
            },
        },
    )
    assert _resolve_v1_target("brain-a", "alice", rt)["model_override"] == "local-preset-brain-a"
    assert _resolve_v1_target("brain-b", "alice", rt)["model_override"] == "local-preset-brain-b"
    assert _resolve_v1_target("coder-a", "alice", rt)["model_override"] == "local-preset-coder-a"
    assert _resolve_v1_target("coder-b", "alice", rt)["model_override"] == "local-preset-coder-b"
    assert _resolve_v1_target("local-orchestrator", "alice", rt)["model_override"] == "local-orchestrator"
    assert _resolve_v1_target("local-specialist", "alice", rt)["model_override"] == "local-specialist"


@pytest.mark.asyncio
async def test_openai_v1_exact_routing_error_envelopes_and_sanitized_500(
        web_app, web_client, monkeypatch):
    app = web_app()
    app.state.runtime.config.setdefault("models", {})["presets"] = {
        "brain-a": {"alias": "local-orchestrator"},
        "brain-b": {"alias": "local-orchestrator"},
    }
    app.state.users.create("alice", "alicepass123", is_admin=False)
    seen_models: list[str | None] = []

    async def ok_run(*_a, **kw):
        seen_models.append(kw.get("model"))
        return {"status": "ok", "answer": "ok", "tokens": {"prompt": 1, "completion": 1}}

    monkeypatch.setattr(app.state.runtime, "run", ok_run)
    async with web_client(app, "alice", "alicepass123") as alice:
        ra = await alice.post("/v1/chat/completions", json={
            "model": "brain-a", "messages": [{"role": "user", "content": "hi"}],
        })
        rb = await alice.post("/v1/chat/completions", json={
            "model": "brain-b", "messages": [{"role": "user", "content": "hi"}],
        })
        assert ra.status_code == 200 and rb.status_code == 200
        assert seen_models == ["local-preset-brain-a", "local-preset-brain-b"]

        r400 = await alice.post("/v1/chat/completions", json={"model": "jaynet", "messages": []})
        assert r400.status_code == 400
        assert "detail" not in r400.json() and "error" in r400.json()

        async def boom_run(*_a, **_kw):
            raise RuntimeError("sqlite failure at /srv/data/users.db")

        monkeypatch.setattr(app.state.runtime, "run", boom_run)
        r500 = await alice.post("/v1/chat/completions", json={
            "model": "jaynet", "messages": [{"role": "user", "content": "hi"}],
        })
        assert r500.status_code == 500
        body500 = r500.json()
        assert "detail" not in body500 and body500["error"]["code"] == "run_failed"
        assert "agent run failed" in body500["error"]["message"]
        assert "/srv/data/users.db" not in body500["error"]["message"]
        assert "RuntimeError" not in body500["error"]["message"]

        r_sse = await alice.post("/v1/chat/completions", json={
            "model": "jaynet", "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert r_sse.status_code == 200 and "agent run failed" in r_sse.text
        assert "/srv/data/users.db" not in r_sse.text
        assert "RuntimeError" not in r_sse.text


@pytest.mark.asyncio
async def test_model_switch_authz_and_live_verification(web_app, web_client, monkeypatch):
    from runtime.tool_base import ToolResult
    from tools.model import catalog as model_cat
    from web import server as web_srv
    app = web_app()
    app.state.runtime.config.setdefault("models", {})["presets"] = {
        "local-coder": {"alias": "local-specialist", "role": "coder", "port": 18099},
    }
    app.state.users.create("alice", "alicepass123", is_admin=False)
    app.state.users.create("admin1", "adminpass123", is_admin=True)
    use_calls = []

    async def fake_execute(self, args, ctx):
        use_calls.append(args)
        return ToolResult(status="ok", result={"status": "busy", "error": "GPU busy"})

    async def always_dead(_rt, _imp):
        return False

    monkeypatch.setattr(web_srv, "_imp_local_alive", always_dead)
    monkeypatch.setattr(model_cat.ModelUse, "execute", fake_execute)
    async with web_client(app, "alice", "alicepass123") as alice:
        assert (await alice.post("/api/chat/model", json={"target": "local-coder"})).status_code == 403
        assert use_calls == [] and app.state.users.get_brain_override("alice") == {}
    async with web_client(app, "admin1", "adminpass123") as admin:
        assert (await admin.post("/api/chat/model", json={"target": "local-coder"})).status_code == 502
        assert len(use_calls) == 1 and app.state.users.get_brain_override("admin1") == {}

    alive_state = {"up": False}

    async def fake_ok_execute(self, args, ctx):
        alive_state["up"] = True
        return ToolResult(status="ok", result={"status": "ready"})

    async def check_alive(_rt, _imp):
        return alive_state["up"]

    monkeypatch.setattr(web_srv, "_imp_local_alive", check_alive)
    monkeypatch.setattr(model_cat.ModelUse, "execute", fake_ok_execute)
    async with web_client(app, "admin1", "adminpass123") as admin:
        assert (await admin.post("/api/chat/model", json={"target": "local-coder"})).status_code == 200
        assert app.state.users.get_brain_override("admin1").get("preset") == "local-coder"


@pytest.mark.asyncio
async def test_openai_v1_unknown_model_404_and_error_propagation(web_app, web_client, monkeypatch):
    app = web_app()
    app.state.users.create("alice", "alicepass123", is_admin=False)
    async with web_client(app, "alice", "alicepass123") as alice:
        r404 = await alice.post("/v1/chat/completions", json={
            "model": "totally-nonexistent-model-xyz",
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert r404.status_code == 404 and "detail" not in r404.json()
        assert r404.json()["error"]["code"] == "model_not_found"

        async def fail_run(*_a, **_kw):
            return {"status": "error", "error": "upstream model exploded", "answer": ""}

        monkeypatch.setattr(app.state.runtime, "run", fail_run)
        r500 = await alice.post("/v1/chat/completions", json={
            "model": "jaynet", "messages": [{"role": "user", "content": "hi"}],
        })
        assert r500.status_code == 500 and "detail" not in r500.json()
        assert "exploded" in r500.json()["error"]["message"]

        async def budget_run(*_a, **_kw):
            return {"status": "budget_exceeded", "error": "token cap hit", "answer": ""}

        monkeypatch.setattr(app.state.runtime, "run", budget_run)
        r429 = await alice.post("/v1/chat/completions", json={
            "model": "jaynet", "messages": [{"role": "user", "content": "hi"}],
        })
        assert r429.status_code == 429 and r429.json()["error"]["code"] == "budget_exceeded"
        r_sse = await alice.post("/v1/chat/completions", json={
            "model": "jaynet", "stream": True, "messages": [{"role": "user", "content": "hi"}],
        })
        assert r_sse.status_code == 200 and '"error"' in r_sse.text
        assert '"finish_reason": "stop"' not in r_sse.text and "data: [DONE]" not in r_sse.text


@pytest.mark.asyncio
async def test_self_service_schedule_stamps_created_by_owner(web_app, web_client, tmp_path):
    from runtime.scheduler import ScheduleStore
    app = web_app()
    app.state.runtime.config.setdefault("tools", {}).setdefault("schedule", {})["store"] = str(tmp_path / "s.json")
    app.state.users.create("alice", "alicepass123", is_admin=False)
    app.state.users.set_schedules_allowed("alice", True)
    async with web_client(app, "alice", "alicepass123") as alice:
        r = await alice.post("/api/user/schedules", json={
            "kind": "every", "every": "10m", "prompt": "check status",
        })
        assert r.status_code == 200, r.text
        sid = r.json()["schedule"]["id"]
    entry = next(e for e in ScheduleStore(tmp_path / "s.json").list() if e["id"] == sid)
    assert entry["created_by"] == "alice"
