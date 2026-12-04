"""Regression tests for fixes derived from the v1.60.x eval delta failures:
1. CompletionCapGuard / TruncationGuard recovery on 0-tool runs (tb-regex-log).
2. WebSearch relaxed-query retry when quoted/boolean queries return 0 hits.
3. SkillLoad accepts `skill` as an alias for `name` and explains missing `name`.
4. TodoList verify error explicitly instructs `todos(requirements=[])`.
"""
from __future__ import annotations

import types

import pytest

from runtime.final_guards import CompletionCapGuard, GuardContext, TruncationGuard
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
