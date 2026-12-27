"""Managed processes (brain, embed, rerank), the scheduled-prompts ticker and
the startup/shutdown hooks (split out of web/server.py)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx
from fastapi import HTTPException, Request

from runtime.proc import spawn_background


def _usage_target(runtime, name: str, status: dict,
                  occupant: dict | None) -> tuple[int, str, dict]:
    """(pid, actual preset name, preset config) for a live local slot."""
    from runtime.preset_store import resolve_slot, slot_preset_name

    if status.get("alive"):
        pid = status.get("pid")
        preset_name = slot_preset_name(runtime.config, name) or name
        preset = resolve_slot(runtime.config, name)
    elif occupant:
        pid = occupant.get("pid")
        from runtime.preset_store import catalog_preset
        preset_name = catalog_preset(runtime.config, occupant.get("model") or "custom")
        preset = (((runtime.config.get("models") or {}).get("presets") or {})
                  .get(preset_name) or {})
    else:
        raise HTTPException(409, f"{name}: no running local preset")
    if not pid:
        raise HTTPException(409, f"{name}: server pid is unavailable")
    return int(pid), preset_name, preset


async def _read_usage(pid: int, preset: dict, config: dict) -> dict:
    from runtime import model_usage
    try:
        return await asyncio.to_thread(
            model_usage.collect_usage, pid, preset, config)
    except Exception as exc:
        # A diagnostic panel should still show its identity when one probe
        # fails; the warning says why the numeric fields are empty.
        return {"pid": pid, "ram": {"used_gib": None}, "vram": [],
                "vram_source": None,
                "disk": {"artifacts": [], "mounts": [], "total_gib": 0},
                "warnings": [f"usage probe failed: {type(exc).__name__}: {exc}"]}


async def _add_server_metrics(st: dict, port: int) -> None:
    """Fill the process-card tok/s + token counters from the server's own
    /metrics (uptime window). llama.cpp speaks llamacpp:* counters with
    cumulative seconds; vllm/radiance/saber speak labelled histograms
    (mappings in web.server). A busy/down server keeps the log-parsed stats."""
    from web import server as _srv  # late: the parsers live there
    try:
        async with httpx.AsyncClient(timeout=1.5) as c:
            r = await c.get(f"http://127.0.0.1:{port}/metrics")
    except Exception:
        return
    m = _srv._parse_llama_metrics(r.text)
    if not m:
        v = _srv._parse_prom_metrics(r.text, ("vllm:", "radiance:", "saber:"))
        st.update(_srv._vllm_stats_from_metrics(v))
        st.update(_srv._saber_stats_from_metrics(v))
        return
    gen_tok = m.get("tokens_predicted_total", 0.0)
    gen_s = m.get("tokens_predicted_seconds_total", 0.0)
    pp_tok = m.get("prompt_tokens_total", 0.0)
    pp_s = m.get("prompt_seconds_total", 0.0)
    if gen_s > 0:
        st["gen_tps_avg"] = round(gen_tok / gen_s, 1)
    if pp_s > 0:
        st["prompt_tps_avg"] = round(pp_tok / pp_s, 1)
    st["tokens_generated"] = int(gen_tok)
    st["tokens_prompt"] = int(pp_tok)
    if "requests_processing" in m:
        st["requests_processing"] = int(m["requests_processing"])
    if "requests_deferred" in m:
        st["requests_deferred"] = int(m["requests_deferred"])


def _uptime_from_iso(iso: str | None) -> int | None:
    """Whole seconds since a serve registry ISO timestamp, or None."""
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return max(0, int((datetime.now(UTC) - dt).total_seconds()))
    except ValueError:
        return None


_SWARM_ALIAS = "local-swarm"


def _swarm_presets_info(config: dict) -> list[dict]:
    """Configured non-archived swarm presets in catalog priority order."""
    from runtime.preset_store import gpu_list, swarm_replica_ports
    presets = ((config.get("models") or {}).get("presets") or {})
    out: list[dict] = []
    for pname, p in presets.items():
        if not isinstance(p, dict) or p.get("archived"):
            continue
        strengths = [str(x).lower() for x in (p.get("strengths") or [])]
        if p.get("alias") != _SWARM_ALIAS and "swarm" not in strengths:
            continue
        raw_prof = p.get("profile")
        prof: dict = raw_prof if isinstance(raw_prof, dict) else {}
        slots = int(prof.get("concurrency") or 1)
        ports = swarm_replica_ports(presets, pname)
        max_rep = len(ports) if ports else int(prof.get("max_replicas") or 1)
        out.append({
            "name": pname,
            "role": str(p.get("role") or ""),
            "alias": str(p.get("alias") or ""),
            "base_port": int(p.get("port") or 0),
            "ports": ports,
            "gpus": gpu_list(p),
            "vram_gib": p.get("vram_gib"),
            "slots": max(1, slots),
            "max_replicas": max(1, max_rep),
            "remote_host": str(p.get("remote_host") or ""),
        })
    return out


def _match_swarm_entry(entry: dict, swarm_presets: list[dict]) -> tuple[dict, int] | None:
    """Match a live serve-registry entry to its `(swarm_preset_info, replica_idx)`."""
    from tools.serve.lifecycle import S_slug
    sname = str(entry.get("name") or "")
    port = int(entry.get("port") or 0)
    for sp in swarm_presets:
        slug = S_slug(sp["name"])
        if sname == slug:
            return sp, 0
        prefix = f"{slug}-r"
        if sname.startswith(prefix) and sname[len(prefix):].isdigit():
            return sp, int(sname[len(prefix):])
        if port and port in sp["ports"]:
            return sp, sp["ports"].index(port)
    return None


def _swarm_live_entries(config: dict, state_dir: str) -> tuple[list[dict], list[tuple[dict, dict, int]]]:
    """Return `(swarm_presets, [(entry, preset_info, replica_idx), ...])` for live replicas."""
    from runtime import serving as S
    presets = _swarm_presets_info(config)
    if not presets:
        return [], []
    matched: list[tuple[dict, dict, int]] = []
    try:
        entries = S.list_servers(state_dir)
    except Exception:
        entries = []
    for e in entries:
        if not S.pid_alive(e.get("pid")):
            continue
        hit = _match_swarm_entry(e, presets)
        if hit is not None:
            matched.append((e, hit[0], hit[1]))
    matched.sort(key=lambda item: (item[1]["name"], item[2], int(item[0].get("port") or 0)))
    return presets, matched


def _swarm_tool_ctx(runtime, request_id: str):
    """Build an admin ToolContext for on-demand swarm replica placement/launch."""
    from runtime.budget import Budget
    from runtime.tool_base import ToolContext
    bcfg = runtime.config.get("budgets") or {}
    return ToolContext(
        request_id=request_id,
        config=runtime.config,
        budget=Budget(
            max_iterations=1,
            max_wall_clock_s=float(bcfg.get("max_wall_clock_s") or 0),
            max_cost_usd=float(bcfg.get("max_cost_usd") or 1.0),
            max_total_tokens=int(bcfg.get("max_total_tokens") or 100000),
        ),
        owner="admin",
        is_admin=True,
        vision_enabled=getattr(runtime, "vision_enabled", False),
    )


def register(app, s):
    runtime = s.runtime
    users = s.users
    _goal_kick = s.goal_kick   # set by web/routes_run.py (registered earlier)

    async def _apply_boot_posture() -> None:
        from runtime.boot_posture import apply_boot_posture
        spawn_background(apply_boot_posture(runtime), name="boot-posture")

    async def _resume_active_goals() -> None:
        # A restart kills supervisor tasks; records still marked active resume.
        try:
            for row in users.list():
                un = row.get("username")
                if un and users.get_goal(un).get("status") == "active":
                    _goal_kick(un)
        except Exception:
            pass

    s.startup_hooks += [_apply_boot_posture, _resume_active_goals]

    # ---- managed processes (brain, embed, rerank) ----
    from runtime import process_manager
    from runtime.process_manager import ProcessManager
    proc_mgr = ProcessManager()
    process_manager.CURRENT = proc_mgr
    _proc_cfg = runtime.config.get("processes") or {}
    for pname, pcfg in _proc_cfg.items():
        if not pcfg.get("command"):
            continue
        proc_mgr.add(
            pname, pcfg["command"],
            env=pcfg.get("env") or {},
            cwd=pcfg.get("cwd"),
            restart=pcfg.get("restart", True),
            restart_delay=pcfg.get("restart_delay", 10),
            start_delay=pcfg.get("start_delay", 0),
            kill_signal=pcfg.get("kill_signal", 15),
            max_log_lines=pcfg.get("max_log_lines", 2000),
        )

    async def _start_managed_processes() -> None:
        for name in proc_mgr.names():
            if _slot_disabled(name):
                print(f"[process-manager] {name}: slot empty — not starting "
                      f"(assign a preset in admin → Models → Presets to enable)")
                continue
            if (remote := _slot_remote(name)):
                print(f"[process-manager] {name}: remote slot ({remote}) — "
                      f"probe only, nothing to launch locally")
                continue
            await proc_mgr.start_one(name)
        if proc_mgr.names():
            print(f"[process-manager] {len(proc_mgr.names())} managed processes: "
                  f"{', '.join(proc_mgr.names())}")

    async def _stop_managed_processes() -> None:
        if proc_mgr.names():
            print("[process-manager] stopping all managed processes")
            await proc_mgr.stop_all()

    s.startup_hooks.append(_start_managed_processes)
    s.shutdown_hooks.append(_stop_managed_processes)

    # ---- scheduled prompts (schedule.* tools) ----
    from web.scheduler_runtime import register as register_scheduler
    register_scheduler(s)

    # ---- admin: process management ----
    def _slot_disabled(name: str) -> bool:
        """A managed process whose boot SLOT is explicitly empty stays down.
        Only slot-named processes are affected; custom process entries and
        slots with no row at all (fallback to the like-named preset) run."""
        from runtime.preset_store import SLOTS
        if name not in SLOTS:
            return False
        slots = (runtime.config.get("models") or {}).get("slots") or {}
        return name in slots and not slots[name]

    def _slot_remote(name: str) -> str:
        """The remote host if the slot's preset is served by another LAN box
        ("" otherwise). Remote slots never launch locally — probe-only."""
        from runtime.preset_store import SLOTS, resolve_slot
        if name not in SLOTS:
            return ""
        try:
            return (resolve_slot(runtime.config, name).get("remote_host")
                    or "").strip()
        except Exception:
            return ""

    def _metrics_port(name: str) -> int | None:
        """The llama-server port for a managed process, resolved through the
        slot mapping (process names mirror slot names: brain/specialist/...)."""
        from runtime.preset_store import resolve_slot
        try:
            port = resolve_slot(runtime.config, name).get("port")
            return int(port) if port else None
        except (TypeError, ValueError):
            return None

    def _serve_state_dir() -> str:
        """The serve.* registry dir (already config-load-resolved to absolute)."""
        from runtime.paths import SERVE_DIR
        cfg = (runtime.config.get("tools") or {}).get("serve") or {}
        return cfg.get("state_dir") or str(SERVE_DIR)

    def _slot_occupant(name: str) -> dict | None:
        """A serve-managed server (model.use strength swap) holding this slot's
        port while the boot process is down — the swap the Models → Servers tab
        otherwise can't see. None when the port is free or the occupant is
        unmanaged (systemd/foreign — never touched here)."""
        from runtime import serving as S
        port = _metrics_port(name)
        if not port:
            return None
        try:
            for e in S.list_servers(_serve_state_dir()):
                if int(e.get("port") or 0) == port and S.pid_alive(e.get("pid")):
                    return e
        except Exception:
            pass
        return None

    async def _stop_occupant(name: str) -> str:
        """Stop a serve-managed occupant of the slot's port (swap teardown so
        the boot preset can retake the slot). Returns the server name or ''.
        A live occupant that refuses the stop (pid identity mismatch) is a
        409 — silently starting the boot preset onto a held port would
        crash-loop it."""
        from runtime import serving as S
        e = _slot_occupant(name)
        if not e:
            return ""
        stopped = await asyncio.to_thread(S.stop_server, e)
        if not stopped:
            raise HTTPException(
                409, f"the swapped-in server '{e.get('name')}' (pid "
                     f"{e.get('pid')}) refused to stop — stop it manually "
                     f"(kill {e.get('pid')}) and retry")
        S.delete_server(_serve_state_dir(), e.get("name"))
        return e.get("name") or ""

    async def _wait_port_free(port: int, timeout_s: float = 10.0) -> None:
        """Bounded wait for a port to close after a swap teardown — starting
        the boot preset onto a still-bound port would crash-loop it."""
        import time
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            closed = await asyncio.to_thread(_port_closed, port)
            if closed:
                return
            await asyncio.sleep(0.5)

    def _port_closed(port: int) -> bool:
        import socket
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return False
        except OSError:
            return True

    async def _proc_stats(name: str, alive: bool) -> dict:
        """Stats for the process card: MTP acceptance parsed from the ring-buffer
        logs, plus cumulative counters from the server's own /metrics endpoint
        (uptime window — everything since the process booted)."""
        st = proc_mgr.stats(name)
        port = _metrics_port(name)
        if not port or not alive:
            return st
        await _add_server_metrics(st, port)
        return st

    @app.get("/api/admin/processes")
    async def admin_processes():
        data = proc_mgr.status()
        async def _enrich(item):
            name, st = item
            # A strength swap (model.use) stops the boot process through the
            # manager and serves the tagged preset via the serve registry —
            # surface that occupant or the slot looks dead while it serves.
            occ = None if st.get("alive") else _slot_occupant(name)
            swap = None
            if occ:
                swap = {"server": occ.get("name"),
                        "model": occ.get("served_model_id") or occ.get("model"),
                        "pid": occ.get("pid"),
                        "started_at": occ.get("started_at")}
            serving = bool(st.get("alive")) or bool(occ)
            return name, {**st, "disabled": _slot_disabled(name),
                          "remote": _slot_remote(name), "swap": swap,
                          "stats": await _proc_stats(name, serving)}
        pairs = await asyncio.gather(*(_enrich(i) for i in data.items()))
        return dict(pairs)

    @app.get("/api/admin/processes/{name}/usage")
    async def admin_process_usage(name: str):
        """On-demand live resources for the preset actually serving this slot.

        Deliberately separate from the 3-second process poll: /proc walks,
        vendor SMI calls and artifact sizes are comparatively expensive.
        """
        if name not in proc_mgr.names():
            raise HTTPException(404, f"unknown process: {name}")
        if _slot_remote(name):
            raise HTTPException(409, f"{name}: remote preset — local RAM, VRAM "
                                     "and disk usage are unavailable")
        st = proc_mgr.status().get(name) or {}
        occ = None if st.get("alive") else _slot_occupant(name)
        pid, preset_name, preset = _usage_target(runtime, name, st, occ)
        usage = await _read_usage(pid, preset, runtime.config)
        return {"slot": name, "preset": preset_name, "swapped": bool(occ), **usage}

    @app.get("/api/admin/processes/{name}/logs")
    async def admin_process_logs(name: str, lines: int = 200):
        if name not in proc_mgr.names():
            raise HTTPException(404, f"unknown process: {name}")
        # Swapped slot: the boot process's ring buffer is stale — show the
        # serve-managed occupant's log instead (that's what's running).
        if not (proc_mgr.status().get(name) or {}).get("alive"):
            occ = _slot_occupant(name)
            if occ and occ.get("log_dir"):
                from pathlib import Path

                from runtime import serving as S
                tail = await asyncio.to_thread(
                    S.tail, Path(occ["log_dir"]) / "stderr.log", lines)
                return {"name": name, "lines": tail.splitlines(),
                        "swap": occ.get("name")}
        return {"name": name, "lines": proc_mgr.logs(name, lines)}

    @app.post("/api/admin/processes/{name}/restart")
    async def admin_process_restart(name: str):
        if name not in proc_mgr.names():
            raise HTTPException(404, f"unknown process: {name}")
        if _slot_disabled(name):
            raise HTTPException(
                409, f"{name}: its boot slot is empty — assign a preset in "
                     f"admin → Models → Presets (Boot model slots) first")
        if (remote := _slot_remote(name)):
            raise HTTPException(
                409, f"{name}: remote slot — served by {remote}, probe only. "
                     f"Start llama-server on {remote}, not here.")
        swap_stopped = await _stop_occupant(name)   # 409 before touching the boot proc
        await proc_mgr.stop_one(name)
        await asyncio.sleep(1)
        port = _metrics_port(name)
        if swap_stopped and port:
            await _wait_port_free(port)
        await proc_mgr.start_one(name)
        return {"ok": True, "name": name, "swap_stopped": swap_stopped or None}

    @app.post("/api/admin/processes/{name}/stop")
    async def admin_process_stop(name: str):
        if name not in proc_mgr.names():
            raise HTTPException(404, f"unknown process: {name}")
        if (remote := _slot_remote(name)):
            raise HTTPException(
                409, f"{name}: remote slot — served by {remote}, probe only. "
                     f"Stop llama-server on {remote}, not here.")
        await proc_mgr.stop_one(name)
        swap_stopped = await _stop_occupant(name)
        return {"ok": True, "name": name, "swap_stopped": swap_stopped or None}

    @app.post("/api/admin/processes/{name}/start")
    async def admin_process_start(name: str):
        if name not in proc_mgr.names():
            raise HTTPException(404, f"unknown process: {name}")
        if _slot_disabled(name):
            raise HTTPException(
                409, f"{name}: its boot slot is empty — assign a preset in "
                     f"admin → Models → Presets (Boot model slots) first")
        if (remote := _slot_remote(name)):
            raise HTTPException(
                409, f"{name}: remote slot — served by {remote}, probe only. "
                     f"Start llama-server on {remote}, not here.")
        # A swapped-in (serve-managed) model holds the slot's port — free it
        # first or the boot preset crash-loops on the bind.
        swap_stopped = await _stop_occupant(name)
        port = _metrics_port(name)
        if swap_stopped and port:
            await _wait_port_free(port)
        await proc_mgr.start_one(name)
        return {"ok": True, "name": name, "swap_stopped": swap_stopped or None}

    _register_swarm_routes(app, runtime, _serve_state_dir)


async def _build_swarm_snapshot(config: dict, state_dir: str) -> dict:
    """Build the `/api/admin/swarm` response with live per-replica metrics."""
    from runtime.preset_store import swarm_replica_alias
    presets, matched = _swarm_live_entries(config, state_dir)

    async def _enrich_rep(item: tuple[dict, dict, int]) -> dict:
        e, sp, idx = item
        port = int(e.get("port") or 0)
        st: dict = {}
        if port:
            await _add_server_metrics(st, port)
        return {
            "name": str(e.get("name") or ""),
            "preset": sp["name"],
            "idx": idx,
            "target": swarm_replica_alias(sp["name"], idx),
            "model": str(e.get("served_model_id") or e.get("model") or sp["name"]),
            "gpu": str(e.get("gpu") or ""),
            "port": port,
            "pid": e.get("pid"),
            "alive": True,
            "slots": sp["slots"],
            "started_at": e.get("started_at"),
            "uptime_s": _uptime_from_iso(e.get("started_at")),
            "command": str(e.get("command") or ""),
            "stats": st,
        }

    replicas = list(await asyncio.gather(*(_enrich_rep(m) for m in matched)))
    by_preset: dict[str, int] = {}
    by_gpu: dict[str, int] = {}
    busy_slots = 0
    for r in replicas:
        by_preset[r["preset"]] = by_preset.get(r["preset"], 0) + 1
        gk = f"GPU {r['gpu']}" if r["gpu"] else "CPU"
        by_gpu[gk] = by_gpu.get(gk, 0) + 1
        busy_slots += int((r.get("stats") or {}).get("requests_processing") or 0)
    preset_views = [
        {**sp, "active_replicas": by_preset.get(sp["name"], 0),
         "active_slots": by_preset.get(sp["name"], 0) * sp["slots"]}
        for sp in presets
    ]
    return {
        "presets": preset_views,
        "replicas": replicas,
        "summary": {
            "active_replicas": len(replicas),
            "max_replicas": sum(sp["max_replicas"] for sp in presets),
            "active_slots": sum(r["slots"] for r in replicas),
            "max_slots": sum(sp["max_replicas"] * sp["slots"] for sp in presets),
            "busy_slots": busy_slots,
            "by_gpu": by_gpu,
        },
    }


async def _launch_one_swarm_replica(runtime, state_dir: str, want: str) -> dict:
    """Validate headroom and boot one additional co-resident swarm replica."""
    from tools.model.catalog import launch_swarm_replica, plan_swarm_placements
    presets, matched = _swarm_live_entries(runtime.config, state_dir)
    if not presets:
        raise HTTPException(409, "no active swarm preset configured")
    sp = next((p for p in presets if p["name"] == want), None) if want else presets[0]
    if sp is None:
        raise HTTPException(404, f"unknown swarm preset: {want}")
    if sp.get("remote_host"):
        raise HTTPException(409, f"{sp['name']}: remote swarm preset — probe only")
    pcfg = (((runtime.config.get("models") or {}).get("presets") or {})
            .get(sp["name"]) or {})
    live_idx = {idx for _, p, idx in matched if p["name"] == sp["name"]}
    if len(live_idx) >= sp["max_replicas"]:
        raise HTTPException(
            409, f"{sp['name']}: already at max_replicas ({sp['max_replicas']})")
    ctx = _swarm_tool_ctx(runtime, f"admin-swarm-launch-{sp['name']}")
    placements = await plan_swarm_placements(
        ctx, sp["name"], pcfg,
        needed_replicas=len(live_idx) + 1,
        live_indices=live_idx,
    )
    if not placements:
        raise HTTPException(
            409, f"{sp['name']}: not enough free VRAM/RAM for another replica "
                 "(co-resident launch never evicts running models)")
    booted = await launch_swarm_replica(ctx, placements[0], pcfg)
    if not booted:
        raise HTTPException(500, f"{sp['name']}: replica failed to start")
    return booted


def _register_swarm_routes(app, runtime, serve_state_dir) -> None:
    """Admin endpoints for dynamically launched swarm worker replicas."""

    def _find_replica(name: str) -> tuple[dict, dict, int]:
        _, matched = _swarm_live_entries(runtime.config, serve_state_dir())
        for item in matched:
            if item[0].get("name") == name:
                return item
        raise HTTPException(404, f"unknown live swarm replica: {name}")

    @app.get("/api/admin/swarm")
    async def admin_swarm():
        return await _build_swarm_snapshot(runtime.config, serve_state_dir())

    @app.post("/api/admin/swarm/stop-all")
    async def admin_swarm_stop_all():
        from runtime import serving as S
        from tools.model.catalog import invalidate_live_slots
        state_dir = serve_state_dir()
        _, matched = _swarm_live_entries(runtime.config, state_dir)
        stopped: list[str] = []
        failed: list[str] = []
        for e, _, _ in matched:
            sname = str(e.get("name") or "")
            if await asyncio.to_thread(S.stop_server, e):
                S.delete_server(state_dir, sname)
                stopped.append(sname)
            else:
                failed.append(sname)
        invalidate_live_slots()
        return {"ok": not failed, "stopped": stopped, "failed": failed}

    @app.post("/api/admin/swarm/launch")
    async def admin_swarm_launch(request: Request):
        try:
            body = await request.json()
            want = str(body.get("preset") or "").strip() if isinstance(body, dict) else ""
        except Exception:
            want = ""
        booted = await _launch_one_swarm_replica(runtime, serve_state_dir(), want)
        return {"ok": True, "replica": booted}

    @app.get("/api/admin/swarm/{name}/logs")
    async def admin_swarm_logs(name: str, lines: int = 200):
        from pathlib import Path

        from runtime import serving as S
        e, _, _ = _find_replica(name)
        log_dir = e.get("log_dir")
        if not log_dir:
            return {"name": name, "lines": []}
        tail = await asyncio.to_thread(
            S.tail, Path(log_dir) / "stderr.log", lines)
        return {"name": name, "lines": tail.splitlines()}

    @app.get("/api/admin/swarm/{name}/usage")
    async def admin_swarm_usage(name: str):
        e, sp, _ = _find_replica(name)
        pid = e.get("pid")
        if not pid:
            raise HTTPException(409, f"{name}: server pid is unavailable")
        pcfg = (((runtime.config.get("models") or {}).get("presets") or {})
                .get(sp["name"]) or {})
        rep_preset = {**pcfg, "gpu": str(e.get("gpu") or pcfg.get("gpu") or "")}
        usage = await _read_usage(int(pid), rep_preset, runtime.config)
        return {"slot": name, "preset": sp["name"], "swapped": False,
                "swarm": True, **usage}

    @app.post("/api/admin/swarm/{name}/stop")
    async def admin_swarm_stop(name: str):
        from runtime import serving as S
        from tools.model.catalog import invalidate_live_slots
        state_dir = serve_state_dir()
        e, _, _ = _find_replica(name)
        if not await asyncio.to_thread(S.stop_server, e):
            raise HTTPException(
                409, f"swarm replica '{name}' (pid {e.get('pid')}) refused to stop")
        S.delete_server(state_dir, name)
        invalidate_live_slots()
        return {"ok": True, "stopped": name}
