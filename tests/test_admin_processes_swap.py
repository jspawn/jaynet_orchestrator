"""Admin → Models → Servers ↔ strength-swap lifecycle: a serve-managed occupant
(model.use swap-in) holding a slot's port surfaces as `swap` in the status,
its log is served while the boot process is down, and stop/start/restart
tear the occupant down before the boot preset retakes the slot.

The occupant is a REAL throwaway process (own session, like launch_server's
children) — pid liveness and the stop path act on something genuine."""
import asyncio
import os
import signal
import subprocess
import time

import pytest


def _spawn_sleeper():
    return subprocess.Popen(["sleep", "600"], start_new_session=True)


@pytest.fixture
def spawned():
    """Reap any sleeper a test planted (pass or fail)."""
    procs = []
    yield procs
    for proc in procs:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _plant_occupant(app, tmp_path, spawned, name="dolphin", pid_start=True):
    """A serve-registry entry on the specialist slot's port, backed by a real
    live process — exactly what model.use leaves behind after a swap."""
    from runtime import serving as S
    from runtime.preset_store import resolve_slot
    cfg = app.state.runtime.config
    # Keep the swap off the configured slot port: on a dev box the live
    # specialist listens there, and the route's _wait_port_free would burn
    # its full 10s deadline before booting. An ephemeral (closed) port is
    # instant on every machine and can't collide with real services.
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    resolve_slot(cfg, "specialist")["port"] = port
    state_dir = str(tmp_path / "serve")
    cfg["tools"]["serve"]["state_dir"] = state_dir
    proc = _spawn_sleeper()
    spawned.append(proc)
    pid = proc.pid
    log_dir = tmp_path / "serve" / name
    log_dir.mkdir(parents=True)
    (log_dir / "stderr.log").write_text("dolphin boot line\nserving now\n")
    entry = {"name": name, "kind": "llm", "model": name,
             "served_model_id": "dolphin-llama3.1-8b", "gpu": "1",
             "port": port, "host": "127.0.0.1",
             "base_url": f"http://127.0.0.1:{port}", "pid": pid,
             "command": f"/x/scripts/start-model.sh --preset /x/{name}.conf",
             "log_dir": str(log_dir),
             "started_at": S._now_iso(), "status": "running"}
    if pid_start:
        entry["pid_start"] = S.pid_start_time(pid)
    S.write_server(state_dir, entry)
    return pid


@pytest.mark.asyncio
async def test_swap_occupant_shows_in_status_and_logs(web_app, web_client,
                                                      tmp_path, spawned):
    app = web_app()
    pid = _plant_occupant(app, tmp_path, spawned)
    async with web_client(app) as c:
        r = await c.get("/api/admin/processes")
        assert r.status_code == 200
        spec = r.json()["specialist"]
        assert spec["alive"] is False            # boot process is down…
        swap = spec["swap"]
        assert swap["server"] == "dolphin"       # …but the slot SERVES
        assert swap["model"] == "dolphin-llama3.1-8b"
        assert swap["pid"] == pid

        r = await c.get("/api/admin/processes/specialist/logs")
        assert r.status_code == 200
        body = r.json()
        assert body["swap"] == "dolphin"
        assert "dolphin boot line" in "\n".join(body["lines"])


@pytest.mark.asyncio
async def test_stop_endpoint_tears_down_swap(web_app, web_client,
                                             tmp_path, spawned):
    from runtime import serving as S
    app = web_app()
    pid = _plant_occupant(app, tmp_path, spawned)
    async with web_client(app) as c:
        r = await c.post("/api/admin/processes/specialist/stop")
        assert r.status_code == 200
        assert r.json()["swap_stopped"] == "dolphin"
        deadline = time.time() + 3
        # Poll: pid liveness has no asyncio.Event to wait on.
        while S.pid_alive(pid) and time.time() < deadline:  # noqa: ASYNC110
            await asyncio.sleep(0.1)
        assert not S.pid_alive(pid)
        assert S.read_server(str(tmp_path / "serve"), "dolphin") is None

        r = await c.get("/api/admin/processes")
        assert r.json()["specialist"]["swap"] is None


@pytest.mark.asyncio
async def test_start_frees_slot_then_boots(web_app, web_client,
                                           tmp_path, spawned, monkeypatch):
    from runtime import process_manager
    from runtime import serving as S
    app = web_app()
    pid = _plant_occupant(app, tmp_path, spawned)
    started = []

    async def fake_start_one(name):
        started.append(name)
        return True
    monkeypatch.setattr(process_manager.CURRENT, "start_one", fake_start_one)
    async with web_client(app) as c:
        r = await c.post("/api/admin/processes/specialist/start")
        assert r.status_code == 200
        assert r.json()["swap_stopped"] == "dolphin"
        assert started == ["specialist"]         # occupant gone BEFORE the boot
        assert not S.pid_alive(pid)


@pytest.mark.asyncio
async def test_start_409s_when_occupant_refuses(web_app, web_client,
                                                tmp_path, spawned, monkeypatch):
    """Identity mismatch (no pid_start, no command token): the occupant stays
    and start must NOT boot the preset onto a held port."""
    from runtime import process_manager
    from runtime import serving as S
    app = web_app()
    pid = _plant_occupant(app, tmp_path, spawned, pid_start=False)
    # cmdline is "sleep 600" — strip the path token from the recorded command
    # so the legacy fallback can't match either.
    state_dir = str(tmp_path / "serve")
    e = S.read_server(state_dir, "dolphin")
    e["command"] = "sleep 600"
    S.write_server(state_dir, e)
    started = []

    async def fake_start_one(name):
        started.append(name)
        return True
    monkeypatch.setattr(process_manager.CURRENT, "start_one", fake_start_one)
    async with web_client(app) as c:
        r = await c.post("/api/admin/processes/specialist/start")
        assert r.status_code == 409
        assert "refused to stop" in r.json()["detail"]
        assert started == []
        assert S.pid_alive(pid)                  # untouched — admin intervenes


@pytest.mark.asyncio
async def test_no_occupant_means_no_swap_fields(web_app, web_client, tmp_path):
    app = web_app()
    app.state.runtime.config["tools"]["serve"]["state_dir"] = str(tmp_path / "serve")
    async with web_client(app) as c:
        r = await c.get("/api/admin/processes")
        spec = r.json()["specialist"]
        assert spec["swap"] is None
        r = await c.post("/api/admin/processes/specialist/stop")
        assert r.status_code == 200
        assert r.json()["swap_stopped"] is None


def _canned_usage(pid=4242):
    return {"pid": pid,
            "ram": {"used_gib": 3.5, "processes": 1,
                    "readable_processes": 1, "source": "test"},
            "vram": [{"gpu": "0", "process_gib": 8.0,
                      "card_used_gib": 10.0, "card_total_gib": 16.0}],
            "vram_source": "test-smi",
            "disk": {"artifacts": [], "mounts": [], "total_gib": 4.0,
                     "warnings": []},
            "warnings": [], "collected_at": "now"}


def _mark_running(pm, monkeypatch, name="brain", pid=4242):
    original = pm.status()
    monkeypatch.setattr(pm, "status", lambda: {
        **original, name: {"alive": True, "pid": pid}})


@pytest.mark.asyncio
async def test_running_slot_usage_returns_live_preset(web_app, web_client,
                                                      monkeypatch):
    from runtime import model_usage, process_manager
    from runtime.preset_store import slot_preset_name
    app = web_app()
    _mark_running(process_manager.CURRENT, monkeypatch)
    monkeypatch.setattr(model_usage, "collect_usage",
                        lambda pid, preset, config: _canned_usage(pid))
    async with web_client(app) as client:
        response = await client.get("/api/admin/processes/brain/usage")
    assert response.status_code == 200
    body = response.json()
    assert body["slot"] == "brain"
    assert body["preset"] == slot_preset_name(app.state.runtime.config, "brain")
    assert body["ram"]["used_gib"] == 3.5
    assert body["vram"][0]["process_gib"] == 8.0
    assert body["swapped"] is False


@pytest.mark.asyncio
async def test_swapped_slot_usage_uses_occupant_preset(web_app, web_client,
                                                       tmp_path, monkeypatch):
    from runtime import model_usage
    from runtime import serving as S
    from runtime.preset_store import resolve_slot
    app = web_app()
    cfg = app.state.runtime.config
    cfg["models"]["presets"]["dolphin"] = {"preset": "/tmp/dolphin.conf"}
    state_dir = str(tmp_path / "serve")
    cfg["tools"]["serve"]["state_dir"] = state_dir
    port = resolve_slot(cfg, "specialist")["port"]
    S.write_server(state_dir, {
        "name": "dolphin", "model": "dolphin", "pid": 777,
        "port": port, "status": "running"})
    monkeypatch.setattr(S, "pid_alive", lambda pid: True)
    monkeypatch.setattr(model_usage, "collect_usage",
                        lambda pid, preset, config: _canned_usage(pid))
    async with web_client(app) as client:
        response = await client.get("/api/admin/processes/specialist/usage")
    assert response.status_code == 200
    body = response.json()
    assert body["preset"] == "dolphin"
    assert body["pid"] == 777
    assert body["swapped"] is True


@pytest.mark.asyncio
async def test_usage_rejects_stopped_remote_and_unknown_slots(web_app, web_client):
    app = web_app()
    app.state.runtime.config["models"]["presets"][
        app.state.runtime.config["models"]["slots"]["brain"]]["remote_host"] = "gpu-box"
    async with web_client(app) as client:
        stopped = await client.get("/api/admin/processes/specialist/usage")
        remote = await client.get("/api/admin/processes/brain/usage")
        unknown = await client.get("/api/admin/processes/not-a-slot/usage")
    assert stopped.status_code == 409
    assert "no running local preset" in stopped.json()["detail"]
    assert remote.status_code == 409
    assert "remote preset" in remote.json()["detail"]
    assert unknown.status_code == 404


@pytest.mark.asyncio
async def test_probe_failure_returns_honest_partial_payload(web_app, web_client,
                                                            monkeypatch):
    from runtime import model_usage, process_manager
    app = web_app()
    _mark_running(process_manager.CURRENT, monkeypatch)

    def fail(pid, preset, config):
        raise OSError("procfs denied")
    monkeypatch.setattr(model_usage, "collect_usage", fail)
    async with web_client(app) as client:
        response = await client.get("/api/admin/processes/brain/usage")
    assert response.status_code == 200
    body = response.json()
    assert body["ram"]["used_gib"] is None
    assert body["vram"] == []
    assert "procfs denied" in body["warnings"][0]
