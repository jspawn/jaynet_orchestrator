"""Admin routes: prompt/budget/config editors, tool toggles, status, logs,
flags, watchdog reports, usage, users and RAG (split out of web/server.py)."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from runtime import __version__
from runtime.run_tree import search_health
from web.auth import MIN_PASSWORD_LEN
from web.ctx import _BUDGET_KEYS, read_upload_capped
from web.models import (
    _USERNAME_RE,
    AdminFlagRequest,
    BudgetDefaultsRequest,
    FlagResolveRequest,
    NewUserRequest,
    PasswordRequest,
    PromptRequest,
)

# llama-server --help output, per binary path (restart invalidates). Some
# builds exit non-zero on --help, so the output — not the returncode — is
# what matters; the route only 502s when there is nothing to show.
_BIN_HELP_CACHE: dict[str, dict] = {}
_BIN_HELP_LIMIT = 64 * 1024


def _run_binary_help(path: str) -> str:
    """<path> --help with stdout+stderr combined (subprocess seam for tests)."""
    r = subprocess.run([path, "--help"], capture_output=True, text=True,
                       timeout=15)
    return (r.stdout or "") + (r.stderr or "")


async def _sidecar_services(config: dict, seen_urls: set, probe) -> list[dict]:
    """Configured sidecars, auto-probed for /api/admin/status: "configured
    but unreachable" must surface without the operator duplicating entries
    into web.services (post-mortem 2026-10-05: searXNG sat exited ~7 days
    and the search fallback chain absorbed it silently). Currently: searXNG
    (tools.web.search_endpoint) and a LOCAL jev backend (an openrouter
    backend is a cloud call, not a sidecar)."""
    out = []
    web_tools = (config.get("tools", {}).get("web", {}) or {})
    searx = str(web_tools.get("search_endpoint") or "").strip()
    if web_tools.get("searxng_enabled", True) and searx and searx not in seen_urls:
        out.append({"name": "searXNG (tools.web.search_endpoint)",
                    "url": searx, **await probe(searx)})
    jev_cfg = ((config.get("plugins") or {}).get("jev") or {})
    if jev_cfg.get("enabled") and not str(
            jev_cfg.get("backend") or "").strip():
        jev_url = str(jev_cfg.get("base_url")
                      or "http://127.0.0.1:8791").rstrip("/")
        if jev_url not in seen_urls:
            out.append({"name": "jev sidecar (plugins.jev)",
                        "url": jev_url, **await probe(jev_url)})
    return out


def _annotate_measured_stale(presets: list[dict]) -> None:
    """Per-preset measured_stale badge for the VRAM column: the planner
    ignores a record taken at another ctx/GPU pinning — say so."""
    from tools.model import catalog as _cat
    for p in presets:
        p["measured_stale"] = _cat.measured_stale(p)


def _set_preset_order(store, names) -> None:
    if not isinstance(names, list):
        raise HTTPException(400, "names must be a list of preset names")
    try:
        store.set_order(names)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


def _register_preset_order_route(app, store, runtime, payload, rerender) -> None:
    from runtime import preset_store as ps

    @app.put("/api/admin/preset-order")
    async def admin_preset_order_put(request: Request):
        body = await request.json()
        _set_preset_order(store(), body.get("names"))
        ps.load_into_config(runtime.config)
        out = await asyncio.to_thread(payload)
        out["proxy"] = await rerender()
        return out


# One measurement at a time, box-wide (model.measure hibernates EVERY model).
_MEASURE_JOB: dict = {"name": None, "state": "idle",
                      "result": None, "error": None, "started": 0.0}


async def _measure_run(name: str, runtime) -> None:
    """Background body for the admin measure button. The button click IS the
    confirmation (the tool hibernates the box), so execute runs directly with
    an admin ctx. Cancel-safe: the tool restores hibernated models itself."""
    from runtime.budget import Budget
    from runtime.tool_base import ToolContext
    from tools.model.measure import ModelMeasure
    bcfg = runtime.config.get("budgets") or {}
    ctx = ToolContext(request_id=f"measure-{name}", config=runtime.config,
                      budget=Budget(
                          max_iterations=1,
                          max_wall_clock_s=float(
                              bcfg.get("max_wall_clock_s") or 0),
                          max_cost_usd=float(bcfg.get("max_cost_usd") or 1.0),
                          max_total_tokens=int(
                              bcfg.get("max_total_tokens") or 100000)),
                      owner="admin", is_admin=True,
                      vision_enabled=getattr(runtime, "vision_enabled", False))
    try:
        res = await asyncio.wait_for(
            ModelMeasure().execute({"preset": name}, ctx), timeout=1900)
    except Exception as e:
        _MEASURE_JOB.update(state="error", result=None,
                            error=f"{type(e).__name__}: {e}")
        return
    _MEASURE_JOB.update(state="done" if res.status == "ok" else "error",
                        result=res.result if res.status == "ok" else None,
                        error=None if res.status == "ok"
                        else (res.error or "measure failed"))


def _measure_start(name: str, runtime) -> dict:
    """Validate fast (the UI wants a synchronous refusal), then launch."""
    p = ((runtime.config.get("models") or {}).get("presets") or {}).get(name)
    if not p:
        raise HTTPException(404, "no such preset")
    if p.get("archived"):
        raise HTTPException(400, "archived preset — unarchive it first")
    if (p.get("remote_host") or "").strip():
        raise HTTPException(400, "remote preset — JayNet never launches it, "
                                 "nothing to measure from here")
    if not p.get("alias"):
        raise HTTPException(400, "preset has no litellm alias to probe "
                                 "against — measuring needs one")
    if _MEASURE_JOB["state"] == "running":
        raise HTTPException(409, f"already measuring {_MEASURE_JOB['name']}")
    _MEASURE_JOB.update(name=name, state="running", result=None, error=None,
                        started=time.time())
    # RUF006: keep the task referenced — an unreferenced task may be GC'd.
    _MEASURE_JOB["task"] = asyncio.create_task(_measure_run(name, runtime))
    return {"ok": True, "measuring": name}


def _register_measure_routes(app, runtime) -> None:
    """The preset row's measure button: model.measure as a background task
    (the click IS the confirmation — the tool hibernates the whole box)."""

    @app.post("/api/admin/presets/{name}/measure")
    async def admin_presets_measure(name: str):
        return _measure_start(name, runtime)

    @app.get("/api/admin/presets/measure-status")
    async def admin_presets_measure_status():
        return {k: v for k, v in _MEASURE_JOB.items() if k != "task"}


_MISSING = object()


def _set_nested(d, dotpath, value):
    """Set a nested dict value from a dot-path string."""
    parts = dotpath.split(".")
    for p in parts[:-1]:
        if not isinstance(d.get(p), dict):
            d[p] = {}
        d = d[p]
    d[parts[-1]] = value


def _del_nested(d, dotpath):
    """Remove a nested key (no-op when any level is missing)."""
    parts = dotpath.split(".")
    for p in parts[:-1]:
        d = d.get(p)
        if not isinstance(d, dict):
            return
    d.pop(parts[-1], None)


def _apply_config_update(config: dict, config_path, dotpath: str, value):
    """Apply one override to the live config. A None value RESETS to the
    YAML default — and when the key never existed in the YAML it is DELETED
    instead: a None tombstone crashes dict-iterating consumers (the
    selector's keyword_namespaces loop — erp_demo rename, 2026-10-14)."""
    if value is not None:
        _set_nested(config, dotpath, value)
        return
    # Reset: re-read from YAML (through the loader so relative paths
    # resolve against JAYNET_HOME/JAYNET_DATA like at boot)
    from runtime.config_loader import load_config
    orig = load_config(config_path)
    v: Any = orig
    for p in dotpath.split("."):
        if not isinstance(v, dict) or p not in v:
            v = _MISSING
            break
        v = v[p]
    if v is _MISSING:
        _del_nested(config, dotpath)
    else:
        _set_nested(config, dotpath, v)


async def _stream_restore_upload(file, archive: Path, limit: int, max_mb: int) -> None:
    """Cap an archive upload while streaming it to disk in 1 MiB chunks."""
    size = 0
    with archive.open("wb") as out:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                raise HTTPException(status_code=413,
                                    detail=f"backup exceeds {max_mb} MB limit")
            await asyncio.to_thread(out.write, chunk)


def _restore_backup_archive(archive: Path, tmp: Path, data_dir: Path) -> None:
    """Validate, extract, and whitelist-swap one uploaded backup archive."""
    stage = tmp / "data"
    stage.mkdir()
    try:
        with tarfile.open(archive, mode="r:gz") as tar:
            expanded = 0
            for index, m in enumerate(tar):
                expanded += m.size
                if index >= 100_000 or expanded > 16 * 1024**3 or m.size > 8 * 1024**3:
                    raise HTTPException(413, "backup exceeds extraction limits")
                if not (m.isfile() or m.isdir()):
                    raise HTTPException(400, "unsupported backup member")
                if m.name.startswith("/") or ".." in Path(m.name).parts:
                    raise HTTPException(status_code=400,
                                        detail="unsafe path in archive")
            tar.extractall(stage, filter="data")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400,
                            detail="not a valid .tar.gz backup archive")
    if not any((stage / name).is_file()
               for name in ("users.db", "chats.db", "presets.db", "trace.db",
                            "memory.db", "rag.db", "research.db")):
        raise HTTPException(status_code=400,
                            detail="archive contains no recognized data store")
    from runtime.backup import BACKUP_DIRS, BACKUP_FILES
    for item in stage.iterdir():
        if not (item.suffix == ".db" or item.name in BACKUP_DIRS
                or item.name in BACKUP_FILES):
            continue
        dst = data_dir / item.name
        if item.is_dir():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(item, dst)
        else:
            shutil.copy2(item, str(dst) + ".restore-tmp")
            Path(str(dst) + ".restore-tmp").replace(dst)
            if item.suffix == ".db":
                for ext in ("-wal", "-shm"):
                    p = Path(str(dst) + ext)
                    if p.exists():
                        p.unlink()


def register(app, s):
    runtime = s.runtime
    users = s.users
    chats = s.chats
    flags = s.flags
    reports = s.reports
    tasks = s.tasks
    web_cfg = s.web_cfg
    uploads_dir = s.uploads_dir
    projects_dir = s.projects_dir
    chat_scratch_dir = s.chat_scratch_dir
    budget_defaults_path = s.budget_defaults_path
    data_dir = s.data_dir
    _coerce_budget = s._coerce_budget
    _user = s._user
    started_at = time.time()
    from runtime.paths import RAG_DB

    # ============================ ADMIN ============================
    @app.get("/api/admin/prompt")
    async def get_prompt():
        from runtime import gate_prompt
        overlay = gate_prompt.overlay_path(runtime.config)
        st = gate_prompt.staleness(runtime.config, runtime.config_path)
        return {"content": runtime.system_prompt,
                "path": str(gate_prompt.shipped_path(runtime.config,
                                                     runtime.config_path)),
                "layer": "custom" if overlay.is_file() else "shipped",
                "stale": st["stale"],
                "overlay_mtime": st.get("overlay_mtime"),
                "shipped_mtime": st.get("shipped_mtime"),
                "overlay_path": str(overlay),
                "tweak_bullets": gate_prompt.count_tweak_bullets(
                    runtime.system_prompt or "")}

    @app.put("/api/admin/prompt")
    async def put_prompt(req: PromptRequest):
        from runtime import gate_prompt
        # Live edits land in the overlay ($JAYNET_DATA/custom/), never in the
        # git-managed shipped file — deploys stay conflict-free.
        gate_prompt.save_overlay(runtime.config, req.content)
        runtime.system_prompt = req.content
        return {"ok": True, "bytes": len(req.content), "layer": "custom"}

    @app.delete("/api/admin/prompt")
    async def delete_prompt():
        from runtime import gate_prompt
        if not gate_prompt.revert(runtime.config):
            raise HTTPException(status_code=404,
                                detail="no overlay — already on the shipped prompt")
        runtime.system_prompt, _ = gate_prompt.load(runtime.config,
                                                    runtime.config_path)
        return {"ok": True, "layer": "shipped"}

    # Worker prompts (agent.worker_prompt): the lean per-part prompts a
    # specialist.delegate child runs on. Same overlay layering as the gate
    # prompt — edits land in $JAYNET_DATA/custom/worker[-<tag>].md, shipped
    # files stay pristine. worker_prompt.resolve reads the files fresh on
    # every delegation, so an edit applies to the next child, no restart.
    def _wp_part(part: str) -> str:
        from runtime import worker_prompt
        if not worker_prompt.NAME_RE.match(part):
            raise HTTPException(status_code=400,
                                detail="part must be 'base' or a lowercase "
                                       "strength tag (a-z, 0-9, '-')")
        return part

    @app.get("/api/admin/worker-prompts")
    async def list_worker_prompts():
        from runtime import worker_prompt
        return {"enabled": bool((runtime.config.get("agent") or {})
                                .get("worker_prompt", False)),
                "parts": worker_prompt.parts(runtime.config)}

    @app.get("/api/admin/worker-prompts/{part}")
    async def get_worker_prompt(part: str):
        from runtime import worker_prompt
        return worker_prompt.describe(_wp_part(part), runtime.config)

    @app.put("/api/admin/worker-prompts/{part}")
    async def put_worker_prompt(part: str, req: PromptRequest):
        from runtime import worker_prompt
        d = worker_prompt.describe(_wp_part(part), runtime.config)
        if not d["editable"]:
            raise HTTPException(
                status_code=409,
                detail=f"this part is pinned by agent.worker_prompts "
                       f"({d['pin_path']}) — edit that file or remove the pin")
        worker_prompt.save_overlay(part, req.content)
        return {"ok": True, "bytes": len(req.content), "layer": "custom"}

    @app.delete("/api/admin/worker-prompts/{part}")
    async def delete_worker_prompt(part: str):
        from runtime import worker_prompt
        if not worker_prompt.revert(_wp_part(part)):
            raise HTTPException(status_code=404,
                                detail="no overlay — nothing to revert")
        return {"ok": True}

    # Fold accepted eval tweak bullets back into the prompt prose — the
    # _TWEAK_CAP mechanism otherwise demands this by hand. Draft-then-apply:
    # the model (eval's judge alias — it wrote the tweaks) proposes, the
    # admin reviews/edits in the source editor, apply writes a timestamped
    # backup (DATA isn't git-managed — this is the only rollback path).
    _CONSOLIDATE_SYSTEM = (
        "You consolidate an LLM agent's system prompt. The prompt ends with "
        "a '<!-- eval-proposals -->' section of dated tweak bullets bolted "
        "on by an eval improvement loop. Fold each bullet into the prose "
        "above as a natural instruction in the section where it belongs — "
        "keep the prompt's voice, structure and formatting, and drop the "
        "marker section entirely. Never drop or weaken existing "
        "instructions; never invent rules beyond the bullets. Reply with "
        "ONLY the full consolidated prompt text, no commentary.")

    @app.post("/api/admin/prompt/consolidate")
    async def consolidate_prompt():
        from runtime import eval_runner as _er
        from runtime import gate_prompt
        text = runtime.system_prompt or ""
        bullets = gate_prompt.count_tweak_bullets(text)
        if not bullets:
            raise HTTPException(status_code=400,
                                detail="no eval tweak bullets to consolidate")
        ecfg = _er.config(runtime.config)
        r = await _er._model_text(
            runtime.config, str(ecfg["judge_model"]),
            [{"role": "system", "content": _CONSOLIDATE_SYSTEM},
             {"role": "user", "content": text}],
            temperature=float(ecfg["judge_temperature"]), want_json=False,
            max_tokens=12000)
        if r["status"] != "ok":
            raise HTTPException(status_code=502,
                                detail=f"consolidation model unavailable: "
                                       f"{r['error']}")
        draft = r["content"].strip()
        if len(draft) < 200 or gate_prompt.PROPOSALS_MARKER in draft:
            raise HTTPException(status_code=502,
                                detail="consolidation draft looks wrong — "
                                       "nothing was changed")
        return {"draft": draft, "bullets": bullets, "model": r["model_name"]}

    @app.post("/api/admin/prompt/consolidate/apply")
    async def consolidate_prompt_apply(req: PromptRequest):
        from runtime import gate_prompt
        overlay = gate_prompt.overlay_path(runtime.config)
        ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        backup = overlay.with_name(overlay.name + f".bak-{ts}")
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_text(runtime.system_prompt or "", encoding="utf-8")
        gate_prompt.save_overlay(runtime.config, req.content)
        runtime.system_prompt = req.content
        return {"ok": True, "backup": str(backup), "layer": "custom"}

    @app.get("/api/admin/budget-defaults")
    async def get_budget_defaults_admin():
        b = runtime.config.get("budgets", {})
        return {k: b.get(k) for k in _BUDGET_KEYS}

    @app.put("/api/admin/budget-defaults")
    async def put_budget_defaults_admin(req: BudgetDefaultsRequest):
        vals = _coerce_budget(req.model_dump(), allow_zero=True)
        if not vals:
            raise HTTPException(status_code=400,
                                detail="provide at least one budget value")
        runtime.config["budgets"].update(vals)   # immediate effect for new runs
        try:
            cur = {}
            if budget_defaults_path.exists():
                try:
                    cur = json.loads(budget_defaults_path.read_text())
                except (OSError, json.JSONDecodeError):
                    cur = {}   # a truncated leftover must not 500 every later PUT
            cur.update(vals)
            budget_defaults_path.parent.mkdir(parents=True, exist_ok=True)
            # Atomic write (tmp + replace): a crash mid-write must not leave a
            # truncated file behind (audit B5).
            tmp = budget_defaults_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cur, indent=2))
            tmp.replace(budget_defaults_path)   # atomic on POSIX
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"could not persist: {e}")
        return {k: runtime.config["budgets"].get(k) for k in _BUDGET_KEYS}

    # ---- admin: config editor (read/write runtime config) ----
    def _flatten_config(d, prefix=""):
        """Flatten a nested dict into dot-path → value pairs."""
        out = {}
        for k, v in (d or {}).items():
            path = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                out.update(_flatten_config(v, path))
            else:
                out[path] = v
        return out

    # Keys the config editor does NOT show: seed-only (presets/gpus/binaries —
    # the preset DB wins after first import), boot-only (read once at startup,
    # an override would do nothing until restart), or edited in a dedicated UI
    # (strengths → Admin → Models → Strengths). Keeping them out is honesty,
    # not secrecy: a live-editable-looking row that silently dead-ends is worse
    # than no row. They stay editable in config/runtime.yaml.
    _CONFIG_EDITOR_HIDDEN = (
        "models.presets",      # + models.presets_db (prefix match)
        "models.cloud",        # edited in Admin → Models → Cloud
        "models.routing_order",  # owned by presets.db (Admin → Models → Presets)
        "models.gpu",          # gpus + gpu_info
        "models.binaries",
        "models.boot",
        "models.default_posture",
        "models.strengths",
        "processes.",          # supervisor defs — boot-only, YAML's home
    )

    @app.get("/api/admin/config")
    async def admin_config_get():
        flat = {k: v for k, v in _flatten_config(runtime.config).items()
                if not any(k.startswith(p) for p in _CONFIG_EDITOR_HIDDEN)}
        overrides = users.get_config_overrides()
        # One-line per-key UI help, shipped as config/config-help.yaml.
        from runtime.config_help import load_help
        return {"config": flat, "overrides": overrides,
                "help": load_help(runtime.config_path)}

    @app.put("/api/admin/config")
    async def admin_config_put(request: Request):
        body = await request.json()
        updates = body.get("updates", {})
        if not isinstance(updates, dict):
            raise HTTPException(400, "updates must be a dict of dotpath → value")
        ignored_container = updates.pop("tools.code.container", None) is not None
        # Persist as overrides (don't modify the YAML file)
        cur = users.get_config_overrides()
        cur.pop("tools.code.container", None)
        cur.update(updates)
        # Remove entries that are explicitly set to None (reset to default)
        cur = {k: v for k, v in cur.items() if v is not None}
        users.set_config_overrides(cur)
        # Apply live to the running config
        for dotpath, value in updates.items():
            _apply_config_update(runtime.config, runtime.config_path,
                                 dotpath, value)
        code_cfg = (runtime.config.get("tools") or {}).get("code")
        if isinstance(code_cfg, dict):
            code_cfg.pop("container", None)
        # Typed-section check (audit item 8): validate agent/budgets/
        # tool_selection/eval against their pydantic models — coerces values
        # in place (consumers stay on dicts) and reports nested-key typos
        # with did-you-mean hints. Saves are NEVER rejected (backcompat):
        # the warnings ride the response so the UI can surface them.
        from runtime.config_schema import validate_typed_sections
        warnings = validate_typed_sections(runtime.config)
        if ignored_container:
            warnings.append("tools.code.container is eval-runner-only and was ignored")
        return {"ok": True, "applied": len(updates), "warnings": warnings}

    # ---- admin: model preset catalog (DB-backed; runtime/preset_store) ----
    from runtime import preset_store as ps

    def _store() -> ps.PresetStore:
        return ps.PresetStore(ps.db_path_for(runtime.config))

    def _presets_payload() -> dict:
        """Full Models → Presets payload. BLOCKING (preset DB reads + an smi
        subprocess for live VRAM, up to ~20s worst case) — async routes must
        call it via asyncio.to_thread, never on the event loop."""
        store = _store()
        presets, slots = store.list_full()
        _annotate_measured_stale(presets)
        slot_names = list(dict.fromkeys(
            list(ps.SLOTS) + list(slots)
            + list((runtime.config.get("processes") or {}).keys())))
        ids, info = store.get_gpus()
        gpus = [{"id": g, "label": (info.get(g) or {}).get("label") or "",
                 "vram_gib": (info.get(g) or {}).get("vram_gib")} for g in ids]
        # Live VRAM per card (rocm-smi/nvidia-smi; None = unreadable) — the
        # GPU rows show honest occupancy next to the static topology.
        try:
            from runtime import serving as _srv
            _ctx = type("C", (), {"config": runtime.config})()
            live = {str(g["index"]): g for g in (_srv.read_vram(_ctx) or [])}
            for g in gpus:
                lg = live.get(str(g["id"]))
                if lg:
                    g["free_gib"] = lg.get("free_gib")
        except Exception:
            pass
        import os as _os

        from runtime import paths as _rp
        binaries = [{"name": n, "path": e.get("path") or "",
                     # empty device_env = no GPU pinning (CPU builds); the
                     # launcher's own default only kicks in for pinned cards
                     "device_env": e.get("device_env") or "",
                     # launch backend (llama default for legacy entries) —
                     # drives start-model.sh's hand-off + the editor's fields
                     "type": e.get("type") or "llama",
                     "exists": _os.access(e.get("path") or "", _os.X_OK)}
                    for n, e in store.get_binaries().items()]
        # The launcher's implicit fallback for presets without a binary
        # (start-model.sh: $LLAMA_BIN → $JAYNET_HOME/bin/llama-server) — shown
        # in the UI so "default" stops being an invisible hardcoded path.
        default_bin = (_os.environ.get("LLAMA_BIN", "").strip()
                       or str(_rp.HOME / "bin" / "llama-server"))
        return {"presets": presets, "routing_order": _store().model_order(),
                "cloud_models": [{k: row[k] for k in
                                  ("name", "litellm_alias", "strengths", "enabled", "role")}
                                 | {"ready": not row["key_env"] or row["key_set"]}
                                 for row in _cloud_payload()["models"]],
                "slots": slots, "slot_names": slot_names,
                "gpus": gpus, "binaries": binaries,
                "default_binary": {"path": default_bin,
                                   "exists": _os.access(default_bin, _os.X_OK)},
                # tag → meaning (models.strengths) — the editor hints known
                # tags; delegation routes by them (agent.spawn strength=...)
                "strengths_registry":
                    ((runtime.config.get("models") or {}).get("strengths") or {}),
                # local entries are re-rendered into the generated proxy
                # config (<data>/litellm.yaml) — no manual litellm.yaml edits
                "litellm_note": "local aliases are rendered into the generated proxy config"}

    def _check_device(store: ps.PresetStore, body: dict) -> None:
        """Validate/expand body['gpu'] against the topology (400 on bad ids).
        The UI sends "all" for a full split — expand it to the explicit list."""
        if "gpu" not in body:
            return
        raw = str(body.get("gpu") or "").strip().lower()
        ids, _ = store.get_gpus()
        if raw == "all":
            body["gpu"] = ",".join(ids)
            return
        dev = ps.normalize_gpu(raw)          # raises ValueError → 400
        bad = [g for g in ps.gpu_list({"gpu": dev}) if g not in ids]
        if bad:
            raise HTTPException(400, f"unknown GPU id(s): {', '.join(bad)} — "
                                     "add them under GPUs first")
        body["gpu"] = dev

    def _check_binary(store: ps.PresetStore, body: dict) -> None:
        """body['binary'] must name a registry entry ("" = launcher default)."""
        if "binary" not in body:
            return
        b = str(body.get("binary") or "").strip()
        if b and b not in store.get_binaries():
            raise HTTPException(400, f"unknown binary {b!r} — "
                                     "add it under Binaries first")
        body["binary"] = b

    @app.put("/api/admin/gpus")
    async def admin_gpus_put(request: Request):
        body = await request.json()
        rows = body.get("gpus")
        if not isinstance(rows, list):
            raise HTTPException(400, "gpus must be a list of {id, label, vram_gib}")
        ids, info = [], {}
        for r in rows:
            if not isinstance(r, dict):
                raise HTTPException(400, "each GPU must be an object")
            gid = str(r.get("id") or "").strip().lower()
            if not gid:
                raise HTTPException(400, "GPU id may not be empty")
            ids.append(gid)
            info[gid] = {"label": str(r.get("label") or ""),
                         "vram_gib": r.get("vram_gib")}
        try:
            _store().set_gpus(ids, info)
        except ValueError as e:
            raise HTTPException(409, str(e))
        ps.load_into_config(runtime.config)
        return await asyncio.to_thread(_presets_payload)

    @app.put("/api/admin/binaries")
    async def admin_binaries_put(request: Request):
        body = await request.json()
        rows = body.get("binaries")
        if not isinstance(rows, list):
            raise HTTPException(
                400, "binaries must be a list of {name, path, device_env}")
        bins = {}
        for r in rows:
            if not isinstance(r, dict):
                raise HTTPException(400, "each binary must be an object")
            name = str(r.get("name") or "").strip()
            if not name:
                raise HTTPException(400, "binary name may not be empty")
            bins[name] = {"path": str(r.get("path") or "").strip(),
                          "device_env": str(r.get("device_env") or "").strip(),
                          # launch backend (llama|vllm|radiance|saber); validated
                          # by set_binaries, llama when omitted
                          "type": str(r.get("type") or "").strip()}
        try:
            _store().set_binaries(bins)
        except ValueError as e:
            raise HTTPException(409, str(e))
        _BIN_HELP_CACHE.clear()   # paths may have changed — drop stale --help
        ps.load_into_config(runtime.config)
        out = await asyncio.to_thread(_presets_payload)
        out["proxy"] = await _rerender_local_aliases()
        return out

    # ---- admin: cloud models (DB-backed; runtime/cloud_store) ----
    import os as _os

    from runtime import cloud_store as cs
    from runtime.paths import LITELLM_BASE

    async def _reload_proxy() -> str:
        """Best-effort proxy config reload after a catalog change: LiteLLM's
        /reload endpoint when the running version has it, else a user-service
        restart. Never raises — the string tells the admin what happened."""
        base = ((runtime.config.get("orchestrator") or {}).get("litellm_base")
                or LITELLM_BASE)
        key = _os.environ.get("LITELLM_MASTER_KEY", "")
        try:
            async with httpx.AsyncClient(timeout=3) as cl:
                r = await cl.post(f"{base}/reload",
                                  headers={"Authorization": f"Bearer {key}"})
            if r.status_code < 400:
                return "proxy reloaded"
        except Exception:
            pass
        import asyncio
        try:
            proc = await asyncio.create_subprocess_exec(
                "systemctl", "--user", "restart", "litellm-proxy",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(proc.wait(), 15)
            return ("litellm-proxy restarted" if proc.returncode == 0
                    else "restart litellm-proxy manually to apply")
        except Exception:
            return "restart litellm-proxy manually to apply"

    async def _rerender_local_aliases() -> str:
        """Preset/slot edits change the LOCAL half of the generated proxy
        config too (specialist2/3 + vision aliases, api_base ports) — re-render
        and reload exactly like the cloud-models route, or a newly assigned
        local alias 404s at the proxy until the next manual restart."""
        try:
            cs.write_rendered(runtime.config)
            return await _reload_proxy()
        except Exception:
            return "render failed — restart litellm-proxy manually"

    def _cloud_payload(proxy: str | None = None) -> dict:
        rows = cs.CloudStore(ps.db_path_for(runtime.config)).list()
        for r in rows:
            # boolean only — key VALUES never leave jaynet.env
            r["key_set"] = bool(r["key_env"]) and bool(
                _os.environ.get(r["key_env"]))
        out = {"models": rows, "strengths_registry": (runtime.config.get("models") or {}).get("strengths") or {}}
        if proxy:
            out["proxy"] = proxy
        return out

    @app.get("/api/admin/cloud-models")
    async def admin_cloud_models_get():
        return _cloud_payload()

    @app.put("/api/admin/cloud-models")
    async def admin_cloud_models_put(request: Request):
        body = await request.json()
        rows = body.get("models")
        if not isinstance(rows, list):
            raise HTTPException(400, "models must be a list of objects")
        try:
            cloud_store = cs.CloudStore(ps.db_path_for(runtime.config))
            previous = cloud_store.list()
            cloud_store.replace_all(rows)
        except ValueError as e:
            raise HTTPException(400, str(e))
        cs.load_into_config(runtime.config)
        # Strength edits affect the runtime only. Avoid interrupting in-flight
        # requests by restarting the proxy when deployments are unchanged.
        if ([dict(r, strengths=[]) for r in previous] ==
                [dict(r, strengths=[]) for r in cloud_store.list()]):
            return _cloud_payload("applied without proxy reload")
        try:
            cs.write_rendered(runtime.config)
            proxy = await _reload_proxy()
        except Exception:
            proxy = "render failed — restart litellm-proxy manually"
        return _cloud_payload(proxy)

    @app.get("/api/admin/presets")
    async def admin_presets_get():
        return await asyncio.to_thread(_presets_payload)

    _register_preset_order_route(app, _store, runtime, _presets_payload, _rerender_local_aliases)

    @app.post("/api/admin/presets")
    async def admin_presets_create(request: Request):
        body = await request.json()
        store = _store()
        try:
            _check_device(store, body)
            _check_binary(store, body)
            store.upsert((body.get("name") or "").strip(), body,
                         conf=body.get("conf"), create=True)
        except ValueError as e:
            raise HTTPException(400, str(e))
        ps.load_into_config(runtime.config)
        out = await asyncio.to_thread(_presets_payload)
        out["proxy"] = await _rerender_local_aliases()
        return out

    @app.put("/api/admin/presets/{name}")
    async def admin_presets_update(name: str, request: Request):
        body = await request.json()
        store = _store()
        try:
            _check_device(store, body)
            _check_binary(store, body)
            store.upsert(name, body, conf=body.get("conf"))
        except KeyError:
            raise HTTPException(404, "no such preset")
        except ValueError as e:
            raise HTTPException(400, str(e))
        ps.load_into_config(runtime.config)
        out = await asyncio.to_thread(_presets_payload)
        out["proxy"] = await _rerender_local_aliases()
        return out

    @app.delete("/api/admin/presets/{name}")
    async def admin_presets_delete(name: str):
        try:
            _store().delete(name)
        except KeyError:
            raise HTTPException(404, "no such preset")
        except ValueError as e:
            raise HTTPException(409, str(e))
        ps.load_into_config(runtime.config)
        out = await asyncio.to_thread(_presets_payload)
        out["proxy"] = await _rerender_local_aliases()
        return out

    _register_measure_routes(app, runtime)

    # ---- preset packs (.jaypack, kind 'preset') — share a preset between
    # installs. The pack carries the DB record incl. the conf launch text;
    # model paths/binary names are machine-specific and adjusted after import.
    def _pack_roots():
        import dataclasses

        from runtime import jaypack
        return dataclasses.replace(jaypack.default_roots(),
                                   presets_db=ps.db_path_for(runtime.config))

    @app.get("/api/admin/presets/{name}/export")
    async def admin_preset_export(name: str):
        from runtime import jaypack
        try:
            data = jaypack.build_pack("preset", name, roots=_pack_roots())
        except jaypack.JaypackError as e:
            raise HTTPException(404, str(e))
        return Response(
            content=data, media_type="application/zip",
            headers={"Content-Disposition":
                     f'attachment; filename="{name}.jaypack"'})

    @app.post("/api/admin/presets/import")
    async def admin_preset_import(file: UploadFile = File(...),
                                  overwrite: bool = False):
        from runtime import jaypack
        data = await read_upload_capped(file, jaypack._MAX_BYTES,
                                        "pack exceeds the 5 MB limit")
        try:
            manifest = jaypack.inspect_pack(data)
        except jaypack.JaypackError as e:
            raise HTTPException(400, f"invalid pack: {e}")
        if manifest["kind"] != "preset":
            raise HTTPException(400, f"not a preset pack (kind "
                                     f"'{manifest['kind']}') — import those "
                                     "in Studio")
        name = manifest["name"]
        clash = _store().get(name)
        if clash and not overwrite:
            raise HTTPException(
                409, {"error": f"preset '{name}' already exists — retry with "
                               "?overwrite=true to replace it",
                      "manifest": manifest})
        try:
            jaypack.install_pack(data, overwrite=overwrite,
                                 roots=_pack_roots())
        except FileExistsError:
            raise HTTPException(
                409, {"error": f"preset '{name}' already exists — retry with "
                               "?overwrite=true to replace it",
                      "manifest": manifest})
        except jaypack.JaypackError as e:
            raise HTTPException(400, f"invalid pack: {e}")
        ps.load_into_config(runtime.config)
        out = await asyncio.to_thread(_presets_payload)
        out["proxy"] = await _rerender_local_aliases()
        out["installed"] = name
        return out

    @app.put("/api/admin/preset-slots")
    async def admin_preset_slots_put(request: Request):
        body = await request.json()
        updates = body.get("updates")
        if not isinstance(updates, dict):
            raise HTTPException(400, "updates must be {slot: preset}")
        store = _store()
        try:
            for slot, preset in updates.items():
                store.set_slot(slot, preset)
        except KeyError as e:
            raise HTTPException(404, f"unknown preset: {e.args[0]}")
        except ValueError as e:
            raise HTTPException(400, str(e))
        ps.load_into_config(runtime.config)
        out = await asyncio.to_thread(_presets_payload)
        out["proxy"] = await _rerender_local_aliases()
        return out

    # ---- admin: models-dir inventory + binary --help viewer ----
    import runtime.paths as _rt_paths
    from web.projects import tree as _proj_tree

    # Conf keys that reference files inside the models dir (the launcher's
    # whitelist in scripts/start-model.sh — everything else is ignored there).
    _MODEL_FILE_KEYS = ("MODEL_PATH", "MMPROJ", "TOOLS_TEMPLATE", "MTP_MODEL")

    def _conf_model_refs(conf: str) -> list[str]:
        """Absolute file paths a conf's MODEL_PATH/MMPROJ/TOOLS_TEMPLATE point
        at, with the same textual $ORCH_MODELS expansion the launcher does."""
        refs = []
        for line in (conf or "").splitlines():
            key, sep, val = line.partition("=")
            if not sep or key.strip() not in _MODEL_FILE_KEYS:
                continue
            val = val.split("#", 1)[0].strip()   # launcher strips inline comments
            if not val or val == "none":
                continue
            for var in ("${ORCH_MODELS}", "$ORCH_MODELS",
                        "${JAYNET_MODELS}", "$JAYNET_MODELS"):
                val = val.replace(var, str(_rt_paths.MODELS_DIR))
            refs.append(val)
        return refs

    def _assigned_models() -> dict:
        """models-dir-relative file path → [preset names] referencing it."""
        out: dict[str, list[str]] = {}
        presets, _slots = _store().list_full()
        for p in presets:
            if p.get("remote_host"):
                continue            # remote presets serve no local weights
            for ref in _conf_model_refs(p.get("conf") or ""):
                rp = Path(ref)
                if not rp.is_absolute():
                    continue
                try:
                    rel = rp.resolve().relative_to(_rt_paths.MODELS_DIR.resolve())
                except (OSError, ValueError):
                    continue        # outside the models dir
                names = out.setdefault(rel.as_posix(), [])
                if p["name"] not in names:
                    names.append(p["name"])
        return out

    @app.get("/api/admin/models/tree")
    async def admin_models_tree():
        # tree() returns [] for a missing dir — an empty inventory, not an error
        return {"entries": _proj_tree(_rt_paths.MODELS_DIR),
                "assigned": _assigned_models(),
                "models_dir": str(_rt_paths.MODELS_DIR)}

    @app.delete("/api/admin/models/file")
    async def admin_models_delete(request: Request):
        """Delete a file or folder inside the models dir. Refuses anything a
        preset still references (the ★ in the browser) — repoint or delete
        the preset first. Folders go recursively, same guard per contained
        file."""
        from web.projects import safe_join
        body = await request.json()
        rel = str(body.get("path") or "").strip().strip("/")
        if not rel or rel == ".":
            raise HTTPException(400, "path required")
        target = safe_join(_rt_paths.MODELS_DIR, rel)
        if target is None or not target.exists():
            raise HTTPException(404, "no such file or folder in the models dir")
        if target == _rt_paths.MODELS_DIR.resolve():
            raise HTTPException(400, "refusing to delete the models dir itself")
        rel = target.relative_to(_rt_paths.MODELS_DIR.resolve()).as_posix()
        assigned = _assigned_models()
        if target.is_dir():
            prefix = rel + "/"
            blocked = {p: names for p, names in assigned.items()
                       if p.startswith(prefix)}
        else:
            blocked = ({rel: assigned[rel]} if rel in assigned else {})
        if blocked:
            who = sorted({n for names in blocked.values() for n in names})
            raise HTTPException(
                409, f"still used by preset(s): {', '.join(who)} — "
                     "repoint or delete the preset first")
        kind = "dir" if target.is_dir() else "file"
        def _rm():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        await asyncio.to_thread(_rm)
        return {"deleted": rel, "type": kind}

    @app.get("/api/admin/binaries/{name}/help")
    async def admin_binary_help(name: str):
        entry = _store().get_binaries().get(name)
        if entry is None:
            raise HTTPException(404, f"unknown binary {name!r}")
        path = entry.get("path") or ""
        if not _os.path.isfile(path) or not _os.access(path, _os.X_OK):
            raise HTTPException(400, f"not an executable on this host: {path}")
        if path in _BIN_HELP_CACHE:
            return _BIN_HELP_CACHE[path]
        try:
            # Blocking subprocess off the event loop (audit B3): first call
            # per binary would otherwise stall every in-flight run/SSE/ticker
            # for up to 15s.
            out = await asyncio.to_thread(_run_binary_help, path)
        except subprocess.TimeoutExpired:
            raise HTTPException(502, f"{name} --help timed out after 15s")
        except OSError as e:
            raise HTTPException(502, f"could not run {path}: {e}")
        if not out.strip():
            raise HTTPException(502, f"{name} --help produced no output")
        payload = {"name": name, "path": path, "help": out[:_BIN_HELP_LIMIT]}
        _BIN_HELP_CACHE[path] = payload
        return payload

    # ---- admin: HuggingFace downloader (runtime/hf_pull.py) ----
    from runtime import hf_pull

    def _next_free_port() -> int:
        ports = [p.get("port") for p in (_presets_payload().get("presets") or [])]
        nums = [int(p) for p in ports if isinstance(p, int) or
                (isinstance(p, str) and p.isdigit())]
        return (max(nums) + 1) if nums else 8080

    @app.get("/api/admin/hf/files")
    async def admin_hf_files(repo: str = ""):
        try:
            # Blocking HF HTTP off the event loop (audit B2).
            files = await asyncio.to_thread(hf_pull.list_files, repo)
        except hf_pull.HfError as e:
            raise HTTPException(400, str(e))
        return {"repo": repo, "files": [{"name": n, "size": s, "kind": k}
                                        for n, s, k in files]}

    @app.post("/api/admin/hf/download")
    async def admin_hf_download(request: Request):
        body = await request.json()
        try:
            job = hf_pull.start_job(str(body.get("repo") or ""),
                                    str(body.get("file") or ""))
        except hf_pull.HfError as e:
            raise HTTPException(400, str(e))
        return {"job": job}

    @app.get("/api/admin/hf/jobs")
    async def admin_hf_jobs():
        return {"jobs": hf_pull.jobs()}

    @app.post("/api/admin/hf/cancel")
    async def admin_hf_cancel(request: Request):
        body = await request.json()
        job = hf_pull.cancel_job(str(body.get("id") or ""))
        if job is None:
            raise HTTPException(404, "no such job")
        return {"job": job}

    @app.delete("/api/admin/hf/jobs/{job_id}")
    async def admin_hf_dismiss(job_id: str):
        if not hf_pull.dismiss_job(job_id):
            raise HTTPException(409, "no such job or still running")
        return {"dismissed": job_id}

    @app.get("/api/admin/hf/preset-suggestion")
    async def admin_hf_preset_suggestion(repo: str = "", file: str = ""):
        try:
            # _next_free_port() walks _presets_payload(), whose live-VRAM
            # read is a sync smi subprocess (up to 20 s) — compute it inside
            # the thread, not as a kwarg evaluated on the event loop.
            def _suggest():
                return hf_pull.suggest_preset(repo, file,
                                              port=_next_free_port())
            s = await asyncio.to_thread(_suggest)
        except hf_pull.HfError as e:
            raise HTTPException(400, str(e))
        # Strength priors (tools/model/priors): benchmark-distilled hints for
        # known model families — a starting point for the editor's strengths
        # field, never a measurement. Unknown families get an empty list.
        from tools.model.priors import priors_for, suggest_strengths
        s["strengths"] = suggest_strengths(repo)
        s["strength_notes"] = [h["note"] for h in priors_for(repo)]
        return s

    # ---- admin: global tool toggles ----
    @app.get("/api/admin/disabled-tools")
    async def admin_disabled_tools_get():
        disabled = set(users.get_global_disabled_tools())
        tools = sorted(runtime.registry.all(), key=lambda t: t.name)
        # First description line only (the catalog convention) — the model
        # sees the full text; the grid just needs the gist. next(iter(...))
        # so a tool with an empty description yields "" instead of a 500.
        return {
            "tools": [{"name": t.name, "disabled": t.name in disabled,
                       "description": next(iter((t.description or "")
                                                .splitlines()), "")}
                      for t in tools],
            "disabled": sorted(disabled),
        }

    @app.put("/api/admin/disabled-tools")
    async def admin_disabled_tools_put(request: Request):
        body = await request.json()
        disabled = body.get("disabled", [])
        if not isinstance(disabled, list):
            raise HTTPException(400, "disabled must be a list of tool names")
        users.set_global_disabled_tools(disabled)
        return {"ok": True, "disabled": sorted(set(disabled))}

    # ---- admin: tool-description overrides ($JAYNET_DATA/custom/tool-overrides.yaml)
    # The apply-target for accepted eval proposals of class tool-description —
    # and the place stale wording goes to shadow shipped descriptions forever
    # if nobody prunes it. List/add/remove here; removal restores the shipped
    # text live (pristine stash from runtime.tool_overrides.apply).
    @app.get("/api/admin/tool-overrides")
    async def admin_tool_overrides_get():
        from runtime import tool_overrides
        ov = tool_overrides.load()
        return {"overrides": [
            {"name": name, "description": desc,
             "known": runtime.registry.get(name) is not None}
            for name, desc in sorted(ov.items())]}

    @app.put("/api/admin/tool-overrides")
    async def admin_tool_overrides_put(request: Request):
        from runtime import tool_overrides
        body = await request.json()
        name = str(body.get("name") or "").strip()
        desc = str(body.get("description") or "").strip()
        if runtime.registry.get(name) is None:
            raise HTTPException(400, f"unknown tool: {name!r}")
        if not desc:
            raise HTTPException(400, "description must not be empty")
        ov = tool_overrides.load()
        ov[name] = desc
        tool_overrides.save(ov)
        tool_overrides.apply(runtime.registry, {name: desc})
        return {"ok": True, "overrides": len(ov)}

    @app.delete("/api/admin/tool-overrides/{name}")
    async def admin_tool_overrides_delete(name: str):
        from runtime import tool_overrides
        ov = tool_overrides.load()
        if name not in ov:
            raise HTTPException(404, f"no override for {name!r}")
        del ov[name]
        tool_overrides.save(ov)
        restored = tool_overrides.restore(runtime.registry, name)
        return {"ok": True, "overrides": len(ov), "restored": restored}

    # ---- admin: MCP servers (tools.mcp.servers) ----
    _MCP_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
    _MCP_KEYS = ("url", "command", "args", "env", "confirm", "timeout_s")

    def _mcp_servers() -> dict:
        return ((((runtime.config.get("tools") or {}).get("mcp") or {})
                 .get("servers")) or {})

    def _validate_mcp_servers(raw) -> dict:
        if not isinstance(raw, dict):
            raise HTTPException(400, "servers must be an object of name → config")
        out = {}
        for name, cfg in raw.items():
            name = str(name).strip()
            if not _MCP_NAME_RE.match(name):
                raise HTTPException(400, f"invalid server name '{name}' "
                                    "(lowercase letters, digits, - and _)")
            if not isinstance(cfg, dict):
                raise HTTPException(400, f"server '{name}': config must be an object")
            if not cfg.get("url") and not cfg.get("command"):
                raise HTTPException(400, f"server '{name}': needs either "
                                    "'url' (HTTP) or 'command' (stdio)")
            clean = {k: v for k, v in cfg.items() if k in _MCP_KEYS}
            for key in ("url", "command"):
                if key in clean and not isinstance(clean[key], str):
                    raise HTTPException(400, f"server '{name}': {key} must be a string")
            if "args" in clean:
                if not isinstance(clean["args"], list) or \
                        not all(isinstance(a, str) for a in clean["args"]):
                    raise HTTPException(400, f"server '{name}': args must be a "
                                        "list of strings")
            if "env" in clean:
                if not isinstance(clean["env"], dict):
                    raise HTTPException(400, f"server '{name}': env must be an object")
                clean["env"] = {str(k): str(v) for k, v in clean["env"].items()}
            if "timeout_s" in clean:
                if not isinstance(clean["timeout_s"], (int, float)) \
                        or isinstance(clean["timeout_s"], bool):
                    raise HTTPException(400, f"server '{name}': timeout_s must be a number")
            clean["confirm"] = bool(clean.get("confirm", True))
            out[name] = clean
        return out

    @app.get("/api/admin/mcp-servers")
    async def admin_mcp_servers_get():
        try:
            import importlib.util as _ilu
            available = _ilu.find_spec("mcp") is not None
        except Exception:
            available = False
        servers = _mcp_servers()
        # C1: YAML never enforced the slug — flag names the manager can
        # never save back, so one legacy entry doesn't block every later
        # save with a surprise 400.
        invalid = [n for n in servers if not _MCP_NAME_RE.match(str(n))]
        # C2: provenance — without an override the list comes straight from
        # runtime.yaml, and "delete all" would resurrect it.
        overridden = "tools.mcp.servers" in users.get_config_overrides()
        return {"servers": servers, "available": available,
                "invalid_names": invalid, "overridden": overridden,
                "timeout_s": (((runtime.config.get("tools") or {}).get("mcp") or {})
                              .get("timeout_s", 30))}

    @app.put("/api/admin/mcp-servers")
    async def admin_mcp_servers_put(request: Request):
        body = await request.json()
        servers = _validate_mcp_servers(body.get("servers"))
        # Persist as one config override + apply live (no restart needed;
        # mcp.* read the config per call).
        cur = users.get_config_overrides()
        if servers:
            cur["tools.mcp.servers"] = servers
            _set_nested(runtime.config, "tools.mcp.servers", servers)
        else:
            # Cleared: drop the override and fall back to the YAML value.
            cur.pop("tools.mcp.servers", None)
            from runtime.config_loader import load_config
            orig = load_config(runtime.config_path)
            yaml_servers = ((((orig.get("tools") or {}).get("mcp") or {})
                             .get("servers")) or {})
            _set_nested(runtime.config, "tools.mcp.servers", yaml_servers)
        users.set_config_overrides(cur)
        try:
            from tools.mcp import client as mcp_client
            mcp_client.reset_cache()
        except Exception:
            pass
        return {"ok": True, "servers": sorted(servers)}

    @app.post("/api/admin/mcp-servers/test")
    async def admin_mcp_servers_test(request: Request):
        body = await request.json()
        name = str((body or {}).get("name") or "")
        cfg = _mcp_servers().get(name)
        if cfg is None:
            raise HTTPException(404, f"unknown MCP server '{name}'")
        from tools.mcp import client as mcp_client
        # A Test should probe NOW, not replay the 300s discovery cache.
        mcp_client.reset_cache(name)
        try:
            # Same timeout the chat-side tools would use (capped).
            timeout = min(mcp_client.timeout_s(runtime.config, cfg), 120.0)
            tools = await mcp_client.list_tools(runtime.config, name, timeout)
        except mcp_client.McpError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "tools": tools}

    @app.get("/api/admin/status")
    async def admin_status():
        async def probe(url: str) -> dict:
            t0 = time.monotonic()
            try:
                async with httpx.AsyncClient(timeout=4) as c:
                    r = await c.get(url)
                return {"ok": r.status_code < 500, "status": r.status_code,
                        "latency_ms": int((time.monotonic() - t0) * 1000)}
            except Exception as e:
                return {"ok": False, "error": f"{type(e).__name__}: {e}"}

        services = [{"name": "LiteLLM proxy", "url": runtime.litellm_base,
                     # /health requires an API key (probing it headerless makes
                     # the proxy log an auth ERROR); /health/liveliness is the
                     # unauthenticated route meant for exactly this.
                     **await probe(runtime.litellm_base + "/health/liveliness")}]
        seen_urls = {services[0]["url"]}
        for sv in (web_cfg.get("services") or []):
            seen_urls.add(sv.get("url"))
            services.append({"name": sv.get("name", sv.get("url")), "url": sv.get("url"),
                             **await probe(sv["url"])})
        services.extend(await _sidecar_services(runtime.config, seen_urls,
                                                probe))

        storage = []
        for name, p in [("trace", runtime.config["trace"]["db_path"]),
                        ("chats", chats.db_path), ("users", users.db_path),
                        ("memory", (runtime.config.get("tools", {}).get("memory", {}) or {}).get("db_path")),
                        ("rag", (runtime.config.get("tools", {}).get("rag", {}) or {}).get("db_path"))]:
            if p and Path(p).exists():
                storage.append({"name": name, "path": str(p),
                                "size_bytes": Path(p).stat().st_size})

        from runtime import preset_store as _ps
        from tools.web.search_services import budget_status
        brain_preset = _ps.slot_preset_name(runtime.config, "brain")
        return {
            "process": {
                "version": __version__,
                "uptime_s": int(time.time() - started_at),
                "active_runs": sum(1 for t in tasks.values()
                                   if t is not None and not t.done()),
                "tools": len(runtime.registry.all()),
                # the preset serving the brain slot (e.g. "occamy-1-0"), not
                # the LiteLLM alias ("local-orchestrator") — that's the plumbing.
                "model": brain_preset or runtime.model,
                "model_alias": runtime.model,
                "users": users.count(),
            },
            "services": services,
            "search_health": search_health(),
            "tavily": await budget_status(runtime.config),
            # Successful LiteLLM fallbacks otherwise hide the backend error.
            # Expose only aliases/timestamp — never the eval attribution tag.
            "model_fallbacks": [
                {k: e.get(k) for k in ("ts", "requested", "served")}
                for e in list(getattr(runtime, "_served_model_log", ()) or ())[-20:]],
            "models": sorted((runtime.cost_table or {}).keys()),
            "storage": storage,
        }

    # ---- admin: update check (report-only; runtime/update_check.py) ----
    @app.get("/api/admin/updates")
    async def admin_updates(refresh: int = 0):
        """Installed vs upstream versions for active/installed components —
        the Admin → Status & Usage → Overview Updates card. Never auto-updates;
        results cache 24h, refresh=1 forces a fresh probe
        (updates.enabled: false closes the endpoint)."""
        if not ((runtime.config.get("updates") or {}).get("enabled", True)):
            return {"enabled": False, "components": []}
        import os as _os

        from runtime import paths as _rp
        from runtime import update_check
        entries = list(_store().get_binaries().values())
        by_type = {f"{kind}_bins": [e.get("path") or "" for e in entries
                                   if (e.get("type") or "llama") == kind]
                   for kind in ("llama", "vllm", "radiance")}
        # The launcher's implicit fallback for presets without a binary
        # (start-model.sh: $LLAMA_BIN → $JAYNET_HOME/bin/llama-server).
        by_type["llama_bins"].append(
            _os.environ.get("LLAMA_BIN", "").strip()
            or str(_rp.HOME / "bin" / "llama-server"))
        plugins = runtime.config.get("plugins") or {}
        return await update_check.check_updates(
            **by_type, h5i_active=bool((plugins.get("h5i") or {}).get("enabled")),
            jev_active=bool((plugins.get("jev") or {}).get("enabled")),
            refresh=bool(refresh))

    # ---- admin: service restart (whitelisted user units only — the names are
    # constants here, never request data) ----
    _RESTARTABLE = {
        "litellm-proxy": ["litellm-proxy"],
        # this very console; the legacy unit name is the fallback for older
        # installs
        "jaynet-web": ["jaynet-web", "orchestrator-web"],
    }

    @app.post("/api/admin/services/restart")
    async def admin_service_restart(request: Request):
        body = await request.json()
        name = str(body.get("service") or "")
        units = _RESTARTABLE.get(name)
        if not units:
            raise HTTPException(400, f"service '{name}' is not restartable here")
        if name == "jaynet-web":
            # self-restart: delayed + detached, so the response leaves before
            # this process dies with the unit. If the child survives (first
            # unit missing → fallback ran, or both failed), log the outcome —
            # a silently dying fallback leaves the UI saying "restarting".
            cmd = ("sleep 1; "
                   + " || ".join(f"systemctl --user restart {u}" for u in units)
                   + "; rc=$?; command -v logger >/dev/null 2>&1"
                     " && logger -t jaynet-web"
                     " \"console self-restart chain finished (exit $rc)\""
                     " || true")
            # to_thread: the spawn itself (fork/exec of a DETACHED child —
            # never awaited) must not stall the event loop (ASYNC220).
            await asyncio.to_thread(
                subprocess.Popen, ["bash", "-c", cmd], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
            return {"ok": True, "service": name,
                    "note": "restarting — the console drops; reload in a few seconds"}
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "--user", "restart", units[0],
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            await asyncio.wait_for(proc.wait(), 15)
        except TimeoutError:
            raise HTTPException(504, f"restart of {units[0]} timed out")
        if proc.returncode != 0:
            raise HTTPException(502, f"systemctl restart {units[0]} failed "
                                     f"(exit {proc.returncode})")
        return {"ok": True, "service": name}

    # ---- admin: hardware status (RAM, CPU temp, GPU VRAM/temp) ----
    def _ram_info() -> dict:
        vals = {}
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                k, _, rest = line.partition(":")
                if k in ("MemTotal", "MemAvailable"):
                    vals[k] = int(rest.strip().split()[0])   # kB
        except Exception:
            return {}
        total = vals.get("MemTotal")
        if not total:
            return {}
        used = total - vals.get("MemAvailable", 0)
        return {"total_gib": round(total / 1048576, 1),
                "used_gib": round(used / 1048576, 1),
                "used_pct": round(used / total * 100, 1)}

    def _cpu_temp() -> float | None:
        """Hottest hwmon sensor (°C) — close enough to 'CPU temp' for a panel."""
        import glob
        best = None
        for p in glob.glob("/sys/class/hwmon/hwmon*/temp*_input"):
            try:
                t = int(Path(p).read_text().strip()) / 1000
            except Exception:
                continue
            if 0 < t < 150:
                best = t if best is None else max(best, t)
        return best

    @app.get("/api/admin/hardware")
    async def admin_hardware():
        gpus, gpu_err = [], None
        try:
            # Reuse the gpu.status tool's rocm-smi resolve/run/parse helpers —
            # they already handle PATH-less services and ROCm field drift.
            from types import SimpleNamespace

            from tools.gpu.status import _parse_rocm_smi, _resolve, _run
            rocm_smi = _resolve("rocm-smi", SimpleNamespace(config=runtime.config))
            if rocm_smi:
                rc, out, err = await _run([
                    rocm_smi, "--showmeminfo", "vram", "--showuse",
                    "--showtemp", "--showpower", "--json"], timeout=8)
                if rc == 0 and out.strip():
                    try:
                        gpus = _parse_rocm_smi(out)
                    except Exception as e:
                        gpu_err = f"rocm-smi parse: {e}"
                else:
                    gpu_err = err.strip() or f"rocm-smi rc {rc}"
            else:
                gpu_err = "rocm-smi not found"
        except Exception as e:
            gpu_err = f"{type(e).__name__}: {e}"
        return {"ram": _ram_info(), "cpu_temp_c": _cpu_temp(), "gpus": gpus,
                "gpu_error": None if gpus else gpu_err}

    @app.get("/api/admin/logs")
    async def admin_logs(request: Request, limit: int = 50, run_id: str | None = None):
        db = runtime.config["trace"]["db_path"]
        if not Path(db).exists():
            return {"runs": [], "events": []}
        conn = sqlite3.connect(db, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            if run_id:
                rows = conn.execute(
                    "SELECT ts, kind, iteration, payload_json FROM events "
                    "WHERE run_id=? ORDER BY id LIMIT 500", (run_id,)).fetchall()
                owner = conn.execute("SELECT owner FROM runs WHERE id=?", (run_id,)).fetchone()
                if owner and owner[0] == request.state.user["username"]:
                    return {"events": [dict(r) for r in rows]}
                return {"events": [{**dict(row), "payload_json": json.dumps(
                    _scrub_payload(row["kind"], row["payload_json"], False))} for row in rows]}
            rows = conn.execute(
                "SELECT id, started_at, finished_at, status, owner, error, "
                "substr(user_message,1,160) AS message FROM runs "
                "ORDER BY started_at DESC LIMIT ?", (max(1, min(limit, 200)),)).fetchall()
            runs = []
            for r in rows:
                d = dict(r)
                if d.pop("owner") != request.state.user["username"]:
                    d["message"] = d["error"] = "<stripped>"
                if d.get("finished_at") and d.get("started_at"):
                    d["duration_s"] = round(d["finished_at"] - d["started_at"], 2)
                runs.append(d)
            return {"runs": runs}
        finally:
            conn.close()

    # ---- admin: flagged sessions (privacy-safe debugging) ----
    # Content-bearing keys across event kinds — same set as
    # Trace._strip_content: the admin sees the flow (tool names, errors,
    # iterations, timings), never the user's messages or tool contents.
    from runtime.trace import Trace
    _PRIV_CAP = 2000   # chars of user message / final answer per flagged run

    def _scrub_payload(kind: str, payload_json: str, include_private: bool):
        # include_private=1 (user opt-in on the flag): the run_start message and
        # run_finish answer stay in, capped; every other content key and every
        # other event kind stays stripped exactly as before.
        keep = include_private and kind in ("run_start", "run_finish")
        try:
            p = json.loads(payload_json or "{}")
        except Exception:
            p = {}
        if isinstance(p, dict):
            out = Trace._strip_content(p)
            if keep:
                key = "message" if kind == "run_start" else "answer"
                if isinstance(p.get(key), str):
                    out[key] = p[key][:_PRIV_CAP]
            return out
        return {}

    def _flag_runs(flag: dict) -> tuple[list, list]:
        """Scrubbed run digests for a flag (detail view + procedure miner —
        privacy is applied HERE, once, so neither consumer can leak)."""
        runs_out, missing = [], []
        db = runtime.config["trace"]["db_path"]
        conn = sqlite3.connect(db, timeout=10) if Path(db).exists() else None
        if conn:
            conn.row_factory = sqlite3.Row
        try:
            for rid in (flag["run_ids"] if conn else []):
                # Metadata only: user_message/final_answer stay in the trace DB.
                run = conn.execute(
                    "SELECT id, started_at, finished_at, status, error, "
                    "COALESCE(total_tokens,0) AS total_tokens, "
                    "COALESCE(cost_usd,0) AS cost_usd FROM runs WHERE id=?",
                    (rid,)).fetchone()
                if not run:
                    missing.append(rid)   # pruned by trace retention
                    continue
                events = conn.execute(
                    "SELECT ts, kind, iteration, payload_json FROM events "
                    "WHERE run_id=? ORDER BY id LIMIT 500", (rid,)).fetchall()
                d = dict(run)
                if d.get("finished_at") and d.get("started_at"):
                    d["duration_s"] = round(d["finished_at"] - d["started_at"], 2)
                priv = bool(flag.get("include_private"))
                d["events"] = [{"ts": e[0], "kind": e[1], "iteration": e[2],
                                "payload": _scrub_payload(e[1], e[3], priv)}
                               for e in events]
                runs_out.append(d)
        finally:
            if conn:
                conn.close()
        return runs_out, missing

    @app.get("/api/admin/flags")
    async def admin_flags():
        return {"flags": flags.list()}

    @app.get("/api/admin/flags/{flag_id}")
    async def admin_flag_detail(flag_id: str):
        flag = flags.get(flag_id)
        if not flag:
            raise HTTPException(status_code=404, detail="no such flag")
        runs_out, missing = _flag_runs(flag)
        return {"flag": flag, "runs": runs_out, "missing_runs": missing,
                # Coroner reports for the flagged runs (auto-triggered or
                # written by the flag attach pass).
                "reports": reports.for_runs(flag["run_ids"])}

    # ---- procedure miner on a flagged session: the user's 'what went
    # wrong' note + the scrubbed runs feed the judge; the draft returns for
    # review, never auto-live (Studio writes it with draft: true).
    @app.post("/api/admin/flags/{flag_id}/mine-procedure")
    async def admin_flag_mine_procedure(flag_id: str):
        from runtime import procedure_miner
        flag = flags.get(flag_id)
        if not flag:
            raise HTTPException(status_code=404, detail="no such flag")
        runs_out, _missing = _flag_runs(flag)
        out = await procedure_miner.mine_from_flag(runtime.config, flag,
                                                   runs_out)
        if out.get("status") != "ok":
            raise HTTPException(status_code=422,
                                detail=out.get("error") or "mining failed")
        return out

    # ---- admin: watchdog reports (run coroner) ----
    @app.get("/api/admin/reports")
    async def admin_reports():
        return {"reports": reports.list()}

    @app.delete("/api/admin/reports/{report_id}")
    async def admin_report_delete(report_id: str):
        if not reports.delete(report_id):
            raise HTTPException(status_code=404, detail="no such report")
        return {"ok": True}

    @app.post("/api/admin/flags/{flag_id}/resolve")
    async def admin_flag_resolve(flag_id: str, req: FlagResolveRequest):
        if not flags.set_resolved(flag_id, req.resolved):
            raise HTTPException(status_code=404, detail="no such flag")
        return {"ok": True}

    @app.delete("/api/admin/flags/{flag_id}")
    async def admin_flag_delete(flag_id: str):
        if not flags.delete(flag_id):
            raise HTTPException(status_code=404, detail="no such flag")
        return {"ok": True}

    @app.get("/api/admin/usage")
    async def admin_usage():
        """Per-user usage overview aggregated from the trace runs table."""
        db = runtime.config["trace"]["db_path"]
        if not Path(db).exists():
            return {"users": [], "totals": {"users": 0, "runs": 0, "tokens": 0, "cost": 0.0}}
        conn = sqlite3.connect(db, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT COALESCE(NULLIF(owner,''),'(unknown)') AS user, "
                "COUNT(*) AS runs, "
                "COALESCE(SUM(total_tokens),0) AS tokens, "
                "COALESCE(SUM(cost_usd),0.0) AS cost, "
                "SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) AS ok, "
                "SUM(CASE WHEN status NOT IN ('ok') AND status IS NOT NULL THEN 1 ELSE 0 END) AS errors, "
                "MAX(started_at) AS last_active "
                "FROM runs GROUP BY user ORDER BY runs DESC").fetchall()
            users_ = [dict(r) for r in rows]
            for u in users_:
                u["cost"] = round(u["cost"] or 0, 4)
            totals = {
                "users": len(users_),
                "runs": sum(u["runs"] for u in users_),
                "tokens": sum(u["tokens"] for u in users_),
                "cost": round(sum(u["cost"] for u in users_), 4),
            }
            return {"users": users_, "totals": totals}
        finally:
            conn.close()

    @app.get("/api/admin/usage/tools")
    async def admin_usage_tools():
        """Per-tool and per-skill usage (count + last-used) from the trace
        events table — read-only, on-demand; nothing is collected extra."""
        db = runtime.config["trace"]["db_path"]
        counts: dict[str, int] = {}
        lasts: dict[str, float] = {}
        skill_counts: dict[str, int] = {}
        skill_lasts: dict[str, float] = {}
        def _scan():
            if not Path(db).exists():
                return counts, lasts, skill_counts, skill_lasts
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
            try:
                for t, n, mx in conn.execute(
                        "SELECT json_extract(payload_json,'$.tool'), COUNT(*),"
                        " MAX(ts) FROM events WHERE kind='tool_result'"
                        " GROUP BY 1").fetchall():
                    if t:
                        counts[t], lasts[t] = n, mx
                for nm, n, mx in conn.execute(
                        "SELECT json_extract(payload_json,'$.args.name'),"
                        " COUNT(*), MAX(ts) FROM events"
                        " WHERE kind='tool_result'"
                        " AND json_extract(payload_json,'$.tool')='skill.load'"
                        " GROUP BY 1").fetchall():
                    if nm:
                        skill_counts[nm], skill_lasts[nm] = n, mx
            finally:
                conn.close()
            return counts, lasts, skill_counts, skill_lasts
        counts, lasts, skill_counts, skill_lasts = await asyncio.to_thread(_scan)
        tools = [{"name": t.name, "registered": True,
                  "uses": counts.get(t.name, 0),
                  "last_used": lasts.get(t.name)}
                 for t in runtime.registry.all()]
        # Trace-only names (used but no longer registered — removed/renamed
        # tools): surface them instead of dropping the history.
        registered = {t["name"] for t in tools}
        tools += [{"name": n, "registered": False, "uses": counts[n],
                   "last_used": lasts.get(n)}
                  for n in counts if n not in registered]
        tools.sort(key=lambda x: (-x["uses"], x["name"]))
        from runtime import paths as _paths
        from runtime.skills import discover_skills_layered_cached
        sk_dir = (runtime.config.get("skills") or {}).get(
            "dir", str(_paths.SKILLS_DIR))
        skills = discover_skills_layered_cached(sk_dir,
                                                _paths.CUSTOM_SKILLS_DIR)
        skills_out = [{"name": s["name"], "origin": s.get("origin"),
                       "uses": skill_counts.get(s["name"], 0),
                       "last_used": skill_lasts.get(s["name"])}
                      for s in skills.values()]
        skills_out.sort(key=lambda x: (-x["uses"], x["name"]))
        return {"tools": tools, "skills": skills_out}

    @app.get("/api/admin/users")
    async def admin_users():
        return {"users": users.list()}

    @app.post("/api/admin/users")
    async def admin_create_user(req: NewUserRequest):
        if not _USERNAME_RE.match(req.username or ""):
            raise HTTPException(status_code=400, detail="invalid username")
        if users.get(req.username):
            raise HTTPException(status_code=409, detail="user exists")
        if len(req.password or "") < MIN_PASSWORD_LEN:
            raise HTTPException(status_code=400,
                                detail="password must be at least 8 characters")
        return await asyncio.to_thread(users.create, req.username, req.password,
                                       is_admin=req.is_admin)

    @app.post("/api/admin/users/{username}/password")
    async def admin_set_password(username: str, req: PasswordRequest):
        if len(req.password or "") < MIN_PASSWORD_LEN:
            raise HTTPException(status_code=400,
                                detail="password must be at least 8 characters")
        if not await asyncio.to_thread(users.set_password, username, req.password):
            raise HTTPException(status_code=404, detail="no such user")
        return {"ok": True}

    @app.post("/api/admin/users/{username}/admin")
    async def admin_set_admin(username: str, req: AdminFlagRequest):
        cur = users.get(username)
        if not req.is_admin and cur and cur["is_admin"] and users.admin_count() <= 1:
            raise HTTPException(status_code=400, detail="cannot demote the last admin")
        if not users.set_admin(username, req.is_admin):
            raise HTTPException(status_code=404, detail="no such user")
        return {"ok": True}

    @app.post("/api/admin/users/{username}/2fa/reset")
    async def admin_reset_2fa(username: str):
        if not users.get(username):
            raise HTTPException(status_code=404, detail="no such user")
        users.disable_totp(username)  # clears secret + backup codes
        return {"ok": True}

    def _delete_owner_state(username: str) -> dict:
        """Drop a deleted account's live state outside users.db: schedule
        entries, owner-scoped knowledge rows (memory/kg share one DB, rag is
        its own, pageindex is a per-owner dir) and trace runs. Best-effort per
        store — the user row is already gone, so one failing store must not
        keep the rest (audit 2026-10-12 Medium #1)."""
        from runtime import trace as _trace
        from runtime.scheduler import ScheduleStore
        from runtime.trigger_store import TriggerStore
        from runtime.work_store import WorkStore
        from tools.kg import graph as _kg
        from tools.memory import store as _mem
        from tools.rag import store as _rag
        from web.store import ScheduleRunStore

        def _try(label, fn):
            try:
                return fn()
            except Exception as e:
                print(f"[admin] user-delete cleanup ({label}, {username}): {e}")
                return None

        tools_cfg = runtime.config.get("tools") or {}
        sched_cfg = tools_cfg.get("schedule", {}) or {}
        from runtime.paths import DATA, MEMORY_DB
        sched_path = sched_cfg.get("store", str(DATA / "schedules.json"))
        memory_db = (tools_cfg.get("memory", {}) or {}).get(
            "db_path", str(MEMORY_DB))
        kg_db = ((tools_cfg.get("kg", {}) or {}).get("db_path") or memory_db)
        out = {
            "schedules": _try("schedules", lambda: ScheduleStore(
                str(sched_path)).remove_owner(username)),
            "schedule_runs": _try("schedule_runs", lambda: ScheduleRunStore(
                chats.db_path).remove_owner(username)),
            "work_items": _try("work_items", lambda: WorkStore(
                chats.db_path).remove_owner(username)),
            "trigger_events": _try("trigger_events", lambda: TriggerStore(
                chats.db_path).remove_owner(username)),
            "memory": _try("memory", lambda: _mem.delete_owner(
                str(memory_db), username)),
            "kg": _try("kg", lambda: _kg.delete_owner(str(kg_db), username)),
            "rag": _try("rag", lambda: _rag.delete_owner(_rag_db(), username)),
            "trace_runs": _try("trace", lambda: _trace.delete_owner(
                runtime.config["trace"]["db_path"], username)),
        }
        try:
            pi = _pageindex_client().delete_owner_storage(runtime.config,
                                                          username)
        except Exception as e:
            print(f"[admin] user-delete cleanup (pageindex, {username}): {e}")
            pi = None
        if pi:
            out["pageindex_dir"] = pi
        return out

    def _pageindex_client():
        """Import the pageindex plugin's client.py by file path, once per
        process — plugins load via spec_from_file_location, not as packages
        (same pattern as plugins/pageindex/tools/tree.py)."""
        import importlib.util
        import sys
        name = "pageindex_plugin_client"
        mod = sys.modules.get(name)
        if mod is None:
            spec = importlib.util.spec_from_file_location(
                name, Path(__file__).resolve().parents[1]
                / "plugins" / "pageindex" / "client.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
        return mod

    @app.delete("/api/admin/users/{username}")
    async def admin_delete_user(username: str, request: Request):
        if username == _user(request)["username"]:
            raise HTTPException(status_code=400, detail="cannot delete yourself")
        u = users.get(username)
        if u and u["is_admin"] and users.admin_count() <= 1:
            raise HTTPException(status_code=400, detail="cannot delete the last admin")
        if not users.delete(username):
            raise HTTPException(status_code=404, detail="no such user")
        # Revoke the deleted user's credentials and drop their saved chats — a
        # recreated account with the same name must not inherit either.
        users.revoke_all_api_tokens(username)
        chats.delete_owner(username)
        flags.delete_owner(username)
        reports.delete_owner(username)
        from web.store import FeedbackStore
        FeedbackStore(chats.db_path).delete_owner(username)
        # Audit 2026-10-12: the rest of the owner's live state goes too —
        # scheduled runs, owner-scoped knowledge rows (memory/kg/rag/
        # pageindex) and trace runs — or a recreated same-name account would
        # inherit them all. Best-effort per store: the account is already
        # gone, so a failing store must not 500 the delete.
        removed = _delete_owner_state(username)
        # On-disk dirs stay for the admin to clean up manually (no rmtree).
        from runtime import paths as _paths
        _uc = _paths.USER_CUSTOM_DIR / username
        if _uc.is_dir():
            import shutil
            shutil.rmtree(_uc, ignore_errors=True)
            removed["user_custom"] = 1
        leftover = [str(d) for d in (uploads_dir / username, projects_dir / username,
                                     chat_scratch_dir / username) if d.exists()]
        return {"ok": True, "deleted": username, "leftover_paths": leftover,
                "state_removed": removed}

    # ---- admin: RAG management ----
    def _rag_db() -> str:
        return ((runtime.config.get("tools", {}) or {}).get("rag", {}) or {}).get(
            "db_path", str(RAG_DB))

    def _rag_conn() -> sqlite3.Connection | None:
        path = _rag_db()
        if not Path(path).exists():
            return None
        conn = sqlite3.connect(path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @app.get("/api/admin/rag")
    async def admin_rag():
        path = _rag_db()
        conn = _rag_conn()
        if conn is None:
            return {"collections": [], "total_chunks": 0, "db_bytes": 0,
                    "db_path": path}
        try:
            try:
                rows = conn.execute(
                    "SELECT collection, COUNT(*) AS chunks, "
                    "COUNT(DISTINCT source) AS sources, "
                    "SUM(LENGTH(text)) AS text_bytes, "
                    "SUM(LENGTH(embedding)) AS embedding_bytes "
                    "FROM rag_doc GROUP BY collection ORDER BY collection").fetchall()
                total = conn.execute("SELECT COUNT(*) AS c FROM rag_doc").fetchone()["c"]
            except sqlite3.OperationalError:
                rows, total = [], 0   # table not created yet
            return {"collections": [dict(r) for r in rows], "total_chunks": total,
                    "db_bytes": Path(path).stat().st_size, "db_path": path}
        finally:
            conn.close()

    @app.get("/api/admin/rag/{collection}")
    async def admin_rag_collection(collection: str):
        conn = _rag_conn()
        if conn is None:
            return {"collection": collection, "sources": []}
        try:
            try:
                rows = conn.execute(
                    "SELECT source, COUNT(*) AS chunks FROM rag_doc "
                    "WHERE collection=? GROUP BY source ORDER BY source",
                    (collection,)).fetchall()
            except sqlite3.OperationalError:
                rows = []
            return {"collection": collection, "sources": [dict(r) for r in rows]}
        finally:
            conn.close()

    @app.delete("/api/admin/rag/{collection}")
    async def admin_rag_delete(collection: str, source: str | None = None):
        conn = _rag_conn()
        if conn is None:
            return {"deleted": 0, "collection": collection}
        try:
            if source is not None:
                cur = conn.execute(
                    "DELETE FROM rag_doc WHERE collection=? AND source=?",
                    (collection, source))
            else:
                cur = conn.execute("DELETE FROM rag_doc WHERE collection=?",
                                   (collection,))
            conn.commit()
            return {"deleted": cur.rowcount, "collection": collection,
                    "source": source}
        except sqlite3.OperationalError:
            return {"deleted": 0, "collection": collection}
        finally:
            conn.close()

    @app.post("/api/admin/rag/empty")
    async def admin_rag_empty():
        def _empty():
            conn = _rag_conn()
            if conn is None:
                return {"deleted": 0, "vacuumed": False}
            try:
                try:
                    cur = conn.execute("DELETE FROM rag_doc")
                    conn.commit()
                    deleted = cur.rowcount
                except sqlite3.OperationalError:
                    return {"deleted": 0, "vacuumed": False}
                # VACUUM separately: its lock failure must not misreport the
                # already-committed delete as 'deleted: 0' (readiness audit DB-4).
                try:
                    conn.execute("VACUUM")
                    return {"deleted": deleted, "vacuumed": True}
                except sqlite3.OperationalError:
                    return {"deleted": deleted, "vacuumed": False}
            finally:
                conn.close()
        return await asyncio.to_thread(_empty)

    # ---- admin: backup / restore of the data dir ----
    # Everything that matters lives in data_dir: the SQLite stores (backed up
    # via the online backup API for a consistent snapshot, so no live -wal/-shm
    # is copied) plus the small non-db state worth keeping. The whitelist and
    # snapshot machinery live in runtime/backup.py, shared with the scheduled
    # CLI path (systemd/jaynet-backup.timer).

    @app.get("/api/admin/backup")
    async def admin_backup():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        tmp = Path(tempfile.mkdtemp(prefix="jaynet-backup-"))
        try:
            # The whole snapshot+compress runs in a thread: DB snapshots and
            # gzip over a growing data dir take tens of seconds, and on the
            # only event loop that froze the console, every live run stream
            # and /api/health (readiness audit BE-5).
            from runtime.backup import build_archive
            out = await asyncio.to_thread(build_archive, data_dir, tmp, stamp)
            return FileResponse(
                out, filename=out.name, media_type="application/gzip",
                background=BackgroundTask(shutil.rmtree, tmp, True))
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    @app.post("/api/admin/restore")
    async def admin_restore(file: UploadFile = File(...)):
        tmp = Path(tempfile.mkdtemp(prefix="jaynet-restore-"))
        archive = tmp / "upload.tar.gz"
        try:
            await _stream_restore_upload(
                file, archive, s.max_restore_mb * 1024 * 1024, s.max_restore_mb)
            await asyncio.to_thread(_restore_backup_archive, archive, tmp, data_dir)
            # Existing SQLite handles still point at the old files.
            return {"ok": True, "restart_required": True}
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)
