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


def test_snapshot_resolves_served_id_to_preset_and_custom_trace_db(tmp_path):
    cfg = {
        "models": {
            "slots": {"brain": "qwen4-27b"},
            "presets": {
                "qwen4-27b": {"alias": "local-orchestrator", "served_id": "Qwen4-27B"},
                "backup-32b": {"alias": "local-specialist", "served_id": "Backup-32B"},
            },
        }
    }
    custom_trace = tmp_path / "custom-trace.db"
    trace = Trace(custom_trace)
    for rid, served in (("r-match", "Qwen4-27B"), ("r-prefixed", "openai/Qwen4-27B"),
                        ("r-fallback", "Backup-32B")):
        trace.log(rid, "model_turn", 1, {"served_model": served})
        trace.log(rid, "run_finish", 2, {})
    # Legacy single delegation with empty sub_run_id still resolves via subagent_finish
    trace.log("r-legacy", "model_turn", 1, {"served_model": "Qwen4-27B"})
    trace.log("r-child", "model_turn", 1, {"served_model": "Backup-32B"})
    trace.log("r-legacy", "subagent_finish", 1, {"sub_run_id": "r-child", "name": "backup [coding]"})
    trace.log("r-legacy", "tool_result", 1, {
        "tool": "specialist.delegate", "args": {"strength": "coding"},
        "status": "ok", "sub_run_id": "",
    })
    trace.log("r-legacy", "run_finish", 2, {})
    trace.close()

    def _snap(rid):
        ctx = SimpleNamespace(
            runtime=SimpleNamespace(trace=SimpleNamespace(db_path=custom_trace),
                                    config=cfg, model="local-orchestrator"),
            variant={"_benchmark_id": "b1", "harness": "full", "label": "full"},
            run_ids=[rid], tools=None, disabled_tools=set(),
        )
        return __import__("json").loads(eval_delegation.snapshot(ctx, {}, "off"))

    assert _snap("r-legacy")["calls"][0]["served_preset"] == "backup-32b"
    assert _snap("r-match")["brain"] == "qwen4-27b"
    assert _snap("r-prefixed")["brain"] == "qwen4-27b"
    assert _snap("r-fallback")["brain"] == "backup-32b"

    # Custom trace_db works for legacy rows and normalizes "" / None labels together
    store = EvalStore(tmp_path / "eval.db")
    store.record_result(test_id="c1", passed=True, score=None, judge_model="off",
                        judge_notes="", tokens=1, cost_usd=0, status="ok",
                        elapsed_s=2, run_ids=["r-legacy"], transcript=[], brain="", benchmark=False)
    store.record_result(test_id="c2", passed=False, score=None, judge_model="off",
                        judge_notes="", tokens=1, cost_usd=0, status="ok",
                        elapsed_s=2, run_ids=["r-legacy"], transcript=[], brain=None, benchmark=False)
    rep = store.delegation_report(trace_db=custom_trace)
    assert rep["unknown"] == 0 and rep["delegated"] == 2 and len(rep["routes"]) == 1
    assert rep["routes"][0]["specialist"] == "Backup-32B"
    assert rep["routes"][0]["label"] is None
    store.close()


def test_retry_timings_survive_retention_and_followup_excludes_same_turn(tmp_path):
    trace = Trace(tmp_path / "trace.db")
    store = EvalStore(tmp_path / "eval.db")
    for turn in (1, 2):
        rid = f"parent-{turn}"
        trace.log(rid, "model_turn", 1, {"served_model": "main"})
        trace.log(rid, "tool_result", 1, {
            "tool": "specialist.delegate", "status": "error",
            "routing": {"swaps": [
                {"preset": "first", "outcome": "probe_failed", "load_s": 9,
                 "restore_s": 4, "error": "private"},
                {"preset": "second", "outcome": "ready", "load_s": 5}],
                "children": [{"preset": "second", "ok": False, "elapsed_s": 17, "answer": "private"}]}})
        trace.log(rid, "tool_result", turn, {"tool": "code.check", "status": "ok"})
        trace.log(rid, "run_finish", 3, {})
        evidence = _snapshot(trace, rid, "full")
        assert "private" not in evidence
        _record(store, rid, True, evidence=evidence)
    trace.close()
    route, = store.delegation_report(brain=["full"])["routes"]
    assert route["completed"] == 0 and route["pass_rate"] == 1
    diag = route["diagnostics"]
    assert diag["followups"] == 1 and diag["failures"] == 2
    first, second = diag["swaps"]
    assert first["probe_failed"] == 2 and first["load_s"] == 9 and first["restore_s"] == 4
    assert second["restore_s"] is None and second["load_s"] == 5
    assert diag["children"] == [{"preset": "second", "runs": 2, "ok": 0, "elapsed_s": 17}]
    store.close()


def test_compare_and_delegation_report_agree_after_trace_pruning(tmp_path, monkeypatch):
    trace_path = tmp_path / "trace.db"
    monkeypatch.setattr(paths, "TRACE_DB", trace_path)
    trace = Trace(trace_path)
    store = EvalStore(tmp_path / "eval.db")
    _trace(trace, "r-del", "child-1")
    _trace(trace, "r-solo")
    _trace(trace, "r-leg-del", "child-2")
    ev_del = _snapshot(trace, "r-del", "full")
    ev_solo = _snapshot(trace, "r-solo", "brain")
    _record(store, "r-del", True, evidence=ev_del, label="full", name="c1")
    _record(store, "r-solo", True, evidence=ev_solo, label="full", name="c1")
    _record(store, "r-leg-del", True, evidence=None, label="legacy", name="c1")
    trace.close()

    # Before trace pruning: both persisted and legacy traces resolve.
    before = {c["test_id"]: c["per_brain"] for c in store.compare_brains(["full", "legacy"])}["c1"]
    rep_before = store.delegation_report(brain=["full"])
    assert before["full"]["delegation_rate"] == 0.5
    assert before["full"]["delegation_known"] == 2 and before["full"]["delegation_unknown"] == 0
    assert rep_before["delegated"] == 1 and rep_before["unknown"] == 0
    assert before["legacy"]["delegation_rate"] == 1.0
    assert before["legacy"]["delegation_known"] == 1 and before["legacy"]["delegation_unknown"] == 0

    # Prune trace.db completely: persisted delegation_json keeps full identical,
    # while legacy row without saved evidence becomes unknown (rate None), not 0.
    trace_path.unlink()
    after = {c["test_id"]: c["per_brain"] for c in store.compare_brains(["full", "legacy"])}["c1"]
    rep_after_full = store.delegation_report(brain=["full"])
    rep_after_leg = store.delegation_report(brain=["legacy"])
    assert after["full"]["delegation_rate"] == 0.5
    assert after["full"]["delegation_known"] == 2 and after["full"]["delegation_unknown"] == 0
    assert rep_after_full["delegated"] == 1 and rep_after_full["unknown"] == 0
    assert after["legacy"]["delegation_rate"] is None
    assert after["legacy"]["delegation_known"] == 0 and after["legacy"]["delegation_unknown"] == 1
    assert rep_after_leg["delegated"] == 0 and rep_after_leg["unknown"] == 1
    store.close()
