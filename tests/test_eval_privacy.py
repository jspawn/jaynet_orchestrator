"""Offline public-research trust checks and real parent/worker tool dispatch."""
import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from plugins.benchlab import importer
from runtime import eval_integrity, eval_privacy, eval_runner
from runtime.eval_cases import parse_case
from runtime.eval_store import EvalStore
from runtime.tool_base import ToolContext, ToolResult
from tests.test_eval_harness import _judge_ok
from tests.test_loop_regressions import _final, _Registry, _runtime, _tc


@pytest.fixture
def official(monkeypatch):
    data = importer.browsecomp_row_to_case({"problem": "Research the public question.", "answer": "test"}, 1)
    case = parse_case(data["id"], yaml.safe_dump(data), "custom")
    monkeypatch.setattr(importer, "browsecomp_cases", lambda limit: ([data], []))
    eval_privacy._official_cases.cache_clear()
    yield case
    eval_privacy._official_cases.cache_clear()


def test_official_only(official, monkeypatch):
    case, = eval_privacy.approve([official])
    assert not official.public_digest and case.public_digest
    assert "public_digest" not in case.to_dict()
    for edited in (replace(case, id="custom"), replace(case, turns=["different"]),
                   replace(case, fixtures={"private": True}), replace(case, judge=False)):
        with pytest.raises(ValueError):
            eval_privacy.approve([case, edited])
    with pytest.raises(ValueError):
        eval_privacy.validate(replace(case, turns=["changed"]), None, None)
    eval_privacy._official_cases.cache_clear()
    monkeypatch.setattr(importer, "BROWSECOMP_CSV_URL", "https://example.org")
    with pytest.raises(ValueError):
        eval_privacy.approve([official])


def test_scope_and_explicit_taint(tmp_path):
    p = eval_privacy.Privacy(public=True, allowed=frozenset(eval_privacy.implementations()))
    root = p.bind(tmp_path, {"config_patch": {}, "tools_patch": {}})
    ctx = ToolContext(request_id="test", owner="_eval", config={}, budget=None, work_root=root)
    impl = eval_privacy.implementations()
    assert not p.guard("fs.write", impl["fs.write"](), {}, ctx)
    assert not p.guard("web.request", impl["web.request"](), {"url": "https://example.org"}, ctx)
    for name, args in [
        ("web.request", {"method": "POST"}), ("web.request", {"headers": {"X": "Y"}}),
        ("web.fetch", {"js": True}), ("web.fetch", {"url": "https://user@example.org"}),
        ("agent.spawn", {"verify": "ignored"}), ("specialist.delegate", {"isolated": True}),
        ("code.run", {}), ("browser.browse", {}), ("llm.call", {}), ("memory.search", {}),
    ]:
        assert p.guard(name, impl.get(name, object)(), {"url": "https://example.org", **args}, ctx)
    assert p.guard("fs.write", object(), {}, ctx)
    result = ToolResult(status="ok", result={})
    assert p.scratch_result("fs.write", result, ctx)
    assert not p.scratch_result("fs.write", replace(result, private=True), ctx)
    for key, value in (("extra_roots", [tmp_path]), ("tmp_root", str(tmp_path)), ("owner", "other")):
        assert p.guard("fs.read", impl["fs.read"](), {}, replace(ctx, **{key: value}))
    ctx.config["privacy"] = {"private_tool_namespaces": ["fs"]}
    assert not p.scratch_result("fs.write", result, ctx)
    ctx.private_taint = True
    assert not p.scratch_result("agent.spawn", result, ctx)
    assert p.guard("web.search", impl["web.search"](), {}, ctx)
    ctx.private_taint = False
    p.observe(1, {"private": True, "tool": "fs.write"})
    assert p.guard("web.search", impl["web.search"](), {}, ctx)
    assert not p.scratch_result("agent.fanout", result, ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize(("public", "worker"), [
    (True, "agent.spawn"), (False, "agent.spawn"), (True, "specialist.delegate"),
])
async def test_worker_notes_then_search(official, tmp_path, monkeypatch, public, worker):
    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    impl = eval_privacy.implementations()
    real = {k: impl[k]() for k in (worker, "fs.write", "web.search")}
    if worker == "specialist.delegate":
        async def route(run):
            run.model = "local-specialist"
        monkeypatch.setattr(real[worker], "_route_model", route)
    calls = []

    async def search(args, ctx):
        calls.append((args["query"], Path(ctx.work_root)))
        return ToolResult(status="ok", result=[{"title": "test"}])

    monkeypatch.setattr(real["web.search"], "execute", search)
    rt, seen = _runtime(_Registry([], real=real), [
        _tc(worker, '{"task":"research","tools":["fs.write","web.search"]}'),
        _tc("fs.write", '{"path":"notes.txt","content":"public"}'),
        _tc("web.search", '{"query":"child"}'),
        _final("child done"),
        _tc("web.search", '{"query":"parent"}'),
        _final("FINAL ANSWER: test"),
    ])
    async def stream(messages, tools, emit, **kwargs):
        return await rt._model_turn(messages, tools, **kwargs)

    rt._model_turn_streaming = stream
    store = EvalStore(tmp_path / "eval.db")
    case = eval_privacy.approve([official])[0] if public else official
    row = await eval_runner.run_case(rt, case, store)
    assert eval_integrity.ACTIVE.get() is None
    info = json.loads(row["privacy_json"])
    assert len(seen) >= 6, str(row["transcript"])[:1000]
    if public:
        assert [q for q, _ in calls] == ["child", "parent"], str(row["transcript"])[:1000]
        assert not calls[0][1].exists()
        assert info["blocked_calls"] == 0 and info["first_private_tool"] is None
        assert row["brain"].endswith("-public")
    else:
        assert not calls
        assert info["first_private_tool"] == "fs.write" and info["from_child"]
        assert info["blocked_calls"] == 2
    store.close()
