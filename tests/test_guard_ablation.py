"""Guard ablation (code audit 2026-09-23, "Guard ablation"): eval benchmark
variants disable named guards via `guards_off` — threaded from the variant
spec through run_case into runtime.run, which drops them from all three
registries at the per-run instantiation point (loop.py). Unknown guard
names fail the variant config loudly at case load, never mid-run."""
import asyncio

import pytest
from conftest import run

from runtime import eval_runner
from runtime.eval_store import EvalStore
from tests.test_eval_harness import _case, _FakeRuntime, _judge_ok
from tests.test_loop_regressions import _final, _Registry, _runtime, _tc


def _events():
    seen = []

    async def cap(ev):
        seen.append(ev)
    return seen, cap


def test_known_guard_names_cover_all_registries():
    """The legal guards_off values are the three registries' guard names."""
    names = eval_runner.known_guard_names()
    for n in ("just_reply", "stall_check", "verify_delegate", "deliverable",
              "failure_streak", "host_give_up", "badge_watch", "wrap_up",
              "budget_warning"):
        assert n in names
    assert eval_runner.check_guards_off(["just_reply"]) == []
    assert eval_runner.check_guards_off(["just_rply"]) == ["just_rply"]


def test_guards_off_prevents_guard_event():
    """fake-model harness: with just_reply ablated, a tool-less compute
    answer is accepted immediately — no just_reply_check legacy event and
    no guard_fired for it. Control: all guards on, the same script bounces
    once (the rail fires)."""
    rt, _ = _runtime(_Registry([]), [_final("12000")])
    events, cap = _events()
    out = asyncio.run(rt.run("How many widgets? Count exactly.",
                             guards_off=["just_reply"], on_event=cap))
    assert out["status"] == "ok" and out["answer"] == "12000"
    assert not [e for e in events if e["type"] == "just_reply_check"]
    assert not [e for e in events
                if e["type"] == "guard_fired"
                and e["data"]["name"] == "just_reply"]

    rt2, _ = _runtime(_Registry([]), [_final("12000"), _final("16000")])
    events2, cap2 = _events()
    out2 = asyncio.run(rt2.run("How many widgets? Count exactly.",
                               on_event=cap2))
    assert out2["answer"] == "16000"
    assert len([e for e in events2 if e["type"] == "just_reply_check"]) == 1


def test_guards_off_pre_turn_guard(tmp_path):
    """stall_check ablated: a no-progress run never sees the stall-ladder
    rung (the pre-turn registry is filtered too). Same harness as
    test_guard_fired's pre-turn case."""
    import json

    from tests.test_loop_regressions import _tc
    from tools.fs.ops import FsRead
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "b.txt").write_text("b")
    script = [_tc("fs.read", json.dumps({"path": "a.txt"})),
              _tc("fs.read", json.dumps({"path": "b.txt"})),
              _final("done")]
    rt, _ = _runtime(_Registry([], real={"fs.read": FsRead()}), script)
    events, cap = _events()
    out = asyncio.run(rt.run("inspect", work_root=str(tmp_path),
                             guards_off=["stall_check"], on_event=cap))
    assert out["status"] == "ok"
    assert not [e for e in events if e["type"] == "stall_check"]
    # control: same script with all rails on fires rung 1
    rt2, _ = _runtime(_Registry([], real={"fs.read": FsRead()}), script)
    events2, cap2 = _events()
    asyncio.run(rt2.run("inspect", work_root=str(tmp_path), on_event=cap2))
    assert len([e for e in events2 if e["type"] == "stall_check"]) == 1


def test_eval_variant_threads_guards_off(tmp_path, monkeypatch):
    """run_case hands the variant's guards_off to runtime.run."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["ok"])
    store = EvalStore(tmp_path / "eval.db")
    run(eval_runner.run_case(rt, _case(), store,
                             variant={"label": "v",
                                      "guards_off": ["just_reply"]}))
    assert rt.calls[0][1]["guards_off"] == ["just_reply"]
    store.close()
    # default: no ablation → None (all guards)
    rt2 = _FakeRuntime(["ok"])
    store2 = EvalStore(tmp_path / "eval2.db")
    run(eval_runner.run_case(rt2, _case(), store2,
                             variant={"label": "v"}))
    assert rt2.calls[0][1]["guards_off"] is None
    store2.close()


def test_eval_unknown_guard_fails_at_case_load(tmp_path, monkeypatch):
    """A typo'd guard name raises ValueError before the first model call —
    loudly, at case load, so the ablation can never silently run with all
    rails on."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["ok"])
    store = EvalStore(tmp_path / "eval.db")
    with pytest.raises(ValueError, match="unknown guard"):
        run(eval_runner.run_case(rt, _case(), store,
                                 variant={"label": "v",
                                          "guards_off": ["just_rply"]}))
    assert not rt.calls
    store.close()


def test_run_suite_validates_variant_up_front(tmp_path, monkeypatch):
    """The suite fails before spending on case 1 (run_suite's per-case
    crash handler must not turn a bad variant spec into a crash row)."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["ok"])
    store = EvalStore(tmp_path / "eval.db")
    with pytest.raises(ValueError, match="unknown guard"):
        run(eval_runner.run_suite(rt, [_case()], store,
                                  variant={"label": "v",
                                           "guards_off": ["nope"]}))
    assert not rt.calls
    store.close()


def test_deliverable_ablation_still_pins_the_answer():
    """Audit #23 B1: the final_answer pin rode the deliverable guard's
    membership in the ablation-filtered registry, so guards_off=
    ["deliverable"] finished with answer == "" and the ablation column
    graded an artifact. Ablated guards now skip only their CHECK — the
    registry (and the pin's legacy position) stays complete."""
    rt, _ = _runtime(_Registry([]), [_final("the pinned answer")])
    out = asyncio.run(rt.run("answer me", guards_off=["deliverable"]))
    assert out["status"] == "ok" and out["answer"] == "the pinned answer"


# ---- guard_fired telemetry across all three guard phases ------------------

def test_guard_fired_telemetry_all_three_phases(tmp_path):
    import json

    from runtime.tool_base import ToolResult
    from tools.fs.ops import FsRead

    def _collect():
        ev = []

        async def cap(e):
            ev.append(e)
        return ev, cap

    def _fired(events, name):
        return [e for e in events
                if e["type"] == "guard_fired" and e["data"]["name"] == name]

    # 1. pre_turn (stall_check)
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "b.txt").write_text("b")
    rt, _ = _runtime(_Registry([], real={"fs.read": FsRead()}), [
        _tc("fs.read", json.dumps({"path": "a.txt"})),
        _tc("fs.read", json.dumps({"path": "b.txt"})),
        _final("done"),
    ])
    ev1, cap1 = _collect()
    assert asyncio.run(rt.run("inspect", work_root=str(tmp_path), on_event=cap1))["status"] == "ok"
    f1 = _fired(ev1, "stall_check")
    leg1 = [e for e in ev1 if e["type"] == "stall_check"]
    assert len(f1) == 1 and len(leg1) == 1
    assert f1[0]["data"] == {"name": "stall_check", "phase": "pre_turn", "turn": f1[0]["iteration"]}
    assert ev1.index(leg1[0]) < ev1.index(f1[0])

    # 2. post_tool (failure_streak)
    class _CrashRun:
        private = False
        name = "code.run"
        def needs_confirmation(self, args, ctx): return False
        def to_openai_schema(self):
            return {"type": "function", "function": {"name": self.name, "description": "", "parameters": {}}}
        async def execute(self, args, ctx):
            return ToolResult(status="ok", result={"ok": False, "exit_code": 1, "stderr": "boom"})

    rt2, seen2 = _runtime(_Registry([], real={"code.run": _CrashRun()}), [
        _tc("code.run", json.dumps({"command": "try 1"})),
        _tc("code.run", json.dumps({"command": "try 2"})),
        _tc("code.run", json.dumps({"command": "try 3"})),
        _final("done"),
    ])
    ev2, cap2 = _collect()
    assert asyncio.run(rt2.run("run it", work_root=str(tmp_path), on_event=cap2))["status"] == "ok"
    f2 = _fired(ev2, "failure_streak")
    assert len(f2) == 1
    assert f2[0]["data"] == {"name": "failure_streak", "phase": "post_tool", "turn": f2[0]["iteration"]}
    assert any("same error signature" in str(m.get("content"))
               for msgs in seen2 for m in msgs if m.get("role") == "tool")

    # 3. final_answer (empty)
    rt3, _ = _runtime(_Registry([]), [_final(""), _final("done")])
    ev3, cap3 = _collect()
    out3 = asyncio.run(rt3.run("hi", on_event=cap3))
    assert out3["status"] == "ok" and out3["answer"] == "done"
    f3 = _fired(ev3, "empty")
    leg3 = [e for e in ev3 if e["type"] == "empty_final"]
    assert len(f3) == 1 and len(leg3) == 1
    assert f3[0]["data"] == {"name": "empty", "phase": "final_answer", "turn": f3[0]["iteration"]}
    assert ev3.index(leg3[0]) < ev3.index(f3[0])
