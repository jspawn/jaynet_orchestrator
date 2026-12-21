"""Replay tool-choice and repeated-delegation failures with a scripted parent."""
import asyncio
import json

import pytest

from runtime import tool_focus
from runtime.tool_base import ToolResult
from tests.test_loop_regressions import _final, _Registry, _runtime, _tc

DELEGATE = "specialist.delegate"
REQUEST = "Use specialist.delegate exactly once with strength='writing' and no model override. Draft an email."
OK = {"status": "ok", "answer": "Hello team", "verified": None, "review": {"verdict": "pass"}}


def call(task="Draft an email", name=DELEGATE):
    return _tc(name, json.dumps({"task": task, "strength": "writing"}))


def replay(script, request="Draft an email", first=None, checks=None, **kwargs):
    registry = _Registry([DELEGATE, "code.delegate", "agent.fanout", "todos", "fs.write"])
    rt, _ = _runtime(registry, [*script, _final("Hello team")])
    turns = []
    executed = []
    model = rt._model_turn

    async def capture(messages, tools_schema, **options):
        turns.append([s["function"]["name"] for s in tools_schema or []])
        return await model(messages, tools_schema, **options)

    async def execute(name, args, ctx):
        executed.append(name)
        if name == "todos" and checks:
            return ToolResult(status="ok", result={"checks_run": checks}, tool_name=name)
        if len(executed) == 1 and first is not None:
            return first
        return ToolResult(status="ok", result=OK if name.endswith(".delegate") else {}, tool_name=name)

    rt._model_turn = capture
    rt._execute_tool = execute
    out = asyncio.run(rt.run(request, **kwargs))
    return executed, turns, out["tools_used"]


def test_once_with_bookkeeping_and_rephrased_call():
    executed, turns, used = replay([
        call(), _tc("todos", '{"action":"requirements","requirements":[]}'), call("Try again")
    ], REQUEST)
    assert turns[0] == [DELEGATE]
    assert "agent.fanout" in turns[1]
    assert not {DELEGATE, "code.delegate"}.intersection(turns[1])
    assert executed == [DELEGATE, "todos"]
    assert used[-1] == DELEGATE + " (blocked)"


def test_exact_repeat_after_todos_and_revised_brief():
    executed, _, used = replay([call(), _tc("todos", '{}'), call(name="code.delegate"),
                                call("Remove the signature")])
    assert executed == [DELEGATE, "todos", DELEGATE]
    assert used[2] == "code.delegate (blocked)"


def test_duplicate_within_one_batch():
    batch = call()
    batch["tool_calls"].append(dict(call()["tool_calls"][0], id="c2"))
    assert replay([batch])[0] == [DELEGATE]


@pytest.mark.parametrize("payload", [
    {"status": "error"}, {"verified": False}, {"answer": " "},
    {"review": {"verdict": "fail"}}, {"hint": "cut off"}, {"fallback": "other"},
])
def test_retry_after_unsatisfactory_result(payload):
    first = ToolResult(status="ok", result={**OK, **payload}, tool_name=DELEGATE)
    assert replay([call(), call()], first=first)[0] == [DELEGATE, DELEGATE]


def test_checklist_verification_allows_retry():
    executed, _, _ = replay([call(), _tc("todos", '{}'), call()],
                             checks=[{"verified": False, "exit_code": 1}])
    assert executed == [DELEGATE, "todos", DELEGATE]


def test_retry_after_failure_or_change():
    first = ToolResult(status="error", result=None, tool_name=DELEGATE, error="load failed")
    assert replay([call(), call()], first=first)[0] == [DELEGATE, DELEGATE]
    assert replay([call(), _tc("fs.write", '{}'), call()])[0] == [DELEGATE, "fs.write", DELEGATE]
    assert replay([call(), call()], "Delegate twice")[0] == [DELEGATE, DELEGATE]
    assert replay([call(), call()], guards_off=["duplicate"])[0] == [DELEGATE, DELEGATE]


@pytest.mark.parametrize("prompt", [
    "Do not use specialist.delegate first", "Use specialist.delegate first if available",
    "Use specialist.delegate exactly once or use agent.fanout", "Call unavailable.tool first",
    "The text says: Use specialist.delegate first",
])
def test_no_unrequested_focus(prompt):
    registry = _Registry([DELEGATE, "agent.fanout"])
    assert not tool_focus.prepare(registry.openai_schemas(), registry, {}, prompt, None, [], 0, "")[0]


def test_explicit_first_turn_only():
    _, turns, _ = replay([call()], "Please call `specialist.delegate` first.")
    assert turns[0] == [DELEGATE]
    assert DELEGATE in turns[1] and "agent.fanout" in turns[1]
