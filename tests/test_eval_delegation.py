"""Direct delegation evidence and same-benchmark comparisons."""
from types import SimpleNamespace

from runtime import eval_delegation, paths
from runtime.eval_store import EvalStore
from runtime.trace import Trace


def _record(store, rid, passed, *, evidence=None, label="full", name="search",
            elapsed=1, status="ok", fallback=None):
    store.record_result(test_id=name, passed=passed, score=None, judge_model="off",
                        judge_notes="", tokens=1, cost_usd=0, status=status,
                        elapsed_s=elapsed, run_ids=[rid], transcript=[], brain=label,
                        benchmark=True, delegation_json=evidence, fallback=fallback)


def _trace(trace, rid, child=None, direct=True):
    trace.log(rid, "model_turn", 1, {"served_model": "main"})
    if child:
        trace.log(child, "model_turn", 1, {"served_model": "actual"})
        trace.log(rid, "subagent_finish", 1, {"sub_run_id": child, "name": "other [research]"})
        trace.log(rid, "tool_result", 1, {"tool": "specialist.delegate",
                                         "args": {"strength": "research", "task": "private"},
                                         "status": "ok", **({"sub_run_id": child} if direct else {})})
    trace.log(rid, "run_finish", 2, {})


def _snapshot(trace, rid, harness, **extra):
    ctx = SimpleNamespace(runtime=SimpleNamespace(trace=trace, config={}, model="main"),
                          variant={"_benchmark_id": "batch", "harness": harness,
                                   "label": harness, **extra}, run_ids=[rid],
                          tools=None, disabled_tools={"specialist.delegate"} if harness == "brain" else set())
    return eval_delegation.snapshot(ctx, {}, "off")


def test_retained_evidence_matches_only_controlled_runs(tmp_path):
    store = EvalStore(tmp_path / "eval.db")
    trace = Trace(tmp_path / "other.db")
    _trace(trace, "route", "child")
    _trace(trace, "solo")
    full = _snapshot(trace, "route", "full")
    solo = _snapshot(trace, "solo", "brain")
    assert "private" not in full
    _record(store, "route", True, evidence=full, elapsed=6)
    _record(store, "route", False, evidence=full)
    _record(store, "solo", True, evidence=solo, label="solo", elapsed=8)
    for changes in ({"sampling": {"temperature": 1}}, {"_benchmark_id": "other"}):
        _record(store, "solo", False, evidence=_snapshot(trace, "solo", "brain", **changes), label="solo")
    _record(store, "route", True, evidence=full, name="unmatched")
    _record(store, "route", True, evidence=full, status="invalid")
    _record(store, "route", True, evidence=full, fallback="mismatch")
    trace.close()
    assert store.delegation_report()["runs"] == 0
    assert store.delegation_report(brain=["full"])["routes"][0]["gain"] is None
    report = store.delegation_report(brain=["full", "solo"])
    assert report["runs"] == 6 and report["unknown"] == 0
    route, = report["routes"]
    assert (route["specialist"], route["strength"]) == ("actual", "research")
    assert route["pass_rate"] == .75 and route["completed"] == 3
    assert route["matched"] == route["timed"] == 1
    assert route["gain"] == -.5 and route["time_change"] == -.25
    assert {c["id"]: c["gain"] for c in route["cases"]} == {"search": -.5, "unmatched": None}
    store.close()


def test_legacy_traces_and_mixed_attempts(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "TRACE_DB", tmp_path / "trace.db")
    trace = Trace(paths.TRACE_DB)
    store = EvalStore(tmp_path / "eval.db")
    _trace(trace, "old", "worker", direct=False)
    _record(store, "old", False)
    _record(store, "missing", False)
    _trace(trace, "ordinary")
    _record(store, "ordinary", True)
    _trace(trace, "mix", "child")
    trace.log("mix", "tool_result", 1, {"tool": "code.delegate", "status": "error",
                                       "args": {"strength": "coding"}, "sub_run_id": ""})
    _record(store, "mix", True)
    trace.close()
    report = store.delegation_report(brain=["full"])
    assert (report["unknown"], report["controls"], report["delegated"]) == (1, 0, 2)
    old, mixed = report["routes"]
    assert old["specialist"] == "actual" and old["gain"] is None
    assert old["completed"] == 1 and old["pass_rate"] == 0
    assert mixed["specialist"] == "Multiple routes" and len(mixed["breakdown"]) == 2
    assert mixed["calls"] == 2 and mixed["completed"] == 1 and mixed["runs"] == 1
    store.close()
