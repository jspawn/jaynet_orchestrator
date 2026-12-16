"""bench.* tools — import public agent-benchmark tasks as JayNet eval cases.

Flow: bench.sources (what's available/imported) → bench.fetch (clone the
Terminal-Bench 4.1 Harbor catalog into the data-dir cache) → bench.import
(write eval YAMLs to the custom evals dir) → run them in Eval / Benchmark.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import shutil
import sys
from pathlib import Path

from runtime import paths
from runtime.proc import run as proc_run
from runtime.tool_base import Tool, ToolContext, ToolResult


def _load_importer():
    """Import the plugin's importer.py by file path, ONCE per process."""
    name = "benchlab_plugin_importer"
    mod = sys.modules.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().parents[1] / "importer.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return mod


importer = _load_importer()

_GIT_TIMEOUT_S = 600
_TASK_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _task_dir(root: Path, name: str) -> Path:
    if not _TASK_NAME.fullmatch(name):
        raise importer.SkipTask(f"unsafe task directory name: {name!r}")
    root = root.resolve()
    task = (root / name).resolve()
    if task.parent != root:
        raise importer.SkipTask(f"task escapes the catalog: {name!r}")
    return task


def _tb_cache() -> Path:
    return paths.DATA / "benchlab" / "terminal-bench"


def _tb_tasks_root() -> Path | None:
    return importer.find_tb_tasks_root(_tb_cache())


class BenchSources(Tool):
    name = "bench.sources"
    read_only = True
    description = (
        "List the agent-benchmark sources benchlab can import "
        "(terminal-bench 4.1, browsecomp, bfcl) and how many of their cases "
        "are already imported. No network. Imported cases live in the custom "
        "evals dir and appear in Eval."
    )
    parameters = {"type": "object", "properties": {}, "required": []}

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        counts = {"tb": 0, "browsecomp": 0, "bfcl": 0, "legacy": 0, "other": 0}
        d = paths.CUSTOM_EVALS_DIR
        if d.is_dir():
            for f in sorted(d.glob("*.yaml")):
                if importer.is_legacy_case(f):
                    counts["legacy"] += 1
                elif f.stem.startswith("tb-"):
                    counts["tb"] += 1
                elif f.stem.startswith("bc-"):
                    counts["browsecomp"] += 1
                elif f.stem.startswith("bfcl-"):
                    counts["bfcl"] += 1
                else:
                    counts["other"] += 1
        return ToolResult(status="ok", tool_name=self.name, result={
            "sources": [
                {"id": "terminal-bench",
                 "about": f"Terminal-Bench 4.1 ({importer.TB_REPO_REF}, Harbor "
                          "format, Apache-2.0): containerized terminal/coding "
                          "tasks graded by Harbor's tests/test.sh + reward.txt "
                          "(judge: off)",
                 "needs": "git for bench.fetch; podman + network for image "
                          "builds; no token",
                 "imported_cases": counts["tb"]},
                {"id": "browsecomp",
                 "about": "OpenAI BrowseComp: hard multi-hop web research "
                          "questions (canary XOR-decrypted at import) graded "
                          "by normalized exact match",
                 "needs": "network at import (public CSV); no token",
                 "imported_cases": counts["browsecomp"]},
                {"id": "bfcl",
                 "about": "Berkeley Function Calling Leaderboard v4 "
                          "(Apache-2.0): single-turn Python + live categories "
                          "as stub-tool cases with deterministic argument "
                          "matching (judge: off)",
                 "needs": "network at import (raw.githubusercontent.com); "
                          "no token",
                 "imported_cases": counts["bfcl"]},
            ],
            "custom_evals_dir": str(d),
            "legacy_cases": counts["legacy"],
            "other_custom_cases": counts["other"],
            "note": "imported cases appear in Eval; compare brains in "
                    "the Benchmark tab",
        })


class BenchFetch(Tool):
    name = "bench.fetch"
    admin_only = True
    requires_confirmation = True
    description = (
        "Download the Terminal-Bench 4.1 Harbor catalog (shallow git clone of "
        "harbor-framework/terminal-bench@v4.1.0 into the benchlab cache under "
        "the JayNet data dir; replaces any older clone). Returns task "
        "counts and host-compatible candidates. Does NOT import anything — "
        "run bench.import afterwards."
    )
    parameters = {
        "type": "object",
        "properties": {
            "source": {"type": "string", "enum": ["terminal-bench"],
                       "description": "Only terminal-bench is fetchable; "
                                      "browsecomp and bfcl download on demand "
                                      "during bench.import."},
            "tasks": {"type": "array", "items": {"type": "string"},
                      "description": "Optional allowlist of task directory "
                                     "names to report on (default: all)."},
        },
        "required": ["source"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        if args.get("source") != "terminal-bench":
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error="only source 'terminal-bench' is fetchable")
        cache = _tb_cache()
        cache.parent.mkdir(parents=True, exist_ok=True)
        err = await self._sync_repo(cache)
        if err:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error=err)
        root = importer.find_tb_tasks_root(cache)
        scan = importer.scan_tb_catalog(root) if root is not None else {}
        if not scan:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error="clone succeeded but no Harbor task.toml "
                                    "tasks found — upstream layout may have "
                                    "changed")
        allow = [str(t) for t in (args.get("tasks") or [])]
        if allow:
            scan = {n: info for n, info in scan.items() if n in set(allow)}
        ready = [n for n, info in scan.items() if not info.get("skip_reason")]
        skipped = {n: info["skip_reason"] for n, info in scan.items()
                   if info.get("skip_reason")}
        return ToolResult(status="ok", tool_name=self.name, result={
            "cache": str(cache),
            "ref": importer.TB_REPO_REF,
            "tasks_total": len(scan),
            "ready_tasks": ready,
            "skipped_tasks": skipped,
            "note": "run bench.import(source='terminal-bench') to build "
                    "podman images and write eval cases",
        })

    async def _sync_repo(self, cache: Path) -> str | None:
        git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        if (cache / ".git").is_dir():
            rc, out, _ = await proc_run(
                ["git", "-C", str(cache), "remote", "get-url", "origin"],
                env=git_env, merge_stderr=True, timeout=30)
            origin = out.decode("utf-8", errors="replace").strip() if rc == 0 else ""
            if origin != importer.TB_REPO_URL:
                shutil.rmtree(cache)
        if (cache / ".git").is_dir():
            cmds = [
                ["git", "-C", str(cache), "fetch", "--depth", "1", "origin",
                 importer.TB_REPO_REF],
                ["git", "-C", str(cache), "checkout", "-f", "FETCH_HEAD"],
            ]
        else:
            cmds = [[
                "git", "clone", "--depth", "1", "--branch",
                importer.TB_REPO_REF, importer.TB_REPO_URL, str(cache),
            ]]
        for cmd in cmds:
            try:
                rc, out, _ = await proc_run(cmd, env=git_env, merge_stderr=True,
                                            timeout=_GIT_TIMEOUT_S)
            except TimeoutError:
                return f"git timed out after {_GIT_TIMEOUT_S}s"
            except OSError as e:
                return f"git failed to start: {e}"
            if rc != 0:
                tail = out.decode("utf-8", errors="replace")[-500:]
                return f"git failed (exit {rc}): {tail}"
        return None


def _terminal_rows(args: dict) -> tuple[list, list]:
    root = _tb_tasks_root()
    if root is None:
        raise ValueError("Run bench.fetch first to load the Terminal-Bench catalog.")
    scan = importer.scan_tb_catalog(root)
    rows, skipped = [], []
    for name in args.get("tasks") or sorted(scan):
        try:
            _task_dir(root, name)
            info = scan.get(name)
            if not info or info["skip_reason"]:
                raise importer.SkipTask(info["skip_reason"] if info else "unknown task")
            rows.append((info["category"] or "Uncategorized",
                         importer.sanitize_task_id("tb", name), name))
        except importer.SkipTask as exc:
            skipped.append({"task": name, "reason": str(exc)})
    return rows, skipped


def import_catalog(args: dict) -> tuple[list, list]:
    """Collect eligible items without building images or writing files."""
    importer.validate_limits(args)
    source = args.get("source")
    if source == "terminal-bench":
        rows, skipped = _terminal_rows(args)
    elif source == "browsecomp":
        cases, skipped = importer.browsecomp_cases(None)
        rows = [(importer.browsecomp_topic(c["turns"][0]["user"].removesuffix(
            importer.BROWSECOMP_SUFFIX)), c["id"], c) for c in cases]
    elif source == "bfcl":
        cases, skipped = importer.bfcl_cases(None, None)
        rows = [(c["tags"][-1].removeprefix("bfcl-").replace("-", "_"),
                 c["id"], c) for c in cases]
    else:
        raise ValueError("Unknown benchmark source")
    unique = {}
    for row in rows:
        if row[1] in unique:
            skipped.append({"id": row[1], "reason": "duplicate case ID"})
        else:
            unique[row[1]] = row
    return list(unique.values()), skipped


def plan_import(args: dict, catalog: tuple) -> tuple[list, dict]:
    rows, skipped = catalog
    if "per_category" not in args:
        if args["source"] == "bfcl":
            args = {"per_category": args.get("limit", importer.BFCL_DEFAULT_LIMIT)}
        elif args["source"] == "browsecomp" and "limit" not in args:
            args = {"limit": importer.BROWSECOMP_DEFAULT_LIMIT}
    selected, summary = importer.select_cases(rows, args, paths.CUSTOM_EVALS_DIR)
    summary["skipped_count"] = len(skipped)
    summary["unavailable"] = [s["category"] for s in skipped if "category" in s]
    return selected, summary


class BenchImport(Tool):
    name = "bench.import"
    admin_only = True
    requires_confirmation = True
    description = (
        "Convert benchmark tasks into eval cases written to the custom evals "
        "dir — they appear in Eval (run them there or via the Benchmark tab). "
        "terminal-bench: builds Harbor Terminal-Bench 4.1 podman images from "
        "the local bench.fetch clone and grades deterministically via Harbor's "
        "tests/test.sh + /logs/verifier/reward.txt (judge: off). browsecomp: "
        "downloads OpenAI's BrowseComp CSV (no token), decrypts rows with "
        "their canary, and writes exact-match research cases (ids bc-NNNN). "
        "bfcl: downloads BFCL v4 single-turn Python + live categories (no "
        "token) as stub-tool cases. Re-import overwrites only the "
        "tb-*/bc-*/bfcl-* cases it owns."
    )
    parameters = {
        "type": "object",
        "properties": {
            "source": {"type": "string",
                       "enum": ["terminal-bench", "browsecomp", "bfcl"],
                       "description": "Which benchmark to import."},
            "tasks": {"type": "array", "items": {"type": "string"},
                      "description": "terminal-bench: task directory names "
                                     "(default: every task in the catalog)."},
            "per_category": {"type": "integer", "minimum": 1,
                             "description": "Maximum per group. BrowseComp topics are inferred from questions."},
            "category_limits": {"type": "object", "additionalProperties": {"type": "integer", "minimum": 0},
                                "description": "Override per_category by name. Zero excludes a group."},
            "preview": {"type": "boolean", "description": "Show category counts without importing."},
            "limit": {"type": "integer",
                      "description": "Cap how many cases are imported "
                                     "(browsecomp default 25; bfcl default 15 "
                                     "per category; terminal-bench default "
                                     "is the selected set)."},
        },
        "required": ["source"],
    }

    def import_selection(self, source, selected, summary, skipped):
        if not selected:
            return ToolResult(status="error", tool_name=self.name, result=None,
                              error="No cases selected. Check category limits and availability.")
        if source == "terminal-bench":
            result = self._import_tb({"tasks": selected})
            if result.status != "ok":
                return result
            result.result["skipped"].extend(skipped)
        else:
            written = importer.write_cases(selected, paths.CUSTOM_EVALS_DIR)
            result = ToolResult(status="ok", tool_name=self.name,
                                result={**written, "skipped": skipped})
        result.result["selection"] = summary
        return result

    def _planned(self, args):
        try:
            catalog = import_catalog(args)
            selected, summary = plan_import(args, catalog)
            if args.get("preview"):
                return ToolResult(status="ok", tool_name=self.name, result=summary)
            return self.import_selection(args["source"], selected, summary, catalog[1])
        except (ValueError, RuntimeError, OSError) as exc:
            return ToolResult(status="error", tool_name=self.name, error=str(exc), result=None)

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        source = args.get("source")
        if args.get("preview") or "per_category" in args or "category_limits" in args:
            return await asyncio.to_thread(self._planned, args)
        if source == "terminal-bench":
            return await asyncio.to_thread(self._import_tb, args)
        if source == "browsecomp":
            return await self._import_browsecomp(args)
        if source == "bfcl":
            return await self._import_bfcl(args)
        return ToolResult(status="error", result=None, tool_name=self.name,
                          error="source must be 'terminal-bench', "
                                "'browsecomp' or 'bfcl'")

    # -- Terminal-Bench 4.1 (Harbor containers) --

    def _import_tb(self, args: dict) -> ToolResult:
        root = _tb_tasks_root()
        if root is None or not root.is_dir():
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error="no Terminal-Bench 4.1 catalog in cache — "
                                    "run bench.fetch first")
        if shutil.which("podman") is None:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error="Terminal-Bench 4.1 requires podman "
                                    "(rootless is fine)")
        names = [str(t) for t in (args.get("tasks") or [])]
        if not names:
            names = sorted(d.name for d in root.iterdir()
                           if d.is_dir() and (d / "task.toml").is_file())
        limit = args.get("limit")
        if isinstance(limit, int) and limit > 0:
            names = names[:limit]
        stage_root = paths.DATA / "benchlab" / "tests"
        compose_root = paths.DATA / "benchlab" / "compose"
        cases, skipped = [], []
        images = {"built": 0, "pulled": 0, "cached": 0}
        for n in names:
            try:
                task_dir = _task_dir(root, n)
                info = importer.parse_tb_task(task_dir)
                if info["gpus"] > 0:
                    raise importer.SkipTask(
                        f"task requires {info['gpus']} container GPU(s)")
                base = importer.tb_image_tag(task_dir)
                images[importer.build_tb_image(task_dir, base)] += 1
                image = base
                staged = None
                verifier_image = importer.tb_verifier_image_tag(task_dir)
                if verifier_image is not None:
                    images[importer.build_tb_verifier_image(
                        task_dir, verifier_image)] += 1
                else:
                    staged = importer.stage_tb_tests(task_dir, stage_root)
                    if not (staged / "test.sh").is_file():
                        deps = importer.test_deps(
                            {f.relative_to(staged).as_posix(): f.read_text(
                                encoding="utf-8", errors="replace")
                             for f in staged.rglob("*.py")})
                        image = importer.build_test_layer(base, deps)
                compose_stage, client_service = None, "main"
                if importer.tb_compose_dir(task_dir) is not None:
                    compose_stage, client_service = importer.stage_tb_compose(
                        task_dir, compose_root)
                cases.append(importer.tb_task_to_case(
                    task_dir, image, staged,
                    compose_stage=compose_stage, client_service=client_service,
                    verifier_image=verifier_image))
            except importer.SkipTask as e:
                skipped.append({"task": n, "reason": str(e)})
        result = importer.write_cases(cases, paths.CUSTOM_EVALS_DIR)
        result["skipped"] = skipped
        result["images"] = images
        result["tests_staged_under"] = str(stage_root)
        result["note"] = (
            "Terminal-Bench 4.1 container cases are in Eval (tag tb-4.1); "
            "each runs inside its own podman container and grades "
            "deterministically via Harbor's tests/test.sh + reward.txt "
            "(judge: off).")
        return ToolResult(status="ok", tool_name=self.name, result=result)

    # -- BrowseComp (public OpenAI CSV, no token) --

    async def _import_browsecomp(self, args: dict) -> ToolResult:
        limit = args.get("limit")
        limit = limit if isinstance(limit, int) and limit > 0 \
            else importer.BROWSECOMP_DEFAULT_LIMIT
        try:
            cases, skipped = await asyncio.to_thread(
                importer.browsecomp_cases, limit)
        except RuntimeError as e:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error=str(e))
        result = importer.write_cases(cases, paths.CUSTOM_EVALS_DIR)
        result["skipped"] = skipped
        result["note"] = (
            "BrowseComp cases are in Eval now (tag browsecomp); grading is "
            "normalized exact match on the FINAL ANSWER marker.")
        return ToolResult(status="ok", tool_name=self.name, result=result)

    # -- BFCL v4 (gorilla repo over HTTP, no token) --

    async def _import_bfcl(self, args: dict) -> ToolResult:
        limit = args.get("limit")
        limit = limit if isinstance(limit, int) and limit > 0 \
            else importer.BFCL_DEFAULT_LIMIT
        cases, skipped = await asyncio.to_thread(
            importer.bfcl_cases, None, limit)
        result = importer.write_cases(cases, paths.CUSTOM_EVALS_DIR)
        result["skipped"] = skipped
        result["note"] = (
            "cases are in Eval now (tag bfcl); each run sees ONLY the row's "
            "function schemas as stub tools, grading is deterministic "
            "BFCL-style argument matching (judge: off)")
        return ToolResult(status="ok", tool_name=self.name, result=result)
