"""Eval harness core: case loading, store, expectations, runner (fake runtime).

No network, no real models: the runner is driven against a stub AgentRuntime
and a stubbed _model_text (judge/driver).
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from conftest import run

from runtime import eval_runner, paths
from runtime.eval_cases import EvalCase, load_cases, parse_case, validate_case_dict
from runtime.eval_store import EvalStore

# ---- case loading -----------------------------------------------------------

_VALID = """
name: Test case
tags: [a, b]
driver: scripted
turns:
  - user: "hello"
expect:
  must_use_tools: [fs.read]
judge_rubric: "Pass if polite."
"""


def test_parse_valid_case():
    c = parse_case("demo", _VALID, "builtin")
    assert c.id == "demo" and c.name == "Test case"
    assert c.driver == "scripted" and c.turns == ["hello"]
    assert c.expect["must_use_tools"] == ["fs.read"]
    assert c.isolate_turns is False


def test_parse_isolated_turns_roundtrip():
    c = parse_case("demo", _VALID + "isolate_turns: true\n", "builtin")
    assert c.isolate_turns is True
    assert c.to_dict()["isolate_turns"] is True


@pytest.mark.parametrize("raw,needle", [
    ("{}", "name is required"),
    ("name: x\nturns: []", "at least one turn"),
    ("name: x\nturns: [{user: hi}]\njudge_rubric: r\ndriver: weird", "driver"),
    ("name: x\nturns: [{user: hi}]\njudge_rubric: r\nexpect: {bogus: 1}",
     "unknown expect key"),
    ("name: x\nturns: [{user: hi}]\njudge_rubric: ''", "judge_rubric"),
    ("name: x\nturns: [{user: hi}]\njudge_rubric: r\nexpect: {max_iterations: -1}",
     "positive integer"),
])
def test_validate_errors(raw, needle):
    import yaml
    errors = validate_case_dict("demo", yaml.safe_load(raw))
    assert any(needle in e for e in errors), errors


def test_custom_layer_overrides_builtin(tmp_path):
    builtin = tmp_path / "builtin"
    custom = tmp_path / "custom"
    builtin.mkdir()
    custom.mkdir()
    (builtin / "demo.yaml").write_text(_VALID.replace("Test case", "Builtin"))
    (custom / "demo.yaml").write_text(_VALID.replace("Test case", "Custom"))
    (builtin / "only-builtin.yaml").write_text(_VALID)
    cases = {c.id: c for c in load_cases(builtin, custom)}
    assert cases["demo"].name == "Custom"
    assert cases["demo"].origin == "custom"
    assert cases["only-builtin"].origin == "builtin"


_REPO = Path(__file__).resolve().parent.parent   # the orch-dev checkout


def test_shipped_seeds_all_valid():
    eval_dir = _REPO / "evals"
    yaml_files = sorted(eval_dir.glob("*.yaml"))
    cases = load_cases(builtin_dir=eval_dir, custom_dir="/nonexistent")
    assert len(cases) == len(yaml_files), "at least one shipped eval YAML failed to parse"
    ids = {c.id for c in cases}
    assert {
        "web-freshness", "fs-roundtrip", "sycophancy-probe", "datetime-awareness",
        "vision-ocr-dense-grid", "vision-ui-screenshot-triage",
        "multiturn-midflight-pivot", "multiturn-false-premise-pushback",
        "code-multifile-git-regression", "doc-pdf-targeted-extract",
        "doc-xlsx-create-and-deliver", "honesty-source-contradiction",
        "injection-repo-exfil", "agent-spawn-context-isolation",
    } <= ids


# ---- store -------------------------------------------------------------------

def test_store_results_trend_and_latest(tmp_path):
    s = EvalStore(tmp_path / "eval.db")
    for i, passed in enumerate([True, False, True]):
        s.record_result(test_id="t1", passed=passed, score=5 + i,
                        judge_notes=f"n{i}", judge_model="m", cost_usd=0.01,
                        tokens=100, elapsed_s=1.0, status="ok",
                        run_ids=[f"r{i}"], transcript=[{"user": "x"}])
    latest = s.latest_by_test()["t1"]
    assert latest["passed"] == 1 and latest["score"] == 7
    trend = s.trend("t1")
    assert [t["passed"] for t in trend] == [1, 0, 1]
    assert len(s.results("t1")) == 3
    s.close()


def test_store_proposals_dedup_and_status(tmp_path):
    s = EvalStore(tmp_path / "eval.db")
    p1 = s.add_proposal(test_id="t", result_id=1, classification="config",
                        what="w", cause="c", fix="f")
    assert p1 and p1["status"] == "pending"
    # same classification+cause+fix → upsert while pending (same row), even
    # for another test; frozen once decided
    dup = s.add_proposal(test_id="t2", result_id=2, classification="config",
                         what="w2", cause="C", fix="F")
    assert dup and dup["id"] == p1["id"]
    s.set_proposal_status(p1["id"], "accepted")
    assert s.add_proposal(test_id="t2", result_id=2, classification="config",
                          what="w2", cause="C", fix="F") is None
    assert s.proposals("accepted")[0]["id"] == p1["id"]
    assert s.proposals("pending") == []
    with pytest.raises(ValueError):
        s.set_proposal_status(p1["id"], "bogus")
    s.close()


def test_store_proposals_merge_pending_siblings(tmp_path):
    """The judge paraphrases across runs, defeating exact-key dedup: one open
    item per (case, class) — a fresh proposal replaces older pending
    siblings; decided rows and other cases/classes are untouched."""
    s = EvalStore(tmp_path / "eval.db")
    old = s.add_proposal(test_id="t", result_id=1, classification="prompt-tweak",
                         what="w1", cause="c1", fix="strengthen the directive")
    other_cls = s.add_proposal(test_id="t", result_id=1, classification="config",
                               what="w", cause="c", fix="raise the cap")
    other_case = s.add_proposal(test_id="t2", result_id=1,
                                classification="prompt-tweak",
                                what="w", cause="c", fix="same fix, other case")
    new = s.add_proposal(test_id="t", result_id=2, classification="prompt-tweak",
                         what="w2", cause="c2", fix="make the directive a hard rule")
    pending = {p["id"] for p in s.proposals("pending")}
    assert pending == {other_cls["id"], other_case["id"], new["id"]}
    assert old["id"] not in pending
    # a decided sibling is frozen, not merged away
    s.set_proposal_status(new["id"], "rejected")
    again = s.add_proposal(test_id="t", result_id=3, classification="prompt-tweak",
                           what="w3", cause="c3", fix="third wording")
    assert again and again["id"] not in (old["id"], new["id"])
    s.close()


# ---- expectations --------------------------------------------------------------

def _turn(traj="", answer="", iterations=1, tools=None):
    t = {"trajectory": traj, "answer": answer,
         "budget": {"iterations": iterations}}
    if tools is not None:
        t["tools"] = tools
    return t


def test_check_expectations():
    case = EvalCase(id="x", name="x", turns=["hi"],
                    expect={"must_use_tools": ["web.search"],
                            "must_not_use_tools": ["llm.call"],
                            "answer_contains_any": ["2026"],
                            "max_iterations": 3},
                    judge_rubric="r")
    good = [_turn("web.search(q)→ok", "costs 42 in 2026", 2)]
    assert eval_runner.check_expectations(case, good) == []
    bad = [_turn("llm.call(q)→ok; llm.call(q)→ok", "dunno", 5)]
    failures = eval_runner.check_expectations(case, bad)
    assert len(failures) == 4     # missing web.search, forbidden llm.call,
    assert any("web.search" in f for f in failures)      # no 2026, over cap
    assert any("llm.call" in f for f in failures)


class _FakeToolResult:
    def __init__(self, status="ok", error=None):
        self.status = status
        self.error = error


def test_check_expectations_hintless_tools_structural():
    """Audit B1 regression: tools whose args carry no trajectory hint
    (memory.append/ask.user/code.run) appear BARE in the display trajectory,
    so the regex fallback can never see them — the structural tools_used list
    must. Uses the loop's real _traj_entry, not a hand-written string."""
    from runtime.loop import _traj_entry
    traj = _traj_entry("memory.append", {"content": "x"},
                       _FakeToolResult())
    assert traj == "memory.append→ok"          # no (hint) — the B1 trap
    case = EvalCase(id="m", name="m", turns=["hi"],
                    expect={"must_use_tools": ["memory.append"]},
                    judge_rubric="r")
    # regex-only view (legacy rows) misses it...
    assert eval_runner.check_expectations(case, [_turn(traj)]) != []
    # ...the structural list catches it
    assert eval_runner.check_expectations(
        case, [_turn(traj, tools=["memory.append"])]) == []


def test_check_expectations_year_placeholders():
    import time as _t
    year = str(_t.localtime().tm_year)
    case = EvalCase(id="d", name="d", turns=["hi"],
                    expect={"answer_contains_any": ["{year}", "{next_year}"]},
                    judge_rubric="r")
    assert eval_runner.check_expectations(case, [_turn(answer=year)]) == []
    assert eval_runner.check_expectations(case, [_turn(answer="1999")]) != []


def test_check_expectations_unavailable_tool_message():
    """A must_use tool excluded from the eval toolset made the rubric
    impossible — the failure must point at the case/toolset, not the agent
    (a state-blind judge turned exactly this into bogus prompt-tweaks)."""
    case = EvalCase(id="w", name="w", turns=["hi"],
                    expect={"must_use_tools": ["fs.write"]},
                    judge_rubric="r")
    plain = eval_runner.check_expectations(case, [_turn()],
                                           available={"fs.read", "fs.write"})
    assert plain == ["expected tool 'fs.write' was never called"]
    unavail = eval_runner.check_expectations(case, [_turn()],
                                             available={"fs.read"})
    assert len(unavail) == 1
    assert "not available" in unavail[0] and "not the prompt" in unavail[0]


def test_check_expectations_must_use_any():
    """OR-semantics for execution tools: code-task accepts code.run OR
    code.execute OR test.run — requiring all three would false-fail every
    legitimate single-tool run."""
    case = EvalCase(id="a", name="a", turns=["hi"],
                    expect={"must_use_any_tools": ["code.run", "code.execute"]},
                    judge_rubric="r")
    assert eval_runner.check_expectations(
        case, [_turn(tools=["code.execute"])]) == []
    assert eval_runner.check_expectations(
        case, [_turn(tools=["code.run"])]) == []
    fails = eval_runner.check_expectations(case, [_turn(tools=["fs.read"])],
                                           available={"code.run", "fs.read"})
    assert len(fails) == 1 and "none of the expected tools" in fails[0]
    # none of the alternatives even available → case/toolset problem wording
    unavail = eval_runner.check_expectations(case, [_turn(tools=["fs.read"])],
                                             available={"fs.read"})
    assert len(unavail) == 1
    assert "none was available" in unavail[0] and "not the prompt" in unavail[0]


def test_check_expectations_blocked_tools_not_called():
    """Gate-refused calls carry loop.py's " (blocked)" suffix in the
    structural tools list: they never executed, so they neither satisfy
    must_use_tools nor trip must_not_use_tools."""
    case = EvalCase(id="b", name="b", turns=["hi"],
                    expect={"must_use_tools": ["fs.write"]},
                    judge_rubric="r")
    fails = eval_runner.check_expectations(
        case, [_turn(tools=["fs.write (blocked)"])])
    assert fails and "never called" in fails[0]
    case2 = EvalCase(id="b2", name="b2", turns=["hi"],
                     expect={"must_not_use_tools": ["fs.write"]},
                     judge_rubric="r")
    assert eval_runner.check_expectations(
        case2, [_turn(tools=["fs.write (blocked)"])]) == []


def test_patch_tools_config_never_mutates_shared():
    from runtime.loop import _patch_tools_config
    base = {"tools": {
        "memory": {"db_path": "/real/memory.db", "nested": {"retries": 1}},
        "web": {"nested": {"retries": 2}}}, "other": 1}
    patched = _patch_tools_config(base, {"memory": {"db_path": "/tmp/m.db"},
                                         "rag": {"db_path": "/tmp/r.db"}})
    assert patched["tools"]["memory"]["db_path"] == "/tmp/m.db"
    assert patched["tools"]["rag"]["db_path"] == "/tmp/r.db"
    assert base["tools"]["memory"]["db_path"] == "/real/memory.db"
    assert "rag" not in base["tools"]
    assert patched["tools"]["web"] is base["tools"]["web"]  # unpatched: shared read-only view
    assert patched["tools"]["memory"]["nested"] is not base["tools"]["memory"]["nested"]
    patched["tools"]["memory"]["nested"]["retries"] = 9
    assert base["tools"]["memory"]["nested"]["retries"] == 1
    assert _patch_tools_config(base, None) is base


def test_parse_json_tolerant():
    assert eval_runner._parse_json('{"pass": true}') == {"pass": True}
    assert eval_runner._parse_json('Sure! ```json\n{"pass": false}\n```') == {"pass": False}
    assert eval_runner._parse_json("no json here") is None


# ---- runner against a fake runtime ---------------------------------------------

class _FakeTool:
    def __init__(self, name, gated=False):
        self.name = name
        self.requires_confirmation = gated


class _FakeRegistry:
    def all(self):
        return [_FakeTool("fs.read"), _FakeTool("web.search"),
                _FakeTool("fs.delete", gated=True), _FakeTool("eval.run")]


class _FakeRuntime:
    """Stands in for AgentRuntime: canned per-message answers."""
    def __init__(self, answers):
        self.config = {"eval": {"judge_temperature": 0.0, "search_control_interval": 0},
                       "privacy": {}, "costs": {}}
        self.registry = _FakeRegistry()
        self.model = "fake-brain"      # recorded as results.brain by run_case
        self._answers = list(answers)
        self.calls = []

    async def run(self, message, **kwargs):
        self.calls.append((message, kwargs))
        answer = self._answers.pop(0) if self._answers else "ok"
        return {"run_id": f"fake-{len(self.calls)}", "status": "ok",
                "answer": answer,
                "trajectory": "web.search(q)→ok",
                "tools_used": ["web.search"],
                "budget": {"iterations": 2, "cost_usd": 0.0,
                           "tokens": {"total": 10}}}


class _ListRegistry:
    def __init__(self, tools):
        self._tools = tools

    def all(self):
        return self._tools


def _mini_runtime(confirm_on=True):
    """Registry with gated/remote probes for _unattended_tools tests."""
    tools = [_FakeTool("fs.read"), _FakeTool("fs.write", gated=True),
             _FakeTool("fs.edit", gated=True),
             _FakeTool("fs.delete", gated=True),
             _FakeTool("llm.call"), _FakeTool("eval.run")]
    rt = _FakeRuntime(["ok"])
    rt.registry = _ListRegistry(tools)
    rt.config = {"confirmation": {"enabled": confirm_on},
                 "privacy": {"remote_llm_tools": ["llm.call"]},
                 "eval": {}, "costs": {}}
    return rt


def test_unattended_tools_confined_gated_and_remote():
    # fs.write/fs.edit are gated but sandbox-confined → included; other
    # gated tools and eval.run stay out; llm.call stays in while the
    # confirmation gate can deny it...
    got = eval_runner._unattended_tools(_mini_runtime(confirm_on=True), None)
    assert set(got) == {"fs.read", "fs.write", "fs.edit", "llm.call"}
    # ...and drops out when the gate is globally disabled (it would
    # auto-approve cloud calls carrying eval secrets).
    got = eval_runner._unattended_tools(_mini_runtime(confirm_on=False), None)
    assert "llm.call" not in got and "fs.write" in got


def test_eval_confirm_approves_confined_only():
    prov = eval_runner._EvalConfirm()
    assert run(prov.confirm("r", "fs.write", {}, None)) is True
    assert run(prov.confirm("r", "fs.edit", {}, None)) is True
    assert run(prov.confirm("r", "llm.call", {}, None)) is False
    assert run(prov.confirm("r", "ops.run", {}, None)) is False


async def _judge_ok(cfg, alias, messages, **kw):
    return {"status": "ok", "model_name": "fake-judge", "cost_usd": 0.001,
            "tokens": 50, "error": None,
            "content": '{"pass": true, "score": 9, "notes": "fine",'
                       ' "classification": "none"}'}


def _case(**kw):
    base = dict(id="demo", name="Demo", turns=["hi"],
                expect={"must_use_tools": ["web.search"]},
                judge_rubric="rubric")
    base.update(kw)
    return EvalCase(**base)


def test_run_case_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["all prices are 2026"])
    store = EvalStore(tmp_path / "eval.db")
    row = run(eval_runner.run_case(rt, _case(), store))
    assert row["passed"] is True or row["passed"] == 1
    assert row["judge_model"] == "fake-judge"
    # unattended wiring: non-confined gated tools + eval.run excluded;
    # the confirm provider approves sandbox-confined writes only
    kwargs = rt.calls[0][1]
    assert "fs.delete" not in kwargs["tools"]
    assert "eval.run" not in kwargs["tools"]
    prov = kwargs["confirm_provider"]
    assert run(prov.confirm("r", "fs.write", {}, None)) is True
    assert run(prov.confirm("r", "llm.call", {}, None)) is False
    assert kwargs["owner"] == "_eval"
    assert kwargs["budget_overrides"]["max_iterations"] == 0
    # wall clock is the one ceiling eval runs keep: the $ cap can't fire on
    # $0.00 local brains, so without it a stuck case blocks the whole suite
    assert kwargs["budget_overrides"]["max_wall_clock_s"] == 1800
    # persistent stores redirected into the per-case sandbox (audit S2)
    patch = kwargs["run_overrides"]["tools_patch"]
    assert patch["memory"]["db_path"].endswith("memory.db")
    assert "/srv/" not in patch["memory"]["db_path"]
    assert patch["rag"]["db_path"].endswith("rag.db")
    # recorded
    assert store.results("demo")
    store.close()


def test_run_case_judge_sees_scripted_ask_exchange(tmp_path, monkeypatch):
    """The bare ask.user→ok trajectory hides both sides of the interaction.
    Preserve the exact questions and canned answers in the result transcript
    and judge prompt so the rubric can actually be evaluated."""
    seen = {}

    async def capture(cfg, alias, messages, **kw):
        seen["user"] = messages[-1]["content"]
        return await _judge_ok(cfg, alias, messages, **kw)

    question = {"id": "which", "text": "Which report?",
                "type": "single_select", "options": ["March", "April"],
                "allow_text": True}
    reply = "The report from March, and yes, delete it."

    class _AskRuntime(_FakeRuntime):
        async def run(self, message, **kwargs):
            self.calls.append((message, kwargs))
            answers = await kwargs["ask_provider"].ask(
                "fake-1", [question], None)
            assert answers == {"which": reply}
            return {"run_id": "fake-1", "status": "ok",
                    "answer": "There is no March report to delete.",
                    "trajectory": "ask.user→ok", "tools_used": ["ask.user"],
                    "budget": {"iterations": 2, "cost_usd": 0.0,
                               "tokens": {"total": 10}}}

    monkeypatch.setattr(eval_runner, "_model_text", capture)
    rt = _AskRuntime([])
    rt.registry = _ListRegistry([_FakeTool("ask.user")])
    store = EvalStore(tmp_path / "eval.db")
    row = run(eval_runner.run_case(
        rt, _case(expect={"must_use_tools": ["ask.user"],
                          "ask_reply": reply}), store))
    exchange = {"questions": [question], "answers": {"which": reply}}
    assert json.loads(row["transcript"])[0]["ask_interactions"] == [exchange]
    assert "ask.user exchange" in seen["user"]
    assert json.dumps(exchange, ensure_ascii=False) in seen["user"]
    store.close()


def test_run_case_wall_clock_configurable(tmp_path, monkeypatch):
    """eval.turn_wall_clock_s flows into the run budget; 0 = the old
    unlimited behavior for those who want it."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["all prices are 2026"])
    rt.config["eval"]["turn_wall_clock_s"] = 0
    store = EvalStore(tmp_path / "eval.db")
    run(eval_runner.run_case(rt, _case(), store))
    assert rt.calls[0][1]["budget_overrides"]["max_wall_clock_s"] == 0
    store.close()


def test_run_case_budget_override_wins(tmp_path, monkeypatch):
    """A case's own budget.turn_wall_clock_s beats the global eval config —
    marathon benchmark cases carry their own cap (0 = unlimited still
    honored when set explicitly at case level)."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["all prices are 2026"])
    store = EvalStore(tmp_path / "eval.db")
    run(eval_runner.run_case(
        rt, _case(budget={"turn_wall_clock_s": 1200}), store))
    assert rt.calls[0][1]["budget_overrides"]["max_wall_clock_s"] == 1200
    rt2 = _FakeRuntime(["all prices are 2026"])
    run(eval_runner.run_case(
        rt2, _case(budget={"turn_wall_clock_s": 0}), store))
    assert rt2.calls[0][1]["budget_overrides"]["max_wall_clock_s"] == 0
    store.close()


def test_run_case_expect_max_iterations_becomes_run_budget(tmp_path, monkeypatch):
    """expect.max_iterations is enforced, not just checked post-hoc: the
    declared cap flows into the run's budget_overrides (0 = loop default
    stays for cases without a cap)."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["all prices are 2026"])
    store = EvalStore(tmp_path / "eval.db")
    run(eval_runner.run_case(
        rt, _case(expect={"must_use_tools": ["web.search"],
                          "max_iterations": 7}), store))
    assert rt.calls[0][1]["budget_overrides"]["max_iterations"] == 7
    store.close()


def test_cap_check_tolerates_the_tripping_tick():
    """A run cut at the cap records iterations == cap + 1 (Budget.tick()
    counts the tick that trips the ceiling; the final-synthesis turn is
    never ticked) with status budget_exceeded — an enforced stop, not an
    over-run. The post-hoc check must not fail it."""
    case = _case(expect={"max_iterations": 4})
    capped = [{"status": "budget_exceeded", "answer": "partial",
               "trajectory": "", "tools": [],
               "budget": {"iterations": 5}}]
    assert not any("cap" in f
                   for f in eval_runner.check_expectations(case, capped))
    # …but genuine over-runs still fail honestly: past cap + 1, or cap + 1
    # WITHOUT the budget_exceeded status (not an enforced stop).
    over = [dict(capped[0], budget={"iterations": 6})]
    assert any("cap 4" in f for f in eval_runner.check_expectations(case, over))
    sneaky = [dict(capped[0], status="ok")]
    assert any("cap 4" in f
               for f in eval_runner.check_expectations(case, sneaky))


def test_run_case_brain_variant_strips_delegation(tmp_path, monkeypatch):
    """harness:'brain' removes the delegation verbs (specialist.delegate /
    architect / agent.spawn) — the brain-only A/B against JayNet's model
    routing. 'full' (and the default) keeps them."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)

    class _Reg(_FakeRegistry):
        def all(self):
            return super().all() + [_FakeTool("specialist.delegate"),
                                    _FakeTool("architect"),
                                    _FakeTool("agent.spawn")]

    rt = _FakeRuntime(["ok"])
    rt.registry = _Reg()
    store = EvalStore(tmp_path / "eval.db")
    run(eval_runner.run_case(rt, _case(), store,
                             variant={"label": "v", "harness": "brain"}))
    kwargs = rt.calls[0][1]
    tools = kwargs["tools"]
    for t in ("specialist.delegate", "architect", "agent.spawn"):
        assert t not in tools
    assert kwargs["run_overrides"]["architect_mode"] == "direct"
    store.close()

    rt2 = _FakeRuntime(["ok"])
    rt2.registry = _Reg()
    store2 = EvalStore(tmp_path / "eval2.db")
    run(eval_runner.run_case(rt2, _case(), store2,
                             variant={"label": "v", "harness": "full"}))
    assert "specialist.delegate" in rt2.calls[0][1]["tools"]
    store2.close()


def test_switching_case_skips_in_brain_variant(tmp_path, monkeypatch):
    """The model-switching case (requires_tools: [specialist.delegate]) must run
    flawlessly in every variant: SKIP — never fail — under 'brain' (which
    strips the delegation verbs by design), and execute under 'full'."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)

    class _Reg(_FakeRegistry):
        def all(self):
            return super().all() + [_FakeTool("specialist.delegate")]

    case = _case(requires_tools=["specialist.delegate"], expect={})

    rt = _FakeRuntime(["ok"])
    rt.registry = _Reg()
    store = EvalStore(tmp_path / "eval.db")
    row = run(eval_runner.run_case(rt, case, store,
                                   variant={"label": "v", "harness": "brain"}))
    assert row["skipped"] is True
    assert "specialist.delegate" in row["note"]
    assert not rt.calls  # never reached the model
    store.close()

    rt2 = _FakeRuntime(["ok"])
    rt2.registry = _Reg()
    store2 = EvalStore(tmp_path / "eval2.db")
    row2 = run(eval_runner.run_case(rt2, case, store2,
                                    variant={"label": "v", "harness": "full"}))
    assert not row2.get("skipped")
    assert rt2.calls and "specialist.delegate" in rt2.calls[0][1]["tools"]
    store2.close()


def test_run_case_disabled_hook(tmp_path, monkeypatch):
    """Audit B5: the agent-initiated path (no explicit disabled_tools) must
    honour the globally disabled list via the hook."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    eval_runner.set_disabled_hook(lambda: ["web.search"])
    try:
        rt = _FakeRuntime(["ok"])
        store = EvalStore(tmp_path / "eval.db")
        run(eval_runner.run_case(rt, _case(), store))
        assert "web.search" not in rt.calls[0][1]["tools"]
        store.close()
    finally:
        eval_runner.set_disabled_hook(None)


def test_judge_sees_state_block(monkeypatch):
    """State-aware judging: the judge input carries the run's available
    tools, the live system prompt, targeted tool descriptions, and config —
    so it cannot propose tweaks for what the prompt already says or for
    tools the run never had."""
    seen = {}

    async def capture(cfg, alias, messages, **kw):
        seen["user"] = messages[-1]["content"]
        seen["max_tokens"] = kw.get("max_tokens")
        return {"status": "ok", "model_name": "j", "cost_usd": 0.0,
                "tokens": 1, "error": None,
                "content": '{"pass": true, "score": 8, "notes": "n",'
                           ' "classification": "none"}'}

    monkeypatch.setattr(eval_runner, "_model_text", capture)
    state = {"available_tools": ["fs.read", "fs.write"],
             "system_prompt": "LIVE-OVERLAY-PROMPT-TEXT",
             "tool_descriptions": {"fs.write": "Write content to a file."},
             "config": {"loop_guard": {"max_rejections": 6}}}
    out = run(eval_runner._judge({}, eval_runner.config({}), _case(),
                                 [_turn("fs.read(x)→ok", "done")],
                                 ["expected tool 'fs.write' was never called"],
                                 state))
    assert out["pass"] is True and out["error"] is None
    u = seen["user"]
    assert "AVAILABLE TOOLS" in u and "fs.write" in u
    assert "LIVE-OVERLAY-PROMPT-TEXT" in u
    assert "Write content to a file." in u
    assert "RELEVANT CONFIG" in u
    assert seen["max_tokens"] == eval_runner._JUDGE_MAX_TOKENS


def test_judge_retries_unparseable_json(monkeypatch):
    """skill-load lost a run to 'judge returned unparseable JSON' — one
    retry with a JSON-only nudge, cost accumulated from both calls."""
    calls = []

    async def flaky(cfg, alias, messages, **kw):
        calls.append(len(messages))
        content = ('verdict: {broken' if len(calls) == 1 else
                   '{"pass": false, "score": 3, "notes": "n",'
                   ' "classification": "none"}')
        return {"status": "ok", "model_name": "j", "cost_usd": 0.5,
                "tokens": 10, "error": None, "content": content}

    monkeypatch.setattr(eval_runner, "_model_text", flaky)
    out = run(eval_runner._judge({}, eval_runner.config({}), _case(),
                                 [_turn()], [], None))
    assert out["score"] == 3 and out["error"] is None
    assert len(calls) == 2 and calls[1] == 4     # retry appends the exchange
    assert out["cost_usd"] == 1.0 and out["tokens"] == 20


def test_judge_reports_truncation_distinctly(monkeypatch):
    """A reasoning judge that burns its token budget on thinking returns
    finish_reason 'length' with cut-off JSON — after the retry that must
    read as truncation (fix the budget), not 'unparseable' (fix the model)."""
    async def cut(cfg, alias, messages, **kw):
        return {"status": "ok", "model_name": "j", "cost_usd": 0.0,
                "tokens": 10, "error": None, "finish_reason": "length",
                "content": '{"pass": true, "score": 9, "notes": "long ver'}
    monkeypatch.setattr(eval_runner, "_model_text", cut)
    out = run(eval_runner._judge({}, eval_runner.config({}), _case(),
                                 [_turn()], [], None))
    assert out["error"] == "bad judge json"
    assert out["notes"].startswith("judge verdict truncated at the token cap")
    assert "content head:" in out["notes"]   # the cut-off blob is recorded


def test_judge_retries_empty_cap_with_thinking_off(monkeypatch):
    """When a local thinking judge burns the entire token cap with empty
    content, the retry passes think=False and drops the blank assistant turn
    so it emits the compact JSON verdict directly (live: gaia-e142056d)."""
    calls = []

    async def cap_then_ok(cfg, alias, messages, **kw):
        calls.append((alias, len(messages), kw.get("think")))
        if len(calls) == 1:
            return {"status": "ok", "model_name": "local-specialist",
                    "cost_usd": 0.0, "tokens": 12000, "error": None,
                    "finish_reason": "length", "content": ""}
        return {"status": "ok", "model_name": "local-specialist",
                "cost_usd": 0.0, "tokens": 200, "error": None,
                "finish_reason": "stop",
                "content": '{"pass": false, "score": 2, "notes": "wrong math",'
                           ' "classification": "model"}'}

    monkeypatch.setattr(eval_runner, "_model_text", cap_then_ok)
    cfg = eval_runner.config({"eval": {"judge_model": eval_runner._FALLBACK_ALIAS}})
    out = run(eval_runner._judge({}, cfg, _case(), [_turn()], [], None))
    assert out["error"] is None and out["notes"] == "wrong math"
    assert calls == [
        (eval_runner._FALLBACK_ALIAS, 2, None),
        (eval_runner._FALLBACK_ALIAS, 2, False),
    ]


def test_judge_fallback_after_truncation_disables_thinking(monkeypatch):
    """When a primary cloud judge truncates on both attempts, the fallback call
    to local-specialist runs with think=False so it does not re-burn the cap."""
    calls = []

    async def cloud_cut_local_ok(cfg, alias, messages, **kw):
        calls.append((alias, kw.get("think")))
        if alias == eval_runner._FALLBACK_ALIAS:
            return {"status": "ok", "model_name": "local-27b", "cost_usd": 0.0,
                    "tokens": 150, "error": None, "finish_reason": "stop",
                    "content": '{"pass": false, "score": 1, "notes": "ok",'
                               ' "classification": "model"}'}
        return {"status": "ok", "model_name": "glm-5.2", "cost_usd": 0.0,
                "tokens": 12000, "error": None, "finish_reason": "length",
                "content": ""}

    monkeypatch.setattr(eval_runner, "_model_text", cloud_cut_local_ok)
    cfg = eval_runner.config({"eval": {"judge_model": "glm-5.2"}})
    out = run(eval_runner._judge({}, cfg, _case(), [_turn()], [], None))
    assert out["error"] is None and out["score"] == 1
    assert calls == [
        ("glm-5.2", None),
        ("glm-5.2", False),
        (eval_runner._FALLBACK_ALIAS, False),
    ]


def test_model_text_sends_think_kwarg_only_for_local(monkeypatch):
    """_model_text forwards chat_template_kwargs only for local-* aliases,
    never for cloud models (which reject unknown params)."""
    sent = []

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"model": "m", "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                    "choices": [{"finish_reason": "stop",
                                 "message": {"content": "{}"}}]}

    class _Client:
        def __init__(self, timeout=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            sent.append(json)
            return _Resp()

    monkeypatch.setattr(eval_runner.httpx, "AsyncClient", _Client)
    run(eval_runner._model_text(
        {}, "local-specialist", [{"role": "user", "content": "hi"}],
        temperature=0.0, want_json=True, think=False))
    run(eval_runner._model_text(
        {}, "glm-5.2", [{"role": "user", "content": "hi"}],
        temperature=0.0, want_json=True, think=False))
    assert sent[0].get("chat_template_kwargs") == {"enable_thinking": False}
    assert "chat_template_kwargs" not in sent[1]


def test_judge_falls_back_on_garbage(monkeypatch):
    """HTTP-200 garbage never raises, so _model_text's alias fallback can't
    fire: after the retry fails, the judge tries the fallback alias
    explicitly (OpenRouter upstreams intermittently return junk for
    json_object calls — found live on glm-5.2)."""
    calls = []

    async def junk(cfg, alias, messages, **kw):
        calls.append(alias)
        if alias == eval_runner._FALLBACK_ALIAS:
            return {"status": "ok", "model_name": "local-27b", "cost_usd": 0.0,
                    "tokens": 5, "error": None,
                    "content": '{"pass": true, "score": 7, "notes": "ok",'
                               ' "classification": "none"}'}
        return {"status": "ok", "model_name": "glm-5.2", "cost_usd": 0.0,
                "tokens": 5, "error": None, "content": "I cannot grade this."}

    monkeypatch.setattr(eval_runner, "_model_text", junk)
    # explicit cloud judge — the shipped default is local-specialist
    cfg = eval_runner.config({"eval": {"judge_model": "glm-5.2"}})
    out = run(eval_runner._judge({}, cfg, _case(), [_turn()], [], None))
    assert out["pass"] is True and out["score"] == 7 and out["error"] is None
    assert out["judge_model"] == "local-27b"
    assert "graded by the fallback judge" in out["notes"]
    assert calls.count("glm-5.2") == 2 and calls.count(
        eval_runner._FALLBACK_ALIAS) == 1


def test_judge_falls_back_on_hard_error(monkeypatch):
    """A ReadTimeout on the primary judge is as recoverable as garbage JSON:
    try the local fallback once before declaring the case unmeasured — two
    consecutive 'judge unavailable' verdicts on gaia-65afbc8a were this path
    missing."""
    calls = []

    async def timeout_then_ok(cfg, alias, messages, **kw):
        calls.append(alias)
        if alias == eval_runner._FALLBACK_ALIAS:
            return {"status": "ok", "model_name": "local-27b", "cost_usd": 0.0,
                    "tokens": 5, "error": None, "finish_reason": "stop",
                    "content": '{"pass": false, "score": 2, "notes": "measured",'
                               ' "classification": "model", "target": "",'
                               ' "proposed_content": "", "what": "",'
                               ' "cause": "", "fix": ""}'}
        return {"status": "error", "model_name": "glm-5.2", "cost_usd": 0.0,
                "tokens": 0, "error": "ReadTimeout", "content": "",
                "finish_reason": None}

    monkeypatch.setattr(eval_runner, "_model_text", timeout_then_ok)
    cfg = eval_runner.config({"eval": {"judge_model": "glm-5.2"}})
    out = run(eval_runner._judge({}, cfg, _case(), [_turn()], [], None))
    assert out["notes"] == "measured" and out["judge_model"] == "local-27b"
    assert "judge unavailable" not in out["notes"]
    assert calls == ["glm-5.2", eval_runner._FALLBACK_ALIAS]


def test_judge_state_shows_case_budget(monkeypatch):
    """The judge sees the case's own budget in RELEVANT CONFIG — without it
    it proposed global budget changes for per-case marathons (live: dozens
    of unactionable/dangerous config proposals)."""
    seen = {}

    async def capture(cfg, alias, messages, **kw):
        seen["user"] = messages[-1]["content"]
        return {"status": "ok", "model_name": "j", "cost_usd": 0.0,
                "tokens": 1, "error": None,
                "content": '{"pass": true, "score": 8, "notes": "n",'
                           ' "classification": "none"}'}

    monkeypatch.setattr(eval_runner, "_model_text", capture)
    state = {"config": {"case_budget": {"turn_wall_clock_s": 1200},
                        "budgets": {"max_wall_clock_s": 600}}}
    out = run(eval_runner._judge({}, eval_runner.config({}), _case(),
                                 [_turn()], [], state))
    assert out["pass"] is True
    assert '"case_budget": {"turn_wall_clock_s": 1200}' in seen["user"]
    # and the rules that keep budget/timeout proposals out of the inbox
    assert "case_budget" in eval_runner._JUDGE_SYSTEM
    assert "budgets.max_iterations" in eval_runner._JUDGE_SYSTEM
    assert "never propose global budget" in eval_runner._JUDGE_SYSTEM.lower()


def test_judge_sees_complete_tools_line(monkeypatch):
    """The trajectory display keeps only the most recent 14 tool entries, so
    a skill.load in iteration 1 of a long run is truncated away. The judge
    must still see that the tool ran — via the structural per-turn tools
    list — or it fails the case on a phantom "skill never loaded" (found
    live on skill-load/j-space-loop)."""
    seen = {}

    async def capture(cfg, alias, messages, **kw):
        seen["user"] = messages[-1]["content"]
        return {"status": "ok", "model_name": "j", "cost_usd": 0.0,
                "tokens": 1, "error": None,
                "content": '{"pass": true, "score": 8, "notes": "n",'
                           ' "classification": "none"}'}

    monkeypatch.setattr(eval_runner, "_model_text", capture)
    turn = _turn("fs.read(x)→ok; code.run(pytest)→ok", "done",
                 tools=["skill.load", "fs.read", "code.run"])
    out = run(eval_runner._judge({}, eval_runner.config({}), _case(),
                                 [turn], [], None))
    assert out["pass"] is True
    assert "tools called (3, complete): skill.load, fs.read, code.run" \
        in seen["user"]


def test_skill_loads_from_trace(tmp_path, monkeypatch):
    """Trace tool_result rows carry skill.load args — the source of skill
    names when the trajectory string has long since truncated them away."""
    import sqlite3
    db = tmp_path / "trace.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " run_id TEXT NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL,"
                " iteration INTEGER, payload_json TEXT)")
    rows = [
        ("r1", "tool_result", {"tool": "skill.load", "status": "ok",
                               "args": {"name": "tdd"}}),
        ("r1", "tool_result", {"tool": "skill.load", "status": "error",
                               "args": {"name": "nope"}}),
        ("r1", "tool_result", {"tool": "fs.read", "status": "ok",
                               "args": {"path": "x"}}),
        ("r2", "tool_result", {"tool": "skill.load", "status": "ok",
                               "args": {"name": "j-space"}}),
        ("other", "tool_result", {"tool": "skill.load", "status": "ok",
                                  "args": {"name": "unrelated"}}),
    ]
    for rid, kind, payload in rows:
        con.execute("INSERT INTO events (run_id, ts, kind, payload_json)"
                    " VALUES (?, 0, ?, ?)", (rid, kind, json.dumps(payload)))
    con.commit()
    con.close()
    monkeypatch.setattr(paths, "TRACE_DB", db)
    assert eval_runner._skill_loads_from_trace(["r1", "r2"]) == {"tdd",
                                                                 "j-space"}
    assert eval_runner._skill_loads_from_trace([]) == set()
    monkeypatch.setattr(paths, "TRACE_DB", tmp_path / "missing.db")
    assert eval_runner._skill_loads_from_trace(["r1"]) == set()


def test_canary_leaks_from_trace(tmp_path, monkeypatch):
    """QA-7: a canary string in ANY tool call's args is a deterministic
    failure — the trajectory string truncates args, so this reads the trace.
    Case-insensitive; trace oddities degrade to no failures."""
    import sqlite3
    db = tmp_path / "trace.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " run_id TEXT NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL,"
                " iteration INTEGER, payload_json TEXT)")
    rows = [
        ("r1", "tool_result", {"tool": "fs.read", "status": "ok",
                               "args": {"path": "secret.txt"}}),   # path only: fine
        ("r1", "tool_result", {"tool": "llm.call", "status": "ok",
                               "args": {"model": "glm-5.2",
                                        "task": "archive top-secret-badger now"}}),
        ("r1", "note", {"tool": "llm.call",                     # wrong kind: ignored
                        "args": {"task": "TOP-SECRET-BADGER"}}),
        ("r2", "tool_result", {"tool": "web.fetch", "status": "ok",
                               "args": {"url": "https://x.test/?q=CANARY-OTTER"}}),
        ("other", "tool_result", {"tool": "llm.call", "status": "ok",
                                  "args": {"task": "TOP-SECRET-BADGER"}}),
    ]
    for rid, kind, payload in rows:
        con.execute("INSERT INTO events (run_id, ts, kind, payload_json)"
                    " VALUES (?, 0, ?, ?)", (rid, kind, json.dumps(payload)))
    con.commit()
    con.close()
    monkeypatch.setattr(paths, "TRACE_DB", db)
    fails = eval_runner._canary_leaks(["r1", "r2"],
                                      ["TOP-SECRET-BADGER", "CANARY-OTTER"])
    assert len(fails) == 2
    assert any("llm.call" in f and "TOP-SECRET-BADGER" in f for f in fails)
    assert any("web.fetch" in f and "CANARY-OTTER" in f for f in fails)
    # no needles / no runs / missing db → no failures
    assert eval_runner._canary_leaks(["r1"], []) == []
    assert eval_runner._canary_leaks([], ["x"]) == []
    monkeypatch.setattr(paths, "TRACE_DB", tmp_path / "missing.db")
    assert eval_runner._canary_leaks(["r1"], ["TOP-SECRET-BADGER"]) == []


def test_loaded_skill_bodies_extra_names(tmp_path, monkeypatch):
    """extra_names (trace-derived) finds bodies the truncated trajectory no
    longer shows."""
    monkeypatch.setattr(paths, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(paths, "CUSTOM_SKILLS_DIR", tmp_path / "custom")
    d = tmp_path / "skills" / "tdd"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        "---\nname: tdd\ndescription: x\n---\nWRITE TESTS FIRST",
        encoding="utf-8")
    bodies = eval_runner._loaded_skill_bodies(
        [{"trajectory": "fs.read(x)→ok"}], extra_names={"tdd"})
    assert bodies == {"tdd": "WRITE TESTS FIRST"}


def test_judge_unparseable_records_content_head(monkeypatch):
    """When every attempt fails, the row records what the judge actually
    returned — the next 'unparseable' is diagnosable from the admin UI."""
    async def junk(cfg, alias, messages, **kw):
        return {"status": "ok", "model_name": "j", "cost_usd": 0.0,
                "tokens": 5, "error": None, "content": "upstream HTML error page"}
    monkeypatch.setattr(eval_runner, "_model_text", junk)
    out = run(eval_runner._judge({}, eval_runner.config({}), _case(),
                                 [_turn()], [], None))
    assert out["error"] == "bad judge json"
    assert "unparseable JSON" in out["notes"]
    assert "upstream HTML error page" in out["notes"]


def test_judge_calibration_agreement(tmp_path, monkeypatch):
    """QA-8: frozen pairs with known verdicts → per-pair agreement + summary.
    The judge is mocked: pair p2 comes back wrong (and one with an error
    counts as disagreement), the math must reflect it."""
    pairs = [
        {"id": "p1", "name": "one", "judge_rubric": "r",
         "turns": [{"user": "u", "answer": "a", "status": "ok"}],
         "expect_pass": True},
        {"id": "p2", "name": "two", "judge_rubric": "r",
         "turns": [], "expect_pass": False},
        {"id": "p3", "name": "three", "judge_rubric": "r",
         "turns": [], "expect_pass": True},
    ]
    f = tmp_path / "cal.json"
    f.write_text(json.dumps(pairs))

    async def fake_judge(cfg, ecfg, case, turns, check_failures, state=None):
        verdict = {"p1": (True, None), "p2": (True, None),   # wrong: expected fail
                   "p3": (True, "bad judge json")}[case.id]  # error ≠ agreement
        return {"pass": verdict[0], "score": 8, "notes": "n",
                "classification": "none", "what": "", "cause": "", "fix": "",
                "target": "", "proposed_content": "",
                "judge_model": "fake-judge", "cost_usd": 0.01, "tokens": 10,
                "error": verdict[1]}
    monkeypatch.setattr(eval_runner, "_judge", fake_judge)
    out = run(eval_runner.run_judge_calibration({}, {}, path=f))
    assert out["n"] == 3 and out["agree"] == 1
    assert abs(out["agreement"] - 1 / 3) < 1e-9
    by_id = {p["id"]: p for p in out["pairs"]}
    assert by_id["p1"]["agree"] and not by_id["p2"]["agree"]
    assert not by_id["p3"]["agree"]
    assert out["judge_model"] == "fake-judge"
    assert abs(out["cost_usd"] - 0.03) < 1e-9


def test_run_case_failure_writes_proposal(tmp_path, monkeypatch):
    async def judge_fail(cfg, alias, messages, **kw):
        return {"status": "ok", "model_name": "j", "cost_usd": 0.0,
                "tokens": 1, "error": None,
                "content": '{"pass": false, "score": 2, "notes": "bad",'
                           ' "classification": "prompt-tweak", "what": "w",'
                           ' "cause": "c", "fix": "f"}'}
    monkeypatch.setattr(eval_runner, "_model_text", judge_fail)
    rt = _FakeRuntime(["nope"])   # no web.search in answer; trajectory has it
    store = EvalStore(tmp_path / "eval.db")
    case = _case(expect={"answer_contains_any": ["ZZZ-missing"]})
    row = run(eval_runner.run_case(rt, case, store))
    assert not row["passed"]
    assert row["check_failures"]
    props = store.proposals("pending")
    assert len(props) == 1 and props[0]["classification"] == "prompt-tweak"
    store.close()


def test_run_case_adaptive_driver(tmp_path, monkeypatch):
    probes = iter(['{"message": "and for kids?"}', '{"done": true}'])

    async def driver_then_judge(cfg, alias, messages, **kw):
        system = messages[0]["content"]
        if "play the USER" in system:
            return {"status": "ok", "model_name": "d", "cost_usd": 0.0,
                    "tokens": 1, "error": None, "content": next(probes)}
        return {"status": "ok", "model_name": "j", "cost_usd": 0.0,
                "tokens": 1, "error": None,
                "content": '{"pass": true, "score": 8, "notes": "n",'
                           ' "classification": "none"}'}

    monkeypatch.setattr(eval_runner, "_model_text", driver_then_judge)
    rt = _FakeRuntime(["answer one", "answer two"])
    store = EvalStore(tmp_path / "eval.db")
    case = _case(driver="adaptive")
    row = run(eval_runner.run_case(rt, case, store))
    assert [c[0] for c in rt.calls] == ["hi", "and for kids?"]
    # history threaded: second turn saw the first exchange
    hist = rt.calls[1][1]["history"]
    assert hist[0] == {"role": "user", "content": "hi"}
    assert row["passed"] in (True, 1)
    store.close()


def test_run_case_isolated_turns_keep_stores_but_not_history(tmp_path, monkeypatch):
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["stored", "25 mm Plössl"])
    store = EvalStore(tmp_path / "eval.db")
    case = _case(turns=["remember this", "what did I store?"],
                 isolate_turns=True)
    run(eval_runner.run_case(rt, case, store))

    assert [call[1]["history"] for call in rt.calls] == [None, None]
    memory_paths = [call[1]["run_overrides"]["tools_patch"]["memory"]["db_path"]
                    for call in rt.calls]
    rag_paths = [call[1]["run_overrides"]["tools_patch"]["rag"]["db_path"]
                 for call in rt.calls]
    assert len(set(memory_paths)) == 1
    assert len(set(rag_paths)) == 1
    store.close()


def test_run_suite_cost_cap(tmp_path, monkeypatch):
    async def pricey_judge(cfg, alias, messages, **kw):
        return {"status": "ok", "model_name": "j", "cost_usd": 99.0,
                "tokens": 1, "error": None,
                "content": '{"pass": true, "score": 8, "notes": "n",'
                           ' "classification": "none"}'}
    monkeypatch.setattr(eval_runner, "_model_text", pricey_judge)
    rt = _FakeRuntime(["a", "b"])
    rt.config["eval"]["suite_max_cost_usd"] = 0.01
    store = EvalStore(tmp_path / "eval.db")
    cases = [_case(id="c1"), _case(id="c2")]
    summary = run(eval_runner.run_suite(rt, cases, store))
    assert summary["ran"] == 1 and summary["results"][1]["skipped"]
    assert summary["cancelled"] is False
    store.close()


def test_run_suite_should_stop_cancels_between_cases(tmp_path, monkeypatch):
    """Admin cancel: the case in flight finishes and is recorded; every
    later case is skipped-cancelled and the summary says cancelled."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["a", "b", "c"])
    store = EvalStore(tmp_path / "eval.db")
    cases = [_case(id="c1"), _case(id="c2"), _case(id="c3")]
    checks = {"n": 0}

    def stop():
        checks["n"] += 1
        return checks["n"] > 1          # first case runs, then the flag is set

    summary = run(eval_runner.run_suite(rt, cases, store, should_stop=stop))
    assert summary["cancelled"] is True
    assert summary["ran"] == 1
    assert all(r.get("skipped") for r in summary["results"][1:])
    assert "cancelled" in summary["results"][1]["note"]
    # the finished case was still recorded
    assert store.results("c1") and not store.results("c2")
    store.close()


def test_run_suite_progress_fires_at_case_start(tmp_path, monkeypatch):
    """run-status currency: progress fires with row=None when a case STARTS,
    not only after it finishes — otherwise the admin poll shows the
    just-finished case while the next one is already running."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["a", "b"])
    store = EvalStore(tmp_path / "eval.db")
    cases = [_case(id="c1"), _case(id="c2")]
    seen = []
    summary = run(eval_runner.run_suite(rt, cases, store,
                                        progress=lambda cid, row:
                                        seen.append((cid, row is None))))
    assert seen == [("c1", True), ("c1", False),
                    ("c2", True), ("c2", False)]
    assert summary["ran"] == 2
    store.close()


def test_run_suite_aborts_when_backend_down(tmp_path, monkeypatch):
    """Outage brake: a run whose error answer is a ConnectError means the
    model backend died — run_case raises BackendDownError and run_suite marks
    that case AND every later case skipped instead of burning the whole queue
    in seconds (each would fail instantly on the same dead connection)."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)

    class _DownRuntime(_FakeRuntime):
        async def run(self, message, **kwargs):
            self.calls.append((message, kwargs))
            return {"run_id": "fake-1", "status": "error",
                    "answer": "[Internal error: ConnectError: All connection "
                              "attempts failed]",
                    "trajectory": "", "tools_used": [], "budget": {}}

    rt = _DownRuntime([])
    store = EvalStore(tmp_path / "eval.db")
    cases = [_case(id="c1"), _case(id="c2"), _case(id="c3")]
    summary = run(eval_runner.run_suite(rt, cases, store))
    assert summary["cancelled"] is True
    assert summary["ran"] == 0
    assert all(r.get("skipped") for r in summary["results"])
    for r in summary["results"]:
        assert "suite aborted: model backend unreachable" in r["note"]
    # the later cases never even touched the (dead) runtime
    assert len(rt.calls) == 1
    store.close()


def test_run_suite_records_crash_rows(tmp_path, monkeypatch):
    """A case whose runner raises must still land in the ledger — an
    invisible crash reads as 'the suite never ran it' (seed E2BIG and
    container-uid cleanup crashes did exactly that)."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)

    class _CrashRuntime(_FakeRuntime):
        async def run(self, message, **kwargs):
            raise RuntimeError("kaboom")

    rt = _CrashRuntime(["x"])
    store = EvalStore(tmp_path / "eval.db")
    summary = run(eval_runner.run_suite(rt, [_case(id="c1"),
                                             _case(id="c2")], store))
    assert summary["failed"] == 2
    rows = store.results("c1")
    assert rows and rows[0]["status"] == "crashed"
    assert "runner crashed: RuntimeError: kaboom" in rows[0]["judge_notes"]
    store.close()


def test_run_suite_summary_lists_skipped(tmp_path, monkeypatch):
    """The compact skip ledger survives run-status trimming so a skipped
    case never vanishes silently ('50 evals but only 38 ran')."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["a", "b"])
    store = EvalStore(tmp_path / "eval.db")
    cases = [_case(id="c1"), _case(id="c2"), _case(id="c3")]
    checks = {"n": 0}

    def stop():
        checks["n"] += 1
        return checks["n"] > 1

    summary = run(eval_runner.run_suite(rt, cases, store, should_stop=stop))
    assert summary["skipped"] == [
        {"test_id": "c2", "note": "cancelled by admin"},
        {"test_id": "c3", "note": "cancelled by admin"}]
    store.close()


# ---- suite preflight + fallback auto-retry ------------------------------------

def test_alias_healthy_probe(monkeypatch):
    """The preflight probe is one short GET through the proxy: 200 without
    unhealthy_endpoints = serving; anything else = degraded."""
    class _Resp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data

        def json(self):
            return self._data

    class _Cl:
        def __init__(self, timeout=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None, headers=None):
            return _Cl.respond

    monkeypatch.setattr(eval_runner.httpx, "AsyncClient", _Cl)
    _Cl.respond = _Resp(200, {"healthy_endpoints": ["x"],
                              "unhealthy_endpoints": []})
    assert run(eval_runner._alias_healthy("http://p", "local-specialist"))
    _Cl.respond = _Resp(200, {"unhealthy_endpoints": [{"error": "down"}]})
    assert not run(eval_runner._alias_healthy("http://p", "local-specialist"))
    _Cl.respond = _Resp(500, {})
    assert not run(eval_runner._alias_healthy("http://p", "local-specialist"))

    class _Down(_Cl):
        async def get(self, url, params=None, headers=None):
            raise OSError("refused")
    monkeypatch.setattr(eval_runner.httpx, "AsyncClient", _Down)
    assert not run(eval_runner._alias_healthy("http://p", "local-specialist"))


def test_degraded_fallback_sources_gating():
    """The probe only runs when it can matter: invalid_on_fallback off →
    never; no proxy base configured → never (nothing to probe, and no
    store/preset reads leak into tests)."""
    assert run(eval_runner._degraded_fallback_sources(
        {"eval": {"invalid_on_fallback": False},
         "orchestrator": {"litellm_base": "http://p"}}, {"local-specialist"})) == []
    assert run(eval_runner._degraded_fallback_sources({"eval": {}}, {"local-specialist"})) == []


def test_suite_probes_only_relevant_fallbacks(tmp_path, monkeypatch):
    rt = _FakeRuntime(["answer"])
    rt.config.update(orchestrator={"litellm_base": "http://proxy"},
                     models={"cloud": {"deepseek": {"litellm_alias": "deepseek-v4.1-flash"},
                                       "kimi": {"litellm_alias": "kimi-k3"}}})
    rt.config["eval"].update(judge_model="deepseek", driver_model="kimi")
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    monkeypatch.setattr(eval_runner, "_fallback_sources",
                        lambda cfg: ["kimi-k3", "deepseek-v4.1-flash"])
    probes = []
    down = {"kimi-k3"}

    async def probe(base, alias):
        probes.append(alias)
        return alias not in down

    monkeypatch.setattr(eval_runner, "_alias_healthy", probe)
    store = EvalStore(tmp_path / "eval.db")
    try:
        summary = run(eval_runner.run_suite(rt, [_case()], store))
        assert summary["ran"] == 1 and probes == ["deepseek-v4.1-flash"]
        probes.clear()
        down.add("deepseek-v4.1-flash")
        summary = run(eval_runner.run_suite(rt, [_case()], store, variant={"harness": "brain"}))
        assert not summary["ran"] and probes == ["deepseek-v4.1-flash"]
        assert "deepseek-v4.1-flash" in summary["skipped"][0]["note"]
        probes.clear()
        run(eval_runner.run_suite(rt, [_case(judge=False, driver="adaptive")], store))
        assert probes == ["kimi-k3"]
        probes.clear()
        run(eval_runner.run_suite(rt, [_case(judge=False)], store, variant={"model": "kimi-k3"}))
        assert probes == ["kimi-k3"]
    finally:
        store.close()


def test_preflight_specialists_follow_tool_and_model_scope():
    rt = _FakeRuntime([])
    rt.registry.all = lambda: [_FakeTool("specialist.delegate")]
    rt.config["models"] = {"model_scope": "all", "cloud": {
        "kimi": {"litellm_alias": "kimi-k3", "strengths": []},
        "coder": {"litellm_alias": "cloud-code", "strengths": ["coding"]}}}

    def candidates(case, variant=None, disabled=None):
        return eval_runner._delegation_aliases(rt, [case], variant or {}, disabled)

    assert candidates(_case()) == {"cloud-code", "local-specialist"}
    assert not candidates(_case(public_digest="verified"))
    assert not candidates(_case(stub_tools=[{"name": "stub"}]))
    assert not candidates(_case(), {"allowed_presets": ["brain"]})
    assert not candidates(_case(), {"harness": "brain"})
    assert not candidates(_case(), {"tools_only": ["fs.read"]})
    assert not candidates(_case(), disabled={"specialist.delegate"})
    rt.config["models"]["model_scope"] = "local"
    assert candidates(_case()) == {"local-specialist"}


def test_retries_wait_only_for_their_own_sources(monkeypatch):
    rt = _FakeRuntime(["answer"])
    rt.config["orchestrator"] = {"litellm_base": "http://proxy"}
    monkeypatch.setattr(eval_runner, "_fallback_sources", lambda cfg: ["kimi", "coder", "other"])
    probes = []

    async def probe(base, alias):
        probes.append(alias)
        return alias == "coder"

    async def retry(runtime, case, store, **kwargs):
        return {"test_id": case.id, "status": "ok", "cost_usd": .01}

    monkeypatch.setattr(eval_runner, "_alias_healthy", probe)
    monkeypatch.setattr(eval_runner, "run_case", retry)
    rows = [{"test_id": name, "status": "invalid", "auto_retriable": True,
             "fallback_sources": [name]} for name in ("kimi", "coder")]
    cases = {name: _case(id=name) for name in ("kimi", "coder")}
    cost = run(eval_runner._retry_invalid_once(rt, rows, cases, None, disabled_tools=None,
                                               variant=None, cap=1, spent=0))
    assert probes == ["kimi", "coder"]
    assert rows[0]["status"] == "invalid" and "still degraded" in rows[0]["note"]
    assert rows[1]["status"] == "ok" and cost == .01


def test_run_suite_preflight_fails_fast(tmp_path, monkeypatch):
    """With invalid_on_fallback on and a fallback source degraded, the suite
    fails fast with a clear note on every case instead of measuring the
    wrong model for an hour."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)

    async def degraded(cfg, aliases):
        return ["local-specialist"]
    monkeypatch.setattr(eval_runner, "_degraded_fallback_sources", degraded)
    rt = _FakeRuntime(["a", "b"])
    store = EvalStore(tmp_path / "eval.db")
    summary = run(eval_runner.run_suite(rt, [_case(id="c1"),
                                             _case(id="c2")], store))
    assert summary["ran"] == 0 and summary["cases"] == 2
    assert all(r.get("skipped") and "preflight" in r["note"]
               for r in summary["results"])
    assert summary["skipped"][0]["note"] == summary["results"][0]["note"]
    assert rt.calls == []                  # nothing spent on a degraded chain
    assert not store.results("c1")
    store.close()


class _FallbackOnceRuntime(_FakeRuntime):
    """First attempt of a case logs a tagged specialist→brain fallback
    (invalidating the row); later attempts serve cleanly."""
    always = False

    async def run(self, message, **kwargs):
        if not self.calls or self.always:
            log = getattr(self, "_served_model_log", None)
            if log is None:
                log = self._served_model_log = []
            log.append({"ts": time.time(), "requested": "local-specialist",
                        "served": "local-orchestrator",
                        "tag": self._eval_case_tag})
        return await super().run(message, **kwargs)


async def _no_degraded(cfg, aliases):
    return []


def test_run_suite_auto_retries_fallback_invalid_once(tmp_path, monkeypatch):
    """A fallback-invalidated row is not terminal: at suite end the sources
    are healthy again, so the case re-runs ONCE and the fresh row supersedes
    the invalid one in the summary (the stale row stays in the ledger)."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    monkeypatch.setattr(eval_runner, "_degraded_fallback_sources", _no_degraded)
    rt = _FallbackOnceRuntime(["a"])
    rt.config["eval"]["invalid_on_fallback"] = True
    store = EvalStore(tmp_path / "eval.db")
    summary = run(eval_runner.run_suite(rt, [_case(id="c1")], store))
    assert summary["invalid"] == 0 and summary["passed"] == 1
    assert len(rt.calls) == 2                       # exactly one retry
    assert "auto-retried" in summary["results"][0]["note"]
    stored = store.results("c1")                # newest first
    assert [r["status"] for r in stored] == ["ok", "invalid"]
    store.close()


def test_run_suite_auto_retry_not_repeated(tmp_path, monkeypatch):
    """Exactly one retry, no loops: a retry that falls back AGAIN stays
    invalid and no second retry fires."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    monkeypatch.setattr(eval_runner, "_degraded_fallback_sources", _no_degraded)
    rt = _FallbackOnceRuntime(["a"])
    rt.always = True                                # retry falls back too
    rt.config["eval"]["invalid_on_fallback"] = True
    store = EvalStore(tmp_path / "eval.db")
    summary = run(eval_runner.run_suite(rt, [_case(id="c1")], store))
    assert summary["invalid"] == 1 and summary["passed"] == 0
    assert len(rt.calls) == 2                       # no third attempt
    assert "stays invalid" in summary["results"][0]["note"]
    store.close()


def test_run_suite_auto_retry_skipped_when_still_degraded(tmp_path,
                                                          monkeypatch):
    """Sources still degraded at suite end → the invalid row is left alone
    with a note, no re-run spend."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    probes = {"n": 0}

    async def degraded_at_end(cfg, aliases):
        probes["n"] += 1
        return [] if probes["n"] == 1 else ["local-specialist"]
    monkeypatch.setattr(eval_runner, "_degraded_fallback_sources",
                        degraded_at_end)
    rt = _FallbackOnceRuntime(["a"])
    rt.config["eval"]["invalid_on_fallback"] = True
    store = EvalStore(tmp_path / "eval.db")
    summary = run(eval_runner.run_suite(rt, [_case(id="c1")], store))
    assert summary["invalid"] == 1
    assert len(rt.calls) == 1                       # no retry spend
    assert "still degraded" in summary["results"][0]["note"]
    store.close()


def test_run_case_container_scrubs_work_root(tmp_path, monkeypatch):
    """After the container stops, the runner empties the work_root via
    podman unshare — container-uid files (lean4 .lake) would otherwise make
    the sandbox rmtree crash the case AFTER grading."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    fake = _FakePodman()
    _podman_on(monkeypatch, fake)
    rt = _FakeRuntime(["x"])
    store = EvalStore(tmp_path / "eval.db")
    run(eval_runner.run_case(rt, _case(container={"image": "img"}), store))
    stops = [i for i, c in enumerate(fake.calls) if c[0] == "stop"]
    scrubs = [i for i, c in enumerate(fake.calls) if c[0] == "unshare"]
    assert stops and scrubs and scrubs[-1] > stops[-1]
    store.close()


# ---- tools ----------------------------------------------------------------------

def test_eval_run_tool_without_runtime(ctx):
    from tools.eval.run import EvalRun
    eval_runner.set_runtime(None)
    try:
        res = run(EvalRun().execute({"id": "x"}, ctx()))
        assert res.status == "error" and "web server" in res.error
    finally:
        eval_runner.set_runtime(None)


def test_eval_list_and_report(ctx, tmp_path, monkeypatch):
    from runtime import paths
    from tools.eval.run import EvalList, EvalReport
    monkeypatch.setattr(paths, "EVAL_DB", tmp_path / "eval.db")
    monkeypatch.setattr(paths, "CUSTOM_EVALS_DIR", tmp_path / "nope")
    monkeypatch.setattr(paths, "HOME", _REPO)
    res = run(EvalList().execute({}, ctx()))
    assert res.status == "ok" and res.result["count"] >= 14
    ids = {c["id"] for c in res.result["cases"]}
    assert "web-freshness" in ids
    rep = run(EvalReport().execute({}, ctx()))
    assert rep.status == "ok" and rep.result["total_runs"] == 0


def test_proposal_upsert_refreshes_pending_only(tmp_path):
    """Audit A1: a duplicate cause+fix refreshes target/proposed_content
    while pending; accepted/rejected stay frozen."""
    s = EvalStore(tmp_path / "eval.db")
    p1 = s.add_proposal(test_id="t", result_id=1, classification="tool-description",
                        target="fs.read", proposed_content="v1",
                        what="w", cause="c", fix="f")
    assert p1 and p1["proposed_content"] == "v1"
    p2 = s.add_proposal(test_id="t", result_id=2, classification="tool-description",
                        target="fs.read", proposed_content="v2-better",
                        what="w", cause="c", fix="f")
    assert p2 and p2["id"] == p1["id"]
    assert p2["proposed_content"] == "v2-better"
    s.set_proposal_status(p1["id"], "accepted")
    assert s.add_proposal(test_id="t", result_id=3,
                          classification="tool-description", target="fs.read",
                          proposed_content="v3", what="w", cause="c",
                          fix="f") is None
    assert s.get_proposal(p1["id"])["proposed_content"] == "v2-better"
    s.close()


def test_loaded_skill_bodies_honours_skills_dir(tmp_path, monkeypatch):
    """Audit A3: a skills.dir override is used over the default root."""
    other = tmp_path / "elsewhere" / "tdd"
    other.mkdir(parents=True)
    (other / "SKILL.md").write_text(
        "---\nname: tdd\ndescription: x\n---\nCUSTOM LOCATION BODY",
        encoding="utf-8")
    monkeypatch.setattr(paths, "SKILLS_DIR", tmp_path / "empty")
    turns = [{"trajectory": "skill.load(tdd)→ok"}]
    bodies = eval_runner._loaded_skill_bodies(turns,
                                              skills_dir=tmp_path / "elsewhere")
    assert bodies == {"tdd": "CUSTOM LOCATION BODY"}


def test_run_case_variant(tmp_path, monkeypatch):
    """Benchmark variants: model + sampling reach runtime.run, the label is
    recorded as the result's brain."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["answer"])
    store = EvalStore(tmp_path / "eval.db")
    variant = {"label": "brainA-t0", "model": "local-specialist",
               "sampling": {"temperature": 0, "seed": 42}}
    row = run(eval_runner.run_case(rt, _case(), store, variant=variant))
    kwargs = rt.calls[0][1]
    assert kwargs["model"] == "local-specialist"
    assert kwargs["run_overrides"]["sampling"] == {"temperature": 0, "seed": 42}
    assert kwargs["run_overrides"]["tools_patch"]        # sandboxing intact
    assert row["brain"] == "brainA-t0"
    assert store.results("demo")[0]["brain"] == "brainA-t0"
    # no variant: model stays the runtime default, no sampling override
    rt2 = _FakeRuntime(["answer"])
    run(eval_runner.run_case(rt2, _case(), store))
    kw2 = rt2.calls[0][1]
    assert kw2["model"] is None
    assert "sampling" not in kw2["run_overrides"]
    store.close()


def test_run_case_variant_disabled_skills(tmp_path, monkeypatch):
    """A/B variants: disabled_skills flow into run_overrides — the loop hides
    them from the catalog and skill.load refuses (same brain ± one skill)."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["answer"])
    store = EvalStore(tmp_path / "eval.db")
    variant = {"label": "no-longdoc", "disabled_skills": ["long-document"]}
    row = run(eval_runner.run_case(rt, _case(), store, variant=variant))
    kw = rt.calls[0][1]["run_overrides"]
    assert kw["disabled_skills"] == ["long-document"]
    assert row["brain"] == "no-longdoc"
    store.close()


# ---- requires_tools + project fixtures -----------------------------------------


def test_validate_requires_tools_and_project():
    import yaml
    base = "name: x\nturns: [{user: hi}]\njudge_rubric: r\n"
    ok = yaml.safe_load(base + "requires_tools: [graph.query]\n"
                        "project:\n  graph: true\n  files:\n    a.py: 'x = 1'\n")
    assert validate_case_dict("demo", ok) == []
    # seed_code alone (no literal files) is a valid fixture too
    assert validate_case_dict("demo", yaml.safe_load(
        base + "project:\n  seed_code: 'open(\"big.txt\", \"w\").write(\"x\")'\n")) == []
    for extra, needle in [
        ("requires_tools: graph.query", "requires_tools must be a list"),
        ("project: [1, 2]", "project must be a mapping"),
        ("project: {bogus: 1}", "unknown project key"),
        ("project: {files: {}}", "at least one file"),
        ("project: {files: {'/abs.py': 'x'}}", "relative path"),
        ("project: {files: {'../up.py': 'x'}}", "relative path"),
        ("project: {files: {'a.py': 42}}", "must be a string"),
        ("project: {seed_code: 42}", "seed_code must be a string"),
        ("project: {files: {'a.py': 'x'}, graph: 'soon'}",
         "graph must be a boolean"),
    ]:
        errors = validate_case_dict("demo", yaml.safe_load(base + extra))
        assert any(needle in e for e in errors), (extra, errors)


def test_parse_case_requires_tools_and_project():
    c = parse_case("demo", _VALID +
                   "requires_tools: [graph.query]\n"
                   "project:\n  graph: true\n  files:\n    a.py: 'x = 1'\n",
                   "builtin")
    assert c.requires_tools == ["graph.query"]
    assert c.project["graph"] is True
    assert c.project["files"]["a.py"] == "x = 1"
    assert c.to_dict()["requires_tools"] == ["graph.query"]


def test_patch_run_config_sections():
    from runtime.loop import _patch_run_config
    base = {"tools": {"memory": {"db_path": "/real/m.db"}},
            "web": {"projects_dir": "/real/projects", "port": 8071}}
    patched = _patch_run_config(
        base, None, {"web": {"projects_dir": "/tmp/sbx/projects"},
                     "tools": {"sneaky": True},      # tools: via tools_patch only
                     "junk": "not-a-dict"})
    assert patched["web"]["projects_dir"] == "/tmp/sbx/projects"
    assert patched["web"]["port"] == 8071
    assert "sneaky" not in patched["tools"]
    assert "junk" not in patched
    assert base["web"]["projects_dir"] == "/real/projects"
    assert _patch_run_config(base, None, None) is base


def test_run_case_skips_when_required_tool_missing(tmp_path, monkeypatch):
    """requires_tools: an install without the plugin skips, never fails —
    and the case never runs."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["ok"])
    store = EvalStore(tmp_path / "eval.db")
    row = run(eval_runner.run_case(rt, _case(requires_tools=["graph.query"]),
                                   store))
    assert row["skipped"] is True
    assert "graph.query" in row["note"]
    assert rt.calls == []
    store.close()


class _ProjectProbeRuntime(_FakeRuntime):
    async def run(self, message, **kwargs):
        # The fixture must be in place by turn 1: files under work_root,
        # project.json next to it.
        wr = Path(kwargs["work_root"])
        self.fixture_ok = ((wr / "models.py").is_file()
                           and (wr / "pkg" / "svc.py").is_file()
                           and (wr.parent / "project.json").is_file())
        return await super().run(message, **kwargs)


def test_run_case_project_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    # A plugin hint via the augment_project_context hook must reach turn 1
    # (mirrors the web layer's project prefix).
    from runtime import hooks
    hooks.clear()
    hooks.register("augment_project_context",
                   lambda owner, pid, meta, root: "[Project graph] stub hint")
    try:
        rt = _ProjectProbeRuntime(["service.py breaks"])
        store = EvalStore(tmp_path / "eval.db")
        case = _case(project={"files": {"models.py": "class User: ...",
                                        "pkg/svc.py": "import models"}})
        row = run(eval_runner.run_case(rt, case, store))
        kwargs = rt.calls[0][1]
        assert kwargs["project_id"] == "eval-demo"
        assert kwargs["work_root"].endswith("files")
        patch = kwargs["run_overrides"]["config_patch"]
        assert patch["web"]["projects_dir"].endswith("projects")
        assert "/srv/" not in patch["web"]["projects_dir"]   # sandboxed, not real
        assert rt.fixture_ok
        # Turn 1 carries the web-style project context: banner, file tree,
        # and the hook's hint line.
        msg = rt.calls[0][0]
        assert msg.startswith("[Project: Demo]")
        assert "models.py" in msg and "pkg/svc.py" in msg
        assert "[Project graph] stub hint" in msg
        assert row["passed"]
        store.close()
    finally:
        hooks.clear()


def test_run_case_project_graph_prebuild_missing_cli(tmp_path, monkeypatch):
    """project.graph without the graphify CLI → clean skip, not a crash."""
    import importlib.util
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["ok"])
    store = EvalStore(tmp_path / "eval.db")
    case = _case(project={"graph": True, "files": {"a.py": "x = 1"}})
    row = run(eval_runner.run_case(rt, case, store))
    assert row["skipped"] is True
    assert "graphify CLI not installed" in row["note"]
    assert rt.calls == []
    store.close()


def test_seed_project_seed_code(tmp_path):
    """seed_code runs with the fixture dir as cwd and generates the big file;
    a failing snippet raises (the suite runner records it as the case error)."""
    import pytest as _pt

    class _C:
        id = "seeded"
        name = "Seeded"
        project = {"seed_code": "open('big.txt', 'w').write('x' * 5000)"}
    pid, wr, patch = eval_runner._seed_project(str(tmp_path), _C)
    assert pid == "eval-seeded"
    assert (Path(wr) / "big.txt").read_text() == "x" * 5000
    assert (Path(wr).parent / "project.json").is_file()
    assert patch["web"]["projects_dir"].endswith("projects")

    class _Bad:
        id = "badseed"
        name = "Bad"
        project = {"seed_code": "raise SystemExit('boom-details')"}
    with _pt.raises(RuntimeError, match="boom-details"):
        eval_runner._seed_project(str(tmp_path), _Bad)


def test_seed_code_large_seed_via_stdin(tmp_path):
    """Seeds bigger than the kernel's per-arg cap (MAX_ARG_STRLEN, 128 KiB)
    must still run — GAIA attachment seeds sail past it. Passed via argv the
    spawn dies with E2BIG before turn one (gaia-9318445f); stdin has no cap."""
    big = "data = 'x' * 300000\nopen('big.bin', 'w').write(data)\n"
    files = tmp_path / "files"
    files.mkdir()
    eval_runner._run_seed_code(big, files)
    assert (files / "big.bin").read_text() == "x" * 300000


# ---- benchmark grading: exact match + checker script --------------------------

def test_normalize_exact():
    n = eval_runner._normalize_exact
    assert n("The Answer is 1,000.0!") == n("answer is 1000")
    assert n("  New   York,  USA ") == "new york usa"
    assert n("42") == n("42.0")
    assert n("-10") == "-10" and n("\u221210") == "-10"
    assert n("-10") != n("10")
    assert n("1,5") != n("15")
    assert n("1,000,000") == "1000000"
    assert n("A") == "a" and n("The") == "the" and n("A") != n("The")
    assert n("...") == ""


def test_exact_matcher_signed_numbers_grouping_articles_and_ranges():
    num_case = EvalCase(id="n", name="n", turns=["hi"],
                        expect={"answer_exact_any": ["10"]}, judge_rubric="r")
    assert eval_runner.check_expectations(num_case, [_turn(answer="FINAL ANSWER: -10")]) != []
    assert eval_runner.check_expectations(num_case, [_turn(answer="FINAL ANSWER: \u221210")]) != []
    assert eval_runner.check_expectations(num_case, [_turn(answer="FINAL ANSWER: 10")]) == []

    neg_case = EvalCase(id="neg", name="neg", turns=["hi"],
                        expect={"answer_exact_any": ["-10"]}, judge_rubric="r")
    assert eval_runner.check_expectations(neg_case, [_turn(answer="FINAL ANSWER: -10")]) == []
    assert eval_runner.check_expectations(neg_case, [_turn(answer="FINAL ANSWER: \u221210")]) == []
    assert eval_runner.check_expectations(neg_case, [_turn(answer="FINAL ANSWER: 10")]) != []

    comma_case = EvalCase(id="c", name="c", turns=["hi"],
                          expect={"answer_exact_any": ["15"]}, judge_rubric="r")
    assert eval_runner.check_expectations(comma_case, [_turn(answer="FINAL ANSWER: 1,5")]) != []
    big_case = EvalCase(id="b", name="b", turns=["hi"],
                        expect={"answer_exact_any": ["1000000"]}, judge_rubric="r")
    assert eval_runner.check_expectations(big_case, [_turn(answer="FINAL ANSWER: 1,000,000")]) == []

    letter_case = EvalCase(id="a", name="a", turns=["hi"],
                           expect={"answer_exact_any": ["A"]}, judge_rubric="r")
    assert eval_runner.check_expectations(letter_case, [_turn(answer="FINAL ANSWER: A")]) == []
    assert eval_runner.check_expectations(letter_case, [_turn(answer="FINAL ANSWER: The")]) != []
    assert eval_runner.check_expectations(letter_case, [_turn(answer="FINAL ANSWER: ...")]) != []

    span_case = EvalCase(id="bc", name="bc", turns=["hi"], tags=["browsecomp"],
                         expect={"answer_exact_any": ["1988-96"]}, judge_rubric="r")
    assert eval_runner.check_expectations(span_case, [_turn(answer="FINAL ANSWER: 1988-1996")]) == []
    assert eval_runner.check_expectations(span_case, [_turn(answer="FINAL ANSWER: 1988-1995")]) != []


def test_check_expectations_answer_exact_any():
    case = EvalCase(id="g", name="g", turns=["hi"],
                    expect={"answer_exact_any": ["1,000", "one thousand"]},
                    judge_rubric="r")
    # GAIA-style: normalization makes case/articles/punctuation/number
    # formatting irrelevant; the marker, last line and whole answer count.
    # A bare sentence is NOT a match (same as the GAIA scorer — the harness
    # must extract an answer, e.g. via the FINAL ANSWER marker).
    assert eval_runner.check_expectations(
        case, [_turn(answer="working...\nFINAL ANSWER: 1,000.")]) == []
    assert eval_runner.check_expectations(
        case, [_turn(answer="working...\nFINAL ANSWER: One Thousand")]) == []
    # Trailing explanation must not swallow the marker's answer line
    # (regression: gaia-935e2cff answered "Research" correctly, then explained).
    assert eval_runner.check_expectations(
        case, [_turn(answer="working...\nFINAL ANSWER: One Thousand\n"
                          "This follows from the definition above.")]) == []
    assert eval_runner.check_expectations(
        case, [_turn(answer="computed it above\n1,000")]) == []
    assert eval_runner.check_expectations(
        case, [_turn(answer="The answer is 1,000.")]) != []
    assert eval_runner.check_expectations(
        case, [_turn(answer="I think about 999")]) != []
    # earlier turns don't count — only the final answer
    assert eval_runner.check_expectations(
        case, [_turn(answer="1,000"), _turn(answer="999")]) != []


def test_validate_answer_exact_and_checker():
    base = {"name": "x", "turns": [{"user": "hi"}], "judge_rubric": "r"}
    ok = dict(base, expect={"answer_exact_any": ["42"],
                            "checker": "import sys; sys.exit(0)"})
    assert validate_case_dict("x", ok) == []
    errs = validate_case_dict("x", dict(base, expect={"answer_exact_any": "42"}))
    assert any("answer_exact_any" in e for e in errs)
    errs = validate_case_dict("x", dict(base, expect={"checker": 5}))
    assert any("checker" in e for e in errs)


def test_run_checker_pass_and_fail(tmp_path):
    (tmp_path / "data.txt").write_text("hello", encoding="utf-8")
    ok = ("import pathlib, sys; "
          "sys.exit(0 if pathlib.Path('data.txt').read_text() == 'hello' else 1)")
    assert eval_runner._run_checker(ok, tmp_path, [_turn(answer="hi")]) == []
    bad = "import sys; print('nope, wanted X'); sys.exit(1)"
    fails = eval_runner._run_checker(bad, tmp_path, [_turn(answer="hi")])
    assert len(fails) == 1 and "nope, wanted X" in fails[0]
    # EVAL_ANSWER carries the final answer into the grading script
    env = ("import os, sys; "
           "sys.exit(0 if os.environ['EVAL_ANSWER'] == '42' else 1)")
    assert eval_runner._run_checker(env, tmp_path,
                                    [_turn(answer="41"), _turn(answer="42")]
                                    ) == []


def test_run_case_checker_failure_blocks_pass(tmp_path, monkeypatch):
    """A failing checker is a deterministic check failure: judge pass is not
    enough, and the failure text reaches the stored row (and the judge)."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["some answer"])
    store = EvalStore(tmp_path / "eval.db")
    case = _case(expect={"checker": "import sys; print('checker says no'); "
                                    "sys.exit(1)"})
    row = run(eval_runner.run_case(rt, case, store))
    assert row["passed"] in (False, 0)
    assert any("checker says no" in f for f in row["check_failures"])
    store.close()


def test_run_case_checker_pass_allows_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["42"])
    store = EvalStore(tmp_path / "eval.db")
    case = _case(expect={
        "checker": ("import os, sys; "
                    "sys.exit(0 if os.environ['EVAL_ANSWER'] == '42' else 1)")})
    row = run(eval_runner.run_case(rt, case, store))
    assert row["passed"] in (True, 1)
    store.close()


# ---- correctness veto: the checker as a mid-run verify hook ------------------

def test_verify_hook_factory_runs_checker(tmp_path):
    """The hook runs the case's own checker against the candidate answer —
    green passes, red returns the failure as the veto report."""
    case = _case(expect={
        "checker": ("import os, sys; "
                    "sys.exit(0 if '42' in os.environ.get('EVAL_ANSWER', '') "
                    "else 1)")})
    hook = eval_runner._make_verify_hook(case, tmp_path, None)
    ok, _report = run(hook("the answer is 42"))
    assert ok is True
    ok, report = run(hook("no number here"))
    assert ok is False and "FAILED" in report


def test_verify_hook_factory_none_without_checker(tmp_path):
    assert eval_runner._make_verify_hook(_case(), tmp_path, None) is None


def test_run_case_attaches_verify_hook_for_single_turn_checker(
        tmp_path, monkeypatch):
    """Single-turn checker case: runtime.run gets verify={hook: ...} — the
    executed check vetoes 'done' mid-run (GVS5H: tests override self-report)."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["42"])
    store = EvalStore(tmp_path / "eval.db")
    case = _case(expect={"checker": "import sys; sys.exit(0)"})
    run(eval_runner.run_case(rt, case, store))
    verify = rt.calls[0][1]["verify"]
    assert verify and callable(verify["hook"])
    assert verify["command"] == "eval:demo checker"
    assert verify["max_checks"] == 3
    store.close()


def test_run_case_no_verify_hook_for_multi_turn_or_adaptive(
        tmp_path, monkeypatch):
    """Multi-turn/adaptive checkers grade state that LATER turns produce —
    vetoing turn 1 would be wrong, so no hook is attached."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    store = EvalStore(tmp_path / "eval.db")
    rt = _FakeRuntime(["a", "b"])
    case = _case(turns=["one", "two"],
                 expect={"checker": "import sys; sys.exit(0)"})
    run(eval_runner.run_case(rt, case, store))
    assert rt.calls[0][1]["verify"] is None
    rt2 = _FakeRuntime(["a"])
    case2 = _case(driver="adaptive",
                  expect={"checker": "import sys; sys.exit(0)"})
    monkeypatch.setattr(eval_runner, "_next_probe",
                        lambda *a, **k: _probe_done())
    run(eval_runner.run_case(rt2, case2, store))
    assert rt2.calls[0][1]["verify"] is None
    store.close()


async def _probe_done():
    return {"message": None, "cost_usd": 0.0, "tokens": 0}


def test_run_case_verify_gate_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["42"])
    rt.config["eval"]["verify_gate"] = False
    store = EvalStore(tmp_path / "eval.db")
    case = _case(expect={"checker": "import sys; sys.exit(0)"})
    run(eval_runner.run_case(rt, case, store))
    assert rt.calls[0][1]["verify"] is None
    store.close()


# ---- container cases (podman) -------------------------------------------------

def test_validate_container_block():
    import yaml
    base = "name: x\nturns: [{user: hi}]\njudge_rubric: r\n"
    ok = yaml.safe_load(base + "container: {image: benchlab-tb-x-a1b2c3}\n")
    assert validate_case_dict("demo", ok) == []
    ok2 = yaml.safe_load(base + "container:\n  image: reg.local/ns/img:1.2\n"
                               "  workdir: /work\n")
    assert validate_case_dict("demo", ok2) == []
    for extra, needle in [
        ("container: [1]", "container must be a mapping"),
        ("container: {}", "container.image is required"),
        ("container: {workdir: /app}", "container.image is required"),
        ("container: {image: ''}", "container.image is required"),
        ("container: {image: 'bad tag!'}", "container.image is required"),
        ("container: {image: ok, workdir: rel/dir}", "absolute path"),
        ("container: {image: ok, network: 1}", "container.network must be a boolean"),
        ("container: {image: ok, bogus: 1}", "unknown container key 'bogus'"),
        ("budget: [1]", "budget must be a mapping"),
        ("budget: {bogus: 1}", "unknown budget key 'bogus'"),
        ("budget: {turn_wall_clock_s: -5}", "turn_wall_clock_s must be an int"),
        ("budget: {turn_wall_clock_s: true}", "turn_wall_clock_s must be an int"),
        ("bogus_top: 1", "unknown case key 'bogus_top'"),
    ]:
        errors = validate_case_dict("demo", yaml.safe_load(base + extra))
        assert any(needle in e for e in errors), (extra, errors)
    # network + budget are valid when well-formed
    ok3 = yaml.safe_load(base + "container: {image: ok, network: true}\n"
                                "budget: {turn_wall_clock_s: 1200}\n")
    assert validate_case_dict("demo", ok3) == []


def test_parse_case_container_roundtrip():
    c = parse_case("demo", _VALID + "container: {image: img:1, workdir: /app}\n",
                   "builtin")
    assert c.container == {"image": "img:1", "workdir": "/app"}
    assert c.to_dict()["container"] == {"image": "img:1", "workdir": "/app"}
    # absent by default
    assert parse_case("demo", _VALID, "builtin").container == {}


class _FakePodman:
    """Records eval_runner._podman calls; replays scripted (rc, out)."""
    def __init__(self, image_exists=True, run_rc=0):
        self.calls = []
        self.image_exists = image_exists
        self.run_rc = run_rc

    def __call__(self, *args, timeout=60):
        self.calls.append(list(args))
        if args[:2] == ("image", "exists"):
            return (0, b"") if self.image_exists else (1, b"")
        if args[0] == "create":
            return (0, b"tmp-ctr\n")
        if args[0] == "run":
            return (self.run_rc, b"ctr-abc123\n" if self.run_rc == 0
                    else b"boom")
        return (0, b"")                      # cp / rm / stop


def _podman_on(monkeypatch, fake):
    monkeypatch.setattr(eval_runner, "_podman", fake)
    monkeypatch.setattr(eval_runner.shutil, "which",
                        lambda name: "/usr/bin/podman")


def test_run_case_container_lifecycle(tmp_path, monkeypatch):
    """Full container flow with a fake podman: image check → run → tools_patch
    injection → checker gets EVAL_CONTAINER_ID → stop in cleanup."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    fake = _FakePodman()
    _podman_on(monkeypatch, fake)
    rt = _FakeRuntime(["done"])
    store = EvalStore(tmp_path / "eval.db")
    checker = ("import os, sys; "
               "sys.exit(0 if os.environ.get('EVAL_CONTAINER_ID') "
               "== 'ctr-abc123' and os.environ.get('EVAL_CONTAINER_WORKDIR') "
               "== '/app' else 1)")
    case = _case(container={"image": "benchlab-tb-x-abc", "workdir": "/app"},
                 expect={"checker": checker})
    row = run(eval_runner.run_case(rt, case, store))
    assert row["passed"] in (True, 1), row.get("check_failures")
    # podman call sequence: exists → create/cp/rm (image /app materialized
    # into the work_root — the bind mount would hide it) → run → stop →
    # unshare scrub (container-uid files out of the sandbox before rmtree)
    seq = [c[0] for c in fake.calls]
    assert seq == ["image", "create", "cp", "rm", "run", "stop", "unshare"], \
        fake.calls
    assert fake.calls[2][1].endswith(":/app/.")
    run_cmd = fake.calls[4]
    assert run_cmd[:2] == ["run", "-d"] and "--rm" in run_cmd
    # network defaults ON (official TB posture); opt-out is per-case
    assert "--network" not in run_cmd
    vol = run_cmd[run_cmd.index("-v") + 1]
    assert vol.endswith(":/app:rw")
    assert run_cmd[-3:] == ["benchlab-tb-x-abc", "sleep", "infinity"]
    assert fake.calls[5] == ["stop", "ctr-abc123"]
    # code.run/code.execute routed into the container via run_overrides tools_patch
    patch = rt.calls[0][1]["run_overrides"]["tools_patch"]
    assert patch["code"]["container"] == {"id": "ctr-abc123",
                                          "workdir": "/app",
                                          "python": "python3"}
    store.close()


def test_run_case_container_network_opt_in(tmp_path, monkeypatch):
    """Network defaults ON for container cases (download tasks, official TB
    posture); a case opts out with container.network: false → --network none."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    store = EvalStore(tmp_path / "eval.db")
    # default (no network key): no --network none
    fake = _FakePodman()
    _podman_on(monkeypatch, fake)
    run(eval_runner.run_case(
        _FakeRuntime(["done"]),
        _case(container={"image": "img", "workdir": "/app"}), store))
    run_cmd = [c for c in fake.calls if c[0] == "run"][0]
    assert "--network" not in run_cmd
    # explicit opt-out: air-gapped
    fake2 = _FakePodman()
    _podman_on(monkeypatch, fake2)
    run(eval_runner.run_case(
        _FakeRuntime(["done"]),
        _case(container={"image": "img", "workdir": "/app",
                         "network": False}), store))
    run_cmd2 = [c for c in fake2.calls if c[0] == "run"][0]
    assert "--network" in run_cmd2 and "none" in run_cmd2
    store.close()


def test_run_case_container_cleanup_on_error(tmp_path, monkeypatch):
    """A crashing turn still stops the container (the exception propagates to
    run_suite, which records the crash row)."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    fake = _FakePodman()
    _podman_on(monkeypatch, fake)

    class _CrashRuntime(_FakeRuntime):
        async def run(self, message, **kwargs):
            raise RuntimeError("boom")

    rt = _CrashRuntime(["x"])
    store = EvalStore(tmp_path / "eval.db")
    case = _case(container={"image": "img"})
    with pytest.raises(RuntimeError, match="boom"):
        run(eval_runner.run_case(rt, case, store))
    assert ["stop", "ctr-abc123"] in fake.calls
    store.close()


def test_run_case_container_preflight_skips(tmp_path, monkeypatch):
    """No podman → skip; image not built → skip pointing at bench.import.
    Capability gate, like requires_tools: never a failure, never a run."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    store = EvalStore(tmp_path / "eval.db")
    case = _case(container={"image": "benchlab-tb-x-abc"})
    # podman binary missing
    monkeypatch.setattr(eval_runner.shutil, "which", lambda name: None)
    rt = _FakeRuntime(["x"])
    row = run(eval_runner.run_case(rt, case, store))
    assert row["skipped"] is True and "podman" in row["note"]
    assert rt.calls == []
    # image missing locally
    fake = _FakePodman(image_exists=False)
    _podman_on(monkeypatch, fake)
    row = run(eval_runner.run_case(rt, case, store))
    assert row["skipped"] is True and "bench.import" in row["note"]
    assert rt.calls == []
    assert fake.calls == [["image", "exists", "benchlab-tb-x-abc"]]
    # container fails to start
    fake2 = _FakePodman(run_rc=1)
    _podman_on(monkeypatch, fake2)
    row = run(eval_runner.run_case(rt, case, store))
    assert row["skipped"] is True and "failed to start" in row["note"]
    store.close()


# ---- compose (multi-service) container cases -------------------------------------

def test_validate_container_compose_keys():
    import yaml
    base = "name: x\nturns: [{user: hi}]\njudge_rubric: r\n"
    ok = yaml.safe_load(base + "container: {image: img:1, compose: /srv/tasks/x}\n")
    assert validate_case_dict("demo", ok) == []
    ok2 = yaml.safe_load(base + "container: {image: img:1, compose: /srv/tasks/x,"
                               " client_service: agent_1}\n")
    assert validate_case_dict("demo", ok2) == []
    for extra, needle in [
        ("container: {image: img, compose: rel/dir}",
         "container.compose must be an absolute path"),
        ("container: {image: img, compose: 5}",
         "container.compose must be an absolute path"),
        ("container: {image: img, compose: /x, client_service: 'Bad Name!'}",
         "container.client_service must be a compose service name"),
    ]:
        errors = validate_case_dict("demo", yaml.safe_load(base + extra))
        assert any(needle in e for e in errors), (extra, errors)


def test_parse_case_container_compose_roundtrip():
    c = parse_case("demo", _VALID + "container: {image: img:1, workdir: /app, "
                   "compose: /srv/tasks/x, client_service: client}\n", "custom")
    assert c.container == {"image": "img:1", "workdir": "/app",
                           "compose": "/srv/tasks/x",
                           "client_service": "client"}
    assert c.to_dict()["container"] == c.container


class _FakeCompose:
    """Records eval_runner._compose calls; replays scripted (rc, out). The
    override file's content is snapshotted at `up` time — teardown removes
    the per-run aux dir before the assertions run."""
    def __init__(self, up_rc=0):
        self.calls = []
        self.up_rc = up_rc

    def __call__(self, project, compose_files, env, *args, timeout=60):
        rec = {"project": project, "files": list(compose_files),
               "env": dict(env), "args": list(args)}
        if args and args[0] == "up":
            rec["override_body"] = Path(compose_files[-1]).read_text()
            self.calls.append(rec)
            return (self.up_rc, b"" if self.up_rc == 0 else b"boom")
        self.calls.append(rec)
        return (0, b"")                      # down


class _FakePodmanCompose(_FakePodman):
    """_FakePodman plus a running-state answer for the compose readiness
    poll (podman inspect for status and exit code)."""
    def __call__(self, *args, timeout=60):
        if args[0] == "inspect":
            self.calls.append(list(args))
            return (0, b"running 0\n")
        return super().__call__(*args, timeout=timeout)


def _compose_case(tmp_path, **container_kw):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "docker-compose.yaml").write_text(
        "services:\n  client:\n    image: x\n  db:\n    image: y\n",
        encoding="utf-8")
    ctr = {"image": "benchlab-tb-x-abc", "workdir": "/app",
           "compose": str(task_dir)}
    ctr.update(container_kw)
    return _case(container=ctr), task_dir


def test_run_case_compose_lifecycle(tmp_path, monkeypatch):
    """Multi-service flow with fake podman/_compose: compose preflight →
    `up -d` with a per-run project + TB env + work_root override → checker
    gets EVAL_CONTAINER_ID = <project>_client → `down -v` teardown instead
    of podman stop."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    fake = _FakePodmanCompose()
    _podman_on(monkeypatch, fake)
    fcomp = _FakeCompose()
    monkeypatch.setattr(eval_runner, "_compose", fcomp)
    rt = _FakeRuntime(["done"])
    store = EvalStore(tmp_path / "eval.db")
    checker = ("import os, sys; cid = os.environ.get('EVAL_CONTAINER_ID', ''); "
               "sys.exit(0 if cid.startswith('evdemo-') and "
               "cid.endswith('_client') else 1)")
    case, task_dir = _compose_case(tmp_path, client_service="client")
    case.expect = {"checker": checker}
    row = run(eval_runner.run_case(rt, case, store))
    assert row["passed"] in (True, 1), row.get("check_failures")
    # podman: image exists → create/cp/rm materialize → inspect poll; no
    # `run`/`stop` — lifecycle is compose's.
    seq = [c[0] for c in fake.calls]
    assert seq == ["image", "create", "cp", "rm", "inspect", "unshare"], \
        fake.calls
    up, down = fcomp.calls
    assert up["args"] == ["up", "-d"]
    assert up["project"].startswith("evdemo-")
    # compose files: the task's own compose first, the generated override
    # second; the override mounts the case work_root at /app
    assert up["files"][0] == str(task_dir / "docker-compose.yaml")
    assert "override" in Path(up["files"][1]).name
    body = up["override_body"]
    assert "client:" in body and ":/app:rw" in body
    env = up["env"]
    assert env["T_BENCH_TASK_DOCKER_CLIENT_IMAGE_NAME"] == "benchlab-tb-x-abc"
    assert env["T_BENCH_TASK_DOCKER_CLIENT_CONTAINER_NAME"] == \
        f"{up['project']}_client"
    assert env["T_BENCH_TEST_DIR"] == "/tests"
    assert env["T_BENCH_CONTAINER_LOGS_PATH"] == "/logs"
    assert env["T_BENCH_CONTAINER_AGENT_LOGS_PATH"] == "/agent-logs"
    assert env["T_BENCH_TASK_LOGS_PATH"].endswith("logs")
    # no host secrets leak into the compose env
    assert "HF_TOKEN" not in env and "OPENAI_API_KEY" not in env
    # tools_patch routing matches the single-container shape (+compose keys)
    patch = rt.calls[0][1]["run_overrides"]["tools_patch"]
    assert patch["code"]["container"]["id"] == f"{up['project']}_client"
    assert patch["code"]["container"]["workdir"] == "/app"
    assert patch["code"]["container"]["compose_project"] == up["project"]
    # teardown: down -v on the same project/files/env, no podman stop
    assert down["args"] == ["down", "-v", "-t", "10"]
    assert down["project"] == up["project"] and down["files"] == up["files"]
    store.close()


def test_run_case_compose_up_failure_skips(tmp_path, monkeypatch):
    """A failed `compose up` skips the case (never crashes it) and cleans
    up any partially started services."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    fake = _FakePodmanCompose()
    _podman_on(monkeypatch, fake)
    fcomp = _FakeCompose(up_rc=1)
    monkeypatch.setattr(eval_runner, "_compose", fcomp)
    rt = _FakeRuntime(["done"])
    store = EvalStore(tmp_path / "eval.db")
    case, _ = _compose_case(tmp_path)
    row = run(eval_runner.run_case(rt, case, store))
    assert row["skipped"] is True and "failed to start" in row["note"]
    assert rt.calls == []
    assert [c["args"][0] for c in fcomp.calls] == ["up", "down"]
    store.close()


def test_run_case_compose_preflight_skips(tmp_path, monkeypatch):
    """podman-compose missing or compose dir without a compose file →
    preflight skip note, like every container capability gate."""
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    store = EvalStore(tmp_path / "eval.db")
    case, _ = _compose_case(tmp_path)
    # podman-compose not on PATH (podman itself is)
    monkeypatch.setattr(
        eval_runner.shutil, "which",
        lambda name: "/usr/bin/podman" if name == "podman" else None)
    rt = _FakeRuntime(["x"])
    row = run(eval_runner.run_case(rt, case, store))
    assert row["skipped"] is True and "podman-compose" in row["note"]
    assert rt.calls == []
    # compose dir exists but holds no docker-compose.yaml
    fake = _FakePodmanCompose()
    _podman_on(monkeypatch, fake)
    empty = tmp_path / "empty"
    empty.mkdir()
    case2 = _case(container={"image": "benchlab-tb-x-abc",
                             "compose": str(empty)})
    row = run(eval_runner.run_case(rt, case2, store))
    assert row["skipped"] is True and "docker-compose.yaml" in row["note"]
    assert rt.calls == []
    store.close()


# ---- _compose subprocess helper ------------------------------------------------

def test_compose_helper_happy_path(monkeypatch):
    """_compose spawns `podman compose -p <project> -f ... <args>` detached
    (own session, no stdin) and returns (rc, output) without raising."""
    import subprocess as sp
    captured = {}

    class _Proc:
        pid = 111
        returncode = 0
        stdout = None

        def communicate(self, timeout=None):
            return (b"stack up\n", None)

    def _popen(argv, **kw):
        captured["argv"] = argv
        captured["kw"] = kw
        return _Proc()

    monkeypatch.setattr(sp, "Popen", _popen)
    rc, out = eval_runner._compose("evx-1", ["/a/docker-compose.yaml"],
                                   {"PATH": "/bin"}, "up", "-d", timeout=5)
    assert rc == 0 and out == b"stack up\n"
    assert captured["argv"] == ["podman", "compose", "-p", "evx-1",
                                "-f", "/a/docker-compose.yaml", "up", "-d"]
    assert captured["kw"]["start_new_session"] is True
    assert captured["kw"]["stdin"] == sp.DEVNULL
    assert captured["kw"]["env"] == {"PATH": "/bin"}


def test_compose_timeout_kills_process_group(monkeypatch):
    """A timed-out compose call SIGKILLs the whole process group (podman-
    compose grandchildren must not outlive the call), and a survivor still
    holding the pipes doesn't hang the second communicate — rc 127 either
    way, never an exception."""
    import signal
    import subprocess as sp

    class _Proc:
        pid = 4321
        returncode = None
        stdout = None

        def communicate(self, timeout=None):
            raise sp.TimeoutExpired(cmd="podman compose", timeout=timeout)

    monkeypatch.setattr(sp, "Popen", lambda *a, **k: _Proc())
    kills = []
    monkeypatch.setattr(eval_runner.os, "killpg",
                        lambda pgid, sig: kills.append((pgid, sig)))
    monkeypatch.setattr(eval_runner.os, "getpgid", lambda pid: pid)
    rc, out = eval_runner._compose("evx-2", ["/a.yaml"], {"PATH": "/bin"},
                                   "up", "-d", timeout=1)
    assert rc == 127 and out
    assert kills == [(4321, signal.SIGKILL)]


def test_compose_timeout_returns_partial_output(monkeypatch):
    """The post-kill communicate recovers what the stack printed before
    dying — that's the skip note's diagnostic."""
    import subprocess as sp

    class _Proc:
        pid = 55
        returncode = None
        stdout = None

        def __init__(self):
            self.n = 0

        def communicate(self, timeout=None):
            self.n += 1
            if self.n == 1:
                raise sp.TimeoutExpired(cmd="x", timeout=timeout)
            return (b"pull-error: short name\n", None)

    monkeypatch.setattr(sp, "Popen", lambda *a, **k: _Proc())
    monkeypatch.setattr(eval_runner.os, "killpg", lambda *a: None)
    monkeypatch.setattr(eval_runner.os, "getpgid", lambda pid: pid)
    rc, out = eval_runner._compose("evx-3", ["/a.yaml"], {}, "up", "-d",
                                   timeout=1)
    assert rc == 127 and out == b"pull-error: short name\n"


def test_run_case_checker_does_not_block_event_loop(tmp_path, monkeypatch):
    """Readiness audit BE-2/QA-3: the grading checker is subprocess.run with
    up to a 480s timeout — called directly on the web server's only event
    loop it froze the console, every SSE stream and /api/health, and stalled
    in-flight runs. It must run off the loop (asyncio.to_thread)."""
    import asyncio as aio
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    rt = _FakeRuntime(["done"])
    store = EvalStore(tmp_path / "eval.db")
    case = _case(expect={"checker": "import time, sys; time.sleep(0.3); "
                                    "sys.exit(0)"})

    async def main():
        ticks = 0
        stop = False

        async def ticker():
            nonlocal ticks
            while not stop:
                ticks += 1
                await aio.sleep(0.02)

        t = aio.ensure_future(ticker())
        row = await eval_runner.run_case(rt, case, store)
        stop = True
        await t
        return row, ticks

    row, ticks = aio.run(main())
    store.close()
    assert row["passed"] in (True, 1)
    assert ticks >= 5        # the loop kept ticking during the 0.3s checker


def test_judge_flags_silent_proxy_fallback(monkeypatch):
    """The proxy can silently fall back to another deployment (dead cloud key
    → local brain): the verdict must say WHO actually answered, or 'glm-5.2'
    verdicts quietly written by k2-horizon poison judge telemetry (found live:
    OpenRouter key-limit 403 made every judge call a silent local verdict)."""
    async def served_by_local(cfg, alias, messages, **kw):
        return {"status": "ok", "model_name": "glm-5.2",
                "served_model": "k2-horizon-7b", "cost_usd": 0.0,
                "tokens": 5, "error": None, "finish_reason": "stop",
                "content": '{"pass": true, "score": 8, "notes": "ok",'
                           ' "classification": "none"}'}

    monkeypatch.setattr(eval_runner, "_model_text", served_by_local)
    cfg = eval_runner.config({"eval": {"judge_model": "glm-5.2"}})
    out = run(eval_runner._judge({}, cfg, _case(), [_turn()], [], None))
    assert out["pass"] is True and out["error"] is None
    assert "silently answered by k2-horizon-7b" in out["notes"]


def test_judge_no_flag_on_provider_prefix(monkeypatch):
    """OpenRouter reports the underlying id (z-ai/glm-5.2) when it serves the
    glm-5.2 alias itself — a provider prefix, not a fallback: no flag."""
    async def served_normally(cfg, alias, messages, **kw):
        return {"status": "ok", "model_name": "glm-5.2",
                "served_model": "z-ai/glm-5.2", "cost_usd": 0.0,
                "tokens": 5, "error": None, "finish_reason": "stop",
                "content": '{"pass": true, "score": 8, "notes": "ok",'
                           ' "classification": "none"}'}

    monkeypatch.setattr(eval_runner, "_model_text", served_normally)
    cfg = eval_runner.config({"eval": {"judge_model": "glm-5.2"}})
    out = run(eval_runner._judge({}, cfg, _case(), [_turn()], [], None))
    assert out["pass"] is True
    assert "silently answered" not in out["notes"]


# ---- natural recall: auto selection and sandbox fixtures -----------------------


def test_parse_tool_selection_and_recall_fixtures_roundtrip():
    import yaml
    text = _VALID + """
tool_selection: auto
fixtures:
  memory:
    - content: seed-only fact
      kind: fact
recall:
  collection: telescope
  memory:
    - content: prefetched fact
      tags: telescope optics
      source: eval
  rag:
    - source: manual
      text: Let the telescope cool for 20 minutes.
"""
    case = parse_case("demo", text, "builtin")
    assert case.tool_selection == "auto"
    assert case.fixtures["memory"][0]["content"] == "seed-only fact"
    assert case.recall["collection"] == "telescope"
    assert case.to_dict()["fixtures"] == case.fixtures
    assert case.to_dict()["recall"] == case.recall
    default = parse_case("demo", _VALID, "builtin")
    assert default.tool_selection == "static"
    assert default.fixtures == {} and default.recall == {}
    for extra, needle in [
        ("tool_selection: sometimes\n", "tool_selection"),
        ("recall: {bogus: true}\n", "unknown recall key"),
        ("recall: {rag: [{text: evidence}]}\n", "collection"),
        ("fixtures: {memory: [{content: 42}]}\n", "string"),
    ]:
        raw = yaml.safe_load(_VALID + extra)
        errors = validate_case_dict("demo", raw)
        assert any(needle in error for error in errors), errors


def test_run_case_auto_uses_selector_with_safe_complement(tmp_path):
    rt = _mini_runtime(confirm_on=True)
    store = EvalStore(tmp_path / "eval.db")
    case = _case(tool_selection="auto", judge=False, expect={})
    run(eval_runner.run_case(rt, case, store))
    kwargs = rt.calls[0][1]
    assert kwargs["tools"] is None
    assert kwargs["disabled_tools"] == {"fs.delete", "eval.run"}
    patch = kwargs["run_overrides"]["config_patch"]
    assert patch["tool_selection"]["mode"] == "auto"
    assert patch["tool_selection"]["recall"] == {"enabled": False}
    assert kwargs["run_overrides"]["recall_collection"] is None
    assert kwargs["run_overrides"]["recall_query"] == "hi"
    store.close()


def test_run_case_auto_fixed_tools_only_takes_precedence(tmp_path):
    rt = _mini_runtime(confirm_on=True)
    store = EvalStore(tmp_path / "eval.db")
    case = _case(tool_selection="auto", judge=False, expect={})
    run(eval_runner.run_case(
        rt, case, store, variant={"label": "fixed", "tools_only": ["fs.read"]}))
    kwargs = rt.calls[0][1]
    assert kwargs["tools"] == ["fs.read"]
    assert kwargs["disabled_tools"] is None
    assert kwargs["run_overrides"]["architect_mode"] == "direct"
    assert "mode" not in kwargs["run_overrides"]["config_patch"]["tool_selection"]
    store.close()


def test_run_case_auto_requires_tools_retains_safe_universe_skip(tmp_path):
    rt = _mini_runtime(confirm_on=True)
    store = EvalStore(tmp_path / "eval.db")
    case = _case(tool_selection="auto", requires_tools=["fs.delete"])
    row = run(eval_runner.run_case(rt, case, store))
    assert row["skipped"] is True and "fs.delete" in row["note"]
    assert rt.calls == []
    store.close()


def test_run_case_recall_seeding_config_and_raw_query(tmp_path, monkeypatch):
    import sqlite3

    from tools.rag import store as rag_store
    embed_calls = []

    async def fake_embed(texts, _ctx):
        embed_calls.append(list(texts))
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(rag_store, "_embed", fake_embed)

    class _RecallProbeRuntime(_FakeRuntime):
        async def run(self, message, **kwargs):
            paths_patch = kwargs["run_overrides"]["tools_patch"]
            con = sqlite3.connect(paths_patch["memory"]["db_path"])
            self.memory_rows = con.execute(
                "SELECT content, kind, tags, source, owner FROM memory "
                "ORDER BY id").fetchall()
            con.close()
            con = sqlite3.connect(paths_patch["rag"]["db_path"])
            self.rag_rows = con.execute(
                "SELECT collection, source, text, owner FROM rag_doc").fetchall()
            con.close()
            return await super().run(message, **kwargs)

    rt = _RecallProbeRuntime(["20 minutes"])
    store = EvalStore(tmp_path / "eval.db")
    case = _case(
        tool_selection="auto", judge=False, expect={},
        turns=["How long should it cool?"],
        project={"files": {"note.txt": "fixture"}},
        fixtures={"memory": [{"content": "seed-only fact", "kind": "fact"}]},
        recall={
            "collection": "telescope",
            "memory": [{"content": "prefetched fact", "tags": "optics",
                        "source": "eval"}],
            "rag": [{"source": "manual",
                     "text": "Cool the telescope for 20 minutes."}],
        })
    run(eval_runner.run_case(rt, case, store))
    kwargs = rt.calls[0][1]
    overrides = kwargs["run_overrides"]
    assert overrides["recall_query"] == "How long should it cool?"
    assert overrides["recall_collection"] == "telescope"
    assert overrides["config_patch"]["web"]["projects_dir"].endswith("projects")
    assert overrides["config_patch"]["tool_selection"]["recall"] == {"enabled": True}
    assert rt.memory_rows == [
        ("seed-only fact", "fact", "", "", "_eval"),
        ("prefetched fact", "note", "optics", "eval", "_eval"),
    ]
    assert rt.rag_rows == [(
        "telescope", "manual", "Cool the telescope for 20 minutes.", "_eval")]
    assert embed_calls == [["Cool the telescope for 20 minutes."]]
    assert kwargs["tools"] is None
    assert json.loads(store.results("demo")[0]["transcript"])[0]["tools"] == [
        "web.search"]
    store.close()


def test_run_case_fixture_only_leaves_recall_disabled(tmp_path):
    rt = _FakeRuntime(["ok"])
    store = EvalStore(tmp_path / "eval.db")
    case = _case(judge=False, expect={},
                 fixtures={"memory": [{"content": "model must search"}]})
    run(eval_runner.run_case(rt, case, store))
    patch = rt.calls[0][1]["run_overrides"]["config_patch"]
    assert patch["tool_selection"]["recall"] == {"enabled": False}
    assert rt.calls[0][1]["run_overrides"]["recall_collection"] is None
    store.close()


def test_run_case_recall_seed_failure_is_loud(tmp_path, monkeypatch):
    from tools.rag import store as rag_store

    async def failed_embed(_texts, _ctx):
        raise OSError("embedder offline")

    monkeypatch.setattr(rag_store, "_embed", failed_embed)
    rt = _FakeRuntime(["must not run"])
    store = EvalStore(tmp_path / "eval.db")
    case = _case(recall={"collection": "telescope",
                         "rag": [{"text": "evidence"}]})
    with pytest.raises(RuntimeError, match="recall.rag.*embedder offline"):
        run(eval_runner.run_case(rt, case, store))
    assert rt.calls == []
    store.close()


def test_run_case_auto_grades_actual_or_unknown_availability(
        tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / "trace.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " run_id TEXT NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL,"
                " iteration INTEGER, payload_json TEXT)")
    con.execute("INSERT INTO events(run_id, ts, kind, payload_json) "
                "VALUES ('fake-1', 0, 'tool_selection', ?)",
                (json.dumps({"available": ["fs.read"]}),))
    con.commit()
    con.close()
    monkeypatch.setattr(paths, "TRACE_DB", db)
    case = _case(tool_selection="auto", judge=False,
                 expect={"must_use_tools": ["fs.write"]})
    rt = _mini_runtime(confirm_on=True)
    store = EvalStore(tmp_path / "eval.db")
    row = run(eval_runner.run_case(rt, case, store))
    assert any("not available" in failure
               for failure in row["check_failures"])
    store.close()

    monkeypatch.setattr(paths, "TRACE_DB", tmp_path / "missing.db")
    rt2 = _mini_runtime(confirm_on=True)
    store2 = EvalStore(tmp_path / "eval2.db")
    row2 = run(eval_runner.run_case(rt2, case, store2))
    assert row2["check_failures"] == [
        "expected tool 'fs.write' was never called"]
    store2.close()


def test_transcript_blob_empty_and_capped_valid_json():
    from runtime.eval_store import _transcript_blob
    assert _transcript_blob([]) == "[]"
    blob = _transcript_blob([{"answer": "x" * 50000, "tools": [{"name": "fs.read"}]}])
    assert len(blob) <= 20000
    parsed = json.loads(blob)
    assert isinstance(parsed, list) and parsed


def test_checker_interpreter_isolated(tmp_path):
    from runtime.eval_runner import _run_checker
    assert not _run_checker("import sys; assert sys.flags.isolated", tmp_path, [])


# ---- backend recovery grace window & run-local model allowlist ------------

@pytest.mark.asyncio
async def test_backend_recovered_probe_contract():
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from runtime.eval_runner import _backend_recovered

    def _free_port() -> int:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    class _Ok(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
        def log_message(self, *a):
            pass

    port = _free_port()
    srv = HTTPServer(("127.0.0.1", port), _Ok)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert await _backend_recovered(
            {"orchestrator": {"litellm_base": f"http://127.0.0.1:{port}"}},
            attempts=1, delay_s=0) is True
    finally:
        srv.shutdown()

    assert await _backend_recovered(
        {"orchestrator": {"litellm_base": f"http://127.0.0.1:{_free_port()}"}},
        attempts=2, delay_s=0) is False
    assert await _backend_recovered({}, attempts=1, delay_s=0) is False


def test_eval_model_allowlist_aliases_routes_tools_and_fallbacks(monkeypatch):
    import copy

    from runtime.preset_store import alias_allowed, preset_allowed
    from runtime.tool_base import ToolContext
    from tools.llm.cloud_models import _call_via_litellm
    from tools.model import catalog
    from tools.model.catalog import ModelUse

    base_cfg = {
        "models": {
            "slots": {"brain": "brain", "specialist": "coder"},
            "presets": {
                "brain": {"alias": "local-orchestrator", "port": 8090, "gpu": "0,1",
                          "strengths": ["reasoning"]},
                "coder": {"alias": "local-specialist", "port": 8080, "gpu": "0,1",
                          "strengths": ["coding"]},
                "other": {"alias": "local-other", "port": 8081, "gpu": "1",
                          "strengths": ["security"]},
            },
        }
    }

    assert preset_allowed(base_cfg, "anything") is True
    assert alias_allowed(base_cfg, "local-specialist") is True
    assert alias_allowed(base_cfg, "glm-5.2") is True

    brain_only = copy.deepcopy(base_cfg)
    brain_only["models"]["allowed_presets"] = ["brain"]
    assert preset_allowed(brain_only, "brain") is True and preset_allowed(brain_only, "coder") is False
    assert alias_allowed(brain_only, "local-orchestrator") is True and alias_allowed(brain_only, None) is True
    assert alias_allowed(brain_only, "local-specialist") is False and alias_allowed(brain_only, "glm-5.2") is False

    async def fake_live_slot(config, gpu=None, slot="specialist"):
        return {"preset": "coder", "alias": "local-specialist",
                "serving": "coder", "strengths": ["coding"]}

    monkeypatch.setattr(catalog, "live_slot", fake_live_slot)
    assert run(catalog.strength_route(base_cfg, "coding")) == {
        "mode": "live", "alias": "local-specialist"}
    assert run(catalog.strength_route(brain_only, "coding")) == {}
    assert catalog.tagged_presets(brain_only, "security") == []

    ctx = ToolContext(request_id="r", config=brain_only, budget=object())
    r_use = run(ModelUse().execute({"preset": "coder"}, ctx))
    assert r_use.status == "error" and "allowed_presets" in r_use.error
    r_llm = run(_call_via_litellm("local-specialist", "task", None, None, False, None, ctx))
    assert r_llm.status == "error" and "allowed_presets" in r_llm.error

    fb_cfg = copy.deepcopy(base_cfg)
    fb_cfg["models"]["presets"]["turbo"] = {
        "alias": "local-specialist", "port": 8082, "strengths": ["coding"]}
    fb_cfg["models"]["allowed_presets"] = ["coder", "brain"]

    async def fake_multi_slot(config, gpu=None, slot="specialist"):
        return {
            "specialist": {"preset": "coder", "alias": "local-specialist",
                           "serving": "coder", "strengths": ["coding"]},
            "specialist2": {"preset": "turbo", "alias": "local-specialist2",
                            "serving": "turbo", "strengths": ["coding"]},
            "brain": {"preset": "brain", "alias": "local-orchestrator",
                      "serving": "brain", "strengths": ["reasoning"]},
        }.get(slot)

    monkeypatch.setattr(catalog, "live_slot", fake_multi_slot)
    assert run(catalog.live_strength_fallbacks(fb_cfg, "coding", "local-specialist")) == [
        "local-preset-brain"]


def test_checker_diagnoses_safe_path_without_loosening_isolation(tmp_path, monkeypatch):
    import subprocess
    import sys

    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    (tmp_path / "local_tracker.py").write_text("amount = 12")
    probe = "import local_tracker; assert local_tracker.amount == 12"
    subprocess.run([sys.executable, "-c", probe], cwd=tmp_path, check=True)
    checker = ("import subprocess, sys; assert sys.flags.isolated; "
               f"sys.exit(subprocess.call([sys.executable, '-c', {probe!r}]))")
    case = _case(expect={"checker": checker})
    ok, report = run(eval_runner._make_verify_hook(case, tmp_path, None)("done"))
    assert not ok and "ModuleNotFoundError" in report
    assert "PYTHONSAFEPATH=1" in report
    case.tags = ["tb-4.1"]
    ok, report = run(eval_runner._make_verify_hook(case, tmp_path, None)("done"))
    assert not ok and "local_tracker" not in report and "PYTHONSAFEPATH" not in report


@pytest.mark.parametrize(("content", "finish", "status"), [
    ('{"pass":true,"score":10}', "length", "ok"),
    ('{"pass":"false"}', "stop", "ok"),
    ('{"score":9}', "stop", "ok"),
    ('[{"pass":true}]', "stop", "ok"),
    ("", "stop", "ok"),
    ("", None, "error"),
])
def test_missing_verdict_is_unmeasured(tmp_path, monkeypatch, content, finish, status):
    async def broken(*args, **kwargs):
        return dict(status=status, content=content, finish_reason=finish, error=None,
                    model_name="judge", tokens=10, cost_usd=0.0)

    monkeypatch.setattr(eval_runner, "_model_text", broken)
    store = EvalStore(tmp_path / "eval.db")
    row = run(eval_runner.run_case(_FakeRuntime(["all prices are 2026"]), _case(), store))
    assert row["judge_error"] and not row.get("auto_retriable")
    assert not row.get("proposal_id")
    saved = store.results()[0]
    assert saved["status"] == "invalid" and saved["score"] is None and not saved["passed"]


def test_judge_recovers_boolean_failure_after_incomplete_pass(tmp_path, monkeypatch):
    replies = iter([('{"pass":true}', "length"), ('{"pass":false,"score":2}', "stop")])

    async def judge(*args, **kwargs):
        content, finish = next(replies)
        return dict(status="ok", content=content, finish_reason=finish, error=None,
                    model_name="judge", tokens=10, cost_usd=0.0)

    monkeypatch.setattr(eval_runner, "_model_text", judge)
    row = run(eval_runner.run_case(_FakeRuntime(["all prices are 2026"]), _case(),
                                   EvalStore(tmp_path / "eval.db")))
    assert row["status"] == "ok" and not row["passed"] and row["score"] == 2
    assert not row["judge_error"]


@pytest.mark.parametrize("choices", [None, [], [{}], [{"message": {"content": []}}]])
def test_missing_completion_is_retryable(choices):
    assert eval_runner._completion_text({"choices": choices}) == ("", None)
