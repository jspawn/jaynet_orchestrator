"""Tests for GPU swap hygiene: lazy sidecar release + exclusive tool batching."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

from runtime import loop as loop_mod
from runtime import serving as S

_REPO = Path(__file__).resolve().parent.parent


def test_can_run_parallel_serializes_gpu_exclusive_tools():
    normal = [{"name": "fs.read"}, {"name": "web.search"}]
    assert loop_mod._can_run_parallel({"enabled": True}, normal) is True
    assert loop_mod._can_run_parallel(True, normal) is True
    assert loop_mod._can_run_parallel({"enabled": False}, normal) is False
    assert loop_mod._can_run_parallel({"enabled": True}, [normal[0]]) is False

    for exclusive in (
        "specialist.delegate",
        "code.delegate",
        "model.use",
        "serve.start",
        "serve.stop",
        "image.generate",
        "audio.speak",
    ):
        batch = [{"name": "agent.fanout"}, {"name": exclusive}, {"name": "chain.run"}]
        assert loop_mod._can_run_parallel({"enabled": True}, batch) is False


def test_gpu_releaser_registry_isolates_errors():
    saved = dict(S._GPU_RELEASERS)
    try:
        S._GPU_RELEASERS.clear()
        calls: list[str] = []

        async def ok_rel():
            calls.append("ok")
            return True

        async def idle_rel():
            calls.append("idle")
            return False

        async def boom_rel():
            calls.append("boom")
            raise RuntimeError("boom")

        S.register_gpu_releaser("ok", ok_rel)
        S.register_gpu_releaser("idle", idle_rel)
        S.register_gpu_releaser("boom", boom_rel)

        released = asyncio.run(S.release_gpu_daemons())
        assert released == ["ok"]
        assert set(calls) == {"ok", "idle", "boom"}
    finally:
        S._GPU_RELEASERS.clear()
        S._GPU_RELEASERS.update(saved)


def test_omnivoice_release_stops_warm_proc_and_registers():
    spec = importlib.util.spec_from_file_location(
        "omnivoice_server_test", _REPO / "plugins" / "omnivoice" / "server.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert "omnivoice" in S._GPU_RELEASERS

    srv = mod.TtsServer()
    assert asyncio.run(srv.release()) is False

    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    fake_reaper = MagicMock()
    fake_reaper.done.return_value = False
    srv.proc = fake_proc
    srv._reaper = fake_reaper

    assert asyncio.run(srv.release()) is True
    fake_reaper.cancel.assert_called_once()
    fake_proc.terminate.assert_called_once()
    assert srv.proc is None
