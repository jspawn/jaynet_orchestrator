"""serve.start alias registration and serve.stop's non-blocking stop.

Alias agreement: when the caller passes an explicit `alias` (model.use's dynamic
path passes the catalog preset's), the LiteLLM registration, the stored registry
entry, and the reported/callable alias must all be that alias — not the slugged
server name. serve.stop must run the blocking stop_server (SIGTERM grace loop +
possible SIGKILL) off the event loop, keeping its pid-reuse identity guards.
"""
import asyncio
import json
import time

import pytest

from runtime.tool_base import ToolContext
from tools.serve import lifecycle as L


def _ctx(state_dir):
    return ToolContext(
        request_id="t",
        config={"tools": {"serve": {"state_dir": str(state_dir)}}},
        budget=None)


def _wire_start(monkeypatch, registered):
    """Fake everything external to ServeStart; capture registrations + writes."""
    monkeypatch.setattr(L.S, "read_server", lambda sd, n: None)
    monkeypatch.setattr(L.S, "taken_ports", lambda sd: set())
    monkeypatch.setattr(L.S, "pick_free_port", lambda base, reserved, host: 8091)
    monkeypatch.setattr(L.S, "gpu_free_gib", lambda ctx, g: 40.0)
    monkeypatch.setattr(L.S, "gpus_free_gib",
                        lambda ctx, gs: {str(g): 40.0 for g in gs})
    monkeypatch.setattr(L.S, "launch_server", lambda *a, **kw: {
        "pid": 4321, "log_dir": "/l", "gpus": "1",
        "stdout": "/l/stdout.log", "stderr": "/l/stderr.log"})

    async def healthy(base, timeout, pid=None):
        return True

    async def qmi(base):
        return "some-model-gguf"

    async def reg(admin_base, key, alias, base_url, served_id):
        registered.append(alias)
        return True, "mid-1"

    monkeypatch.setattr(L.S, "wait_healthy", healthy)
    monkeypatch.setattr(L.S, "query_model_id", qmi)
    monkeypatch.setattr(L.S, "litellm_register", reg)
    monkeypatch.setattr(L, "_litellm", lambda ctx: ("http://proxy", "k"))
    written = []
    monkeypatch.setattr(L.S, "write_server", lambda sd, e: written.append(dict(e)))
    return written


def test_start_registers_explicit_alias(tmp_path, monkeypatch):
    registered = []
    written = _wire_start(monkeypatch, registered)
    r = asyncio.run(L.ServeStart().execute(
        {"name": "vision", "preset": "/p/vis.conf", "alias": "local-vision"},
        _ctx(tmp_path)))
    assert r.status == "ok"
    # registered == reported == stored == what the caller was told to use
    assert registered == ["local-vision"]
    assert r.result["litellm_alias"] == "local-vision"
    assert "model='local-vision'" in r.result["call_hint"]
    assert written[-1]["litellm_alias"] == "local-vision"


def test_start_defaults_alias_to_server_name(tmp_path, monkeypatch):
    registered = []
    _wire_start(monkeypatch, registered)
    r = asyncio.run(L.ServeStart().execute(
        {"name": "fast llm", "preset": "/p/x.conf"}, _ctx(tmp_path)))
    assert r.status == "ok"
    assert registered == ["fast-llm"]                    # slugged name fallback
    assert r.result["litellm_alias"] == "fast-llm"


def test_stop_runs_blocking_stop_server_off_the_loop(tmp_path, monkeypatch):
    d = tmp_path / "vision"
    d.mkdir()
    (d / "server.json").write_text(json.dumps({
        "name": "vision", "pid": 4321, "log_dir": str(d),
        "litellm_alias": "local-vision", "litellm_model_id": "mid-1"}))

    def slow_stop(entry):          # blocks like the real grace loop would
        time.sleep(0.05)
        return True

    dereg = []

    async def dd(admin_base, key, mid):
        dereg.append(mid)
        return True

    monkeypatch.setattr(L.S, "stop_server", slow_stop)
    monkeypatch.setattr(L.S, "litellm_deregister", dd)
    monkeypatch.setattr(L, "_litellm", lambda ctx: ("http://proxy", "k"))

    async def go():
        t = asyncio.create_task(
            L.ServeStop().execute({"name": "vision"}, _ctx(tmp_path)))
        ticks = 0
        while not t.done():
            await asyncio.sleep(0.01)
            ticks += 1              # only advances if the loop isn't frozen
        return await t, ticks

    r, ticks = asyncio.run(go())
    assert r.status == "ok" and r.result["stopped"] is True
    assert ticks >= 2               # the 0.05s blocking stop ran in a thread
    assert dereg == ["mid-1"]       # alias deregistered
    assert not (d / "server.json").exists()   # registry cleared


def test_start_refuses_remote_preset(tmp_path):
    """serve.start never launches a remote preset — it belongs to another box."""
    ctx = ToolContext(
        request_id="t",
        config={"tools": {"serve": {"state_dir": str(tmp_path)}},
                "models": {"presets": {
                    "attic": {"remote_host": "192.168.1.50", "port": 8085}}}},
        budget=None)
    r = asyncio.run(L.ServeStart().execute(
        {"name": "attic", "preset": "attic"}, ctx))
    assert r.status == "error"
    assert "remote preset" in r.error and "192.168.1.50:8085" in r.error


def test_start_passes_llama_bin_via_env_extra(tmp_path, monkeypatch):
    """model.use resolves the preset registry's binary and passes it as
    llama_bin — it must reach the launch as ENV (launch_server's env_extra),
    not a command prefix: bash's exec does not parse VAR=val after it
    (live: the prefix became the executable path, launch died)."""
    captured = {}

    def launch(sd, name, command, **kw):
        captured.update(kw)
        captured["command"] = command
        return {"pid": 4321, "log_dir": "/l", "gpus": "1",
                "stdout": "/l/stdout.log", "stderr": "/l/stderr.log"}

    monkeypatch.setattr(L.S, "read_server", lambda sd, n: None)
    monkeypatch.setattr(L.S, "taken_ports", lambda sd: set())
    monkeypatch.setattr(L.S, "pick_free_port", lambda base, reserved, host: 8091)
    monkeypatch.setattr(L.S, "gpu_free_gib", lambda ctx, g: 40.0)
    monkeypatch.setattr(L.S, "gpus_free_gib",
                        lambda ctx, gs: {str(g): 40.0 for g in gs})
    monkeypatch.setattr(L.S, "launch_server", launch)

    async def healthy(base, timeout, pid=None):
        return True

    async def qmi(base):
        return "some-model-gguf"

    monkeypatch.setattr(L.S, "wait_healthy", healthy)
    monkeypatch.setattr(L.S, "query_model_id", qmi)
    monkeypatch.setattr(L.S, "write_server", lambda sd, e: None)
    monkeypatch.setattr(L, "_litellm", lambda ctx: (None, None))

    r = asyncio.run(L.ServeStart().execute(
        {"name": "dolphin", "preset": "/p/dolphin.conf",
         "llama_bin": "/opt/rocm bin/bin/llama-server"}, _ctx(tmp_path)))
    assert r.status == "ok", r.error
    assert captured["env_extra"] == {"LLAMA_BIN": "/opt/rocm bin/bin/llama-server"}
    assert not captured["command"].startswith("LLAMA_BIN")


# ---- serving path confinement & log tail ----------------------------------

def test_server_dir_rejects_traversal_absolute_and_symlink_escape(tmp_path):
    from runtime.serving import _server_dir

    root = tmp_path / "state"
    root.mkdir()
    assert _server_dir(root, "brain-1") == (root / "brain-1").resolve()
    for bad in ("../escape", "..", "a/b", "/tmp/escape"):
        with pytest.raises(ValueError):
            _server_dir(root, bad)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        _server_dir(root, "linked")


def test_tail_reads_only_newest_complete_lines(tmp_path):
    from runtime.serving import tail

    log = tmp_path / "server.log"
    log.write_text("x" * 100000 + "\nlast-one\nlast-two\n")
    assert tail(log, 2) == "last-one\nlast-two"
    small = tmp_path / "small.log"
    small.write_text("first\nsecond")
    assert tail(small, 2) == "first\nsecond"


# ---- GPU releaser registry ------------------------------------------------

def test_gpu_releaser_registry_isolates_errors():
    from runtime import serving as S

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


# ---- boot posture ---------------------------------------------------------

def test_boot_posture_serves_configured_and_handles_errors(monkeypatch):
    from types import SimpleNamespace

    import runtime.boot_posture as B

    calls = []

    class _Ok:
        async def execute(self, args, ctx):
            calls.append(args["preset"])
            return SimpleNamespace(status="ok", result={"status": "loaded"}, error=None)

    monkeypatch.setattr(B, "ModelUse", _Ok)
    rep = asyncio.run(B.apply_boot_posture(
        SimpleNamespace(config={"models": {"boot": ["brain2"]}}), initial_delay=0))
    assert calls == ["brain2"] and rep[0]["ok"] and rep[0]["status"] == "loaded"

    calls.clear()
    assert asyncio.run(B.apply_boot_posture(
        SimpleNamespace(config={"models": {}}), initial_delay=0)) == []
    assert calls == []

    class _Boom:
        async def execute(self, args, ctx):
            raise RuntimeError("nope")

    monkeypatch.setattr(B, "ModelUse", _Boom)
    rep = asyncio.run(B.apply_boot_posture(
        SimpleNamespace(config={"models": {"boot": ["brain2"]}}), initial_delay=0))
    assert rep[0]["ok"] is False and "nope" in rep[0]["error"]

    class _Err:
        async def execute(self, args, ctx):
            return SimpleNamespace(status="error", result=None, error="no room")

    monkeypatch.setattr(B, "ModelUse", _Err)
    rep = asyncio.run(B.apply_boot_posture(
        SimpleNamespace(config={"models": {"boot": ["specialist"]}}), initial_delay=0))
    assert rep[0]["ok"] is False and rep[0]["error"] == "no room"


def test_dense_fitq_swap_wait_scoped_to_catalog_and_launcher(tmp_path, monkeypatch):
    _wire_start(monkeypatch, [])
    monkeypatch.setenv("ORCH_MODELS", str(tmp_path))
    (tmp_path / "model.fitq").touch()
    preset = tmp_path / "writer.conf"
    preset.write_text("SERVER=saber\nMODEL_PATH=$ORCH_MODELS\n")
    ctx = _ctx(tmp_path)
    args = {"name": "writer", "preset": str(preset), "register": False}
    ctx.config["models"] = {"presets": {"writer": {"preset": str(preset)}}}
    assert L._health_timeout(ctx, args) == 90
    ctx._allow_brain_evict = True
    seen = []

    async def healthy(base, timeout, pid=None):
        seen.append((timeout, pid))
        return True

    monkeypatch.setattr(L.S, "wait_healthy", healthy)
    assert asyncio.run(L.ServeStart().execute(args, ctx)).status == "ok"
    assert seen == [(720, 4321)]
    assert L._health_timeout(ctx, {**args, "command": "custom"}) == 90
    for family in ("nemochonk", "qwen4"):
        preset.write_text(f"SERVER=saber\nSABER_MODEL={family}\nMODEL_PATH=$ORCH_MODELS\n")
        assert L._health_timeout(ctx, args) == 90
    preset.write_text("SERVER=saber\nMODEL_PATH=$ORCH_MODELS\n")
    ctx.config["models"]["presets"].clear()
    assert L._health_timeout(ctx, args) == 90
