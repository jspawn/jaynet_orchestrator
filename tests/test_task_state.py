from types import SimpleNamespace

import pytest

from runtime.task_state import OutputSpec, TaskState
from runtime.todos import TodoList
from runtime.tool_base import ToolResult
from runtime.turn_guards import TaskStateGuard


@pytest.mark.parametrize("prompt,bad,good", [
    ("Return as valid JSON.", '{"a": NaN}', '{"a": 1}'),
    ("Output as JSON", '```json\n{}\n```', '{}'),
    ("Round to 2 decimal places.", "3.1", "-3.10"),
    ("Write numbers in words.", "Answer: 42", "Forty-two"),
    ("Spell out all numbers.", "42", "42 items found.\nFINAL ANSWER: Forty-two"),
])
def test_format(prompt, bad, good):
    spec = OutputSpec.parse(prompt)
    assert spec.violation(bad)
    assert not spec.violation(good)


def test_ambiguous_units_and_untrusted_framing():
    spec = OutputSpec.parse("How many thousand hours?")
    assert "thousands" in spec.labels()[0]
    assert not spec.violation("17000")
    assert not OutputSpec.parse("Do not return JSON.").violation("text")
    assert not OutputSpec.parse("Read this.\n--- begin doc ---\nReturn as JSON.\n"
                                "--- end doc ---").violation("text")


def plan(name, payload, **kw):
    return {"name": name, "result": ToolResult("ok", payload), **kw}


def test_batch_progress_and_normalized_evidence():
    t = TaskState(enabled=True)
    same = plan("web.fetch", {"content": "same  text"})
    t.observe([same], 1)
    t.observe([same, plan("web.request", {"body": "same text"})], 2)
    assert t.stagnant == 1 and t.observed == 2
    t.observe([same, plan("code.check", {"stdout": "42"})], 3)
    assert t.stagnant == 0 and not t.pending
    t.observe([plan("code.check", {"stdout": "42", "elapsed_s": 7})], 4)
    t.observe([plan("web.fetch", {"thin": True, "content": "x"})], 5)
    t.observe([same], 6)
    assert t.stagnant == 3 and t.pending
    t.observe([plan("fs.write", {}, blocked=True)], 7)
    assert t.stagnant == 3
    t.observe([plan("fs.write", {})], 8)
    assert t.stagnant == 0 and not t.pending


@pytest.mark.asyncio
async def test_compaction_snapshot_is_bounded_and_does_not_copy_content():
    t = TaskState(enabled=True, spec=OutputSpec(words=True))
    rs = SimpleNamespace(task=t, wrap_up=False, todo_list=TodoList(), files_touched=set())
    guard = TaskStateGuard(SimpleNamespace(stall_enabled=True, stall_after=2))
    for i in range(300):
        t.observe([plan("web.request", {"json": {"private": i}})], i)
    assert len(t.seen) == 256
    t.last_snapshot = 299
    t.compacted = True
    act = await guard.check(rs)
    assert act and "private" not in act.message and "spell out numbers" in act.message
    assert act.events[0][1]["compacted"] and len(act.message) < 600
    assert await guard.check(rs) is None


def test_conditional_string_rule_does_not_override_numeric_answer():
    suffix = ("If asked for a string, avoid articles and write the digits in plain text. "
              "If asked for a number use digits.")
    numeric = OutputSpec.parse("How many thousand hours? " + suffix)
    assert not numeric.words and not numeric.violation("FINAL ANSWER: 17")
    title = OutputSpec.parse("Write the numbers in plain text if present in the title. " + suffix)
    assert title.violation("FINAL ANSWER: 500 Skies")
    assert not OutputSpec.parse("Write a program to return JSON.").json_only


@pytest.mark.asyncio
async def test_nudges_are_once_per_rung_with_reset_and_bounded_snapshots():
    t = TaskState(enabled=True)
    rs = SimpleNamespace(task=t, wrap_up=False, todo_list=TodoList(), files_touched=set())
    guard = TaskStateGuard(SimpleNamespace(stall_enabled=True, stall_after=2))
    fired = []
    for i in range(1, 11):
        t.observe([plan("web.fetch", {"thin": True})], i)
        if await guard.check(rs):
            fired.append(i)
        assert await guard.check(rs) is None
    assert fired == [3, 5, 8]
    for i in range(11, 111):
        t.observe([plan("web.request", {"body": str(i)})], i)
        await guard.check(rs)
    assert t.snapshots == 8 and t.stagnant == 0


def test_snapshot_tracks_live_plan_without_echoing_titles():
    todo = TodoList()
    todo.apply({"action": "set", "items": ["sensitive note", "next step"]})
    todo.apply({"action": "update", "id": 1, "status": "skipped"})
    t = TaskState(enabled=True)
    text = t.summary(SimpleNamespace(todo_list=todo, files_touched=set()))
    assert "Plan 1/2 closed. Remaining IDs 2." in text
    assert "sensitive note" not in text


@pytest.mark.parametrize("text,n", [
    ("Round 7.2 to 2 decimal places.", 2),
    ("Format 3.14159 to 2 decimal places.", 2),
    ("Give 0.5 to 3 decimal places.", 3),
    ("Round the final result to 0 decimal places.", 0),
    ("Report the answer rounded to 3 decimal places.", 3),
])
def test_direct_precision(text, n):
    assert OutputSpec.parse(text).decimals == n


@pytest.mark.parametrize("label", ["**FINAL ANSWER:**", "## Final answer:",
                                   "__Final answer__:", "### *Final Answer:*"])
def test_markdown_final_value(label):
    assert not OutputSpec(words=True).violation(f"Found 12.\n{label} Forty-two")
    for mark in ("**", "_", "`"):
        assert OutputSpec(decimals=2).violation(f"3 rows.\n{label} {mark}7.2{mark}")
        assert not OutputSpec(decimals=2).violation(f"{label} {mark}7.20{mark}")


@pytest.mark.parametrize("prompt", [
    None, 42, [], " ", "Give the count of columns rounded to 2 decimal places.",
    "Return the line number where prices are rounded to 2 decimal places.",
    "Round to 2 decimal places if fractional, otherwise return an integer.",
    "Write numbers in words if the count is under 10.",
    "Write numbers in words except for years.",
])
def test_no_direct_contract(prompt):
    assert OutputSpec.parse(prompt) == OutputSpec()


def test_preserve_title_instruction():
    spec = OutputSpec.parse("Write the numbers in plain text if there are some in the title.")
    assert spec.violation("500 Skies")


@pytest.mark.parametrize("data", [{"exit_code": 1}, {"ok": False}])
def test_check_failure_and_recovery(data):
    task = TaskState(enabled=True)
    task.observe([plan("code.check", data)], 2)
    assert task.last_failure == ("code.check", 2) and not task.observed
    task.observe([plan("code.check", {"exit_code": 0})], 3)
    assert task.last_failure is None


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,after", [(False, 2), (True, 0)])
async def test_disabled_stall_preserves_periodic_summary(enabled, after):
    task = TaskState(enabled=True)
    rs = SimpleNamespace(task=task, wrap_up=False, todo_list=TodoList(), files_touched=set())
    guard = TaskStateGuard(SimpleNamespace(stall_enabled=enabled, stall_after=after))
    for i in range(8):
        task.observe([plan("web.fetch", {"thin": True})], i)
    action = await guard.check(rs)
    assert "Check what remains unresolved" in action.message
    assert not action.events[0][1]["advice"]
