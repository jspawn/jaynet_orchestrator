"""Regression tests for fixes derived from the v1.60.x eval delta failures:
1. CompletionCapGuard / TruncationGuard recovery on 0-tool runs (tb-regex-log).
2. WebSearch relaxed-query retry when quoted/boolean queries return 0 hits.
3. SkillLoad accepts `skill` as an alias for `name` and explains missing `name`.
4. TodoList verify error explicitly instructs `todos(requirements=[])`.
"""
from __future__ import annotations

import types

import pytest

from runtime.final_guards import (
    CompletionCapGuard,
    GuardContext,
    RequirementsGuard,
    TruncationGuard,
)
from runtime.run_state import RunState
from runtime.todos import TodoList
from runtime.tool_base import ToolContext
from tools.skill.load import SkillLoad
from tools.web.search_fetch import WebSearch, _relax_search_query


def _fake_rt(model: str = "local-orchestrator"):
    return types.SimpleNamespace(
        _local_aliases=frozenset({model}),
        _think_aliases=frozenset({model}),
    )


@pytest.mark.asyncio
async def test_cap_and_trunc_guards_keep_think_off_and_allow_tools_on_zero_tool_run():
    rt = _fake_rt("local-orchestrator")
    rs = RunState(budget=None)
    rs.any_tool_turn = -1
    rs.verify_state = {"attempts": 0, "passed": False, "active": True}

    # Turn 1: empty completion-capped thinking turn on a file-writing task
    gctx1 = GuardContext(
        runtime=rt, ctx=None, cfg={}, user_message="Write regex.txt",
        depth=0, eff_model="local-orchestrator",
        turn={"finish_reason": "length", "usage": {"completion_tokens": 8192}},
        call_think=True,
    )
    nudge1 = await CompletionCapGuard(gctx1).check(rs, "")
    assert nudge1 is not None
    assert nudge1.think_off is True
    assert "no tool calls" not in nudge1.message.lower()
    assert "tool call" in nudge1.message.lower()

    # Turn 2: retried with call_think=False, truncated mid-prose with still 0 tool calls
    gctx2 = GuardContext(
        runtime=rt, ctx=None, cfg={}, user_message="Write regex.txt",
        depth=0, eff_model="local-orchestrator",
        turn={"finish_reason": "length", "usage": {"completion_tokens": 8192}},
        call_think=False,
    )
    nudge2 = await TruncationGuard(gctx2).check(rs, "I will build the regex...")
    assert nudge2 is not None
    assert nudge2.think_off is True
    assert "no tool calls" not in nudge2.message.lower()
    assert "tool call" in nudge2.message.lower()

    # After tools have already run, TruncationGuard asks for a concise final answer
    rs.any_tool_turn = 2
    nudge3 = await TruncationGuard(gctx2).check(rs, "Here is a long partial answer...")
    assert nudge3 is not None
    assert nudge3.think_off is True
    assert "concisely" in nudge3.message.lower()


@pytest.mark.asyncio
async def test_web_search_relaxes_quoted_or_boolean_query_on_zero_results(monkeypatch):
    assert _relax_search_query('"24%" OR "24 percent" women') == "24% 24 percent women"
    assert _relax_search_query("plain keywords only") is None

    seen_queries: list[str] = []

    async def fake_searxng(self, _ep, q, _n):
        seen_queries.append(q)
        if '"' in q or " OR " in q:
            return []
        return [{"title": "Girls Who Code", "url": "https://girlswhocode.com", "snippet": "37% to 24%"}]

    async def empty_ddg(self, _q, _n):
        return []

    monkeypatch.setattr(WebSearch, "_search_searxng", fake_searxng)
    monkeypatch.setattr(WebSearch, "_search_ddg", empty_ddg)
    ctx = ToolContext(
        request_id="ws1",
        config={"tools": {"web": {
            "search_endpoint": "http://127.0.0.1:8888",
            "tavily_enabled": False,
            "browser_search": False,
        }}},
        budget=None,
    )
    res = await WebSearch().execute(
        {"query": '"24%" OR "24 percent" Girls Who Code'}, ctx)
    assert res.status == "ok", res.error
    assert res.result[0]["title"] == "Girls Who Code"
    assert seen_queries == [
        '"24%" OR "24 percent" Girls Who Code',
        "24% 24 percent Girls Who Code",
    ]

    # Plain query returning 0 hits does NOT trigger a duplicate pass
    seen_queries.clear()
    async def always_empty(self, _ep, q, _n):
        seen_queries.append(q)
        return []
    monkeypatch.setattr(WebSearch, "_search_searxng", always_empty)
    res2 = await WebSearch().execute({"query": "plain query"}, ctx)
    assert res2.status == "error"
    assert seen_queries == ["plain query"]


@pytest.mark.asyncio
async def test_skill_load_accepts_skill_alias_and_explains_missing_name(tmp_path):
    sk_dir = tmp_path / "skills" / "demo-skill"
    sk_dir.mkdir(parents=True)
    (sk_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo\n---\nFollow these steps.\n",
        encoding="utf-8",
    )
    ctx = ToolContext(
        request_id="sk1",
        config={"skills": {"dir": str(tmp_path / "skills")}},
        budget=None,
    )
    res = await SkillLoad().execute({"skill": "demo-skill"}, ctx)
    assert res.status == "ok", res.error
    assert res.result["name"] == "demo-skill"

    missing = await SkillLoad().execute({}, ctx)
    assert missing.status == "error"
    assert "missing 'name'" in missing.error


def test_todos_verify_prose_requirement_points_to_empty_requirements_clear():
    tl = TodoList()
    tl.ensure_requirement("[must] Output format (comma separated)")
    res = tl.apply({"action": "verify", "requirement": "Output format"})
    assert res["status"] == "error"
    assert "todos(requirements=[])" in res["error"]


@pytest.mark.asyncio
async def test_todos_empty_update_and_requirements_guard_show_clear_syntax():
    tl = TodoList()
    tl.ensure_requirement("[must] Comma-separated numbers only")

    # Updating a nonexistent todo item when only prose requirements exist
    # explains how to clear requirements directly.
    err = tl.apply({"action": "update", "id": 1, "status": "done"})
    assert err["status"] == "error"
    assert "no todos yet" in err["error"]
    assert "todos(requirements=[])" in err["error"]

    # RequirementsGuard nudge explicitly shows the clear call syntax.
    rs = RunState(budget=None)
    rs.todo_list = tl
    gctx = GuardContext(
        runtime=_fake_rt(), ctx=None, cfg={}, user_message="list numbers",
        depth=0, eff_model="local-orchestrator", turn={}, call_think=True,
    )
    nudge = await RequirementsGuard(gctx).check(rs, "1, 2, 3")
    assert nudge is not None
    assert "todos(requirements=[])" in nudge.message
    assert "todos(requirements=[...])" in nudge.message

    # action="update" with only requirements=[] is accepted cleanly.
    ok = tl.apply({"action": "update", "requirements": []})
    assert ok["status"] == "ok"
    assert ok["requirements"] == []


@pytest.mark.asyncio
async def test_cap_guard_mid_run_allows_short_tool_call_until_wrap_up():
    rt = _fake_rt("local-orchestrator")
    rs = RunState(budget=None)
    rs.any_tool_turn = 2
    rs.wrap_up = False
    gctx = GuardContext(
        runtime=rt, ctx=None, cfg={}, user_message="compute answer",
        depth=0, eff_model="local-orchestrator",
        turn={
            "finish_reason": "length",
            "usage": {"completion_tokens": 8192},
            "reasoning_tail": "Need to verify the count with a script",
        },
        call_think=True,
    )
    mid = await CompletionCapGuard(gctx).check(rs, "")
    assert mid is not None
    assert mid.think_off is True
    assert "no tool calls" not in mid.message.lower()
    assert "short tool call" in mid.message.lower()
    assert "Do not restart" in mid.message

    # In tools-off wrap_up mode, cap guard still forbids tool calls.
    rs.wrap_up = True
    wrap = await CompletionCapGuard(gctx).check(rs, "")
    assert wrap is not None
    assert "no tool calls" in wrap.message.lower()
    assert "Do not restart — conclude now." in wrap.message


@pytest.mark.asyncio
async def test_cap_guard_escalates_to_run_wide_think_off_and_wrap_up():
    """Repeated cap-outs across tool resets lock thinking off on the 2nd hit,
    close tools (wrap_up) on the 3rd hit, and stop firing after max_run_fires."""
    from runtime.final_guards import _reset_answer_guards, apply_final_guards

    rt = _fake_rt("local-orchestrator")
    rs = RunState(budget=types.SimpleNamespace(iterations=1))
    rs.any_tool_turn = 1
    gctx = GuardContext(
        runtime=rt, ctx=None, cfg={}, user_message="research question",
        depth=0, eff_model="local-orchestrator",
    )
    cap_guard = CompletionCapGuard(gctx)
    fa_guards = [cap_guard]
    events: list[tuple[str, dict]] = []

    async def emit(kind, _it, data):
        events.append((kind, data))

    turn = {"finish_reason": "length", "usage": {"completion_tokens": 8192}}

    # Cap #1: one-turn think_off_next only; run-wide lock stays off.
    nudged, _ = await apply_final_guards(
        fa_guards, gctx, rs, "", turn=turn, call_think=True,
        max_bounces=4, run_id="r1", emit=emit, guards_off=set(), last_clean=None,
    )
    assert nudged is True
    assert rs.think_off_next is True
    assert rs.think_off_run is False
    assert rs.wrap_up is False
    assert events[0] == ("model_turn_capped", {
        "model": "local-orchestrator", "think_off": True,
        "think_off_run": False, "completion_tokens": 8192,
    })

    # Simulate tool execution resetting per-answer guards + consuming think_off_next.
    rs.think_off_next = False
    rs.answer_bounces = 0
    _reset_answer_guards(fa_guards)

    # Cap #2: escalates to run-wide think_off_run=True so subsequent turns stay off.
    nudged2, _ = await apply_final_guards(
        fa_guards, gctx, rs, "", turn=turn, call_think=True,
        max_bounces=4, run_id="r1", emit=emit, guards_off=set(), last_clean=None,
    )
    assert nudged2 is True
    assert rs.think_off_next is True
    assert rs.think_off_run is True
    assert rs.wrap_up is False
    assert "disabled for the rest of this run" in rs.messages[-1]["content"].lower()
    capped_ev2 = [d for k, d in events if k == "model_turn_capped"][1]
    assert capped_ev2["think_off_run"] is True

    # Simulate another tool call (even with thinking off) -> Cap #3 closes tools.
    rs.think_off_next = False
    rs.answer_bounces = 0
    _reset_answer_guards(fa_guards)
    nudged3, _ = await apply_final_guards(
        fa_guards, gctx, rs, "", turn=turn, call_think=False,
        max_bounces=4, run_id="r1", emit=emit, guards_off=set(), last_clean=None,
    )
    assert nudged3 is True
    assert rs.wrap_up is True
    assert "no tool calls" in rs.messages[-1]["content"].lower()

    # Cap #4: beyond max_run_fires (3), guard stops firing — no infinite loop.
    rs.answer_bounces = 0
    _reset_answer_guards(fa_guards)
    nudged4, _ = await apply_final_guards(
        fa_guards, gctx, rs, "", turn=turn, call_think=False,
        max_bounces=4, run_id="r1", emit=emit, guards_off=set(), last_clean=None,
    )
    assert nudged4 is False


@pytest.mark.asyncio
async def test_loop_keeps_thinking_off_after_repeated_cap_outs():
    """End-to-end AgentRuntime check: after 2 cap-outs interleaved with a tool
    call, the 3rd+ turn runs with think=False even after another tool call."""
    from test_loop_regressions import _final, _Registry, _runtime, _tc

    from runtime.tool_base import Tool, ToolResult

    class _PingTool(Tool):
        name = "demo.ping"
        description = "ping"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, args, ctx):
            return ToolResult(status="ok", result="pong")

    reg = _Registry([], real={"demo.ping": _PingTool()})
    rt, _ = _runtime(reg, [])
    rt.config = {
        **rt.config,
        "orchestrator": {**rt.config["orchestrator"], "think": True},
        "agent": {"just_reply_check": False, "deliverable_check": {"enabled": False}},
    }
    rt._local_aliases = frozenset({"local-orchestrator"})

    seen_think: list[bool] = []
    # Turn 1 (think=True): empty cap #1 -> nudge (think_off_next)
    # Turn 2 (think=False): tool call -> resets cap, re-enables think
    # Turn 3 (think=True): empty cap #2 -> nudge (think_off_run=True!)
    # Turn 4 (think=False): tool call -> resets cap, think_off_run STAYS True
    # Turn 5 (think=False!): final answer
    scripted = [
        {"message": {"role": "assistant", "content": ""},
         "finish_reason": "length", "usage": {"prompt_tokens": 100, "completion_tokens": 8192}},
        {"message": _tc("demo.ping", "{}"),
         "finish_reason": "tool_calls", "usage": {"prompt_tokens": 120, "completion_tokens": 20}},
        {"message": {"role": "assistant", "content": ""},
         "finish_reason": "length", "usage": {"prompt_tokens": 150, "completion_tokens": 8192}},
        {"message": _tc("demo.ping", "{}"),
         "finish_reason": "tool_calls", "usage": {"prompt_tokens": 180, "completion_tokens": 20}},
        {"message": _final("FINAL ANSWER: 42"),
         "finish_reason": "stop", "usage": {"prompt_tokens": 200, "completion_tokens": 10}},
    ]

    async def fake_turn(messages, tools_schema, model=None, think=True, sampling=None):
        seen_think.append(think)
        return scripted.pop(0)

    rt._model_turn = fake_turn
    out = await rt.run("solve it")
    assert out["status"] == "ok"
    assert out["answer"] == "FINAL ANSWER: 42"
    assert seen_think == [True, False, True, False, False]
