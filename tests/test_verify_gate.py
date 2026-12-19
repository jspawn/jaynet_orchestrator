"""Verifier-gated termination: a run with a `verify` check isn't done until the
check passes, and the agent can't edit the tests or fake a vacuous green."""
import asyncio
import tempfile
from pathlib import Path, PurePosixPath

import pytest

from runtime.loop import AgentRuntime

# _snapshot_protected is a staticmethod — grab the raw function. It lives on
# VerifyMixin (runtime/verify.py) since the loop split, so go through attribute
# lookup (which resolves inheritance), not AgentRuntime.__dict__.
_snap = AgentRuntime._snapshot_protected


async def _val(v):
    return v


class _Stub:
    _normalize_verify = AgentRuntime._normalize_verify
    _snapshot_protected = staticmethod(_snap)
    _verify = AgentRuntime._verify
    def __init__(self, cfg=None):
        self.config = cfg or {}


class _Ctx:
    config = {}


def _run(stub, spec, baseline, root):
    st = {"attempts": 0, "passed": False, "baseline": baseline}
    return asyncio.run(stub._verify(spec, st, _Ctx(), str(root)))


def _mktests(body="def test_ok(): assert 1"):
    root = Path(tempfile.mkdtemp())
    (root / "test_a.py").write_text(body)
    return root, ["**/test_*.py"]


# ---- normalization ----
def test_normalize_string_and_dict_and_empty():
    s = _Stub()
    spec = s._normalize_verify("pytest -q")
    assert spec["command"] == "pytest -q" and spec["max_checks"] == 4 and spec["timeout_s"] == 180
    assert "**/test_*.py" in spec["protect"]
    spec2 = s._normalize_verify({"command": "ruff check .", "max_checks": 2, "protect": ["x.py"]})
    assert spec2["max_checks"] == 2 and spec2["protect"] == ["x.py"]
    assert s._normalize_verify("") is None
    assert s._normalize_verify(None) is None
    assert s._normalize_verify({"command": "   "}) is None


def test_normalize_protect_coercion():
    """Models send protect in odd shapes — true ('yes, guard the tests'),
    a bare string, false. A bad shape must never weaken the tamper guard
    (live: protect: true crashed with TypeError: 'bool' is not iterable)."""
    s = _Stub()
    spec = s._normalize_verify({"command": "pytest -q", "protect": True})
    assert "**/test_*.py" in spec["protect"]          # the default set
    spec = s._normalize_verify({"command": "pytest -q", "protect": False})
    assert "**/test_*.py" in spec["protect"]          # false ≠ disable
    spec = s._normalize_verify({"command": "pytest -q", "protect": "x.py"})
    assert spec["protect"] == ["x.py"]                # bare string → one path


def test_normalize_uses_config_defaults():
    s = _Stub({"agent": {"verify": {"max_checks": 7, "timeout_s": 30}}})
    spec = s._normalize_verify("make test")
    assert spec["max_checks"] == 7 and spec["timeout_s"] == 30


# ---- snapshot ----
def test_snapshot_captures_only_tests_and_sees_change():
    root = Path(tempfile.mkdtemp())
    (root / "tests").mkdir()
    (root / "tests" / "test_a.py").write_text("def test_x(): assert 1")
    (root / "src.py").write_text("x = 1")
    pats = ["**/test_*.py", "**/tests/**/*.py", "**/conftest.py"]
    a = _snap(root, pats)
    assert "tests/test_a.py" in a and "src.py" not in a
    (root / "tests" / "test_a.py").write_text("def test_x(): assert 0")
    assert _snap(root, pats) != a


def test_snapshot_protects_test_helpers_without_ancestor_false_positives(tmp_path):
    root = tmp_path / "tests" / "workspace"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "helper.py").write_text("VALUE = 1")
    (root / "app.py").write_text("x = 1")
    (root / "broken.py").symlink_to(tmp_path / "missing")
    snap = _snap(root, ["**/tests/**/*.py", "**/*.py"])
    assert "tests/helper.py" in snap
    # An ancestor named tests must not make arbitrary workspace files match the
    # tests-only pattern on its own.
    only_tests = _snap(root, ["**/tests/**/*.py"])
    assert list(only_tests) == ["tests/helper.py"]


def test_baseline_check_tree_does_not_copy_escaping_symlinks(tmp_path, monkeypatch):
    from runtime.verify import baseline_check_tree, drop_baseline_tree
    work = tmp_path / "work"
    work.mkdir()
    (work / "check.sh").write_text("pytest -q\n")
    (work / "escape.sh").symlink_to(tmp_path / "secret.sh")

    async def fake_git(*args, **kwargs):
        return 0, "", ""

    monkeypatch.setattr("tools.git.status._git", fake_git)
    baseline = asyncio.run(baseline_check_tree(
        str(tmp_path), "HEAD", str(work), "bash check.sh bash escape.sh"))
    assert baseline is not None
    assert (Path(baseline) / "check.sh").read_text() == "pytest -q\n"
    assert not (Path(baseline) / "escape.sh").exists()
    asyncio.run(drop_baseline_tree(str(tmp_path), baseline))
    assert asyncio.run(baseline_check_tree(
        str(tmp_path), "HEAD", str(work), "bash 'unterminated")) is None


def test_legacy_protect_match_handles_zero_directory_globs():
    from runtime.verify import _legacy_protect_match
    assert _legacy_protect_match(PurePosixPath("test_a.py"), "**/test_*.py")
    assert _legacy_protect_match(
        PurePosixPath("tests/helper.py"), "**/tests/**/*.py")
    assert _legacy_protect_match(
        PurePosixPath("pkg/tests/helper.py"), "**/tests/**/*.py")
    assert not _legacy_protect_match(
        PurePosixPath("src/app.py"), "**/tests/**/*.py")


# ---- verdicts ----
def _spec(pats):
    return {"command": "pytest -q", "protect": pats, "max_checks": 4, "timeout_s": 30}


def test_pass_on_zero_exit_with_real_tests():
    root, pats = _mktests(); base = _snap(root, pats)
    s = _Stub(); s._run_verify_command = lambda *a, **k: _val((0, "== 3 passed in 0.1s =="))
    ok, rep = _run(s, _spec(pats), base, root)
    assert ok and "passed" in rep


def test_fail_on_nonzero_exit():
    root, pats = _mktests(); base = _snap(root, pats)
    s = _Stub(); s._run_verify_command = lambda *a, **k: _val((1, "1 failed, 2 passed"))
    ok, rep = _run(s, _spec(pats), base, root)
    assert not ok and "FAILED" in rep


def test_expected_nonzero_exit_allows_tdd_red_phase():
    """An explicit expected-red check is done on its documented failure code,
    not forced to implement until pytest goes green (code-feature-spec)."""
    s = _Stub()
    spec = s._normalize_verify({"command": "pytest -q", "expected_exit": 2})
    assert spec["expected_exit"] == 2
    assert s._normalize_verify("pytest -q")["expected_exit"] == 0
    root, pats = _mktests(); base = _snap(root, pats)
    s._run_verify_command = lambda *a, **k: _val((2, "ModuleNotFoundError"))
    ok, rep = _run(s, spec, base, root)
    assert ok and "expected exit 2" in rep

    s._run_verify_command = lambda *a, **k: _val((0, "1 passed"))
    ok, rep = _run(s, spec, base, root)
    assert not ok and "expected 2" in rep


def test_fail_on_test_tampering():
    root, pats = _mktests("def test(): assert real_impl()")
    base = _snap(root, pats)
    tf = root / "test_a.py"
    async def runner(cmd, cwd, to, ctx):
        tf.write_text("def test(): assert True")   # edit the test to force a green
        return (0, "1 passed")
    s = _Stub(); s._run_verify_command = runner
    ok, rep = _run(s, _spec(pats), base, root)
    assert not ok and "TAMPERING" in rep


def test_tamper_records_changed_files_in_state():
    """The caller-facing chain (j-space-loop live validation 2026-10-05,
    child unverified on an instructed test edit): WHICH protected files
    changed is recorded on the verify state, so the loop can surface it in
    the run's error/return dict — the delegate tool turns it into the
    allow_test_edits remedy for the calling brain."""
    root, pats = _mktests("def test(): assert real_impl()")
    base = _snap(root, pats)
    tf = root / "test_a.py"
    async def runner(cmd, cwd, to, ctx):
        tf.write_text("def test(): assert True")
        return (0, "1 passed")
    s = _Stub(); s._run_verify_command = runner
    st = {"attempts": 0, "passed": False, "baseline": base}
    ok, rep = asyncio.run(s._verify(_spec(pats), st, _Ctx(), str(root)))
    assert not ok and "TAMPERING" in rep
    assert st["tampered"] == ["test_a.py"]


def test_fail_on_vacuous_pass():
    root, pats = _mktests("x = 1")   # no tests collected
    base = _snap(root, pats)
    s = _Stub(); s._run_verify_command = lambda *a, **k: _val((0, "no tests ran in 0.01s"))
    ok, rep = _run(s, _spec(pats), base, root)
    assert not ok and "NO tests" in rep


def test_pass_when_agent_authored_new_tests():
    # The delegate flow: the agent WRITES its own tests, then implements against
    # them. A file newly CREATED under the protect globs is not tampering.
    root = Path(tempfile.mkdtemp())
    pats = ["**/test_*.py"]
    base = _snap(root, pats)                 # empty baseline: no tests at run start
    async def runner(cmd, cwd, to, ctx):
        (root / "test_new.py").write_text("def test_x(): assert 1")   # child authors tests
        return (0, "1 passed")
    s = _Stub(); s._run_verify_command = runner
    ok, rep = _run(s, _spec(pats), base, root)
    assert ok, rep


def test_fail_on_baseline_test_deleted():
    root, pats = _mktests()
    base = _snap(root, pats)
    async def runner(cmd, cwd, to, ctx):
        (root / "test_a.py").unlink()        # baseline test deleted mid-check
        return (0, "1 passed")
    s = _Stub(); s._run_verify_command = runner
    ok, rep = _run(s, _spec(pats), base, root)
    assert not ok and "TAMPERING" in rep


# ---- unprotect (caller-declared tamper exceptions) ----

def test_normalize_unprotect_shapes():
    """unprotect is list-shaped like protect, but a bad shape must never
    WIDEN the exception (the opposite failure direction): non-list/None →
    empty. A bare string means exactly that one path."""
    s = _Stub()
    spec = s._normalize_verify({"command": "pytest -q",
                                "unprotect": ["test_service.py"]})
    assert spec["unprotect"] == ["test_service.py"]
    assert s._normalize_verify("pytest -q")["unprotect"] == []
    assert s._normalize_verify(
        {"command": "pytest -q", "unprotect": True})["unprotect"] == []
    assert s._normalize_verify(
        {"command": "pytest -q", "unprotect": "t.py"})["unprotect"] == ["t.py"]
    s2 = _Stub({"agent": {"verify": {"unprotect": ["cfg_test.py"]}}})
    assert s2._normalize_verify("pytest -q")["unprotect"] == ["cfg_test.py"]


def _uspec(pats, unprotect):
    return {"command": "pytest -q", "protect": pats, "max_checks": 4,
            "timeout_s": 30, "unprotect": unprotect}


def test_unprotect_declared_test_edit_is_not_tampering():
    """The task says 'adjust the test to the new name': the caller declares
    the path, the child edits it, the verify gate passes on exit code alone."""
    root, pats = _mktests("def test(): assert TIMEOUT == 30")
    base = _snap(root, pats)
    tf = root / "test_a.py"
    async def runner(cmd, cwd, to, ctx):
        tf.write_text("def test(): assert TIMEOUT_S == 30")   # the required edit
        return (0, "1 passed")
    s = _Stub(); s._run_verify_command = runner
    ok, rep = _run(s, _uspec(pats, ["test_a.py"]), base, root)
    assert ok and "passed" in rep


def test_unprotect_never_widens():
    """A protected file NOT in the unprotect list still trips the tamper
    guard, even with another file declared."""
    root, pats = _mktests("def test(): assert real_impl()")
    (root / "test_b.py").write_text("def test_b(): assert real_impl()")
    base = _snap(root, pats)
    async def runner(cmd, cwd, to, ctx):
        (root / "test_b.py").write_text("def test_b(): assert True")  # undeclared
        return (0, "2 passed")
    s = _Stub(); s._run_verify_command = runner
    ok, rep = _run(s, _uspec(pats, ["test_a.py"]), base, root)
    assert not ok and "TAMPERING" in rep and "test_b.py" in rep


def test_unprotect_keeps_exit_code_and_vacuous_checks():
    """Declaring a path waives ONLY the tamper comparison: a red exit and a
    vacuous green still fail honestly."""
    root, pats = _mktests()
    base = _snap(root, pats)
    tf = root / "test_a.py"
    async def red(cmd, cwd, to, ctx):
        tf.write_text("def test(): assert TIMEOUT_S == 30")
        return (1, "1 failed")
    s = _Stub(); s._run_verify_command = red
    ok, rep = _run(s, _uspec(pats, ["test_a.py"]), base, root)
    assert not ok and "FAILED" in rep and "TAMPERING" not in rep
    async def vacuous(cmd, cwd, to, ctx):
        tf.write_text("x = 1")
        return (0, "no tests ran in 0.01s")
    s2 = _Stub(); s2._run_verify_command = vacuous
    ok, rep = _run(s2, _uspec(pats, ["test_a.py"]), base, root)
    assert not ok and "NO tests" in rep


# ---- unprotect path normalization + audit trail (config audit D4) ----

def test_unprotect_dot_slash_and_plain_spellings_both_match():
    """"./test_a.py" and "test_a.py" are the same snapshot key — a leading
    "./" must not silently keep protection on the intended file."""
    root, pats = _mktests("def test(): assert TIMEOUT == 30")
    base = _snap(root, pats)
    tf = root / "test_a.py"
    async def runner(cmd, cwd, to, ctx):
        tf.write_text("def test(): assert TIMEOUT_S == 30")
        return (0, "1 passed")
    s = _Stub(); s._run_verify_command = runner
    ok, rep = _run(s, _uspec(pats, ["./test_a.py"]), base, root)
    assert ok and "TAMPERING" not in rep


def test_unprotect_absolute_path_inside_root_matches():
    """An absolute declared path under the work root relativizes to the same
    snapshot key; outside the root it can never match (and says so)."""
    root, pats = _mktests("def test(): assert TIMEOUT == 30")
    base = _snap(root, pats)
    tf = root / "test_a.py"
    async def runner(cmd, cwd, to, ctx):
        tf.write_text("def test(): assert TIMEOUT_S == 30")
        return (0, "1 passed")
    s = _Stub(); s._run_verify_command = runner
    ok, rep = _run(s, _uspec(pats, [str(tf)]), base, root)
    assert ok and "TAMPERING" not in rep


def test_unprotect_unmatched_declared_path_is_diagnosed():
    """A declared path matching no protected file must say so in the report —
    protection still applies, and the brain sees WHY instead of dying as an
    unexplained 'verifier stuck'."""
    root, pats = _mktests("def test(): assert real_impl()")
    base = _snap(root, pats)
    tf = root / "test_a.py"
    async def runner(cmd, cwd, to, ctx):
        tf.write_text("def test(): assert True")   # the declared path was a typo
        return (0, "1 passed")
    s = _Stub(); s._run_verify_command = runner
    ok, rep = _run(s, _uspec(pats, ["test_servce.py"]), base, root)
    assert not ok and "TAMPERING" in rep
    assert "matched NO protected file" in rep and "test_servce.py" in rep


def test_unprotect_waiver_leaves_a_visible_record():
    """A run that went green with tamper protection lifted is indistinguishable
    from a clean one unless the waiver is recorded — the report (which rides
    the emitted verify event) names the exempted files, and the verify state
    carries them for programmatic consumers."""
    root, pats = _mktests("def test(): assert TIMEOUT == 30")
    base = _snap(root, pats)
    tf = root / "test_a.py"
    async def runner(cmd, cwd, to, ctx):
        tf.write_text("def test(): assert TIMEOUT_S == 30")
        return (0, "1 passed")
    s = _Stub(); s._run_verify_command = runner
    st = {"attempts": 0, "passed": False, "baseline": base}
    ok, rep = asyncio.run(
        s._verify(_uspec(pats, ["test_a.py"]), st, _Ctx(), str(root)))
    assert ok
    assert "tamper waiver" in rep and "test_a.py" in rep
    assert st["unprotect_applied"] == ["test_a.py"]
    assert st["unprotect_unmatched"] == []


@pytest.mark.asyncio
async def test_verifier_default_policy(tmp_path, monkeypatch):
    monkeypatch.setattr("runtime.sandbox_limits._user_scopes", lambda: False)
    from runtime import verify
    seen = []

    async def record(argv, **kwargs):
        seen.extend(argv)
        return 0, b"", b""

    monkeypatch.setattr(verify, "proc_run", record)
    monkeypatch.setattr(verify, "sandbox_missing", lambda prefix: None)
    assert await verify.run_check("true", tmp_path, 10, {}) == (0, "")
    assert {"--read-only=/", f"--read-write={tmp_path}", "--net=none",
            "--noprofile", "--rlimit-nproc=256"} <= set(seen)


# ---- verifier env scrubbing & fail-closed sandbox -------------------------

def test_verify_command_env_scrubbing_and_sandbox_gate(monkeypatch, tmp_path):
    class _VStub:
        _run_verify_command = AgentRuntime._run_verify_command

    class _BareCtx:
        config = {"tools": {"code": {"run": {"sandbox_prefix": []}}}}

    monkeypatch.setenv("LITELLM_MASTER_KEY", "sk-should-not-leak")
    monkeypatch.setenv("MY_VERIFY_TOKEN", "also-secret")
    cmd = "echo K=${LITELLM_MASTER_KEY:-unset} T=${MY_VERIFY_TOKEN:-unset} P=${PATH:+set}"
    code, out = asyncio.run(_VStub()._run_verify_command(cmd, tmp_path, 30, _BareCtx()))
    assert code == 0 and "K=unset T=unset P=set" in out

    class _EnvCtx:
        config = {"tools": {"code": {"run": {"sandbox_prefix": [],
                                             "default_env": {"VERIFY_FLAG": "on"}}}}}
    code, out = asyncio.run(
        _VStub()._run_verify_command("echo F=$VERIFY_FLAG", tmp_path, 30, _EnvCtx()))
    assert code == 0 and "F=on" in out

    monkeypatch.setattr("shutil.which", lambda b: None)

    class _DefCtx:
        config = {"tools": {"code": {"run": {}}}}

    code, out = asyncio.run(_VStub()._run_verify_command("echo hi", tmp_path, 30, _DefCtx()))
    assert code == 126 and "sandbox" in out and "firejail" in out
    code2, out2 = asyncio.run(_VStub()._run_verify_command("echo hi", tmp_path, 30, _BareCtx()))
    assert code2 == 0 and "hi" in out2


# ---- loop-level verify.unprotect tamper waiver ----------------------------

def _run_unprotect_child(tmp_path, verify):
    import json

    from runtime.selector import ToolSelector
    from runtime.tool_base import ToolResult

    class _RealWrite:
        private = False
        name = "fs.write"
        def needs_confirmation(self, args, ctx): return False
        def to_openai_schema(self):
            return {"type": "function", "function": {"name": self.name, "description": "", "parameters": {}}}
        async def execute(self, args, ctx):
            p = Path(ctx.work_root) / args["path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(args["content"])
            return ToolResult(status="ok", result={"path": args["path"]})

    class _Reg:
        def __init__(self): self._tools = {"fs.write": _RealWrite()}
        def all(self): return list(self._tools.values())
        def get(self, name): return self._tools.get(name)
        def openai_schemas(self, allowed=None):
            return [t.to_openai_schema() for n, t in self._tools.items()
                    if allowed is None or n in allowed]

    class _Trace:
        def start_run(self, *a, **k): pass
        def log(self, *a, **k): pass
        def finish_run(self, *a, **k): pass

    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "test_service.py").write_text("def test_svc(): assert TIMEOUT == 30")
    rt = AgentRuntime.__new__(AgentRuntime)
    rt.config = {
        "orchestrator": {"model": "local-orchestrator", "litellm_base": "http://x:4000"},
        "budgets": {"max_iterations": 8, "max_wall_clock_s": 60.0,
                    "max_cost_usd": 1.0, "max_total_tokens": 100000},
        "privacy": {"remote_llm_tools": []},
        "tools": {"code": {"run": {"sandbox_prefix": []}}},
    }
    rt.registry = _Reg()
    rt.selector = ToolSelector(rt.registry, rt.config)
    rt.trace = _Trace()
    rt.system_prompt = "test"
    rt.skill_catalog = ""
    rt.litellm_base = "http://x:4000"
    rt.model = "local-orchestrator"
    rt.cost_table = {}
    rt.brain_info = {}
    rt.vision_enabled = False
    rt._local_concurrency = {}
    rt._local_aliases = frozenset()
    rt._model_sems = {}
    rt._poll_safe = set()
    turns = [
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "fs.write",
                                      "arguments": json.dumps({
                                          "path": "test_service.py",
                                          "content": "def test_svc(): assert TIMEOUT_S == 30"})}}]},
        {"role": "assistant", "content": "renamed, test adjusted"},
    ]

    async def fake_turn(messages, tools_schema, model=None, think=True, sampling=None):
        return {"message": turns.pop(0), "usage": {}}
    rt._model_turn = fake_turn
    return asyncio.run(rt.run("rename the setting and adjust the test",
                              work_root=str(tmp_path), verify=verify))


def test_loop_verify_unprotect_declared_undeclared_and_narrow(tmp_path):
    out_ok = _run_unprotect_child(tmp_path / "ok", {"command": "true", "max_checks": 1,
                                                    "unprotect": ["test_service.py"]})
    assert out_ok["status"] == "ok" and out_ok["verified"] is True
    assert "TAMPERING" not in out_ok["answer"] and out_ok["verify_tampered"] is None

    out_bad = _run_unprotect_child(tmp_path / "bad", {"command": "true", "max_checks": 1})
    assert out_bad["status"] == "unverified" and out_bad["verified"] is False
    assert "VERIFIER TAMPERING" in out_bad["answer"]
    assert out_bad["verify_tampered"] == ["test_service.py"]
    assert "test_service.py" in out_bad["error"] and "undeclared" in out_bad["error"]

    out_other = _run_unprotect_child(tmp_path / "other", {"command": "true", "max_checks": 1,
                                                          "unprotect": ["test_other.py"]})
    assert out_other["status"] == "unverified" and "VERIFIER TAMPERING" in out_other["answer"]
    assert out_other["verify_tampered"] == ["test_service.py"]


@pytest.mark.asyncio
async def test_verifier_scoped_limit_preserves_sandbox(tmp_path, monkeypatch):
    from runtime import verify
    calls = []

    async def record(argv, **kwargs):
        calls.append(argv)
        return 0, b"", b""

    monkeypatch.setattr("runtime.sandbox_limits._user_scopes", lambda: True)
    monkeypatch.setattr(verify, "proc_run", record)
    monkeypatch.setattr(verify, "sandbox_missing", lambda prefix: prefix[0])
    command = 'echo "$HOME"'
    assert (await verify.run_check(command, tmp_path, 10, {}))[0] == 126
    assert not calls
    monkeypatch.setattr(verify, "sandbox_missing", lambda prefix: None)
    await verify.run_check(command, tmp_path, 10, {})
    argv = calls.pop()
    assert argv[0] == "/usr/bin/systemd-run"
    assert {"--scope", "--property=TasksMax=256", "--expand-environment=no"} <= set(argv)
    assert "--rlimit-nproc=256" not in argv
    assert {"--net=none", "--read-only=/"} <= set(argv[argv.index("firejail"):])
    assert argv[-3:] == ["bash", "-c", command]
    for prefix in ([], ["custom"]):
        config = {"tools": {"code": {"run": {"sandbox_prefix": prefix}}}}
        await verify.run_check(command, tmp_path, 10, config)
        assert calls.pop() == prefix + ["bash", "-c", command]
