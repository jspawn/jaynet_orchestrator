"""Best-effort local prompt pre-warming, isolated from chat run governance."""

from __future__ import annotations

import asyncio
import logging
import os
import time

from runtime import cloud_gate
from runtime import prewarm as prewarm_mod
from runtime.proc import spawn_background
from web import projects as PJ

log = logging.getLogger(__name__)


class ChatPrewarmer:
    """Own the single cache-only task and its exact-prefix dedup state."""

    def __init__(self, runtime, tasks, users, projects_dir, schedule_gate):
        self.runtime = runtime
        self.tasks = tasks
        self.users = users
        self.projects_dir = projects_dir
        self.schedule_gate = schedule_gate
        self._state = {"task": None, "fingerprint": None, "at": 0.0,
                       "activity": -1, "model": None}

    def cancel(self) -> None:
        task = self._state.get("task")
        if task is not None and not task.done():
            task.cancel()

    def tool_request(self, username: str, is_admin: bool,
                     req_tools: list | None) -> tuple[list | None, set[str]]:
        """Apply global/per-user tool policy before the runtime selector."""
        disabled = set(self.users.get_global_disabled_tools())
        disabled |= self.schedule_gate(self.users, username, is_admin)
        enabled = [t.name for t in self.runtime.registry.all()
                   if t.name not in disabled]
        if req_tools is not None:
            allow = [n for n in req_tools if n in enabled]
        elif disabled:
            allow = enabled
        else:
            allow = None
        return allow, disabled

    def project_forced_tools(self, owner: str | None,
                             project_id: str | None) -> list[str]:
        """Plugin tools that a project's metadata adds to keyword selection."""
        if not project_id:
            return []
        safe_pid = os.path.basename(project_id)
        work_root = PJ.files_root(self.projects_dir, owner, safe_pid)
        meta = PJ.read_meta(self.projects_dir, owner, safe_pid)
        if work_root is None or meta is None:
            return []
        from runtime import hooks
        forced: list[str] = []
        for extra in hooks.fire("project_tools", owner, safe_pid, meta, work_root):
            if isinstance(extra, (list, tuple)):
                forced.extend(str(name) for name in extra)
        return forced

    async def prewarm(self, req, user: dict) -> dict:
        """Warm only the reusable local system/tool prefix for an empty chat."""
        if any(not task.done() for task in self.tasks.values()):
            return {"ok": False, "reason": "busy"}
        username = user["username"]
        is_admin = username == "_token" or bool(user.get("is_admin"))
        owner = None if username == "_token" else username
        chat_mode = str(getattr(req, "mode", "orch") or "orch").lower() == "chat"
        model = self.runtime.model
        if chat_mode:
            from runtime.chat_mode import live_chat_preset
            live = await live_chat_preset(self.runtime.config)
            if not live:
                return {"ok": False, "reason": "offline"}
            model = live["target"]
        else:
            imp = {} if username == "_token" else self.users.get_brain_override(username)
            if imp.get("alias"):
                from web import server as _srv
                if imp.get("kind") == "local" and not await _srv._imp_local_alive(
                        self.runtime, imp):
                    self.users.set_brain_override(username, None)
                else:
                    model = imp["alias"]
        if not cloud_gate.is_local_alias(model, self.runtime.config):
            return {"ok": False, "reason": "non-local"}
        from web import server as _srv
        ids = await _srv._litellm_model_ids(self.runtime)
        if ids is None or model not in ids:
            return {"ok": False, "reason": "offline"}
        sem = self.runtime._model_sem(model)
        if sem is not None and sem.locked():
            return {"ok": False, "reason": "busy"}
        allow, disabled = self.tool_request(username, is_admin, None)
        forced = self.project_forced_tools(owner, req.project_id)
        user_instr = None
        tz = None
        if username != "_token":
            get_ui = getattr(self.users, "get_custom_instructions", None)
            if callable(get_ui):
                user_instr = get_ui(username)
            get_tz = getattr(self.users, "get_timezone", None)
            if callable(get_tz):
                tz = get_tz(username) or None
        proj_instr = None
        if req.project_id:
            pmeta = PJ.read_meta(
                self.projects_dir, owner, os.path.basename(req.project_id))
            proj_instr = str((pmeta or {}).get("instructions") or "").strip() or None
        messages, schema = await prewarm_mod.prepare_turn(
            self.runtime, model=model, think=req.think, requested=allow,
            is_admin=is_admin, disabled=disabled, force_tools=forced,
            architect_threshold=req.architect_threshold, chat_mode=chat_mode,
            owner=owner, user_instructions=user_instr,
            project_instructions=proj_instr, timezone=tz)
        fp = prewarm_mod.fingerprint(self.runtime, model=model, messages=messages,
                                     tools_schema=schema, think=req.think)
        current = self._state.get("task")
        if current is not None and not current.done():
            if self._state.get("pending_fingerprint") == fp:
                return {"ok": True, "status": "running"}
            current.cancel()
        activity = self._activity(model)
        if (self._state.get("fingerprint") == fp
                and self._state.get("activity") == activity
                and time.monotonic() - self._state.get("at", 0.0) < 60):
            return {"ok": True, "status": "cached"}
        if sem is not None and sem.locked():
            return {"ok": False, "reason": "busy"}

        async def warm() -> None:
            try:
                await self.runtime._model_turn(
                    messages, schema, model=model, think=req.think,
                    sampling={"max_tokens": 1, "temperature": 0})
                if self._state.get("task") is asyncio.current_task():
                    self._state.update(fingerprint=fp, at=time.monotonic(),
                                       activity=self._activity(model), model=model)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.info("chat pre-warm failed for %s: %s", model,
                         type(exc).__name__)

        task = spawn_background(warm(), name="chat-prewarm")
        self._state.update(task=task, pending_fingerprint=fp,
                           fingerprint=None, activity=-1, model=model)
        return {"ok": True, "status": "started"}

    def _activity(self, model: str) -> int:
        return (getattr(self.runtime, "_model_activity", {}) or {}).get(model, 0)
