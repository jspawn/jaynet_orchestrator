"""Local-only, cache-only pre-warm endpoint and real-run preemption."""

import asyncio

import pytest

import web.server


def _live_local(monkeypatch):
    async def ids(runtime):
        return {"local-orchestrator"}
    monkeypatch.setattr(web.server, "_litellm_model_ids", ids)


async def _wait_for(predicate):
    for _ in range(100):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not reached")


@pytest.mark.asyncio
async def test_prewarm_builds_static_prefix_and_deduplicates(
        web_app, web_client, monkeypatch):
    app = web_app()
    _live_local(monkeypatch)
    calls = []

    async def fake_turn(messages, schema, **kw):
        calls.append((messages, schema, kw))
        return {"message": {"role": "assistant", "content": ""}, "usage": {}}

    app.state.runtime._model_turn = fake_turn
    async with web_client(app) as client:
        first = (await client.post("/api/chat/prewarm", json={
            "think": False, "chat_id": "not-persisted"})).json()
        await _wait_for(lambda: len(calls) == 1)
        second = (await client.post("/api/chat/prewarm", json={
            "think": False, "chat_id": "another-empty-chat"})).json()

    assert first["status"] == "started"
    assert second["status"] == "cached"
    assert len(calls) == 1
    messages, schema, kw = calls[0]
    assert [m["role"] for m in messages] == ["system", "user"]
    assert messages[1]["content"] == " "
    assert "Current date/time" not in messages[0]["content"]
    assert "Your workspace" not in messages[0]["content"]
    assert isinstance(schema, list)
    assert kw == {"model": "local-orchestrator", "think": False,
                  "sampling": {"max_tokens": 1, "temperature": 0}}
    assert app.state.tasks == {}                 # not a governed agent run


@pytest.mark.asyncio
async def test_prewarm_cache_is_invalidated_by_other_model_activity(
        web_app, web_client, monkeypatch):
    app = web_app()
    _live_local(monkeypatch)
    calls = 0

    async def fake_turn(messages, schema, **kw):
        nonlocal calls
        calls += 1
        return {"message": {"role": "assistant", "content": ""}, "usage": {}}

    app.state.runtime._model_turn = fake_turn
    async with web_client(app) as client:
        await client.post("/api/chat/prewarm", json={})
        await _wait_for(lambda: calls == 1)
        app.state.runtime._mark_model_call("local-orchestrator")
        result = (await client.post("/api/chat/prewarm", json={})).json()
        await _wait_for(lambda: calls == 2)
    assert result["status"] == "started"


@pytest.mark.asyncio
async def test_prewarm_never_calls_cloud_or_busy_model(
        web_app, web_client, monkeypatch):
    app = web_app()
    called = False

    async def fake_turn(*args, **kw):
        nonlocal called
        called = True

    async def no_probe(runtime):
        raise AssertionError("cloud pre-warm must not probe or call a model")

    app.state.runtime._model_turn = fake_turn
    app.state.users.set_brain_override(
        "admin", {"alias": "cloud-model", "kind": "cloud", "label": "cloud"})
    monkeypatch.setattr(web.server, "_litellm_model_ids", no_probe)
    async with web_client(app) as client:
        result = (await client.post("/api/chat/prewarm", json={})).json()
    assert result == {"ok": False, "reason": "non-local"}
    assert called is False


@pytest.mark.asyncio
async def test_prewarm_skips_while_an_agent_run_is_active(
        web_app, web_client, monkeypatch):
    app = web_app()
    _live_local(monkeypatch)
    blocker = asyncio.create_task(asyncio.Event().wait())
    app.state.tasks["active-run"] = blocker
    try:
        async with web_client(app) as client:
            result = (await client.post("/api/chat/prewarm", json={})).json()
    finally:
        blocker.cancel()
        await asyncio.gather(blocker, return_exceptions=True)
    assert result == {"ok": False, "reason": "busy"}


@pytest.mark.asyncio
async def test_send_immediately_cancels_in_flight_prewarm(
        web_app, web_client, monkeypatch):
    monkeypatch.setattr("runtime.quick_reply.QuickReply.match",
                        lambda self, msg, username="": None)
    app = web_app()
    _live_local(monkeypatch)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_turn(*args, **kw):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    app.state.runtime._model_turn = slow_turn
    async with web_client(app) as client:
        result = (await client.post("/api/chat/prewarm", json={})).json()
        await asyncio.wait_for(started.wait(), timeout=2)
        await client.post("/api/chat", json={"message": "please handle this task"})
        await asyncio.wait_for(cancelled.wait(), timeout=2)
    assert result["status"] == "started"


@pytest.mark.asyncio
async def test_prewarm_includes_owner_skills_and_instructions(
        web_app, tmp_path, monkeypatch):
    from runtime import paths
    from runtime import prewarm as prewarm_mod
    from runtime.skills import skills_cache_clear
    from tools.skill.load import SkillLoad

    monkeypatch.setattr(paths, "USER_CUSTOM_DIR", tmp_path / "user-custom")
    sk_dir = tmp_path / "user-custom" / "alice" / "skills" / "my-special-skill"
    sk_dir.mkdir(parents=True)
    (sk_dir / "SKILL.md").write_text(
        "---\nname: my-special-skill\ndescription: Custom Alice skill\n---\nAlways use Alice steps.\n",
        encoding="utf-8",
    )
    skills_cache_clear()

    app = web_app()
    rt = app.state.runtime
    rt.registry.register_instance(SkillLoad())
    msgs, _ = await prewarm_mod.prepare_turn(
        rt, model=rt.model, think=False, requested=None,
        is_admin=False, disabled=set(),
        owner="alice",
        user_instructions={"about": "Embedded Rust engineer", "style": "ultra terse"},
        project_instructions="Always follow MISRA guidelines",
    )
    sys_prompt = msgs[0]["content"]
    assert "Embedded Rust engineer" in sys_prompt
    assert "ultra terse" in sys_prompt
    assert "Always follow MISRA guidelines" in sys_prompt
    assert "my-special-skill" in sys_prompt
