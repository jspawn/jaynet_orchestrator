"""Offline regression controls for turn limits, evidence and evaluation isolation."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from runtime import eval_delegation, eval_runner, run_tree, tool_focus
from runtime.context_compaction import compact_messages
from runtime.run_tree import RunTree, SearchControl
from runtime.tool_base import ToolResult
from runtime.trace import Trace


@pytest.mark.parametrize("cmd", ["node", "python3"])
def test_compose_passive_only(tmp_path, monkeypatch, cmd):
    case = SimpleNamespace(tags=["tb-4.1"])
    path = tmp_path / "compose.yaml"
    path.write_text("services: {main: {image: app}}")
    monkeypatch.setattr(eval_runner, "_podman", lambda *a: (0, json.dumps([cmd]).encode()))
    args = case, path, "main", "app"
    assert eval_runner._compose_client_options(*args) == {"command": ["sleep", "infinity"]}
    path.write_text("services: {main: {command: [python3, server.py]}}")
    assert eval_runner._compose_client_options(*args) == {}
    monkeypatch.setattr(eval_runner, "_podman", lambda *a: (0, b"exited 0"))
    assert "exit 0" in eval_runner._wait_compose_client("demo")


@pytest.mark.asyncio
async def test_hidden_grading(tmp_path, monkeypatch):
    monkeypatch.setattr(eval_runner, "_run_checker", lambda *a, **kw: ["hidden test detail"])
    case = SimpleNamespace(tags=["tb-4.1"], expect={"checker": "x"})
    ok, note = await eval_runner._make_verify_hook(case, tmp_path, {})("done")
    assert not ok and "hidden" not in note


@pytest.mark.asyncio
async def test_search_guard_is_local_and_recovers(monkeypatch):
    now = [1.]
    monkeypatch.setattr(run_tree, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(run_tree, "_searches", run_tree.deque(maxlen=50))
    tree = RunTree({"loop_guard": {"research_failures": 2}})
    fail = ToolResult("error", None, error="no search backend returned results")
    success = ToolResult("ok", [{"title": "hit"}])
    tool = SimpleNamespace(execute=AsyncMock(side_effect=[fail, success, fail, fail, success]))
    for i in range(4):
        await tree.execute("web.search", tool, {"query": str(i)}, None)
    assert "paused" in (await tree.execute("web.search", tool, {"query": "more"}, None)).error
    assert run_tree.search_health() == {"calls": 4, "with_results": 1}
    now[0] += 61
    assert await tree.execute("web.search", tool, {}, None) is success


@pytest.mark.asyncio
async def test_public_read_failures_and_concurrency():
    tree = RunTree({"loop_guard": {"research_failures": 1}})
    args = {"url": "https://example.org/find?q=a"}
    ready = asyncio.Event()
    finish = asyncio.Event()

    async def read(args, ctx):
        ready.set()
        await finish.wait()
        return ToolResult("ok", {"status_code": 429})

    tool = SimpleNamespace(execute=read)

    async def call(**kw):
        return await tree.execute("web.request", tool, {**args, **kw}, None)

    task = asyncio.create_task(call())
    await ready.wait()
    assert (await call()).status == "error"
    finish.set()
    await task
    assert (await call(url="https://example.org/find?q=b")).status == "error"
    assert (await call(url="https://example.org/other")).status == "ok"
    assert (await call(method="POST")).status == "ok"
    assert (await call(save_path="out")).status == "ok"


@pytest.mark.asyncio
async def test_control_preserves_nonresearch_and_rechecks():
    control = SearchControl({"tools": {"web": {"search_endpoint": "mock"}}}, 2)
    control.probe = AsyncMock(side_effect=[False, True])
    research = SimpleNamespace(tags=["research"], public_digest=None)
    assert await control.skip(research)
    assert not await control.skip(SimpleNamespace(tags=[], public_digest=None))
    assert await control.skip(research)
    assert not await control.skip(research)


def test_evidence_survives_compaction_and_respects_pins():
    def message(name, data):
        return {"role": "tool", "name": name, "content": ToolResult("ok", data).to_model_message()}

    messages = [{"role": "user", "content": "find nebula evidence"},
                message("web.request", {"url": "https://example.org", "status_code": 200,
                                        "body": "x" * 1200 + " nebula found " + "y" * 1200}),
                message("agent.spawn", {"answer": "z" * 2600 + " unresolved date"}),
                message("web.fetch", {"content": "v" * 2600})]
    cfg = {"enabled": True, "keep_last": 0}
    stats = compact_messages(messages, cfg, {3})
    assert stats["compacted"] == 2
    assert all(k in messages[1]["content"] for k in ("nebula", "example.org", "200"))
    assert "unresolved date" in messages[2]["content"]
    assert compact_messages(messages, cfg, {3})["compacted"] == 0
    assert messages[1]["role"] == "tool"
    compact_messages(messages, {**cfg, "evidence_keep": 1}, {3})
    assert "excerpt" not in json.loads(messages[1]["content"])


def test_routing_retains_trigger_and_served_identity(tmp_path):
    trace = Trace(tmp_path / "trace.db")
    trace.log("parent", "tool_result", 1, {"tool": "specialist.delegate", "status": "ok",
              "routing": {"requested_strength": None, "resolved_strength": "coding",
                          "trigger": "auto", "depth": 1, "model": "alias"}, "sub_run_id": "child"})
    trace.log("child", "model_turn", 1, {"served_model": "actual"})
    data = eval_delegation.read_traces(["parent"], trace.db_path)
    trace.close()
    call, = data["parent"]["calls"]
    assert (call["trigger"], call["strength"], call["specialist"]) == ("auto", "coding", "actual")
    assert call["requested_strength"] is None and call["depth"] == 1


def test_interactive_clarification_and_public_schema():
    schemas = [{"function": {"name": "ask.user"}}, {"function": {"name": "web.fetch",
                "parameters": {"properties": {"js": {}, "url": {}}}}}]
    vague = "Delete the report. You may ask me one clarifying question first."
    assert tool_focus.clarification(schemas, vague, object(), [], {}) == schemas[:1]
    assert not tool_focus.clarification(schemas, "Delete March.pdf", object(), [], {})
    assert not tool_focus.clarification(schemas, vague, None, [], {})
    reduced = tool_focus.public_schemas(schemas)
    assert "js" not in reduced[1]["function"]["parameters"]["properties"]
    assert "js" in schemas[1]["function"]["parameters"]["properties"]


@pytest.mark.asyncio
async def test_failed_read_memory_respects_offsets_and_disabled_guard():
    fail = ToolResult("ok", {"status_code": 404})
    tool = SimpleNamespace(execute=AsyncMock(return_value=fail))
    args = {"url": "https://example.org/page"}
    tree = RunTree({})
    assert await tree.execute("web.request", tool, args, None) is fail
    assert (await tree.execute("web.request", tool, args, None)).status == "error"
    assert await tree.execute("web.request", tool, {**args, "offset": 20}, None) is fail
    tree = RunTree({"loop_guard": {"research_cooldown_s": 0}})
    for _ in range(4):
        assert await tree.execute("web.request", tool, args, None) is fail


@pytest.mark.asyncio
async def test_explicit_endpoint_and_location_are_preserved():
    stub = tool_focus.RecordingStubTool("get", "Fetch a URL", {})
    registry = SimpleNamespace(get=lambda _: stub)
    schemas = [stub.to_openai_schema()]
    note = tool_focus.guidance(schemas, registry, {})
    assert "units" in note and "documented endpoint" in note
    assert not tool_focus.guidance(schemas, registry, {"function_guidance": False})
    args = {"url": "https://example.org/weather", "location": "Austin, TX", "unit": "F"}
    assert (await stub.execute(args, None)).result["result"] == args


@pytest.mark.asyncio
async def test_search_control_requires_known_host(monkeypatch):
    from tools.web.search_fetch import WebSearch
    control = SearchControl({"tools": {"web": {"search_endpoint": "mock"}}}, 3)
    mock = AsyncMock(side_effect=[[{"url": "https://docs.python.org.example/"}],
                                  [{"url": "https://docs.python.org/3/"}]])
    monkeypatch.setattr(WebSearch, "_search_searxng", mock)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert await control.probe()
    assert mock.await_count == 2
