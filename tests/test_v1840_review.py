"""Regression checks for the three-project review."""

import asyncio
import sys

import pytest

from plugins.graphify.runner import graph_root
from runtime import proc
from runtime.launch_argv import parse_conf
from runtime.loop import _can_run_parallel
from runtime.preset_store import catalog_preset
from runtime.user_library import atomic_write_text
from tools.ops.run import _validate
from web import projects
from web.scheduler_runtime import _run_outcome, _tighter_budget


@pytest.mark.asyncio
async def test_project_binding_fails_closed(web_app, web_client):
    async with web_client(web_app()) as client:
        for route in ["/api/v1/runs", "/api/chat"]:
            for pid in ("../other", "/outside", "missing"):
                response = await client.post(route, json={"message": "hello", "project_id": pid})
                assert response.status_code == 404


def test_owner_and_graph_confined(tmp_path):
    project = tmp_path / "owner" / "name"
    project.mkdir(parents=True)
    (project / "graphify-out").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        graph_root(tmp_path, "owner", "name")
    with pytest.raises(ValueError):
        projects.files_root(tmp_path, "owner", "..")


def test_preset_identity_and_quotes(tmp_path, monkeypatch):
    conf = tmp_path / "a.conf"
    monkeypatch.setenv("ORCH_MODELS", "/models")
    conf.write_text('MODEL_PATH="$ORCH_MODELS/file with spaces"')
    assert parse_conf(str(conf))["MODEL_PATH"] == "/models/file with spaces"
    cfg = {"models": {"presets": {"a": {"preset": str(conf)}}}}
    assert catalog_preset(cfg, str(conf)) == "a"
    assert catalog_preset(cfg, "a") == "a"


def test_private_writes_and_vision_serialization(tmp_path):
    f = tmp_path / "server.json"
    atomic_write_text(f, "new")
    assert f.stat().st_mode & 0o777 == 0o600
    assert not _can_run_parallel(
        True, [{"name": "llm.call", "args": {"images": ["a"]}}, {"name": "fs.read"}]
    )


def test_schedule_budget_and_usage():
    for key in ("max_cost_usd", "max_iterations", "max_wall_clock_s", "max_total_tokens"):
        assert _tighter_budget(key, 0, 12) == _tighter_budget(key, 12, 0) == 12
    assert _run_outcome({"budget": {"tokens": {"total": 123}}})[-1] == 123


def test_ops_routes():
    assert _validate("curl example.invalid", {"curl"}, True)[1]
    argv, err = _validate("curl -fsS --url localhost:4000/health", {"curl"}, True)
    assert not err and argv[1:5] == ["-q", "--noproxy", "*", "--globoff"]
    for option in (
        "--resolve",
        "--connect-to",
        "--config",
        "-x",
        "-K",
        "--doh-url",
        "sftp://localhost",
    ):
        assert _validate(f"curl {option} localhost", {"curl"}, True)[1]


@pytest.mark.asyncio
async def test_timeout_keeps_first_bytes():
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; print('output',flush=True); time.sleep(10)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    out, _, expired = await proc.communicate_capped(child, timeout=1, cap=3, keep_tail=False)
    assert expired and out == b"out"
