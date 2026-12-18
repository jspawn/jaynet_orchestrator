"""specialist.delegate — hand a self-contained task to a specialist sub-agent.

Why this exists: the orchestrator brain is a small-active-param MoE tuned for fast
tool-routing, not heavy domain work, and everything it reads stays in ITS
context for the rest of the run. Offloading the actual work to a sub-agent that
runs on a dedicated specialist model (served on its own GPU slot and registered
as a LiteLLM alias) wins twice: a model strong at the task does it, and the
bulky working transcript — file reads, diffs, test logs, search dumps — stays
in the CHILD's context, never the parent's.

This is a thin, opinionated front door over agent.spawn: it picks the
specialist model (configured alias → live specialist slot whose preset carries
the requested strength → a stopped tagged LOCAL preset swapped onto its slot →
default brain) and the working tool-set by default, so the brain delegates
with one call instead of having to remember to pass model= and the right
tools= to agent.spawn. It inherits all of spawn's guarantees (child tools ⊆
parent tools, child's write/commit still prompts the human, spend counts
against the parent).

Routing: coding is the default route — the tool predates the strength system
and was coding-only, which the historical config path below still reflects.
The `strength` parameter routes by the admin catalog's priority: exact tag
holders first, then the 'allround' catch-all, with the preferred brain last.
Load/probe failures advance down that chain; request failover uses only
verified-live, allowlisted presets.

WHEN to use it: a self-contained, multi-step task (implement X, refactor Y,
fix a failing test, audit Z, research W). NOT for a single edit or lookup you
can do inline, and NOT a substitute for the coding-projects plan→unit
discipline on a large build — delegate one unit at a time.

Verification is ground-truth, not self-report: `verify` gates the child's "done"
on an executed check (hash-guarded against test tampering). When the call doesn't
set one and the config doesn't pin one, the workspace's standard test command is
auto-attached when detectable (pytest/npm/make/go/cargo — config
`tools.code.delegate.auto_verify`), and testable-smelling tasks that still go out
unchecked get a verify nudge in the result (`verify_nudge`).

The no-test-suite gap (agent.verify_delegate_authored_check, default on): when no
test command is detectable at all, the task gains a mandatory block telling the
specialist to FIRST author a small check encoding the task's examples/acceptance
criteria, run it, report its raw output, and end its report with a final
`CHECK: <command>` line. The harness then re-runs that command mechanically —
through the exact verify sandbox (runtime.verify.run_authored_check), never raw —
and attaches a deterministic `verified` flag to the delegation result, so the
brain reads one line instead of judging the specialist's self-report. On a
git-backed workspace the check must also FAIL on the pre-change tree
(a detached worktree at the pre-spawn ref, with the check's referenced files
overlaid): a check green on both sides never discriminated the change and is
not verified (audit 2026-10-06 #4, red→green).

Judgment, too, is moved off the brain (agent.verify_delegate_review, default
on): a finished ok delegation gets a fresh-context review on the strongest
available model — a live verify-tagged slot → the specialist that did the
work → the allround slot, never the brain. The reviewer sees only task +
report + evidence and answers {verdict, issues}; a "fail" attaches a loud
review_warning. Advisory only — the deterministic `verified` flag stays the
hard signal.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from runtime.tool_base import Tool, ToolContext, ToolResult
from tools.git.status import _git

log = logging.getLogger(__name__)


async def _progress(ctx: ToolContext, label: str, *, ok: bool | None = None) -> None:
    """Stage line into the chat's live activity feed (no-op without a sink).

    The delegate's slow phases — routing, model swap out/in, swap-back —
    otherwise sit silent for tens of seconds with just a spinner.
    """
    emit = getattr(ctx, "emit", None)
    if emit is None:
        return
    try:
        await emit("progress", {"label": label, "type": "stage",
                                **({"ok": ok} if ok is not None else {})})
    except Exception:
        pass  # the feed is cosmetic — never break a delegation over it


async def _confirm_swapped_preset(config: dict, plan: dict) -> dict | None:
    """Confirm a swapped preset is live, including when specialist boot slots are empty."""
    from tools.model.catalog import _live_routes, live_preset, live_slot
    if plan.get("brain"):
        return await live_slot(config, slot="brain")
    preset = str(plan.get("preset") or "")
    current = next(
        (r for r in await _live_routes(config) if r.get("preset") == preset),
        None,
    )
    if current is not None:
        return current
    return await live_preset(config, preset)


async def _generation_probe(preset: dict, served_model: str,
                            wait_s: float) -> str | None:
    """Require one tiny generation directly from the swapped backend.

    /v1/models proves only that the process answers. This catches a backend that
    is listening but cannot generate yet, without involving LiteLLM fallbacks.
    Returns None on success or the original, bounded error text on failure.
    """
    import httpx

    from runtime.preset_store import remote_key
    from tools.model.catalog import _probe_base

    base = _probe_base(preset)
    key = remote_key(preset)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    body = {"model": served_model or preset.get("served_id") or "default",
            "max_tokens": 4, "temperature": 0,
            "messages": [{"role": "user", "content": "Reply with OK."}]}
    deadline = time.monotonic() + max(0.0, wait_s)
    error = "generation probe did not run"
    while True:
        remaining = max(0.1, deadline - time.monotonic())
        try:
            async with httpx.AsyncClient(timeout=min(30.0, remaining)) as client:
                response = await client.post(
                    f"{base}/v1/chat/completions", json=body, headers=headers)
            if response.status_code == 200 and response.json().get("choices"):
                return None
            error = (f"HTTP {response.status_code}: {response.text[:800]}"
                     if response.status_code != 200
                     else "HTTP 200 without completion choices")
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:1000]
        if time.monotonic() >= deadline:
            return error
        await asyncio.sleep(min(2.0, max(0.1, deadline - time.monotonic())))


# Read-only retrieval available to specialist types directly or via tools.load;
# private results retain their usual taint.
_CONTEXT_TOOLS = [
    "memory.search", "kg.query", "kg.neighbors",
    "graph.query", "graph.explain", "rag.search",
]

# Focused coding default: navigate, edit, verify, and keep notes. Rare Git
# mutations, code.patch, test.run, and knowledge retrieval stay reachable through
# tools.load; llm.call remains for the image/vision skill's prescribed lane.
_DEFAULT_CODING_TOOLS = [
    "fs.read", "fs.list", "fs.find", "fs.grep", "fs.write", "fs.edit",
    "code.run", "code.symbols", "lint.run",
    "git.status", "git.diff", "tools.load",
    "skill.load", "note.set", "context.pin", "llm.call",
]

# Research children need the web lane, not the git lane. Live evidence: a
# strength='research' task went out with the coding set — no web.search at
# all. The child loaded the web-research skill, found none of the tools it
# prescribed, could not widen (a delegate child's set is caller-fixed), and
# looped skill.load into the loop guard for 12 iterations. The strength
# routes the MODEL; it must route the TOOLSET too.
_DEFAULT_RESEARCH_TOOLS = [
    "web.search", "web.fetch", "web.request", "web.render", "browser.pdf",
    "fs.read", "fs.list", "fs.grep", "fs.write",
    "code.run",
    "skill.load", "skill.list", "note.set", "context.pin",
    *_CONTEXT_TOOLS,
]

# Security and multi-step work are coding-first but routinely need a lookup
# lane (CVE/PoC references, external specs) — coding set plus web basics.
_DEFAULT_SECURITY_TOOLS = [
    *_DEFAULT_CODING_TOOLS, *_CONTEXT_TOOLS, "skill.list",
    "web.search", "web.fetch", "web.request"]

_STRENGTH_TOOLS = {
    "research": _DEFAULT_RESEARCH_TOOLS,
    "security": _DEFAULT_SECURITY_TOOLS,
    "multi-step": _DEFAULT_SECURITY_TOOLS,
    "allround": _DEFAULT_SECURITY_TOOLS,
}


def _default_tools_for(strength: str) -> list[str]:
    """The default child toolset follows the routing strength."""
    return _STRENGTH_TOOLS.get(strength, _DEFAULT_CODING_TOOLS)


def _expandable_tools_for(strength: str) -> list[str]:
    """Per-strength tools.load ceiling; never an all-registry escape hatch."""
    coding = [
        *_DEFAULT_CODING_TOOLS, "code.patch", "code.deps", "test.run",
        "git.log", "git.show", "git.add", "git.commit", "git.branch",
        "git.stash", "git.restore", "git.worktree", "skill.list", *_CONTEXT_TOOLS,
    ]
    if strength in {"security", "multi-step", "allround"}:
        coding += ["web.search", "web.fetch", "web.request"]
    return list(dict.fromkeys(coding))

# A child without at least one of these can read and lint but never produce
# a file — live eval evidence: the brain once passed tools=["lint.run"], the
# child came back empty-handed and the parent wrote the code inline (the
# exact failure mode delegation exists to prevent). Such overrides are
# rejected below instead of spawning a helpless child — UNLESS every listed
# tool is read-only (_READ_ONLY_TOOLS), the analysis-only escape hatch.
_MUTATION_TOOLS = frozenset({"fs.write", "fs.edit", "code.patch", "code.run"})

# Pure analysis delegations ("look at this file/URL and report back") need
# no mutation lane. The set follows the tools' declared read_only flags
# (fs.* reads, llm.call, web.search/fetch) plus code.check (verify lane —
# the check sandbox owns its side effects) and web.request.
_READ_ONLY_TOOLS = frozenset({
    "fs.read", "fs.list", "fs.find", "fs.grep",
    "code.check", "llm.call",
    "web.search", "web.fetch", "web.request",
    *_CONTEXT_TOOLS,
})


def _cfg(ctx: ToolContext) -> dict:
    # Historical config path, kept for compatibility: the tool was
    # code.delegate before the rename to specialist.delegate, and existing
    # runtime.yaml files still configure it under tools.code.delegate.*.
    return (ctx.config.get("tools", {}).get("code", {}) or {}).get("delegate", {}) or {}


async def _make_worktree(ctx: ToolContext) -> dict:
    """Create a throwaway worktree for an isolated delegate run. Returns
    {"path", "branch", "repo"} or {"error": ...}. Placed inside the workspace
    (.jaynet-worktrees/) so the child's confinement stays exactly the same
    shape as the parent's."""
    if not getattr(ctx, "work_root", None):
        return {"error": "isolated=true needs a workspace (work_root), "
                         "which this run doesn't have"}
    repo = Path(ctx.work_root).resolve()
    rc, out, err = await _git(repo, "rev-parse", "--git-dir")
    if rc != 0:
        return {"error": "isolated=true needs the workspace to be a git "
                         f"repository ({err.strip() or 'not a repo'})"}
    # Base SHA, so the report can tell "child committed its work" apart from
    # "child produced nothing" — diff/status only see UNCOMMITTED state.
    rc, out, _ = await _git(repo, "rev-parse", "HEAD")
    base = out.strip() if rc == 0 else None
    # Per-call suffix: a second isolated delegate in the same run (or a
    # leftover from a crashed one) must not collide on branch/path.
    short = f"{(ctx.request_id or 'run')[:8]}-{uuid.uuid4().hex[:6]}"
    branch = f"jaynet/{short}"
    dest = repo / ".jaynet-worktrees" / short
    rc, out, err = await _git(repo, "worktree", "add", "-b", branch,
                              str(dest), timeout=60)
    if rc != 0:
        return {"error": f"could not create the worktree: {err.strip() or out.strip()}"}
    # Keep the scratch dir out of the user's git status: .git/info/exclude is
    # per-repo and never committed (we must not touch the repo's .gitignore).
    gitdir = repo / ".git"
    if gitdir.is_dir():
        try:
            exclude = gitdir / "info" / "exclude"
            cur = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
            if ".jaynet-worktrees/" not in cur:
                exclude.parent.mkdir(parents=True, exist_ok=True)
                with exclude.open("a", encoding="utf-8") as fh:
                    fh.write(".jaynet-worktrees/\n")
        except OSError:
            pass
    return {"path": str(dest), "branch": branch, "repo": str(repo),
            "base": base}


def _detect_verify_command(work_root, *, local_venv: bool = True) -> str | None:
    """Best-effort ground-truth check command for a workspace (auto-verify):
    the standard test entry point per ecosystem, or None when the workspace
    advertises none. `local_venv=False` for isolated worktrees — a git
    worktree carries tracked files only, so an untracked .venv is absent
    there and the uv/system fallback must be picked instead."""
    if not work_root:
        return None
    root = Path(work_root)
    try:
        if ((root / "pyproject.toml").exists() or (root / "pytest.ini").exists()
                or (root / "setup.cfg").exists()):
            if (root / "tests").is_dir() or list(root.glob("test_*.py")):
                if local_venv and (root / ".venv/bin/python").exists():
                    return ".venv/bin/python -m pytest -q"
                if (root / "uv.lock").exists():
                    return "uv run --no-sync pytest -q"
                return "python3 -m pytest -q"
        pkg = root / "package.json"
        if pkg.exists():
            import json as _json
            scripts = (_json.loads(pkg.read_text()) or {}).get("scripts") or {}
            if "test" in scripts:
                if (root / "pnpm-lock.yaml").exists():
                    return "pnpm test"
                if (root / "yarn.lock").exists():
                    return "yarn test"
                return "npm test"
        mk = root / "Makefile"
        if mk.exists() and re.search(r"^test:", mk.read_text(), re.M):
            return "make test"
        if (root / "go.mod").exists():
            return "go test ./..."
        if (root / "Cargo.toml").exists():
            return "cargo test"
    except Exception:
        return None
    return None


# Task texts that smell testable — used for the one-shot verify nudge when a
# delegation goes out with no ground-truth check attached.
_VERIFY_SMELL = ("failing test", "tests fail", "test fails", "fix the bug",
                 "fix the failing", "make the test", "passes the test",
                 "write tests", "add tests", "with tests", "test suite")


# ---- specialist-authored checks (agent.verify_delegate_authored_check) --------
# The no-test-suite gap: auto_verify can only attach a command the workspace
# advertises. When it can't, the specialist (the strong model) authors the
# ground truth instead of the brain (the weak one) having to judge a report.
# Contract: the specialist writes a check into the workspace and ends its
# report with a final `CHECK: <command>` line; the harness re-runs that line
# mechanically through the verify sandbox and the exit code is the verdict.
_AUTHORED_CHECK_INSTRUCTION = (
    "VERIFICATION (mandatory): no project test command exists for this "
    "workspace, so you must create the ground truth yourself.\n"
    "1. FIRST write a small check (script or test file) into the workspace "
    "that encodes the task's examples / acceptance criteria.\n"
    "2. Run it, and iterate until it passes for the right reason — never "
    "weaken the check to make it pass.\n"
    "3. Report its RAW output verbatim in your final report: the command, "
    "its exit code, and its output.\n"
    "4. End your final report with ONE final line — nothing after it — "
    "naming the check command for the harness to re-run mechanically:\n"
    "CHECK: <command>\n"
    "The harness executes this command sandboxed in the workspace; exit 0 is "
    "the only accepted proof of done."
)

# Strictly the LAST non-empty line of the report: a `CHECK:` mention anywhere
# earlier (quoting the instruction, explaining the plan) must never execute.
_CHECK_LINE_RE = re.compile(r"^CHECK:\s*(\S.*?)\s*$")


def _authored_check_enabled(config: dict) -> bool:
    return bool((config.get("agent") or {}).get(
        "verify_delegate_authored_check", True))


async def _baseline_check_tree(repo: str, ref: str, work_dir: str,
                               check_cmd: str) -> str | None:
    """Moved to runtime/verify.py (harness lessons §3 — the acceptance
    ledger shares the machinery). This alias keeps the historical import
    path (tests monkeypatch the delegate module's names)."""
    from runtime.verify import baseline_check_tree
    return await baseline_check_tree(repo, ref, work_dir, check_cmd)


async def _drop_baseline_tree(repo: str, path: str) -> None:
    """Moved to runtime/verify.py — see _baseline_check_tree's note."""
    from runtime.verify import drop_baseline_tree
    await drop_baseline_tree(repo, path)


async def _snapshot_tree_ref(repo: str) -> str | None:
    """Moved to runtime/verify.py — see _baseline_check_tree's note. Tests
    monkeypatch THIS module attribute, so _authored_check_baseline below
    keeps calling the module-global name."""
    from runtime.verify import snapshot_tree_ref
    return await snapshot_tree_ref(repo)


async def _authored_check_baseline(wt, ctx) -> tuple[str | None, str | None]:
    """(repo, pre-spawn ref) for the authored check's red→green baseline, or
    (None, None) when the workspace isn't git-backed OR the snapshot fails.
    The worktree mode's base ref serves directly (the child's tree started
    there); direct mode snapshots the WORKING TREE pre-spawn — HEAD alone
    would miss uncommitted state (audit 2026-10-11 #1). No HEAD fallback on
    snapshot failure (audit 2026-10-12 #4): a silently wrong baseline is
    worse than none — (None, None) marks discrimination "unverifiable"
    instead, the same as a non-git workspace."""
    if wt and wt.get("base"):
        return wt["repo"], wt["base"]
    wr = getattr(ctx, "work_root", None)
    if not wr:
        return None, None
    snap = await _snapshot_tree_ref(str(wr))
    if snap:
        return str(wr), snap
    log.warning("authored-check baseline: tree snapshot failed — "
                "red→green discrimination will be marked unverifiable")
    return None, None


async def _run_authored_check(check_cmd: str, wt, ctx, baseline) -> dict:
    """Sandboxed re-run of the specialist's CHECK line, plus the red→green
    discrimination run on the pre-change tree when a baseline exists
    (audit 2026-10-06 #4)."""
    from runtime.verify import run_authored_check
    work_dir = (wt["path"] if wt else getattr(ctx, "work_root", None))
    repo, ref = baseline
    baseline_dir = None
    if repo and ref:
        baseline_dir = await _baseline_check_tree(repo, ref, str(work_dir),
                                                  check_cmd)
    try:
        return await run_authored_check(check_cmd, work_dir, ctx.config,
                                        baseline_root=baseline_dir)
    finally:
        if baseline_dir and repo:
            await _drop_baseline_tree(repo, baseline_dir)


def _parse_check_command(answer: str) -> str | None:
    """The authored-check command from a specialist report, or None when the
    report doesn't end with a well-formed `CHECK: <command>` line (absent or
    malformed = no execution, pre-feature behavior)."""
    for line in reversed((answer or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        m = _CHECK_LINE_RE.match(line)
        return m.group(1) if m else None
    return None


async def _worktree_report(wt: dict) -> dict:
    """What changed in the isolated worktree: commits on its branch, diff
    stat, untracked files. Cleans up automatically only when the child
    produced NOTHING (no commits, no diff, no untracked) — and never when
    inspection itself failed: a git error must not cascade into deleting
    work."""
    wtp = Path(wt["path"])
    rc1, stat, _ = await _git(wtp, "diff", "HEAD", "--stat")
    rc2, porcelain, _ = await _git(wtp, "status", "--porcelain")
    commits, rc3 = "0", 0
    if wt.get("base"):
        rc3, commits, _ = await _git(wtp, "rev-list", "--count",
                                     f"{wt['base']}..HEAD")
    if rc1 != 0 or rc2 != 0 or rc3 != 0:
        return {"worktree": wt["path"], "branch": wt["branch"],
                "warning": "could not inspect the worktree — left in place; "
                           "review it with the git tools, then merge or discard"}
    untracked = sorted(l[3:] for l in porcelain.splitlines()
                       if l.startswith("?? "))
    n_commits = int(commits.strip() or 0)
    changed = bool(n_commits or stat.strip() or untracked
                   or any(not l.startswith("?? ") for l in porcelain.splitlines()))
    if not changed:
        await _git(Path(wt["repo"]), "worktree", "remove", "--force", str(wtp))
        await _git(Path(wt["repo"]), "branch", "-D", wt["branch"])
        return {"cleaned_up": True}
    return {
        "worktree": wt["path"], "branch": wt["branch"],
        "commits": n_commits,
        "diff_stat": stat.strip()[-2000:],
        "untracked": untracked[:50],
        "next": ("Review with git.diff/git.show on the worktree, then merge or "
                 "cherry-pick with the git tools (confirmation-gated) — or "
                 "discard with git.worktree remove (force) and git.branch -D."),
    }


def _spawn_session_fn(ctx: ToolContext, attr: str):
    """Look up a session helper on ctx.spawn or its bound SpawnService."""
    sp = getattr(ctx, "spawn", None)
    if sp is None:
        return None
    fn = getattr(sp, attr, None)
    if callable(fn):
        return fn
    owner = getattr(sp, "__self__", None)
    fn = getattr(owner, attr, None)
    return fn if callable(fn) else None


async def _revalidate_worktree(wt: dict) -> tuple[dict | None, str | None]:
    """Confirm a retained isolated worktree, its branch, and its base commit
    are still intact before resuming a specialist session in it."""
    if wt.get("cleaned_up"):
        return None, (
            f"retained worktree '{wt.get('path')}' was cleaned up after the "
            "previous turn left no changes")
    raw_path = wt.get("path")
    if not raw_path:
        return None, "retained worktree path is missing"
    wtp = Path(raw_path).resolve()
    if not wtp.is_dir():
        return None, f"retained worktree '{raw_path}' no longer exists"
    rc, top, _ = await _git(wtp, "rev-parse", "--show-toplevel")
    if rc != 0 or not top.strip() or Path(top.strip()).resolve() != wtp:
        return None, f"retained worktree '{raw_path}' is no longer a valid git worktree"
    base = wt.get("base")
    if base:
        rc_b, _, _ = await _git(wtp, "rev-parse", "--verify", f"{base}^{{commit}}")
        if rc_b != 0:
            return None, f"retained worktree base revision '{base}' is no longer valid"
    branch = wt.get("branch")
    if branch:
        rc_br, _, _ = await _git(wtp, "rev-parse", "--verify", f"refs/heads/{branch}")
        if rc_br != 0:
            return None, f"retained worktree branch '{branch}' no longer exists"
    return dict(wt), None


def _child_label(run: _DelegateRun) -> str:
    """Human-facing child identity: active preset plus the selection reason."""
    from runtime.preset_store import preset_name_for_alias
    orch = (run.ctx.config.get("orchestrator") or {})
    alias = run.model or orch.get("model")
    model = preset_name_for_alias(run.ctx.config, alias) or alias or "(default brain)"
    if run.args.get("_trigger") == "auto":
        reason = "auto"
    elif run.args.get("model"):
        reason = "manual"
    elif run.routed or run.args.get("strength") or run.cfg.get("strength"):
        reason = run.wanted
    else:
        reason = "manual"
    return f"{model} [{reason}]"


@dataclass
class _DelegateRun:
    """Per-call state threaded through the execute() phases.

    execute() is a linear pipeline — route the model, resolve the child's
    inputs, attach ground-truth verification, spawn, review, assemble the
    result — whose phases share too many locals to pass as parameter lists
    (the spawn and result-assembly phases alone would need 8-12). Each phase
    helper reads its inputs here and writes its outputs back."""
    ctx: ToolContext
    args: dict
    cfg: dict
    task: str
    task_smells_testable: bool
    wanted: str
    model: str | None
    routed: bool = False
    route_preset: str = ""
    swap_note: str | None = None
    evicted: list[dict] = field(default_factory=list)  # what the swap stopped — restored below
    tools: list = field(default_factory=list)
    budget: dict | None = None
    verify: str | dict | None = None
    auto_verify: str | None = None
    wt: dict | None = None
    wt_reused: bool = False
    want_authored_check: bool = False
    baseline: tuple[str | None, str | None] = (None, None)
    worker_base: str | None = None
    swap_back_note: str | None = None
    fallback_aliases: list[str] = field(default_factory=list)
    child: dict = field(default_factory=dict)
    answer: str = ""
    cutoff_hint: str | None = None
    authored_check: dict | None = None
    review: dict | None = None
    swaps: list[dict] = field(default_factory=list)
    children: list[dict] = field(default_factory=list)

    def routing(self):
        return {"requested_strength": self.args.get("strength"),
                "resolved_strength": self.wanted if self.routed or self.swaps else self.args.get("strength"),
                "selected_preset": self.route_preset or None,
                "model": self.model,
                "depth": getattr(self.ctx, "run_depth", 0) + 1,
                "swaps": self.swaps, "children": self.children}

    async def restore(self, previous=None):
        from tools.model.catalog import restore_evicted
        started = time.monotonic()
        if previous is None:
            notes = await restore_evicted(self.ctx, self.evicted)
            elapsed = time.monotonic() - started
        else:
            notes = str(previous["restore"]).split("; ")
            elapsed = previous.get("restore_s")
        if self.swaps and (previous is not None or self.evicted):
            self.swaps[-1].update(restore_s=elapsed, restore_failed=any(
                n.startswith("FAILED") for n in notes))
        return notes


class SpecialistDelegate(Tool):
    name = "specialist.delegate"
    gpu_exclusive = True
    description = (
        "Delegate a self-contained task to a specialist sub-agent (keeps the "
        "heavy working transcript — file reads, diffs, test logs — out of your "
        "context and puts the work on the model strong at it). Coding is the "
        "default route; pass strength='<tag>' (e.g. 'security', 'research', "
        "'multi-step', 'allround') to route to the specialist carrying that "
        "preset tag instead. Give a COMPLETE, standalone task — the child sees "
        "none of this conversation, so include the context/paths, what to do, "
        "and the done-check. Prefer passing verify='<test command>' — when you "
        "don't and the workspace advertises a standard test setup, it is "
        "attached automatically (auto_verify). Use for multi-step work; do a "
        "one-line edit yourself. Returns only the child's final summary."
    )
    private = True
    parameters = {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": "Complete, standalone instruction. Include the "
                               "project path or context, the work to do, and how "
                               "to verify it (the command/test that must pass).",
            },
            "tools": {
                "type": "array", "items": {"type": "string"},
                "description": "Override the tool-set given to the child. The "
                               "default follows the strength: coding gets "
                               "fs/code/git/lint/test + llm.call, research gets the web "
                               "lane (web.search/fetch/request/render, "
                               "browser.pdf, rag.search) + fs + code.run, "
                               "security/multi-step/allround get coding + web "
                               "basics. Overrides can only "
                               "narrow your own tools, never exceed them.",
            },
            "model": {
                "type": "string",
                "description": "Override the specialist model alias (default: the "
                               "configured delegate model → the live specialist "
                               "whose preset carries the requested strength → "
                               "the default brain).",
            },
            "strength": {
                "type": "string",
                "description": "Route to the specialist carrying this preset strength "
                               "tag (e.g. 'security') instead of the default coding "
                               "route. A tagged LOCAL preset that isn't live is "
                               "swapped onto its slot automatically (the occupant is "
                               "stopped) — no manual model.use needed. With no tagged "
                               "preset at all, the allround specialist takes it.",
            },
            "budget": {
                "type": "object",
                "description": "Optional sub-budget caps (max_cost_usd, "
                               "max_iterations, max_total_tokens, max_wall_clock_s). "
                               "Default max_iterations comes from config "
                               "(specialist default_iterations) — for tasks that "
                               "gather from many sources before synthesizing, pass "
                               "an explicit higher cap so the specialist isn't cut "
                               "off mid-collection.",
            },
            "verify": {
                "description": "Ground-truth done-check the coder must satisfy before "
                               "returning — a command string ('pytest -q', 'ruff check "
                               ".', 'npm test') or {command, protect, max_checks, "
                               "expected_exit}. The command must exit with expected_exit "
                               "(default 0); for a TDD red phase, set expected_exit to "
                               "the test runner's documented failure code. Other exits "
                               "keep the child iterating, and it cannot edit protected "
                               "tests to force a pass. Strongly prefer setting this: a "
                               "coding loop gated on real tests is the difference between "
                               "'looks done' and 'is done'.",
            },
            "allow_test_edits": {
                "type": "array", "items": {"type": "string"},
                "description": "Relative test/check paths the TASK asks the "
                               "specialist to create or modify (e.g. 'adjust "
                               "the test to the new name'). REQUIRED then: "
                               "undeclared, the verify gate kills the run as "
                               "TAMPERING and the work is discarded "
                               "('unverified') — declare them here instead. "
                               "Everything undeclared stays tamper-protected. "
                               "Never use it to make a failing check pass.",
            },
            "isolated": {
                "type": "boolean",
                "description": "Run the coder in a throwaway git worktree "
                               "(<workspace>/.jaynet-worktrees/<id>, own branch) "
                               "instead of the live workspace. The real tree stays "
                               "untouched; you review the diff afterwards and merge "
                               "or discard it with the git tools. Requires the "
                               "workspace to be a git repository.",
            },
            "fresh": {
                "type": "boolean",
                "description": "De-anchored retry: skip the orientation pack (repo "
                               "map, project instructions) so the child sees ONLY "
                               "your task text. Use for a deliberate from-scratch "
                               "retry when an earlier attempt at the same task "
                               "failed — the pack can anchor the child on the dead "
                               "approach. The harness sets this automatically after "
                               "repeated failures of the same task.",
            },
            "resume_id": {
                "type": "string",
                "description": "Optional `child_id` returned by an earlier "
                               "specialist.delegate call in this run to send a "
                               "follow-up steering instruction to the same "
                               "specialist session with its prior context intact.",
            },
        },
        "required": ["task"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        if ctx.spawn is None:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error="sub-agents are not available in this runtime")
        task = (args.get("task") or "").strip()
        if not task:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error="task is required")
        cfg = _cfg(ctx)
        run = _DelegateRun(
            ctx=ctx, args=args, cfg=cfg, task=task,
            task_smells_testable=any(k in task.lower() for k in _VERIFY_SMELL),
            wanted=str(args.get("strength") or cfg.get("strength") or "coding"),
            model=args.get("model") or cfg.get("model"),  # explicit wins
        )
        err = self._resolve_tools_budget_verify(run)
        if err is not None:
            return err
        self._attach_orientation_pack(run)
        err = await self._maybe_make_worktree(run)
        if err is not None:
            return err
        route_error = await self._route_model(run)
        if route_error is not None:
            if run.wt and not run.wt_reused:
                await _worktree_report(run.wt)  # untouched worktrees clean themselves up
            route_error.routing = run.routing()
            return route_error
        try:
            self._attach_auto_verify(run)
            self._apply_allow_test_edits(run)
            await self._prepare_authored_check(run)
            self._resolve_worker_base(run)
        except BaseException:
            if run.evicted:
                from tools.model.catalog import restore_evicted
                await restore_evicted(run.ctx, run.evicted)
                run.evicted = []
            raise
        try:
            await self._spawn_child(run)
            await self._maybe_fallback_from_cloud(run)
            from runtime.tool_base import cutoff_child_answer
            run.answer, run.cutoff_hint = cutoff_child_answer(run.child)
            await self._rerun_authored_check(run)
            await self._review_result(run)
        finally:
            # Checks and review use the specialist that is already loaded.
            # Restore the evicted brain only after they finish, on every exit.
            if run.evicted and bool((run.ctx.config.get("models") or {}).get(
                    "swap_back", True)):
                await _progress(run.ctx, "handing the hardware back — restoring "
                                         "the evicted models…")
                notes = await run.restore()
                failed = [n for n in notes if n.startswith("FAILED")]
                run.swap_back_note = "; ".join(notes)
                if failed:
                    run.swap_back_note += (" — the brain/specialist may be DOWN; "
                                           "check Admin → Models → Servers before the "
                                           "next prompt")
                    await _progress(run.ctx, "restore FAILED — the brain may be "
                                             "down, check Admin → Models → Servers",
                                    ok=False)
        return await self._assemble_result(run)

    async def _route_plans(self, run: _DelegateRun) -> list[dict]:
        """Catalog-priority candidates plus the preferred brain, retaining the
        long-standing custom strength_route extension seam."""
        from runtime.preset_store import route_target
        from tools.model.catalog import (
            live_slot,
            preferred_brain,
            strength_plans,
            strength_route,
        )
        first = await strength_route(run.ctx.config, run.wanted)
        plans = await strength_plans(run.ctx.config, run.wanted)
        if first:
            for i, plan in enumerate(plans):
                if plan.get("mode") == first.get("mode") \
                        and plan.get("alias") == first.get("alias") \
                        and (plan.get("mode") != "swap"
                             or plan.get("preset") == first.get("preset")):
                    matched = plans.pop(i)
                    # The public route keeps its legacy shape for gate prompts;
                    # restore the exact target/identity needed by the child.
                    first = {**matched, **first}
                    break
            plans.insert(0, first)
        brain = preferred_brain(run.ctx.config)
        if brain:
            current = await live_slot(run.ctx.config, slot="brain")
            presets = ((run.ctx.config.get("models") or {}).get("presets") or {})
            preset = presets.get(brain["preset"]) or {}
            target = route_target(presets, brain["preset"])
            if current and current.get("preset") == brain["preset"]:
                plans.append({**brain, "mode": "live", "brain": True,
                              "target": target})
            elif not (preset.get("remote_host") or "").strip():
                plans.append({**brain, "mode": "swap", "brain": True,
                              "target": target})
        return plans

    async def _route_model(self, run: _DelegateRun, *,
                           exclude_presets: set[str] | None = None) -> ToolResult | None:
        """Try strength candidates in catalog order, then the preferred brain."""
        model = run.model
        if model is None:
            from tools.model.catalog import (
                ModelUse,
                _live_routes,
                live_slot,
                live_strength_fallbacks,
            )
            plans = await self._route_plans(run)
            failures = []
            failed_presets = set(exclude_presets or ())
            for plan in plans:
                if plan.get("preset") in failed_presets:
                    continue
                if plan.get("mode") != "swap":
                    if plan.get("mode") == "cloud":
                        model, run.routed = plan["alias"], True
                        run.route_preset = plan["preset"]
                        break
                    if not plan.get("preset"):
                        # Legacy custom strength_route result: already probed by
                        # the caller's router, with no catalog identity to check.
                        model, run.routed = plan["alias"], True
                        break
                    if plan.get("brain"):
                        current = await live_slot(run.ctx.config, slot="brain")
                    else:
                        current = next((r for r in await _live_routes(run.ctx.config)
                                        if r.get("preset") == plan.get("preset")), None)
                    if current and current.get("preset") == plan.get("preset"):
                        model = plan.get("target") or current["alias"]
                        run.routed = True
                        run.route_preset = str(plan["preset"])
                        break
                    preset_cfg = ((run.ctx.config.get("models") or {})
                                  .get("presets") or {}).get(plan["preset"]) or {}
                    if (preset_cfg.get("remote_host") or "").strip():
                        failures.append(f"remote preset '{plan['preset']}' went offline")
                        failed_presets.add(plan["preset"])
                        continue
                    # An earlier failed swap may have evicted this formerly-live
                    # candidate. Turn its stale live plan into a real load attempt.
                    plan = {**plan, "mode": "swap",
                            "alias": preset_cfg.get("alias") or plan["alias"]}
                if (getattr(run.ctx, "owner", None) is not None
                        and not getattr(run.ctx, "is_admin", False)):
                    failures.append(f"preset '{plan['preset']}' needs a GPU swap "
                                    "(admin-only for shared-host safety)")
                    continue
                await _progress(run.ctx, f"route: {run.wanted} → swapping in "
                                         f"'{plan['preset']}' (loading takes a "
                                         "moment)…")
                # A specialist may need the brain's GPUs. Restore whatever this
                # attempt evicted before trying the next candidate.
                swap_started = time.monotonic()
                run.ctx._allow_brain_evict = True
                try:
                    res = await ModelUse().execute(
                        {"preset": plan["preset"], "swap": True,
                         "include_brain": True}, run.ctx)
                finally:
                    run.ctx._allow_brain_evict = False
                run.evicted = list((res.result or {}).get("evicted") or [])
                launch = res.result or {}
                launch_state = str(launch.get("status") or launch.get("state") or "")
                ok = (res.status == "ok"
                      and (not launch.get("hint") or launch_state == "starting"))
                if ok:
                    try:
                        wait_s = float(run.cfg.get("swap_wait_s", 120))
                    except (TypeError, ValueError):
                        wait_s = 120.0
                    deadline = time.monotonic() + max(0.0, wait_s)
                    confirmed = None
                    poll_delay = 0.5
                    while time.monotonic() < deadline:
                        current = await _confirm_swapped_preset(run.ctx.config, plan)
                        if current:
                            strengths = current.get("strengths") or []
                            if plan.get("brain") or (plan.get("allround")
                                                     and "allround" in strengths) \
                                    or (not plan.get("allround")
                                        and run.wanted in strengths):
                                confirmed = current
                                break
                        await asyncio.sleep(poll_delay)
                        poll_delay = min(2.0, poll_delay * 2)
                    ok = confirmed is not None
                probe_error = None
                if ok and confirmed is not None:
                    preset_cfg = ((run.ctx.config.get("models") or {})
                                  .get("presets") or {}).get(plan["preset"]) or {}
                    served = (confirmed.get("serving")
                              or preset_cfg.get("served_id") or "")
                    try:
                        probe_wait_s = float(run.cfg.get("generation_probe_wait_s", 60))
                    except (TypeError, ValueError):
                        probe_wait_s = 60.0
                    probe_error = await _generation_probe(
                        preset_cfg, served, max(0.0, probe_wait_s))
                    ok = probe_error is None
                run.swaps.append({
                    "preset": plan["preset"],
                    "load_s": max(0.0, time.monotonic() - swap_started - launch.get("restore_s", 0)),
                    "outcome": "ready" if ok else ("probe_failed" if probe_error else "load_failed"),
                })
                if ok and confirmed is not None:
                    model = plan.get("target") or confirmed["alias"]
                    run.routed = True
                    run.route_preset = str(plan["preset"])
                    run.swap_note = (f"'{plan['preset']}' was swapped onto its "
                                     f"slot for this {run.wanted} task (the slot's "
                                     "previous model was stopped)")
                    await _progress(run.ctx, f"'{plan['preset']}' loaded and answered "
                                             f"the generation probe — running the "
                                             f"{run.wanted} task", ok=True)
                    break

                if probe_error:
                    log.warning("post-swap generation probe failed for '%s': %s",
                                plan["preset"], probe_error)
                    error = (f"specialist '{plan['preset']}' failed its "
                             f"generation probe: {probe_error}")
                else:
                    error = (f"could not swap in '{plan['preset']}' "
                             f"({res.error or launch.get('status')})")
                # ModelUse may already have rolled back a launch error. A failed
                # restore is fatal: no fallback may touch unknown GPU state.
                prior_restore = launch.get("restore")
                notes = await run.restore(launch if prior_restore is not None else None)
                run.evicted = []
                run.swap_back_note = "; ".join(notes)
                failed = [n for n in notes if n.startswith("FAILED")]
                if failed:
                    error += "; restore failed: " + run.swap_back_note
                    await _progress(run.ctx, error, ok=False)
                    return ToolResult(
                        status="error", tool_name=self.name,
                        result={"status": "error", "preset": plan["preset"],
                                "probe_error": probe_error,
                                "swap_back": run.swap_back_note}, error=error)
                failures.append(error)
                failed_presets.add(plan["preset"])
                await _progress(run.ctx, error + " — trying the next preset",
                                ok=False)

            if failures:
                run.swap_note = "; ".join(
                    failures + ([run.swap_note] if run.swap_note else []))
            if model is None and failures:
                # No catalog brain was available (legacy/minimal configs). The
                # runtime's default brain remains the honest final fallback.
                await _progress(run.ctx, "all priority routes failed — using the "
                                         "default brain", ok=False)
            if model and run.routed:
                run.fallback_aliases = await live_strength_fallbacks(
                    run.ctx.config, run.wanted, model,
                    primary_preset=run.route_preset,
                    exclude_presets=failed_presets)
                await _progress(run.ctx, f"route: {run.wanted} → {model}")
        run.model = model
        return None

    def _resolve_tools_budget_verify(self, run: _DelegateRun) -> ToolResult | None:
        """Phase — resolve the child's toolset (rejecting a set that can
        neither produce files nor is read-only throughout), sub-budget, and
        explicit verify gate. Returns the error ToolResult for the
        helpless-toolset override, None otherwise."""
        run.tools = (run.args.get("tools") or run.cfg.get("tools")
                     or _default_tools_for(run.wanted))
        listed = set(map(str, run.tools))
        if not (listed & _MUTATION_TOOLS) \
                and not (listed and listed <= _READ_ONLY_TOOLS):
            return ToolResult(
                status="error", result=None, tool_name=self.name,
                error="the child tool-set has no way to produce files and is "
                      "not a pure read-only set either — add at least one of "
                      "fs.write / fs.edit / code.patch / code.run, make every "
                      "listed tool read-only (fs.read/fs.list/fs.find/fs.grep, "
                      "code.check, llm.call, web.search/web.fetch/web.request), "
                      "or drop the override for the default coding set")
        run.budget = run.args.get("budget") or run.cfg.get("budget")
        if run.budget is None:
            # Coding-appropriate default: implement + test + fix + verify
            # doesn't fit in the fleet-wide fan-out default (8) — a capped-out
            # child returns half-done work and the brain re-does it inline,
            # paying the wall-clock twice. Only iterations; cost/tokens/wall
            # still inherit the parent's remaining allowance.
            run.budget = {"max_iterations": int(run.cfg.get("default_iterations") or 24)}
        run.verify = run.args.get("verify") or run.cfg.get("verify")   # gate on tests when given
        return None

    def _attach_orientation_pack(self, run: _DelegateRun) -> None:
        """Phase — prefix the task with the orientation pack (skipped on
        fresh=True de-anchored retries)."""
        # Orientation pack: repo map + project instructions (AGENTS.md & co) —
        # the child starts with an empty context and would otherwise burn its
        # first iterations rediscovering the layout (runtime/context_pack.py).
        # Skipped on fresh=True: a de-anchored retry must see ONLY the task —
        # the pack carries the framing of the approach that already failed.
        if not run.args.get("fresh"):
            from runtime.context_pack import coding_context
            pack = coding_context(getattr(run.ctx, "work_root", None),
                                  run.ctx.config)
            if pack:
                run.task = pack + "\n\nTASK:\n" + run.task

    async def _resolve_resumed_worktree(
        self, run: _DelegateRun, resume_id: str, isolated_arg: object, isolated: bool,
    ) -> ToolResult | None:
        """Resolve and revalidate a resumed child session's workspace before
        provisioning anything new."""
        sess_fn = _spawn_session_fn(run.ctx, "session_info")
        if sess_fn is None:
            # Bare custom spawn wrapper without session introspection: never
            # fabricate a fresh worktree on resume; let the wrapper inherit.
            return None
        sess = sess_fn(resume_id)
        if sess is None:
            return ToolResult(
                status="error", result=None, tool_name=self.name,
                error=f"unknown resume_id '{resume_id}' — start a fresh "
                      "delegation without resume_id")
        prev_wt = (sess.get("meta") or {}).get("worktree")
        if isinstance(prev_wt, dict) and prev_wt.get("path"):
            if isolated_arg is False:
                return ToolResult(
                    status="error", result=None, tool_name=self.name,
                    error=(f"session '{resume_id}' belongs to isolated worktree "
                           f"'{prev_wt['path']}' — omit isolated=false to keep "
                           "working in that worktree, or omit resume_id to "
                           "start a new delegation in the main workspace"))
            valid_wt, reason = await _revalidate_worktree(prev_wt)
            if valid_wt is None:
                return ToolResult(
                    status="error", result=None, tool_name=self.name,
                    error=(f"cannot resume isolated session '{resume_id}': "
                           f"{reason}. Recovery: start a fresh isolated "
                           "delegation without resume_id to create a new "
                           "worktree, or run without isolation in the main "
                           "workspace."))
            run.wt = valid_wt
            run.wt_reused = True
            return None
        if isolated:
            return ToolResult(
                status="error", result=None, tool_name=self.name,
                error=(f"session '{resume_id}' was not started in an isolated "
                       "worktree — omit isolated to continue in its original "
                       "workspace, or omit resume_id to create a new isolated "
                       "worktree"))
        return None

    async def _maybe_make_worktree(self, run: _DelegateRun) -> ToolResult | None:
        """Phase — isolated mode: reuse a resumed session's retained worktree,
        or create a throwaway git worktree for a fresh isolated delegation.
        Returns the error ToolResult when isolation can't be satisfied."""
        isolated_arg = run.args.get("isolated")
        isolated = (bool(run.cfg.get("isolated", False))
                    if isolated_arg is None else bool(isolated_arg))
        resume_id = (run.args.get("resume_id") or "").strip() or None
        if resume_id:
            return await self._resolve_resumed_worktree(
                run, resume_id, isolated_arg, isolated)
        if isolated:
            run.wt = await _make_worktree(run.ctx)
            if run.wt.get("error"):
                return ToolResult(status="error", result=None, tool_name=self.name,
                                  error=run.wt["error"])
        return None

    def _attach_auto_verify(self, run: _DelegateRun) -> None:
        """Phase — auto-verify: attach the workspace's standard test command
        as the verify gate when none was passed or configured."""
        # Auto-verify (tools.code.delegate.auto_verify, default on): when no
        # explicit check was passed or configured, attach the workspace's
        # standard test command if it advertises one — executed tests as the
        # ground-truth done-check instead of the child's self-report. In
        # isolated mode the worktree has no untracked .venv, so detection
        # skips the local-venv command variant.
        if run.verify is None and bool(run.cfg.get("auto_verify", True)):
            run.auto_verify = _detect_verify_command(
                getattr(run.ctx, "work_root", None), local_venv=not run.wt)
            if run.auto_verify:
                # A full project suite outlives the verifier's default 180s
                # check timeout (ours takes minutes) — auto-attached checks
                # get their own, larger one. Note the baseline pre-run also
                # runs the command once before the child starts (pre-existing
                # red detection); on huge suites pin a focused command via
                # tools.code.delegate.verify instead.
                try:
                    _vto = int(run.cfg.get("verify_timeout_s", 600))
                except (TypeError, ValueError):
                    _vto = 600
                run.verify = {"command": run.auto_verify, "timeout_s": _vto}

    def _apply_allow_test_edits(self, run: _DelegateRun) -> None:
        """Phase — fold caller-declared tamper exceptions (allow_test_edits)
        into the verify gate as verify.unprotect."""
        # Caller-declared tamper exceptions (allow_test_edits): the CALLING
        # brain — never the child, the arg is not in the child's toolset —
        # names relative test/check paths the TASK legitimately modifies
        # (live: "adjust the test so it checks the new name" — the specialist
        # edited test_service.py exactly as instructed and the verify gate's
        # tamper protection killed the run as "not converging"). Lands as
        # verify.unprotect on both the explicit and the auto_verify path;
        # every other protected file keeps full protection. Non-list shapes
        # are ignored — a bad value must never widen the exception.
        verify = run.verify
        _allow = run.args.get("allow_test_edits")
        if verify is not None and isinstance(_allow, list) and _allow:
            if isinstance(verify, str):
                verify = {"command": verify}
            if isinstance(verify, dict):
                # Normalize into the snapshot-key shape here too (strip "./",
                # posix separators) — the verify gate re-normalizes with the
                # work root for absolute paths, but the cheap cases are fixed
                # at the source so the declared list reads clean in the trace.
                from runtime.verify import normalize_exempt_path
                _normed = [normalize_exempt_path(p) for p in _allow]
                verify = {**verify,
                          "unprotect": [p for p in _normed if p]}
        run.verify = verify

    async def _prepare_authored_check(self, run: _DelegateRun) -> None:
        """Phase — specialist-authored check: when no ground-truth command
        exists, append the mandatory check-authoring block to the task and
        capture the red→green baseline ref BEFORE the child runs."""
        # Specialist-authored check (agent.verify_delegate_authored_check,
        # default on): still no ground-truth command (nothing passed,
        # configured, or auto-detected) → the task gains a mandatory block:
        # the specialist FIRST writes a small check encoding the task's
        # examples/acceptance criteria, then ends its report with a final
        # `CHECK: <command>` line the harness re-runs mechanically below.
        # Needs a workspace — the contract is "write the check INTO the
        # workspace" and the re-run is confined to it.
        run.want_authored_check = (
            run.verify is None
            and bool(getattr(run.ctx, "work_root", None))
            and _authored_check_enabled(run.ctx.config))
        if run.want_authored_check:
            run.task = run.task + "\n\n" + _AUTHORED_CHECK_INSTRUCTION

        # Red→green baseline (audit 2026-10-06 #4): capture the pre-change
        # git ref BEFORE the child runs — the authored check only counts as
        # verified when it FAILS on this tree.
        run.baseline = (await _authored_check_baseline(run.wt, run.ctx)
                        if run.want_authored_check else (None, None))

    def _resolve_worker_base(self, run: _DelegateRun) -> None:
        """Phase — worker mode: resolve the lean worker prompt as the child's
        base system prompt when agent.worker_prompt is on."""
        # Worker mode (agent.worker_prompt, shipped on): the child gets the
        # lean worker prompt (prompts/worker.md + the tag module for `wanted`)
        # as its base system prompt instead of the full orchestrator gate
        # prompt, whose routing doctrine a worker must never follow. None →
        # pre-flag behavior (gate prompt).
        if bool((run.ctx.config.get("agent") or {}).get("worker_prompt", False)):
            from runtime import worker_prompt as _worker_prompt
            run.worker_base = _worker_prompt.resolve(run.wanted, run.ctx.config)

    async def _spawn_child(self, run: _DelegateRun) -> None:
        """Phase — spawn the specialist child. The execute() outer finally
        restores evicted models after authored checks and review."""
        resume_id = (run.args.get("resume_id") or "").strip() or None
        # A scratch-only parent has work_root=None; its tmp_root IS the visible
        # workspace. On resume with no revalidated worktree, pass None so the
        # child session keeps its saved work_root rather than overriding it.
        if run.wt:
            child_root = run.wt["path"]
        elif resume_id:
            child_root = None
        else:
            child_root = (getattr(run.ctx, "work_root", None)
                          or getattr(run.ctx, "tmp_root", None))
        from runtime.tool_base import role_sampling
        # Optional spawn sampling is omitted when empty so older custom
        # wrappers keep working. §4b: the specialist's own preset
        # profile.role_temperature wins for tags it pins (global as fallback).
        _rs = dict(role_sampling(run.ctx.config, run.wanted, model=run.model)
                   or {})
        if run.model and run.fallback_aliases:
            _rs["fallbacks"] = [{run.model: run.fallback_aliases}]
        elif run.evicted:
            # No verified target survived the swap: never retry a dead port
            # or let an evicted brain answer through a static proxy chain.
            _rs["disable_fallbacks"] = True
        started = time.monotonic()
        run.child = await run.ctx.spawn(
            run.task, tools=run.tools, model=run.model,
            name=_child_label(run), budget=run.budget, verify=run.verify,
            **({"sampling": _rs} if _rs else {}),
            **({"base_system": run.worker_base}
               if run.worker_base else {}),
            work_root_path=child_root,
            **({"tool_expansion": True,
                "tool_ceiling": _expandable_tools_for(run.wanted)}
               if "tools.load" in run.tools else {}),
            **({"resume_id": resume_id} if resume_id else {}))
        run.children.append({"preset": run.route_preset or None,
                             "elapsed_s": time.monotonic() - started,
                             "ok": run.child.get("status") == "ok"})
        if run.wt and isinstance(run.child, dict) and run.child.get("child_id"):
            upd = _spawn_session_fn(run.ctx, "update_session_meta")
            if upd is not None:
                upd(run.child["child_id"], worktree=dict(run.wt))

    async def _maybe_fallback_from_cloud(self, run: _DelegateRun) -> None:
        """When an auto-routed cloud specialist is denied/blocked or errors
        before modifying files, fall through to the next priority route."""
        if (run.child.get("status") == "ok"
                or not run.route_preset.startswith("cloud:")
                or run.args.get("model") or run.cfg.get("model")
                or run.child.get("files_changed")
                or run.wt_reused):
            return
        failed_cloud = run.route_preset
        failed_err = run.child.get("error") or run.child.get("status")
        prev_model, prev_child = run.model, run.child
        run.model, run.routed, run.route_preset = None, False, ""
        run.fallback_aliases = []
        route_err = await self._route_model(run, exclude_presets={failed_cloud})
        if route_err is not None or not run.model or run.model == prev_model:
            run.model, run.child, run.route_preset = prev_model, prev_child, failed_cloud
            run.routed = True
            return
        await _progress(run.ctx,
                        f"cloud specialist '{failed_cloud[6:]}' unavailable "
                        f"({failed_err}) — falling back to {run.model}",
                        ok=False)
        await self._spawn_child(run)

    async def _rerun_authored_check(self, run: _DelegateRun) -> None:
        """Phase — mechanically re-run the specialist's authored `CHECK:
        <command>` line through the verify sandbox (parsed from the RAW
        answer)."""
        # Authored-check re-run: the specialist's report ends with
        # `CHECK: <command>` → execute it mechanically through the SAME
        # sandbox as an auto_verify command (runtime.verify.run_authored_check
        # — fail-closed, scrubbed env, confined to the work dir; the command
        # is model-written, never run raw). The exit code becomes the
        # delegation's deterministic `verified` verdict — the brain reads one
        # line instead of judging the specialist's self-report. Parsed from
        # the RAW answer (the cutoff envelope may have truncated the tail).
        if run.want_authored_check:
            check_cmd = _parse_check_command(str(run.child.get("answer") or ""))
            if check_cmd:
                run.authored_check = await _run_authored_check(
                    check_cmd, run.wt, run.ctx, run.baseline)

    async def _review_result(self, run: _DelegateRun) -> None:
        """Phase — independent review: an ok delegation gets a fresh-context
        verdict from the strongest available model (advisory; the
        deterministic `verified` flag stays the hard signal)."""
        # Independent review (agent.verify_delegate_review, default on):
        # judgment of the result moves OFF the brain — the weakest model in
        # the loop — to the strongest available: a live verify-tagged slot →
        # the specialist that did the work (fresh context: it sees the report
        # and evidence, never its own reasoning trace) → the allround slot.
        # Advisory, attached as `review`; the deterministic `verified` flag
        # above stays the hard signal. Skipped when the child ran on the
        # brain (nothing stronger to ask) or errored.
        if (run.child.get("status") == "ok" and run.model
                and bool((run.ctx.config.get("agent") or {}).get(
                    "verify_delegate_review", True))):
            from runtime.verify import review_delegation
            from tools.model.catalog import route_strength as _route
            try:
                verify_alias = await _route(run.ctx.config, "verify")
            except Exception:
                verify_alias = None
            try:
                work_route = await _route(run.ctx.config, run.wanted)
            except Exception:
                work_route = None
            # Independent review has no confirmation prompt. A delegation
            # approval does not authorize sending its result to another provider.
            from runtime import cloud_gate
            aliases = [a for a in (verify_alias, run.model, work_route) if a
                       and (not cloud_gate.model_scope(run.ctx.config)
                            or cloud_gate.is_local_alias(a, run.ctx.config))]
            if aliases:
                await _progress(run.ctx, "reviewing the result on the "
                                         f"{aliases[0]} model…")
                run.review = await review_delegation(
                    str(run.args.get("task") or ""),
                    str(run.child.get("answer") or ""),
                    {"verify_command": run.child.get("verify_command"),
                     "verified": (run.authored_check["verified"]
                                  if run.authored_check
                                  else run.child.get("verified")),
                     "authored_check": run.authored_check,
                     "files_changed": run.child.get("files_changed") or []},
                    run.ctx.config, aliases=aliases,
                    private_taint=getattr(run.ctx, "private_taint", False),
                    share_private=getattr(run.ctx, "share_private", False))

    async def _assemble_result(self, run: _DelegateRun) -> ToolResult:
        """Phase — assemble the delegation result dict (verified flag,
        review/verify hints, routing and swap notes, isolation report,
        brain-landing warnings, tamper remedy) and the final ToolResult."""
        child = run.child
        result = {
            "agent": _child_label(run),
            "model": run.model or "(default brain)",
            "status": child.get("status"),
            "verified": (run.authored_check["verified"] if run.authored_check
                         else child.get("verified")),   # True/False/None
            "verify_command": child.get("verify_command"),
            "files_changed": child.get("files_changed") or [],
            "answer": run.answer,
            "sub_run_id": child.get("run_id"),
            "budget": child.get("budget"),
        }
        if child.get("child_id"):
            result["child_id"] = child["child_id"]
        if run.authored_check:
            result["authored_check"] = run.authored_check
        if run.review:
            result["review"] = run.review
            if run.review["verdict"] == "fail":
                issues = "; ".join(run.review["issues"]) or "no details"
                result["review_warning"] = (
                    f"independent review ({run.review['model']}) FAILED this "
                    f"result: {issues} — re-delegate to the specialist with "
                    "these issues as explicit requirements (preferred). Any "
                    "verification you do yourself must be read-only "
                    "(code.check / fs.read) — do NOT fix files inline, "
                    "fixes go through re-delegation.")
        if run.cutoff_hint:
            result["hint"] = run.cutoff_hint
        if run.auto_verify:
            result["verify_auto"] = (
                f"no verify given — auto-attached the workspace's standard "
                f"check `{run.auto_verify}` (tools.code.delegate.auto_verify)")
        elif (run.authored_check is None and run.verify is None
              and run.task_smells_testable
              and bool(run.cfg.get("verify_nudge", True))):
            if run.want_authored_check:
                result["verify_hint"] = (
                    "the specialist was asked to author a check and end its "
                    "report with a `CHECK: <command>` line but didn't — this "
                    "report is unverified self-report. Re-delegate (the "
                    "contract is mandatory), or verify the acceptance "
                    "criteria yourself before trusting the result.")
            else:
                result["verify_hint"] = (
                    "this task smells testable but went out WITHOUT a "
                    "ground-truth check — if it has a pass/fail command, "
                    "re-delegate with verify='<command>' (or pin "
                    "tools.code.delegate.verify). A coding loop gated on real "
                    "tests is the difference between 'looks done' and 'is done'.")
        if run.routed:
            result["routed"] = (f"picked by preset strengths — the "
                                f"{run.wanted}-strong specialist, not the "
                                "default brain")
        if run.worker_base:
            # Observability for the worker-prompt A/B: the eval trace shows
            # which prompt the child actually ran on.
            result["worker_prompt"] = "lean worker prompt (agent.worker_prompt is on)"
        if run.swap_note:
            result["swap"] = run.swap_note
        if run.swap_back_note:
            result["swap_back"] = run.swap_back_note
        if run.wt:
            iso = await _worktree_report(run.wt)
            result["isolation"] = iso
            if iso.get("cleaned_up") and child.get("child_id"):
                upd = _spawn_session_fn(run.ctx, "update_session_meta")
                if upd is not None:
                    upd(child["child_id"],
                        worktree={**run.wt, "cleaned_up": True})
        if not run.model:
            result["note"] = ("no coder alias configured (tools.code.delegate.model) "
                              "and no coding-strong specialist live; ran on the "
                              "default brain. Serve a coder and tag its preset "
                              "'coding' (or set the alias) to get the offload benefit.")
        # Warn (never block) when the run landed on the brain AND the live
        # specialist isn't a coding model either — the slot is swappable, so a
        # delegate may have landed on e.g. the research preset. A strength-routed
        # pick IS the coding model — no warning. Resolution failure → no note.
        if not run.routed:
            try:
                from tools.model.catalog import live_slot as _live_slot
                slot = await _live_slot(run.ctx.config)
            except Exception:
                slot = None
            if slot and "coding" not in (slot.get("strengths") or []):
                _str = ", ".join(slot.get("strengths") or []) or "unknown"
                note = (f"note: the specialist is currently {slot['serving']} "
                        f"(strengths: {_str}) — review this output critically; it is "
                        "not the coding model.")
                result["note"] = f"{result['note']} {note}" if result.get("note") else note
        if child.get("error"):
            # Keep the full child/proxy error in the result and journal it; a
            # disabled fallback must never hide the original specialist failure.
            log.warning("specialist child on %s failed: %s", run.model,
                        str(child["error"])[:2000])
            result["error"] = child["error"]
        ok = child.get("status") == "ok"
        _err = None if ok else (child.get("error") or child.get("status"))
        if not ok and child.get("verify_tampered"):
            # Undeclared protected-file edits killed the child as tampering
            # (j-space-loop live validation 2026-10-05, child unverified on
            # an INSTRUCTED test edit — the brain had no idea a declaration
            # would fix it and retried blindly into the stall hard-stop).
            # Name the files and the remedy in the error itself, with BOTH
            # readings honest: undeclared edit = possible test-weakening
            # (the guard's job); legitimate task edit = declare it. The
            # brain can act even under stall hard-stop — the hard-stop
            # message still offers specialist.delegate.
            _tp = [str(f) for f in child["verify_tampered"][:10]]
            result["tamper_hint"] = (
                "the verify gate killed the run as TAMPERING — protected "
                f"test/check files changed: {', '.join(_tp)}. Two readings: "
                "an undeclared edit is possible test-weakening (the guard's "
                "job — then the tests must stay untouched); but when the "
                "task legitimately requires those edits, re-issue the "
                f"delegation with allow_test_edits: {_tp} and the same "
                "task.")
            _err = (f"{_err} — if the task legitimately requires those "
                    f"edits, re-issue the delegation with allow_test_edits: "
                    f"{_tp}")
        return ToolResult(status="ok" if ok else "error", result=result,
                          tool_name=self.name,
                          routing=run.routing(),
                          error=_err)
