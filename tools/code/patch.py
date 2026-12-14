"""code.patch — apply a unified diff to files under the allowed roots.

`fs.edit` does a single unique-string replacement — perfect for one small, exact
change, but awkward for a multi-hunk edit (you'd call it repeatedly, and each call
risks a non-unique match). `code.patch` takes a standard unified diff (the format
`git diff` / `diff -u` produce) and applies it atomically via `git apply`, so the
agent can land a coherent multi-file, multi-hunk change in one step without
re-reading whole files back into context.

It uses `git apply` even outside a git repo (`git apply` works on a plain tree),
which gives robust fuzz handling, a real dry-run (`--check`), and clean rejection
when the base doesn't match — far safer than hand-rolling patch logic. Paths in
the diff are resolved against `base_dir` and every target must fall inside the
allowed roots. Mutating, so it is private + confirmation-gated like fs.write.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path, PurePosixPath

from runtime.proc import run as proc_run
from runtime.tool_base import Tool, ToolContext, ToolResult, resolve_in_roots, work_roots
from tools.git.status import GIT_SAFE_FLAGS, _config_refusal, _git_env


def _allowed_roots(ctx: ToolContext) -> list[Path]:
    return work_roots(ctx)


def _resolve_base(ctx: ToolContext, base_dir: str | None) -> Path:
    # Relative paths anchor to the work_root (via resolve_in_roots), not the
    # process CWD — so a bare 'base_dir' lands in the workspace, no probing.
    return resolve_in_roots(work_roots(ctx), base_dir or ".", must_exist=True)


def _targets(diff: str, strip: int = 1) -> list[str]:
    """Return actual post-`-p` targets, rejecting syntax we cannot parse safely."""
    seen: list[str] = []

    def add(raw: str, *, apply_strip: bool = True) -> None:
        if raw == "/dev/null":
            return
        if not raw or raw.startswith("/") or "\x00" in raw:
            raise ValueError(f"unsafe patch path: {raw!r}")
        path = PurePosixPath(raw)
        if apply_strip:
            if len(path.parts) <= strip:
                raise ValueError(f"patch path {raw!r} is shorter than -p{strip}")
            path = PurePosixPath(*path.parts[strip:])
        value = str(path)
        if value not in seen:
            seen.append(value)

    remaining: list[int] | None = None
    for line in diff.splitlines():
        hunk = re.match(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line)
        if hunk:
            remaining = [int(hunk.group(1) or 1), int(hunk.group(2) or 1)]
            continue
        if remaining is not None and any(remaining):
            # A new git file header is authoritative even with a bad hunk count;
            # otherwise ---/+++ lines are hunk content, not file headers.
            if line.startswith("diff --git "):
                remaining = None
            elif line.startswith(("--- a/", "--- b/", "--- /dev/null",
                                  "+++ a/", "+++ b/", "+++ /dev/null")):
                remaining = None  # tolerate --recount input without hiding a target
            else:
                if line.startswith("-"):
                    remaining[0] -= 1
                elif line.startswith("+"):
                    remaining[1] -= 1
                elif not line.startswith("\\"):
                    remaining[0] -= 1
                    remaining[1] -= 1
                continue
        if line.startswith("diff --git "):
            parts = line.split(" ")
            if len(parts) != 4 or any('"' in p for p in parts[2:]):
                raise ValueError("quoted or whitespace-containing git paths are not supported")
            add(parts[2])
            add(parts[3])
        elif line.startswith(("--- ", "+++ ")):
            raw = line[4:].split("\t", 1)[0]
            if '"' in raw or " " in raw or "\r" in raw:
                raise ValueError("quoted or whitespace-containing patch paths are not supported")
            add(raw)
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            # Git's rename/copy headers omit a/ b/ and are not subject to -p.
            raw = line.split(" ", 2)[2]
            if '"' in raw or " " in raw or "\r" in raw:
                raise ValueError("quoted or whitespace-containing rename/copy paths are not supported")
            add(raw, apply_strip=False)
    return seen


def _normalize_blank_context(diff: str) -> str:
    """Repair empty context lines inside hunks (a common local-model typo).

    Unified diffs prefix context with one space, including visually blank lines.
    A truly empty line can only mean blank context here: additions and removals
    still carry their + / - marker. Outside hunks the text stays verbatim.
    """
    out: list[str] = []
    in_hunk = False
    for line in diff.splitlines(keepends=True):
        if line.startswith("@@ "):
            in_hunk = True
        elif line.startswith(("diff --git ", "--- ")):
            in_hunk = False
        if in_hunk and line in ("\n", "\r\n"):
            line = " " + line
        out.append(line)
    return "".join(out)


async def _git_apply(base: Path, diff_path: Path, *flags: str) -> tuple[int, str, str]:
    # GIT_SAFE_FLAGS like every other git call site (audit finding 6): the
    # workspace may carry a hostile .git config (hooks, fsmonitor).
    refusal = await _config_refusal(base)
    if refusal:
        return 126, "", refusal
    rc, out, err = await proc_run(
        ["git", *GIT_SAFE_FLAGS, "-C", str(base), "apply", *flags, str(diff_path)],
        env=_git_env(base))
    return rc, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def patch_inputs(args: dict) -> tuple[str, int, list[str]]:
    """Share the normalized diff and effective target paths with confirmation."""
    diff = args.get("diff")
    if not isinstance(diff, str) or not diff.strip():
        raise ValueError("empty diff")
    if re.search(r"(?m)^(?:new file|deleted file|old|new) mode 0*12[0-7]{4}[ \t]*\r?$", diff):
        raise ValueError("symlink modes are not allowed in patches")
    raw = args.get("strip", 1)
    if not isinstance(raw, (int, str)) or not str(raw).isascii() or not str(raw).isdigit():
        raise ValueError("strip must be a non-negative integer")
    strip = int(raw)
    diff = _normalize_blank_context(diff)
    return diff, strip, _targets(diff, strip)


class CodePatch(Tool):
    name = "code.patch"
    description = (
        "Apply a unified diff (git diff / diff -u format) to files under a base "
        "directory — a coherent multi-hunk, multi-file edit in one atomic step. "
        "Prefer this over repeated fs.edit calls for larger changes. Use dry_run "
        "to validate the patch applies cleanly before committing to it. Context "
        "lines, including blank ones, start with one space; default strip=1 "
        "matches a/ and b/ path prefixes."
    )
    private = True
    requires_confirmation = True
    parameters = {
        "type": "object",
        "properties": {
            "diff": {
                "type": "string",
                "description": "The unified diff text. Paths may be prefixed a/ b/.",
            },
            "base_dir": {
                "type": "string",
                "description": "Directory the diff paths are relative to. Must be "
                               "inside the allowed roots. Defaults to the first root.",
            },
            "strip": {
                "type": "integer", "default": 1, "minimum": 0, "maximum": 4,
                "description": "Leading path components to strip (git apply -p). "
                               "1 matches a/ b/ prefixes; use 0 for bare paths.",
            },
            "dry_run": {
                "type": "boolean", "default": False,
                "description": "Only check the patch applies; don't modify files.",
            },
        },
        "required": ["diff"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        try:
            base = _resolve_base(ctx, args.get("base_dir"))
        except (PermissionError, FileNotFoundError) as e:
            return ToolResult(status="error", result=None, tool_name=self.name, error=str(e))

        roots = _allowed_roots(ctx)
        try:
            diff, strip, targets = patch_inputs(args)
        except ValueError as e:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error=str(e))
        for rel in targets:
            tp = (base / rel).resolve()
            if not any(tp == r or r in tp.parents for r in roots):
                return ToolResult(status="error", result=None, tool_name=self.name,
                                  error=f"patch targets {tp}, outside the allowed roots")

        # Write the diff to a temp file (git apply reads a file cleanly; avoids
        # any stdin quoting surprises with multi-line content).
        fd, tmp = tempfile.mkstemp(suffix=".diff", prefix="orch-patch-")
        os.close(fd)
        Path(tmp).write_text(diff if diff.endswith("\n") else diff + "\n")
        try:
            pflag = f"-p{strip}"
            check_flags = ["--check", "--verbose", pflag]
            # Strict first: a correct diff applies exactly. If that fails, retry
            # tolerating whitespace and trailing-newline-at-eof mismatches — the
            # single most common near-miss in agent-generated diffs (a wrong
            # "\ No newline at end of file" marker) — plus --recount, which
            # recomputes the @@ hunk line counts from the hunk body: local
            # models are notoriously off by one there (seen in live selftest
            # runs). Both still require a real context match; NOT fuzzy
            # patching, so they won't misplace hunks.
            rc, out, err = await _git_apply(base, Path(tmp), *check_flags)
            lenient = False
            if rc != 0:
                rc2, out2, err2 = await _git_apply(
                    base, Path(tmp), "--ignore-whitespace", "--recount",
                    *check_flags)
                if rc2 != 0:
                    return ToolResult(status="error", result=None, tool_name=self.name,
                                      error=(f"patch does not apply cleanly: "
                                             f"{(err or out).strip()[:1500]}"))
                lenient = True
            tol = " (whitespace/recount-tolerant)" if lenient else ""
            apply_flags = (["--ignore-whitespace", "--recount", pflag] if lenient
                           else [pflag])
            if args.get("dry_run"):
                return ToolResult(status="ok", result={
                    "applied": False, "dry_run": True, "base_dir": str(base),
                    "files": targets, "message": "patch applies cleanly" + tol,
                }, tool_name=self.name)

            rc, out, err = await _git_apply(base, Path(tmp), *apply_flags)
            if rc != 0:
                return ToolResult(status="error", result=None, tool_name=self.name,
                                  error=f"git apply failed: {(err or out).strip()[:1500]}")
            return ToolResult(status="ok", result={
                "applied": True, "base_dir": str(base), "files": targets,
                "message": f"applied {len(targets)} file(s)" + tol,
            }, tool_name=self.name)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
