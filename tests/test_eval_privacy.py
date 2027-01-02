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
    rt, seen = _runtime(_Registry(["ask.user"], real=real), [
        _tc(worker, '{"task":"research","tools":["fs.write","web.search"]}'),
        _tc("fs.write", '{"path":"notes.txt","content":"public"}'),
        _tc("web.search", '{"query":"child"}'),
        _final("child done"),
        *([_tc("web.search", '{"query":"parent"}')] if public else []),
        _final("FINAL ANSWER: test"),
        _final("FINAL ANSWER: test"),  # final-answer requirements check
    ])
    schemas = []
    original = rt._model_turn

    async def record(messages, tools, **kwargs):
        schemas.append(tools)
        return await original(messages, tools, **kwargs)

    rt._model_turn = record

    async def stream(messages, tools, emit, **kwargs):
        return await rt._model_turn(messages, tools, **kwargs)

    rt._model_turn_streaming = stream
    store = EvalStore(tmp_path / "eval.db")
    case = eval_privacy.approve([official])[0] if public else official
    row = await eval_runner.run_case(rt, case, store)
    assert eval_integrity.ACTIVE.get() is None
    info = json.loads(row["privacy_json"])
    assert "ask.user" not in json.dumps(schemas)
    assert len(seen) >= (6 if public else 5), str(row["transcript"])[:1000]
    if public:
        assert [q for q, _ in calls] == ["child", "parent"], str(row["transcript"])[:1000]
        assert not calls[0][1].exists()
        assert calls[0][1].parent == calls[1][1]
        assert calls[0][1].name in str(seen[-1])
        assert info["blocked_calls"] == 0 and info["first_private_tool"] is None
        assert row["brain"].endswith("-public")
    else:
        assert not calls
        assert info["first_private_tool"] == "fs.write" and info["from_child"]
        assert info["blocked_calls"] == 1
        assert schemas[3:] and not any(schemas[3:])
        assert len(seen) <= 6
    store.close()


def test_public_research_hardening_checks(tmp_path):
    import ipaddress

    from runtime.loop import _patch_tools_config
    from tools.fs.ops import _resolve as fs_resolve
    from tools.web.search_fetch import _ip_blocked
    from web.routes_eval import _current_labels

    p = eval_privacy.Privacy(public=True, allowed=frozenset(eval_privacy.implementations()))
    overrides = {"config_patch": {}, "tools_patch": {}}
    root = p.bind(tmp_path, overrides)
    assert overrides["config_patch"]["agent"]["ledger_checks"] is False
    assert overrides["config_patch"]["agent"]["ledger_commits"] is False
    assert overrides["config_patch"]["models"]["model_scope"] == "local"

    # Deep merge preserves other tools.code.delegate defaults
    base_cfg = {"tools": {"code": {"delegate": {"default_iterations": 32, "auto_verify": True}}}}
    patched = _patch_tools_config(base_cfg, overrides["tools_patch"])
    assert patched["tools"]["code"]["delegate"]["default_iterations"] == 32
    assert patched["tools"]["code"]["delegate"]["auto_verify"] is False

    ctx = ToolContext(request_id="t", owner="_eval", config={}, budget=None, work_root=root)
    impl = eval_privacy.implementations()

    # Todos shell checks are blocked and returned as IntegrityRefusal
    for bad_todos in (
        {"action": "verify", "id": 1},
        {"action": "add", "title": "x", "check": "id"},
        {"action": "add", "title": "x | check: id"},
        {"action": "add", "items": [{"title": "x", "check": "id"}]},
        {"action": "add", "requirements": ["[must] ok | check: id"]},
    ):
        res = p.guard("todos", impl["todos"](), bad_todos, ctx)
        assert isinstance(res, eval_integrity.IntegrityRefusal)
    assert p.guard("todos", impl["todos"](), {"action": "add", "title": "read paper"}, ctx) is None

    # Explicit None/empty optional args on web.request & web.extract stay allowed
    assert p.guard("web.request", impl["web.request"](),
                   {"url": "https://example.org", "method": None, "headers": None, "body": ""}, ctx) is None
    assert p.guard("web.extract", impl["web.extract"](),
                   {"url": "https://example.org", "max_pages": None}, ctx) is None

    # Untainted worker error does not taint; tainted error or outside-root fs path does
    assert p.scratch_result("agent.spawn", ToolResult(status="error", result={"status": "budget_exceeded"}), ctx)
    assert not p.scratch_result("agent.spawn", ToolResult(status="error", result={"private_tainted": True}), ctx)
    assert not p.scratch_result("fs.read", ToolResult(status="ok", result={"path": "/etc/passwd"}), ctx)

    # Active public research blocks RFC1918 LAN IPs and fs.read host skill fallback
    skill_dir = tmp_path / "skills"
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("secret")
    ctx_skill = ToolContext(request_id="t", owner="_eval",
                            config={"skills": {"dir": str(skill_dir)}},
                            budget=None, work_root=root)
    state = eval_integrity.Integrity("bc-0001", privacy=p)
    tok = eval_integrity.ACTIVE.set(state)
    try:
        assert _ip_blocked(ipaddress.ip_address("192.168.1.10")) is not None
        assert _ip_blocked(ipaddress.ip_address("10.0.0.5")) is not None
        with pytest.raises(PermissionError):
            fs_resolve(ctx_skill, str(skill_md), must_exist=True, write=False)
    finally:
        eval_integrity.ACTIVE.reset(tok)

    # _current_labels recognizes -public brain labels so benchmark UI doesn't hide them
    labels = _current_labels({"models": {"presets": {"qwen4": {"alias": "local-orchestrator"}}}})
    assert "qwen4public" in labels


def test_auto_select_mixed_and_unverified(official, monkeypatch):
    rt, _ = _runtime(_Registry([]), [])
    other = replace(official, id="custom", tags=["bench"])
    cases = [other, official]
    selected = eval_privacy.select_cases(cases, rt, [None], None)
    assert selected[0] is other and selected[1].public_digest
    assert eval_runner.result_label(rt, selected[1], None) == eval_runner.brain_label(rt) + "-public"
    edited = replace(official, turns=["changed"])
    assert not eval_privacy.select_cases([edited], rt, [None], None)[0].public_digest
    assert eval_privacy.select_cases(cases, rt, [None, {"guards_off": ["x"]}], None) == cases

    def unavailable():
        raise OSError("offline")

    with monkeypatch.context() as patch:
        patch.setattr(eval_privacy, "_official_cases", unavailable)
        assert eval_privacy.select_cases(cases, rt, [None], None) == cases
        with pytest.raises(OSError):
            eval_privacy.select_cases([official], rt, [None], True)


@pytest.mark.asyncio
async def test_public_workers_can_share_names_but_not_write_siblings(tmp_path):
    from runtime.tool_base import resolve_in_roots
    from tools.fs.ops import FsRead, FsWrite

    policy = eval_privacy.Privacy(public=True, research=True, allowed=frozenset({"fs.read", "fs.write"}))
    root = Path(policy.bind(tmp_path, {"config_patch": {}, "tools_patch": {}}))
    parent = ToolContext(request_id="test", owner="_eval", config={}, budget=None, work_root=str(root))
    first, second = (policy.worker_root(root) for _ in range(2))
    assert first != second
    for path, name in [(first, "first"), (second, "second")]:
        ctx = replace(parent, work_root=str(path))
        args = {"path": "FINDINGS.md", "content": name}
        assert not policy.guard("fs.write", FsWrite(), args, ctx)
        assert (await FsWrite().execute(args, ctx)).status == "ok"
        assert (await FsRead().execute({"path": f"{path.name}/FINDINGS.md"}, parent)).status == "ok"
    for path in (str(first / "FINDINGS.md"), f"../{first.name}/FINDINGS.md"):
        with pytest.raises((PermissionError, ValueError)):
            resolve_in_roots([second], path)
    assert (first / "FINDINGS.md").read_text() == "first"
    assert (second / "FINDINGS.md").read_text() == "second"
    assert not policy.confined(replace(parent, work_root=str(second), tmp_root=str(first)))
    unregistered = root / "worker-fake"
    unregistered.mkdir()
    assert not policy.confined(replace(parent, work_root=str(unregistered)))
    assert policy.confined(replace(parent, work_root=str(policy.worker_root(second))))
    with pytest.raises(ValueError):
        policy.worker_root(tmp_path)


@pytest.mark.asyncio
async def test_parallel_public_workers_preserve_both_reports(official, tmp_path, monkeypatch):
    import asyncio

    from tools.model import catalog

    monkeypatch.setattr(eval_runner, "_model_text", _judge_ok)
    impl = eval_privacy.implementations()
    real = {k: impl[k]() for k in ("agent.fanout", "fs.write", "fs.read", "web.search")}
    rt, seen = _runtime(_Registry([], real=real), [
        _tc("agent.fanout", '{"tasks":["first","second"]}'),
        _final("FINAL ANSWER: test"), _final("FINAL ANSWER: test"),
    ])
    rt.config["models"] = {"presets": {"worker": {"alias": "local-swarm", "strengths": ["swarm"]}}}

    async def plans(config, strength):
        return [{"mode": "live", "preset": "worker"}]

    async def replicas(config, name):
        return [{"target": "local-preset-worker"}, {"target": "local-preset-worker-r1"}]

    monkeypatch.setattr(catalog, "strength_plans", plans)
    monkeypatch.setattr(catalog, "live_swarm_replicas", replicas)
    original = rt.run
    calls = []

    async def run(message, **kwargs):
        if not kwargs.get("depth"):
            return await original(message, **kwargs)
        directory = Path(kwargs["work_root"])
        name = message.splitlines()[0]
        assert kwargs["budget_overrides"]["max_iterations"] == 32
        assert kwargs["run_overrides"]["_research_swarm"] is True
        assert kwargs["run_overrides"]["_strategy_strength"] == "swarm"
        assert kwargs["run_overrides"]["_strategy_level"] == "deep"
        calls.append((directory, kwargs["model"], message))
        (directory / "FINDINGS.md").write_text(name)
        await asyncio.sleep(0)
        answer = (directory / "FINDINGS.md").read_text()
        return {"status": "ok", "run_id": name, "answer": f"{answer} | source | unverified | gap",
                "files_changed": ["FINDINGS.md"]}

    rt.run = run
    store = EvalStore(tmp_path / "eval.db")
    try:
        row = await eval_runner.run_case(rt, eval_privacy.approve([official])[0], store,
                                         variant={"strategy_level": "deep"})
    finally:
        store.close()
    assert len(calls) == 2, row["transcript"]
    assert calls[0][0] != calls[1][0] and calls[0][0].parent == calls[1][0].parent
    assert {m for _, m, _ in calls} == {"local-preset-worker", "local-preset-worker-r1"}
    for directory, _, message in calls:
        assert "Research the public question." in message
        assert directory.name in str(seen[1]) and not directory.exists()
    assert "first | source" in str(seen[1]) and "second | source" in str(seen[1])
    assert "Compare the candidates" in str(seen[1])


def test_solo_requires_verified_run_and_pinned_tools(official, tmp_path):
    from types import SimpleNamespace

    from runtime.eval_solo import REMOTE, TOOLS, SoloRuntime, check_request, variant_for
    approved, = eval_privacy.approve([official])
    variant = variant_for(REMOTE)
    assert set(variant["tools_only"]) == {"web.search", "web.request", "web.fetch"}
    with pytest.raises(ValueError, match="local brain"):
        eval_privacy.validate(approved, SimpleNamespace(config={}), variant)
    rt = SoloRuntime.__new__(SoloRuntime)
    rt.model, rt.config = REMOTE, {}
    eval_privacy.validate(approved, rt, variant)
    with pytest.raises(ValueError, match="local brain"):
        eval_privacy.validate(approved, rt, dict(variant, harness="full"))
    with pytest.raises(ValueError, match="changed"):
        eval_privacy.validate(replace(approved, turns=["private"]), rt, variant)
    with pytest.raises(ValueError, match="verified"):
        check_request({"model": REMOTE}, REMOTE)
    active = eval_integrity.Integrity(approved.id)
    active.privacy = eval_privacy.Privacy(public=True, root=tmp_path, allowed=frozenset(TOOLS))
    token = eval_integrity.ACTIVE.set(active)
    try:
        check_request({"model": REMOTE}, REMOTE)
        for change in ({"model": "other"}, {"fallbacks": ["other"]}, {"stream": True},
                       {"tools": [{"function": {"name": "web.extract"}}]},
                       {"tools": [{"function": {"name": "agent.fanout"}}]}):
            with pytest.raises(ValueError, match="Unexpected"):
                check_request({"model": REMOTE, **change}, REMOTE)
        active.privacy.first = "fs.read"
        with pytest.raises(ValueError, match="untainted"):
            check_request({"model": REMOTE}, REMOTE)
    finally:
        eval_integrity.ACTIVE.reset(token)


@pytest.mark.asyncio
async def test_solo_transport_keeps_credentials_separate_and_rejects_substitution(monkeypatch, tmp_path):
    import httpx

    from runtime.eval_solo import _EFFORT, ENDPOINT, LOCAL, REMOTE, SoloTransport, variant_for

    calls = []
    served = REMOTE

    async def send(_, request):
        calls.append(request)
        return httpx.Response(200, json={"model": served})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-key")
    active = eval_integrity.Integrity("bc-0001")
    active.privacy = eval_privacy.Privacy(public=True, root=tmp_path)
    token = eval_integrity.ACTIVE.set(active)
    url = "http://127.0.0.1:4000/v1/chat/completions"
    try:
        async with httpx.AsyncClient(transport=SoloTransport(REMOTE)) as client:
            body = {"model": REMOTE, "messages": [], "disable_fallbacks": True}
            await client.post(url, json=body, headers={"authorization": "Bearer proxy-fixture"})
            assert str(calls[-1].url) == ENDPOINT
            assert calls[-1].headers["authorization"] == "Bearer fixture-key"
            assert "disable_fallbacks" not in json.loads(calls[-1].content)
            assert json.loads(calls[-1].content)["reasoning"] == {"effort": "none"}
            served = LOCAL
            with pytest.raises(ValueError, match="served model"):
                await client.post(url, json=body)
        async with httpx.AsyncClient(transport=SoloTransport(LOCAL)) as client:
            with pytest.raises(ValueError, match="local model route"):
                await client.post(url, json={"model": LOCAL})
            await client.post(url, json={"model": LOCAL, "disable_fallbacks": True})
            assert str(calls[-1].url) == url
            assert "authorization" not in calls[-1].headers
            assert "qwen" not in variant_for(LOCAL)["label"]
            local = {"model": LOCAL, "disable_fallbacks": True, "max_tokens": 1536,
                     "chat_template_kwargs": {"enable_thinking": True}}
            review = _EFFORT.set("low")
            try:
                await client.post(url, json=local, headers={"authorization": "Bearer local-fixture"})
                sent = calls[-1]
                assert sent.headers["authorization"] == "Bearer local-fixture"
                assert int(sent.headers["content-length"]) == len(sent.content)
                assert json.loads(sent.content) == {
                    **local, "chat_template_kwargs": {"enable_thinking": True, "reasoning_effort": "low"}}
            finally:
                _EFFORT.reset(review)
            local["chat_template_kwargs"] = {"enable_thinking": False}
            await client.post(url, json=local)
            assert json.loads(calls[-1].content) == local
    finally:
        eval_integrity.ACTIVE.reset(token)


@pytest.mark.parametrize("turn,tools,ctx,think,expected", [
    (1, True, {}, True, ("discovery", "none", 1024)),
    (2, True, {}, True, ("tools", "none", 1536)),
    (3, True, {"bounded_thinking": True}, True, ("review", "low", 2048)),
    (4, True, {"cutoff_recovery": True}, False, ("final", "none", 1024)),
    (5, False, {"bounded_thinking": True}, True, ("final", "none", 1024)),
])
def test_solo_phase_limits(turn, tools, ctx, think, expected):
    from types import SimpleNamespace

    from runtime.eval_solo import turn_budget
    rs = SimpleNamespace(research_telemetry={"research_context": ctx}, wrap_up=False,
                         budget=SimpleNamespace(iterations=turn))
    effort, settings = turn_budget(rs, tools, think, {"max_tokens": 8192})
    assert (rs.research_telemetry["research_context"]["solo_phase"], effort, settings["max_tokens"]) == expected
    assert turn_budget(rs, tools, think, {"max_tokens": 512})[1]["max_tokens"] == 512


@pytest.mark.asyncio
async def test_solo_review_scope_resets_after_failure(monkeypatch):
    from types import SimpleNamespace

    from runtime.eval_solo import _EFFORT, REMOTE, SoloRuntime
    from runtime.loop import AgentRuntime

    async def fail(self, rs, messages, tools, think, *args, **kwargs):
        assert think and _EFFORT.get() == "low"
        assert kwargs["sampling"]["max_tokens"] == 2048
        raise RuntimeError("offline fixture")

    monkeypatch.setattr(AgentRuntime, "_run_model_turn", fail)
    rt = SoloRuntime.__new__(SoloRuntime)
    rs = SimpleNamespace(research_telemetry={"research_context": {"bounded_thinking": True}},
                         wrap_up=False, budget=SimpleNamespace(iterations=3))
    with pytest.raises(RuntimeError, match="offline fixture"):
        await rt._run_model_turn(rs, [], ["web.fetch"], True, None, None, None,
                                 model=REMOTE, sampling=None, stream=False)
    assert _EFFORT.get() == "none"
