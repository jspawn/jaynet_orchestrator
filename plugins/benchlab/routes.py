"""Benchlab plugin routes — the admin API behind the plugin's UI (ui/).

Convention (web/routes_plugins.py): plugin admin APIs live under
/api/admin/plugins/<name>/api/, so the auth middleware's /api/admin gate
applies — no per-route checks here.
"""

from __future__ import annotations

import asyncio
import importlib.util
import secrets
import sys
from pathlib import Path

from fastapi import HTTPException, Request

from plugins.benchlab import archive
from runtime import paths
from runtime.proc import spawn_background


def _load_bench():
    """Import the plugin's tools/bench.py ONCE per process."""
    name = "benchlab_plugin_tools"
    mod = sys.modules.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().parent / "tools" / "bench.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return mod


bench = _load_bench()

# Single in-memory job: one admin, one operation at a time. state is one of
# idle | running | done | error.
_JOB: dict = {"state": "idle", "op": None, "result": None, "error": None}


def _import_args(body: dict) -> dict:
    if not isinstance(body, dict) or body.get("source") not in ("terminal-bench", "browsecomp", "bfcl"):
        raise HTTPException(400, "source must be terminal-bench, browsecomp or bfcl")
    args = {key: body[key] for key in ("source", "limit", "per_category", "category_limits")
            if key in body}
    if body.get("tasks"):
        if not isinstance(body["tasks"], list):
            raise HTTPException(400, "tasks must be a list")
        args["tasks"] = [str(t) for t in body["tasks"]]
    try:
        bench.importer.validate_limits(args)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return args


def _catalog(args, cleanup):
    catalog = bench.import_catalog(args)
    if cleanup:
        return archive.installed_catalog(bench, args["source"], catalog)
    return catalog, {}, []


async def _mutate_cases(lock, fn, *args):
    from web.routes_eval import _RUN_LOCK
    if lock.locked() or _JOB["state"] == "running" or _RUN_LOCK.locked():
        raise HTTPException(409, "Wait for the active evaluation or Benchlab operation to finish.")
    async with lock, _RUN_LOCK:
        try:
            return await asyncio.to_thread(fn, *args)
        except (OSError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from exc


def _register_archives(app, preview, lock):
    @app.post("/api/admin/plugins/benchlab/api/archive")
    async def archive_selection(request: Request):
        body = await request.json()
        if (not isinstance(body, dict) or not preview.get("cleanup")
                or preview["id"] != body.get("preview_id")
                or preview["args"] != _import_args(body)):
            raise HTTPException(409, "Refresh the cleanup preview before archiving.")
        ids = preview["summary"]["archive_ids"]
        if not ids or body.get("confirm_ids") != ids:
            raise HTTPException(400, "Confirm the exact list of cases to archive.")
        hashes = preview["snapshot"][1]
        result = await _mutate_cases(lock, archive.archive_cases, preview["args"]["source"],
                                     {cid: hashes[cid] for cid in ids}, hashes)
        preview.clear()
        return result

    @app.get("/api/admin/plugins/benchlab/api/archives")
    async def archives():
        return {"batches": await asyncio.to_thread(archive.list_batches)}

    @app.post("/api/admin/plugins/benchlab/api/restore")
    async def restore(request: Request):
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("batch"), str):
            raise HTTPException(400, "Select an archive to restore.")
        result = await _mutate_cases(lock, archive.restore, body["batch"])
        preview.clear()
        return result


def register(app, s):
    # One bounded, short-lived preview per admin pane backend. A refreshed
    # selection invalidates the earlier token rather than importing stale rows.
    preview = {}
    lock = asyncio.Lock()

    def expire(token):
        if preview.get("id") == token:
            preview.clear()

    @app.post("/api/admin/plugins/benchlab/api/preview")
    async def preview_cases(request: Request):
        body = await request.json()
        args = _import_args(body)
        cleanup = body.get("cleanup") is True
        if cleanup and args.get("tasks"):
            raise HTTPException(400, "Cleanup uses the complete installed source")
        key = (args["source"], args.get("tasks"), cleanup)
        async with lock:
            if _JOB["state"] == "running":
                raise HTTPException(409, "A Benchlab operation is already running")
            try:
                if preview.get("key") != key or body.get("refresh"):
                    snapshot = await asyncio.to_thread(_catalog, args, cleanup)
                else:
                    snapshot = preview["snapshot"]
                catalog, hashes, protected = snapshot
                selected, summary = bench.plan_import(args, catalog)
            except (ValueError, RuntimeError, OSError) as exc:
                raise HTTPException(400, str(exc)) from exc
            token = secrets.token_hex(16)
            if cleanup:
                keep = set(selected)
                summary.update(archive_ids=[cid for cid in hashes if cid not in keep],
                               protected=protected)
            preview.update(key=key, id=token, snapshot=snapshot, selected=selected,
                           cleanup=cleanup,
                           summary=summary, args=args)
            asyncio.get_running_loop().call_later(600, expire, token)
            return {**summary, "preview_id": token}

    @app.get("/api/admin/plugins/benchlab/api/overview")
    async def overview():
        res = await bench.BenchSources().execute({}, None)
        if res.status != "ok":
            raise HTTPException(status_code=500, detail=res.error)
        return res.result

    @app.get("/api/admin/plugins/benchlab/api/job")
    async def job():
        return _JOB

    async def _run(op: str, coro):
        if lock.locked() or _JOB["state"] == "running":
            coro.close()
            raise HTTPException(status_code=409,
                                detail="a benchlab operation is already running")
        preview.clear()
        _JOB.update(state="running", op=op, result=None, error=None)

        async def work():
            try:
                res = await coro
                if res.status == "ok":
                    _JOB.update(state="done", result=res.result)
                else:
                    _JOB.update(state="error", error=res.error)
            except Exception as e:
                _JOB.update(state="error", error=f"{type(e).__name__}: {e}")

        spawn_background(work(), name=f"benchlab-{op}")
        return {"started": True, "op": op}

    @app.post("/api/admin/plugins/benchlab/api/fetch")
    async def fetch_catalog():
        return await _run("fetch", bench.BenchFetch().execute(
            {"source": "terminal-bench"}, None))

    @app.post("/api/admin/plugins/benchlab/api/import")
    async def import_cases(request: Request):
        body = (await request.json()) or {}
        args = _import_args(body)
        source = args["source"]
        if body.get("cleanup"):
            raise HTTPException(400, "Use the archive action for cleanup.")
        if "preview_id" in body:
            if (not preview or preview["cleanup"] or body["preview_id"] != preview["id"]
                    or preview["args"] != args):
                raise HTTPException(409, "Selection changed or expired. Refresh the preview.")
            if not preview["selected"]:
                raise HTTPException(400, "No cases selected")
            return await _run(f"import-{source}", asyncio.to_thread(
                bench.BenchImport().import_selection, source, preview["selected"],
                preview["summary"], preview["snapshot"][0][1]))
        return await _run(f"import-{source}",
                          bench.BenchImport().execute(args, None))

    _register_archives(app, preview, lock)

    @app.post("/api/admin/plugins/benchlab/api/clean")
    async def clean_legacy():
        result = await _mutate_cases(lock, bench.importer.prune_legacy_cases, paths.CUSTOM_EVALS_DIR)
        preview.clear()
        return result
