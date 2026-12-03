"""Tests for the Admin Swarm API (/api/admin/swarm*) and Chat /api/models swarm card."""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import time
from unittest.mock import AsyncMock, patch

import pytest


def _spawn_sleeper() -> int:
    proc = subprocess.Popen(
        ["sleep", "600"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return proc.pid


@pytest.fixture
def spawned():
    pids: list[int] = []
    yield pids
    for pid in pids:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except OSError:
            pass
        try:
            os.waitpid(pid, os.WNOHANG)
        except OSError:
            pass


def _configure_swarm(app, tmp_path):
    cfg = app.state.runtime.config
    state_dir = str(tmp_path / "serve")
    cfg.setdefault("tools", {}).setdefault("serve", {})["state_dir"] = state_dir
    presets = cfg.setdefault("models", {}).setdefault("presets", {})
    presets["swarm-voltron-mini"] = {
        "role": "Fast parallel swarm worker",
        "alias": "local-swarm",
        "port": 19183,
        "gpu": "0,1",
        "vram_gib": 7,
        "strengths": ["swarm"],
        "profile": {"concurrency": 5, "max_replicas": 4},
        "served_id": "voltron-1.1-mini",
    }
    return state_dir


def _plant_replica(state_dir: str, tmp_path, spawned: list[int],
                   *, name: str, gpu: str, port: int) -> int:
    from runtime import serving as S
    pid = _spawn_sleeper()
    spawned.append(pid)
    log_dir = tmp_path / "serve" / name
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "stderr.log").write_text(f"{name} started on gpu {gpu}\nready\n")
    entry = {
        "name": name,
        "kind": "llm",
        "model": "swarm-voltron-mini",
        "served_model_id": "voltron-1.1-mini",
        "gpu": gpu,
        "port": port,
        "host": "127.0.0.1",
        "base_url": f"http://127.0.0.1:{port}",
        "pid": pid,
        "pid_start": S.pid_start_time(pid),
        "command": f"/x/scripts/start-model.sh --port {port} --gpu {gpu}",
        "log_dir": str(log_dir),
        "started_at": S._now_iso(),
        "status": "running",
    }
    S.write_server(state_dir, entry)
    return pid


@pytest.mark.asyncio
async def test_swarm_standby_and_live_status_logs_usage(
    web_app, web_client, tmp_path, spawned,
):
    app = web_app()
    state_dir = _configure_swarm(app, tmp_path)
    async with web_client(app) as c:
        # 1. Standby state: preset configured, 0 live replicas
        r = await c.get("/api/admin/swarm")
        assert r.status_code == 200
        body = r.json()
        assert len(body["presets"]) == 1
        assert body["presets"][0]["slots"] == 5
        assert body["presets"][0]["max_replicas"] == 4
        assert body["replicas"] == []
        assert body["summary"]["active_replicas"] == 0
        assert body["summary"]["max_slots"] == 20

        # Chat /api/models surfaces swarm in standby
        m = (await c.get("/api/models")).json()
        assert m["swarm"]["standby"] is True
        assert m["swarm"]["online"] is None
        assert m["swarm"]["replicas"] == 0
        assert m["swarm"]["max_replicas"] == 4

        # 2. Plant two live replicas on GPU 1 and GPU 0
        pid0 = _plant_replica(
            state_dir, tmp_path, spawned,
            name="swarm-voltron-mini", gpu="1", port=19183)
        pid1 = _plant_replica(
            state_dir, tmp_path, spawned,
            name="swarm-voltron-mini-r1", gpu="0", port=19184)

        r = await c.get("/api/admin/swarm")
        assert r.status_code == 200
        body = r.json()
        assert body["summary"]["active_replicas"] == 2
        assert body["summary"]["active_slots"] == 10
        assert body["summary"]["by_gpu"] == {"GPU 0": 1, "GPU 1": 1}
        by_name = {x["name"]: x for x in body["replicas"]}
        assert by_name["swarm-voltron-mini"]["pid"] == pid0
        assert by_name["swarm-voltron-mini"]["target"] == "local-preset-swarm-voltron-mini"
        assert by_name["swarm-voltron-mini-r1"]["pid"] == pid1
        assert by_name["swarm-voltron-mini-r1"]["target"] == "local-preset-swarm-voltron-mini-r1"

        # Chat /api/models flips to online with active replica/slot counts
        m = (await c.get("/api/models")).json()
        assert m["swarm"]["online"] is True
        assert m["swarm"]["standby"] is False
        assert m["swarm"]["replicas"] == 2
        assert m["swarm"]["slots"] == 10

        # Logs endpoint returns replica stderr tail
        rl = await c.get("/api/admin/swarm/swarm-voltron-mini-r1/logs")
        assert rl.status_code == 200
        assert "started on gpu 0" in "\n".join(rl.json()["lines"])

        # Usage endpoint calls _read_usage pinned to replica GPU
        fake_usage = {"pid": pid1, "ram": {"used_gib": 1.2, "processes": 1},
                      "vram": [{"gpu": "0", "process_gib": 6.3,
                                "card_used_gib": 19.3, "card_total_gib": 31.9}],
                      "vram_source": "rocm", "disk": {"artifacts": [], "mounts": [], "total_gib": 2.0},
                      "warnings": []}
        with patch("web.routes_procs._read_usage", AsyncMock(return_value=fake_usage)):
            ru = await c.get("/api/admin/swarm/swarm-voltron-mini-r1/usage")
        assert ru.status_code == 200
        assert ru.json()["swarm"] is True
        assert ru.json()["preset"] == "swarm-voltron-mini"
        assert ru.json()["vram"][0]["process_gib"] == 6.3

        # Unknown replica returns 404
        assert (await c.get("/api/admin/swarm/does-not-exist/logs")).status_code == 404


@pytest.mark.asyncio
async def test_swarm_stop_one_and_stop_all(web_app, web_client, tmp_path, spawned):
    from runtime import serving as S
    app = web_app()
    state_dir = _configure_swarm(app, tmp_path)
    pid0 = _plant_replica(
        state_dir, tmp_path, spawned,
        name="swarm-voltron-mini", gpu="1", port=19183)
    pid1 = _plant_replica(
        state_dir, tmp_path, spawned,
        name="swarm-voltron-mini-r1", gpu="0", port=19184)

    async with web_client(app) as c:
        # Stop one replica — the other keeps running
        r = await c.post("/api/admin/swarm/swarm-voltron-mini-r1/stop")
        assert r.status_code == 200
        assert r.json()["stopped"] == "swarm-voltron-mini-r1"
        deadline = time.time() + 3
        while S.pid_alive(pid1) and time.time() < deadline:  # noqa: ASYNC110
            await asyncio.sleep(0.1)
        assert not S.pid_alive(pid1)
        assert S.pid_alive(pid0)

        # Stop all remaining replicas
        r = await c.post("/api/admin/swarm/stop-all")
        assert r.status_code == 200
        assert r.json()["stopped"] == ["swarm-voltron-mini"]
        deadline = time.time() + 3
        while S.pid_alive(pid0) and time.time() < deadline:  # noqa: ASYNC110
            await asyncio.sleep(0.1)
        assert not S.pid_alive(pid0)
        assert (await c.get("/api/admin/swarm")).json()["replicas"] == []


@pytest.mark.asyncio
async def test_swarm_launch_endpoint(web_app, web_client, tmp_path):
    app = web_app()
    _configure_swarm(app, tmp_path)
    placement = {"preset": "swarm-voltron-mini", "idx": 0, "port": 19183,
                 "gpu": "1", "target": "local-preset-swarm-voltron-mini",
                 "est_vram_gib": 7.0}
    async with web_client(app) as c:
        # No headroom -> 409
        with patch("tools.model.catalog.plan_swarm_placements", AsyncMock(return_value=[])):
            r = await c.post("/api/admin/swarm/launch", json={})
        assert r.status_code == 409

        # Happy path -> 200
        with (patch("tools.model.catalog.plan_swarm_placements",
                    AsyncMock(return_value=[placement])),
              patch("tools.model.catalog.launch_swarm_replica",
                    AsyncMock(return_value=placement))):
            r = await c.post("/api/admin/swarm/launch", json={"preset": "swarm-voltron-mini"})
        assert r.status_code == 200
        assert r.json()["replica"]["port"] == 19183
        assert r.json()["replica"]["gpu"] == "1"
