"""Git tools — let the agent checkpoint its own work and reason over history.

Read ops (status/diff/log/show) plus a small set of write ops (add/commit/branch).
Diffs and logs are bounded so they don't blow the orchestrator's context window.

Marked private: a diff of your code is proprietary content, so by default it
will NOT be forwarded to cloud LLM tools. Re-run with --share-private when you
explicitly want Claude/Gemini to look at a diff.

All ops are confined to tools.git.allowed_roots (if set), and every op resolves
to a real git work tree first.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from runtime.proc import run as proc_run
from runtime.tool_base import Tool, ToolContext, ToolResult, scrub_env, work_roots


def _cfg(ctx: ToolContext) -> dict:
    return ctx.config.get("tools", {}).get("git", {})


def _check_metadata(repo: Path, roots: list[Path]) -> None:
    marker = repo / ".git"
    try:
        if marker.is_symlink():
            raise ValueError
        gitdir = marker
        if marker.is_file():
            line = marker.read_text().strip()
            if not line.startswith("gitdir: "):
                raise ValueError
            gitdir = (repo / line[8:]).resolve(strict=True)
        if not any(gitdir.is_relative_to(root) for root in roots):
            raise ValueError
        common = gitdir / "commondir"
        if common.is_symlink():
            raise ValueError
        if common.exists():
            path = (gitdir / common.read_text().strip()).resolve(strict=True)
            if not any(path.is_relative_to(root) for root in roots):
                raise ValueError
    except (ValueError, RuntimeError, OSError) as exc:
        raise PermissionError("invalid or outside workspace git metadata") from exc


def _resolve_repo(ctx: ToolContext, repo: str | None) -> Path:
    cfg = _cfg(ctx)
    roots = [Path(r).expanduser().resolve() for r in (cfg.get("allowed_roots") or [])]
    if not roots:
        roots = work_roots(ctx)            # default: the run's workspace (project/chat)
    default = cfg.get("default_repo") or (str(roots[0]) if roots else ".")
    raw = Path(repo or default).expanduser()
    base = roots[0] if roots else Path.cwd()
    path = (raw if raw.is_absolute() else base / raw).resolve()   # relative -> workspace
    if roots and not any(path == r or r in path.parents for r in roots):
        allowed = ", ".join(str(r) for r in roots)
        raise PermissionError(f"repo {path} is outside your workspace ({allowed})")
    # Resolve a subdirectory to its containing worktree, but never discover an
    # ancestor repository above the allowed roots.
    for candidate in (path, *path.parents):
        if (candidate / ".git").is_symlink() or (candidate / ".git").exists():
            if roots and not any(candidate == r or r in candidate.parents for r in roots):
                raise PermissionError(f"repository {candidate} is outside your workspace")
            _check_metadata(candidate, roots or [candidate])
            return candidate
    return path


def _check_ref(value: str | None) -> None:
    """Reject a ref/remote/branch value that git would parse as an option.

    Callers append these values straight to the git argv; a leading '-' turns
    fetch's remote into --upload-pack=<cmd> or diff's ref into --output=<path>.
    Real ref/remote/branch names never start with '-'."""
    if value and value.startswith("-"):
        raise ValueError(f"unsafe ref/remote value: {value!r}")


# Repo-local config must never make a JayNet git call run anything: hooks
# off, fsmonitor off (audit 2026-10-12 #6 — the agent can write the
# workspace's .git/config; a malicious core.hooksPath would fire on any
# commit-tree/worktree op). Applies to EVERY git call the harness makes,
# including the delegate's snapshot/baseline plumbing.
GIT_SAFE_FLAGS = (
    "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
    "-c", "diff.external=", "-c", "core.sshCommand=false",
    "-c", "credential.helper=", "-c", "protocol.ext.allow=never",
)
# Approved remote operations need the user's real SSH/agent or credential helper.
# Repo-local overrides are still rejected by _config_refusal before every call.
GIT_REMOTE_SAFE_FLAGS = (
    "-c", "http.followRedirects=false",
    "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
    "-c", "diff.external=", "-c", "protocol.ext.allow=never",
)

# Unknown filter/merge driver names cannot be neutralized with a fixed -c list.
# Refuse local config that could execute one before any real git operation.
_DANGEROUS_CONFIG = re.compile(
    r"(?:core\.worktree|extensions\.worktreeconfig|filter\..+\.(?:clean|smudge|process)|"
    r"diff\..+\.(?:command|textconv)|merge\..+\.driver|core\.gitproxy|"
    r"include\.path|includeIf\..+\.path|core\.askPass|gpg\.program|"
    r"remote\..+\.(?:uploadpack|receivepack)|core\.sshCommand|"
    r"credential\.helper|credential\..+\.helper|gpg\..+\.program|diff\.external)",
    re.I)


def _git_env(repo: Path, *, allow_global: bool = False) -> dict[str, str]:
    env = scrub_env(dict(os.environ))
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "PAGER": "cat",
    })
    if not allow_global:
        env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    # _resolve_repo returns the containing worktree. For a non-repo directory,
    # stop at that directory itself rather than discovering an ancestor repo.
    env["GIT_CEILING_DIRECTORIES"] = str(
        repo.parent if (repo / ".git").exists() else repo)
    return env


async def _config_refusal(repo: Path) -> str | None:
    # Inspect effective local and worktree values, without following includes.
    # The include directives themselves are refused below.
    try:
        rc, out, _ = await proc_run(
            ["git", "-C", str(repo), "config",
             "--no-includes", "--null", "--list"], env=_git_env(repo), timeout=10)
    except TimeoutError:
        return "git config inspection timed out"
    if rc != 0:
        return "git config inspection failed"
    for item in out.split(b"\0"):
        key = item.split(b"\n", 1)[0].decode("utf-8", "replace")
        if _DANGEROUS_CONFIG.fullmatch(key):
            return f"refusing repo config {key!r}: it can execute a host command"
    return None


async def _git(repo: Path, *git_args: str, timeout: int = 30) -> tuple[int, str, str]:
    refusal = await _config_refusal(repo)
    if refusal:
        return 126, "", refusal
    command = git_args[0] if git_args else ""
    remote = command in {"fetch", "pull", "push", "clone"}
    flags = GIT_REMOTE_SAFE_FLAGS if remote else GIT_SAFE_FLAGS
    allow_global = remote or command in {"commit", "merge"}
    try:
        rc, out, err = await proc_run(["git", *flags, "-C", str(repo), *git_args],
                                      env=_git_env(repo, allow_global=allow_global),
                                      timeout=timeout)
    except TimeoutError:
        return 124, "", f"git timed out after {timeout}s"
    return rc, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _bounded(text: str, max_lines: int) -> tuple[str, bool]:
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text, False
    return "\n".join(lines[:max_lines]), True


class GitStatus(Tool):
    name = "git.status"
    description = ("Show working-tree status: current branch, ahead/behind, and "
                  "changed/untracked files (porcelain).")
    private = True
    read_only = True
    parameters = {
        "type": "object",
        "properties": {"repo": {"type": "string", "description": "Repo path. "
                                "Defaults to tools.git.default_repo."}},
        "required": [],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        try:
            repo = _resolve_repo(ctx, args.get("repo"))
        except PermissionError as e:
            return ToolResult(status="error", result=None, error=str(e))
        rc, out, err = await _git(repo, "status", "--porcelain=v1", "--branch")
        if rc != 0:
            return ToolResult(status="error", result=None, error=err.strip() or f"git rc {rc}")
        return ToolResult(status="ok", result={"repo": str(repo), "status": out.strip()})


class GitDiff(Tool):
    name = "git.diff"
    description = ("Show a diff. By default the unstaged working-tree diff; set "
                  "staged=true for the index, or pass a ref/path. Bounded to "
                  "max_lines to protect context.")
    private = True
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "repo": {"type": "string"},
            "staged": {"type": "boolean", "default": False,
                       "description": "Diff the staged index instead of the work tree."},
            "ref": {"type": "string", "description": "Optional ref or ref range, e.g. "
                    "'HEAD~3' or 'main..HEAD'."},
            "path": {"type": "string", "description": "Limit the diff to this path."},
            "max_lines": {"type": "integer", "default": 400, "minimum": 10, "maximum": 4000},
        },
        "required": [],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        try:
            repo = _resolve_repo(ctx, args.get("repo"))
            _check_ref(args.get("ref"))
        except (PermissionError, ValueError) as e:
            return ToolResult(status="error", result=None, error=str(e))
        git_args = ["diff", "--no-color", "--no-ext-diff", "--no-textconv"]
        if args.get("staged"):
            git_args.append("--cached")
        if args.get("ref"):
            git_args.append(args["ref"])
        if args.get("path"):
            git_args += ["--", args["path"]]
        rc, out, err = await _git(repo, *git_args)
        if rc != 0:
            return ToolResult(status="error", result=None, error=err.strip() or f"git rc {rc}")
        body, truncated = _bounded(out, int(args.get("max_lines", 400)))
        return ToolResult(status="ok", result={
            "repo": str(repo), "diff": body, "truncated": truncated,
        })


class GitLog(Tool):
    name = "git.log"
    description = "Show recent commits (hash, author, date, subject)."
    private = True
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "repo": {"type": "string"},
            "n": {"type": "integer", "default": 15, "minimum": 1, "maximum": 200},
            "path": {"type": "string", "description": "Only commits touching this path."},
        },
        "required": [],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        try:
            repo = _resolve_repo(ctx, args.get("repo"))
        except PermissionError as e:
            return ToolResult(status="error", result=None, error=str(e))
        fmt = "%h%x09%an%x09%ad%x09%s"
        git_args = ["log", f"-n{int(args.get('n', 15))}", "--date=short", f"--pretty={fmt}"]
        if args.get("path"):
            git_args += ["--", args["path"]]
        rc, out, err = await _git(repo, *git_args)
        if rc != 0:
            return ToolResult(status="error", result=None, error=err.strip() or f"git rc {rc}")
        commits = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) == 4:
                commits.append({"hash": parts[0], "author": parts[1],
                                "date": parts[2], "subject": parts[3]})
        return ToolResult(status="ok", result={"repo": str(repo), "commits": commits})


class GitShow(Tool):
    name = "git.show"
    description = "Show a single commit: metadata plus its diff (bounded)."
    private = True
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "repo": {"type": "string"},
            "ref": {"type": "string", "default": "HEAD",
                    "description": "Commit ref to show."},
            "max_lines": {"type": "integer", "default": 400, "minimum": 10, "maximum": 4000},
        },
        "required": [],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        try:
            repo = _resolve_repo(ctx, args.get("repo"))
            _check_ref(args.get("ref", "HEAD"))
        except (PermissionError, ValueError) as e:
            return ToolResult(status="error", result=None, error=str(e))
        rc, out, err = await _git(repo, "show", "--no-color", "--no-ext-diff",
                                  "--no-textconv", args.get("ref", "HEAD"))
        if rc != 0:
            return ToolResult(status="error", result=None, error=err.strip() or f"git rc {rc}")
        body, truncated = _bounded(out, int(args.get("max_lines", 400)))
        return ToolResult(status="ok", result={"repo": str(repo), "show": body,
                                                "truncated": truncated})


class GitAdd(Tool):
    name = "git.add"
    description = "Stage one or more paths (or '.' for everything)."
    private = True
    requires_confirmation = True
    parameters = {
        "type": "object",
        "properties": {
            "repo": {"type": "string"},
            "paths": {"type": "array", "items": {"type": "string"},
                      "description": "Paths to stage. Use ['.'] for all."},
        },
        "required": ["paths"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        try:
            repo = _resolve_repo(ctx, args.get("repo"))
        except PermissionError as e:
            return ToolResult(status="error", result=None, error=str(e))
        paths = args["paths"] or ["."]
        rc, out, err = await _git(repo, "add", "--", *paths)
        if rc != 0:
            return ToolResult(status="error", result=None, error=err.strip() or f"git rc {rc}")
        return ToolResult(status="ok", result={"repo": str(repo), "staged": paths})


class GitCommit(Tool):
    name = "git.commit"
    description = ("Create a commit from the staged index with the given message. "
                  "Stage first with git.add (or set add_all=true).")
    private = True
    requires_confirmation = True
    parameters = {
        "type": "object",
        "properties": {
            "repo": {"type": "string"},
            "message": {"type": "string", "description": "Commit message."},
            "add_all": {"type": "boolean", "default": False,
                        "description": "git add -A before committing."},
        },
        "required": ["message"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        try:
            repo = _resolve_repo(ctx, args.get("repo"))
        except PermissionError as e:
            return ToolResult(status="error", result=None, error=str(e))
        if args.get("add_all"):
            rc, _, err = await _git(repo, "add", "-A")
            if rc != 0:
                return ToolResult(status="error", result=None, error=err.strip())
        rc, out, err = await _git(repo, "commit", "-m", args["message"])
        if rc != 0:
            # 'nothing to commit' shows on stdout, not stderr
            return ToolResult(status="error", result=None,
                              error=(err.strip() or out.strip() or f"git rc {rc}"))
        return ToolResult(status="ok", result={"repo": str(repo), "output": out.strip()})


class GitBranch(Tool):
    name = "git.branch"
    description = ("List branches, or create/switch a branch. With no name: list. "
                  "With name + create=true: create and switch. With name only: switch.")
    private = True
    requires_confirmation = True
    parameters = {
        "type": "object",
        "properties": {
            "repo": {"type": "string"},
            "name": {"type": "string", "description": "Branch to create/switch to. "
                     "Omit to list branches."},
            "create": {"type": "boolean", "default": False},
        },
        "required": [],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        try:
            repo = _resolve_repo(ctx, args.get("repo"))
            _check_ref(args.get("name"))
        except (PermissionError, ValueError) as e:
            return ToolResult(status="error", result=None, error=str(e))
        name = args.get("name")
        if not name:
            rc, out, err = await _git(repo, "branch", "--list", "--no-color")
            if rc != 0:
                return ToolResult(status="error", result=None, error=err.strip())
            branches = [b.strip("* ").strip() for b in out.splitlines() if b.strip()]
            return ToolResult(status="ok", result={"repo": str(repo), "branches": branches})
        git_args = ["switch", "-c", name] if args.get("create") else ["switch", name]
        rc, out, err = await _git(repo, *git_args)
        if rc != 0:
            return ToolResult(status="error", result=None, error=err.strip() or f"git rc {rc}")
        return ToolResult(status="ok", result={"repo": str(repo),
                                               "switched_to": name,
                                               "created": bool(args.get("create"))})
