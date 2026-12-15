"""Stall ladder vs diagnostics (delta-fail investigation 2026-10-06,
tb-regex-log): six code.check diagnostic turns with DIFFERENT args and
FRESH results found the root cause — then the armed stall hard-stop
blocked the fs.write carrying the diagnosed fix, and wrap_up forced a
final answer stating a fix it wasn't allowed to apply. Fixed two ways:
(a) a code.check-only turn whose calls are all NEW (args not repeated,
result different from the immediately previous check result) is NEUTRAL
on the ladder — identical-repeat check turns still escalate (the "14
identical runs" case the no-product rule was built for); (b) while the
stop is armed, fs.write/fs.edit pass the dispatch gate — a real mutation
disarms via the ladder's own reset. Real loop, fake model (convention:
the scaffolding helpers are copied from test_loop_regressions, not
shared)."""
import asyncio
import json
import tempfile

from runtime.loop import AgentRuntime
from runtime.selector import ToolSelector
from runtime.tool_base import ToolResult

CFG = {
    "orchestrator": {"model": "local-orchestrator", "litellm_base": "http://x:4000"},
    "budgets": {"max_iterations": 40, "max_wall_clock_s": 60.0,
                "max_cost_usd": 1.0, "max_total_tokens": 100000},
    "privacy": {"remote_llm_tools": []},
}


class _Stub:
    """Exec-logging stub; read_only stubs never bump the mutation
    generation (a no-progress turn), mutating ones do (real progress —
    the ladder's own reset signal)."""
    private = False

    def __init__(self, name, log, read_only=True, varying=False):
        self.name = name
        self.read_only = read_only
        self._log = log
        self._varying = varying

    def needs_confirmation(self, args, ctx):
        return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}

    async def execute(self, args, ctx):
        self._log.append(self.name)
        text = f"result for {args}" if self._varying else "same result"
        return ToolResult(status="ok", tool_name=self.name,
                          result={"text": text})


class _Registry:
    def __init__(self, tools):
        self._tools = {t.name: t for t in tools}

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
    """A drivable AgentRuntime: real loop, fake model. Returns (runtime,
    seen) — seen collects the message lists each model turn got."""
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


def _run(log, tools, script):
    reg = _Registry(tools)
    rt, seen = _runtime(reg, script)
    events = []

    async def on_event(ev):
        events.append(ev)
    out = asyncio.run(rt.run("diagnose and fix",
                             work_root=tempfile.mkdtemp(), on_event=on_event))
    return out, events, seen


def _checks(n, start=0):
    """n code.check turns with DISTINCT args (the duplicate guard counts
    exact repeats — vary them)."""
    return [_tc("code.check", json.dumps({"command": f"probe {i}"}))
            for i in range(start, start + n)]


def test_fresh_diagnostics_do_not_escalate():
    """The tb-regex-log shape: code.check-only turns, distinct args AND a
    fresh result every time — diagnostic progress the mutation generation
    can't see. The ladder must not move: no rung events, no hard stop."""
    log = []
    tools = [_Stub("code.check", log, read_only=False, varying=True),
             _Stub("fs.write", log, read_only=False)]
    out, events, seen = _run(log, tools, _checks(7) + [_final("root cause found")])
    assert out["status"] == "ok"
    assert log == ["code.check"] * 7               # nothing refused
    assert not any(e["type"] == "stall_check" for e in events)
    assert not any(e["type"] == "stall_hard_stop" for e in events)


def test_identical_result_check_turns_still_escalate():
    """The case the no-product rule was built for: check turns whose
    results are the SAME as the previous one (even with distinct args —
    nothing learned) still count as no-progress and arm the hard stop."""
    log = []
    tools = [_Stub("code.check", log, read_only=False, varying=False)]
    out, events, seen = _run(log, tools, _checks(7) + [_final("gave up")])
    assert out["status"] == "ok"
    assert any(e["type"] == "stall_hard_stop" and e["data"].get("armed")
               for e in events)


def test_armed_stop_write_passes_and_disarms():
    """Stop armed by no-progress reads: the fs.write carrying the fix goes
    THROUGH the dispatch gate, the mutation disarms the stop via the
    ladder's own reset, and work tools execute again afterwards."""
    log = []
    tools = [_Stub("x.read", log, read_only=True),
             _Stub("fs.write", log, read_only=False)]
    reads = [_tc("x.read", json.dumps({"n": i})) for i in range(6)]
    script = (reads                                # 6 no-progress → armed
              + [_tc("fs.write", '{"path": "fix.py", "content": "fixed"}'),
                 _tc("x.read", '{"n": 6}'),        # disarmed → executes
                 _final("fixed")])
    out, events, seen = _run(log, tools, script)
    assert out["status"] == "ok"
    assert any(e["type"] == "stall_hard_stop" and e["data"].get("armed")
               for e in events)
    assert "fs.write" in log, "the fix write must pass the armed gate"
    assert log.count("x.read") == 7, "work tools run again after the write"


def test_armed_stop_code_check_stays_blocked():
    """The write pass-through doesn't reopen verify-spin: code.check is
    still refused while the stop is armed (an armed stop exists to close
    verify-spin loops, not to feed them)."""
    log = []
    tools = [_Stub("x.read", log, read_only=True),
             _Stub("code.check", log, read_only=False)]
    reads = [_tc("x.read", json.dumps({"n": i})) for i in range(6)]
    script = (reads
              + [_tc("code.check", '{"command": "probe again"}'),
                 _final("gave up")])
    out, events, seen = _run(log, tools, script)
    assert out["status"] == "ok"
    assert any(e["type"] == "stall_hard_stop" and e["data"].get("armed")
               for e in events)
    assert "code.check" not in log, "verify-spin stays closed while armed"
    tool_txt = [m.get("content") or "" for call in seen for m in call]
    assert any("stall hard-stop" in c or "stall_hard_stop" in c
               for c in tool_txt)


class _FailStub(_Stub):
    """web.* stub whose every call errors (timeouts, bot walls)."""
    async def execute(self, args, ctx):
        self._log.append(self.name)
        return ToolResult(status="error", tool_name=self.name,
                          error="connection timeout")


_RESEARCH_QUERIES = [
    "http://pandas-journal.example/red-panda-habitat-survey",
    "http://astro-review.org/cheshire-quasar-catalog",
    "http://linguistics.example.net/tizin-grammar-notes",
    "http://olympics-archive.example/1928-delegation-rosters",
    "http://chemistry-lab.example/cooling-curve-experiments",
    "http://history-books.example/melville-bibliography",
    "http://geology-survey.example/basalt-column-formations",
]


def _fetches(n, tool="web.fetch"):
    """n web turns with GENUINELY distinct args (token-level different
    pages — the near-dup pre-exec guard refuses lookalike args, which is
    its own correct behavior, not the ladder's)."""
    return [_tc(tool, json.dumps({"url": _RESEARCH_QUERIES[i % 7], "n": i}))
            for i in range(n)]


def test_fresh_research_does_not_escalate():
    """The ablation derail shape (2026-10-08: gaia-46719c30 / d0633230 /
    dc22a632): read-only web research with fresh pages every turn IS the
    work — the ladder must stay silent (no rungs, no hard stop)."""
    log = []
    tools = [_Stub("web.fetch", log, read_only=True),
             _Stub("web.search", log, read_only=True)]
    script = ([_tc("web.search", '{"q": "topic 2026"}')]
              + _fetches(6) + [_final("found it")])
    out, events, seen = _run(log, tools, script)
    assert out["status"] == "ok"
    assert log == ["web.search"] + ["web.fetch"] * 6   # nothing refused
    assert not any(e["type"] == "stall_check" for e in events)
    assert not any(e["type"] == "stall_hard_stop" for e in events)


def test_repeat_research_turns_still_escalate():
    """Identical-args re-fetches are no-progress, research neutrality or
    not (the near-dup guard's territory stays untouched): the ladder
    advances and the hard stop arms."""
    log = []
    tools = [_Stub("web.fetch", log, read_only=True)]
    same = [_tc("web.fetch", '{"url": "http://site/same"}') for _ in range(7)]
    out, events, seen = _run(log, tools, same + [_final("stuck")])
    assert out["status"] == "ok"
    assert any(e["type"] == "stall_hard_stop" and e["data"].get("armed")
               for e in events)


def test_failed_research_turns_still_escalate():
    """Failed fetches (timeouts, bot walls) are no progress even with
    distinct args — neutrality requires an ok result."""
    log = []
    tools = [_FailStub("web.fetch", log, read_only=True)]
    out, events, seen = _run(log, tools, _fetches(7) + [_final("blocked")])
    assert out["status"] == "ok"
    assert any(e["type"] == "stall_hard_stop" and e["data"].get("armed")
               for e in events)


def test_rotating_diagnostics_switch_strategy_before_hard_stop():
    class Alternating(_Stub):
        async def execute(self, args, ctx):
            self._log.append(self.name)
            return ToolResult("ok", {"stdout": str(len(self._log) % 2), "elapsed": len(self._log)})

    log = []
    _, events, _ = _run(log, [Alternating("code.check", log, read_only=False)],
                        _checks(10) + [_final()])
    pivot = next(i for i, e in enumerate(events) if e["type"] == "task_state" and e["data"]["advice"])
    stop = next(i for i, e in enumerate(events) if e["type"] == "stall_hard_stop")
    assert pivot < stop and events[pivot]["data"]["stagnant"] == 3


def test_extended_diagnostics_prompt_without_escalating():
    log = []
    _, events, _ = _run(log, [_Stub("code.check", log, read_only=False, varying=True)],
                        _checks(12) + [_final()])
    assert [e["data"]["diagnostic_turns"] for e in events
            if e["type"] == "task_state" and e["data"]["advice"]] == [6, 12]
    assert not any(e["type"] == "stall_check" for e in events)


def test_ladder_prompts_even_when_fresh_results_break_streak():
    class Read(_Stub):
        async def execute(self, args, ctx):
            self._log.append(self.name)
            return ToolResult("ok", {"content": str(len(self._log))})

    log = []
    _, events, seen = _run(log, [Read("fs.read", log)],
                           [_tc("fs.read", json.dumps({"path": f"x{i}"})) for i in range(6)]
                           + [_final()])
    pivots = [i for i, e in enumerate(events)
              if e["type"] == "stall_check" and e["data"].get("strategy")]
    stop = next(i for i, e in enumerate(events) if e["type"] == "stall_hard_stop")
    assert len(pivots) == 1 and pivots[0] < stop
    assert events[pivots[0]]["data"]["rung"] == 2
    assert any("Switch strategy" in str(m["content"]) for m in seen[-1])


def test_assumption_check_once_and_ablation(tmp_path):
    for off in ([], ["assumption_check"], ["task_state"]):
        log = []
        rt, _ = _runtime(_Registry([_Stub("code.check", log, varying=True)]),
                         _checks(3) + [_final("I used up to 2 steps."), _final("Exactly two steps.")])
        events = []

        async def collect(ev):
            events.append(ev)

        out = asyncio.run(rt.run("Take exactly two steps per turn.", work_root=str(tmp_path),
                                 guards_off=off, on_event=collect))
        checks = [e for e in events if e["type"] == "assumption_check"]
        assert len(checks) == int(not off)
        assert out["answer"] == ("I used up to 2 steps." if off else "Exactly two steps.")


def test_research_synthesis_nudge_fires_once_and_respects_skips():
    from types import SimpleNamespace

    from runtime.budget import Budget
    from runtime.run_state import RunState
    from runtime.turn_guards import ResearchSynthesisGuard, ToolCallView

    def _mk_state():
        return RunState(budget=Budget(
            max_iterations=10, max_wall_clock_s=0.0,
            max_cost_usd=0.0, max_total_tokens=0))

    def _mk_guard(available=True):
        registry = SimpleNamespace(get=lambda name: object() if available else None)
        tctx = SimpleNamespace(
            lg_cfg={"research_delegate_after": 2}, depth=0,
            runtime=SimpleNamespace(registry=registry))
        return ResearchSynthesisGuard(tctx)

    call = ToolCallView(name="web.search", args={},
                        result=ToolResult(status="ok", result={}))

    rs = _mk_state()
    rs.web_calls = 2
    guard = _mk_guard()
    hint = asyncio.run(guard.check(rs, call))
    assert "specialist.delegate(strength='research')" in hint
    assert "Include the gathered evidence" in hint
    assert "do not restart the research from scratch" in hint
    rs.web_calls = 3
    assert asyncio.run(guard.check(rs, call)) is None

    rs_del = _mk_state()
    rs_del.web_calls = 2
    rs_del.delegated = True
    assert asyncio.run(_mk_guard().check(rs_del, call)) is None

    rs_unavail = _mk_state()
    rs_unavail.web_calls = 2
    assert asyncio.run(_mk_guard(available=False).check(rs_unavail, call)) is None
