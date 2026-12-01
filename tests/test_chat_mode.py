"""Tests for Orch vs. Chat mode (`local-chat` alias, chat prompt, API, loop)."""

from __future__ import annotations

import pytest
import yaml

from runtime import cloud_store
from runtime.chat_mode import ChatModeManager
from runtime.loop import AgentRuntime
from runtime.preset_store import preset_name_for_alias
from runtime.registry import ToolRegistry
from runtime.tool_base import Tool, ToolContext, ToolResult
from tools.model import catalog as model_catalog


class _DummyTool(Tool):
    name = "tools.load"
    description = "discover tools"
    parameters = {"type": "object", "properties": {}}

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        return ToolResult(status="ok", tool_name=self.name, result={"loaded": []})


class _BadgeTool(Tool):
    name = "run.badge"
    description = "set j-space badge"
    parameters = {"type": "object", "properties": {}}

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        return ToolResult(status="ok", tool_name=self.name, result={})


def _sample_config():
    return {
        "orchestrator": {
            "model": "local-orchestrator",
            "local_concurrency": {
                "local-orchestrator": 4,
                "local-specialist": 4,
                "local-chat": 2,
            },
        },
        "models": {
            "slots": {"brain": "brain-a", "specialist": ""},
            "presets": {
                "brain-a": {
                    "alias": "local-orchestrator", "port": 8090, "gpu": "0",
                    "served_id": "brain-a", "strengths": [], "archived": False,
                },
                "chat-archived": {
                    "alias": "local-chat", "port": 8080, "gpu": "1",
                    "served_id": "chat-archived", "strengths": [], "archived": True,
                },
                "chat-first": {
                    "alias": "local-chat", "port": 8080, "gpu": "1",
                    "served_id": "chat-first", "strengths": [], "archived": False,
                },
                "chat-second": {
                    "alias": "local-chat", "port": 8081, "gpu": "1",
                    "served_id": "chat-second", "strengths": [], "archived": False,
                },
                "spec-chat": {
                    "alias": "local-specialist", "port": 8080, "gpu": "1",
                    "served_id": "spec-chat", "strengths": ["chatting"], "archived": False,
                },
            },
        },
    }


def test_local_chat_priority_and_litellm_render(tmp_path):
    cfg = _sample_config()
    cfg["models"]["presets_db"] = str(tmp_path / "presets.db")

    # Top non-archived local-chat wins; archived is skipped.
    top = model_catalog.preferred_chat(cfg)
    assert top["preset"] == "chat-first"
    assert top["alias"] == "local-chat"
    assert preset_name_for_alias(cfg, "local-chat") == "chat-first"

    # Reversing catalog order flips the top-priority local-chat winner.
    reordered = dict(cfg["models"]["presets"])
    p2 = reordered.pop("chat-second")
    cfg2 = {**cfg, "models": {**cfg["models"], "presets": {"chat-second": p2, **reordered}}}
    assert model_catalog.preferred_chat(cfg2)["preset"] == "chat-second"
    assert preset_name_for_alias(cfg2, "local-chat") == "chat-second"

    # cloud_store.render emits local-chat pointing at the top-priority preset.
    rendered = yaml.safe_load(cloud_store.render(cfg))
    by_name = {m["model_name"]: m["litellm_params"] for m in rendered["model_list"]}
    assert "local-chat" in by_name
    assert by_name["local-chat"]["model"] == "openai/chat-first"
    assert by_name["local-chat"]["api_base"] == "http://127.0.0.1:8080/v1"
    assert "local-preset-chat-first" in by_name
    assert "local-preset-chat-second" in by_name


@pytest.mark.asyncio
async def test_local_chat_excluded_from_specialist_strength_plans(monkeypatch):
    async def _no_live(*a, **kw):
        return None
    monkeypatch.setattr(model_catalog, "live_slot", _no_live)
    cfg = _sample_config()
    cfg["models"]["presets"]["chat-first"]["strengths"] = ["chatting"]
    plans = await model_catalog.strength_plans(cfg, "chatting")
    assert [p["preset"] for p in plans] == ["spec-chat"]


@pytest.mark.asyncio
async def test_chat_mode_loop_uses_chat_prompt_and_keeps_tools(tmp_path):
    reg = ToolRegistry(tmp_path)
    reg._tools["tools.load"] = _DummyTool()
    reg._tools["run.badge"] = _BadgeTool()
    captured: dict = {}

    class _FakeRuntime(AgentRuntime):
        def __init__(self):
            self.config = {
                "orchestrator": {"model": "local-orchestrator"},
                "tools": {"code": {"brain_mode": "dispatch"}},
                "agent": {"output_spec_gate": True, "exactness_gate": True,
                          "anchor": {"budget": True}},
                "architect": {"threshold": 2, "mode": "auto"},
                "budgets": {"max_iterations": 4, "max_cost_usd": 1.0,
                            "max_total_tokens": 50000, "max_wall_clock_s": 0},
                "models": {"presets": {
                    "spec": {"alias": "local-specialist", "strengths": ["coding"]},
                }},
            }
            self.config_path = ""
            self.model = "local-orchestrator"
            self.litellm_base = "http://127.0.0.1:4000"
            self.registry = reg
            self.system_prompt = "GATE_PROMPT_MARKER"
            self.dispatch_prompt = "DISPATCH_PROMPT_MARKER"
            self.chat_prompt = "CHAT_MODE_PROMPT_MARKER"
            self.skills = {}
            self.skill_catalog = "SKILL_CATALOG_JSPACE_MARKER"
            self.cost_table = {}
            self.vision_enabled = False
            self._local_aliases = frozenset({"local-orchestrator", "local-chat"})
            self._model_sems = {}
            self._model_activity = {}
            from runtime.selector import ToolSelector
            from runtime.trace import Trace
            self.selector = ToolSelector(reg, {"mode": "all"})
            self.trace = Trace(str(tmp_path / "trace.db"))

        async def _model_turn(self, messages, tools_schema, *, model, **kw):
            captured["model"] = model
            captured["messages"] = messages
            captured["system"] = messages[0]["content"]
            captured["tools"] = [t["function"]["name"] for t in tools_schema]
            return {
                "message": {"role": "assistant", "content": "Let's brainstorm!"},
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                "model": model,
            }

    rt = _FakeRuntime()
    res = await rt.run(
        "Give me 3 ideas without abbreviations and be exact.",
        model="local-chat",
        run_overrides={"chat_mode": True},
        work_root=str(tmp_path),
    )
    assert res["status"] == "ok"
    assert res["answer"] == "Let's brainstorm!"
    assert captured["model"] == "local-chat"
    assert "CHAT_MODE_PROMPT_MARKER" in captured["system"]
    assert "GATE_PROMPT_MARKER" not in captured["system"]
    assert "DISPATCH_PROMPT_MARKER" not in captured["system"]
    assert "SKILL_CATALOG_JSPACE_MARKER" not in captured["system"]
    assert "Complexity gate" not in captured["system"]
    all_sys = "\n".join(str(m.get("content") or "") for m in captured["messages"] if m.get("role") == "system")
    assert "Your workspace" not in all_sys
    assert "budget: iteration" not in all_sys
    assert "tools.load" in captured["tools"]
    assert "run.badge" not in captured["tools"]


@pytest.mark.asyncio
async def test_chat_mode_manager_switch_evicts_and_restores(monkeypatch):
    cfg = _sample_config()

    class _DummyRuntime:
        config = cfg
        vision_enabled = False

    live_state = {"chat": False}

    async def fake_live(c):
        return {"preset": "chat-first", "alias": "local-chat",
                "target": "local-preset-chat-first"} if live_state["chat"] else None

    calls = []

    async def fake_model_use(self, args, ctx):
        calls.append(("use", args, getattr(ctx, "_allow_brain_evict", False)))
        live_state["chat"] = True
        return ToolResult(status="ok", tool_name="model.use", result={
            "alias": "local-chat", "status": "loaded",
            "evicted": [{"kind": "slot", "slot": "brain", "preset": "brain-a"}],
        })

    async def fake_restore(ctx, recs):
        calls.append(("restore", recs))
        live_state["chat"] = False
        return ["restored brain-a on slot 'brain'"]

    monkeypatch.setattr("runtime.chat_mode.live_chat_preset", fake_live)
    monkeypatch.setattr(model_catalog.ModelUse, "execute", fake_model_use)
    monkeypatch.setattr(model_catalog, "restore_evicted", fake_restore)

    mgr = ChatModeManager()
    # Non-admin refused when swap needed
    denied = await mgr.switch(_DummyRuntime(), "chat", is_admin=False)
    assert denied["ok"] is False and denied["status_code"] == 403

    # Admin enters chat mode (evicts brain with include_brain=True)
    ok_chat = await mgr.switch(_DummyRuntime(), "chat", is_admin=True)
    assert ok_chat["ok"] is True
    assert ok_chat["mode"] == "chat"
    assert ok_chat["preset"] == "chat-first"
    assert calls[0] == ("use", {"preset": "chat-first", "swap": True, "include_brain": True}, True)

    # Admin switches back to orch mode (restores evicted brain)
    ok_orch = await mgr.switch(_DummyRuntime(), "orch", is_admin=True)
    assert ok_orch["ok"] is True
    assert ok_orch["mode"] == "orch"
    assert calls[1][0] == "restore"
    assert mgr.evicted == []


@pytest.mark.asyncio
async def test_web_chat_mode_endpoints_and_chat_dispatch(web_app, web_client, record_run, monkeypatch):
    app = web_app()
    rt = app.state.runtime
    rt.config.setdefault("models", {}).setdefault("presets", {})["helcyon-chat"] = {
        "alias": "local-chat", "port": 8080, "gpu": "1",
        "served_id": "helcyon-chat", "strengths": [], "archived": False,
    }
    calls = record_run(app)

    live = {"on": False}

    async def fake_live(c):
        return {"preset": "helcyon-chat", "alias": "local-chat",
                "target": "local-chat"} if live["on"] else None

    async def fake_model_use(self, args, ctx):
        live["on"] = True
        return ToolResult(status="ok", tool_name="model.use", result={
            "alias": "local-chat", "status": "loaded", "evicted": [],
        })

    monkeypatch.setattr("runtime.chat_mode.live_chat_preset", fake_live)
    monkeypatch.setattr("web.routes_run.live_chat_preset", fake_live)
    monkeypatch.setattr(model_catalog.ModelUse, "execute", fake_model_use)
    async def _brain_up(*a, **kw):
        return ["brain", "local-orchestrator"]
    monkeypatch.setattr("runtime.chat_mode.S.query_model_ids", _brain_up)
    async def _no_restore(*a, **kw):
        return []
    monkeypatch.setattr(model_catalog, "restore_evicted", _no_restore)

    async with web_client(app) as c:
        r0 = await c.get("/api/chat/mode")
        assert r0.status_code == 200
        j0 = r0.json()
        assert j0["mode"] == "orch"
        assert j0["chat_available"] is True
        assert j0["chat_preset"] == "helcyon-chat"

        # Sending in chat mode before loading returns 409
        r_err = await c.post("/api/chat", json={"message": "hi", "mode": "chat"})
        assert r_err.status_code == 409

        # Switching to chat mode loads the model
        r_on = await c.post("/api/chat/mode", json={"mode": "chat"})
        assert r_on.status_code == 200
        assert r_on.json()["mode"] == "chat"

        # Sending "hi" in chat mode skips quick-reply and runs on local-chat with chat_mode=True
        r_chat = await c.post("/api/chat", json={"message": "hi", "mode": "chat"})
        assert r_chat.status_code == 200
        assert calls
        assert calls["model"] == "local-chat"
        assert (calls.get("run_overrides") or {}).get("chat_mode") is True

        # Switch back to orch mode
        r_off = await c.post("/api/chat/mode", json={"mode": "orch"})
        assert r_off.status_code == 200
        assert r_off.json()["mode"] == "orch"


def test_profile_for_local_chat_skips_archived_and_respects_order():
    from runtime.preset_store import profile_for
    cfg = {
        "models": {
            "presets": {
                "old-chat": {
                    "alias": "local-chat", "archived": True,
                    "profile": {"system_first": False, "sampling": {"temperature": 0.9}},
                },
                "active-chat": {
                    "alias": "local-chat", "archived": False,
                    "profile": {"system_first": True, "think_strip": "none",
                                "sampling": {"temperature": 0.45}},
                },
                "backup-chat": {
                    "alias": "local-chat", "archived": False,
                    "profile": {"system_first": False, "sampling": {"temperature": 0.8}},
                },
            },
            "slots": {"brain": "brain-a"},
        }
    }
    prof = profile_for(cfg, "local-chat")
    assert prof["system_first"] is True
    assert prof["think_strip"] == "none"
    assert prof["sampling"]["temperature"] == 0.45


def test_chat_ui_mode_toggle_and_cli_ergonomics():
    from pathlib import Path
    static = Path(__file__).resolve().parent.parent / "web" / "static"
    idx = (static / "index.html").read_text(encoding="utf-8")
    acct = (static / "account.html").read_text(encoding="utf-8")
    js = (static / "app.js").read_text(encoding="utf-8")
    css = (static / "app.css").read_text(encoding="utf-8")

    # Bubble/CLI toggle removed from chat header, still configurable in account menu.
    assert 'id="nerdSw"' not in idx
    assert 'id="nerdWrap"' not in idx
    assert 'id="aStyle"' in acct and 'nerdMode' in acct
    assert 'localStorage.getItem("nerdMode")' in js

    # New orch/chat mode toggle wired in header and JS.
    assert 'id="modeWrap"' in idx and 'id="modeOrch"' in idx and 'id="modeChat"' in idx
    assert '"/api/chat/mode"' in js and "switchChatMode" in js

    # CLI readability & workflow features present.
    assert "max-width:96ch" in css
    assert ".proc-toggle" in css and "proc-collapsed" in css
    assert "body.nerd .turnacts{margin-left:0}" in css
    assert "_shortHintPath" in js
    assert "⧉ copy" in js
    assert 'id="chatFilter"' in idx and "applyChatFilter" in js
    assert "saveDraft" in js and "restoreDraft" in js
    assert 'e.key==="/"' in js and 'k==="m"' in js and 'k==="n"' in js and 'k==="l"' in js
