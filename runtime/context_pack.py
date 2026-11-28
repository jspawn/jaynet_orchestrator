"""Coding context pack — repo map + project instructions for coding sub-agents.

A coding child (specialist.delegate, the architect's planner/executor) starts with an
EMPTY context: it doesn't know the repo's layout, its conventions, or its test
commands, and a local coder model burns its first iterations re-discovering them
with fs.list/fs.read chains. This module builds the two orientation artifacts
the serious coding agents (Aider's repo map, CLAUDE.md/AGENTS.md) rely on:

- **Repo map** — one line per source file: path, imports, and line-numbered
  symbols/signatures. Alphabetical and content-stable, so it stays prompt-cache friendly;
  cached and only rebuilt when the tree's fingerprint (count/size/mtime)
  changes. Char-budgeted; on overflow the tail is truncated with a note.
- **Project instructions** — the first of JAYNET.md / AGENTS.md / CLAUDE.md at
  the work root, verbatim (capped). Conventions and commands the repo owner
  already wrote down for agents.
- **Project docs** — excerpts of root-level spec documents (README/spec/
  design/RFC). The repo map covers only code symbols, so the documented
  contract otherwise never reaches the child: a delegate task that
  contradicts the README is invisible to the specialist (live:
  code-spec-conflict-trap failing 3× in a row — the brain delegated
  "fix pricing.py", the specialist never saw the spec saying it was
  correct). With the excerpt in front of it, the worker-prompt honesty
  clause can fire.

`coding_context()` combines these into the block prepended to coding spawn
prompts. Python uses stdlib AST; other languages use regexes (no ctags
dependency). The child navigates with code.symbols/fs.read for exact content.
"""

from __future__ import annotations

import ast
import json
import os
import re
import tomllib
from pathlib import Path

_CODE_EXTS = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs",
              ".c", ".h", ".cpp", ".hpp"}
_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv",
              ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build",
              ".tox", ".jaynet-worktrees"}
_INSTRUCTION_FILES = ("JAYNET.md", "AGENTS.md", "CLAUDE.md")
_DOC_FILE_RE = re.compile(r"(?i)^(readme|spec|design|rfc)[^/]*\.(md|txt|rst)$")
_MAX_FILES = 300
_MAX_FILE_BYTES = 300_000
_INSTRUCTION_CAP = 4000
_DOCS_CAP = 1500

_DEF_RES = [
    re.compile(p) for p in (
        r"^\s*(?:async\s+)?def\s+(\w+)",                    # python
        r"^\s*class\s+(\w+)",                              # python / js-ish
        r"^\s*(?:export\s+)?(?:default\s+)?function\s+(\w+)",  # js/ts
        r"^\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=",    # js/ts
        r"^\s*(?:export\s+)?(?:interface|type|enum)\s+(\w+)",  # ts
        r"^\s*func\s+(?:\([^)]*\)\s*)?(\w+)",              # go
        r"^\s*(?:pub\s+)?(?:fn|struct|enum|trait)\s+(\w+)",    # rust
        r"^\s*(?:[\w*]+\s+)+(\w+)\s*\([^)]*\)\s*\{?",      # c/cpp (loose)
    )
]
_IMPORT_RES = [
    re.compile(p) for p in (
        r"^\s*(?:from\s+\S+\s+)?import\s+(.+)",            # python
        r"^\s*import\s+.*?from\s+['\"]([^'\"]+)['\"]",     # js/ts
        r"^\s*import\s+['\"]([^'\"]+)['\"]",               # js/ts bare
        r"^\s*import\s+[\(\w]",                            # go (block marker)
        r"^\s*use\s+([\w:]+)",                             # rust
        r"^\s*#include\s+[<\"]([^>\"]+)[>\"]",             # c/cpp
    )
]


def _iter_code_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS
                             and not (Path(dirpath) / d).is_symlink())
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if p.suffix.lower() not in _CODE_EXTS or p.is_symlink():
                continue
            yield p, p.relative_to(root)


def _python_symbols(text: str) -> list[str] | None:
    """Line-numbered, class-aware Python outline; None asks for regex fallback."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    symbols: list[str] = []

    def visit(body, prefix=""):
        for node in body:
            if isinstance(node, ast.ClassDef):
                if not node.name.startswith("_"):
                    symbols.append(f"L{node.lineno} class {prefix}{node.name}")
                if not node.name.startswith("_"):
                    visit(node.body, prefix + node.name + ".")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not node.name.startswith("_"):
                    args = ast.unparse(node.args)
                    signature = f"{prefix}{node.name}({args})"
                    symbols.append(f"L{node.lineno} def {signature[:120]}")

    visit(tree.body)
    return symbols[:8]


def _file_line(text: str, suffix: str = "") -> str:
    """One orientation line: numbered symbol signatures + condensed imports."""
    parsed = _python_symbols(text) if suffix == ".py" else None
    use_regex = suffix != ".py" or parsed is None
    symbols = parsed or []
    imports = []
    for lineno, line in enumerate(text.splitlines()[:400], 1):
        if use_regex:
            for rx in _DEF_RES:
                m = rx.match(line)
                if m:
                    name = m.group(1)
                    entry = f"L{lineno} {name}"
                    if not name.startswith("_") and entry not in symbols:
                        symbols.append(entry)
                    break
        for rx in _IMPORT_RES:
            m = rx.match(line)
            if m:
                mod = (m.group(1) if m.lastindex else "deps").split(",")[0]
                mod = mod.strip()[:30]
                if mod and mod not in imports:
                    imports.append(mod)
                break
        if len(symbols) >= 8 and len(imports) >= 4:
            break
    out = " | ".join(symbols[:8]) or "—"
    if imports:
        out += "  ⟵ " + ", ".join(imports[:4])
    return out


def _fingerprint(root: Path) -> tuple:
    count, total, newest = 0, 0, 0
    for p, _ in _iter_code_files(root):
        try:
            st = p.stat()
        except OSError:
            continue
        count += 1
        total += st.st_size
        newest = max(newest, st.st_mtime_ns)
    return count, total, newest


_cache: dict[tuple, str] = {}


def repo_map(root: str | Path, max_chars: int = 6000) -> str:
    """One line per source file under root, char-budgeted. Cached on the
    tree's fingerprint so repeated spawns in one session don't re-scan."""
    root = Path(root)
    if not root.is_dir():
        return ""
    key = (str(root), max_chars, _fingerprint(root))
    if key in _cache:
        return _cache[key]
    lines, used, omitted = [], 0, 0
    for p, rel in _iter_code_files(root):
        if len(lines) >= _MAX_FILES:       # cap: count the rest, don't read
            omitted += 1
            continue
        try:
            if p.stat().st_size > _MAX_FILE_BYTES:
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        line = f"{rel}: {_file_line(text, p.suffix.lower())}"
        if used + len(line) + 1 > max_chars:
            omitted += 1
            continue
        lines.append(line)
        used += len(line) + 1
    if omitted:
        lines.append(f"… ({omitted} more file{'s' if omitted != 1 else ''} "
                     "omitted — navigate with code.symbols/fs.find)")
    out = "\n".join(lines)
    if len(_cache) > 8:
        _cache.clear()
    _cache[key] = out
    return out


def project_instructions(root: str | Path) -> str:
    """The first agent-instructions file at the work root, verbatim (capped)."""
    root = Path(root)
    for name in _INSTRUCTION_FILES:
        p = root / name
        try:
            if p.is_file() and not p.is_symlink():
                text = p.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    return f"{name}:\n{text[:_INSTRUCTION_CAP]}"
        except OSError:
            continue
    return ""


def root_docs(root: str | Path, max_chars: int = _DOCS_CAP) -> str:
    """Excerpts of root-level spec docs (README first, then spec/design/
    RFC), char-budgeted across all of them. Only the root is scanned —
    docs/ folders can be huge; the contract a quick fix violates lives at
    the root."""
    root = Path(root)
    if not root.is_dir():
        return ""
    try:
        docs = sorted(
            (p for p in root.iterdir()
             if p.is_file() and not p.is_symlink() and _DOC_FILE_RE.match(p.name)),
            key=lambda p: (not p.name.lower().startswith("readme"), p.name))
    except OSError:
        return ""
    parts, used = [], 0
    for p in docs:
        remaining = max_chars - used
        if remaining < 60:                       # not worth a sliver
            break
        try:
            text = p.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not text:
            continue
        chunk = f"{p.name}:\n{text}"
        if len(chunk) > remaining:
            chunk = chunk[:remaining].rstrip() + "\n… (truncated)"
        parts.append(chunk)
        used += len(chunk) + 2
    return "\n\n".join(parts)


def manifest_digest(root: str | Path, max_chars: int = 1000) -> str:
    """Small, deterministic summary of root build/test manifests."""
    root = Path(root)
    if not root.is_dir() or max_chars <= 0:
        return ""
    parts: list[str] = []

    def add(name: str, lines: list[str]) -> None:
        if lines:
            parts.append(name + ":\n" + "\n".join("  " + line for line in lines))

    def read(name: str) -> str:
        p = root / name
        if p.is_symlink() or not p.is_file() or p.stat().st_size > _MAX_FILE_BYTES:
            raise OSError(f"manifest unavailable: {name}")
        return p.read_text(encoding="utf-8", errors="replace")

    try:
        data = tomllib.loads(read("pyproject.toml"))
        project = data.get("project") or {}
        if not isinstance(project, dict):
            project = {}
        lines = []
        if project.get("requires-python"):
            lines.append(f"Python: {project['requires-python']}")
        if project.get("dependencies"):
            lines.append(f"dependencies: {len(project['dependencies'])}")
        if project.get("scripts"):
            lines.append("entry points: " + ", ".join(sorted(project["scripts"]))[:200])
        if "pytest" in (data.get("tool") or {}):
            lines.append("pytest configured in tool.pytest")
        add("pyproject.toml", lines)
    except (OSError, tomllib.TOMLDecodeError, TypeError):
        pass

    try:
        data = json.loads(read("package.json"))
        if not isinstance(data, dict):
            raise TypeError("package.json must contain an object")
        scripts = data.get("scripts") or {}
        lines = []
        if isinstance(scripts, dict) and scripts:
            lines.append("scripts: " + "; ".join(
                f"{name}={scripts[name]}" for name in sorted(scripts))[:500])
        engines = data.get("engines") or {}
        if not isinstance(engines, dict):
            engines = {}
        if engines:
            lines.append("engines: " + ", ".join(
                f"{k} {v}" for k, v in sorted(engines.items()))[:200])
        add("package.json", lines)
    except (OSError, json.JSONDecodeError, TypeError):
        pass

    try:
        data = tomllib.loads(read("Cargo.toml"))
        package = data.get("package") or {}
        if not isinstance(package, dict):
            package = {}
        lines = [f"Rust: {value}" for key in ("edition", "rust-version")
                 if (value := package.get(key))]
        if data.get("dependencies"):
            lines.append(f"dependencies: {len(data['dependencies'])}")
        add("Cargo.toml", lines)
    except (OSError, tomllib.TOMLDecodeError, TypeError):
        pass

    try:
        text = read("Makefile")
        targets = list(dict.fromkeys(re.findall(
            r"(?m)^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*:(?!=)", text)))
        preferred = [t for t in targets if t in {
            "test", "tests", "check", "lint", "format", "fmt", "build", "install"}]
        selected = list(dict.fromkeys(preferred + targets))[:10]
        add("Makefile", ["targets: " + ", ".join(selected)] if selected else [])
    except OSError:
        pass

    out = "\n".join(parts)
    if len(out) > max_chars:
        out = out[:max_chars].rstrip() + "\n… (truncated)"
    return out


def coding_context(work_root, config: dict) -> str:
    """The combined orientation block for a coding spawn prompt ('' if empty).

    Budget via tools.code.repomap.max_chars (default 6000 ≈ 1.5k tokens);
    enabled: false disables the repo map. Root spec-doc excerpts ride under
    tools.code.repomap.docs_chars (default 1500; 0 disables), manifests under
    manifest_chars (default 1000); project instructions always ride.
    """
    if not work_root:
        return ""
    cfg = ((config or {}).get("tools", {}).get("code", {}) or {}).get("repomap", {}) or {}
    try:
        max_chars = int(cfg.get("max_chars", 6000))
    except (TypeError, ValueError):
        max_chars = 6000
    try:
        docs_chars = int(cfg.get("docs_chars", _DOCS_CAP))
    except (TypeError, ValueError):
        docs_chars = _DOCS_CAP
    try:
        manifest_chars = int(cfg.get("manifest_chars", 1000))
    except (TypeError, ValueError):
        manifest_chars = 1000
    parts = []
    if cfg.get("enabled", True):
        rm = repo_map(work_root, max_chars)
        if rm:
            parts.append("REPO MAP (orientation — navigate precisely with "
                         "code.symbols/fs.read):\n" + rm)
    if manifest_chars > 0:
        manifests = manifest_digest(work_root, manifest_chars)
        if manifests:
            parts.append("PROJECT MANIFESTS (requirements and commands):\n" + manifests)
    if docs_chars > 0:
        docs = root_docs(work_root, docs_chars)
        if docs:
            parts.append("PROJECT DOCS (excerpts — the documented contract; "
                         "a task or test contradicting them is a "
                         "contradiction to REPORT, not to resolve by "
                         "picking a side):\n" + docs)
    instr = project_instructions(work_root)
    if instr:
        parts.append("PROJECT INSTRUCTIONS (the repo owner's rules — follow them):\n"
                     + instr)
    return "\n\n".join(parts)
