"""SpawnService (run-local config, privacy narrowing, parallel budget reservation)
and agent.spawn model/strength resolution."""
import asyncio
import json
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from runtime.budget import Budget
from runtime.spawn_service import SpawnService
from runtime.tool_base import ToolContext
from tools.agent.spawn import AgentSpawn, _resolve_spawn_model

# ---- SpawnService ---------------------------------------------------------

def test_spawn_uses_run_config_and_cannot_widen_share_private(monkeypatch):
    base = {"orchestrator": {"model": "cloud-base"}}
    patched = {"orchestrator": {"model": "cloud-patched"}, "patched": True}
    seen = {}

    async def fake_run(task, **kwargs):
        seen["child"] = kwargs
        return {"status": "ok", "answer": "done",
                "budget": {"cost_usd": 0.0, "tokens": {}}}

    runtime = SimpleNamespace(config=base, model="cloud-base", run=fake_run)
    monkeypatch.setattr("runtime.preset_store.vision_for_alias",
                        lambda config, model: seen.setdefault("vision_config", config) and False)
    monkeypatch.setattr("runtime.spawn_service.cloud_gate.spawn_gate",
                        lambda model, config, **kwargs: seen.setdefault("gate_config", config) and None)

    async def emit(*args):
        pass

    rs = SimpleNamespace(
        allowed=None, private_taint=set(),
        budget=Budget(max_iterations=4, max_wall_clock_s=100.0,
                      max_cost_usd=1.0, max_total_tokens=1000))
    svc = SpawnService(
        runtime=runtime, run_config=patched, rs=rs, emit=emit,
        depth=0, max_depth=1, brain_gate=False,
        agent_cfg={"default_sub_iterations": 2}, run_overrides={}, run_id="r",
        confirm_provider=None, ask_provider=None, share_private=False,
        auto_confirm=False, disabled_tools=set(), work_root=None,
        extra_roots=[], run_tmp=None, project_id=None, owner=None,
        is_admin=True, think=True)
    from runtime.run_tree import RunTree
    tree = RunTree({"agent": {"max_children_per_run": 1}})
    svc.parent_ctx = SimpleNamespace(run_tree=tree)
    out = asyncio.run(svc.spawn("task", model="cloud-target", share_private=True))
    assert seen["child"]["_run_tree"] is tree
    assert tree.active == 0 and tree.children == 1
    assert 80 < seen["child"]["budget_overrides"]["max_wall_clock_s"] <= 85
    assert "budget exhausted" in asyncio.run(svc.spawn("task", model="cloud-target"))["error"]
    assert out["status"] == "ok"
    assert seen["vision_config"] is patched
    assert seen["gate_config"] is patched
    assert seen["child"]["share_private"] is False


@pytest.mark.asyncio
async def test_parallel_spawn_budget_reservation_prevents_oversubscription():
    parent_budget = Budget(max_iterations=10, max_wall_clock_s=60.0,
                           max_cost_usd=1.0, max_total_tokens=1000)
    entered, release = asyncio.Event(), asyncio.Event()
    seen_child_caps: list[int] = []

    async def fake_run(task, **kw):
        seen_child_caps.append((kw.get("budget_overrides") or {}).get("max_total_tokens"))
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
        budget=parent_budget, allowed=None, share_private=False,
        private_taint=False, files_changed=[], sub_runs=[], todos=[],
    )
    rt = types.SimpleNamespace(run=fake_run, model="local-orchestrator",
                               _model_sem=lambda _m: None, config={})
    svc = SpawnService(
        runtime=rt, run_config={}, rs=rs, emit=noop_emit, depth=0, max_depth=3,
        brain_gate=False, agent_cfg={"default_sub_iterations": 8}, run_overrides={},
        run_id="parent-1", confirm_provider=None, ask_provider=None,
        share_private=False, auto_confirm=False, disabled_tools=set(),
        work_root=None, extra_roots=[], run_tmp=None, project_id=None,
        owner="alice", is_admin=False, think=False,
    )
    t1 = asyncio.create_task(svc.spawn("child-1", budget={"max_total_tokens": 700, "max_cost_usd": 0.6}))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2.0)
    except TimeoutError:
        pytest.fail(f"child-1 never reached runtime.run: {await t1}")
    r2 = await svc.spawn("child-2", budget={"max_total_tokens": 700, "max_cost_usd": 0.6})
    assert r2["status"] == "ok" and seen_child_caps == [700, 300]
    release.set()
    r1 = await t1
    assert r1["status"] == "ok" and svc._reserved_tokens == 0 and svc._reserved_cost == 0.0
    r3 = await svc.spawn("child-3", budget={"max_total_tokens": 600, "max_cost_usd": 0.5})
    assert r3["status"] == "ok" and seen_child_caps[-1] == 600


# ---- agent.spawn model & strength resolution ------------------------------

def _ctx(state_dir, spawned):
    async def fake_spawn(task, **kw):
        spawned.append(kw)
        return {"status": "ok", "answer": "done"}

    return ToolContext(
        request_id="t",
        config={"tools": {"serve": {"state_dir": str(state_dir)}}},
        budget=None, spawn=fake_spawn)


def _server(state_dir, name, alias, pid=4321):
    d = Path(state_dir) / name
    d.mkdir(parents=True)
    (d / "server.json").write_text(json.dumps({
        "name": name, "pid": pid, "litellm_alias": alias,
        "litellm_model_id": "mid-1", "port": 8091, "gpu": "1"}))


def test_spawn_model_resolution_live_static_and_dead(tmp_path, monkeypatch):
    monkeypatch.setattr("runtime.serving.pid_alive", lambda pid: True)
    _server(tmp_path, "vision", "vision-srv")
    spawned = []
    r = asyncio.run(AgentSpawn().execute(
        {"task": "t", "model": "vision-srv"}, _ctx(tmp_path, spawned)))
    assert r.status == "ok" and spawned[0]["model"] == "vision-srv"

    spawned.clear()
    r = asyncio.run(AgentSpawn().execute(
        {"task": "t", "model": "not-a-model"}, _ctx(tmp_path, spawned)))
    assert r.status == "error" and "unknown model" in r.error and not spawned

    r = asyncio.run(AgentSpawn().execute(
        {"task": "t", "model": "glm"}, _ctx(tmp_path, spawned)))
    assert r.status == "ok" and spawned[0]["model"] == "glm-5.2"

    _server(tmp_path, "raw", None)
    assert _resolve_spawn_model("raw", _ctx(tmp_path, [])) is None

    monkeypatch.setattr("runtime.serving.pid_alive", lambda pid: False)
    assert _resolve_spawn_model("vision-srv", _ctx(tmp_path, [])) is None


def _strength_ctx(spawned, presets, registry=None):
    async def fake_spawn(task, **kw):
        spawned.append(kw)
        return {"status": "ok", "answer": "done"}

    return ToolContext(
        request_id="t",
        config={"models": {"presets": presets, "strengths": registry or {}}},
        budget=None, spawn=fake_spawn)


def _patch_live_slot(monkeypatch, by_slot):
    async def fake(config, gpu=None, slot="specialist"):
        return by_slot.get(slot)
    monkeypatch.setattr("tools.model.catalog.live_slot", fake)


def test_spawn_strength_routing_and_fallback_chain(monkeypatch):
    _patch_live_slot(monkeypatch, {
        "specialist": {"preset": "coder", "serving": "qwen27b",
                       "strengths": ["coding"], "alias": "local-specialist"}})
    spawned = []
    r = asyncio.run(AgentSpawn().execute(
        {"task": "t", "strength": "coding"},
        _strength_ctx(spawned, {"coder": {"alias": "local-specialist",
                                          "strengths": ["coding"]}})))
    assert r.status == "ok" and spawned[0]["model"] == "local-specialist"
    assert r.result["routed"] == "strength 'coding' → local-specialist"

    # Explicit model wins over strength
    spawned.clear()
    r = asyncio.run(AgentSpawn().execute(
        {"task": "t", "model": "glm", "strength": "coding"},
        _strength_ctx(spawned, {"coder": {"alias": "local-specialist",
                                          "strengths": ["coding"]}})))
    assert r.status == "ok" and spawned[0]["model"] == "glm-5.2"

    # Multi-slot priority fallback chain
    _patch_live_slot(monkeypatch, {
        "specialist": {"preset": "saber", "serving": "saber",
                       "strengths": ["coding"], "alias": "local-specialist"},
        "specialist2": {"preset": "turbo", "serving": "turbo",
                        "strengths": ["coding"], "alias": "local-specialist2"}})
    spawned.clear()
    presets = {
        "saber": {"alias": "local-specialist", "strengths": ["coding"]},
        "turbo": {"alias": "local-specialist", "strengths": ["coding"]},
    }
    r = asyncio.run(AgentSpawn().execute(
        {"task": "t", "strength": "coding"}, _strength_ctx(spawned, presets)))
    assert r.status == "ok", r.error
    assert spawned[0]["model"] == "local-preset-saber"
    assert spawned[0]["sampling"] == {
        "fallbacks": [{"local-preset-saber": ["local-preset-turbo"]}]}


def test_spawn_strength_stopped_and_unknown_errors(monkeypatch):
    _patch_live_slot(monkeypatch, {"specialist": None})
    spawned = []
    r = asyncio.run(AgentSpawn().execute(
        {"task": "t", "strength": "security"},
        _strength_ctx(spawned, {"dolphin": {"alias": "local-dolphin",
                                            "strengths": ["security"]}})))
    assert r.status == "error" and "dolphin" in r.error and "model.ensure" in r.error
    assert not spawned

    r = asyncio.run(AgentSpawn().execute(
        {"task": "t", "strength": "telepathy"},
        _strength_ctx(spawned, {}, registry={"coding": "code stuff"})))
    assert r.status == "error"
    assert "no preset tagged 'telepathy'" in r.error and "coding" in r.error
    assert not spawned
