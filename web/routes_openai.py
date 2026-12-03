"""OpenAI-compatible `/v1/models` and `/v1/chat/completions` surface.

Authenticated via the existing middleware (per-user `jn_…` Bearer tokens or
session cookie), so external IDE plugins, Obsidian, Raycast, and OpenAI SDK
clients get full JayNet governance (per-user budgets, owner-scoped memory/RAG,
tool policy, and personal skills/personas).
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from runtime import user_library as ulib


def _msg_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [str(b.get("text") or "") for b in content
                 if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(p for p in parts if p)
    return str(content or "")


def _split_openai_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict], str | None]:
    """Return `(user_message, history, extra_system)` from OpenAI messages."""
    sys_parts: list[str] = []
    convo: list[dict[str, str]] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").strip().lower()
        text = _msg_text(m.get("content")).strip()
        if not text:
            continue
        if role in ("system", "developer"):
            sys_parts.append(text)
        elif role in ("user", "assistant"):
            convo.append({"role": role, "content": text})
    if not convo:
        raise HTTPException(status_code=400, detail="messages must include a user message")
    if convo[-1]["role"] != "user":
        raise HTTPException(status_code=400, detail="last non-system message must have role='user'")
    last_msg = convo[-1]["content"]
    history = convo[:-1]
    extra_sys = "\n\n".join(sys_parts) if sys_parts else None
    return last_msg, history, extra_sys


def _resolve_v1_target(model_name: str, owner: str | None, runtime) -> dict[str, Any]:
    """Map an OpenAI `model` string to JayNet launch options (local-only).
    Unknown model names raise 404 (audit B2) instead of silently falling back."""
    raw = (model_name or "jaynet").strip()
    out: dict[str, Any] = {
        "model_override": None, "extra_ro": {}, "persona_name": None,
    }
    if raw in ("", "jaynet", "default"):
        return out
    if raw == "jaynet-chat":
        out["extra_ro"] = {"chat_mode": True}
        return out
    if raw.startswith("persona:"):
        pname = raw[len("persona:"):].strip()
        if ulib.get_persona(owner, pname) is None:
            raise HTTPException(
                status_code=404,
                detail={"error": {"message": f"unknown persona '{pname}'",
                                  "type": "invalid_request_error",
                                  "code": "model_not_found"}})
        out["persona_name"] = pname
        return out
    presets = (runtime.config.get("models") or {}).get("presets") or {}
    if raw in presets:
        alias = str(presets[raw].get("alias") or "").strip()
        if alias:
            out["model_override"] = alias
            return out
    known_local_aliases = {
        str(p.get("alias") or "").strip() for p in presets.values()
        if p.get("alias")
    }
    if getattr(runtime, "model", None):
        known_local_aliases.add(str(runtime.model))
    if raw in known_local_aliases:
        out["model_override"] = raw
        return out
    raise HTTPException(
        status_code=404,
        detail={"error": {"message": f"model '{raw}' not found",
                          "type": "invalid_request_error",
                          "code": "model_not_found"}})


def _error_sse(message: str, code: str = "server_error") -> str:
    payload = {"error": {"message": message, "type": "server_error", "code": code}}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _chunk_sse(cid: str, created: int, model: str, delta: dict,
               finish_reason: str | None = None) -> str:
    payload = {
        "id": cid,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def _sync_openai_completion(task, cid: str, created: int, model_name: str) -> dict:
    """Await a non-streaming run and return an OpenAI completion or HTTP error."""
    try:
        result = await task
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail={"error": {"message": f"{type(e).__name__}: {e}",
                              "type": "server_error", "code": "run_failed"}}) from None
    status = str((result or {}).get("status") or "ok")
    if status != "ok":
        err_msg = str((result or {}).get("error") or f"run ended with status '{status}'")
        http_code = 429 if "budget" in status else 500
        raise HTTPException(
            status_code=http_code,
            detail={"error": {"message": err_msg,
                              "type": "server_error", "code": status}})
    answer = str((result or {}).get("answer") or "")
    tk = (result or {}).get("tokens") or {}
    ptok = int(tk.get("prompt") or 0)
    ctok = int(tk.get("completion") or 0)
    return {
        "id": cid,
        "object": "chat.completion",
        "created": created,
        "model": model_name,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": answer},
            "finish_reason": "stop",
        }],
        "usage": {
            "prompt_tokens": ptok,
            "completion_tokens": ctok,
            "total_tokens": ptok + ctok,
        },
    }


def _done_task_outcome(task) -> tuple[str | None, tuple[str, str] | None]:
    """Return (answer, failed_err) for an already-completed asyncio.Task."""
    if task.cancelled():
        return None, ("run cancelled", "cancelled")
    exc = task.exception()
    if exc is not None:
        return None, (f"{type(exc).__name__}: {exc}", "run_failed")
    res = task.result()
    st = str((res or {}).get("status") or "ok")
    if st != "ok":
        return None, (str((res or {}).get("error") or f"run ended with status '{st}'"), st)
    return str((res or {}).get("answer") or ""), None


async def _stream_openai_sse(bus, run_id: str, task, cid: str, created: int, model_name: str):
    q = bus.subscribe(run_id)
    sent_any = False
    failed_err: tuple[str, str] | None = None
    try:
        yield _chunk_sse(cid, created, model_name, {"role": "assistant"})
        while True:
            if task.done() and q.empty():
                ans, failed_err = _done_task_outcome(task)
                if failed_err is None and not sent_any and ans:
                    sent_any = True
                    yield _chunk_sse(cid, created, model_name, {"content": ans})
                break
            try:
                ev = await asyncio.wait_for(q.get(), timeout=0.5)
            except TimeoutError:
                continue
            etype = ev.get("type")
            data = ev.get("data") or {}
            if etype == "token":
                txt = str(data.get("text") or "")
                if txt:
                    sent_any = True
                    yield _chunk_sse(cid, created, model_name, {"content": txt})
            elif etype == "run_finish":
                st = str(data.get("status") or "ok")
                if st != "ok":
                    failed_err = (
                        str(data.get("error") or f"run ended with status '{st}'"), st)
                elif not sent_any:
                    ans = str(data.get("answer") or "")
                    if ans:
                        sent_any = True
                        yield _chunk_sse(cid, created, model_name, {"content": ans})
                break
        if failed_err is not None:
            yield _error_sse(failed_err[0], failed_err[1])
        else:
            yield _chunk_sse(cid, created, model_name, {}, finish_reason="stop")
            yield "data: [DONE]\n\n"
    finally:
        bus.unsubscribe(run_id, q)


def register(app, s) -> None:
    runtime = s.runtime
    bus = s.bus
    _user = s._user
    _owner = s._owner

    @app.get("/v1/models")
    async def openai_list_models(request: Request):
        _user(request)
        now = int(time.time())
        items = [
            {"id": "jaynet", "object": "model", "created": now, "owned_by": "jaynet"},
            {"id": "jaynet-chat", "object": "model", "created": now, "owned_by": "jaynet"},
        ]
        presets = (runtime.config.get("models") or {}).get("presets") or {}
        for pname in sorted(presets):
            if presets[pname].get("alias"):
                items.append({"id": pname, "object": "model",
                              "created": now, "owned_by": "jaynet-local"})
        for per in ulib.list_personas(_owner(request)):
            items.append({"id": f"persona:{per['name']}", "object": "model",
                          "created": now, "owned_by": "user"})
        return {"object": "list", "data": items}

    @app.post("/v1/chat/completions")
    async def openai_chat_completions(req: dict, request: Request):
        u = _user(request)
        body = req or {}
        msgs = body.get("messages")
        if not isinstance(msgs, list) or not msgs:
            raise HTTPException(status_code=400, detail="messages array is required")
        user_msg, history, extra_sys = _split_openai_messages(msgs)
        model_name = str(body.get("model") or "jaynet").strip() or "jaynet"
        target = _resolve_v1_target(model_name, _owner(request), runtime)
        sampling: dict[str, Any] = {
            k: body[k] for k in ("temperature", "top_p", "seed")
            if body.get(k) is not None
        }
        stream = bool(body.get("stream", False))
        created = int(time.time())
        run_id, task = await s.launch_agent_run(
            username=u["username"],
            message=user_msg,
            history=history or None,
            prefs={"sampling": sampling or None},
            extra_system=extra_sys,
            run_overrides_extra=target["extra_ro"] or None,
            model_override=target["model_override"],
            persona=target["persona_name"],
        )
        cid = f"chatcmpl-{run_id[:24]}"
        if not stream:
            return await _sync_openai_completion(task, cid, created, model_name)
        return StreamingResponse(
            _stream_openai_sse(bus, run_id, task, cid, created, model_name),
            media_type="text/event-stream")
