"""agent.fanout: parallel map/merge over ctx.spawn — task validation,
per-child isolation, partial-failure semantics, model/strength routing."""
import asyncio

from runtime.tool_base import ToolContext
from tools.agent.fanout import _MAX_TASKS, AgentFanout

CFG = {"orchestrator": {"model": "local-orchestrator",
                        "litellm_base": "http://x:4000"}}


def _ctx(spawn):
    return ToolContext(request_id="t", config=dict(CFG), budget=None,
                       spawn=spawn)


def _run(args, spawn):
    return asyncio.run(AgentFanout().execute(args, _ctx(spawn)))


def test_fanout_runs_children_concurrently_and_merges():
    calls = []

    async def fake_spawn(task, **kw):
        calls.append({"task": task, **kw})
        return {"status": "ok", "answer": f"did: {task}",
                "files_changed": [], "run_id": f"r-{len(calls)}"}

    r = _run({"tasks": ["sum file a", "sum file b", "sum file c"]},
             fake_spawn)
    assert r.status == "ok"
    assert r.result["succeeded"] == 3 and r.result["failed"] == 0
    assert [c["answer"] for c in r.result["children"]] == [
        "did: sum file a", "did: sum file b", "did: sum file c"]
    # children are named for traces/UI, tools/model/budget pass through
    assert [c["name"] for c in calls] == ["fanout-1", "fanout-2", "fanout-3"]


def test_fanout_partial_failure_is_signal_not_tool_error():
    async def fake_spawn(task, **kw):
        if "bad" in task:
            return {"status": "error", "error": "child blew up",
                    "answer": None}
        return {"status": "ok", "answer": "fine"}

    r = _run({"tasks": ["good one", "bad one", "good two"]}, fake_spawn)
    assert r.status == "ok"                      # merge what succeeded
    assert r.result["succeeded"] == 2 and r.result["failed"] == 1
    bad = [c for c in r.result["children"] if c.get("error")][0]
    assert "child blew up" in bad["error"]


def test_fanout_all_failed_is_tool_error():
    async def fake_spawn(task, **kw):
        return {"status": "error", "error": "nope"}

    r = _run({"tasks": ["a", "b"]}, fake_spawn)
    assert r.status == "error" and "every child failed" in r.error
    assert len(r.result["children"]) == 2        # details survive


def test_fanout_spawn_exception_becomes_child_error():
    async def fake_spawn(task, **kw):
        raise RuntimeError("depth cap")

    r = _run({"tasks": ["a", "b"]}, fake_spawn)
    assert r.status == "error"
    assert all("depth cap" in c["error"] for c in r.result["children"])


def test_fanout_validates_tasks():
    async def fake_spawn(task, **kw):  # pragma: no cover - never reached
        return {"status": "ok"}

    assert _run({"tasks": []}, fake_spawn).status == "error"
    assert _run({"tasks": ["", "  "]}, fake_spawn).status == "error"
    assert _run({"tasks": "not-a-list"}, fake_spawn).status == "error"
    too_many = [f"t{i}" for i in range(_MAX_TASKS + 1)]
    r = _run({"tasks": too_many}, fake_spawn)
    assert r.status == "error" and "too many" in r.error


def test_fanout_unknown_model_hard_errors_before_spawning(tmp_path):
    spawned = []

    async def fake_spawn(task, **kw):
        spawned.append(task)
        return {"status": "ok"}

    ctx = ToolContext(request_id="t",
                      config={**CFG, "tools": {"serve": {
                          "state_dir": str(tmp_path)}}},
                      budget=None, spawn=fake_spawn)
    r = asyncio.run(AgentFanout().execute(
        {"tasks": ["a"], "model": "not-a-model"}, ctx))
    assert r.status == "error" and "unknown model" in r.error
    assert not spawned


def test_fanout_no_spawn_runtime():
    r = asyncio.run(AgentFanout().execute(
        {"tasks": ["a"]},
        ToolContext(request_id="t", config=dict(CFG), budget=None,
                    spawn=None)))
    assert r.status == "error" and "not available" in r.error


def test_fanout_strength_shares_priority_fallback_chain(monkeypatch):
    async def fake_live_slot(config, gpu=None, slot="specialist"):
        return {
            "specialist": {"preset": "saber", "alias": "local-specialist",
                           "serving": "saber", "strengths": ["coding"]},
            "specialist2": {"preset": "turbo", "alias": "local-specialist2",
                            "serving": "turbo", "strengths": ["coding"]},
        }.get(slot)
    monkeypatch.setattr("tools.model.catalog.live_slot", fake_live_slot)
    calls = []

    async def fake_spawn(task, **kw):
        calls.append(kw)
        return {"status": "ok", "answer": "done"}

    ctx = ToolContext(request_id="t", config={"models": {"presets": {
        "saber": {"alias": "local-specialist", "strengths": ["coding"]},
        "turbo": {"alias": "local-specialist", "strengths": ["coding"]},
    }}}, budget=None, spawn=fake_spawn)
    r = asyncio.run(AgentFanout().execute(
        {"tasks": ["a", "b"], "strength": "coding"}, ctx))
    assert r.status == "ok", r.error
    assert len(calls) == 2
    assert all(c["model"] == "local-preset-saber" for c in calls)
    assert all(c["sampling"] == {
        "fallbacks": [{"local-preset-saber": ["local-preset-turbo"]}]}
        for c in calls)


def test_fanout_swarm_round_robins_across_live_multi_gpu_replicas(monkeypatch):
    """Live replicas of a single swarm preset (e.g. :8083 on GPU 0 + :8084 on
    GPU 1) split tasks round-robin so 5+5 = 10 workers run truly in parallel."""
    async def fake_live_slot(config, gpu=None, slot="specialist"):
        return None

    async def fake_live_swarm_replicas(config, preset_name):
        if preset_name == "swarm-voltron":
            return [
                {"idx": 0, "port": 8083, "target": "local-preset-swarm-voltron",
                 "preset": "swarm-voltron", "alias": "local-swarm",
                 "serving": "voltron", "strengths": ["swarm"]},
                {"idx": 1, "port": 8084, "target": "local-preset-swarm-voltron-r1",
                 "preset": "swarm-voltron", "alias": "local-swarm",
                 "serving": "voltron", "strengths": ["swarm"]},
            ]
        return []

    monkeypatch.setattr("tools.model.catalog.live_slot", fake_live_slot)
    monkeypatch.setattr("tools.model.catalog.live_swarm_replicas",
                        fake_live_swarm_replicas)
    calls = []

    async def fake_spawn(task, **kw):
        calls.append({"task": task, **kw})
        return {"status": "ok", "answer": f"ok:{task}"}

    ctx = ToolContext(request_id="t", config={
        "agent": {"worker_prompt": True},
        "models": {"presets": {
            "swarm-voltron": {"alias": "local-swarm", "port": 8083, "gpu": "0,1",
                              "vram_gib": 5, "strengths": ["swarm"],
                              "profile": {"concurrency": 5, "max_replicas": 4}},
        }},
    }, budget=None, spawn=fake_spawn)

    tasks = [f"item-{i}" for i in range(10)]
    r = asyncio.run(AgentFanout().execute(
        {"tasks": tasks, "strength": "swarm", "tools": ["fs.read"]}, ctx))
    assert r.status == "ok", r.error
    assert r.result["succeeded"] == 10
    assert r.result["models"] == [
        "local-preset-swarm-voltron", "local-preset-swarm-voltron-r1"]
    models_used = [c["model"] for c in calls]
    assert models_used.count("local-preset-swarm-voltron") == 5
    assert models_used.count("local-preset-swarm-voltron-r1") == 5
    assert all(c.get("base_system") for c in calls)


def test_fanout_swarm_scales_dynamically_by_demand_vram_and_ram(monkeypatch, tmp_path):
    """One swarm preset dynamically spawns ONLY as many replicas as `len(tasks)`
    needs AND live VRAM/RAM headroom allows — zero static 2x5 assumption."""
    from tools.model import catalog as mc

    async def fake_live_slot(config, gpu=None, slot="specialist"):
        return None

    async def fake_live_swarm_replicas(config, preset_name):
        return []

    free_vram = {"0": 14.0, "1": 19.0}
    avail_ram = [64.0]
    launched = []

    monkeypatch.setattr(mc, "live_slot", fake_live_slot)
    monkeypatch.setattr(mc, "live_swarm_replicas", fake_live_swarm_replicas)
    monkeypatch.setattr(mc.S, "gpus_free_gib", lambda ctx, cards: {c: free_vram[c] for c in cards})
    monkeypatch.setattr(mc.S, "taken_ports", lambda sd: set())
    monkeypatch.setattr(mc, "_mem_available_gib", lambda: avail_ram[0])

    async def fake_launch(ctx, placement, pcfg):
        launched.append(dict(placement))
        return placement

    monkeypatch.setattr(mc, "launch_swarm_replica", fake_launch)

    calls = []

    async def fake_spawn(task, **kw):
        calls.append(kw)
        return {"status": "ok", "answer": "done"}

    base_cfg = {
        "tools": {"serve": {"state_dir": str(tmp_path)}},
        "models": {"presets": {
            "swarm-voltron": {"alias": "local-swarm", "port": 8083, "gpu": "0,1",
                              "vram_gib": 5, "strengths": ["swarm"],
                              "profile": {"concurrency": 5, "max_replicas": 4}},
        }},
    }

    # Case 1: 3 tasks with 5 slots/replica -> needs ONLY 1 replica, on emptiest GPU (1)
    ctx = ToolContext(request_id="t1", is_admin=True, config=base_cfg,
                      budget=None, spawn=fake_spawn)
    r1 = asyncio.run(AgentFanout().execute(
        {"tasks": ["a", "b", "c"], "strength": "swarm"}, ctx))
    assert r1.status == "ok", r1.error
    assert [(p["gpu"], p["port"]) for p in launched] == [("1", 8083)]

    # Case 2: 10 tasks -> needs 2 replicas -> spreads across GPU 1 then GPU 0
    launched.clear()
    r2 = asyncio.run(AgentFanout().execute(
        {"tasks": [f"t{i}" for i in range(10)], "strength": "swarm"}, ctx))
    assert r2.status == "ok", r2.error
    assert [(p["gpu"], p["port"]) for p in launched] == [("1", 8083), ("0", 8084)]

    # Case 3: 16 tasks, GPU 0 full (2 GiB free), GPU 1 has 19 GiB free -> fits 3 on GPU 1
    launched.clear()
    free_vram["0"] = 2.0
    free_vram["1"] = 19.0
    r3 = asyncio.run(AgentFanout().execute(
        {"tasks": [f"t{i}" for i in range(16)], "strength": "swarm"}, ctx))
    assert r3.status == "ok", r3.error
    assert [(p["gpu"], p["port"]) for p in launched] == [
        ("1", 8083), ("1", 8084), ("1", 8085)]

    # Case 4: Host RAM tight (measured ram_gib=6, only 10 GiB available, floor=2) -> caps at 1
    launched.clear()
    free_vram["0"] = 30.0
    free_vram["1"] = 30.0
    avail_ram[0] = 10.0
    ram_cfg = {
        **base_cfg,
        "models": {"presets": {
            "swarm-voltron": {
                **base_cfg["models"]["presets"]["swarm-voltron"],
                "measured": {"total_vram_gib": 5.0, "ram_gib": 6.0},
            },
        }},
    }
    monkeypatch.setattr(mc, "_measured_current", lambda p: p.get("measured"))
    ctx_ram = ToolContext(request_id="t4", is_admin=True, config=ram_cfg,
                          budget=None, spawn=fake_spawn)
    r4 = asyncio.run(AgentFanout().execute(
        {"tasks": [f"t{i}" for i in range(10)], "strength": "swarm"}, ctx_ram))
    assert r4.status == "ok", r4.error
    assert len(launched) == 1


def test_swarm_profile_concurrency_and_litellm_render(tmp_path):
    """Single swarm preset pre-renders replica pool ports (skipping claimed
    ports), inherits `profile.concurrency` & `caps.thinking` across all `-rN`
    replica aliases."""
    import yaml

    from runtime.cloud_store import render
    from runtime.loop import AgentRuntime
    from runtime.preset_store import preset_name_for_alias, think_switch_aliases

    cfg = {
        "orchestrator": {"local_concurrency": {"local-orchestrator": 4}},
        "models": {
            "slots": {"brain": "brain"},
            "presets": {
                "brain": {"alias": "local-orchestrator", "port": 8090, "gpu": "0,1"},
                "other": {"alias": "local-specialist", "port": 8084, "gpu": "1"},
                "swarm-voltron": {"alias": "local-swarm", "port": 8083, "gpu": "0,1",
                                  "served_id": "voltron", "strengths": ["swarm"],
                                  "caps": {"thinking": True},
                                  "profile": {"concurrency": 5, "max_replicas": 3}},
            },
            "presets_db": str(tmp_path / "presets.db"),
        },
    }
    assert preset_name_for_alias(cfg, "local-swarm") == "swarm-voltron"
    assert preset_name_for_alias(cfg, "local-preset-swarm-voltron-r1") == "swarm-voltron"
    rendered = yaml.safe_load(render(cfg))
    by_name = {m["model_name"]: m["litellm_params"]["api_base"]
               for m in rendered["model_list"]}
    assert by_name["local-swarm"] == "http://127.0.0.1:8083/v1"
    assert by_name["local-preset-swarm-voltron"] == "http://127.0.0.1:8083/v1"
    # Port 8084 is claimed by `other`, so -r1 skips to 8085 and -r2 gets 8086.
    assert by_name["local-preset-swarm-voltron-r1"] == "http://127.0.0.1:8085/v1"
    assert by_name["local-preset-swarm-voltron-r2"] == "http://127.0.0.1:8086/v1"

    think_ok = think_switch_aliases(cfg, frozenset())
    assert "local-preset-swarm-voltron-r1" in think_ok
    assert "local-preset-swarm-voltron-r2" in think_ok

    rt = AgentRuntime.__new__(AgentRuntime)
    rt.config = cfg
    rt._local_concurrency = {"local-orchestrator": 4}
    rt._model_sems = {}
    assert rt._model_sem("local-preset-swarm-voltron")._value == 5
    assert rt._model_sem("local-preset-swarm-voltron-r1")._value == 5
    assert rt._model_sem("local-swarm")._value == 5


def test_taken_ports_ignores_dead_pids(tmp_path):
    """Stale server.json files left behind after a web restart (dead PIDs) must
    not reserve ports or block swarm replicas from reclaiming :8083/:8084."""
    import os

    from runtime import serving as S

    state_dir = tmp_path / "serve"
    # Dead PID (guaranteed non-existent large PID)
    S.write_server(state_dir, {"name": "stale-swarm", "port": 8083, "pid": 99999999})
    # Live PID (current process)
    S.write_server(state_dir, {"name": "live-swarm", "port": 8084, "pid": os.getpid()})
    assert S.taken_ports(state_dir) == {8084}


def test_swarm_fanout_defaults_to_tool_free_workers(monkeypatch):
    """strength='swarm' defaults to tools=[] when omitted (avoiding 32k tokens
    of tool schemas on small workers) while honoring explicit tools=[...]."""
    from unittest.mock import AsyncMock

    import tools.model.catalog as mc

    seen_tools: list = []

    async def fake_spawn(task, *, tools=None, model=None, name=None,
                         budget=None, **_kw):
        seen_tools.append(tools)
        return {"status": "ok", "answer": "ok", "run_id": name,
                "files_changed": []}

    monkeypatch.setattr(mc, "strength_plans", AsyncMock(return_value=[
        {"preset": "swarm-v", "alias": "local-swarm", "mode": "live",
         "target": "local-preset-swarm-v", "allround": False, "brain": False},
    ]))
    monkeypatch.setattr(mc, "live_swarm_replicas", AsyncMock(return_value=[
        {"idx": 0, "port": 8083, "target": "local-preset-swarm-v",
         "preset": "swarm-v"},
    ]))
    monkeypatch.setattr(mc, "live_strength_fallbacks", AsyncMock(return_value=[]))
    cfg = {"models": {"presets": {
        "swarm-v": {"alias": "local-swarm", "port": 8083, "strengths": ["swarm"],
                    "profile": {"concurrency": 5, "max_replicas": 2}},
    }}}
    ctx = ToolContext(request_id="t", is_admin=True, config=cfg,
                      budget=None, spawn=fake_spawn)

    # Omitted tools on strength="swarm" -> []
    r1 = asyncio.run(AgentFanout().execute(
        {"tasks": ["q1", "q2"], "strength": "swarm"}, ctx))
    assert r1.status == "ok"
    assert seen_tools == [[], []]

    # Explicit tools on strength="swarm" -> forwarded verbatim
    seen_tools.clear()
    r2 = asyncio.run(AgentFanout().execute(
        {"tasks": ["q1"], "strength": "swarm", "tools": ["fs.read"]}, ctx))
    assert r2.status == "ok"
    assert seen_tools == [["fs.read"]]


def test_fanout_tries_higher_ranked_cold_worker_before_live_peer(monkeypatch):
    from unittest.mock import AsyncMock

    from runtime.tool_base import ToolResult
    from tools.agent.fanout import _resolve_strength_targets
    from tools.model import catalog

    cold = {"alias": "local-best", "strengths": ["research"]}
    live = {"alias": "local-other", "strengths": ["research"]}
    ctx = ToolContext(request_id="r", budget=None, is_admin=True,
                      config={"models": {"presets": {"best": cold, "other": live}}})
    monkeypatch.setattr(catalog, "_live_routes", AsyncMock(return_value=[dict(live, preset="other")]))
    fit = AsyncMock(return_value=[])
    monkeypatch.setattr(catalog, "plan_eviction", fit)
    boot = AsyncMock(return_value=ToolResult(status="ok", result={}))
    monkeypatch.setattr(catalog.ModelUse, "execute", boot)
    result = asyncio.run(_resolve_strength_targets(ctx, "research"))
    assert result == ([("local-best", "best")], ["best"], None)
    fit.assert_awaited_once_with(ctx, cold, include_brain=True)
    boot.assert_awaited_once_with({"preset": "best", "swap": False}, ctx)
    fit.return_value = [{"slot": "brain"}]
    result = asyncio.run(_resolve_strength_targets(ctx, "research"))
    assert result == ([("local-other", "other")], [], None)
    assert boot.await_count == 1


def test_swarm_scales_preferred_preset_before_reusing_lower_ranked_model(monkeypatch):
    from unittest.mock import AsyncMock

    from tools.agent.fanout import _resolve_strength_targets
    from tools.model import catalog

    cfg = {"models": {"presets": {name: {"alias": "local-swarm", "strengths": ["swarm"]}
                                  for name in ("best", "old")}}}
    ctx = ToolContext(request_id="r", budget=None, is_admin=True, config=cfg)
    old = {"preset": "old", "alias": "local-swarm", "strengths": ["swarm"]}
    monkeypatch.setattr(catalog, "_live_routes", AsyncMock(return_value=[old]))

    async def replicas(config, name):
        return [{"idx": 0, "target": "old-worker"}] if name == "old" else []

    monkeypatch.setattr(catalog, "live_swarm_replicas", replicas)
    plan = AsyncMock(return_value=[{"preset": "best"}])
    monkeypatch.setattr(catalog, "plan_swarm_placements", plan)
    launch = AsyncMock(return_value={"preset": "best", "target": "best-worker", "port": 8103})
    monkeypatch.setattr(catalog, "launch_swarm_replica", launch)
    targets, started, err = asyncio.run(_resolve_strength_targets(ctx, "swarm", 3))
    assert targets == [("best-worker", "best")] and started and not err
    plan.return_value = []
    assert asyncio.run(_resolve_strength_targets(ctx, "swarm", 3)) == ([("old-worker", "old")], [], None)


def test_public_research_auto_swarm_uses_live_replicas_and_keeps_tool_scope(monkeypatch):
    from runtime import eval_privacy
    from tools.model import catalog

    policy = eval_privacy.Privacy(public=True, research=True,
                                 allowed=frozenset({"web.search", "web.fetch", "fs.write", "agent.spawn"}))
    monkeypatch.setattr(eval_privacy, "current", lambda: policy)
    calls = []
    replicas = [{"target": "local-preset-w"}, {"target": "local-preset-w-r1"}]

    async def plans(config, strength):
        assert strength == "swarm"
        return [{"mode": "cloud", "preset": "remote"}, {"mode": "swap", "preset": "w"}]

    async def ready(config, name):
        assert name == "w"
        return replicas

    async def spawn(task, **kwargs):
        calls.append(kwargs)
        return {"status": "ok", "answer": task, "research_dir": f"worker-{len(calls)}"}

    monkeypatch.setattr(catalog, "strength_plans", plans)
    monkeypatch.setattr(catalog, "live_swarm_replicas", ready)
    ctx = _ctx(spawn)
    ctx.config["models"] = {"presets": {"w": {"alias": "local-swarm"}}}
    result = asyncio.run(AgentFanout().execute({"tasks": ["a", "b", "c"]}, ctx))
    assert result.result["models"] == [r["target"] for r in replicas]
    assert [c["model"] for c in calls] == [replicas[i]["target"] for i in (0, 1, 0)]
    assert all(set(c["tools"]) == {"web.search", "web.fetch", "fs.write"} for c in calls)
    assert all(c["research_swarm"] for c in calls)
    assert result.result["children"][1]["research_dir"] == "worker-2"
    calls.clear()
    asyncio.run(AgentFanout().execute({"tasks": ["a", "b"], "tools": ["web.fetch"]}, ctx))
    assert all(c["tools"] == ["web.fetch"] for c in calls)
    replicas.clear()
    calls.clear()
    asyncio.run(AgentFanout().execute({"tasks": ["a", "b"]}, ctx))
    assert len(calls) == 2 and all(c["model"] is None for c in calls)
    assert all("research_swarm" not in c for c in calls)
    assert all(set(c["tools"]) == {"web.search", "web.fetch", "fs.write"} for c in calls)


def test_automatic_swarm_respects_explicit_routes_and_no_web(monkeypatch):
    from runtime import eval_privacy
    from tools.agent.fanout import _research_batch
    policy = eval_privacy.Privacy(public=True, research=True, allowed=frozenset({"web.search"}))
    monkeypatch.setattr(eval_privacy, "current", lambda: policy)
    for args, count, strength in [({"model": "brain"}, 2, ""), ({}, 2, "research"),
                                  ({"tools": []}, 2, ""), ({"tools": ["fs.read"]}, 2, ""),
                                  ({}, 1, "")]:
        assert asyncio.run(_research_batch(_ctx(None), args, count, strength)) == ([], args.get("tools"))


def test_public_swarm_authorized_once_and_only_verified_replicas_are_used(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from runtime import eval_privacy
    from tools.agent.fanout import _research_batch
    from tools.model import catalog

    policy = eval_privacy.Privacy(public=True, research=True, allowed=frozenset({"web.search"}))
    ctx = _ctx(None)
    ctx.owner = "_eval"
    ctx.work_root = policy.bind(tmp_path, {"tools_patch": {}, "config_patch": {}})
    ctx.config["models"] = {"presets": {"w": {"alias": "local-swarm", "preset": "w.conf"}}}
    monkeypatch.setattr(eval_privacy, "current", lambda: policy)
    monkeypatch.setattr(catalog, "strength_plans", AsyncMock(return_value=[{"mode": "swap", "preset": "w"}]))
    live = AsyncMock(return_value=[])
    plan = AsyncMock(return_value=[{"target": "local-preset-w"}])
    launch = AsyncMock(return_value={"target": "local-preset-w"})
    monkeypatch.setattr(catalog, "live_swarm_replicas", live)
    monkeypatch.setattr(catalog, "plan_swarm_placements", plan)
    monkeypatch.setattr(catalog, "launch_swarm_replica", launch)
    ctx.run_depth = 1
    assert not asyncio.run(_research_batch(ctx, {}, 2, ""))[0]
    ctx.run_depth = 0
    ctx.config["models"]["allowed_presets"] = ["brain"]
    assert not asyncio.run(_research_batch(ctx, {}, 2, ""))[0]
    plan.assert_not_called()
    ctx.config["models"]["allowed_presets"] = ["w"]
    started = []
    assert not asyncio.run(_research_batch(ctx, {}, 2, "", started))[0]
    assert started == ["local-preset-w"] and not ctx.is_admin
    assert not asyncio.run(_research_batch(ctx, {}, 2, ""))[0]
    launch.assert_awaited_once()
    live.return_value = [{"idx": 0, "target": "local-preset-w"}]
    assert asyncio.run(_research_batch(ctx, {}, 2, ""))[0] == [("local-preset-w", "w")]


def test_public_swarm_shares_brain_with_bounded_parallelism(monkeypatch):
    from unittest.mock import AsyncMock

    from runtime import eval_privacy
    from tools.model import catalog

    policy = eval_privacy.Privacy(public=True, research=True, allowed=frozenset({"web.search"}))
    monkeypatch.setattr(eval_privacy, "current", lambda: policy)
    calls = []
    active = peak = 0

    async def spawn(task, **kw):
        nonlocal active, peak
        calls.append(kw)
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0)
        active -= 1
        return {"status": "ok", "answer": task}

    ctx = _ctx(spawn)
    brain = {"alias": "local-orchestrator", "port": 8090, "served_id": "shared",
             "profile": {"concurrency": 2}}
    ctx.config.update(models={"slots": {"brain": "shared"}, "presets": {
        "shared": brain, "small": {"alias": "local-swarm", "port": 8091, "served_id": "small"}}},
        eval={"public_prefer_brain_swarm": True})
    monkeypatch.setattr(catalog, "strength_plans", AsyncMock(return_value=[{"mode": "live", "preset": "small"}]))
    probe = AsyncMock(return_value=["shared"])
    monkeypatch.setattr(catalog.S, "query_model_ids", probe)
    launch = AsyncMock()
    monkeypatch.setattr(catalog, "launch_swarm_replica", launch)
    result = asyncio.run(AgentFanout().execute({"tasks": list("abcde")}, ctx))
    assert result.result["succeeded"] == 5 and peak == 2
    assert all(c["research_swarm"] and c["model"] == "local-preset-shared" for c in calls)
    probe.return_value = ["small"]
    result = asyncio.run(AgentFanout().execute({"tasks": ["a", "b"]}, ctx))
    assert result.result["model"] == "local-preset-small"
    launch.assert_not_awaited()


def test_shared_swarm_order_and_scope(monkeypatch):
    from unittest.mock import AsyncMock

    from tools.agent.fanout import _swarm_plans
    from tools.model import catalog

    brain = {"alias": "local-orchestrator", "served_id": "q", "strengths": ["swarm"]}
    models = {"presets": {"q": brain, "v": {"alias": "local-swarm"}}, "slots": {"brain": "q"}}
    config = {"models": models}
    monkeypatch.setattr(catalog, "strength_plans", AsyncMock(return_value=[{"mode": "live", "preset": "v"}]))

    def order():
        return [p["preset"] for p in asyncio.run(_swarm_plans(config))]

    assert order() == ["q", "v"]
    models["routing_order"] = ["v", "q"]
    assert order() == ["v", "q"]
    for key, value in [("archived", True), ("remote_host", "remote"), ("served_id", "")]:
        brain[key] = value
        assert order() == ["v"]
        del brain[key]
    brain["served_id"] = "q"
    models["allowed_presets"] = ["v"]
    assert order() == ["v"]
    del models["allowed_presets"]
    brain["strengths"] = []
    config["eval"] = {"public_prefer_brain_swarm": True}
    assert order() == ["v"]
