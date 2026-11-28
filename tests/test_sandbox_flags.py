"""Firejail compatibility regressions for real project/venv layouts."""
import os

from conftest import run

from tools.code.run import CodeRun
from tools.lint import run as lint
from tools.test.runner import _default_sandbox_prefix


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
