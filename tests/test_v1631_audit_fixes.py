"""Focused regressions for the v1.63.0 release-readiness audit (v1.63.1).

Covers:
  - B1: malformed HTTP-200 chat completion responses (sync & streaming) in llm.call
  - B2: exact preset routing via internal_preset_alias on OpenAI /v1/chat/completions
  - B3: top-level OpenAI `{"error": {...}}` envelope across 400/404/429/500 responses
  - S1: unexpected exception sanitization (no internal paths/tracebacks leaked on /v1)
  - B4: strict bounds validation on trace.query `limit` and `max_payload_chars`
        + defensive `limit < 1` handling in exploration.build()
  - B5: invocation_id correlation for parallel same-name out-of-order sub-agents
"""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from runtime.tool_base import ToolContext
from tools.llm import cloud_models as cm
from tools.trace import exploration
from tools.trace.query import TraceQuery
from web.routes_openai import _resolve_v1_target


# ---------------------------------------------------------------------------
# B1: malformed HTTP-200 responses in llm.call (sync & streaming)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    None,
    [],
    "bad-string",
    {},
    {"choices": []},
    {"choices": "bad"},
    {"choices": [None]},
    {"choices": [{}]},
    {"choices": [{"message": None}]},
    {"choices": [{"message": {"content": 123}}]},
])
async def test_b1_llm_call_sync_malformed_http_200_returns_bounded_error(monkeypatch, payload):
    class _FakeResp:
        status_code = 200
        text = ""

        def raise_for_status(self):
            return None

        def json(self):
            return payload

    class _FakeClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def post(self, *_a, **_kw):
            return _FakeResp()

    monkeypatch.setattr(cm.httpx, "AsyncClient", _FakeClient)
    ctx = ToolContext(request_id="b1-sync", config={"llm": {"base_url": "http://x"}}, budget=None)
    res = await cm._call_via_litellm("qwen", "say hi", None, None, False, False, ctx)
    assert res.status == "error"
    assert "invalid chat completion response" in (res.error or "").lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_chunk", [
    "null",
    "[]",
    '{"choices": "bad"}',
    '{"choices": [null]}',
    '{"choices": [{"delta": "bad"}]}',
    '{"choices": [{"delta": {"content": 42}}]}',
    '{"usage": "bad"}',
])
async def test_b1_llm_call_stream_malformed_chunk_returns_bounded_error(monkeypatch, bad_chunk):
    class _FakeStreamResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aiter_lines(self):
            yield f"data: {bad_chunk}"
            yield "data: [DONE]"

    class _FakeClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        def stream(self, *_a, **_kw):
            return _FakeStreamResp()

    monkeypatch.setattr(cm.httpx, "AsyncClient", _FakeClient)
    tokens: list[str] = []

    async def _on_tok(txt, *_a):
        tokens.append(txt)

    ctx = ToolContext(request_id="b1-stream", config={"llm": {"base_url": "http://x"}},
                      budget=None, on_token=_on_tok)
    res = await cm._call_via_litellm("qwen", "say hi", None, None, False, False, ctx)
    assert res.status == "error"
    assert "invalid chat completion response" in (res.error or "").lower()
    assert tokens == []


# ---------------------------------------------------------------------------
# B2: exact preset routing via internal_preset_alias on OpenAI /v1
# ---------------------------------------------------------------------------
def test_b2_resolve_v1_target_uses_exact_preset_alias():
    rt = SimpleNamespace(
        model="local-orchestrator",
        config={
            "models": {
                "presets": {
                    "brain-a": {"alias": "local-orchestrator"},
                    "brain-b": {"alias": "local-orchestrator"},
                    "coder-a": {"alias": "local-specialist"},
                    "coder-b": {"alias": "local-specialist"},
                },
            },
        },
    )
    assert _resolve_v1_target("brain-a", "alice", rt)["model_override"] == "local-preset-brain-a"
    assert _resolve_v1_target("brain-b", "alice", rt)["model_override"] == "local-preset-brain-b"
    assert _resolve_v1_target("coder-a", "alice", rt)["model_override"] == "local-preset-coder-a"
    assert _resolve_v1_target("coder-b", "alice", rt)["model_override"] == "local-preset-coder-b"
    # Shared aliases explicitly requested still route to the shared alias
    assert _resolve_v1_target("local-orchestrator", "alice", rt)["model_override"] == "local-orchestrator"
    assert _resolve_v1_target("local-specialist", "alice", rt)["model_override"] == "local-specialist"


# ---------------------------------------------------------------------------
# B2 + B3 + S1: OpenAI /v1 exact model forwarding, top-level error envelope,
#               and sanitized internal exception messages (sync & SSE)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_b2_b3_s1_openai_v1_contracts(web_app, monkeypatch):
    from tests.test_v1600_audit_fixes import _login

    app = web_app()
    app.state.runtime.config.setdefault("models", {})["presets"] = {
        "brain-a": {"alias": "local-orchestrator"},
        "brain-b": {"alias": "local-orchestrator"},
    }
    app.state.users.create("alice", "alicepass123", is_admin=False)

    seen_models: list[str | None] = []

    async def ok_run(*_a, **kw):
        seen_models.append(kw.get("model"))
        return {"status": "ok", "answer": "ok", "tokens": {"prompt": 1, "completion": 1}}

    monkeypatch.setattr(app.state.runtime, "run", ok_run)

    async with _login(app, "alice", "alicepass123") as alice:
        # B2 end-to-end: brain-a vs brain-b forward distinct exact deployments
        ra = await alice.post("/v1/chat/completions", json={
            "model": "brain-a", "messages": [{"role": "user", "content": "hi"}],
        })
        rb = await alice.post("/v1/chat/completions", json={
            "model": "brain-b", "messages": [{"role": "user", "content": "hi"}],
        })
        assert ra.status_code == 200 and rb.status_code == 200
        assert seen_models == ["local-preset-brain-a", "local-preset-brain-b"]

        # B3: 400 and 404 use top-level `error` (never FastAPI `detail`)
        r400 = await alice.post("/v1/chat/completions", json={"model": "jaynet", "messages": []})
        assert r400.status_code == 400
        assert "detail" not in r400.json() and "error" in r400.json()

        r404 = await alice.post("/v1/chat/completions", json={
            "model": "missing-model", "messages": [{"role": "user", "content": "hi"}],
        })
        assert r404.status_code == 404
        assert "detail" not in r404.json()
        assert r404.json()["error"]["code"] == "model_not_found"

        # S1: unexpected exception does NOT leak host paths or exception class
        async def boom_run(*_a, **_kw):
            raise RuntimeError("sqlite failure at /srv/data/users.db")

        monkeypatch.setattr(app.state.runtime, "run", boom_run)
        r500 = await alice.post("/v1/chat/completions", json={
            "model": "jaynet", "messages": [{"role": "user", "content": "hi"}],
        })
        assert r500.status_code == 500
        body500 = r500.json()
        assert "detail" not in body500
        assert body500["error"]["code"] == "run_failed"
        assert "agent run failed" in body500["error"]["message"]
        assert "/srv/data/users.db" not in body500["error"]["message"]
        assert "RuntimeError" not in body500["error"]["message"]

        # S1 SSE path: unexpected exception is sanitized too
        r_sse = await alice.post("/v1/chat/completions", json={
            "model": "jaynet", "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert r_sse.status_code == 200
        assert "agent run failed" in r_sse.text
        assert "/srv/data/users.db" not in r_sse.text
        assert "RuntimeError" not in r_sse.text


# ---------------------------------------------------------------------------
# B4: trace.query bounds validation & exploration.build defensive limit < 1
# ---------------------------------------------------------------------------
def _make_trace_db(tmp_path):
    db = tmp_path / "trace.db"
    conn = sqlite3.connect(str(db))
    conn.executescript("""
        CREATE TABLE runs(
            id TEXT PRIMARY KEY, started_at REAL, finished_at REAL, status TEXT,
            owner TEXT, user_message TEXT, total_tokens INTEGER, cost_usd REAL, error TEXT
        );
        CREATE TABLE events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, ts REAL,
            iteration INTEGER, kind TEXT, payload_json TEXT
        );
    """)
    conn.execute(
        "INSERT INTO runs VALUES('r1', 1000.0, 1005.0, 'ok', 'alice', 'goal msg', 10, 0.0, NULL)")
    for i in range(1, 4):
        conn.execute(
            "INSERT INTO events(run_id, ts, iteration, kind, payload_json) VALUES(?,?,?,?,?)",
            ("r1", 1000.0 + i, i, "tool_result",
             json.dumps({"tool": "code.run", "status": "ok", "result_preview": f"step {i}"})),
        )
    conn.commit()
    conn.close()
    return db


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_args", [
    {"limit": 0},
    {"limit": -5},
    {"limit": 101},
    {"limit": None},
    {"limit": "10"},
    {"limit": True},
    {"max_payload_chars": 79},
    {"max_payload_chars": 4001},
    {"max_payload_chars": None},
    {"max_payload_chars": "bad"},
])
async def test_b4_trace_query_rejects_out_of_bounds_args(tmp_path, bad_args):
    db = _make_trace_db(tmp_path)
    ctx = ToolContext(request_id="b4", config={"trace": {"db_path": str(db)}},
                      budget=None, owner="alice")
    res = await TraceQuery().execute({"view": "exploration", "run_id": "r1", **bad_args}, ctx)
    assert res.status == "error"
    assert "must be an integer between" in (res.error or "")


def test_b4_exploration_build_handles_non_positive_limit():
    run = {"id": "r1", "user_message": "goal", "status": "ok"}
    rows = [
        {"id": 1, "kind": "tool_result", "iteration": 1,
         "payload_json": json.dumps({"tool": "code.run", "status": "ok", "result_preview": "a"})},
        {"id": 2, "kind": "tool_result", "iteration": 2,
         "payload_json": json.dumps({"tool": "code.run", "status": "ok", "result_preview": "b"})},
    ]
    for lim in (0, -1, -99):
        out = exploration.build(run, rows, limit=lim)
        assert out["count"] == 0
        assert len(out["nodes"]) == 1
        assert out["nodes"][0]["node_id"] == "goal:r1"


# ---------------------------------------------------------------------------
# B5: parallel same-name sub-agents correlate by invocation_id out of order
# ---------------------------------------------------------------------------
def test_b5_exploration_correlates_parallel_same_name_subagents_out_of_order():
    run = {"id": "r1", "user_message": "parallel work", "status": "ok"}
    rows = [
        {"id": 10, "kind": "subagent_start", "iteration": 1,
         "payload_json": json.dumps({
             "name": "worker", "task": "first task", "model": "m",
             "invocation_id": "inv-1",
         })},
        {"id": 11, "kind": "subagent_start", "iteration": 1,
         "payload_json": json.dumps({
             "name": "worker", "task": "second task", "model": "m",
             "invocation_id": "inv-2",
         })},
        # Second worker finishes FIRST with error
        {"id": 12, "kind": "subagent_finish", "iteration": 1,
         "payload_json": json.dumps({
             "name": "worker", "status": "error", "sub_run_id": "child-2",
             "invocation_id": "inv-2",
         })},
        # First worker finishes SECOND with ok
        {"id": 13, "kind": "subagent_finish", "iteration": 1,
         "payload_json": json.dumps({
             "name": "worker", "status": "ok", "sub_run_id": "child-1",
             "invocation_id": "inv-1",
         })},
    ]
    out = exploration.build(run, rows, limit=20)
    intents = {n["title"]: n for n in out["nodes"] if n["kind"] == "intent"}
    assert intents["first task"]["status"] == "ok"
    assert intents["first task"]["sub_run_id"] == "child-1"
    assert intents["second task"]["status"] == "error"
    assert intents["second task"]["sub_run_id"] == "child-2"
    assert out["summary"]["open_intents"] == 0
