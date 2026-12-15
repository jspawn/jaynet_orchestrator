"""Middleware authentication, CSRF, file-permission, throttle, and role policies."""
import asyncio
import os
import stat

import httpx
import pytest

from web.auth import LoginThrottle, UserStore, resolve_secret


def _make_non_admin(app, username="bob", password="bobpass123"):
    app.state.users.create(username, password, is_admin=False)
    return username, password


@pytest.mark.asyncio
async def test_cross_origin_cookie_mutation_returns_json_403(web_app, web_client):
    app = web_app()
    async with web_client(app) as client:
        response = await client.post(
            "/api/account/password", json={},
            headers={"sec-fetch-site": "cross-site"})
    assert response.status_code == 403
    assert response.json() == {"detail": "cross-origin mutation refused"}


@pytest.mark.asyncio
async def test_bearer_can_read_2fa_status_but_not_cookie_only_mutations(web_app):
    app = web_app(env={"JAYNET_WEB_TOKEN": "test-token"})
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        headers = {"Authorization": "Bearer test-token"}
        status = await client.get("/api/2fa/status", headers=headers)
        assert status.status_code == 200
        denied = await client.post("/api/account/logout-all", headers=headers)
        assert denied.status_code == 403
        assert denied.json() == {"detail": "cookie session required"}


@pytest.mark.asyncio
async def test_origin_host_comparison_is_case_insensitive(web_app, web_client):
    app = web_app()
    async with web_client(app) as client:
        response = await client.post(
            "/api/account/password", json={},
            headers={"host": "T", "origin": "http://t",
                     "sec-fetch-site": "same-origin"})
    # The policy passes; the route's own validation may still reject the body.
    assert response.status_code != 403


# ---- Secret file perms & login throttle bounds ------------------------------

def test_session_secret_created_0600(tmp_path, monkeypatch):
    monkeypatch.delenv("JAYNET_SESSION_SECRET", raising=False)
    secret = resolve_secret(tmp_path)
    mode = stat.S_IMODE(os.stat(tmp_path / "session.secret").st_mode)
    assert mode == 0o600
    assert (tmp_path / "session.secret").read_text() == secret
    assert resolve_secret(tmp_path) == secret


def test_users_db_private_perms(tmp_path, monkeypatch):
    monkeypatch.setenv("JAYNET_ADMIN_USER", "admin")
    monkeypatch.setenv("JAYNET_ADMIN_PASSWORD", "pw")
    db = tmp_path / "users.db"
    UserStore(str(db))
    assert stat.S_IMODE(os.stat(db).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(tmp_path).st_mode) & 0o077 == 0   # dir 0700


def test_login_throttle_maps_bounded():
    t = LoginThrottle(max_keys=100)
    for i in range(5000):
        t.record_failure(f"user{i}")
    assert len(t._fails) <= 100
    for i in range(5000):
        for _ in range(5):
            t.record_failure(f"lock{i}")
    assert len(t._locked) <= 100


def test_login_throttle_sweeps_expired():
    t = LoginThrottle(window=0, lock_s=0)
    t.record_failure("stale")
    t.record_failure("fresh")
    assert "stale" not in t._fails and "fresh" in t._fails


# ---- Role policy: `| check:`, auto_confirm, and slash-routed tools ----------

@pytest.mark.asyncio
async def test_goal_check_refused_for_non_admin(web_app, web_client, monkeypatch):
    monkeypatch.setattr("runtime.quick_reply.QuickReply.match",
                        lambda self, msg, username="": None)
    app = web_app()
    _make_non_admin(app)
    async with web_client(app, username="bob", password="bobpass123") as c:
        r = await c.post("/api/chat", json={
            "message": "/goal build X | done when: green | check: touch /tmp/pwned"})
        assert r.status_code == 200
        rid = r.json()["run_id"]
        r = await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
        assert "admin-only" in r.text
        assert app.state.users.get_goal("bob") == {}


@pytest.mark.asyncio
async def test_goal_check_still_works_for_admin(web_app, web_client, monkeypatch):
    monkeypatch.setattr("runtime.quick_reply.QuickReply.match",
                        lambda self, msg, username="": None)
    app = web_app()

    async def fake_run(msg, **kw):
        return {"status": "ok", "answer": "working",
                "budget": {"tokens": {"total": 1}}}
    app.state.runtime.run = fake_run
    async with web_client(app) as c:
        r = await c.post("/api/chat", json={
            "message": "/goal build X | done when: green | check: true"})
        assert r.status_code == 200
        rid = r.json()["run_id"]
        r = await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
        assert "admin-only" not in r.text
        goal = app.state.users.get_goal("admin")
        assert goal.get("check") == "true"
        await c.post("/api/chat", json={"message": "/goal stop"})


@pytest.mark.asyncio
async def test_auto_confirm_dropped_for_non_admin(web_app, web_client, record_run,
                                                  monkeypatch):
    monkeypatch.setattr("runtime.quick_reply.QuickReply.match",
                        lambda self, msg, username="": None)
    app = web_app()
    _make_non_admin(app)
    seen = record_run(app)
    async with web_client(app, username="bob", password="bobpass123") as c:
        r = await c.post("/api/chat", json={"message": "hi", "auto_confirm": True})
        assert r.status_code == 200
        await asyncio.sleep(0.05)
    assert seen.get("auto_confirm") is False
    assert seen.get("is_admin") is False


@pytest.mark.asyncio
async def test_auto_confirm_kept_for_admin(web_app, web_client, record_run,
                                           monkeypatch):
    monkeypatch.setattr("runtime.quick_reply.QuickReply.match",
                        lambda self, msg, username="": None)
    app = web_app()
    seen = record_run(app)
    async with web_client(app) as c:
        r = await c.post("/api/chat", json={"message": "hi", "auto_confirm": True})
        assert r.status_code == 200
        await asyncio.sleep(0.05)
    assert seen.get("auto_confirm") is True
    assert seen.get("is_admin") is True


@pytest.mark.asyncio
async def test_slash_admin_only_tool_refused_for_non_admin(web_app, web_client):
    from runtime.tool_base import Tool

    class _OpsRun(Tool):
        name = "ops.run"
        description = "d"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, args, ctx):
            raise AssertionError("must never execute for a non-admin")

    app = web_app()
    app.state.runtime.registry.register_instance(_OpsRun())
    _make_non_admin(app)
    async with web_client(app, username="bob", password="bobpass123") as c:
        r = await c.post("/api/chat", json={"message": "/ops.run cmd=echo hi"})
        assert r.status_code == 200
        rid = r.json()["run_id"]
        r = await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
        assert "admin-only" in r.text


@pytest.mark.asyncio
async def test_slash_regular_tool_unaffected_for_non_admin(web_app, web_client):
    app = web_app()
    _make_non_admin(app)
    async with web_client(app, username="bob", password="bobpass123") as c:
        r = await c.post("/api/chat", json={"message": "/help tools"})
        assert r.status_code == 200
        rid = r.json()["run_id"]
        r = await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
        assert "admin-only" not in r.text


@pytest.mark.asyncio
async def test_slash_global_disabled_tool_refused(web_app, web_client):
    from runtime.tool_base import Tool

    class _Probe(Tool):
        name = "probe.poke"
        description = "d"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, args, ctx):
            raise AssertionError("a globally disabled tool must never execute")

    app = web_app()
    app.state.runtime.registry.register_instance(_Probe())
    app.state.users.set_global_disabled_tools(["probe.poke"])
    try:
        async with web_client(app) as c:
            r = await c.post("/api/chat", json={"message": "/probe.poke"})
            assert r.status_code == 200
            rid = r.json()["run_id"]
            r = await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
            assert "disabled" in r.text
    finally:
        app.state.users.set_global_disabled_tools([])


@pytest.mark.asyncio
async def test_slash_schedule_add_refused_without_flag(web_app, web_client):
    """/schedule.add hits the same per-user gate as a model-run tool call."""
    from runtime.tool_base import Tool

    class _SchedAdd(Tool):
        name = "schedule.add"
        description = "d"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, args, ctx):
            raise AssertionError("gated off — must never execute")

    app = web_app()
    app.state.runtime.registry.register_instance(_SchedAdd())
    _make_non_admin(app)
    async with web_client(app, username="bob", password="bobpass123") as c:
        r = await c.post("/api/chat",
                         json={"message": "/schedule.add prompt=hi every=1h"})
        assert r.status_code == 200
        rid = r.json()["run_id"]
        r = await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
        assert "refused" in r.text


def test_session_changes_revoke_personal_tokens(tmp_path):
    store = UserStore(str(tmp_path / "u.db"))
    store.create("alice", "first")
    for change in (lambda: store.set_password("alice", "new"),
                   lambda: store.bump_session_epoch("alice")):
        token = store.create_api_token("alice")["token"]
        assert store.verify_api_token(token) == "alice"
        change()
        assert store.verify_api_token(token) is None


@pytest.mark.asyncio
async def test_personal_token_and_upload_policy(web_app, web_client):
    app = web_app()
    token = app.state.users.create_api_token("admin")["token"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                                 headers={"Authorization": f"Bearer {token}"}) as client:
        for path in ("users", "studio", "plugins", "restore"):
            res = await client.get("/api/admin/" + path)
            assert res.status_code == 403
    async with web_client(app) as client:
        assert (await client.post("/api/stt", data={"file": "text"})).status_code == 400


@pytest.mark.asyncio
async def test_admin_logs_hide_other_users_content(web_app, web_client):
    app = web_app()
    trace = app.state.runtime.trace
    trace.start_run("other", "private prompt", owner="other")
    trace.log("other", "subagent_start", 1,
              {"task": "private task", "tool_calls": ["private call"],
               "questions": ["private question"]})
    trace.finish_run("other", "ok")
    async with web_client(app) as client:
        summary = await client.get("/api/admin/logs")
        detail = await client.get("/api/admin/logs?run_id=other")
    assert summary.status_code == detail.status_code == 200
    assert "private" not in summary.text + detail.text
    assert detail.text.count("<stripped>") == 3


@pytest.mark.asyncio
async def test_login_rate_limit_independent_of_account_name(web_app, monkeypatch):
    app = web_app()
    monkeypatch.setattr(app.state.users, "verify", lambda user, password: None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        for index in range(31):
            response = await c.post("/api/login", json={"username": f"user{index}", "password": "pw"})
            assert response.status_code == (401 if index < 30 else 429)
