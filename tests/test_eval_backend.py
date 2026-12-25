"""Exercise cold starts, restart windows, and the distinction from bad answers."""
from unittest.mock import AsyncMock

import pytest

from runtime import eval_backend, eval_integrity, eval_runner, serving
from runtime.eval_store import EvalStore
from tests.test_eval_harness import _case, _FakeRuntime, _judge_ok
from tests.test_model_client import _OK_STREAM, _FakeRT, _ok, _Resp, _StreamResp

MODEL = "local-orchestrator"
FAILURE = "RuntimeError: LiteLLM 500 for model 'local-orchestrator': OpenAIException - Connection error."


def config():
    return {"models": {"slots": {"brain": "selected"}, "presets": {
        "other": {"alias": MODEL, "served_id": "old", "port": 8090},
        "selected": {"alias": MODEL, "served_id": "fitq", "exact_served_id": True, "port": 8090}}},
        "orchestrator": {"transport_retry_delays_s": [0]}}


@pytest.mark.asyncio
async def test_readiness_uses_real_identity_and_respects_variant(monkeypatch):
    query = AsyncMock(side_effect=[None, ["fitq-old"], ["fitq"]])
    monkeypatch.setattr(serving, "query_model_ids", query)
    monkeypatch.setattr(eval_backend, "POLL_S", 0)
    assert await eval_backend.ready(config(), MODEL)
    assert query.await_count == 3
    assert await eval_backend.ready(config(), "cloud-other")
    assert not await eval_backend.ready(config(), MODEL, lambda: True)
    assert query.await_count == 3


@pytest.mark.asyncio
async def test_brain_unavailable_skips_before_any_measurements(tmp_path, monkeypatch):
    monkeypatch.setattr(serving, "query_model_ids", AsyncMock(return_value=["old"]))
    monkeypatch.setattr(eval_backend, "READY_TIMEOUT_S", 0)
    rt = _FakeRuntime([])
    rt.config.update(config())
    rt.model = MODEL
    store = EvalStore(tmp_path / "eval.db")
    try:
        result = await eval_runner.run_suite(rt, [_case()], store)
        assert result["ran"] == 0 and result["skipped"] and not rt.calls
        assert (await eval_runner.run_case(rt, _case(), store))["skipped"]
        assert not store.results("demo")
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_transparent_recovery_waits_for_restarted_brain(monkeypatch, stream):
    query = AsyncMock(side_effect=[None, ["fitq"]])
    monkeypatch.setattr(serving, "query_model_ids", query)
    monkeypatch.setattr(eval_backend, "POLL_S", 0)
    rt = _FakeRT([_Resp(500, "Connection error."), _ok()])
    rt.config = config()
    rt._stream_responses = [_StreamResp(500, "Connection error."), _StreamResp(200, lines=_OK_STREAM)]
    state = eval_integrity.Integrity("retry")
    token = eval_integrity.ACTIVE.set(state)
    try:
        if stream:
            out = await rt._model_turn_streaming([], [], None)
        else:
            out = await rt._model_turn([], [])
        assert out["message"]["content"] == "done"
        assert not state.backend_interrupted and query.await_count == 2
    finally:
        eval_integrity.ACTIVE.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", [True, False])
async def test_interruption_recorded_without_judge_then_once_at_suite_end(tmp_path, monkeypatch, repeat):
    class Interrupted(_FakeRuntime):
        async def run(self, message, **kwargs):
            result = await super().run(message, **kwargs)
            if repeat or len(self.calls) == 1:
                result.update(status="error", error=FAILURE, answer="incomplete", budget={"cost_usd": 0.1})
            return result

    judge = AsyncMock(side_effect=_judge_ok)
    monkeypatch.setattr(eval_runner, "_model_text", judge)
    store = EvalStore(tmp_path / "eval.db")
    rt = Interrupted(["first", "second"])
    try:
        summary = await eval_runner.run_suite(rt, [_case()], store)
        assert len(rt.calls) == 2 and summary["failed"] == 0
        assert summary["invalid"] == int(repeat) and summary["passed"] == int(not repeat)
        assert judge.await_count == int(not repeat)
        rows = store.results("demo")
        assert len(rows) == 2 and rows[-1]["status"] == "invalid" and rows[-1]["score"] is None
        assert rows[-1]["cost_usd"] == 0.1 and not rows[-1]["fallback"]
    finally:
        store.close()


def test_child_failure_counted_but_tool_errors_and_model_text_are_not():
    state = eval_integrity.Integrity("retry")
    state.observe(0, "tool_result", 1, {"status": "error", "error": FAILURE})
    state.observe(0, "run_finish", 2, {"status": "ok", "answer": FAILURE})
    assert not eval_backend.interrupted("RuntimeError: LiteLLM 500 for model 'x': tool call JSON failed")
    assert not state.backend_interrupted
    state.observe(1, "run_finish", 2, {"status": "error", "error": FAILURE})
    assert state.backend_interrupted


@pytest.mark.asyncio
async def test_interrupted_and_unavailable_stops_suite_preserving_cost(tmp_path, monkeypatch):
    class Down(_FakeRuntime):
        async def run(self, message, **kwargs):
            result = await super().run(message, **kwargs)
            result.update(status="error", error=FAILURE, budget={"cost_usd": 0.08})
            return result

    monkeypatch.setattr(serving, "query_model_ids", AsyncMock(side_effect=[["fitq"], None]))
    monkeypatch.setattr(eval_backend, "READY_TIMEOUT_S", 0)
    rt = Down([])
    rt.model = MODEL
    rt.config.update(config())
    store = EvalStore(tmp_path / "eval.db")
    try:
        out = await eval_runner.run_suite(rt, [_case(id="a"), _case(id="b")], store)
        assert len(rt.calls) == 1 and out["cancelled"] and out["invalid"] == 1
        assert out["cost_usd"] == 0.08 and out["skipped"][0]["test_id"] == "b"
        assert store.results("a")[0]["status"] == "invalid"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_sse_generation_abort_preserves_no_replay_after_output():
    rt = _FakeRT([])
    rt.config = config()
    rt._stream_responses = [_StreamResp(200, lines=[
        'data: {"choices":[{"delta":{"content":"partial"}}]}',
        'data: {"error":{"message":"Upstream generation aborted (finish_reason=abort)"}}',
    ])]
    with pytest.raises(eval_backend.GenerationAborted):
        await rt._model_turn_streaming([], [], None)
    assert len(rt.stream_posts) == 1


@pytest.mark.asyncio
async def test_abort_before_output_retries_instead_of_treating_as_empty_answer():
    rt = _FakeRT([_Resp(200, payload={"choices": [{"finish_reason": "abort"}]}), _ok()])
    rt.config = config()
    out = await rt._model_turn([], [])
    assert out["message"]["content"] == "done" and len(rt.posts) == 2
