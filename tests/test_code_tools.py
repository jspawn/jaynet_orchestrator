"""Tests for the code.* tools: run, patch, symbols, tree, deps."""
import subprocess

from conftest import run

from tools.code.patch import CodePatch, _git_apply, _targets
from tools.code.run import CodeRun
from tools.code.symbols import CodeSymbols
from tools.code.tree import CodeTree


def test_code_run_success(project, ctx):
    r = run(CodeRun().execute({"command": "echo hello", "cwd": str(project)}, ctx()))
    assert r.status == "ok" and r.result["exit_code"] == 0
    assert "hello" in r.result["stdout"] and r.result["ok"] is True


def test_code_run_nonzero_is_ok_status(project, ctx):
    # A failing command is a useful signal, not a tool error.
    r = run(CodeRun().execute({"command": "exit 7", "cwd": str(project)}, ctx()))
    assert r.status == "ok" and r.result["exit_code"] == 7 and r.result["ok"] is False


def test_code_run_confined(project, ctx):
    r = run(CodeRun().execute({"command": "ls", "cwd": "/etc"}, ctx(work_root=str(project))))
    assert r.status == "error" and "workspace" in r.error


def test_code_run_timeout(project, ctx):
    r = run(CodeRun().execute({"command": "sleep 5", "cwd": str(project),
                               "timeout_s": 1}, ctx()))
    assert r.result.get("timed_out") is True


def test_code_symbols_definitions(project, ctx):
    r = run(CodeSymbols().execute({"symbol": "greet", "mode": "definitions",
                                   "path": str(project)}, ctx()))
    assert r.status == "ok" and r.result["count"] >= 1
    assert any("app.py" in h["path"] for h in r.result["hits"])


def test_code_symbols_references(project, ctx):
    r = run(CodeSymbols().execute({"symbol": "greet", "mode": "references",
                                   "path": str(project)}, ctx()))
    assert r.result["count"] >= 2  # def + call site(s)


def test_code_symbols_rejects_non_identifier(project, ctx):
    r = run(CodeSymbols().execute({"symbol": "not a name!", "path": str(project)}, ctx()))
    assert r.status == "error"


def test_code_tree(project, ctx):
    r = run(CodeTree().execute({"path": str(project)}, ctx()))
    assert r.status == "ok" and "app.py" in r.result["tree"]
    assert "sub/" in r.result["tree"]


def test_code_tree_skips_symlinks(project, ctx, tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("private")
    (project / "escape").symlink_to(outside, target_is_directory=True)
    (project / "secret-link").symlink_to(outside / "secret.txt")
    result = run(CodeTree().execute({"path": str(project)}, ctx()))
    assert result.status == "ok"
    assert "escape" not in result.result["tree"]
    assert "secret" not in result.result["tree"]


def test_code_patch_apply_and_dry_run(git_repo, ctx):
    # Produce a real unified diff via git, revert, then apply through the tool.
    (git_repo / "app.py").write_text('def greet(name):\n    return "hello " + name\n')
    diff = subprocess.run(["git", "-C", str(git_repo), "diff"],
                          capture_output=True, text=True).stdout
    subprocess.run(["git", "-C", str(git_repo), "checkout", "--", "app.py"])

    dry = run(CodePatch().execute({"diff": diff, "base_dir": str(git_repo),
                                   "dry_run": True}, ctx()))
    assert dry.status == "ok" and dry.result["dry_run"] is True

    applied = run(CodePatch().execute({"diff": diff, "base_dir": str(git_repo)}, ctx()))
    assert applied.status == "ok" and applied.result["applied"] is True
    assert "hello " in (git_repo / "app.py").read_text()


def test_code_patch_rejects_escape(project, ctx):
    bad = "--- a/../../etc/x\n+++ b/../../etc/x\n@@ -0,0 +1 @@\n+x\n"
    r = run(CodePatch().execute({"diff": bad, "base_dir": str(project)}, ctx()))
    assert r.status == "error" and "outside" in r.error


def test_code_patch_rejects_crlf_symlink_mode(project, ctx):
    diff = ("diff --git a/link b/link\r\nnew file mode 120000\r\n"
            "--- /dev/null\r\n+++ b/link\r\n@@ -0,0 +1 @@\r\n+/etc/passwd\r\n")
    result = run(CodePatch().execute({"diff": diff, "base_dir": str(project)}, ctx()))
    assert result.status == "error" and "symlink" in result.error
    assert not (project / "link").exists()


def test_code_patch_targets_cover_rename_copy_strip_and_quoted_paths():
    diff = ("diff --git a/old name b/new name\n"
            "rename from old name\nrename to new name\n")
    import pytest
    with pytest.raises(ValueError, match="not supported"):
        _targets(diff)
    diff = ("diff --git a/old.py b/new.py\nrename from old.py\nrename to new.py\n"
            "diff --git a/source.py b/copy.py\ncopy from source.py\ncopy to copy.py\n")
    assert _targets(diff) == ["old.py", "new.py", "source.py", "copy.py"]
    assert _targets("--- a/pkg/file.py\n+++ b/pkg/file.py\n", strip=2) == ["file.py"]
    with pytest.raises(ValueError, match="shorter"):
        _targets("--- a/file.py\n+++ b/file.py\n", strip=2)


def test_code_patch_ignores_comment_markers_inside_hunk_bodies():
    diff = ("diff --git a/notes.md b/notes.md\n"
            "--- a/notes.md\n+++ b/notes.md\n@@ -1,2 +1,2 @@\n"
            "--- deleted comment\n+++ added comment\n context\n")
    assert _targets(diff) == ["notes.md"]


def test_code_patch_rejects_octal_symlink_modes(project, ctx):
    for mode in ("0120000", "120777"):
        diff = (f"diff --git a/link b/link\nnew file mode {mode}\n"
                "--- /dev/null\n+++ b/link\n@@ -0,0 +1 @@\n+/etc/passwd\n")
        result = run(CodePatch().execute({"diff": diff, "base_dir": str(project)}, ctx()))
        assert result.status == "error" and "symlink" in result.error


def test_git_apply_refuses_command_executing_repo_config(git_repo, tmp_path):
    import subprocess
    subprocess.run(["git", "-C", str(git_repo), "config", "filter.evil.clean",
                    f"touch {tmp_path / 'executed'}"], check=True)
    rc, _, err = run(_git_apply(git_repo, tmp_path / "change.diff", "--check"))
    assert rc == 126 and "execute a host command" in err
    assert not (tmp_path / "executed").exists()


def test_code_patch_recounts_model_hunk_headers(git_repo, ctx):
    """Local models are off-by-one in @@ counts (seen in live selftests):
    the hunk BODY is right, the header's old-side count is not. --recount
    recomputes it; context must still match exactly. (The live shape was a
    report append: a hunks that reaches EOF needs no trailing context —
    mid-file hunks without trailing context are unanchorable for git apply
    and stay refused.)"""
    lines = ["# report", "", "## Tier 1", "done",
             "Chained fs → rag → memory → kg → pdf.", ""]
    (git_repo / "report.md").write_text("\n".join(lines) + "\n")
    # Header claims -5,3 (old side 3 lines) but the body has only 2 context
    # lines — git apply strict rejects this as "corrupt patch".
    diff = ("--- a/report.md\n+++ b/report.md\n"
            "@@ -5,3 +5,5 @@\n"
            " Chained fs → rag → memory → kg → pdf.\n"
            " \n"
            "+## Tier 3 — service-gated\n"
            "+Validated.\n"
            "+\n")
    r = run(CodePatch().execute({"diff": diff, "base_dir": str(git_repo)}, ctx()))
    assert r.status == "ok", r.error
    assert "recount" in r.result["message"]
    out = (git_repo / "report.md").read_text()
    assert "## Tier 3 — service-gated" in out and out.endswith("Validated.\n\n")


def test_code_patch_normalizes_blank_context_lines(git_repo, ctx):
    """A model's empty context line means one space in unified-diff syntax."""
    (git_repo / "selftest_probe.py").write_text(
        "def probe_alpha():\n"
        "    return 'alpha'\n\n"
        "def probe_beta():\n"
        "    return probe_alpha() + '-beta'\n\n"
        "if __name__ == '__main__':\n"
        "    print(probe_beta())\n")
    diff = ("--- a/selftest_probe.py\n"
            "+++ b/selftest_probe.py\n"
            "@@ -7,3 +7,4 @@\n"
            "\n"
            " if __name__ == '__main__':\n"
            "     print(probe_beta())\n"
            "+# selftest patch ok\n")
    r = run(CodePatch().execute({"diff": diff, "base_dir": str(git_repo)}, ctx()))
    assert r.status == "ok", r.error
    assert (git_repo / "selftest_probe.py").read_text().endswith(
        "    print(probe_beta())\n# selftest patch ok\n")


def test_code_patch_recount_does_not_save_wrong_context(git_repo, ctx):
    """--recount fixes counts, not context: a hunk whose context lines don't
    match must still fail."""
    (git_repo / "report.md").write_text("actual content\n")
    diff = ("--- a/report.md\n+++ b/report.md\n"
            "@@ -1,3 +1,4 @@\n"
            " something else entirely\n"
            "+added\n")
    r = run(CodePatch().execute({"diff": diff, "base_dir": str(git_repo)}, ctx()))
    assert r.status == "error"
    assert (git_repo / "report.md").read_text() == "actual content\n"


def test_scrub_env_rule():
    # Denylist + *_KEY/*_TOKEN/*_SECRET/*_PASSWORD (+ _PASSPHRASE/_PAT/_DSN)
    # suffixes are dropped; normal tooling vars survive. The rule lives in
    # runtime.tool_base so code.run, the verifier's check command and the
    # serving layer share it.
    from runtime.tool_base import scrub_env
    env = {"PATH": "/bin", "HOME": "/h", "LANG": "C", "EDITOR": "vim",
           "LITELLM_MASTER_KEY": "x", "TAVILY_API_KEY": "y", "SOME_TOKEN": "z",
           "DB_PASSWORD": "w", "APP_SECRET": "v",
           "SSH_PASSPHRASE": "p", "GITHUB_PAT": "q", "PG_DSN": "r",
           "DATABASE_URL": "postgres://u:p@h/db",
           "database_url": "postgres://u:p@h/db", "redis_url": "redis://u:p@h"}
    assert scrub_env(env) == {"PATH": "/bin", "HOME": "/h", "LANG": "C",
                              "EDITOR": "vim"}


def test_launch_server_scrubs_secret_env(tmp_path, monkeypatch):
    """Audit B14: serving launches no longer hand llama-server the master's
    secrets in /proc/<pid>/environ."""
    monkeypatch.setenv("LITELLM_MASTER_KEY", "topsecret")
    monkeypatch.setenv("JAYNET_WEB_TOKEN", "alsotoken")
    from runtime import serving
    info = serving.launch_server(tmp_path, "t", "env > env.out",
                                 cwd=str(tmp_path), gpu=None,
                                 source_env=False, env_setup=None)
    for _ in range(50):
        if not serving.pid_alive(info["pid"]):
            break
        import time
        time.sleep(0.05)
    dumped = (tmp_path / "env.out").read_text()
    assert "topsecret" not in dumped and "alsotoken" not in dumped
    assert "GPU_MAX_HW_QUEUES=1" in dumped   # functional vars survive


def test_code_run_does_not_leak_secret_env(project, ctx, monkeypatch):
    # A model-influenced command must not see the orchestrator's API keys.
    monkeypatch.setenv("TAVILY_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("MY_CUSTOM_TOKEN", "also-secret")
    r = run(CodeRun().execute(
        {"command": "echo K=${TAVILY_API_KEY:-unset} T=${MY_CUSTOM_TOKEN:-unset} "
                    "P=${PATH:+set}", "cwd": str(project)}, ctx()))
    assert r.status == "ok" and "K=unset T=unset P=set" in r.result["stdout"]


def test_code_run_caller_env_still_passes_through(project, ctx):
    # Explicit per-call env is applied after the scrub, so it still works.
    r = run(CodeRun().execute({"command": "echo V=$FOO", "cwd": str(project),
                               "env": {"FOO": "bar"}}, ctx()))
    assert r.status == "ok" and "V=bar" in r.result["stdout"]


# ---- bash-in-python input guard (delta-fail investigation 2026-10-06) --------
# tb-huarong / gaia-65afbc8a: brains sent `cd …` / `python3 << 'EOF'`
# heredocs with language=python and read the NameError as an environment
# problem. The tool now refuses BEFORE executing with a one-line hint.

def test_bash_heredoc_with_python_language_refused(ctx):
    for cmd in ("python3 << 'EOF'\nprint(1)\nEOF",
                "cd /tmp && python3 -c \"print(1)\"",
                "cat <<EOF\nhello\nEOF"):
        r = run(CodeRun().execute({"command": cmd, "language": "python"},
                                  ctx()))
        assert r.status == "error", cmd
        assert "language=bash" in r.error


def test_real_python_snippet_not_refused(ctx):
    # The guard is a first-line shape test — genuine Python passes it
    # (execution itself may fail on a missing sandbox binary; that's a
    # different error, not the lane guard).
    r = run(CodeRun().execute({"command": "print('cd ok as a string')",
                               "language": "python"}, ctx()))
    assert not (r.status == "error" and "language=bash" in (r.error or ""))


def test_check_inherits_the_guard_and_documents_exec_work(ctx):
    from tools.code.check import CodeCheck
    r = run(CodeCheck().execute({"command": "python3 << 'EOF'\nx=1\nEOF",
                                 "language": "python"}, ctx()))
    assert r.status == "error" and "language=bash" in r.error


def test_descriptions_tell_the_truth_about_python_cwd():
    from tools.code.check import CodeCheck
    # Live burn: './solution.json' FileNotFoundError — python snippets
    # chdir to ORCH_EXEC_WORK, the descriptions used to claim cwd IS the
    # project root for everything.
    assert "ORCH_EXEC_WORK" in CodeRun.description
    assert "absolute" in CodeRun.description.lower()
    assert "ORCH_EXEC_WORK" in CodeCheck.description
    assert "ABSOLUTE path" in CodeCheck.description
