"""Scoped & prefix-based auto-approval policy for ConfirmationGate.

Reduces interactive approval fatigue without weakening privacy or host safety:
- `confirmation.auto_approve_workspace_edits`: auto-approves `fs.write`,
  `fs.edit`, and `code.patch` ONLY when every touched path resolves strictly
  inside the run's `ctx.work_root` (no `..` or symlink escape).
- `confirmation.allow_command_prefixes`: auto-approves simple, single-command
  shell calls (`code.run`, `test.run`, `ops.run`) whose leading `shlex` tokens
  match an allowlisted prefix (e.g. `"pytest"`, `"ruff check"`, `"git diff"`),
  ONLY when the command contains zero shell metacharacters, chaining, pipes,
  redirections, or command substitutions.

NEVER applies to `PrivacyGate` or cloud LLM calls (`confirm_cloud_calls`).
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

_WORKSPACE_EDIT_TOOLS = frozenset({"fs.write", "fs.edit", "code.patch"})
_COMMAND_TOOLS = frozenset({"code.run", "test.run", "ops.run"})
# Any shell chaining, piping, redirection, subshell, or multiline construct
# disqualifies a command from prefix auto-approval (fail-closed).
_SHELL_META_RE = re.compile(r"[;&|`><\n\r]|\$\(")
_DIFF_HEADER_RE = re.compile(r"^(?:---|\+\+\+)\s+(.+)$")


def _within_root(root: Path, candidate: str) -> bool:
    raw = str(candidate or "").strip()
    if not raw:
        return False
    try:
        p = Path(raw)
        full = (root / p) if not p.is_absolute() else p
        resolved = full.resolve()
        return resolved == root or root in resolved.parents
    except (OSError, RuntimeError, ValueError):
        return False


def _patch_paths_within_root(root: Path, args: dict[str, Any]) -> bool:
    base_raw = str(args.get("base_dir") or ".").strip() or "."
    if not _within_root(root, base_raw):
        return False
    base = (root / base_raw).resolve() if not Path(base_raw).is_absolute() else Path(base_raw).resolve()
    diff = args.get("diff")
    if not isinstance(diff, str) or not diff.strip():
        return False
    touched: list[str] = []
    for line in diff.splitlines():
        m = _DIFF_HEADER_RE.match(line)
        if not m:
            continue
        target = m.group(1).split("\t", 1)[0].strip()
        if target == "/dev/null":
            continue
        if target.startswith(("a/", "b/")):
            target = target[2:]
        if not target or ".." in Path(target).parts:
            return False
        touched.append(target)
    if not touched:
        return False
    return all(_within_root(root, str(base / t)) for t in touched)


def _match_command_prefix(command: str, prefixes: list[str]) -> str | None:
    cmd = (command or "").strip()
    if not cmd or _SHELL_META_RE.search(cmd):
        return None
    try:
        cmd_tokens = shlex.split(cmd)
    except ValueError:
        return None
    if not cmd_tokens:
        return None
    for raw in prefixes:
        pref = str(raw or "").strip()
        if not pref or _SHELL_META_RE.search(pref):
            continue
        try:
            pref_tokens = shlex.split(pref)
        except ValueError:
            continue
        if pref_tokens and cmd_tokens[:len(pref_tokens)] == pref_tokens:
            return " ".join(pref_tokens)
    return None


def matches_auto_approval(
    tool_name: str, args: dict[str, Any], ctx: Any, cfg: dict[str, Any] | None = None,
) -> str | None:
    """Return a short policy reason string if this tool call is auto-approved
    by scoped/prefix confirmation rules, else None (prompt normally)."""
    conf = (cfg or (getattr(ctx, "config", None) or {})).get("confirmation") or {}
    if not isinstance(conf, dict) or not conf.get("enabled", True):
        return None

    if tool_name in _WORKSPACE_EDIT_TOOLS and bool(conf.get("auto_approve_workspace_edits")):
        wr = getattr(ctx, "work_root", None)
        if not wr:
            return None
        try:
            root = Path(str(wr)).resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        if tool_name == "code.patch":
            return "workspace_edit" if _patch_paths_within_root(root, args) else None
        path = args.get("path")
        if isinstance(path, str) and _within_root(root, path):
            return "workspace_edit"
        return None

    prefixes = conf.get("allow_command_prefixes") or []
    if tool_name in _COMMAND_TOOLS and isinstance(prefixes, list) and prefixes:
        if tool_name == "code.run":
            lang = str(args.get("language") or "bash").strip().lower()
            if lang not in ("bash", "sh"):
                return None
        cmd = args.get("command")
        if isinstance(cmd, str):
            matched = _match_command_prefix(cmd, prefixes)
            if matched:
                return f"command_prefix:{matched}"
    return None
