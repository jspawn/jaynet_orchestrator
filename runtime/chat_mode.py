"""Chat mode (orch vs. chat) — local-chat resolution and GPU swap lifecycle.

Orch mode runs the configured brain (local-orchestrator) with full agentic
delegation, guards, and routing. Chat mode loads the highest-priority
non-archived `local-chat` preset from the catalog and runs with a
conversational prompt while keeping all tools discoverable via tools.load.
"""

from __future__ import annotations

import asyncio
from typing import Any

from runtime import serving as S
from runtime.budget import Budget
from runtime.tool_base import ToolContext
from tools.model import catalog as model_catalog

CHAT_ALIAS = "local-chat"

# Pure agent-orchestration plumbing tools omitted from the INITIAL Chat Mode
# schema so conversational models don't hallucinate badges, working notes, or
# delegation ceremonies on casual turns. Nothing is disabled — every tool
# remains discoverable and loadable on demand via `tools.load`.
CHAT_INITIAL_OMIT = frozenset({
    "run.badge",
    "note.set",
    "todos",
    "architect",
    "deliver.files",
    "specialist.delegate",
    "code.delegate",
    "agent.spawn",
    "agent.fanout",
    "council.vote",
    "council.debate",
})


def is_chat_mode(run_overrides: dict | None) -> bool:
    """True when a run is executing in conversational Chat Mode."""
    return bool((run_overrides or {}).get("chat_mode"))


def filter_chat_tools(allowed: list[str] | None, *, chat_mode: bool,
                      explicit: bool = False,
                      registry=None,
                      disabled: set[str] | frozenset[str] | None = None
                      ) -> list[str] | None:
    """Keep Chat Mode's initial tool schema focused on conversational +
    discovery tools (`tools.load`, `skill.load`, `web.*`, `memory.*`, etc.)
    while leaving every tool discoverable via `tools.load`."""
    if not chat_mode or explicit:
        return allowed
    if allowed is None:
        if registry is None:
            return None
        dis = disabled or frozenset()
        return [t.name for t in registry.all()
                if t.name not in dis and t.name not in CHAT_INITIAL_OMIT]
    return [name for name in allowed if name not in CHAT_INITIAL_OMIT]


def chat_candidates(config: dict) -> list[dict]:
    """Non-archived, allowed `local-chat` presets in catalog priority order."""
    return model_catalog.chat_presets(config)


def resolve_chat_target(config: dict) -> dict:
    """Highest-priority `local-chat` preset entry, or {} when none configured."""
    return model_catalog.preferred_chat(config)


async def live_chat_preset(config: dict) -> dict | None:
    """Highest-priority `local-chat` preset currently answering on its endpoint."""
    presets = ((config or {}).get("models") or {}).get("presets") or {}
    from runtime.preset_store import remote_key
    for cand in chat_candidates(config):
        name = cand["preset"]
        p = presets.get(name) or {}
        if not p.get("port") and not (p.get("remote_host") or "").strip():
            continue
        base = model_catalog._probe_base(p)
        try:
            mids = await S.query_model_ids(base, api_key=remote_key(p))
        except Exception:
            mids = None
        if mids and model_catalog._match_served(mids, p):
            return cand
    return None


def _tool_ctx(runtime, *, is_admin: bool, owner: str | None = None,
              work_root: str | None = None,
              allow_brain_evict: bool = False) -> ToolContext:
    bcfg = (runtime.config.get("budgets") or {})
    ctx = ToolContext(
        request_id="chat-mode-switch",
        config=runtime.config,
        budget=Budget(
            max_iterations=1,
            max_wall_clock_s=float(bcfg.get("max_wall_clock_s") or 0),
            max_cost_usd=float(bcfg.get("max_cost_usd") or 1.0),
            max_total_tokens=int(bcfg.get("max_total_tokens") or 100000),
        ),
        owner=owner,
        work_root=work_root,
        is_admin=is_admin,
        vision_enabled=getattr(runtime, "vision_enabled", False),
    )
    if allow_brain_evict:
        setattr(ctx, "_allow_brain_evict", True)
    return ctx


class ChatModeManager:
    """Serialize orch <-> chat model transitions and track evicted slots."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.mode: str = "orch"
        self.active_preset: str = ""
        self.evicted: list[dict[str, Any]] = []
        self.switching: bool = False
        self.last_error: str | None = None

    async def status(self, config: dict, *, is_admin: bool) -> dict[str, Any]:
        cands = chat_candidates(config)
        top = cands[0] if cands else {}
        live = await live_chat_preset(config) if cands else None
        if self.mode == "chat" and not self.switching:
            if live:
                self.active_preset = live["preset"]
            else:
                self.mode = "orch"
                self.active_preset = ""
        return {
            "mode": self.mode,
            "chat_preset": str(top.get("preset") or ""),
            "active_preset": self.active_preset if self.mode == "chat" else "",
            "live_preset": str((live or {}).get("preset") or ""),
            "chat_available": bool(cands),
            "chat_live": bool(live),
            "switching": self.switching,
            "can_switch": bool(is_admin or live),
            "error": self.last_error,
        }

    async def switch(self, runtime, target_mode: str, *, is_admin: bool,
                     owner: str | None = None,
                     work_root: str | None = None) -> dict[str, Any]:
        target = (target_mode or "").strip().lower()
        if target not in ("orch", "chat"):
            return {"ok": False, "status_code": 400,
                    "error": f"invalid mode '{target_mode}' (expected 'orch' or 'chat')"}
        async with self._lock:
            self.switching = True
            self.last_error = None
            try:
                if target == "chat":
                    return await self._enter_chat(
                        runtime, is_admin=is_admin, owner=owner,
                        work_root=work_root)
                return await self._enter_orch(
                    runtime, is_admin=is_admin, owner=owner,
                    work_root=work_root)
            finally:
                self.switching = False

    async def _enter_chat(self, runtime, *, is_admin: bool,
                          owner: str | None,
                          work_root: str | None) -> dict[str, Any]:
        cands = chat_candidates(runtime.config)
        if not cands:
            msg = ("No local-chat preset configured — assign alias "
                   "'local-chat' to a preset in Admin → Models → Presets.")
            self.last_error = msg
            return {"ok": False, "status_code": 400, "error": msg}

        live = await live_chat_preset(runtime.config)
        top = cands[0]
        if live and (live["preset"] == top["preset"] or not is_admin):
            self.mode = "chat"
            self.active_preset = live["preset"]
            return {"ok": True, "mode": "chat", "preset": live["preset"],
                    "alias": live["target"], "status": "already serving"}

        if not is_admin:
            msg = ("Loading the local-chat model swaps GPU memory for all "
                   "users and requires admin privileges.")
            self.last_error = msg
            return {"ok": False, "status_code": 403, "error": msg}

        ctx = _tool_ctx(runtime, is_admin=True, owner=owner,
                        work_root=work_root, allow_brain_evict=True)
        errors: list[str] = []
        for cand in cands:
            name = cand["preset"]
            res = await model_catalog.ModelUse().execute(
                {"preset": name, "swap": True, "include_brain": True}, ctx)
            payload = res.result or {}
            if res.status == "ok" and not payload.get("hint"):
                evicted = list(payload.get("evicted") or [])
                if evicted:
                    self.evicted = evicted
                self.mode = "chat"
                self.active_preset = name
                return {
                    "ok": True, "mode": "chat", "preset": name,
                    "alias": cand["target"],
                    "status": str(payload.get("status") or "loaded"),
                    "evicted": [r.get("preset") or r.get("slot") or r.get("name")
                                for r in self.evicted],
                }
            detail = res.error or payload.get("hint") or payload.get("status") or "failed"
            errors.append(f"{name}: {detail}")
        msg = "; ".join(errors) or "failed to load local-chat preset"
        self.last_error = msg
        return {"ok": False, "status_code": 502, "error": msg}

    async def _enter_orch(self, runtime, *, is_admin: bool,
                          owner: str | None,
                          work_root: str | None) -> dict[str, Any]:
        notes: list[str] = []
        if self.evicted:
            if not is_admin:
                msg = ("Restoring the evicted brain model requires admin "
                       "privileges.")
                self.last_error = msg
                return {"ok": False, "status_code": 403, "error": msg}
            ctx = _tool_ctx(runtime, is_admin=True, owner=owner,
                            work_root=work_root, allow_brain_evict=True)
            notes = await model_catalog.restore_evicted(ctx, self.evicted)
            failed = [n for n in notes if n.startswith("FAILED")]
            if failed:
                msg = "; ".join(failed)
                self.last_error = msg
                return {"ok": False, "status_code": 502, "error": msg}
            self.evicted = []
        elif is_admin:
            # If the brain slot is down (e.g. after a previous swap) bring it
            # back cleanly so orch mode is ready immediately.
            await self._ensure_brain_slot(runtime, owner=owner,
                                          work_root=work_root, notes=notes)
        self.mode = "orch"
        self.active_preset = ""
        return {"ok": True, "mode": "orch",
                "status": "; ".join(notes) if notes else "orch ready"}

    async def _ensure_brain_slot(self, runtime, *, owner: str | None,
                                 work_root: str | None,
                                 notes: list[str]) -> None:
        from runtime import process_manager as pm_mod
        from runtime.preset_store import resolve_slot
        pm = pm_mod.CURRENT
        if pm is None:
            return
        slotp = resolve_slot(runtime.config, "brain")
        if not slotp or not slotp.get("port"):
            return
        base = model_catalog._probe_base(slotp)
        mids = await S.query_model_ids(base)
        if mids and model_catalog._match_served(mids, slotp):
            return
        ctx = _tool_ctx(runtime, is_admin=True, owner=owner,
                        work_root=work_root, allow_brain_evict=True)
        assigned = str(((runtime.config.get("models") or {})
                        .get("slots") or {}).get("brain") or "brain")
        notes.extend(await model_catalog.restore_evicted(
            ctx, [{"kind": "slot", "slot": "brain", "preset": assigned}]))
