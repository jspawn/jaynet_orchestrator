"""Function guidance and simulated-call review without access to grading keys."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from runtime import tool_focus
from runtime.stub_tool import RecordingStubTool
from runtime.turn_guards import FunctionArgumentGuard, ToolCallView
from tests.test_loop_regressions import _final, _Registry, _runtime, _tc


def _stub(field, description, result=None):
    params = {"type": "object", "properties": {
        field: {"type": "string", "description": description}}, "required": [field]}
    return RecordingStubTool("lookup", "Retrieve data.", params, result)


def _api():
    return _stub("url", "Rail departures API. See https://rail.example.org/docs")


def test_scope_local_to_one_schema_and_switchable():
    schema = _api().to_openai_schema()
    original = json.dumps(schema)
    shown, = tool_focus.emphasize_fields([schema], {})
    assert "Rail departures API" in shown["function"]["description"]
    assert shown["function"]["parameters"] == schema["function"]["parameters"]
    assert json.dumps(schema) == original
    assert tool_focus.emphasize_fields([schema], {"loop_guard": {"function_guidance": False}}) == [schema]


@pytest.mark.parametrize("url,request_text", [
    ("https://rail.example.org/v1/trains", "Departures"),
    ("https://api.rail.example.org/v1/trains", "Departures"),
    ("https://other.example.org/query", "Read https://other.example.org/query"),
])
def test_explicit_or_documented_url(url, request_text):
    assert tool_focus.argument_hint(_api(), {"url": url}, request_text) is None


def test_generic_transport_and_canned_response():
    args = {"url": "https://trains.example.org"}
    for tool in (_stub("url", "An API URL, for example https://different.example.org"),
                 _stub("url", "API at https://other.example.org", result={}),
                 _stub("url", "Any URL"), object()):
        assert tool_focus.argument_hint(tool, args, "Departures") is None


def test_location_review_preserves_original_arguments():
    tool = _stub("location", "Use City, State or City, Country.")
    request = "Temperature in Portland, Maine in celsius?"
    for location in ("Portland, United States", "Portland, Maine, US", "Portland"):
        args = {"location": location, "unit": "celsius"}
        assert "region" in tool_focus.argument_hint(tool, args, request)
        assert args == {"location": location, "unit": "celsius"}
    assert not tool_focus.argument_hint(tool, {"location": "Portland, Maine"}, request)
    assert not tool_focus.argument_hint(tool, {"location": "Portland, ME"}, request)
    assert not tool_focus.argument_hint(tool, {"location": "Portland, Oregon"},
                                        "Compare Portland, Maine and Portland, Oregon")


@pytest.mark.asyncio
async def test_parallel_calls_are_one_attempt_and_other_tools_remain():
    tool = _api()
    registry = _Registry([], real={"lookup": tool})
    ctx = SimpleNamespace(lg_cfg={}, runtime=SimpleNamespace(registry=registry), user_message="Stock prices")
    guard = FunctionArgumentGuard(ctx)
    state = SimpleNamespace(budget=SimpleNamespace(iterations=1), wrap_up=False,
                            tools_schema=[tool.to_openai_schema()])
    args = {"url": "https://stocks.example.org"}
    call = ToolCallView("lookup", args, await tool.execute(args, None))
    assert "host differs" in await guard.check(state, call)
    assert "host differs" in await guard.check(state, call)
    assert not state.wrap_up
    state.tools_schema.append({"function": {"name": "other"}})
    state.budget.iterations += 1
    assert "Stop retrying" in await guard.check(state, call)
    assert not state.wrap_up


def test_loop_keeps_every_attempt_and_stops_single_function_retry():
    tool = _api()
    attempts = [{"url": f"https://stocks.example.org/{i}"} for i in range(2)]
    rt, _ = _runtime(_Registry([], real={"lookup": tool}),
                     [_tc("lookup", json.dumps(a)) for a in attempts] + [_final("Unavailable.")])
    seen, events = [], []
    model = rt._model_turn

    async def observe(messages, tools_schema, **kwargs):
        seen.append([s["function"]["name"] for s in tools_schema])
        return await model(messages, tools_schema, **kwargs)

    async def capture(event):
        events.append(event)

    rt._model_turn = observe
    asyncio.run(rt.run("Show stock prices", tools=["lookup"], on_event=capture))
    assert seen == [["lookup"], ["lookup"], []]
    results = [ev["data"] for ev in events if ev["type"] == "tool_result"]
    assert [r["args"] for r in results] == attempts
    assert all(r["status"] == "ok" for r in results)
    assert sum(ev["type"] == "guard_fired" and ev["data"]["name"] == "function_arguments"
               for ev in events) == 2


def test_boolean_guidance_preserves_schema_and_grading_types():
    tool = _api()
    props = tool.parameters["properties"]
    props["active"] = {"type": "boolean"}
    props["label"] = {"type": "string"}
    schema = tool.to_openai_schema()
    original = json.dumps(schema)
    shown, = tool_focus.emphasize_fields([schema], {})
    description = shown["function"]["description"]
    assert "unquoted JSON true or false for active." in description
    assert "Rail departures API" in description and "other services" in description
    assert json.dumps(schema) == original
    assert tool_focus.emphasize_fields([schema], {"loop_guard": {"function_guidance": False}}) == [schema]
    result = asyncio.run(tool.execute({"active": "True"}, None))
    assert result.result["result"]["active"] == "True"


def test_boolean_dispatch_refuses_truthy_string_and_keeps_raw_attempt():
    tool = _stub("active", "Enable the service")
    tool.parameters["properties"]["active"] = {"type": "boolean"}
    rt, _ = _runtime(_Registry([], real={"lookup": tool}), [
        _tc("lookup", '{"active":"false"}'), _tc("lookup", '{"active":false}'), _final("Done.")])
    events = []

    async def capture(event):
        events.append(event)

    asyncio.run(rt.run("Disable it", tools=["lookup"], on_event=capture))
    bad, good = [ev["data"] for ev in events if ev["type"] == "tool_result"]
    assert bad["args"] == {"active": "false"} and bad["status"] == "error"
    assert "unquoted JSON boolean" in bad["error"]
    assert good["args"]["active"] is False and good["status"] == "ok"


def test_nested_argument_diagnostics_are_precise_and_preserve_input():
    from runtime.argument_check import argument_issue
    spec = {"type": "object", "properties": {
        "rows": {"type": "array", "items": {"type": "object", "required": ["flag"],
                 "properties": {"flag": {"type": "boolean"}, "count": {"type": "integer"},
                                "unit": {"type": "string", "enum": ["cm", "mm"]}}}}}}
    for row, key in [({}, "flag"), ({"flag": "false"}, "flag"),
                     ({"flag": False, "count": True}, "count"),
                     ({"flag": True, "unit": "m"}, "unit")]:
        args = {"rows": [row]}
        before = json.dumps(args)
        assert "rows[0]." + key in argument_issue(spec, args)
        assert json.dumps(args) == before
    assert not argument_issue(spec, {"rows": [{"flag": False, "count": 0, "unit": "mm"}]})
    assert not argument_issue({"properties": {"model": {"enum": ["a"]}}}, {"model": "live"})
    assert not argument_issue({"type": "integer", "nullable": True}, None)


def test_address_guidance_keeps_the_schema_unchanged():
    schema = _stub("loc", "Pickup address").to_openai_schema()
    shown, = tool_focus.emphasize_fields([schema], {})
    assert "Copy loc exactly" in shown["function"]["description"]
    assert "Copy loc" not in schema["function"]["description"]
