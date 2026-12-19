"""Firejail sandbox flags for linters, code.run, and test.run quick-path."""
import asyncio
import os
import shutil

from conftest import run

from tools.code.run import CodeRun
from tools.lint import run as lint
from tools.test.runner import TestRun, _default_sandbox_prefix

# ---- firejail compatibility for real project/venv layouts -----------------

def test_node_linter_keeps_home_venv_and_has_no_v8_address_cap(tmp_path, monkeypatch):
    home = tmp_path / "home"
    workspace = home / "project"
    binary = home / ".local" / "bin" / "eslint"
    workspace.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(lint.shutil, "which",
                        lambda name: str(binary) if name == "eslint" else "/usr/bin/firejail")
    captured = {}

    async def fake_run(argv, **kwargs):
        captured["argv"] = argv
        return 0, b"", b""

    monkeypatch.setattr(lint, "proc_run", fake_run)
    assert run(lint._run(["eslint", "src"], workspace, 120))[0] == 0
    argv = captured["argv"]
    assert "--private" not in argv
    assert f"--whitelist={workspace}" in argv
    assert f"--whitelist={home / '.local'}" in argv
    assert not any(arg.startswith("--rlimit-as=") for arg in argv)
    assert f"--rlimit-cpu={120 * (os.cpu_count() or 1)}" in argv


def test_python_sandbox_retains_home_interpreter(tmp_path, monkeypatch):
    home = tmp_path / "home"
    workspace = home / "project"
    python = home / ".venv" / "bin" / "python"
    workspace.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("tools.code.run.shutil.which", lambda name: "/usr/bin/firejail")
    argv = CodeRun()._build_python_cmd(
        "script.py", "firejail", workspace, None, str(python), 1024,
        cpu_seconds=90)
    assert "--private" not in argv
    assert f"--whitelist={home / '.venv'}" in argv
    assert f"--rlimit-cpu={90 * (os.cpu_count() or 1)}" in argv


def test_system_bin_linter_never_whitelists_root(tmp_path, monkeypatch):
    monkeypatch.setattr(lint.shutil, "which",
                        lambda name: "/bin/eslint" if name == "eslint" else "/usr/bin/firejail")

    async def fake_run(argv, **kwargs):
        fake_run.argv = argv
        return 0, b"", b""

    monkeypatch.setattr(lint, "proc_run", fake_run)
    run(lint._run(["eslint", "src"], tmp_path, 10))
    assert "--whitelist=/" not in fake_run.argv


def test_python_home_artifact_paths_disable_private_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    workdir = tmp_path / "work"
    exec_work = home / "workspace"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("tools.code.run.shutil.which", lambda name: "/usr/bin/firejail")
    argv = CodeRun()._build_python_cmd(
        "script.py", "firejail", workdir, None, "/usr/bin/python", 1024,
        exec_work=exec_work)
    assert "--private" not in argv


def test_test_sandbox_whitelists_project_and_venv(tmp_path, monkeypatch):
    home = tmp_path / "home"
    workdir = home / "runs" / "quick"
    project = home / "project"
    python = home / ".venv" / "bin" / "python"
    monkeypatch.setenv("HOME", str(home))
    argv = _default_sandbox_prefix(
        workdir, project_root=project, python=python, timeout_s=30)
    assert "--private" not in argv
    assert "--read-only=/" in argv
    assert f"--whitelist={project}" in argv
    assert f"--whitelist={home / '.venv'}" in argv
    assert f"--read-write={workdir}" in argv


# ---- test.run quick-path sandbox defaults ---------------------------------

class _FakeProc:
    def __init__(self):
        self.returncode = 0
        self.pid = 1

    async def communicate(self):
        return b"1 passed in 0.01s\n", b""

    async def wait(self):
        return 0


def _run_test_tool(ctx, monkeypatch, tmp_path, test_cfg, which):
    recorded = {}

    async def fake_exec(*argv, **kw):
        recorded["argv"] = list(argv)
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(shutil, "which", which)
    cfg = {"tools": {"test": {"workdir_root": str(tmp_path), **test_cfg}}}
    res = asyncio.run(TestRun().execute(
        {"test": "def test_ok(): pass"}, ctx(config=cfg)))
    return res, recorded["argv"]


def test_default_prefix_is_firejail_and_keeps_network(ctx, monkeypatch, tmp_path):
    monkeypatch.setattr("runtime.sandbox_limits._user_scopes", lambda: False)
    res, argv = _run_test_tool(ctx, monkeypatch, tmp_path, {},
                               lambda name: f"/usr/bin/{name}")
    assert res.status == "ok"
    assert argv[0] == "firejail"
    assert "--private-tmp" in argv
    assert "--net=none" not in argv
    assert any(a.startswith("--whitelist=") for a in argv)
    assert argv[-3:-1] == ["bash", "-lc"]
    assert "sandbox_warning" not in res.result


def test_missing_firejail_degrades_with_warning(ctx, monkeypatch, tmp_path):
    res, argv = _run_test_tool(ctx, monkeypatch, tmp_path, {}, lambda name: None)
    assert res.status == "ok"
    assert argv[0] == "bash"
    assert "firejail" in res.result["sandbox_warning"]


def test_explicit_empty_prefix_opts_out(ctx, monkeypatch, tmp_path):
    res, argv = _run_test_tool(ctx, monkeypatch, tmp_path, {"sandbox_prefix": []},
                               lambda name: f"/usr/bin/{name}")
    assert res.status == "ok"
    assert argv[0] == "bash"
    assert "sandbox_warning" not in res.result


def test_custom_prefix_honored(ctx, monkeypatch, tmp_path):
    res, argv = _run_test_tool(ctx, monkeypatch, tmp_path,
                               {"sandbox_prefix": ["bwrap", "--unshare-net"]},
                               lambda name: f"/usr/bin/{name}")
    assert res.status == "ok"
    assert argv[:2] == ["bwrap", "--unshare-net"]


def test_relative_python_anchors_to_jaynet_home(ctx, monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setattr("runtime.paths.HOME", home)
    res, argv = _run_test_tool(ctx, monkeypatch, tmp_path, {"python": ".venv/bin/python"},
                               lambda name: f"/usr/bin/{name}")
    assert res.status == "ok"
    assert argv[-1].startswith(str(home / ".venv/bin/python") + " ")
