"""model.list / model.use with static-port loading (works on a stateless LiteLLM):
serve onto a fixed port + rely on the static alias; detect wrong-model conflicts."""
import asyncio

import tools.model.catalog as M
from runtime.tool_base import ToolResult
from tools.model.catalog import ModelList, ModelUse, _served_matches

CATALOG = {
    "models": {"presets": {
        "brain":  {"preset": "/p/brain.conf", "alias": "local-orchestrator", "port": 8090, "gpu": "0", "served_id": "qwen3-30b-a3b", "vram_gib": 20},
        "brain2": {"preset": "/p/brain.conf", "alias": "local-orchestrator", "port": 8080, "gpu": "1", "served_id": "qwen3-30b-a3b", "vram_gib": 20},
        "specialist":  {"preset": "/p/specialist.conf", "alias": "local-specialist",         "port": 8080, "gpu": "1", "served_id": "ornith-1.0-35b", "vram_gib": 24},
        "vision": {"preset": "/p/vis.conf",   "alias": "local-vision",        "gpu": "1", "vram_gib": 22},  # no port -> dynamic
    }, "gpus": ["0", "1"], "default_posture": "parallel-brain"},
    "orchestrator": {"model": "local-orchestrator"}, "tools": {"serve": {}},
}


class _Ctx:
    def __init__(self): self.config = CATALOG


class _FakeServe:
    calls = []
    async def execute(self, args, ctx):
        _FakeServe.calls.append(args)
        res = {"state": "running", "port": args.get("port") or 8091}
        if args.get("register"):
            res["litellm_alias"] = args.get("alias")
        return ToolResult(status="ok", tool_name="serve.start", result=res)


def _wire(monkeypatch, live, free, servers=None):
    async def qmis(base, api_key=None):
        for port, sid in live.items():
            if f":{port}" in base:
                return [sid] if sid is not None else []
        return None
    async def qmi(base):
        ids = await qmis(base)
        return ids[0] if ids else None
    monkeypatch.setattr(M.S, "query_model_ids", qmis)
    monkeypatch.setattr(M.S, "query_model_id", qmi)
    monkeypatch.setattr(M.S, "gpu_free_gib", lambda ctx, g: free.get(str(g)))
    # After a stop the card reads as freed (+2 GiB) so _wait_freed returns
    # immediately instead of polling until its deadline.
    state = {"freed": False}

    def free_map(ctx, gs):
        bump = 2.0 if state["freed"] else 0.0
        return {str(g): (free.get(str(g)) + bump
                         if free.get(str(g)) is not None else None) for g in gs}
    monkeypatch.setattr(M.S, "gpus_free_gib", free_map)
    monkeypatch.setattr(M, "_cfg", lambda ctx: {"host": "127.0.0.1", "min_free_vram_gib": 1.0, "default_gpu": "1"})
    monkeypatch.setattr(M, "_state_dir", lambda ctx: "/sd")
    monkeypatch.setattr(M.S, "list_servers", lambda sd: servers or [])
    monkeypatch.setattr(M.S, "pid_alive", lambda pid: True)

    def stop_and_mark(e):
        state["freed"] = True
        return True
    monkeypatch.setattr(M.S, "stop_server", stop_and_mark)
    monkeypatch.setattr(M.S, "delete_server", lambda sd, n: None)
    monkeypatch.setattr(M, "_port_open", lambda port: False)
    monkeypatch.setattr(M, "ServeStart", _FakeServe)
    # isolate from the process-manager global — a web test that booted the
    # app earlier in the session may have left a real manager wired, and the
    # planner would suddenly see this box's actual slots
    monkeypatch.setattr("runtime.process_manager.CURRENT", None)
    M._live_slot_cache.clear()
    _FakeServe.calls = []
    return state


def _run(t, args=None): return asyncio.run(t.execute(args or {}, _Ctx()))


def test_served_matches():
    assert _served_matches("qwen3-30b-a3b", {"served_id": "qwen3-30b-a3b"})
    assert not _served_matches("ornith-1.0-35b", {"served_id": "qwen3-30b-a3b"})
    assert _served_matches("anything", {})           # no id -> trust static mapping


def test_served_match_ignores_backend_and_tensor_parallel_suffixes():
    """Two Saber TP2 presets are different models, not a fuzzy ID match."""
    assert not _served_matches(
        "ripple-65b-saber-tp2",
        {"served_id": "qwen38-flashnext-saber-tp2"})
    assert not _served_matches(
        "ripple-65b-saber-tp2", {"served_id": "occamy-fp8-saber-tp2"})
    assert _served_matches(
        "ripple-65b-saber-tp2", {"served_id": "ripple-65b-saber-tp2"})


def test_archived_presets_never_route_or_serve(monkeypatch):
    """Archived = shelved: tag routing skips it, model.use refuses it, and
    model.list marks it — the retired-model state that keeps a full catalog
    from confusing the switching logic (dict-order swap picks the FIRST
    tag holder, so a stale duplicate used to win)."""
    from tools.model.catalog import tagged_presets
    cat = {"models": {"presets": {
        "old": {"alias": "local-specialist", "strengths": ["coding"],
                "archived": True},
        "new": {"alias": "local-specialist", "strengths": ["coding"]},
        "brain": {"alias": "local-orchestrator", "strengths": []},
    }}}
    assert [t["preset"] for t in tagged_presets(cat, "coding")] == ["new"]

    _wire(monkeypatch, live={8090: "qwen3-30b-a3b"}, free={"0": 12, "1": 8})
    import copy
    archived_cat = copy.deepcopy(CATALOG)
    archived_cat["models"]["presets"]["specialist"]["archived"] = True
    ctx = _Ctx()
    ctx.config = archived_cat
    r = asyncio.run(ModelUse().execute({"preset": "specialist"}, ctx))
    assert r.status == "error" and "archived" in (r.error or "")
    assert not _FakeServe.calls
    r2 = asyncio.run(ModelList().execute({}, ctx))
    row = {x["preset"]: x for x in r2.result["presets"]}["specialist"]
    assert row["archived"] is True


def test_list_shows_live_and_mismatch(monkeypatch):
    _wire(monkeypatch, live={8090: "qwen3-30b-a3b", 8080: "ornith-1.0-35b"}, free={"0": 12, "1": 8})
    r = _run(ModelList())
    ps = {x["preset"]: x for x in r.result["presets"]}
    assert ps["brain"]["live"] and ps["brain"]["matches"]
    assert ps["specialist"]["live"] and ps["specialist"]["matches"]
    # :8080 is up but runs the specialist, not a brain — port responds, preset doesn't match
    assert ps["brain2"]["port_up"] and ps["brain2"]["live"] is False and ps["brain2"]["matches"] is False


def test_use_already_serving_no_launch(monkeypatch):
    _wire(monkeypatch, live={8090: "qwen3-30b-a3b"}, free={"0": 12, "1": 30})
    r = _run(ModelUse(), {"preset": "brain"})
    assert r.result["status"] == "already serving on :8090" and not _FakeServe.calls


def test_use_slot_busy_reports_conflict(monkeypatch):
    live = {8080: "qwen3-30b-a3b"}
    _wire(monkeypatch, live=live, free={"1": 30})       # brain2 sitting on :8080
    r = _run(ModelUse(), {"preset": "specialist"})
    assert r.result["status"] == "slot busy — different model" and not _FakeServe.calls
    assert "not managed by JayNet" in r.result["hint"]


def test_use_swap_stops_then_serves(monkeypatch):
    live = {8080: "qwen3-30b-a3b"}
    _wire(monkeypatch, live=live, free={"1": 30},
          servers=[{"port": 8080, "pid": 1, "name": "brain2", "litellm_alias": "local-orchestrator"}])
    # the stop actually frees the port (the base _wire fake leaves it answering)
    monkeypatch.setattr(M.S, "delete_server", lambda sd, n: live.pop(8080, None))
    _run(ModelUse(), {"preset": "specialist", "swap": True})
    assert len(_FakeServe.calls) == 1
    c = _FakeServe.calls[0]
    assert c["port"] == 8080 and c["register"] is False and c["preset"] == "/p/specialist.conf"


def test_use_serves_on_fixed_port_no_register(monkeypatch):
    _wire(monkeypatch, live={}, free={"1": 30})                          # nothing on :8080
    r = _run(ModelUse(), {"preset": "specialist"})
    c = _FakeServe.calls[0]
    assert c["port"] == 8080 and c["gpu"] == "1" and c["register"] is False
    assert r.result["alias"] == "local-specialist" and "static :8080" in r.result["note"]


def test_use_passes_the_resolved_binary_to_serve(monkeypatch):
    """model.use resolves the preset registry's binary and hands it to
    serve.start — file-mode launches otherwise fall back to the built-in
    default path and die on custom-build boxes (live: first dolphin swap)."""
    _wire(monkeypatch, live={}, free={"1": 30})
    monkeypatch.setattr(M, "_serve_binary", lambda ctx, p: "/opt/rocm/bin/llama-server")
    _run(ModelUse(), {"preset": "specialist"})
    assert _FakeServe.calls[0]["llama_bin"] == "/opt/rocm/bin/llama-server"


def test_use_omits_binary_for_launcher_default(monkeypatch):
    _wire(monkeypatch, live={}, free={"1": 30})
    monkeypatch.setattr(M, "_serve_binary", lambda ctx, p: "")
    _run(ModelUse(), {"preset": "specialist"})
    assert "llama_bin" not in _FakeServe.calls[0]


def test_use_vram_insufficient_reports(monkeypatch):
    _wire(monkeypatch, live={}, free={"1": 5})                           # can't fit a 24 GiB specialist
    r = _run(ModelUse(), {"preset": "specialist"})
    assert r.result["status"] == "not enough VRAM" and not _FakeServe.calls


def test_use_brain2_serves_parallel_instance(monkeypatch):
    _wire(monkeypatch, live={}, free={"1": 30})
    _run(ModelUse(), {"preset": "brain2"})
    c = _FakeServe.calls[0]
    assert c["port"] == 8080 and c["register"] is False and c["preset"] == "/p/brain.conf"


def test_dynamic_preset_registers_at_runtime(monkeypatch):
    _wire(monkeypatch, live={}, free={"1": 30})
    r = _run(ModelUse(), {"preset": "vision"})                  # no port -> dynamic path
    c = _FakeServe.calls[0]
    assert c["register"] is True and c["alias"] == "local-vision"
    assert r.result["alias"] == "local-vision"


def test_dynamic_already_loaded_fastpath_hits(monkeypatch):
    """The stored litellm_alias is the preset's alias (serve.start registers it
    under args['alias']), so a second model.use short-circuits instead of
    re-probing/re-serving."""
    _wire(monkeypatch, live={}, free={"1": 30},
          servers=[{"port": 8091, "pid": 1, "name": "vision", "gpu": "1",
                    "litellm_alias": "local-vision"}])
    r = _run(ModelUse(), {"preset": "vision"})
    assert r.result["status"] == "already loaded"
    assert r.result["alias"] == "local-vision"
    assert r.result["port"] == 8091 and not _FakeServe.calls


# ---- eviction planner: plan_eviction / evict_records / restore_evicted ------
class _FakePM:
    def __init__(self, names):
        self._names = names
        self.stopped = []
        self.started = []

    def names(self):
        return list(self._names)

    async def stop_one(self, name):
        self.stopped.append(name)
        return True

    async def start_one(self, name):
        self.started.append(name)
        return True


def _wire_stop(monkeypatch, servers, frees):
    """frees: iterable of per-call free maps ({card: gib}); first call is the
    before-snapshot, the rest are rechecks."""
    monkeypatch.setattr(M, "_state_dir", lambda ctx: "/sd")
    monkeypatch.setattr(M.S, "list_servers", lambda sd: servers)
    monkeypatch.setattr(M.S, "pid_alive", lambda pid: True)
    monkeypatch.setattr(M, "_port_open", lambda port: False)      # port closes at once
    it = iter(frees)
    monkeypatch.setattr(M.S, "gpus_free_gib",
                        lambda ctx, gs: next(it, {str(g): None for g in gs}))
    return {"stopped": [], "deleted": []}


def test_stop_serve_record_stops_and_waits_for_vram(monkeypatch):
    calls = _wire_stop(monkeypatch,
                       [{"port": 8080, "pid": 1, "name": "s1", "gpu": "1"}],
                       frees=[{"1": 10.0}, {"1": 20.0}])   # freed at 1st recheck
    monkeypatch.setattr(M.S, "stop_server",
                        lambda e: calls["stopped"].append(e["name"]) or True)
    monkeypatch.setattr(M.S, "delete_server",
                        lambda sd, n: calls["deleted"].append(n))
    ok = asyncio.run(M._stop_serve_record(_Ctx(), {"kind": "serve", "name": "s1",
                                                   "port": 8080}))
    assert ok is True
    assert calls == {"stopped": ["s1"], "deleted": ["s1"]}


def test_stop_serve_record_ignores_unmanaged_occupant(monkeypatch):
    calls = _wire_stop(monkeypatch, [], frees=[])           # nothing in the registry
    monkeypatch.setattr(M.S, "stop_server",
                        lambda e: calls["stopped"].append(e["name"]) or True)
    monkeypatch.setattr(M.S, "delete_server",
                        lambda sd, n: calls["deleted"].append(n))
    ok = asyncio.run(M._stop_serve_record(_Ctx(), {"kind": "serve", "name": "s1",
                                                   "port": 8080}))
    assert ok is False and calls == {"stopped": [], "deleted": []}


def test_plan_eviction_finds_port_and_gpu_occupants(monkeypatch):
    """The plan covers BOTH conflict kinds: the model on the target port and
    any managed slot sitting on a pinned GPU — even one living on another
    port (a brain spanning both cards). The brain slot is only included
    with include_brain=True."""
    import copy as _copy

    from runtime import process_manager
    cat = _copy.deepcopy(CATALOG)
    cat["models"]["presets"]["brain"]["gpu"] = "0,1"   # brain spans both cards
    cat["models"]["slots"] = {"brain": "brain", "specialist": "specialist"}

    class _BigCtx:
        config = cat

    monkeypatch.setattr(M, "_state_dir", lambda ctx: "/sd")
    monkeypatch.setattr(M.S, "list_servers", lambda sd: [
        {"port": 8080, "pid": 1, "name": "oldie", "gpu": "1",
         "model": "brain2", "litellm_alias": "local-orchestrator"}])
    monkeypatch.setattr(M.S, "pid_alive", lambda pid: True)
    monkeypatch.setattr(M, "_port_open", lambda port: False)
    # GPU conflict must actually fire under the fit-aware rule: 5 GiB free
    # can't fit the 24 GiB specialist alongside the 2-card brain.
    monkeypatch.setattr(M.S, "gpus_free_gib",
                        lambda ctx, gs: {str(g): 5.0 for g in gs})
    async def _no_models(base, api_key=None):
        return None
    monkeypatch.setattr(M.S, "query_model_ids", _no_models)
    pm = _FakePM(["brain", "specialist"])
    monkeypatch.setattr(process_manager, "CURRENT", pm)
    M._live_slot_cache.clear()

    target = cat["models"]["presets"]["specialist"]    # port 8080, gpu "1"
    # without include_brain: port occupant + specialist slot, brain spared
    plan = asyncio.run(M.plan_eviction(_BigCtx(), target))
    kinds = {(r["kind"], r.get("slot") or r.get("name")) for r in plan}
    assert ("serve", "oldie") in kinds and ("slot", "specialist") in kinds
    assert ("slot", "brain") not in kinds
    # with include_brain: the 2-card brain is evicted too
    M._live_slot_cache.clear()
    plan = asyncio.run(
        M.plan_eviction(_BigCtx(), target, include_brain=True))
    assert ("slot", "brain") in {(r["kind"], r.get("slot")) for r in plan}
    monkeypatch.setattr(process_manager, "CURRENT", None)


def test_live_slot_prefers_assigned_over_archived_twin(monkeypatch):
    """Two presets share port + served_id (the archived predecessor and its
    replacement) — the probe must map the slot to its ASSIGNED preset, not
    the archived one, or a swap restore tries to reload the archived preset
    and fails (live 2026-10-21: qwen38-radiance measure restore)."""
    cat = {"models": {
        "presets": {
            "old-rad": {"preset": "", "port": 8079, "gpu": "1",
                        "served_id": "qwen35", "archived": True},
            "new-rad": {"preset": "", "port": 8079, "gpu": "1",
                        "served_id": "qwen35"},
        },
        "slots": {"specialist": "new-rad"}}}

    async def _ids(base, api_key=None):
        return ["qwen35"]
    monkeypatch.setattr(M.S, "query_model_ids", _ids)
    M._live_slot_cache.clear()
    r = asyncio.run(M.live_slot(cat, slot="specialist"))
    assert r["preset"] == "new-rad"


def test_live_slot_does_not_cache_loading_failure(monkeypatch):
    """A model still loading during a swap must be probed again immediately,
    not hidden behind a 120-second cached None."""
    cat = {"models": {
        "presets": {"new": {"port": 8079, "gpu": "1", "served_id": "new"}},
        "slots": {"specialist": "new"}}}
    answers = iter([[], ["new"]])
    calls = []

    async def _ids(base, api_key=None):
        calls.append(base)
        return next(answers)

    monkeypatch.setattr(M.S, "query_model_ids", _ids)
    M._live_slot_cache.clear()
    assert asyncio.run(M.live_slot(cat, slot="specialist")) is None
    hit = asyncio.run(M.live_slot(cat, slot="specialist"))
    assert hit["preset"] == "new"
    assert len(calls) == 2


def test_plan_eviction_skips_remote_slots(monkeypatch):
    import copy as _copy

    from runtime import process_manager
    cat = _copy.deepcopy(CATALOG)
    cat["models"]["presets"]["attic"] = {
        "preset": "", "alias": "local-attic", "port": 8085,
        "remote_host": "192.168.1.50", "served_id": "qwen-attic"}
    cat["models"]["slots"] = {"specialist2": "attic"}

    class _RCtx:
        config = cat

    monkeypatch.setattr(M, "_state_dir", lambda ctx: "/sd")
    monkeypatch.setattr(M.S, "list_servers", lambda sd: [])
    monkeypatch.setattr(M, "_port_open", lambda port: False)
    pm = _FakePM(["specialist2"])
    monkeypatch.setattr(process_manager, "CURRENT", pm)
    M._live_slot_cache.clear()
    target = dict(cat["models"]["presets"]["specialist"], port=8085)
    plan = asyncio.run(M.plan_eviction(_RCtx(), target))
    assert plan == []            # remote slots are never stopped from here
    monkeypatch.setattr(process_manager, "CURRENT", None)


def test_use_swap_stops_process_manager_occupant(monkeypatch):
    """Live evidence: the specialist slot's server is boot-posture managed, so
    serve's registry is empty and swap used to report 'slot busy' — no swap
    ever happened. Now the manager path stops it (auto-restart disarmed)."""
    live = {8080: "qwen3-30b-a3b"}
    state = _wire(monkeypatch, live=live, free={"1": 30}, servers=[])
    from runtime import process_manager
    pm = _FakePM(["specialist"])

    async def stop_one(name):
        live.pop(8080, None)                 # the stopped server goes quiet
        state["freed"] = True                # …and the VRAM reads as released
        return await _FakePM.stop_one(pm, name)
    pm.stop_one = stop_one
    monkeypatch.setattr(process_manager, "CURRENT", pm)
    r = _run(ModelUse(), {"preset": "specialist", "swap": True})
    assert pm.stopped == ["specialist"]
    assert len(_FakeServe.calls) == 1
    assert _FakeServe.calls[0]["port"] == 8080
    assert [e["slot"] for e in r.result["evicted"]] == ["specialist"]
    monkeypatch.setattr(process_manager, "CURRENT", None)


def test_use_hardware_busy_lists_occupants(monkeypatch):
    """No swap → the conflict names the GPU/port occupants, not just the port."""
    _wire(monkeypatch, live={8080: "qwen3-30b-a3b"}, free={"1": 30}, servers=[])
    from runtime import process_manager
    pm = _FakePM(["specialist"])
    monkeypatch.setattr(process_manager, "CURRENT", pm)
    r = _run(ModelUse(), {"preset": "specialist"})
    assert r.result["status"] == "hardware busy"
    assert "specialist" in r.result["occupants"] and not _FakeServe.calls
    monkeypatch.setattr(process_manager, "CURRENT", None)


def test_use_failed_boot_restores_evicted_slot(monkeypatch):
    """Live 2026-10-20: the swap target OOM'd at model load (its GPU held by
    an unmanaged server), ServeStart returned error, and the eviction was
    never rolled back — the error path dropped the evicted list, so the
    delegate's swap-back never ran and the slot stayed down. ModelUse now
    restores the eviction itself before returning the error."""
    live = {8080: "mystery-model"}           # matches no preset → slot record preset=None
    state = _wire(monkeypatch, live=live, free={"1": 30}, servers=[])
    from runtime import process_manager
    pm = _FakePM(["specialist"])

    async def stop_one(name):
        live.pop(8080, None)                 # the stopped server goes quiet
        state["freed"] = True                # …and the VRAM reads as released
        return await _FakePM.stop_one(pm, name)
    pm.stop_one = stop_one

    async def start_one(name):
        live[8080] = "ornith-1.0-35b"        # the restored slot answers again
        return await _FakePM.start_one(pm, name)
    pm.start_one = start_one
    monkeypatch.setattr(process_manager, "CURRENT", pm)

    class _FailServe:
        async def execute(self, args, ctx):
            return ToolResult(status="error", tool_name="serve.start",
                              result=None,
                              error="llama-server died at model load")
    monkeypatch.setattr(M, "ServeStart", _FailServe)

    r = _run(ModelUse(), {"preset": "specialist", "swap": True})
    assert r.status == "error"
    assert pm.stopped == ["specialist"]      # evicted…
    assert pm.started == ["specialist"]      # …and rolled back by ModelUse itself
    assert "restored specialist" in (r.result or {}).get("restore", "")
    monkeypatch.setattr(process_manager, "CURRENT", None)


def _brain_spanning_ctx(monkeypatch):
    """Catalog whose brain occupies both cards; a pm managing only 'brain'."""
    import copy as _copy

    from runtime import process_manager
    cat = _copy.deepcopy(CATALOG)
    cat["models"]["presets"]["brain"]["gpu"] = "0,1"

    class _BCtx:
        config = cat
    pm = _FakePM(["brain"])
    monkeypatch.setattr(process_manager, "CURRENT", pm)
    return _BCtx, pm


def test_include_brain_arg_is_inert_for_model_calls(monkeypatch):
    """Audit #17 B1: a model-facing include_brain:true must NOT evict the
    brain — the schema no longer carries the flag and execute only honors it
    with the internal ctx._allow_brain_evict set (specialist.delegate's swap-back
    path). A prompt-injected call leaves the brain running."""
    _wire(monkeypatch, live={}, free={"1": 30})
    BCtx, pm = _brain_spanning_ctx(monkeypatch)
    r = asyncio.run(ModelUse().execute(
        {"preset": "specialist", "swap": True, "include_brain": True}, BCtx()))
    assert pm.stopped == []                       # brain untouched
    assert len(_FakeServe.calls) == 1             # …and the load proceeded
    assert r.result["evicted"] == []


def test_include_brain_honored_with_internal_ctx_flag(monkeypatch):
    """The same call WITH ctx._allow_brain_evict (delegate's restore-covered
    path) DOES evict the 2-card brain to free GPU 1. Fit-aware setup: the
    specialist's 6 GiB share can't fit alongside (6.5 free < 6+1 floor), so
    the GPU overlap is a genuine conflict — and after the eviction the
    freed card takes the load."""
    import copy as _copy

    from runtime import process_manager
    cat = _copy.deepcopy(CATALOG)
    cat["models"]["presets"]["specialist"]["vram_gib"] = 6
    cat["models"]["presets"]["brain"]["gpu"] = "0,1"

    class _SmallCtx:
        config = cat
    state = _wire(monkeypatch, live={}, free={"1": 6.5})
    pm = _FakePM(["brain"])
    monkeypatch.setattr(process_manager, "CURRENT", pm)
    _orig_stop = pm.stop_one

    async def stop_and_free(name):
        state["freed"] = True      # the evicted brain's VRAM reads as released
        return await _orig_stop(name)
    pm.stop_one = stop_and_free
    ctx = _SmallCtx()
    ctx._allow_brain_evict = True
    r = asyncio.run(ModelUse().execute(
        {"preset": "specialist", "swap": True, "include_brain": True}, ctx))
    assert pm.stopped == ["brain"]
    assert [e["slot"] for e in r.result["evicted"]] == ["brain"]


def test_restore_evicted_slot_goes_through_the_manager(monkeypatch):
    """Swap-back: a boot-posture slot restarts via start_one (auto-restart
    re-arms), and the restore waits until its own model answers."""
    _wire(monkeypatch, live={8080: "ornith-1.0-35b"}, free={"1": 30})
    from runtime import process_manager
    pm = _FakePM(["specialist"])
    monkeypatch.setattr(process_manager, "CURRENT", pm)
    notes = asyncio.run(M.restore_evicted(
        _Ctx(), [{"kind": "slot", "slot": "specialist",
                  "preset": "specialist", "port": 8080}]))
    assert pm.started == ["specialist"]
    assert notes and "restored specialist" in notes[0]
    monkeypatch.setattr(process_manager, "CURRENT", None)


def test_restore_evicted_slot_clears_the_swap_in_first(monkeypatch):
    """Regression (2026-10-22): a delegate swap evicted the full-box brain
    and parked its swap-in (serve-registry, BOTH cards) — the swap-in is not
    in the eviction records, so the slot restore booted the brain straight
    into occupied VRAM: radiance budgeted 1.5 GiB, died, and the manager's
    auto-restart crash-looped 20×. The slot fast path must evict the
    swap-in BEFORE start_one."""
    cfg = {"models": {"presets": {
                          # full-box brain, no measured/vram_gib → the planner
                          # treats any GPU overlap as a conflict (conservative)
                          "brain": {"preset": "/p/swift.conf", "port": 8090,
                                    "gpu": "0,1", "served_id": "swift15"}},
                      "slots": {"brain": "brain"}},
           "orchestrator": {"model": "local-orchestrator"},
           "tools": {"serve": {}}}

    class _C:
        config = cfg

    order = []
    _wire(monkeypatch, live={8090: "swift15"}, free={"0": 30, "1": 30},
          servers=[{"port": 8097, "pid": 1, "name": "swap-in",
                    "gpu": "0,1", "model": "turbo-coder"}])
    monkeypatch.setattr(M.S, "stop_server",
                        lambda e: order.append(f"stop:{e['name']}") or True)
    from runtime import process_manager

    class _PM(_FakePM):
        async def start_one(self, name):
            order.append(f"start:{name}")
            return True

    pm = _PM(["brain"])
    monkeypatch.setattr(process_manager, "CURRENT", pm)

    async def _fast_wait(*_a, **_kw):
        return None
    monkeypatch.setattr(M, "_wait_freed", _fast_wait)
    monkeypatch.setattr(M.asyncio, "sleep", _fast_wait)
    notes = asyncio.run(M.restore_evicted(
        _C(), [{"kind": "slot", "slot": "brain", "preset": "brain",
                "port": 8090}]))
    assert order == ["stop:swap-in", "start:brain"]
    assert notes and "restored brain" in notes[0]
    monkeypatch.setattr(process_manager, "CURRENT", None)


def test_restore_evicted_serve_preset_re_serves(monkeypatch):
    """A serve-registry eviction (a model.use-loaded model) comes back via
    model.use on its own preset."""
    _wire(monkeypatch, live={}, free={"1": 30})
    from runtime import process_manager
    monkeypatch.setattr(process_manager, "CURRENT", None)
    notes = asyncio.run(M.restore_evicted(
        _Ctx(), [{"kind": "serve", "name": "specialist", "preset": "specialist",
                  "gpu": "1", "port": 8080, "alias": "local-specialist"}]))
    assert _FakeServe.calls and _FakeServe.calls[0]["port"] == 8080
    assert notes == ["restored specialist"]


def test_restore_evicted_custom_server_is_manual(monkeypatch):
    _wire(monkeypatch, live={}, free={"1": 30})
    notes = asyncio.run(M.restore_evicted(
        _Ctx(), [{"kind": "serve", "name": "scratch", "preset": "custom",
                  "gpu": "1", "port": 8099, "alias": None}]))
    assert not _FakeServe.calls
    assert "restart it manually" in notes[0]


# ---- remote (LAN) presets: probe-only, never launched -------------------------
import copy

REMOTE_CATALOG = copy.deepcopy(CATALOG)
REMOTE_CATALOG["models"]["presets"]["attic"] = {
    "preset": "", "alias": "local-attic", "port": 8085,
    "remote_host": "192.168.1.50", "served_id": "qwen-attic"}


class _RemoteCtx:
    def __init__(self): self.config = REMOTE_CATALOG


def _run_remote(t, args=None): return asyncio.run(t.execute(args or {}, _RemoteCtx()))


def test_remote_use_already_serving_no_launch(monkeypatch):
    _wire(monkeypatch, live={8085: "qwen-attic"}, free={"0": 12, "1": 30})
    r = _run_remote(ModelUse(), {"preset": "attic"})
    assert r.result["status"] == "already serving on http://192.168.1.50:8085"
    assert r.result["served_model_id"] == "qwen-attic" and not _FakeServe.calls


def test_remote_use_unreachable_reports_not_launches(monkeypatch):
    _wire(monkeypatch, live={}, free={"0": 12, "1": 30})
    r = _run_remote(ModelUse(), {"preset": "attic"})
    assert r.result["status"] == "unreachable" and not _FakeServe.calls
    assert "192.168.1.50" in r.result["hint"]
    assert "never launches" in r.result["hint"]


def test_remote_use_mismatch_no_swap_possible(monkeypatch):
    _wire(monkeypatch, live={8085: "some-other-model"}, free={"1": 30})
    r = _run_remote(ModelUse(), {"preset": "attic", "swap": True})
    assert r.result["status"] == "slot busy — different model"
    assert "never stops remote servers" in r.result["hint"]
    assert not _FakeServe.calls     # swap:true must not touch a remote box


def test_remote_list_probes_remote_host(monkeypatch):
    probed = []

    async def qmis(base, api_key=None):
        probed.append(base)
        return ["qwen-attic"] if "192.168.1.50" in base else None
    monkeypatch.setattr(M.S, "query_model_ids", qmis)
    monkeypatch.setattr(M.S, "gpu_free_gib", lambda ctx, g: 30.0)
    monkeypatch.setattr(M, "_cfg", lambda ctx: {"host": "127.0.0.1"})
    r = _run_remote(ModelList())
    row = [x for x in r.result["presets"] if x["preset"] == "attic"][0]
    assert row["remote_host"] == "192.168.1.50"
    assert row["live"] and row["port_up"]
    assert any("192.168.1.50:8085" in b for b in probed)


def test_remote_multi_model_server_matches_served_id():
    # vLLM/Ollama list several models per server — the preset must match its
    # own served_id anywhere in the list, not just data[0].
    p = {"served_id": "qwen3-4b"}
    assert M._match_served(["llama3.1:8b", "qwen3-4b"], p) == "qwen3-4b"
    assert M._match_served(["llama3.1:8b"], p) is None
    assert M._match_served(None, p) is None
    assert M._match_served([], p) is None


def test_remote_use_auth_required_reported(monkeypatch):
    """A keyed endpoint (401/403) is reported as such, not as 'serving nothing'."""
    async def qmis(base, api_key=None):
        raise M.S.EndpointAuth(f"{base} requires an API key (HTTP 401)")
    monkeypatch.setattr(M.S, "query_model_ids", qmis)
    monkeypatch.setattr(M.S, "gpu_free_gib", lambda ctx, g: 30.0)
    r = _run_remote(ModelUse(), {"preset": "attic"})
    assert r.result["status"] == "authentication required"
    assert "api_key_env" in r.result["hint"] and not _FakeServe.calls


def test_remote_list_marks_keyed_endpoint(monkeypatch):
    async def qmis(base, api_key=None):
        raise M.S.EndpointAuth("key")
    monkeypatch.setattr(M.S, "query_model_ids", qmis)
    monkeypatch.setattr(M.S, "gpu_free_gib", lambda ctx, g: 30.0)
    monkeypatch.setattr(M, "_cfg", lambda ctx: {"host": "127.0.0.1"})
    r = _run_remote(ModelList())
    row = [x for x in r.result["presets"] if x["preset"] == "attic"][0]
    assert row["port_up"] and not row["live"]
    assert row["serving"] == "(requires an API key)"


def test_serving_query_model_ids_auth_mapping(monkeypatch):
    """401/403 from /v1/models raises EndpointAuth (not 'zero models')."""
    from runtime import serving as S

    class _Resp:
        def __init__(self, code, body): self.status_code, self._b = code, body
        def json(self): return self._b

    class _Client:
        def __init__(self, resp): self._r = resp
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, headers=None): return self._r

    for code in (401, 403):
        monkeypatch.setattr(S.httpx, "AsyncClient",
                            lambda *a, _c=code, **k: _Client(_Resp(_c, {"error": {}})))
        try:
            asyncio.run(S.query_model_ids("http://box:1"))
            assert False, "expected EndpointAuth"
        except S.EndpointAuth:
            pass
    # a normal OpenAI-shaped reply still yields the ids
    monkeypatch.setattr(S.httpx, "AsyncClient",
                        lambda *a, **k: _Client(_Resp(200, {"data": [{"id": "m1"}]})))
    assert asyncio.run(S.query_model_ids("http://box:1")) == ["m1"]


def test_serving_query_model_ids_legacy_llama_shape(monkeypatch):
    """Some llama.cpp builds serve /v1/models in the legacy shape
    {"models": [{"name"/"model": …}]} — readiness must still see the model
    (live find 2026-10-05: model.measure's ready-wait never fired on b11384)."""
    from runtime import serving as S

    class _Resp:
        status_code = 200
        def __init__(self, body): self._b = body
        def json(self): return self._b

    class _Client:
        def __init__(self, resp): self._r = resp
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, headers=None): return self._r

    legacy = {"models": [{"name": "m-legacy", "model": "m-legacy",
                          "capabilities": ["completion"]}]}
    monkeypatch.setattr(S.httpx, "AsyncClient",
                        lambda *a, **k: _Client(_Resp(legacy)))
    assert asyncio.run(S.query_model_ids("http://box:1")) == ["m-legacy"]
    assert asyncio.run(S.query_model_id("http://box:1")) == "m-legacy"
    # id key wins when present in the legacy list
    monkeypatch.setattr(S.httpx, "AsyncClient",
                        lambda *a, **k: _Client(_Resp({"models": [{"id": "m2"}]})))
    assert asyncio.run(S.query_model_ids("http://box:1")) == ["m2"]
    # an unrecognised body is None, not a crash
    monkeypatch.setattr(S.httpx, "AsyncClient",
                        lambda *a, **k: _Client(_Resp({"nope": []})))
    assert asyncio.run(S.query_model_ids("http://box:1")) is None


# ---- keyed adopted endpoints (api_key_env) -----------------------------------

KEYED_CATALOG = copy.deepcopy(REMOTE_CATALOG)
KEYED_CATALOG["models"]["presets"]["attic"] = dict(
    REMOTE_CATALOG["models"]["presets"]["attic"], api_key_env="ATTIC_BOX_KEY")


class _KeyedCtx:
    def __init__(self): self.config = KEYED_CATALOG


def test_serving_query_model_ids_sends_bearer(monkeypatch):
    """api_key= goes out as an Authorization header on /v1/models."""
    from runtime import serving as S
    seen = {}

    class _Resp:
        status_code = 200
        def json(self): return {"data": [{"id": "m1"}]}

    class _Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, headers=None):
            seen.update(headers or {})
            return _Resp()

    monkeypatch.setattr(S.httpx, "AsyncClient", lambda *a, **k: _Client())
    assert asyncio.run(S.query_model_ids("http://box:1", api_key="sk-x")) == ["m1"]
    assert seen == {"Authorization": "Bearer sk-x"}


def test_remote_use_keyed_endpoint_passes_key(monkeypatch):
    """A preset with api_key_env probes with the resolved env value."""
    seen = {}

    async def qmis(base, api_key=None):
        seen["key"] = api_key
        return ["qwen-attic"]
    monkeypatch.setattr(M.S, "query_model_ids", qmis)
    monkeypatch.setattr(M.S, "gpu_free_gib", lambda ctx, g: 30.0)
    monkeypatch.setenv("ATTIC_BOX_KEY", "sk-attic")
    r = asyncio.run(ModelUse().execute({"preset": "attic"}, _KeyedCtx()))
    assert seen["key"] == "sk-attic"
    assert r.result["status"] == "already serving on http://192.168.1.50:8085"


def test_remote_use_keyed_endpoint_key_rejected(monkeypatch):
    """401 with a key configured → 'check the key', not 'set api_key_env'."""
    async def qmis(base, api_key=None):
        raise M.S.EndpointAuth("nope")
    monkeypatch.setattr(M.S, "query_model_ids", qmis)
    monkeypatch.setattr(M.S, "gpu_free_gib", lambda ctx, g: 30.0)
    monkeypatch.setenv("ATTIC_BOX_KEY", "sk-wrong")
    r = asyncio.run(ModelUse().execute({"preset": "attic"}, _KeyedCtx()))
    assert r.result["status"] == "authentication required"
    assert "ATTIC_BOX_KEY" in r.result["hint"] and "rejected" in r.result["hint"]


def test_remote_list_key_rejected_marker(monkeypatch):
    async def qmis(base, api_key=None):
        raise M.S.EndpointAuth("nope")
    monkeypatch.setattr(M.S, "query_model_ids", qmis)
    monkeypatch.setattr(M.S, "gpu_free_gib", lambda ctx, g: 30.0)
    monkeypatch.setattr(M, "_cfg", lambda ctx: {"host": "127.0.0.1"})
    monkeypatch.setenv("ATTIC_BOX_KEY", "sk-wrong")
    r = asyncio.run(ModelList().execute({}, _KeyedCtx()))
    row = [x for x in r.result["presets"] if x["preset"] == "attic"][0]
    assert row["serving"] == "(API key rejected — check api_key_env)"


# ---- fit-aware scheduling (preset-measured scheduling, 2026-10-05) -----------

def _conf(tmp_path, ctx_size=32768):
    f = tmp_path / f"m{ctx_size}.conf"
    f.write_text(f"CTX_SIZE={ctx_size}\n")
    return str(f)


def test_need_shares_estimate_split_even(tmp_path):
    p = {"gpu": "0,1", "vram_gib": 20, "preset": _conf(tmp_path)}
    assert M.need_shares(_Ctx(), p) == {"0": 10.0, "1": 10.0}


def test_need_shares_measured_current_wins(tmp_path):
    """A CURRENT measured record (same ctx + same pinning) beats the
    vram_gib hand estimate — per-card truth, not the even split."""
    p = {"gpu": "1", "vram_gib": 10, "preset": _conf(tmp_path, 32768),
         "measured": {"ctx": 32768, "gpu": "1", "vram_gib": {"1": 12.4}}}
    assert M.need_shares(_Ctx(), p) == {"1": 12.4}


def test_need_shares_stale_ctx_and_gpu_fall_back(tmp_path):
    """A preset edited since the measurement (ctx bump, re-pin) falls
    through to the estimate — the recorded numbers no longer describe it."""
    p = {"gpu": "1", "vram_gib": 10, "preset": _conf(tmp_path, 65536),
         "measured": {"ctx": 32768, "gpu": "1", "vram_gib": {"1": 99.0}}}
    assert M.need_shares(_Ctx(), p) == {"1": 10.0}        # ctx edited since
    p2 = dict(p, preset=_conf(tmp_path, 32768))
    p2["measured"] = {"ctx": 32768, "gpu": "0", "vram_gib": {"0": 99.0}}
    assert M.need_shares(_Ctx(), p2) == {"1": 10.0}       # re-pinned since


def test_measured_stale_badge(tmp_path):
    """The UI badge mirrors the planner exactly: a record need_shares would
    ignore (ctx/GPU edited since) is stale; no record at all is just
    unmeasured, not stale."""
    cur = {"gpu": "1", "preset": _conf(tmp_path, 32768),
           "measured": {"ctx": 32768, "gpu": "1", "vram_gib": {"1": 12.4}}}
    assert M.measured_stale(cur) is False
    assert M.measured_stale(dict(cur, preset=_conf(tmp_path, 65536))) is True
    repinned = dict(cur, measured={"ctx": 32768, "gpu": "0",
                                   "vram_gib": {"0": 1.0}})
    assert M.measured_stale(repinned) is True
    assert M.measured_stale({"gpu": "1", "preset": _conf(tmp_path)}) is False
    assert M.measured_stale({"measured": "junk"}) is False


def test_need_shares_unknown_is_none(tmp_path):
    assert M.need_shares(_Ctx(), {"gpu": "1",
                                  "preset": _conf(tmp_path)}) is None
    assert M.need_shares(_Ctx(), {"gpu": "",                                  "preset": _conf(tmp_path)}) is None


def test_measured_binary_switch_stales(tmp_path):
    """Switching the preset's binary (llama ↔ vllm ↔ radiance) changes the
    footprint at the same ctx/gpu — a record taken under another binary
    falls through to the estimate. Records predating the identity keys (no
    preset_binary) are grandfathered: compared only when present."""
    p = {"gpu": "1", "vram_gib": 10, "binary": "llama-rocm",
         "preset": _conf(tmp_path, 32768),
         "measured": {"ctx": 32768, "gpu": "1", "vram_gib": {"1": 12.4},
                      "server": "radiance", "preset_binary": "radiance-b"}}
    assert M.need_shares(_Ctx(), p) == {"1": 10.0}    # binary edited since
    assert M.measured_stale(p) is True
    same = dict(p, binary="radiance-b")
    assert M.need_shares(_Ctx(), same) == {"1": 12.4}
    assert M.measured_stale(same) is False
    legacy = dict(p, measured={"ctx": 32768, "gpu": "1",
                               "vram_gib": {"1": 12.4}})
    assert M.need_shares(_Ctx(), legacy) == {"1": 12.4}   # grandfathered


FIT_CATALOG = {"models": {
    "presets": {
        "coder": {"preset": "", "alias": "local-specialist", "port": 8080,
                  "gpu": "1", "vram_gib": 10},
        "big": {"preset": "", "alias": "local-big", "port": 8090,
                "gpu": "1", "vram_gib": 20},
        "embed": {"preset": "", "port": 8095, "gpu": "", "vram_gib": 0},
    },
    "gpus": ["0", "1"],
    "slots": {"specialist": "coder", "embed": "embed"},
}, "tools": {"serve": {}}}


class _FitCtx:
    def __init__(self, cat=FIT_CATALOG):
        self.config = cat


def _wire_plan(monkeypatch, cat, *, slots, memavail=None):
    from runtime import process_manager
    monkeypatch.setattr(M, "_state_dir", lambda ctx: "/sd")
    monkeypatch.setattr(M.S, "list_servers", lambda sd: [])
    monkeypatch.setattr(M.S, "pid_alive", lambda pid: True)
    monkeypatch.setattr(M, "_port_open", lambda port: False)
    monkeypatch.setattr(M, "_cfg", lambda ctx: {
        "host": "127.0.0.1", "min_free_vram_gib": 1.0})

    async def _no_models(base, api_key=None):
        return None
    monkeypatch.setattr(M.S, "query_model_ids", _no_models)
    pm = _FakePM(list(slots))
    monkeypatch.setattr(process_manager, "CURRENT", pm)
    if memavail is not None:
        monkeypatch.setattr(M, "_mem_available_gib", lambda: memavail)
    M._live_slot_cache.clear()
    return pm


def test_fit_alongside_loads_without_swap(monkeypatch):
    """The headlining change: a co-tenant on the pinned GPU with enough
    free VRAM is NOT a conflict — the load proceeds, nothing evicted."""
    _wire(monkeypatch, live={}, free={"1": 25}, servers=[])
    from runtime import process_manager
    pm = _FakePM(["specialist"])
    monkeypatch.setattr(process_manager, "CURRENT", pm)
    r = asyncio.run(ModelUse().execute({"preset": "big"}, _FitCtx()))
    assert r.status == "ok" and r.result["status"] != "hardware busy"
    assert len(_FakeServe.calls) == 1 and _FakeServe.calls[0]["port"] == 8090
    assert r.result["evicted"] == [] and pm.stopped == []
    monkeypatch.setattr(process_manager, "CURRENT", None)


def test_fit_shortfall_reports_doesnt_fit(monkeypatch):
    """One card short → the co-tenant IS a conflict, and the hint says
    'doesn't fit', not the old flat 'hardware busy' message."""
    _wire(monkeypatch, live={}, free={"1": 10}, servers=[])
    from runtime import process_manager
    pm = _FakePM(["specialist"])
    monkeypatch.setattr(process_manager, "CURRENT", pm)
    r = asyncio.run(ModelUse().execute({"preset": "big"}, _FitCtx()))
    assert r.result["status"] == "hardware busy"
    assert "specialist" in r.result["occupants"]
    assert "doesn't fit ALONGSIDE" in r.result["hint"]
    assert not _FakeServe.calls
    monkeypatch.setattr(process_manager, "CURRENT", None)


def test_port_conflict_listed_even_when_vram_fits(monkeypatch):
    """Two servers can't share a port — a port holder is always a conflict,
    however much VRAM is free."""
    _wire_plan(monkeypatch, FIT_CATALOG, slots=("specialist",))
    monkeypatch.setattr(M.S, "gpus_free_gib",
                        lambda ctx, gs: {str(g): 50.0 for g in gs})
    target = dict(FIT_CATALOG["models"]["presets"]["big"], port=8080)
    plan = asyncio.run(M.plan_eviction(_FitCtx(), target))
    assert [r.get("slot") for r in plan] == ["specialist"]


def test_unknown_shares_stays_conservative(monkeypatch):
    """No measured record and no estimate → today's flat rule: any GPU
    overlap conflicts, however much is free."""
    _wire_plan(monkeypatch, FIT_CATALOG, slots=("specialist",))
    monkeypatch.setattr(M.S, "gpus_free_gib",
                        lambda ctx, gs: {str(g): 50.0 for g in gs})
    target = {"preset": "", "alias": "local-x", "port": 8090, "gpu": "1"}
    plan = asyncio.run(M.plan_eviction(_FitCtx(), target))
    assert [r.get("slot") for r in plan] == ["specialist"]


def test_cpu_preset_ram_fit_both_ways(monkeypatch):
    """CPU presets play the same game on RAM: with a current measured
    ram_gib, CPU co-tenants only conflict when MemAvailable can't fit the
    newcomer plus the models.min_free_ram_gib floor."""
    import copy as _copy
    cat = _copy.deepcopy(FIT_CATALOG)
    cat["models"]["presets"]["embed2"] = {
        "preset": "", "port": 8097, "gpu": "",
        "measured": {"ctx": None, "gpu": "", "ram_gib": 5.0,
                     "vram_gib": {}, "total_vram_gib": 0.0, "probe": "ok"}}
    target = cat["models"]["presets"]["embed2"]
    # fits: 20 GiB available ≥ 5 + 2 → the CPU co-tenant is left alone
    _wire_plan(monkeypatch, cat, slots=("embed",), memavail=20.0)
    assert asyncio.run(M.plan_eviction(_FitCtx(cat), target)) == []
    # shortfall: 4 GiB < 5 + 2 → the RAM holders are the conflict
    _wire_plan(monkeypatch, cat, slots=("embed",), memavail=4.0)
    plan = asyncio.run(M.plan_eviction(_FitCtx(cat), target))
    assert [r.get("slot") for r in plan] == ["embed"]


def test_gpu_preset_ram_fit_both_ways(monkeypatch):
    """The RAM check is not CPU-only (2026-10-21): a GPU-pinned vllm/
    radiance newcomer with a CURRENT measured ram_gib plays the same game —
    its engine-core/worker children hold real host RAM, so a RAM-short box
    evicts the CPU-pinned tenants for it."""
    import copy as _copy
    cat = _copy.deepcopy(FIT_CATALOG)
    cat["models"]["presets"]["vcoder"] = {
        "preset": "", "alias": "local-vcoder", "port": 8079, "gpu": "0",
        "vram_gib": 20,
        "measured": {"ctx": None, "gpu": "0", "ram_gib": 12.0,
                     "server": "vllm", "preset_binary": "",
                     "vram_gib": {"0": 21.0}, "total_vram_gib": 21.0,
                     "probe": "ok"}}
    target = cat["models"]["presets"]["vcoder"]
    monkeypatch.setattr(M.S, "gpus_free_gib",
                        lambda ctx, gs: {str(g): 50.0 for g in gs})
    # fits: 20 GiB available ≥ 12 + 2 → the CPU co-tenant rides along
    _wire_plan(monkeypatch, cat, slots=("embed",), memavail=20.0)
    assert asyncio.run(M.plan_eviction(_FitCtx(cat), target)) == []
    # shortfall: 10 GiB < 12 + 2 → the RAM holders are the conflict
    _wire_plan(monkeypatch, cat, slots=("embed",), memavail=10.0)
    plan = asyncio.run(M.plan_eviction(_FitCtx(cat), target))
    assert [r.get("slot") for r in plan] == ["embed"]


def test_one_gpu_specialist_swap_evicts_brain(monkeypatch):
    """A same-card specialist needs the brain stopped, not just its own slot."""
    import copy as _copy
    cat = _copy.deepcopy(CATALOG)
    cat["models"]["slots"] = {"brain": "brain", "specialist": "specialist"}
    cat["models"]["presets"]["specialist"]["gpu"] = "0"
    _wire_plan(monkeypatch, cat, slots=("brain", "specialist"))
    monkeypatch.setattr(M.S, "gpus_free_gib", lambda ctx, gs: {str(g): 5.0 for g in gs})
    target = cat["models"]["presets"]["specialist"]
    plan = asyncio.run(M.plan_eviction(_FitCtx(cat), target, include_brain=True))
    assert "brain" in {r.get("slot") for r in plan}


def test_cpu_specialist_swap_evicts_unmeasured_cpu_brain(monkeypatch):
    """CPU-only delegation must not load two large models with unknown RAM."""
    cat = {"models": {
        "presets": {
            "brain": {"preset": "", "alias": "local-orchestrator",
                      "port": 8090, "gpu": ""},
            "coder": {"preset": "", "alias": "local-specialist",
                      "port": 8080, "gpu": ""},
        },
        "slots": {"brain": "brain", "specialist": ""},
    }, "tools": {"serve": {}}}
    _wire_plan(monkeypatch, cat, slots=("brain",))
    target = cat["models"]["presets"]["coder"]
    plan = asyncio.run(M.plan_eviction(_FitCtx(cat), target, include_brain=True))
    assert [r.get("slot") for r in plan] == ["brain"]
