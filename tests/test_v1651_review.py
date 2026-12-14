"""Contracts for the v1.65.1 review, using isolated stores and fake services."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from runtime import preset_store, verify
from runtime.eval_runner import _run_checker
from runtime.loop import AgentRuntime, _setup_scratch, _subcall_grant_provider
from runtime.tool_base import ToolContext, ToolResult
from runtime.workspace_io import replace_regular
from tools.git.status import _check_metadata
from tools.llm.cloud_models import CallCloudLLM
from tools.procedure.procedure import ProcedureRun
from tools.web.request import WebRequest
from web.auth import UserStore
from web.goals import _run_check
from web.routes_run import _publish_with_notice


@pytest.mark.asyncio
async def test_verifier_default_policy(tmp_path, monkeypatch):
    seen = []

    async def record(argv, **kwargs):
        seen.extend(argv)
        return 0, b"", b""

    monkeypatch.setattr(verify, "proc_run", record)
    monkeypatch.setattr(verify, "sandbox_missing", lambda prefix: None)
    assert await verify.run_check("true", tmp_path, 10, {}) == (0, "")
    assert {"--read-only=/", f"--read-write={tmp_path}", "--net=none",
            "--noprofile", "--rlimit-nproc=256"} <= set(seen)


def test_checker_interpreter_isolated(tmp_path):
    assert not _run_checker("import sys; assert sys.flags.isolated", tmp_path, [])


def test_git_metadata_and_workspace_files(tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    marker = workspace / ".git"
    marker.write_text("gitdir: ../")
    with pytest.raises(PermissionError):
        _check_metadata(workspace, [workspace])
    state = workspace / "state.md"
    state.symlink_to(marker)
    assert AgentRuntime._read_state_file(workspace) == ("", False)
    with pytest.raises(PermissionError):
        replace_regular(state, b"new")
    assert marker.read_text() == "gitdir: ../"


@pytest.mark.parametrize("key", [".", ".."])
def test_scratch_is_a_separate_child(tmp_path, key):
    scratch, _ = _setup_scratch(str(tmp_path), key, "r1", 0)
    assert scratch.parent == tmp_path / ".tmp" / "scratch"


@pytest.mark.asyncio
async def test_invalid_procedure_metadata(tmp_path):
    base = tmp_path / "procedures"
    base.mkdir()
    (base / "example.json").write_text('{"language":"unknown"}')
    ctx = ToolContext(request_id="r", config={}, budget=None, work_root=str(tmp_path))
    result = await ProcedureRun().execute({"name": "example"}, ctx)
    assert result.status == "error" and "language" in result.error


def test_local_images_and_web_saves():
    ctx = ToolContext(request_id="r", config={}, budget=None)
    result = ToolResult(status="ok", result={"text": "ok"})
    assert CallCloudLLM().result_is_private(result, {"images": ["page.png"]}, ctx)
    assert WebRequest().needs_confirmation({"method": "GET", "save_path": "file"}, ctx)


def test_portable_preset_and_replica():
    conf = "SERVER=saber\nSABER_BIN=local\nDEVICE_ENV=local\nCTX_SIZE=1024\n"
    assert preset_store.portable_conf(conf) == "CTX_SIZE=1024\n"
    cfg = {"models": {"presets": {"demo": {"caps": {"vision": True}}}}}
    assert preset_store.vision_for_alias(cfg, "local-preset-demo-r1")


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
async def test_goal_checks_current_role():
    deps = SimpleNamespace(users={"alice": {"is_admin": False}})
    ok, message = await _run_check(deps, {"check": "true"}, "alice", {})
    assert not ok and "administrator" in message


@pytest.mark.asyncio
async def test_notice_replay_sequence():
    events = []

    async def publish(key, event):
        events.append(event)

    notice = {"text": "using default", "sent": False}
    bus = SimpleNamespace(publish=publish)
    for seq, kind in enumerate(("run_start", "model_turn", "run_finish"), 1):
        await _publish_with_notice(bus, "r", {"seq": seq, "type": kind}, notice)
    assert [e["seq"] for e in events] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_parallel_subcall_grants_wait_for_one_server(monkeypatch):
    started = []
    rs = SimpleNamespace(subcall_server=None)

    class Server:
        def __init__(self, runtime):
            self.ready = False

        async def start(self):
            started.append(self)
            await asyncio.sleep(0)
            self.ready = True

        def mint_grant(self):
            assert self.ready
            return object()

    monkeypatch.setattr("runtime.subcall.SubcallServer", Server)
    provider = _subcall_grant_provider(None, rs)
    first, second = await asyncio.gather(provider({}), provider({}))
    assert first is not second
    assert started == [rs.subcall_server]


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
