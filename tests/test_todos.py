"""Harness todo list: the TodoList state manager, the todos tool, loop wiring
(todos SSE event + persisted post-compaction recovery by default, with legacy
per-turn placements), child snapshots, and the architect's UNITS parser."""
import asyncio
import copy

from runtime.loop import AgentRuntime, _child_progress_fwd
from runtime.selector import ToolSelector
from runtime.todos import MAX_ITEMS, TodoList
from runtime.tool_base import ToolContext, ToolResult
from tools.agent.architect import _parse_units
from tools.agent.todos import TodosTool

# Loop-driving scaffolding copied from test_loop_regressions (convention:
# helpers are copied, not shared across test files).
CFG = {
    "orchestrator": {"model": "local-orchestrator", "litellm_base": "http://x:4000"},
    "budgets": {"max_iterations": 8, "max_wall_clock_s": 60.0,
                "max_cost_usd": 1.0, "max_total_tokens": 100000},
    "privacy": {"remote_llm_tools": []},
}


class _StubTool:
    private = False

    def __init__(self, name):
        self.name = name

    def needs_confirmation(self, args, ctx):
        return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}


class _BigTool:
    private = False
    name = "x.big"

    def needs_confirmation(self, args, ctx):
        return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}

    async def execute(self, args, ctx):
        return ToolResult(status="ok", result={"blob": "z" * 5000})


class _Registry:
    def __init__(self, names, real=None):
        self._tools = {n: _StubTool(n) for n in names}
        self._tools.update(real or {})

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
    """A drivable AgentRuntime: real loop, fake model. `script` is the list of
    assistant messages the fake _model_turn returns in order. Returns
    (runtime, seen) — seen collects the message lists each model turn got."""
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
        seen.append(copy.deepcopy(messages))
        return {"message": turns.pop(0), "usage": {}}
    rt._model_turn = fake_turn
    return rt, seen


# ---- TodoList state manager ----

def test_set_assigns_ids_and_pending():
    tl = TodoList()
    res = tl.apply({"action": "set",
                    "items": [{"title": "a", "desc": "x"}, {"title": "b"}]})
    assert res["status"] == "ok"
    assert [(i["id"], i["title"], i["status"]) for i in res["items"]] == \
        [(1, "a", "pending"), (2, "b", "pending")]
    assert res["items"][0]["desc"] == "x"


def test_set_accepts_plain_strings_and_rejects_empty():
    tl = TodoList()
    assert tl.apply({"action": "set", "items": ["do a", "do b"]})["status"] == "ok"
    assert tl.apply({"action": "set", "items": []})["status"] == "error"
    assert tl.apply({"action": "set"})["status"] == "error"


def test_working_is_exclusive():
    tl = TodoList()
    tl.apply({"action": "set", "items": [{"title": "a"}, {"title": "b"}]})
    tl.apply({"action": "update", "id": 1, "status": "working"})
    res = tl.apply({"action": "update", "id": 2, "status": "working"})
    by_id = {i["id"]: i["status"] for i in res["items"]}
    assert by_id == {1: "pending", 2: "working"}


def test_update_appends_notes_and_edits_desc():
    tl = TodoList()
    tl.apply({"action": "set", "items": [{"title": "a"}]})
    tl.apply({"action": "update", "id": 1, "note": "started"})
    res = tl.apply({"action": "update", "id": 1, "status": "skipped",
                    "note": "not needed", "desc": "why"})
    it = res["items"][0]
    assert it["status"] == "skipped" and it["info"] == ["started", "not needed"]
    assert it["desc"] == "why"


def test_update_rejects_noop_and_bad_references():
    tl = TodoList()
    tl.apply({"action": "set", "items": [{"title": "a"}]})
    assert tl.apply({"action": "update", "id": 1})["status"] == "error"
    assert tl.apply({"action": "update", "id": 99, "status": "done"})["status"] == "error"
    assert tl.apply({"action": "update", "id": 1, "status": "nope"})["status"] == "error"
    assert tl.apply({"action": "bogus"})["status"] == "error"


def test_update_on_empty_list_hints_add_first():
    """Brains loop on update against an empty list (the old error ended in a
    blank 'current:') until the stall guard fires — the error must say how to
    recover (live: datetime-awareness + delegate-strength-routing burned their
    iteration caps on exactly this)."""
    tl = TodoList()
    err = tl.apply({"action": "update", "id": 1, "status": "done"})
    assert err["status"] == "error"
    assert "no todos yet" in err["error"] and "add" in err["error"]


def test_update_accepts_set_shape_and_title_reference():
    """Small models send updates in set-shape ({items: [{title, …}]}) and
    address items by title, not id — unwrap and match instead of erroring
    (live: j-space-floor burned 10 turns on this shape confusion)."""
    tl = TodoList()
    tl.apply({"action": "set", "items": [{"title": "Read app.py"},
                                         {"title": "Fix it"}]})
    res = tl.apply({"action": "update",
                    "items": [{"title": "Read app.py", "desc": "done reading"}]})
    assert res["status"] == "ok"
    assert res["items"][0]["desc"] == "done reading"
    # title reference works with plain fields too, case-insensitively
    res = tl.apply({"action": "update", "title": "read APP.py",
                    "status": "done", "note": "n"})
    assert res["status"] == "ok" and res["items"][0]["status"] == "done"
    # ambiguous titles fall through to the error, which lists the mapping
    tl.apply({"action": "add", "title": "Read app.py"})
    err = tl.apply({"action": "update", "title": "read app.py",
                    "status": "failed"})
    assert err["status"] == "error" and "1=Read app.py" in err["error"]


def test_update_accepts_full_list_resend_and_status_aliases():
    """The broader shape confusion: models re-send the WHOLE list under
    "update" (batch merge by title/id) and emit statuses like in_progress
    (live: code-bugfix spun 22 todos calls on exactly these two)."""
    tl = TodoList()
    tl.apply({"action": "set", "items": [{"title": "repro"}, {"title": "fix"},
                                         {"title": "verify"}]})
    res = tl.apply({"action": "update", "items": [
        {"title": "repro", "status": "done"},
        {"title": "fix", "status": "in_progress"},     # alias → working
        {"title": "verify", "desc": "run the suite"}]})
    assert res["status"] == "ok"
    assert [i["status"] for i in res["items"]] == ["done", "working", "pending"]
    assert res["items"][2]["desc"] == "run the suite"
    # one bad entry fails the batch atomically and names it
    err = tl.apply({"action": "update", "items": [
        {"title": "fix", "status": "done"},
        {"title": "nope", "status": "done"}]})
    assert err["status"] == "error" and "nope" in err["error"]
    assert tl.items[1]["status"] == "working"  # atomic rollback preserves prior state


def test_add_accepts_items_list():
    tl = TodoList()
    res = tl.apply({"action": "add",
                    "items": [{"title": "a"}, {"title": "b"}]})
    assert res["status"] == "ok" and len(res["items"]) == 2


def test_add_remove_clear_and_caps():
    tl = TodoList()
    tl.apply({"action": "set",
              "items": [{"title": f"t{i}"} for i in range(MAX_ITEMS + 5)]})
    assert len(tl.items) == MAX_ITEMS
    assert tl.apply({"action": "add", "title": "one more"})["status"] == "error"
    res = tl.apply({"action": "remove", "id": 3})
    assert res["status"] == "ok"
    assert [i["id"] for i in res["items"]] == list(range(1, MAX_ITEMS))  # re-numbered
    assert tl.apply({"action": "add", "title": "one more"})["status"] == "ok"
    res = tl.apply({"action": "clear"})
    assert res["status"] == "ok" and res["items"] == []
    assert tl.render() == ""


def test_render_compact_with_progress():
    tl = TodoList()
    tl.apply({"action": "set", "items": [{"title": "a"}, {"title": "b", "desc": "d"}]})
    tl.apply({"action": "update", "id": 1, "status": "done"})
    tl.apply({"action": "update", "id": 2, "status": "working"})
    out = tl.render()
    assert "1/2 done" in out and "1 [done] a" in out
    assert "2 [working] b — d" in out     # the working item's desc rides along


# ---- todos tool ----

def test_tool_errors_without_seam():
    ctx = ToolContext(request_id="r", config={}, budget=None)
    res = asyncio.run(TodosTool().execute({"action": "clear"}, ctx))
    assert res.status == "error"


def test_tool_forwards_and_propagates_errors():
    ctx = ToolContext(request_id="r", config={}, budget=None)
    tl = TodoList()

    async def seam(payload):
        return tl.apply(payload)
    ctx.todos_update = seam
    res = asyncio.run(TodosTool().execute(
        {"action": "set", "items": [{"title": "a"}]}, ctx))
    assert res.status == "ok" and res.result["items"][0]["title"] == "a"
    res = asyncio.run(TodosTool().execute({"action": "nope"}, ctx))
    assert res.status == "error" and "unknown action" in (res.error or "")


# ---- loop wiring ----

def _todos_rt(script):
    rt, seen = _runtime(_Registry(["todos"], real={"todos": TodosTool()}), script)
    return rt, seen


def test_loop_emits_todos_snapshot_events():
    rt, _ = _todos_rt([
        _tc("todos", '{"action":"set","items":[{"title":"a"},{"title":"b"}]}'),
        _tc("todos", '{"action":"update","id":1,"status":"working"}'),
        _final("done")])
    events = []
    rt.trace = _Trace()

    async def on_event(ev):
        events.append(ev)
    out = asyncio.run(rt.run("do a thing", tools=["todos"], on_event=on_event))
    assert out["status"] == "ok"
    snaps = [e["data"]["items"] for e in events if e["type"] == "todos"]
    assert len(snaps) == 2
    assert [i["title"] for i in snaps[0]] == ["a", "b"]
    assert snaps[1][0]["status"] == "working"


def test_loop_defaults_to_no_ephemeral_todo_reinjection():
    rt, seen = _todos_rt([
        _tc("todos", '{"action":"set","items":[{"title":"write tests"}]}'),
        _final("done")])
    asyncio.run(rt.run("do a thing", tools=["todos"]))
    assert len(seen) == 2
    assert all("TODO LIST" not in (m.get("content") or "") for m in seen[1])


def test_loop_persists_turn_zero_seeded_requirements():
    rt, seen = _todos_rt([_final("verified"), _final("verified")])
    asyncio.run(rt.run("be exact: what is 2 + 2?", tools=["todos"]))
    assert any("Exactness demanded" in (m.get("content") or "")
               for m in seen[0])
    assert seen[0][-2]["role"] == "system"
    assert "REQUIREMENTS" in seen[0][-2]["content"]
    assert seen[0][-1] == {"role": "system", "content": "budget: iteration 1/8"}


def test_loop_reinjects_todos_as_trailing_system_when_anchor_off():
    # Legacy opt-in: re-inject the live todo list every model turn.
    rt, seen = _todos_rt([
        _tc("todos", '{"action":"set","items":[{"title":"write tests"}]}'),
        _final("done")])
    rt.config["agent"] = {"anchor": {"mode": "off", "todos_reinject": "trailing"}}
    asyncio.run(rt.run("do a thing", tools=["todos"]))
    assert len(seen) == 2
    tail = seen[1][-1]
    assert tail["role"] == "system" and "TODO LIST" in tail["content"]
    assert "1 [pending] write tests" in tail["content"]
    # The legacy anchor is per-call only — never persisted into the transcript.
    assert seen[0] is not seen[1]


def test_loop_persists_todos_only_after_compaction():
    rt, seen = _todos_rt([
        _tc("todos", '{"action":"set","items":[{"title":"write tests"}]}'),
        _tc("x.big", "{}"), _final("done")])
    rt.registry = _Registry(["todos", "x.big"],
                            real={"todos": TodosTool(), "x.big": _BigTool()})
    rt.selector = ToolSelector(rt.registry, rt.config)
    rt.config["compaction"] = {"enabled": True, "max_result_chars": 100,
                               "keep_last": 0, "every": 1}
    asyncio.run(rt.run("do a thing", tools=["todos", "x.big"]))
    assert len(seen) == 3
    assert all("TODO LIST" not in (m.get("content") or "") for m in seen[0])
    for turn, call in enumerate(seen[1:], start=2):
        assert "TODO LIST" in call[-2]["content"]
        assert "1 [pending] write tests" in call[-2]["content"]
        assert call[-1]["content"] == f"budget: iteration {turn}/8"


def test_build_anchor_includes_todos_section():
    m = AgentRuntime._build_anchor("Goal X", "", "TODO LIST (0/1 done):\n1 [pending] a")
    assert "TODO LIST" in m["content"]
    m2 = AgentRuntime._build_todos_anchor("TODO LIST (0/1 done):\n1 [pending] a")
    assert m2["role"] == "system" and "TODO LIST" in m2["content"]
    assert AgentRuntime._build_todos_anchor("") is None


# ---- child-run forwarding (the architect's executor drives the same panel) ----

def test_child_todos_events_forward_and_sync_parent():
    sent = []
    synced = []

    async def emit(t, d):
        sent.append((t, d))
    fwd = _child_progress_fwd(emit, on_todos=synced.append)
    asyncio.run(fwd({"type": "todos",
                     "data": {"items": [{"id": 1, "title": "a",
                                         "status": "working"}]}}))
    assert sent == [("todos", {"items": [{"id": 1, "title": "a",
                                          "status": "working"}]})]
    assert synced == [[{"id": 1, "title": "a", "status": "working"}]]
    # Other event types are untouched by the todos path.
    asyncio.run(fwd({"type": "model_start", "data": {}}))
    assert sent[-1][0] == "progress"


# ---- architect UNITS → todo list ----

def test_parse_units_bullets_and_numbers():
    plan = ("GOAL: x\nUNITS:\n- read the config\n1. patch the loop\n"
            "* add tests\nRISKS:\n- none\n")
    units = _parse_units(plan)
    assert [u["title"] for u in units] == ["read the config", "patch the loop",
                                           "add tests"]
    assert all(u["check"] is None for u in units)


def test_parse_units_extracts_checks():
    plan = ("UNITS:\n- write the module | check: pytest -q\n"
            "- lint it | check: ruff check .\n- docs only | check: -\n")
    units = _parse_units(plan)
    assert units == [{"title": "write the module", "check": "pytest -q"},
                     {"title": "lint it", "check": "ruff check ."},
                     {"title": "docs only", "check": None}]


def test_parse_units_caps_and_ignores_noise():
    plan = "UNITS:\n" + "\n".join(f"- step {i}" for i in range(20)) + \
           "\nnot a bullet\nGOAL: later"
    units = _parse_units(plan)
    assert len(units) == 12 and units[0]["title"] == "step 0"
    assert _parse_units("no units here") == []


# ---- audit follow-ups (harness_todos_audit 2026-08) ----

def test_set_truncation_is_reported_not_silent():
    tl = TodoList()
    res = tl.apply({"action": "set",
                    "items": [{"title": f"t{i}"} for i in range(MAX_ITEMS + 3)]})
    assert res["status"] == "ok" and len(res["items"]) == MAX_ITEMS
    assert "capped" in res["note"] and str(MAX_ITEMS + 3) in res["note"]


def test_todos_reinject_off_disables_trailing_injection():
    rt, seen = _todos_rt([
        _tc("todos", '{"action":"set","items":[{"title":"a"}]}'),
        _final("done")])
    rt.config["agent"] = {"anchor": {"mode": "off", "todos_reinject": "off"}}
    asyncio.run(rt.run("do a thing", tools=["todos"]))
    assert len(seen) == 2
    assert all(not (m["role"] == "system" and "TODO LIST" in (m["content"] or ""))
               for m in seen[1])


def test_todos_reinject_system_folds_into_head():
    rt, seen = _todos_rt([
        _tc("todos", '{"action":"set","items":[{"title":"a"}]}'),
        _final("done")])
    rt.config["agent"] = {"anchor": {"mode": "off", "todos_reinject": "system"}}
    asyncio.run(rt.run("do a thing", tools=["todos"]))
    head = seen[1][0]
    assert head["role"] == "system" and "TODO LIST" in head["content"]
    # …and NOT as a trailing message.
    assert "TODO LIST" not in (seen[1][-1]["content"] or "")


def test_anchor_on_empty_goal_still_reinjects_todos():
    # anchor.mode on + empty goal: _build_anchor returns None; the list must
    # still get its re-injection (audit T2).
    rt, seen = _todos_rt([
        _tc("todos", '{"action":"set","items":[{"title":"a"}]}'),
        _final("done")])
    rt.config["agent"] = {"anchor": {"mode": "system", "todos_reinject": "trailing"}}
    asyncio.run(rt.run("", tools=["todos"]))
    assert any("TODO LIST" in (m["content"] or "") for m in seen[1]
               if m["role"] == "system")


def test_identical_updates_emit_once():
    rt, _ = _todos_rt([
        _tc("todos", '{"action":"set","items":[{"title":"a"}]}'),
        _tc("todos", '{"action":"update","id":1,"status":"working"}'),
        _tc("todos", '{"action":"update","id":1,"status":"working"}'),  # no-op
        _final("done")])
    events = []

    async def on_event(ev):
        events.append(ev)
    asyncio.run(rt.run("do a thing", tools=["todos"], on_event=on_event))
    snaps = [e for e in events if e["type"] == "todos"]
    assert len(snaps) == 2                    # set + the first update only


def test_child_todos_suppressed_without_forward_optin():
    sent = []

    async def emit(t, d):
        sent.append((t, d))
    fwd = _child_progress_fwd(emit, forward_todos=False)   # plain sub-agent
    asyncio.run(fwd({"type": "todos", "data": {"items": [{"id": 1, "title": "x"}]}}))
    assert sent == []                         # internal list stays invisible
    asyncio.run(fwd({"type": "model_start", "data": {}}))
    assert sent == [("progress", {"label": "↳ thinking…", "type": "thinking"})]


def test_replace_validates_and_preserves():
    """Audit T2: child-snapshot sync goes through replace() — caps and the
    status vocabulary are enforced, but (unlike model-facing set) status and
    info survive, and at most one item stays working."""
    tl = TodoList()
    tl.replace([{"title": "a", "status": "done", "info": ["note"]},
                {"title": "b", "status": "working"},
                {"title": "c", "status": "working"},      # second working…
                {"title": "d", "status": "bogus"},        # unknown status…
                {"title": ""},                            # no title → dropped
                "string item"])                           # non-dict → dropped
    assert [i["title"] for i in tl.items] == ["a", "b", "c", "d"]
    assert tl.items[0]["status"] == "done" and tl.items[0]["info"] == ["note"]
    assert tl.items[1]["status"] == "working"
    assert tl.items[2]["status"] == "pending"             # …demoted
    assert tl.items[3]["status"] == "pending"             # …coerced
    tl.replace([{"title": f"t{i}"} for i in range(MAX_ITEMS + 5)])
    assert len(tl.items) == MAX_ITEMS                     # capped, no raise
    tl.replace("garbage")
    assert tl.items == []                                 # non-list tolerated


def test_verify_prose_requirement_clears_without_shell_check():
    tl = TodoList()
    tl.ensure_requirement("[must] Output format (comma separated): check privately")
    res = tl.apply({"action": "verify", "requirement": "Output format"})
    assert res["status"] == "ok"
    assert res["requirements"] == []
    assert tl.requirements == []


def test_todos_verify_and_update_requirements_tolerated_and_atomic():
    # action='verify' with requirements=[] clears cleanly
    tl = TodoList()
    tl.ensure_requirement("[must] Keep format exact")
    res = tl.apply({"action": "verify", "requirements": []})
    assert res["status"] == "ok"
    assert tl.requirements == []

    # action='update' with id=1 and requirements=[] on empty todo list clears cleanly
    tl2 = TodoList()
    tl2.ensure_requirement("[must] Keep format exact")
    res2 = tl2.apply({"action": "update", "id": 1, "requirements": []})
    assert res2["status"] == "ok"
    assert tl2.requirements == []

    # Genuine error on a non-empty list rolls back requirements atomically
    tl3 = TodoList()
    tl3.apply({"action": "set", "items": [{"title": "Step 1"}]})
    tl3.ensure_requirement("[must] Keep format exact")
    err = tl3.apply({"action": "update", "id": 99, "requirements": []})
    assert err["status"] == "error"
    assert tl3.requirements == ["[must] Keep format exact"]


def test_update_items_seeds_when_empty_and_applies_status():
    """Small models send action='update' with items=[...] before ever calling
    'set' — seed the list and apply each item's status/note cleanly."""
    tl = TodoList()
    res = tl.apply({
        "action": "update",
        "items": [{"title": "Locate changelog entry", "status": "done", "note": "found"}],
    })
    assert res["status"] == "ok"
    assert len(tl.items) == 1
    assert tl.items[0]["title"] == "Locate changelog entry"
    assert tl.items[0]["status"] == "done"
    assert tl.items[0]["info"] == ["found"]


def test_update_requirements_with_note_succeeds_without_todo_items():
    """Clearing requirements via action='update' + note when no todo items
    exist must succeed instead of failing with 'no todos yet'."""
    tl = TodoList()
    tl.apply({"requirements": ["[must] spell numbers in plain text"]})
    res = tl.apply({
        "action": "update",
        "requirements": [],
        "note": "Verified book title and plain-text numbers.",
    })
    assert res["status"] == "ok"
    assert tl.requirements == []


def test_initial_batch_update_preserves_identity_and_atomic_rollback():
    # Reversed caller IDs must not swap statuses
    tl = TodoList()
    res = tl.apply({"action": "update", "items": [
        {"id": 2, "title": "Scan", "status": "done"},
        {"id": 1, "title": "Write", "status": "pending"},
    ]})
    assert res["status"] == "ok"
    assert {it["title"]: it["status"] for it in res["items"]} == {"Scan": "done", "Write": "pending"}

    # Duplicate titles on initial creation get distinct items; later ambiguous update rejected
    tl_dup = TodoList()
    res_dup = tl_dup.apply({"action": "update", "items": [
        {"title": "Check", "status": "done"}, {"title": "Check", "status": "pending"},
    ]})
    assert res_dup["status"] == "ok" and [(it["id"], it["status"]) for it in res_dup["items"]] == [
        (1, "done"), (2, "pending")]
    err_amb = tl_dup.apply({"action": "update", "title": "Check", "status": "failed"})
    assert err_amb["status"] == "error" and "ambiguous" in err_amb["error"]
    assert [it["status"] for it in tl_dup.items] == ["done", "pending"]

    # Conflicting id vs title rejected without mutation; sequential IDs succeed
    err_conflict = tl.apply({"action": "update", "items": [
        {"id": 2, "title": "Scan", "status": "failed"},
        {"id": 1, "title": "Write", "status": "done"},
    ]})
    assert err_conflict["status"] == "error" and "conflicting identity" in err_conflict["error"]
    assert {it["title"]: it["status"] for it in tl.items} == {"Scan": "done", "Write": "pending"}
    assert tl.apply({"action": "update", "items": [
        {"id": 1, "title": "Scan", "status": "done"},
        {"id": 2, "title": "Write", "status": "done"},
    ]})["status"] == "ok"

    # Initial seeding checks_due + atomic rollback preserving check transition on retry
    tl_init = TodoList()
    res_init = tl_init.apply({"action": "update", "items": [
        {"title": "Scan", "status": "done", "check": "true"}, {"title": "Write"},
    ]})
    assert res_init["status"] == "ok" and len(res_init.get("checks_due") or []) == 1
    tl2 = TodoList()
    tl2.apply({"action": "set", "items": [{"title": "Scan"}, {"title": "Write"}]})
    tl2.apply({"action": "update", "id": 1, "note": "prior-note"})
    bad = tl2.apply({"action": "update", "items": [
        {"title": "Scan", "status": "done", "check": "true", "note": "should-rollback"},
        {"title": "Write"},
    ]})
    assert bad["status"] == "error" and tl2.items[0]["status"] == "pending"
    assert tl2.items[0]["info"] == ["prior-note"] and "check" not in tl2.items[0]
    retry = tl2.apply({"action": "update", "items": [
        {"title": "Scan", "status": "done", "check": "true"},
        {"title": "Write", "status": "pending"},
    ]})
    assert retry["status"] == "ok" and len(retry.get("checks_due") or []) == 1
    again = tl2.apply({"action": "update", "items": [
        {"title": "Scan", "status": "done"}, {"title": "Write", "status": "pending"},
    ]})
    assert again["status"] == "ok" and not again.get("checks_due")


def test_requirements_action_and_progress_note_leave_proof_intact():
    tl = TodoList()
    req = "[must] tests pass"
    assert tl.apply({"action": "requirements", "requirements": [req + " | check: pytest"]})["status"] == "ok"
    assert tl.apply({"action": "update", "note": "verified"})["status"] == "ok"
    assert req in tl.open_must()
    assert tl.apply({"action": "verify", "requirement": req})["checks_due"][0]["check"] == "pytest"
    assert tl.apply({"action": "requirements"})["status"] == "error"
    assert tl.apply({"action": "requirements", "requirements": "bad"})["status"] == "error"
    assert tl.requirements == [req]
