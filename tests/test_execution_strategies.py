"""Task-level guidance must be bounded, independent of model identity and observable."""
import asyncio
from pathlib import Path

import pytest

from runtime import eval_integrity, strategies
from tests.test_loop_regressions import _final, _Registry, _runtime
from tests.test_research_discovery import QUESTION, call, context, state


def test_strength_coverage():
    names = {p.stem[7:] for p in Path("prompts").glob("worker-*.md")}
    assert names <= strategies.FAMILIES.keys() | strategies.ALIASES.keys()


@pytest.mark.parametrize("task,family,level", [
    ("hello", "allround", "lightweight"), ("quick fix typo", "allround", "lightweight"),
    ("debug this crash", "bugtrace", "deep"), ("write a story", "creative", "standard"),
    ("prove this theorem", "reasoning", "standard"), ("rewrite a single word", "writing", "lightweight"),
    (QUESTION, "research", "standard")])
def test_task_defaults(task, family, level):
    rs = state()
    strategies.install(rs, context(), task, None, {})
    assert (rs.strategy.family, rs.strategy.level) == (family, level)
    assert bool(rs.discovery) == (family == "research")


def test_routing_precedence_and_control():
    ctx = context()
    ctx.config = {"agent": {"strategies": {"default": "deep", "ocr": "standard"}}}
    ctx.run_depth = 1
    for override in ("", "off", "lightweight", "deep"):
        rs = state()
        strategies.install(rs, ctx, "debug this", None,
                           {"_strategy_strength": "ocr-vision", "_strategy_level": override})
        assert (rs.strategy.family, rs.strategy.level) == ("ocr", override or "standard")
        rs.strategy.before_turn(rs)
        assert bool(rs.messages) == (override not in ("lightweight", "off"))
    ctx.run_depth = 0
    strategies.install(rs, ctx, QUESTION, None, {"_strategy_level": "off"})
    assert rs.discovery is None


def test_only_later_successful_check_counts():
    rs = state()
    strategies.install(rs, context(), "implement this", None, {})
    s = rs.strategy
    edit = call("fs.edit", {"private": "secret"})
    check = call("code.check", {"ok": True})
    fail = call("code.check", {"ok": False, "stderr": "secret"})
    s.before_turn(rs)
    s.observe([edit, check], rs)
    assert s.checked is None and s._phase(rs) == "verify"
    s.observe([fail], rs)
    s.observe([fail], rs)
    assert s.checked is False and "recurred" in s._hint(rs)
    s.observe([check], rs)
    assert s.checked and s._phase(rs) == "report"
    s.observe([edit], rs)
    assert s.checked is None and "secret" not in str(s.finish(rs))


def test_worker_board_only_shares_counts():
    rs = state()
    strategies.install(rs, context(), "coordinate a comprehensive review", None, {})
    s = rs.strategy
    s.before_turn(rs)
    s.board.finish("coding", False)
    s.before_turn(rs)
    assert "worker calls failed" in rs.messages[-1]["content"]
    assert s.finish(rs)["child_failures"] == 1


@pytest.mark.parametrize("level", ["off", "lightweight", "standard", "deep"])
def test_single_turn_no_extra_calls(level):
    rt, seen = _runtime(_Registry([]), [_final("OK")])
    record = eval_integrity.Integrity("case")
    token = eval_integrity.ACTIVE.set(record)
    try:
        result = asyncio.run(rt.run("Draft an email about secret", run_overrides={"_strategy_level": level}))
    finally:
        eval_integrity.ACTIVE.reset(token)
    assert result["answer"] == "OK" and len(seen) == 1
    item, = record.strategies
    assert item["family"] == "writing" and item["level"] == level
    assert item["nudges"] == int(level in ("standard", "deep"))
    assert "secret" not in str(item)


def test_code_run_and_test_run_count_as_verification():
    rs = state()
    strategies.install(rs, context(), "implement this", None, {})
    s = rs.strategy
    edit = call("fs.edit", {"ok": True})
    run_ok = {**call("code.run", {"exit_code": 0}), "args": {"command": "pytest"}}
    run_write = {**call("code.run", {"exit_code": 0}), "args": {"command": "echo x > out.txt"}}
    test_fail = call("test.run", {"ok": False})
    lint_ok = call("lint.run", {"ok": True})
    s.observe([edit], rs)
    assert s.checked is None
    s.observe([run_write], rs)
    assert s.checked is None and s.counts["edits"] == 2
    s.observe([run_ok], rs)
    assert s.checked is True and s._phase(rs) == "report"
    s.observe([test_fail], rs)
    assert s.checked is False
    s.observe([lint_ok], rs)
    assert s.checked is True


def test_long_prompt_inference_and_router_strength_adoption():
    long_task = ("Context line. " * 30) + "Please implement the parser helper."
    assert len(long_task) > 350
    rs = state()
    strategies.install(rs, context(), long_task, None, {})
    assert rs.strategy.family == "coding"

    rs2 = state()
    rs2.routed_strength = "security"
    strategies.install(rs2, context(), "Check this module carefully", None, {})
    assert rs2.strategy.family == "security" and rs2.strategy.level == "deep"


def test_procedure_overlap_suppresses_duplicate_opening_nudge():
    rs = state()
    rs.proc_name = "debug-and-fix"
    strategies.install(rs, context(), "debug this crash", None, {})
    s = rs.strategy
    s.before_turn(rs)
    assert rs.messages == [] and s.counts["nudges"] == 0
    assert s.phases["reproduce"] == 1
    fail = call("code.check", {"ok": False, "stderr": "boom"})
    s.observe([fail], rs)
    s.before_turn(rs)
    assert len(rs.messages) == 1 and "failing check" in rs.messages[-1]["content"]
