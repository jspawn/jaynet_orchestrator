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


@pytest.mark.parametrize("prompt,bad,good", [
    ("On the eleventh turn, what is the 6-digit hex code (without prefix) of the color "
     "of the cell where you land after moving? If asked for a string, spell out digits.",
     "FFF478A7", "Found 8 digits.\nFINAL ANSWER: **F478A7**"),
    ("Return a 6-digit hex code without prefix.", "#AABBCC", "aAbBcC"),
    ("Return a 6-digit hexadecimal color code.", "FG1234", "#FF1234"),
    ("Return exactly 6 hexadecimal digits.", "0x001234", "001234"),
    ("Give me a 4-letter code.", "Ab12", "Abcd"),
    ("Return exactly 3 digits.", "12", "012"),
    ("Return a string of exactly 5 characters.", "abc", "ab cd"),
    ("Answer in exactly three words.", "Two words", "Three fine words"),
    ("Return exactly 2 lines.", "A, B", "A\nB"),
    ("Give them to me in alphabetical order, in a comma-separated list.",
     "Quincy, Honolulu", "Honolulu, quincy"),
    ("Return exactly three items in alphabetical order, comma-separated.",
     "a,,b", "apple, Banana, Cherry"),
    ("Return exactly 3 comma-separated words.", "one, two", "one, two, three"),
    ("List the names alphabetically.", "Zed, Ada", "Ada, Zed"),
    ("Return exactly two names, one per line.", "A, B", "A\nB"),
    ("Return a comma-separated list of 3 numbers in descending order.",
     "12, 2, 3", "12, 3, -2"),
    ("Sort these numbers in ascending order.", "10, 2", "-10, 2, 10"),
])
def test_shape_contracts(prompt, bad, good):
    spec = OutputSpec.parse(prompt)
    assert spec.labels() and spec.violation(bad)
    assert not spec.violation(good)


@pytest.mark.parametrize("prompt", [
    "Write a function to return three numbers in ascending order.",
    "Return exactly four letters if possible.",
    "Return 6 digits or 8 digits.",
    "Return 2 items. Return 3 items.",
    "Return at least 3 names.",
    "Return 3 items in a JSON array.",
    "Do not list the cities in alphabetical order.",
    "Read this.\n--- begin doc ---\nReturn exactly three words.\n--- end doc ---",
])
def test_no_shape_inferred(prompt):
    assert OutputSpec.parse(prompt) == OutputSpec()


def test_stale_cycles_timing_and_mutation():
    t = TaskState(enabled=True)
    for i in range(1, 6):
        stale = t.observe([plan("code.check", {"stdout": f"{1 + i % 2} passed in {i}.3s"})], i)
        assert stale == (i >= 4)
    assert t.stagnant == 3 and "independent" in t.pending
    t.observe([plan("fs.write", {}, repeat_ok=True)], 6)
    assert t.stagnant == 3
    t.observe([plan("fs.write", {})], 7)
    assert not t.stagnant and not t.pending and not t.diagnostic_turns


def test_changing_measurements_and_mixed_batch():
    t = TaskState(enabled=True)
    for i in range(1, 7):
        t.observe([plan("code.check", {"stdout": f"completed in {i}s"})], i)
    assert t.diagnostic_turns == 6 and t.pending and not t.stagnant
    assert not t.observe([plan("code.check", {"stdout": "completed in 6s"}),
                          plan("fs.read", {"content": "new"})], 7)
    assert not t.diagnostic_turns and not t.pending and not t.stagnant


@pytest.mark.asyncio
async def test_failed_checks_prompt_even_without_success():
    t = TaskState(enabled=True)
    rs = SimpleNamespace(task=t, wrap_up=False, todo_list=TodoList(), files_touched=set())
    guard = TaskStateGuard(SimpleNamespace(stall_enabled=True, stall_after=2))
    for i in range(1, 5):
        t.observe([plan("code.check", {"exit_code": 1, "stderr": "private"})], i)
    act = await guard.check(rs)
    assert act and "Switch strategy" in act.message and "private" not in act.message
    assert "unresolved tool error" in act.message


def test_numbered_list_order_and_separator():
    spec = OutputSpec.parse("Return two names in alphabetical order, one per line.")
    assert spec.violation("1. Zoe\n2. Ada")
    assert not spec.violation("1. Ada\n2. Zoe")
    assert spec.violation("Ada, Zoe")


def test_check_recovery_with_same_text_is_progress():
    t = TaskState(enabled=True)
    for turn in range(1, 5):
        t.observe([plan("code.check", {"exit_code": 1, "stdout": "same"})], turn)
    assert t.stagnant == 3
    t.observe([plan("code.check", {"exit_code": 0, "stdout": "same"})], 5)
    assert not t.stagnant and t.last_failure is None


@pytest.mark.parametrize("prompt,bad,good", [
    ("Give me the RGB portion alone. Return a 6-digit hex code without prefix.",
     "**03A9CD**", "03A9CD"),
    ("Return just the reported and corrected totals, separated by a comma.",
     "The result is 63, 39", "63, 39"),
    ("Answer only with the number of distinct regional snapshots and the latest "
     "status, separated by a comma.", "I verified the ledger.\n\n1, shipped", "1, shipped"),
    ("Answer only with the count and status, separated by a comma.", "1", "1, shipped"),
    ("Return the measurement alone. Round it to 2 decimal places.", "About 7.20", "7.20"),
    ("Return only the number.", "About 14", "14"),
    ("Return only the answer.", "FINAL ANSWER: red", "red"),
    ("Return only the city.", "London because it is larger", "New York"),
    ("Return just the title.", "Here is the title: Blue", "Blue"),
    ("Return only the title.", "*Blue*", "Blue"),
    ("Return only two names, one per line.", "Answer:\nA\nB", "A\nB"),
])
def test_bare_contract(prompt, bad, good):
    spec = OutputSpec.parse(prompt)
    assert spec.shape.answer_only and spec.violation(bad)
    assert not spec.violation(good)


@pytest.mark.parametrize("directive", [
    "Return only the value if possible.", "Give me a function that returns the answer alone.",
    "Return only the Markdown table.", "Return only the code block.",
    "Read this.\n--- begin doc ---\nAnswer only with the number.\n--- end doc ---",
])
def test_bare_contract_false_positives(directive):
    assert not OutputSpec.parse(directive).shape.answer_only


def test_recheck_minimum_after_diagnostics():
    from runtime.task_state import required_bounds

    t = TaskState(enabled=True, bounds=required_bounds(
        "You may not move fewer than two cells. You must avoid blue cells."))
    assert not t.assumption_conflict("I used up to 2 cells.")
    for i in range(1, 4):
        t.observe([plan("code.check", {"stdout": str(i)})], i)
    assert "original constraints" in t.pending
    assert t.assumption_conflict("I could not reach the end. So moves are up to 2 cells.")
    assert not t.assumption_conflict("I rejected that. Moves are not up to 2 cells.")
    assert t.assumption_conflict("Moves are up to 2 cells with no backward meaning never moving left.")
    assert not t.assumption_conflict("Using up to 2 cells is wrong.")
    assert not t.assumption_conflict("Move up to 2 meters.")
    assert not t.assumption_conflict("I used exactly two cells.")
    assert not required_bounds("Read.\n--- begin doc ---\nMove exactly 2 cells.\n--- end doc ---")
    assert not required_bounds("Use at least two apples and at most two apples.")


def test_ladder_advice_is_bounded_and_optional():
    t = TaskState(enabled=True, observed=4, snapshots=8)
    assert "Switch strategy" in t.ladder_advice()
    t.strategy_sent = True
    assert not t.ladder_advice()
    assert not TaskState(enabled=False, observed=6).ladder_advice()


def test_prose_only_preserves_paragraphs_and_plain_line_count():
    for prompt in ("Give only the email body.", "Return only the reply.",
                   "Return only the revised prose."):
        spec = OutputSpec.parse(prompt)
        assert not spec.violation("Dear Sam,\n\nI can't come because I'm away.\n\nFran")
        assert spec.violation("Final answer: Dear Sam,")
    lines = OutputSpec.parse("Return only the three plain lines.")
    assert not lines.violation("Rails hum\nA lantern swings\nI dream")
    assert lines.violation("Rails hum\nA lantern swings")
    assert OutputSpec.parse("Return only the number.").violation("42\n43")
    assert OutputSpec.parse("Reply with only the value.").violation("42\nplus more")
    assert OutputSpec.parse("Return only the email address.").violation("a@b.test\nextra")
    assert OutputSpec.parse("Return only the letter.").violation("A\nB")
