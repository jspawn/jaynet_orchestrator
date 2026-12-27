import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from runtime import eval_strategies
from runtime.eval_store import EvalStore
from web.models import EvalBenchmarkVariant


def evidence(level, batch="batch", **options):
    item = dict(family="coding", strength="coding", role="brain", level=level,
                phases={"implement": 2}, ok=True, edits=1, checked=True)
    ctx = SimpleNamespace(integrity=SimpleNamespace(strategies=[item, dict(item, role="worker"),
                                                               dict(item, role="worker")]),
                          variant=dict(label=level, _benchmark_id=batch, strategy_level=level, **options),
                          tools=None, disabled_tools=set())
    return eval_strategies.snapshot(ctx, {}, "judge", json.dumps({"model": "main", "brain": "preset"}))


def test_matched_controls_and_case_weighting(tmp_path):
    store = EvalStore(tmp_path / "eval.db")

    def record(level, passed, case="case", status="ok", fallback=None, **options):
        store.record_result(test_id=case, passed=passed, score=None, judge_model="judge",
                            judge_notes="", tokens=1, cost_usd=0, status=status,
                            elapsed_s=1, run_ids=[], transcript=[], brain=level, benchmark=True,
                            strategy_json=evidence(level, **options), fallback=fallback)
    record("off", False)
    record("off", True, batch="other")
    record("off", True, sampling={"temperature": 1})
    record("deep", True)
    record("deep", True)
    record("deep", False, case="other")
    record("deep", False, status="invalid")
    record("deep", False, fallback="mismatch")
    assert store.strategy_report()["rows"] == []
    assert store.strategy_report(brain=["deep"])["rows"][0]["gain"] is None
    rows = store.strategy_report(brain=["off", "deep"])["rows"]
    brain, worker = [r for r in rows if r["label"] == "deep"]
    assert brain["pass_rate"] == .5 and brain["gain"] == 1 and brain["matched"] == 1
    assert worker["runs"] == 3 and worker["calls"] == worker["checked"] == 6
    assert worker["gain"] is None and worker["phases"] == {"implement": 12}
    store.close()


def test_missing_and_malformed_rows_are_unknown():
    rows = [{"strategy_json": raw} for raw in (None, "bad", "[]", '{"runs":[null]}')]
    assert eval_strategies.report(rows) == {"unknown": 4, "rows": []}
    with pytest.raises(ValidationError):
        EvalBenchmarkVariant(label="bad", strategy_level="bogus")
