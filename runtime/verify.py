"""Verifier gate for supervised runs.

A run with a `verify` check isn't "done" when the model stops — the check must
pass first. This module holds the check execution (sandboxed like code.run),
the tamper detection on protected test files, and the vacuous-pass guard.

Split out of runtime/loop.py — AgentRuntime composes this via VerifyMixin;
the host class must provide self.config.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shlex
import shutil
import tempfile
from pathlib import Path, PurePosixPath

from runtime.sandbox_limits import limit_tasks

from .proc import run as proc_run
from .tool_base import sandbox_missing, scrub_env

# Default set of files a verifier owns and the agent must NOT edit to "pass":
# test modules + pytest conftest. Snapshotted before the run; a change = tampering.
_DEFAULT_VERIFY_PROTECT = ["**/test_*.py", "**/*_test.py", "**/tests/**/*.py", "**/conftest.py"]
# A "green" check that actually executed nothing — the classic way to fake a pass.
_VACUOUS_VERIFY_RE = re.compile(r"no tests ran|collected 0 items|=+ *0 passed", re.I)
# Baseline-run failures that mean "the check never really ran on the old
# tree" (its script imports a helper the overlay didn't carry, or names a
# file the old tree lacks) — not evidence of red (audit 2026-10-11 #1).
_BASELINE_ENV_FAIL_RE = re.compile(
    r"ModuleNotFoundError|ImportError|No such file or directory|"
    r"command not found", re.I)


def _legacy_protect_match(rel: PurePosixPath, pattern: str) -> bool:
    """Approximate full_match on <3.13, including zero-directory ** matches."""
    variants = [pattern]
    if "/**/" in pattern:
        variants.append(pattern.replace("/**/", "/"))
    variants += [v[3:] for v in tuple(variants) if v.startswith("**/")]
    return any(rel.match(v) for v in variants)


def normalize_exempt_path(path, work_root=None):
    """One declared unprotect/allow_test_edits path into the SAME shape the
    tamper snapshot keys use (relative to the work root, PurePosixPath
    as_posix, no leading "./") — so "test_service.py", "./test_service.py"
    and "tests/../test_service.py" all hit the same snapshot key. Absolute
    paths are relativized against the work root when possible. Returns None
    for a path that can never match (empty, or absolute and outside the
    root) — the caller keeps it out of the exemption set (protection holds)
    and reports it as unmatched."""
    s = str(path).strip()
    if not s:
        return None
    if os.path.isabs(s):
        if not work_root:
            return None
        try:
            s = str(Path(s).resolve().relative_to(Path(work_root).resolve()))
        except (ValueError, OSError):
            return None
    s = PurePosixPath(s).as_posix()
    while s.startswith("./"):
        s = s[2:]
    return s if s and s != "." else None


def _verify_sig(report: str) -> str:
    """A stable fingerprint of a verifier failure, ignoring run-to-run noise
    (durations, counts, tmp paths, addresses). Same fingerprint twice => the
    agent is stuck on the identical failure, i.e. making no progress."""
    s = re.sub(r"/tmp/\S+|0x[0-9a-fA-F]+", "", report or "")
    s = re.sub(r"\d+", "", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()[:16]


async def run_check(command, cwd, timeout, config):
    """Run a check command in the same posture as code.run (firejail, no
    network), confined to the work dir. Returns (exit_code, combined_output).

    Module-level so non-loop callers get byte-identical sandbox/timeout
    semantics: the delegate's specialist-authored CHECK line is model-written
    too and must be confined exactly like an auto_verify command — never run
    bare (fail-closed when the sandbox binary is missing)."""
    cfg = (config.get("tools", {}).get("code", {}) or {}).get("run", {}) or {}
    prefix = cfg.get("sandbox_prefix")
    if prefix is None:
        from tools.code.run import _cpu_limit, _home_blacklist, _private_home
        cwd = str(Path(cwd).resolve())
        prefix = ["firejail", "--quiet", "--noprofile", "--private-tmp",
                  "--net=none", *_private_home(cwd), f"--private-cwd={cwd}",
                  f"--whitelist={cwd}", "--read-only=/", f"--read-write={cwd}",
                  "--rlimit-nproc=256", _cpu_limit(timeout), *_home_blacklist(cwd)]
    missing = sandbox_missing(prefix)
    if missing:
        # Fail closed: the check command is model-influenced, and there's no
        # confirmation hook on this path — never run it bare just because the
        # sandbox binary isn't installed. (sandbox_prefix: [] is the explicit
        # operator opt-in to bare checks and passes through above.)
        return 126, (f"verifier refused: sandbox '{missing}' not found on PATH, "
                     "and running the check WITHOUT a sandbox is not allowed "
                     f"ungated. Install it (e.g. pacman -S {missing}) or set "
                     "tools.code.run.sandbox_prefix to [] to run checks bare.")
    if cfg.get("sandbox_prefix") is None:
        prefix = limit_tasks(prefix)
    # Scrub the orchestrator's secrets (same rule as code.run) — the check
    # command is model-influenced and its output goes back to the model.
    env = scrub_env(os.environ.copy())
    env.update({k: str(v) for k, v in (cfg.get("default_env") or {}).items()})
    argv = list(prefix) + ["bash", "-c", command]
    try:
        rc, out, err = await proc_run(argv, cwd=str(cwd), env=env,
                                      timeout=timeout)
    except TimeoutError:
        return 124, f"verifier timed out after {timeout}s"
    except Exception as e:
        return 127, f"verifier could not start: {e}"
    text = (out.decode("utf-8", "replace") + err.decode("utf-8", "replace")).strip()
    return rc, text


async def run_authored_check(command, work_root, config, baseline_root=None):
    """Run a specialist-authored CHECK command (the delegate no-test-suite
    flow) through the verify sandbox above. Returns the result dict attached
    to the delegation envelope: verified is True only on a real exit 0 — the
    vacuous-pass guard applies, same as the loop's verify gate. There is no
    tamper baseline here (the specialist authored the check itself); the
    guard against a fake green is the sandboxed re-execution plus vacuity.

    Red→green discrimination (audit 2026-10-06 #4): with baseline_root (the
    pre-change tree — the delegate captures the pre-spawn git ref), a check
    that ALSO exits 0 there never discriminated the change, so it is not
    evidence: verified flips to False with a note. No git baseline → the
    note says discrimination was unverifiable and verified stands."""
    vcfg = (config.get("agent", {}) or {}).get("verify", {}) or {}
    try:
        timeout = int(vcfg.get("timeout_s", 180))
    except (TypeError, ValueError):
        timeout = 180
    cwd = Path(work_root) if work_root else Path(".")
    code, out = await run_check(command, cwd, timeout, config)
    tail = "\n".join((out or "").splitlines()[-40:])[-4000:]
    result = {"command": command, "exit_code": code,
              "verified": code == 0 and not _VACUOUS_VERIFY_RE.search(out or ""),
              "output": tail}
    if code == 0 and not result["verified"]:
        result["note"] = ("the check exited 0 but executed NO tests — a "
                          "vacuous pass is not verification")
    if result["verified"]:
        if baseline_root:
            bcode, bout = await run_check(command, Path(baseline_root),
                                          timeout, config)
            result["baseline_exit_code"] = bcode
            if bcode == 0 and not _VACUOUS_VERIFY_RE.search(bout or ""):
                result["verified"] = False
                result["note"] = (
                    "the check also exits 0 on the PRE-change tree — it "
                    "does not discriminate the change it claims to verify "
                    "(red→green required); not counted as verified")
            elif bcode != 0 and _BASELINE_ENV_FAIL_RE.search(bout or ""):
                result["baseline_note"] = (
                    "the baseline run failed on a missing import/file, not "
                    "on the change itself — red→green discrimination "
                    "unverifiable; verified stands on the sandboxed green")
        else:
            result["baseline_note"] = ("no git baseline — red→green "
                                       "discrimination unverifiable")
    return result


# ---- check baselines (git plumbing for red→green discrimination) -------------
# Moved here from tools/specialist/delegate.py (harness lessons §3): the
# acceptance ledger's per-increment clean state uses the same machinery —
# a check's baseline is the tree BEFORE the increment, captured on a
# throwaway index and materialized as a detached worktree for the
# discrimination run.

async def snapshot_tree_ref(repo: str) -> str | None:
    """A dangling commit capturing the CURRENT working tree (tracked +
    untracked files), built on a throwaway index so the user's real index
    and tree are untouched (audit 2026-10-11 #1). rev-parse HEAD is the
    wrong "before" state: agents rarely commit between steps, so
    pre-existing UNCOMMITTED work would be credited to the increment — the
    baseline must be the tree as it was when the increment started."""
    from tools.git.status import GIT_SAFE_FLAGS, _check_metadata, _config_refusal, _git_env
    root = Path(repo).resolve()
    try:
        _check_metadata(root, [root])
    except PermissionError:
        return None
    if await _config_refusal(root):
        return None
    fd, idx = tempfile.mkstemp(prefix="jaynet-snap-idx-")
    os.close(fd)
    # git refuses a ZERO-BYTE index ("index file smaller than expected") but
    # happily creates a missing one — unlink so `git add` starts fresh.
    Path(idx).unlink(missing_ok=True)
    env = {**_git_env(Path(repo)), "GIT_INDEX_FILE": idx,
           "GIT_AUTHOR_NAME": "JayNet", "GIT_AUTHOR_EMAIL": "jaynet@localhost",
           "GIT_COMMITTER_NAME": "JayNet",
           "GIT_COMMITTER_EMAIL": "jaynet@localhost"}
    try:
        rc, _, _ = await proc_run(["git", *GIT_SAFE_FLAGS, "-C", repo,
                                   "add", "-A"], env=env, timeout=60)
        if rc != 0:
            return None
        rc, tree_b, _ = await proc_run(["git", *GIT_SAFE_FLAGS, "-C", repo,
                                        "write-tree"], env=env, timeout=30)
        tree = tree_b.decode("utf-8", "replace").strip()
        if rc != 0 or not tree:
            return None
        rc, commit_b, _ = await proc_run(
            ["git", *GIT_SAFE_FLAGS, "-C", repo, "commit-tree", tree,
             "-m", "jaynet pre-increment baseline snapshot"],
            env=env, timeout=30)
        commit = commit_b.decode("utf-8", "replace").strip()
        return commit if rc == 0 and commit else None
    except (TimeoutError, OSError):
        return None
    finally:
        Path(idx).unlink(missing_ok=True)


async def baseline_check_tree(repo: str, ref: str, work_dir: str,
                              check_cmd: str) -> str | None:
    """The pre-change tree for a check's red→green run (audit 2026-10-06
    #4): a detached worktree at the baseline ref, overlaid with the files
    the check command references — the check script itself is usually NEW,
    so without the overlay it would "fail" on the baseline for the wrong
    reason (file-not-found) and fake discrimination. None when the worktree
    can't be built."""
    from tools.git.status import _git
    try:
        tokens = shlex.split(check_cmd)
    except ValueError:
        return None
    from runtime.paths import SANDBOX_DIR
    SANDBOX_DIR.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="jaynet-baseline-", dir=SANDBOX_DIR)
    rc, _, _ = await _git(Path(repo), "worktree", "add", "--detach",
                          tmp, ref)
    if rc != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    wd = Path(work_dir)
    for tok in tokens:
        if tok.startswith("-") or tok.startswith("/"):
            continue                        # flags and absolute paths
        src = wd / tok                      # relative references only
        try:
            if src.is_symlink() or not src.is_file():
                continue
            if not src.resolve().is_relative_to(wd.resolve()):
                continue
            dst = Path(tmp) / tok
            if dst.exists():
                continue                # tracked file the child MODIFIED —
                                        # the baseline keeps its OLD content
            if not dst.resolve().is_relative_to(Path(tmp).resolve()):
                continue                    # ../-shaped token
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        except OSError:
            continue
    return tmp


async def drop_baseline_tree(repo: str, path: str) -> None:
    """Remove the detached baseline worktree (best effort — a leftover is
    disk litter, not a hazard)."""
    from tools.git.status import _git
    await _git(Path(repo), "worktree", "remove", "--force", path)
    shutil.rmtree(path, ignore_errors=True)


# ---- delegation review (agent.verify_delegate_review) ------------------------
# Judgment of a finished delegation moves OFF the brain (the weakest model in
# the loop) onto the strongest available: a fresh-context reviewer turn sees
# only the task, the report, and the evidence — never the builder's reasoning
# trace, which keeps self-review honest on execution slips (forgotten
# requirements, claims the evidence contradicts). Shared blind spots remain a
# same-model limitation; pinning a verify-tagged preset gives a true second
# opinion. The deterministic `verified` flag (authored check / verify gate)
# is unchanged — this adds judgment, it doesn't replace ground truth.
_REVIEW_MAX_TOKENS = 4000     # verdict JSON is small; room for reasoning judges

_REVIEW_SYSTEM = (
    "You are verifying another agent's completed work. You did not do the "
    "work and see none of its reasoning — judge ONLY the report and the "
    "evidence below. A pass requires: every explicit requirement in the task "
    "is addressed, and the evidence is consistent with the report's claims. "
    "Missing, thin, or contradictory evidence is not a pass. Answer with JSON "
    'only: {"verdict": "pass"|"fail"|"unclear", "issues": ["..."], '
    '"confidence": 0.0-1.0}'
)

_TASK_CAP = 3000
_ANSWER_CAP = 5000


async def _default_review_call(config: dict, alias: str,
                               messages: list[dict]) -> dict:
    """One-shot completion through the LiteLLM proxy (same posture as the
    eval judge's model call: alias resolution, no header when the key is
    unset). Returns {status, content, served_model, error}."""
    import httpx

    from runtime.paths import LITELLM_BASE
    from tools.llm.cloud_models import resolve_model_alias
    base = str((config.get("orchestrator") or {}).get("litellm_base")
               or LITELLM_BASE).rstrip("/")
    key = os.environ.get("LITELLM_MASTER_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    body = {"model": resolve_model_alias(alias, config) or alias,
            "messages": messages, "temperature": 0.0,
            "max_tokens": _REVIEW_MAX_TOKENS,
            "response_format": {"type": "json_object"}}
    from runtime.cloud_gate import guard_model_request
    try:
        guard_model_request(config, body)
    except ValueError as e:
        return {"status": "error", "content": "", "served_model": "",
                "error": str(e)}
    try:
        async with httpx.AsyncClient(timeout=180) as client:
            r = await client.post(f"{base}/v1/chat/completions",
                                  json=body, headers=headers)
            r.raise_for_status()
            data = r.json()
    except Exception as e:
        return {"status": "error", "content": "", "served_model": "",
                "error": f"{type(e).__name__}: {e}"}
    return {"status": "ok",
            "content": data["choices"][0]["message"].get("content") or "",
            "served_model": str(data.get("model") or alias), "error": None}


def _parse_verdict(text: str) -> dict | None:
    """Tolerant JSON extraction of the review verdict (models sometimes wrap
    in prose/fences)."""
    import json
    text = (text or "").strip()
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        pass
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except (ValueError, TypeError):
            return None
    return None


# Authored-check lint (delta-fail investigation 2026-10-06): two specialists
# came home verified:true on checks that PROVED nothing —
# tb-huarong-dao-solver's `assert b[-1]==[...] or True` (a tautology; the
# solution was invalid — the brain's own later check caught it) and
# gaia-65afbc8a's `python3 -c "print('ok')"` with files_changed: []. These
# detectors are deliberately conservative: they fire on shapes that cannot
# fail or cannot be about the deliverable, never on real assertions.
_TAUTOLOGY_RES = (
    (re.compile(r"\bor\s+True\b"),
     "contains `or True` — the assertion can never fail"),
    (re.compile(r"\|\|\s*true\b"),
     "ends in `|| true` — the exit code is always 0"),
    (re.compile(r"\bassert\s+True\b"),
     "asserts the literal `True`"),
)


def _authored_check_cant_fail(command: str) -> str | None:
    """Why this specialist-authored check command can never fail, else None."""
    cmd = command or ""
    for rx, why in _TAUTOLOGY_RES:
        if rx.search(cmd):
            return why
    if (re.search(r"\bpython[0-9.]*\s+-c\b", cmd) and "print(" in cmd
            and "assert" not in cmd and "sys.exit" not in cmd
            and "raise" not in cmd):
        return ("a print-only python -c with no assertion — it exits 0 "
                "whatever the deliverable looks like")
    return None


# File shapes a task names as deliverables. Basename match on both sides —
# the check and files_changed may carry paths, the task may carry prose.
_TASK_OUTPUT_RE = re.compile(
    r"\b[\w][\w.-]*\.(?:json|py|txt|csv|tsv|md|ya?ml|toml|html?|xml|sql|sh|"
    r"js|ts|rs|go|c|h|cc|cpp|java|rb|lua|pl|pdf|png|jpe?g|wav|mp3|zip)\b")


def _task_named_outputs(task: str) -> set[str]:
    """Basenames of deliverable files the task text names."""
    return {m.rsplit("/", 1)[-1] for m in _TASK_OUTPUT_RE.findall(task or "")}


async def review_delegation(task: str, answer: str, evidence: dict,
                            config: dict, *, aliases: list[str],
                            call=None, private_taint: bool = False,
                            share_private: bool = False) -> dict | None:
    """Fresh-context review of a finished delegation. `aliases` are tried in
    order (the caller builds them: verify-tagged live slot → the specialist
    that did the work → the allround slot); the brain is deliberately never a
    candidate — the weakness this removes is the weakest model judging the
    strongest's work. None when no alias answered (review skipped, never
    fatal).

    Cloud posture (audit #24 C2): the payload is the user's task plus the
    specialist's report and evidence — private tool results included. Tools
    have no per-call confirm seam, so a tainted run restricts the chain to
    local aliases (same fail-safe as cloud_gate.privacy_refusal); an untainted
    run keeps the full chain, matching the child run's own spawn_gate
    outcome."""
    import time as _time
    call = call or _default_review_call
    from runtime import cloud_gate
    is_local_only = cloud_gate.local_only(config)
    if is_local_only or (private_taint and not share_private):
        reason = "local-only scope" if is_local_only else "privacy-tainted run"
        local = [a for a in aliases if cloud_gate.is_local_alias(a, config)]
        if len(local) < len(list(aliases)):
            logging.getLogger(__name__).info(
                "delegation review: cloud aliases dropped for %s (%s kept)",
                reason, local or "none")
        aliases = local
        if not aliases:
            logging.getLogger(__name__).warning(
                "delegation review skipped: no local alias available for %s",
                reason)
            return None
    ev_lines = []
    if evidence.get("verify_command"):
        ev_lines.append(f"- verify command: {evidence['verify_command']} "
                        f"(verified={evidence.get('verified')})")
    ac = evidence.get("authored_check")
    if ac:
        ev_lines.append(
            f"- authored check: `{ac.get('command')}` exit "
            f"{ac.get('exit_code')} verified={ac.get('verified')}\n"
            f"  output tail: {str(ac.get('output') or '')[-1500:]}")
    files = evidence.get("files_changed") or []
    ev_lines.append("- files changed: "
                    + (", ".join(map(str, files[:30])) or "(none reported)"))
    # Deterministic authored-check lint, BEFORE any model call (see the
    # detectors above): a check that cannot fail, or that never touches the
    # task's named deliverable, is not evidence — the review fails on the
    # spot instead of blessing it. files_changed missing a task-named
    # output is a FLAG (files written via shell don't always register), not
    # alone a fail — it goes into the evidence the model grades.
    _outs = _task_named_outputs(task)
    _changed = {str(f).rsplit("/", 1)[-1] for f in files}
    _missing = sorted(_outs - _changed)
    if _outs and _missing:
        ev_lines.append(
            "- NOTE: the task names deliverable file(s) "
            f"{', '.join(_missing)} but files_changed does not include "
            "them — weigh that against the report's completion claim.")
    if ac:
        _lint: list[str] = []
        _why = _authored_check_cant_fail(str(ac.get("command") or ""))
        if _why:
            _lint.append(f"authored check `{ac.get('command')}` {_why}")
        if _outs and not any(o in str(ac.get("command") or "") for o in _outs):
            _lint.append(
                "authored check references none of the task-named "
                f"deliverable file(s) ({', '.join(sorted(_outs))}) — it "
                "cannot be checking the deliverable")
        if _lint:
            if _missing:
                _lint.append(f"files_changed includes none of the "
                             f"task-named deliverable(s): {', '.join(_missing)}")
            log = logging.getLogger(__name__)
            log.warning("delegation review: authored check failed lint: %s",
                        "; ".join(_lint))
            return {"model": "authored-check-lint",
                    "verdict": "fail",
                    "issues": [str(i)[:200] for i in _lint][:10],
                    "confidence": 1.0, "latency_ms": 0}
    user = (f"TASK GIVEN TO THE AGENT:\n{str(task)[-_TASK_CAP:]}\n\n"
            f"AGENT'S FINAL REPORT:\n{str(answer)[:_ANSWER_CAP]}\n\n"
            "EVIDENCE:\n" + "\n".join(ev_lines))
    from runtime import caveman as _caveman
    messages = [{"role": "system", "content": _caveman.append(
        _REVIEW_SYSTEM, config, "model_to_model")},
                {"role": "user", "content": user}]
    last_err = "no alias resolved"
    for alias in dict.fromkeys(a for a in aliases if a):
        t0 = _time.monotonic()
        r = await call(config, alias, messages)
        if r.get("status") != "ok":
            last_err = r.get("error") or "call failed"
            continue
        verdict = _parse_verdict(r.get("content") or "")
        if not verdict or "verdict" not in verdict:
            last_err = "unparseable verdict"
            continue
        return {"model": r.get("served_model") or alias,
                "verdict": str(verdict.get("verdict") or "unclear"),
                "issues": [str(i)[:200]
                           for i in (verdict.get("issues") or [])][:10],
                "confidence": verdict.get("confidence"),
                "latency_ms": int((_time.monotonic() - t0) * 1000)}
    log = logging.getLogger(__name__)
    log.warning("delegation review skipped: %s", last_err)
    return None


class VerifyMixin:
    """The verifier-gate half of AgentRuntime (host must provide self.config)."""

    def _normalize_verify(self, verify):
        """A verify arg — a command string, or {command, protect?, max_checks?,
        timeout_s?, expected_exit?}, or {hook, ...} with an async callable —
        into a full spec, or None. Config agent.verify fills defaults.

        The hook form is for callers whose check can't be expressed as a
        sandboxed shell command in the work_root (the eval harness's per-case
        checker scripts, which grade container state): `hook(candidate_answer)
        -> (passed, report)` runs instead of the command, and tamper/baseline
        snapshotting (both command-specific) is skipped."""
        if not verify:
            return None
        if isinstance(verify, str):
            verify = {"command": verify}
        if not isinstance(verify, dict):
            # e.g. verify=True — a truthy value with no command to run. There's nothing
            # to verify against, so treat it as "no verification" rather than crashing
            # on verify.get(). (Callers wanting verification must pass a command.)
            return None
        vcfg = (self.config.get("agent", {}) or {}).get("verify", {}) or {}
        hook = verify.get("hook")
        if callable(hook):
            return {
                "hook": hook,
                "command": str(verify.get("command") or "hook check"),
                "protect": [],
                "max_checks": int(verify.get("max_checks") or vcfg.get("max_checks", 4)),
                "timeout_s": int(verify.get("timeout_s") or vcfg.get("timeout_s", 180)),
            }
        cmd = (verify.get("command") or "").strip()
        if not cmd:
            return None
        # protect is list-shaped; models sometimes send protect: true ("yes,
        # guard the tests") or a bare string. A non-list value must NEVER
        # weaken the tamper guard — fall back to the default set, and a
        # string means exactly that one path.
        def _paths(v):
            if isinstance(v, str):
                return [v]
            if isinstance(v, (list, tuple)):
                return [str(p) for p in v]
            return None
        return {
            "command": cmd,
            "protect": (_paths(verify.get("protect"))
                        or _paths(vcfg.get("protect"))
                        or list(_DEFAULT_VERIFY_PROTECT)),
            # unprotect: caller-declared relative paths EXEMPT from the
            # tamper comparison (the task legitimately modifies those test
            # files — e.g. "adjust the test to the new name"; declared via
            # specialist.delegate allow_test_edits). A bad shape must never
            # WIDEN the exception — non-list/None means empty, mirroring
            # protect's defensive shape in the opposite direction.
            "unprotect": (_paths(verify.get("unprotect"))
                          or _paths(vcfg.get("unprotect")) or []),
            "max_checks": int(verify.get("max_checks") or vcfg.get("max_checks", 4)),
            "timeout_s": int(verify.get("timeout_s") or vcfg.get("timeout_s", 180)),
            "expected_exit": int(verify.get("expected_exit",
                                            vcfg.get("expected_exit", 0))),
        }

    @staticmethod
    def _snapshot_protected(work_root, patterns):
        """sha256 of every file matching the protect globs — the verifier's own
        code (tests/conftest) the agent must not rewrite to force a pass."""
        snap: dict[str, str] = {}
        if not work_root:
            return snap
        root = Path(work_root)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if d not in {".git", ".venv", "node_modules", "__pycache__"}]
            for name in filenames:
                p = Path(dirpath) / name
                if p.is_symlink() or not p.is_file():
                    continue
                rel = p.relative_to(root)
                for pat in patterns:
                    # Path.full_match (3.13+) gives ** its zero-directory meaning.
                    # On older Python, also try the collapsed form so tests/helper.py
                    # remains protected by **/tests/**/*.py.
                    matched = (rel.full_match(pat) if hasattr(rel, "full_match")
                               else _legacy_protect_match(rel, pat))
                    if matched:
                        try:
                            digest = hashlib.sha256(p.read_bytes()).hexdigest()
                        except OSError:
                            break
                        snap[str(rel)] = digest
                        break
        return snap

    async def _run_verify_command(self, command, cwd, timeout, ctx):
        """Run the check in the same posture as code.run (firejail, no network),
        confined to the work dir. Returns (exit_code, combined_output)."""
        return await run_check(command, cwd, timeout, ctx.config)

    async def _verify(self, spec, state, ctx, work_root):
        """Run the verifier once. Returns (passed, report). Fails on an exit
        other than expected_exit (default 0), a change to any protected
        test/check file (tampering), or a vacuous pass (exit 0 but zero tests
        executed)."""
        cwd = Path(work_root) if work_root else Path(".")
        code, out = await self._run_verify_command(spec["command"], cwd, spec["timeout_s"], ctx)
        tail = "\n".join((out or "").splitlines()[-40:])[-4000:]
        now = self._snapshot_protected(work_root, spec["protect"])
        base = state.get("baseline") or {}
        # Caller-declared exceptions (verify.unprotect): relative test/check
        # paths the TASK legitimately modifies — drop them from BOTH sides of
        # the tamper comparison. Every other protected file keeps full
        # protection; the exit-code and vacuous-pass checks below are
        # untouched. Declared paths are normalized into the snapshot-key
        # shape first ("./x.py", absolute paths under the root) — a spelling
        # mismatch must not silently keep protection on the intended file.
        _ex: set[str] = set()
        for _p in spec.get("unprotect") or ():
            _n = normalize_exempt_path(_p, work_root)
            if _n:
                _ex.add(_n)
        _applied: list[str] = []
        _unmatched: list[str] = []
        if _ex:
            _applied = sorted(_ex & (set(base) | set(now)))
            _unmatched = sorted(_ex - set(base) - set(now))
            base = {k: v for k, v in base.items() if k not in _ex}
            now = {k: v for k, v in now.items() if k not in _ex}
        # The waiver lifts tamper protection — never silently. Name the
        # exempted files in the report (it rides the loop's emitted "verify"
        # event, so trace.db shows the run went green with protection lifted),
        # and name declared paths that matched NOTHING, so a typo reads as
        # "protection still applied" instead of dying as an unexplained
        # "verifier stuck" failure.
        state["unprotect_applied"] = _applied
        state["unprotect_unmatched"] = _unmatched
        _note = ""
        if _applied:
            logging.getLogger(__name__).info(
                "verify tamper waiver active — exempted: %s", ", ".join(_applied))
            _note += ("\n\n[tamper waiver active — exempted from the "
                      f"protected-file comparison: {', '.join(_applied)}]")
        if _unmatched:
            _note += ("\n\n[declared unprotect path(s) matched NO protected "
                      f"file: {', '.join(_unmatched)} — paths are relative to "
                      "the work root; tamper protection still applies to the "
                      "real files]")
        # Tampering = a baseline file MODIFIED or DELETED. A file newly CREATED
        # under the protect globs is not tampering — the delegate flow has the
        # agent write its own tests first, then implement against them.
        tampered = sorted(k for k in base if k not in now or now[k] != base[k])
        if tampered:
            # Record WHICH protected files changed (mirrors unprotect_applied
            # above): the loop surfaces this list in the run's error and
            # return dict so a CALLER (the delegate tool, the calling brain)
            # learns exactly what tripped the guard — the report below only
            # reaches the child (j-space-loop live validation 2026-10-05,
            # child unverified on an instructed test edit).
            state["tampered"] = list(tampered)
            return False, ("VERIFIER TAMPERING — the protected test/check files changed: "
                           f"{', '.join(tampered[:10])}. Revert them; make the real code "
                           "satisfy the existing tests, do not edit the tests.") + _note
        expected = spec.get("expected_exit", 0)
        if code == 0 and _VACUOUS_VERIFY_RE.search(out or ""):
            return False, ("The check exited 0 but executed NO tests — that is not a pass. "
                           f"Make the tests actually run.\n\n{tail}") + _note
        if code == expected:
            return True, (f"verifier passed: `{spec['command']}` exited with "
                          f"expected exit {expected}") + _note
        # Pre-existing red only satisfies the normal expected-zero contract.
        # An explicit expected-red phase requires its exact documented code.
        pre = state.get("pre") or {}
        if (expected == 0 and pre.get("code") not in (None, 0)
                and _verify_sig(out) == pre.get("sig")):
            return True, (f"verifier: `{spec['command']}` still fails, but the "
                          "failure is IDENTICAL to the pre-existing baseline "
                          "(it was red before your changes) — accepted as "
                          "'not worse'. State the pre-existing failure in your "
                          "summary; do not try to fix it or touch its tests.") + _note
        return False, (f"verifier FAILED (exit {code}, expected {expected}) — "
                       f"`{spec['command']}`:\n{tail}" + _note)
