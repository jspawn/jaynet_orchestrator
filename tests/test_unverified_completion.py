"""OpenAI completion framing for retained, unverified answers."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from web.routes_openai import _stream_openai_sse, _sync_openai_completion


async def _stream(result, *, queued=False, token=False):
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
async def test_stream_keeps_unverified_text_once(queued, token):
    frames = await _stream({"status": "unverified", "answer": "retained"},
                           queued=queued, token=token)
    assert frames[-1] == "data: [DONE]\n\n"
    data = [json.loads(f.removeprefix("data: ")) for f in frames[:-1]]
    assert data[-1]["jaynet_status"] == "unverified"
    assert data[-1]["choices"][0]["finish_reason"] == "stop"
    assert [d["choices"][0]["delta"].get("content") for d in data] == [None, "retained", None]


@pytest.mark.asyncio
async def test_sync_retains_unverified_answer():
    result = {"status": "unverified", "answer": "retained", "error": "format"}
    response = await _sync_openai_completion(asyncio.sleep(0, result), "r", "c", 0, "jaynet")
    assert response["jaynet_status"] == "unverified"
    assert response["choices"][0]["message"]["content"] == "retained"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,answer", [
    ("unverified", "  "), ("cancelled", "partial"), ("error", "partial"),
])
async def test_missing_or_failed_completion_is_still_an_error(status, answer):
    result = {"status": status, "answer": answer}
    response = await _sync_openai_completion(asyncio.sleep(0, result), "r", "c", 0, "jaynet")
    assert response.status_code == 500
    for queued in (True, False):
        frames = await _stream(result, queued=queued)
        assert json.loads(frames[-1].removeprefix("data: "))["error"]["code"] == status
        assert all("[DONE]" not in f for f in frames)
