"""Stable API contract (docs/api.md) — pins the response shapes native
clients depend on. If one of these fails, either the change is breaking
(needs a minor version bump + CHANGELOG entry) or the test is right and the
code regressed."""
import httpx
import pytest

import runtime


@pytest.mark.asyncio
async def test_health_shape(web_app):
    app = web_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        body = (await c.get("/api/health")).json()
    assert set(body) >= {"ok", "version", "tools"}
    assert body["ok"] is True and body["version"] == runtime.__version__


@pytest.mark.asyncio
async def test_auth_required_and_bearer_accepted(web_app):
    app = web_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        assert (await c.post("/api/chat", json={"message": "hi"})).status_code == 401
        tok = app.state.users.create_api_token("admin", "contract")["token"]
        r = await c.post("/api/chat", json={"message": "hi"},
                         headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 200


@pytest.mark.asyncio
async def test_chat_returns_run_id(web_app, web_client, monkeypatch):
    monkeypatch.setattr("runtime.quick_reply.QuickReply.match",
                        lambda self, msg, username="": None)
    app = web_app()
    async with web_client(app) as c:
        body = (await c.post("/api/chat", json={"message": "hi"})).json()
    assert set(body) >= {"run_id"} and body["run_id"]


@pytest.mark.asyncio
async def test_voice_shapes(web_app, web_client):
    app = web_app()
    async with web_client(app) as c:
        body = (await c.post("/api/voice", json={"text": "hi"})).json()
        assert set(body) >= {"conversation_id", "run_id", "text", "status"}
        body = (await c.post("/api/voice",
                             json={"text": "hi", "stream": True})).json()
        assert set(body) >= {"conversation_id", "run_id"}


@pytest.mark.asyncio
async def test_unknown_run_is_404(web_app, web_client):
    app = web_app()
    async with web_client(app) as c:
        assert (await c.post("/api/cancel/nonexistent")).status_code == 404
        assert (await c.get("/api/stream/nonexistent")).status_code == 404


@pytest.mark.asyncio
async def test_tools_shape(web_app, web_client):
    from tools.fs.ops import FsRead
    app = web_app()
    app.state.runtime.registry.register_instance(FsRead())
    async with web_client(app) as c:
        body = (await c.get("/api/tools")).json()
    assert isinstance(body["tools"], list) and body["tools"]
    assert set(body["tools"][0]) >= {
        "name", "namespace", "description", "private",
        "requires_confirmation", "parameters", "enabled"}


# ---- OpenAI completion framing for retained/unverified answers ------------

async def _openai_stream(result, *, queued=False, token=False):
    import asyncio
    from types import SimpleNamespace

    from web.routes_openai import _stream_openai_sse

    q = asyncio.Queue()
    if token:
        q.put_nowait({"type": "token", "data": {"text": result["answer"]}})
    if queued:
        q.put_nowait({"type": "run_finish", "data": result})
    bus = SimpleNamespace(subscribe=lambda _: q, unsubscribe=lambda *_: None)
    task = asyncio.get_running_loop().create_future()
    task.set_result(result)
    return [chunk async for chunk in _stream_openai_sse(bus, "run", task, "cid", 1, "jaynet")]


@pytest.mark.asyncio
@pytest.mark.parametrize("queued,token", [(False, False), (True, False), (True, True)])
async def test_openai_stream_keeps_unverified_text_once(queued, token):
    import json
    frames = await _openai_stream({"status": "unverified", "answer": "retained"},
                                  queued=queued, token=token)
    assert frames[-1] == "data: [DONE]\n\n"
    data = [json.loads(f.removeprefix("data: ")) for f in frames[:-1]]
    assert data[-1]["jaynet_status"] == "unverified"
    assert data[-1]["choices"][0]["finish_reason"] == "stop"
    assert [d["choices"][0]["delta"].get("content") for d in data] == [None, "retained", None]


@pytest.mark.asyncio
async def test_openai_sync_and_error_unverified_framing():
    import asyncio
    import json

    from web.routes_openai import _sync_openai_completion

    result = {"status": "unverified", "answer": "retained", "error": "format"}
    response = await _sync_openai_completion(asyncio.sleep(0, result), "r", "c", 0, "jaynet")
    assert response["jaynet_status"] == "unverified"
    assert response["choices"][0]["message"]["content"] == "retained"

    for status, answer in (("unverified", "  "), ("cancelled", "partial"), ("error", "partial")):
        bad = {"status": status, "answer": answer}
        err_resp = await _sync_openai_completion(asyncio.sleep(0, bad), "r", "c", 0, "jaynet")
        assert err_resp.status_code == 500
        for queued in (True, False):
            frames = await _openai_stream(bad, queued=queued)
            assert json.loads(frames[-1].removeprefix("data: "))["error"]["code"] == status
            assert all("[DONE]" not in f for f in frames)
