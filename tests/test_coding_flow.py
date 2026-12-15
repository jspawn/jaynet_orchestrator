"""Coding-flow upgrades: repo map / project instructions (context_pack), the
verify baseline pre-run ("not worse" acceptance), specialist.delegate's isolated
worktree mode, the architect's per-unit mechanical verify, and the spawn
work_root confinement guard."""
import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from runtime.context_pack import (
    _MAX_FILES,
    coding_context,
    manifest_digest,
    project_instructions,
    repo_map,
    root_docs,
)
from runtime.loop import AgentRuntime
from runtime.selector import ToolSelector
from runtime.tool_base import ToolContext, ToolResult
from runtime.verify import VerifyMixin, _verify_sig
from tools.agent.architect import Architect
from tools.specialist.delegate import (
    SpecialistDelegate,
    _default_tools_for,
    _make_worktree,
    _worktree_report,
)

# Loop-driving scaffolding copied from test_loop_regressions (convention:
# helpers are copied, not shared across test files).
CFG = {
    "orchestrator": {"model": "local-orchestrator", "litellm_base": "http://x:4000"},
    "budgets": {"max_iterations": 8, "max_wall_clock_s": 60.0,
                "max_cost_usd": 1.0, "max_total_tokens": 100000},
    "privacy": {"remote_llm_tools": []},
}


class _StubTool:
    private = False

    def __init__(self, name):
        self.name = name

    def needs_confirmation(self, args, ctx):
        return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}


class _Registry:
    def __init__(self, names, real=None):
        self._tools = {n: _StubTool(n) for n in names}
        self._tools.update(real or {})

    def all(self):
        return list(self._tools.values())

    def get(self, name):
        return self._tools.get(name)

    def openai_schemas(self, allowed=None):
        return [t.to_openai_schema() for n, t in self._tools.items()
                if allowed is None or n in allowed]


class _Trace:
    def start_run(self, *a, **k): pass
    def log(self, *a, **k): pass
    def finish_run(self, *a, **k): pass


def _tc(name, arguments):
    """One assistant message carrying a single tool call."""
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": "c1", "type": "function",
                            "function": {"name": name, "arguments": arguments}}]}


def _final(text="done"):
    return {"role": "assistant", "content": text}


def _runtime(registry, script):
    """A drivable AgentRuntime: real loop, fake model. `script` is the list of
    assistant messages the fake _model_turn returns in order. Returns
    (runtime, seen) — seen collects the message lists each model turn got."""
    rt = AgentRuntime.__new__(AgentRuntime)
    rt.config = dict(CFG)
    rt.registry = registry
    rt.selector = ToolSelector(registry, rt.config)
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
    turns = list(script)
    seen = []

    async def fake_turn(messages, tools_schema, model=None, think=True, sampling=None):
        seen.append(messages)
        return {"message": turns.pop(0), "usage": {}}
    rt._model_turn = fake_turn
    return rt, seen


# ---- context_pack ----

def _mk_repo(tmp: Path) -> Path:
    (tmp / "app.py").write_text(
        "import os\nfrom pathlib import Path\n\n"
        "class App:\n    pass\n\ndef main():\n    pass\n")
    (tmp / "util.py").write_text("def util_fn():\n    pass\n")
    (tmp / ".venv").mkdir(exist_ok=True)
    (tmp / ".venv" / "skip.py").write_text("def hidden(): pass")
    (tmp / "notes.txt").write_text("not code")
    return tmp


def test_coding_tools_are_focused_but_expandable():
    tools = _default_tools_for("coding")
    assert {"fs.find", "tools.load", "fs.edit", "code.run"} <= set(tools)
    assert len(tools) <= 16
    assert "code.patch" not in tools and "git.commit" not in tools
    assert "web.search" not in tools


def test_repo_map_lines_symbols_and_skip_dirs(tmp_path):
    out = repo_map(_mk_repo(tmp_path))
    assert "app.py: L4 class App | L7 def main()" in out and "⟵ os, Path" in out
    assert "util.py: L1 def util_fn()" in out
    assert "skip.py" not in out and "notes.txt" not in out


def test_repo_map_budget_truncates_with_note(tmp_path):
    for i in range(40):
        (tmp_path / f"mod{i:02d}.py").write_text(f"def f{i}():\n    pass\n")
    out = repo_map(tmp_path, max_chars=300)
    assert "omitted" in out and len(out) < 400


def test_repo_map_cached_and_empty_root(tmp_path):
    assert repo_map(tmp_path / "nope") == ""
    a = repo_map(_mk_repo(tmp_path))
    assert repo_map(tmp_path) == a            # same fingerprint → cache hit


def test_repo_map_file_cap_counts_remainder(tmp_path):
    """Audit R1: past _MAX_FILES the loop must STOP appending (and reading)
    and the omitted note must name the true remainder."""
    for i in range(_MAX_FILES + 15):
        (tmp_path / f"m{i:04d}.py").write_text(f"def f{i}():\n    pass\n")
    out = repo_map(tmp_path, max_chars=10**9)
    entries = [l for l in out.splitlines() if not l.startswith("…")]
    assert len(entries) == _MAX_FILES
    assert "… (15 more files omitted" in out


def test_repo_map_python_ast_includes_class_method_signatures(tmp_path):
    (tmp_path / "pricing.py").write_text(
        "class PriceCalc:\n"
        "    def calc(self, items, tax=0.1):\n        return items\n\n"
        "def apply_discount(total, code):\n    return total\n")
    out = repo_map(tmp_path)
    assert "L1 class PriceCalc" in out
    assert "L2 def PriceCalc.calc(self, items, tax=0.1)" in out
    assert "L5 def apply_discount(total, code)" in out


def test_manifest_digest_summarizes_build_and_test_commands(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nrequires-python = ">=3.11"\ndependencies = ["httpx"]\n'
        '[project.scripts]\njaynet = "web.server:main"\n[tool.pytest]\n')
    (tmp_path / "package.json").write_text(json.dumps({
        "scripts": {"test": "pytest -q", "lint": "ruff check ."},
        "engines": {"node": ">=22"}}))
    (tmp_path / "Makefile").write_text("test:\n\tpytest -q\nlint:\n\truff check .\n")
    out = manifest_digest(tmp_path)
    assert "Python: >=3.11" in out and "entry points: jaynet" in out
    assert "test=pytest -q" in out and "node >=22" in out
    assert "targets: test, lint" in out
    assert "PROJECT MANIFESTS" in coding_context(tmp_path, {})
    assert manifest_digest(tmp_path, 0) == ""


def test_repo_map_broken_python_uses_regex_and_skips_private_methods(tmp_path):
    (tmp_path / "broken.py").write_text("def broken(:\nclass Visible:\n    pass\n")
    assert "L2 Visible" in repo_map(tmp_path)
    (tmp_path / "private.py").write_text(
        "class _Internal:\n    def public_but_internal(self):\n        pass\n")
    assert "public_but_internal" not in repo_map(tmp_path)


def test_manifest_digest_handles_bad_shapes_and_skips_symlinks(tmp_path):
    (tmp_path / "package.json").write_text("[]")
    (tmp_path / "pyproject.toml").write_bytes(b"\xff\xfe")
    (tmp_path / "Makefile").write_text("CC := gcc\ntest:\n\tpytest -q\n")
    out = manifest_digest(tmp_path)
    assert "targets: test" in out and "CC" not in out
    (tmp_path / "README.md").symlink_to(tmp_path / "package.json")
    assert root_docs(tmp_path) == ""
    (tmp_path / "linked.py").symlink_to(tmp_path / "private.py")
    assert "linked.py" not in repo_map(tmp_path)


def test_project_instructions_precedence(tmp_path):
    assert project_instructions(tmp_path) == ""
    (tmp_path / "CLAUDE.md").write_text("claude rules")
    assert "CLAUDE.md" in project_instructions(tmp_path)
    (tmp_path / "AGENTS.md").write_text("agents rules")
    assert "AGENTS.md" in project_instructions(tmp_path)   # earlier in the list
    (tmp_path / "JAYNET.md").write_text("jaynet rules")
    assert "JAYNET.md" in project_instructions(tmp_path)


def test_coding_context_combines_and_disable(tmp_path):
    _mk_repo(tmp_path)
    (tmp_path / "AGENTS.md").write_text("run pytest first")
    out = coding_context(str(tmp_path), {})
    assert "REPO MAP" in out and "PROJECT INSTRUCTIONS" in out
    no_map = coding_context(str(tmp_path),
                            {"tools": {"code": {"repomap": {"enabled": False}}}})
    assert "REPO MAP" not in no_map and "PROJECT INSTRUCTIONS" in no_map
    assert coding_context(None, {}) == ""


def test_root_docs_readme_first_and_capped(tmp_path):
    """The documented contract must reach coding children (the repo map is
    code-only — code-spec-conflict-trap failed 3× because the specialist
    never saw the README its delegate task contradicted)."""
    assert root_docs(tmp_path) == ""                      # no docs
    assert root_docs(tmp_path / "nope") == ""             # not a dir
    (tmp_path / "README.md").write_text("# Spec\n10% off for qty>=10")
    (tmp_path / "SPEC.txt").write_text("spec body")
    (tmp_path / "notes.md").write_text("not a spec doc")  # name not matched
    sub = tmp_path / "docs"
    sub.mkdir()
    (sub / "README.md").write_text("nested — not scanned")
    out = root_docs(tmp_path)
    assert out.startswith("README.md:")                   # README first
    assert "SPEC.txt:" in out
    assert "notes.md" not in out and "nested" not in out
    big = tmp_path / "big"
    big.mkdir()
    (big / "README.md").write_text("# Spec\n" + "x" * 200)
    cap = root_docs(big, max_chars=100)
    assert cap.endswith("… (truncated)") and len(cap) <= 120


def test_coding_context_docs_section_and_disable(tmp_path):
    _mk_repo(tmp_path)
    (tmp_path / "README.md").write_text("# Pricing\n10% bulk discount")
    out = coding_context(str(tmp_path), {})
    assert "PROJECT DOCS" in out and "10% bulk discount" in out
    off = coding_context(str(tmp_path),
                         {"tools": {"code": {"repomap": {"docs_chars": 0}}}})
    assert "PROJECT DOCS" not in off and "REPO MAP" in off


# ---- verify baseline: pre-existing red counts as "not worse" ----

def test_verify_baseline_skips_expected_red_prerun():
    """Only expected-zero checks use the pre-existing-red escape hatch."""
    rt = AgentRuntime.__new__(AgentRuntime)
    rt.config = {}
    calls = []

    async def run_check(*args):
        calls.append(args)
        return 1, "already red"

    async def emit(*args):
        pass

    rt._run_verify_command = run_check
    rs = SimpleNamespace()
    spec = asyncio.run(rt._verify_baseline(
        rs, {"command": "pytest -q", "expected_exit": 2},
        work_root=None, ctx=None, emit=emit))
    assert spec["expected_exit"] == 2
    assert calls == [] and "pre" not in rs.verify_state

    rs = SimpleNamespace()
    asyncio.run(rt._verify_baseline(
        rs, {"command": "pytest -q"}, work_root=None, ctx=None, emit=emit))
    assert len(calls) == 1 and rs.verify_state["pre"]["code"] == 1


class _V(VerifyMixin):
    pass


def _verify_host(out, code=1):
    v = _V()
    v.config = {}

    async def fake(cmd, cwd, timeout, ctx):
        return code, out
    v._run_verify_command = fake
    return v


def test_verify_accepts_identical_preexisting_failure():
    out = "FAILED test_x.py::test_a - AssertionError in 0.03s"
    v = _verify_host(out, code=1)
    state = {"baseline": {}, "pre": {"code": 1, "sig": _verify_sig(out)}}
    ok, report = asyncio.run(v._verify(
        {"command": "pytest -q", "protect": [], "max_checks": 1, "timeout_s": 1},
        state, None, None))
    assert ok and "pre-existing" in report


def test_verify_rejects_new_or_different_failure():
    v = _verify_host("FAILED test_y.py::test_b - TypeError: nope", code=1)
    state = {"baseline": {},
             "pre": {"code": 1, "sig": _verify_sig("FAILED test_x.py::test_a - AssertionError")}}
    ok, report = asyncio.run(v._verify(
        {"command": "pytest -q", "protect": [], "max_checks": 1, "timeout_s": 1},
        state, None, None))
    assert not ok and "verifier FAILED" in report


def test_verify_green_baseline_still_normal_gate():
    v = _verify_host("1 passed in 0.02s", code=0)
    state = {"baseline": {}, "pre": {"code": 0, "sig": _verify_sig("1 passed")}}
    ok, _ = asyncio.run(v._verify(
        {"command": "pytest -q", "protect": [], "max_checks": 1, "timeout_s": 1},
        state, None, None))
    assert ok


# ---- delegate isolation (real git worktree) ----

def _git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    return repo


def test_make_worktree_and_autocleanup(tmp_path):
    repo = _git_repo(tmp_path)
    ctx = ToolContext(request_id="abc12345", config={}, budget=None,
                      work_root=str(repo))
    wt = asyncio.run(_make_worktree(ctx))
    assert "error" not in wt
    assert Path(wt["path"]).is_dir()
    assert wt["branch"].startswith("jaynet/abc12345-")   # per-call suffix (I3)
    assert wt["base"]                                    # base SHA recorded (I1)
    # scratch dir hidden from the user's git status via .git/info/exclude (I2)
    assert ".jaynet-worktrees/" in (repo / ".git" / "info" / "exclude").read_text()
    rep = asyncio.run(_worktree_report(wt))      # nothing changed → cleaned up
    assert rep == {"cleaned_up": True}
    assert not Path(wt["path"]).exists()


def test_worktree_report_keeps_committed_work(tmp_path):
    """Audit I1 regression: a child that COMMITS in the worktree produced
    something — the report must carry the branch, never delete it."""
    repo = _git_repo(tmp_path)
    ctx = ToolContext(request_id="cab12345", config={}, budget=None,
                      work_root=str(repo))
    wt = asyncio.run(_make_worktree(ctx))
    wtp = Path(wt["path"])
    (wtp / "a.py").write_text("x = 2\n")
    subprocess.run(["git", "add", "."], cwd=wtp, check=True)
    subprocess.run(["git", "commit", "-qm", "child work"], cwd=wtp, check=True)
    rep = asyncio.run(_worktree_report(wt))
    assert rep.get("cleaned_up") is not True
    assert rep["commits"] == 1 and rep["branch"] == wt["branch"]
    assert wtp.is_dir()                        # worktree survives
    out = subprocess.run(["git", "log", "--format=%s", wt["branch"]],
                         cwd=repo, capture_output=True, text=True).stdout
    assert "child work" in out                 # commit reachable on the branch


def test_make_worktree_no_collision_same_run(tmp_path):
    """Audit I3: two isolated delegates in ONE run (same request_id) get
    distinct branches and paths."""
    repo = _git_repo(tmp_path)
    ctx = ToolContext(request_id="same0000", config={}, budget=None,
                      work_root=str(repo))
    a = asyncio.run(_make_worktree(ctx))
    b = asyncio.run(_make_worktree(ctx))
    assert "error" not in a and "error" not in b
    assert a["branch"] != b["branch"] and a["path"] != b["path"]


def test_worktree_report_lists_changes(tmp_path):
    repo = _git_repo(tmp_path)
    ctx = ToolContext(request_id="def67890", config={}, budget=None,
                      work_root=str(repo))
    wt = asyncio.run(_make_worktree(ctx))
    (Path(wt["path"]) / "a.py").write_text("x = 2\n")
    (Path(wt["path"]) / "new.py").write_text("y = 3\n")
    rep = asyncio.run(_worktree_report(wt))
    assert "a.py" in rep["diff_stat"] and "new.py" in rep["untracked"]
    assert rep["worktree"] == wt["path"] and "next" in rep


def test_make_worktree_needs_git_repo(tmp_path):
    ctx = ToolContext(request_id="zzz99999", config={}, budget=None,
                      work_root=str(tmp_path))
    wt = asyncio.run(_make_worktree(ctx))
    assert "git repository" in wt["error"]


class _SpawnCapture:
    """Minimal ctx for SpecialistDelegate: captures the spawn kwargs, runs nothing."""
    def __init__(self, work_root):
        self.config = {}
        self.work_root = work_root
        self.request_id = "cap00001"
        self.kw = None

    async def spawn(self, task, **kw):
        self.task = task
        self.kw = kw
        return {"status": "ok", "answer": "done", "run_id": "sub1",
                "budget": {}}


def test_delegate_passes_isolated_worktree_to_spawn(tmp_path):
    repo = _git_repo(tmp_path)
    ctx = _SpawnCapture(str(repo))
    res = asyncio.run(SpecialistDelegate().execute(
        {"task": "change x", "isolated": True}, ctx))
    assert res.status == "ok"
    assert ctx.kw["work_root_path"] and ".jaynet-worktrees" in ctx.kw["work_root_path"]
    assert res.result["isolation"] == {"cleaned_up": True}
    assert "TASK:" in ctx.task


def test_delegate_default_shares_project_workspace(tmp_path):
    repo = _git_repo(tmp_path)
    ctx = _SpawnCapture(str(repo))
    asyncio.run(SpecialistDelegate().execute({"task": "change x"}, ctx))
    assert ctx.kw["work_root_path"] == str(repo)
    assert "tools.load" in ctx.kw["tools"]
    assert not {"memory.search", "kg.query", "kg.neighbors",
                "graph.query", "graph.explain", "rag.search"} & set(ctx.kw["tools"])
    assert {"fs.list", "fs.find"} <= set(ctx.kw["tools"])
    assert ctx.kw["tool_expansion"] is True
    assert "git.commit" in ctx.kw["tool_ceiling"]
    assert "web.fetch" not in ctx.kw["tool_ceiling"]


def test_delegate_scratch_parent_shares_effective_workspace(tmp_path):
    """Without a project root, the parent's scratch dir is its real workspace."""
    ctx = _SpawnCapture(None)
    ctx.tmp_root = str(tmp_path)
    asyncio.run(SpecialistDelegate().execute({"task": "change x"}, ctx))
    assert ctx.kw["work_root_path"] == str(tmp_path)


def test_delegate_default_budget_is_coding_sized(tmp_path):
    """An unset budget must not fall through to the fleet-wide fan-out
    default (agent.default_sub_iterations=16): a delegate child implements,
    runs tests, fixes and verifies — a small cap cuts out mid-task and the
    brain re-does the work inline (seen live: tb-blind-maze-explorer-algorithm
    back when the default was 8)."""
    repo = _git_repo(tmp_path)
    ctx = _SpawnCapture(str(repo))
    asyncio.run(SpecialistDelegate().execute({"task": "change x"}, ctx))
    assert ctx.kw["budget"] == {"max_iterations": 24}


def test_delegate_explicit_budget_wins(tmp_path):
    repo = _git_repo(tmp_path)
    ctx = _SpawnCapture(str(repo))
    asyncio.run(SpecialistDelegate().execute(
        {"task": "change x", "budget": {"max_iterations": 5}}, ctx))
    assert ctx.kw["budget"] == {"max_iterations": 5}


def test_delegate_config_default_iterations(tmp_path):
    repo = _git_repo(tmp_path)
    ctx = _SpawnCapture(str(repo))
    ctx.config = {"tools": {"code": {"delegate": {"default_iterations": 40}}}}
    asyncio.run(SpecialistDelegate().execute({"task": "change x"}, ctx))
    assert ctx.kw["budget"] == {"max_iterations": 40}


def test_delegate_progress_stages_emit(tmp_path, monkeypatch):
    """The delegate narrates its slow phases (route / swap / restore) as
    stage lines into the chat's live activity feed — the delegation row is
    what the user watches while the child works, and a model swap sits
    silent for tens of seconds otherwise."""
    import tools.model.catalog as catalog

    repo = _git_repo(tmp_path)

    def _ctx():
        ctx = _SpawnCapture(str(repo))
        ctx.events = []

        async def emit(t, d):
            ctx.events.append((t, d))

        ctx.emit = emit
        return ctx

    # allround route: one route line naming the target alias
    async def fake_route_allround(config, wanted):
        return {"mode": "allround", "alias": "local-specialist"}

    monkeypatch.setattr(catalog, "strength_route", fake_route_allround)
    ctx = _ctx()
    asyncio.run(SpecialistDelegate().execute({"task": "change x"}, ctx))
    stages = [d.get("label", "") for t, d in ctx.events if t == "progress"]
    assert stages == ["route: coding → local-specialist",
                      "reviewing the result on the local-specialist model…"]

    # swap route: swapping-in line, loaded confirmation, hardware restore
    async def fake_route_swap(config, wanted):
        return {"mode": "swap", "alias": "local-specialist",
                "preset": "coder-27b"}

    state = {"loaded": False}

    async def fake_live_slot(config, gpu=None, slot="specialist"):
        if slot == "specialist" and state["loaded"]:
            return {"preset": "coder-27b", "alias": "local-specialist",
                    "serving": "coder-27b", "strengths": ["coding"]}
        return None

    class _FakeModelUse:
        async def execute(self, args, ctx):
            state["loaded"] = True
            return ToolResult(status="ok", tool_name="model.use",
                              result={"evicted": [{"preset": "brain-moe"}]})

    async def fake_restore(ctx, evicted):
        return ["restored brain-moe"]

    monkeypatch.setattr(catalog, "strength_route", fake_route_swap)
    monkeypatch.setattr(catalog, "live_slot", fake_live_slot)
    monkeypatch.setattr(catalog, "ModelUse", _FakeModelUse)
    monkeypatch.setattr(catalog, "restore_evicted", fake_restore)
    async def probe_ok(preset, served_model, wait_s):
        return None
    monkeypatch.setattr("tools.specialist.delegate._generation_probe", probe_ok)
    ctx = _ctx()
    res = asyncio.run(SpecialistDelegate().execute({"task": "change x"}, ctx))
    assert res.status == "ok"
    stages = [d.get("label", "") for t, d in ctx.events if t == "progress"]
    assert stages[0].startswith("route: coding → swapping in 'coder-27b'")
    assert any("'coder-27b' loaded" in s for s in stages)
    assert any("restoring the evicted models" in s for s in stages)


def test_delegate_toolset_follows_strength(tmp_path):
    """The strength routes the MODEL and must route the TOOLSET: a research
    child sent out with the coding set has no web.search, can't widen
    (caller-fixed set) and circles on skill.load (seen live 2026-09-16)."""
    repo = _git_repo(tmp_path)
    ctx = _SpawnCapture(str(repo))
    asyncio.run(SpecialistDelegate().execute(
        {"task": "find 4 companies", "strength": "research"}, ctx))
    tools = set(ctx.kw["tools"])
    assert {"web.search", "web.fetch", "web.request", "fs.write",
            "code.run"} <= tools
    assert "git.commit" not in tools

    ctx2 = _SpawnCapture(str(repo))
    asyncio.run(SpecialistDelegate().execute({"task": "change x"}, ctx2))
    tools2 = set(ctx2.kw["tools"])
    assert {"lint.run", "tools.load", "fs.find"} <= tools2
    assert "git.commit" not in tools2 and "code.patch" not in tools2
    assert "web.search" not in tools2

    ctx3 = _SpawnCapture(str(repo))
    asyncio.run(SpecialistDelegate().execute(
        {"task": "audit this", "strength": "security"}, ctx3))
    tools3 = set(ctx3.kw["tools"])
    assert {"code.run", "web.search", "web.fetch"} <= tools3


# ---- architect per-unit verify ----

class _ArchCtx:
    def __init__(self, fail_unit=None):
        self.config = {}
        self.calls = []
        self.fail_unit = fail_unit

    async def spawn(self, task, *, tools=None, model=None, name=None, budget=None,
                    share_private=None, verify=None, todos_sync=False,
                    work_root_path=None):
        self.calls.append({"name": name, "verify": verify, "task": task})
        if name == "architect" and "REVIEWING" not in task and "Revise" not in task:
            return {"status": "ok",
                    "answer": "GOAL: g\nAPPROACH: a\nUNITS:\n"
                              "- write mod | check: pytest -q\n"
                              "- lint | check: ruff check .\n"}
        if name == "reviewer":
            return {"status": "ok", "answer": "STANCE: agree\nNOTES:"}
        if name and name.startswith("executor:u"):
            n = int(name.rsplit("u", 1)[1])
            if self.fail_unit == n:
                return {"status": "error", "answer": "", "error": "boom",
                        "verified": False}
            return {"status": "ok", "answer": f"unit {n} done", "verified": True,
                    "files_changed": [f"f{n}.py"]}
        return {"status": "ok", "answer": ""}


def test_architect_per_unit_spawns_with_checks():
    ctx = _ArchCtx()
    r = asyncio.run(Architect().execute({"task": "build X"}, ctx))
    executors = [c for c in ctx.calls if c["name"].startswith("executor:u")]
    assert [c["name"] for c in executors] == ["executor:u1", "executor:u2"]
    assert [c["verify"] for c in executors] == ["pytest -q", "ruff check ."]
    assert r.status == "ok" and r.result["per_unit"] is True
    assert r.result["units_done"] == 2 and r.result["verified"] is True
    assert r.result["files_changed"] == ["f1.py", "f2.py"]


def test_architect_per_unit_stops_on_failure():
    ctx = _ArchCtx(fail_unit=1)
    r = asyncio.run(Architect().execute({"task": "build X"}, ctx))
    executors = [c for c in ctx.calls if c["name"].startswith("executor:u")]
    assert len(executors) == 1                    # unit 2 never started
    assert r.status == "error" and r.result["failed_unit"] == 1
    assert r.result["units_done"] == 0


# ---- spawn work_root confinement guard ----

class _SpawnWS:
    name = "test.spawnws"
    private = False

    def needs_confirmation(self, args, ctx):
        return False

    def to_openai_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": "",
                                                 "parameters": {}}}

    async def execute(self, args, ctx):
        res = await ctx.spawn("x", work_root_path="/etc")
        if res.get("status") == "error":
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error=res.get("error"))
        return ToolResult(status="ok", tool_name=self.name, result=res)


def test_spawn_rejects_work_root_outside_roots():
    rt, _ = _runtime(_Registry(["test.spawnws"],
                               real={"test.spawnws": _SpawnWS()}),
                     [_tc("test.spawnws", "{}"), _final("done")])
    out = asyncio.run(rt.run("do a thing"))
    assert "outside this run's allowed roots" in out["trajectory"]


# ---- isolated specialist resume worktree continuity -------------------------

def _init_git_repo_for_resume(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
    (repo / "README.md").write_text("base\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


def _resume_spawn_service(repo: Path, runtime_stub):
    from types import SimpleNamespace

    from runtime.budget import Budget
    from runtime.spawn_service import SpawnService
    from runtime.todos import TodoList
    rs = SimpleNamespace(
        budget=Budget(10, 60.0, 1.0, 100_000),
        allowed=["fs.read", "fs.write"],
        private_taint=False,
        todo_list=TodoList(),
    )

    async def _emit(*_a, **_kw):
        return None

    return SpawnService(
        runtime=runtime_stub, run_config={"models": {}}, rs=rs, emit=_emit,
        depth=0, max_depth=3, brain_gate=False,
        agent_cfg={"default_sub_iterations": 5}, run_overrides={},
        run_id="run-b3", confirm_provider=None, ask_provider=None,
        share_private=False, auto_confirm=True, disabled_tools=None,
        work_root=str(repo), extra_roots=[], run_tmp=str(repo / ".tmp"),
        project_id=None, owner="admin", is_admin=True, think=False,
    )


def test_isolated_resume_reuses_worktree_and_reports_cleaned_or_removed(
        monkeypatch, tmp_path):
    import shutil

    from runtime.budget import Budget
    from runtime.tool_base import ToolContext
    from tools.specialist import delegate as DEL
    repo = tmp_path / "repo"
    _init_git_repo_for_resume(repo)
    seen_roots: list[str] = []
    seen_histories: list[list | None] = []

    class _FakeRuntime:
        model = "local-orchestrator"

        async def run(self, task, **kw):
            wr = Path(kw["work_root"])
            seen_roots.append(str(wr))
            seen_histories.append(kw.get("history"))
            if len(seen_roots) == 1:
                (wr / "note.txt").write_text("from-turn-1\n")
                return {"status": "ok", "answer": "wrote note.txt", "budget": {}}
            return {"status": "ok", "answer": f"read:{(wr / 'note.txt').read_text().strip()}", "budget": {}}

    async def _no_route(self, run):
        return None

    monkeypatch.setattr(DEL.SpecialistDelegate, "_route_model", _no_route)
    wt_calls = 0
    real_make_wt = DEL._make_worktree

    async def _counting_make_wt(c):
        nonlocal wt_calls
        wt_calls += 1
        return await real_make_wt(c)

    monkeypatch.setattr(DEL, "_make_worktree", _counting_make_wt)
    base_cfg = {"tools": {"code": {"delegate": {"auto_verify": False}}},
                "agent": {"verify_delegate_authored_check": False}}
    svc = _resume_spawn_service(repo, _FakeRuntime())
    ctx = ToolContext(request_id="req-b3", config=base_cfg,
                      budget=Budget(10, 60.0, 1.0, 100_000),
                      work_root=str(repo), spawn=svc.spawn)
    tool = DEL.SpecialistDelegate()
    r1 = asyncio.run(tool.execute({"task": "write note.txt", "isolated": True}, ctx))
    assert r1.status == "ok", r1.error
    cid, wt_path = r1.result["child_id"], r1.result["isolation"]["worktree"]
    assert wt_calls == 1 and not (repo / "note.txt").exists()
    r2 = asyncio.run(tool.execute({"task": "read note.txt", "isolated": True, "resume_id": cid}, ctx))
    assert r2.status == "ok" and wt_calls == 1 and seen_roots == [wt_path, wt_path]
    assert r2.result["answer"] == "read:from-turn-1"
    assert seen_histories[1] is not None and len(seen_histories[1]) == 2

    # Clean worktree cleaned up after turn 1 -> loud recovery error on resume
    class _NoopRuntime:
        model = "local-orchestrator"

        async def run(self, task, **kw):
            return {"status": "ok", "answer": "nothing changed", "budget": {}}

    svc_clean = _resume_spawn_service(repo, _NoopRuntime())
    ctx_clean = ToolContext(request_id="req-clean", config=base_cfg,
                            budget=Budget(10, 60.0, 1.0, 100_000),
                            work_root=str(repo), spawn=svc_clean.spawn)
    rc1 = asyncio.run(tool.execute({"task": "inspect only", "isolated": True}, ctx_clean))
    assert rc1.status == "ok" and rc1.result["isolation"] == {"cleaned_up": True}
    rc2 = asyncio.run(tool.execute(
        {"task": "continue", "isolated": True, "resume_id": rc1.result["child_id"]}, ctx_clean))
    assert rc2.status == "error" and "cleaned up" in (rc2.error or "") and "without resume_id" in (rc2.error or "")

    # Externally deleted dirty worktree -> loud recovery error
    class _DirtyRuntime:
        model = "local-orchestrator"

        async def run(self, task, **kw):
            (Path(kw["work_root"]) / "dirty.txt").write_text("x\n")
            return {"status": "ok", "answer": "edited", "budget": {}}

    svc_gone = _resume_spawn_service(repo, _DirtyRuntime())
    ctx_gone = ToolContext(request_id="req-gone", config=base_cfg,
                           budget=Budget(10, 60.0, 1.0, 100_000),
                           work_root=str(repo), spawn=svc_gone.spawn)
    rg1 = asyncio.run(tool.execute({"task": "edit", "isolated": True}, ctx_gone))
    shutil.rmtree(Path(rg1.result["isolation"]["worktree"]))
    rg2 = asyncio.run(tool.execute({"task": "follow up", "resume_id": rg1.result["child_id"]}, ctx_gone))
    assert rg2.status == "error" and "no longer exists" in (rg2.error or "")
