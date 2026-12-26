"""Run-launching routes: quick-reply fast-path, slash commands, the shared run
launcher, /goal, chat/stream, voice and the tools list (split out of
web/server.py)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from types import SimpleNamespace

from fastapi import Header, HTTPException, Request

from runtime import __version__, cloud_gate
from runtime import imp as imp_mod
from runtime.chat_mode import ChatModeManager, live_chat_preset, resolve_chat_target
from runtime.outputs import sweep, sweep_scratch
from runtime.proc import spawn_background
from runtime.protocol import build_envelope, check
from web import goals as goals_mod
from web import projects as PJ
from web import watchdog as watchdog_mod
from web.ctx import _BUDGET_KEYS
from web.models import (
    AnswerRequest,
    ApproveRequest,
    ChatModeRequest,
    ChatRequest,
    PrewarmRequest,
    VoiceRequest,
)
from web.prewarm import ChatPrewarmer


async def _publish_with_notice(bus, run_id, event, notice):
    """Reserve one integer replay position for the optional startup notice."""
    if notice["sent"]:
        event = {**event, "seq": event["seq"] + 1}
    await bus.publish(run_id, event)
    if notice["text"] and not notice["sent"] and event.get("type") == "run_start":
        notice["sent"] = True
        data = {"model": "imp", "content": notice["text"], "tool_calls": []}
        check("model_turn", data)
        await bus.publish(run_id, build_envelope(
            run_id, event["seq"] + 1, "model_turn", 0, data))


def _sse_run_events(bus, run_id: str, request: Request, after: int):
    """EventSourceResponse over the run's bus queue: replay buffered events
    with seq > `after`, ping every 15 s, close after run_finish. Shared by
    /api/stream and /api/v1/runs/{id}/events so the two streams can never
    drift (one resume/ping/teardown semantic — protocol v1)."""
    q = bus.subscribe(run_id, after_seq=after)
    from sse_starlette.sse import EventSourceResponse

    async def gen():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(q.get(), timeout=15)
                except TimeoutError:
                    yield {"event": "ping", "data": "{}"}
                    continue
                yield {"id": str(event.get("seq", 0)),
                       "event": event["type"],
                       "data": json.dumps(event)}
                if event["type"] in ("run_finish",):
                    break
        finally:
            bus.unsubscribe(run_id, q)

    return EventSourceResponse(gen())


async def _probe_model_endpoint(base: str) -> str:
    """Liveness probe for the smoke-test fast-path: GET /v1/models and return
    the served model id(s). Raises on any failure — the caller reports it."""
    import httpx
    # Mirror model_client._auth_headers: no header at all when the key is
    # unset (keyless localhost / quickstart), never a bare "Bearer ".
    key = os.environ.get("LITELLM_MASTER_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(timeout=5.0) as client:
        r = await client.get(f"{base.rstrip('/')}/v1/models", headers=headers)
        r.raise_for_status()
        data = r.json()
    ids = [m.get("id", "?") for m in (data.get("data") or [])]
    return ", ".join(ids[:3]) or "unknown"


def _named_skill(message: str, names) -> str | None:
    """The first installed skill a message explicitly names — "<name> skill"
    or "skill <name>" (word-boundaried, case-insensitive). Deliberately
    conservative: a bare skill name without the word "skill" is too noisy to
    force a load on. Longest names first so overlapping names resolve to the
    more specific one."""
    for n in sorted(names, key=len, reverse=True):
        if re.search(rf"\b{re.escape(n)}\s+skill\b|\bskill\s+{re.escape(n)}\b",
                     message, re.IGNORECASE):
            return n
    return None


def _named_skill_system(message: str, names) -> str | None:
    """Force-load prompt for an explicitly named installed skill, if any."""
    name = _named_skill(message, names)
    if not name:
        return None
    return (f"\n\n— Skill named: {name} —\n"
            f"The user's message names the skill \"{name}\": load it NOW via "
            f"skill.load name=\"{name}\" before anything else and follow it "
            "for the rest of this conversation.")


def _owner_skills(runtime, owner: str | None) -> dict[str, dict]:
    """Model-facing layered skills for `owner` (runtime catalog + user layer)."""
    from runtime import paths as _paths
    from runtime.skills import discover_skills, discover_skills_layered_cached
    base_rt = getattr(runtime, "skills", None)
    if isinstance(base_rt, dict) and base_rt:
        skills = {n: dict(s) for n, s in base_rt.items() if not s.get("draft")}
    else:
        sk_dir = (runtime.config.get("skills") or {}).get("dir") or str(_paths.SKILLS_DIR)
        skills = dict(discover_skills_layered_cached(sk_dir, _paths.CUSTOM_SKILLS_DIR))
    udir = _paths.user_skills_dir(owner)
    if udir is not None and udir.is_dir():
        for n, s in discover_skills(udir).items():
            if not s.get("draft"):
                skills[n] = {**s, "origin": "user"}
    return dict(sorted(skills.items()))


def _expand_disabled_patterns(patterns: list[str] | None, registry) -> set[str]:
    """Expand per-chat tighten-only tool disables (exact names or `ns.*`)."""
    if not patterns:
        return set()
    all_names = [t.name for t in registry.all()]
    out: set[str] = set()
    for pat in patterns:
        p = str(pat or "").strip()
        if not p:
            continue
        if p.endswith(".*"):
            pref = p[:-1]
            out.update(n for n in all_names if n.startswith(pref))
        else:
            out.add(p)
    return out


def _apply_persona(owner: str | None, persona_name: str | None, runtime, *,
                   extra_system: str | None, model_override: str | None,
                   req_tools: list | None) -> tuple[str | None, str | None, list | None]:
    """Overlay an owner's saved persona (instructions, pinned skills, local
    model, optional tool narrowing) without ever expanding permissions."""
    if not persona_name or not owner:
        return extra_system, model_override, req_tools
    from runtime import user_library as ulib
    per = ulib.get_persona(owner, persona_name)
    if not per:
        return extra_system, model_override, req_tools
    blocks: list[str] = []
    if extra_system:
        blocks.append(extra_system.strip())
    p_lines = [f"— Active persona: {per.get('title') or per['name']} —"]
    if per.get("instructions"):
        p_lines.append(str(per["instructions"]).strip())
    if per.get("skills"):
        sk_list = ", ".join(f'"{s}"' for s in per["skills"])
        p_lines.append(f"Preferred skills for this persona (load with skill.load as needed): {sk_list}.")
    blocks.append("\n".join(p_lines))
    new_extra = "\n\n".join(blocks)
    new_model = model_override
    if not new_model and per.get("model"):
        pm = str(per["model"]).strip()
        presets = (runtime.config.get("models") or {}).get("presets") or {}
        if pm in presets and presets[pm].get("alias"):
            new_model = str(presets[pm]["alias"])
        elif pm.startswith("local-"):
            new_model = pm
    new_tools = req_tools
    if per.get("tools"):
        pt = [str(t) for t in per["tools"]]
        new_tools = pt if new_tools is None else [t for t in new_tools if t in pt]
    return new_extra, new_model, new_tools


def _prepare_skill_slash(req: ChatRequest, runtime,
                         owner: str | None) -> tuple[str | None, str | None]:
    """Handle `/skill <name> [prompt]`: returns `(fast_reply, extra_system)`."""
    raw = req.message.strip()
    if raw != "/skill" and not raw.startswith("/skill "):
        return None, None
    skills = _owner_skills(runtime, owner)
    rest = raw[len("/skill"):].strip()
    if not rest:
        if not skills:
            return "No skills available yet. Create one in **Library → + Skill**.", None
        lines = ["**Available skills** (run with `/skill <name> <request>`):"]
        for n, s in skills.items():
            tag = " *(yours)*" if s.get("origin") == "user" else ""
            lines.append(f"- **`{n}`**{tag} — {s.get('description') or ''}")
        return "\n".join(lines), None
    parts = rest.split(None, 1)
    name = parts[0].strip()
    if name not in skills:
        avail = ", ".join(f"`{n}`" for n in sorted(skills)) or "(none)"
        return f"Unknown skill `{name}`. Available: {avail}", None
    req.message = (parts[1].strip() if len(parts) > 1 else
                   f"Apply the {name} skill to help me.")
    return None, (
        f"\n\n— Skill pinned (/skill {name}) —\n"
        f"The user explicitly selected the skill \"{name}\": load it NOW via "
        f"skill.load name=\"{name}\" before anything else and follow it for "
        "this turn.")


async def _selftest_prepare(run_id: str, req: ChatRequest, *, runtime, owner,
                            fast_reply, tasks, run_owner, cleanup_task):
    """Return (handled, extra_system); valid scopes rewrite the agent request."""
    from runtime import selftest as selftest_cmd
    spec = selftest_cmd.parse_command(
        req.message, runtime.registry, getattr(runtime, "skills", None))
    if not spec:
        return False, None
    if spec["action"] in {"help", "error"}:
        task = asyncio.create_task(fast_reply(run_id, spec["text"], owner))
        tasks[run_id] = task
        run_owner[run_id] = owner
        task.add_done_callback(cleanup_task(run_id))
        return True, None
    req.message = spec["message"]
    req.tools = spec["tools"]
    # A self-test is exactly where every gated side effect should be VISIBLE:
    # never inherit the client's auto-approve, not even for admins (audit
    # 2026-10-21 L3: an admin with auto-approve on got a run that could call
    # every confirmation-gated tool unprompted).
    req.auto_confirm = False
    return False, spec["extra_system"]


def _schedule_tool_gate(users, username: str, is_admin: bool) -> set[str]:
    """schedule.add/remove are non-admin tools gated per user instead: an
    account needs the schedules_allowed flag (admin → Users) or the admin
    role, else the scheduling tools leave the run's toolset."""
    if is_admin or users.get_schedules_allowed(username):
        return set()
    return {"schedule.add", "schedule.remove"}


class _DenyVoiceConfirm:
    """Voice turns have no confirmation UI; fail gated calls immediately."""

    async def confirm(self, run_id, name, args, emit=None, reason=None):
        return False


def _register_chat_mode_routes(app, s, chat_mode: ChatModeManager,
                               prewarmer: ChatPrewarmer) -> None:
    """Mount GET/POST /api/chat/mode outside register() to keep complexity flat."""
    runtime = s.runtime
    tasks = s.tasks
    _user = s._user
    _owner = s._owner

    @app.get("/api/chat/mode")
    async def get_chat_mode(request: Request):
        u = _user(request)
        is_admin = (u["username"] == "_token" or bool(u.get("is_admin")))
        return await chat_mode.status(runtime.config, is_admin=is_admin)

    @app.post("/api/chat/mode")
    async def set_chat_mode(req: ChatModeRequest, request: Request):
        u = _user(request)
        is_admin = (u["username"] == "_token" or bool(u.get("is_admin")))
        if any(not t.done() for t in tasks.values()):
            raise HTTPException(
                status_code=409,
                detail="Wait for the active run to finish before switching mode.")
        prewarmer.cancel()
        res = await chat_mode.switch(
            runtime, req.mode, is_admin=is_admin, owner=_owner(request))
        if not res.get("ok"):
            raise HTTPException(
                status_code=int(res.get("status_code") or 400),
                detail=str(res.get("error") or "mode switch failed"))
        return res


def _check_brain_scope(config: dict, selected: str) -> None:
    if cloud_gate.local_only(config) and not cloud_gate.is_local_alias(selected, config):
        raise HTTPException(409, "Local only blocks the selected cloud brain. "
                                 "Select All models or switch to a local brain with /impstop.")


def _format_imp_cloud_set(spec: dict, config: dict) -> str:
    msg = imp_mod.format_set(spec)
    if cloud_gate.local_only(config):
        msg += ("\n\n*Note:* this chat is currently in **Local only** — "
                "switch to **All models** (`Alt+M`) to use this cloud brain.")
    return msg


async def _chat_mode_overrides(req: ChatRequest, runtime,
                               chat_mode: ChatModeManager,
                               recall_query: str) -> tuple[str | None, dict]:
    """Build run_overrides + optional model override for orch vs chat mode."""
    extra: dict = {"recall_query": recall_query}
    if str(getattr(req, "mode", "orch") or "orch").lower() != "chat":
        return None, extra
    live = await live_chat_preset(runtime.config)
    target = (live or {}).get("target")
    if not target:
        cand = resolve_chat_target(runtime.config)
        if not cand:
            raise HTTPException(
                status_code=409,
                detail="No local-chat preset configured — assign alias "
                       "'local-chat' in Admin → Models → Presets.")
        raise HTTPException(
            status_code=409,
            detail=f"Chat model '{cand['preset']}' is not loaded — toggle "
                   "Chat mode on to load it.")
    extra["chat_mode"] = True
    chat_mode.mode = "chat"
    chat_mode.active_preset = str((live or {}).get("preset") or "")
    return target, extra


def _maybe_quick_reply(quick_reply, req: ChatRequest, u: dict) -> str | None:
    if str(getattr(req, "mode", "orch") or "orch").lower() == "chat":
        return None
    if req.attachments or req.project_id:
        return None
    return quick_reply.match(req.message, u.get("username", ""))


def register(app, s):
    runtime = s.runtime
    bus = s.bus
    provider = s.provider
    qprovider = s.qprovider
    tasks = s.tasks
    run_owner = s.run_owner
    users = s.users
    chats = s.chats
    reports = s.reports
    projects_dir = s.projects_dir
    outputs_dir = s.outputs_dir
    output_ttl_hours = s.output_ttl_hours
    chat_scratch_dir = s.chat_scratch_dir
    chat_scratch_ttl_hours = s.chat_scratch_ttl_hours
    _user = s._user
    _owner = s._owner
    _owner_dir = s._owner_dir
    _can_access_run = s._can_access_run
    _scratch_root = s._scratch_root
    _wiki_root = s._wiki_root
    _coerce_budget = s._coerce_budget
    _augment_with_attachments = s._augment_with_attachments
    _augment_with_project = s._augment_with_project
    _image_urls_for = s._image_urls_for
    _sweep_outputs_into_project = s._sweep_outputs_into_project
    _promote_chat_to_project = s._promote_chat_to_project
    _sweep_state = {"last": 0.0}
    prewarmer = ChatPrewarmer(runtime, tasks, users, projects_dir,
                              _schedule_tool_gate)
    chat_mode = getattr(s, "chat_mode", None) or ChatModeManager()
    s.chat_mode = chat_mode
    _register_chat_mode_routes(app, s, chat_mode, prewarmer)

    # ---- quick-reply fast-path (greetings, thanks, bye) ----
    from runtime.quick_reply import QuickReply
    quick_reply = QuickReply()
    print(f"[quick-reply] loaded {len(quick_reply)} patterns")

    async def _fast_reply(run_id: str, text: str, owner: str | None):
        """Emit the same SSE events as a real run, but with a canned response."""
        import time as _t
        t0 = _t.time()
        seq = {"n": 0}

        async def emit(event_type: str, data: dict) -> None:
            # Same envelope as the loop's emit — seq in particular, so a client
            # connecting after publish still replays these from the buffer.
            seq["n"] += 1
            check(event_type, data)
            await bus.publish(run_id, build_envelope(run_id, seq["n"],
                                                     event_type, 0, data))

        await emit("run_start", {"message": "(fast-path)"})
        await emit("tool_selection", {
            "mode": "fast-path", "count": 0, "selected": [], "diag": {"via": "fast-path"}})
        await emit("model_turn", {
            "model": "fast-path", "content": text, "tool_calls": []})
        await emit("run_finish", {
            "status": "ok", "answer": text, "iterations": 0,
            "cost_usd": 0, "total_tokens": 0,
            "latency_ms": int((_t.time() - t0) * 1000)})

    async def _smoke_reply(run_id: str, owner: str | None):
        """Answer a bare 'test' first message with a liveness probe of the model
        endpoint — proves the wiring works without spending an agent run.
        Same SSE shape as _fast_reply."""
        import time as _t
        t0 = _t.time()
        seq = {"n": 0}

        async def emit(event_type: str, data: dict) -> None:
            seq["n"] += 1
            check(event_type, data)
            await bus.publish(run_id, build_envelope(run_id, seq["n"],
                                                     event_type, 0, data))

        ocfg = runtime.config.get("orchestrator", {}) or {}
        from runtime.paths import LITELLM_BASE
        base = ocfg.get("litellm_base") or LITELLM_BASE
        brain = ocfg.get("model") or "local-orchestrator"
        try:
            served = await _probe_model_endpoint(base)
            answer = (
                "**Smoke test passed** — no model run was used for this.\n\n"
                f"✅ the model endpoint `{base}` is alive, serving `{served}` "
                f"(brain alias `{brain}`).\n\n"
                "Everything is wired up — ask me something real!")
        except Exception as exc:
            answer = (
                "**Smoke test failed** — no model run was used for this.\n\n"
                f"❌ the model endpoint `{base}` (brain alias `{brain}`) is "
                f"not reachable ({type(exc).__name__}).\n\n"
                "Is the model server running? Quick start: `./start.sh` starts "
                "both sides. Full setup: check Admin → Status & Usage → Overview.")
        await emit("run_start", {"message": "test"})
        await emit("tool_selection", {"mode": "fast-path", "count": 0,
                                      "selected": [],
                                      "diag": {"via": "smoke-test"}})
        await emit("model_turn", {"model": "fast-path", "content": answer,
                                  "tool_calls": []})
        await emit("run_finish", {
            "status": "ok", "answer": answer, "iterations": 0,
            "cost_usd": 0, "total_tokens": 0,
            "latency_ms": int((_t.time() - t0) * 1000)})

    async def _slash_reply(run_id: str, command: str, request: Request,
                           conversation_id: str | None, project_id: str | None):
        """Slash commands (/help, /<tool>): no model involved. Same SSE shape as
        _fast_reply; a slashed tool call runs directly, confirmation gate intact."""
        import time as _t

        from runtime.budget import Budget
        from runtime.loop import slash_spawn
        from runtime.slash import run_slash
        from runtime.tool_base import ToolContext
        t0 = _t.time()
        owner = _owner(request)
        is_admin = bool(_user(request).get("is_admin"))
        # Same tool policy as the agent-run launchers (code audit 2026-10-14):
        # the global disable list and the per-user schedule gate hold for
        # typed commands too — a slashed /<tool> bypasses the loop's dispatch,
        # so enforce HERE (and pass the set into slash_spawn's child run).
        disabled = set(users.get_global_disabled_tools())
        disabled |= _schedule_tool_gate(users, owner or "", is_admin)
        seq = {"n": 0}

        async def emit(event_type: str, data: dict) -> None:
            seq["n"] += 1
            check(event_type, data)
            await bus.publish(run_id, build_envelope(run_id, seq["n"],
                                                     event_type, 0, data))

        if project_id:
            _wr = PJ.files_root(projects_dir, owner, os.path.basename(project_id))
        else:
            _wr = _scratch_root(owner, conversation_id)
        bcfg = runtime.config.get("budgets") or {}
        budget = Budget(max_iterations=1,
                        max_wall_clock_s=float(bcfg.get("max_wall_clock_s") or 0),
                        max_cost_usd=float(bcfg.get("max_cost_usd") or 1.0),
                        max_total_tokens=int(bcfg.get("max_total_tokens") or 100000))
        from runtime.run_tree import RunTree
        ctx = ToolContext(request_id=run_id, config=runtime.config, budget=budget,
                          run_tree=RunTree(runtime.config),
                          owner=owner, is_admin=is_admin,
                          work_root=str(_wr) if _wr else None,
                          project_id=project_id,
                          vision_enabled=getattr(runtime, "vision_enabled", False))
        # Spawn-dependent tools (specialist.delegate, agent.spawn, architect, …) need
        # ctx.spawn; without it they error "sub-agents are not available". The
        # slash context has no parent run, so the child launches as a depth-1
        # agent capped by config agent.default_budget, with confirmations and
        # progress riding this run's stream.
        ctx.spawn = slash_spawn(runtime, run_id=run_id, owner=owner, parent_ctx=ctx,
                                is_admin=is_admin, disabled_tools=disabled,
                                work_root=str(_wr) if _wr else None,
                                confirm_provider=provider, ask_provider=qprovider,
                                emit=emit)

        async def confirm(name: str, args: dict) -> bool:
            if provider is None:
                return False
            async def _em(t, i, d):
                await emit(t, d)
            return bool(await provider.confirm(run_id, name, args, _em))

        await emit("run_start", {"message": command})
        await emit("tool_selection", {
            "mode": "slash", "count": 0, "selected": [], "diag": {"via": "slash"}})
        try:
            answer = await run_slash(command, runtime.registry, ctx, confirm,
                                     disabled=disabled)
        except Exception as e:
            answer = f"**error** — {type(e).__name__}: {e}"
        await emit("model_turn", {"model": "slash", "content": answer, "tool_calls": []})
        await emit("run_finish", {
            "status": "ok", "answer": answer, "iterations": 0,
            "cost_usd": 0, "total_tokens": 0,
            "latency_ms": int((_t.time() - t0) * 1000)})

    async def _compact_reply(run_id: str, command: str, request: Request,
                             history: list[dict]):
        """/compact [focus]: summarize the client-owned chat history with the
        local brain and hand back the replacement context — summary + verbatim
        tail — as the run_finish `compact` payload; the client swaps its turn
        list for it. One model call, no tools, no agent loop."""
        import time as _t

        from runtime import compact as _cp
        t0 = _t.time()
        seq = {"n": 0}

        async def emit(event_type: str, data: dict) -> None:
            seq["n"] += 1
            check(event_type, data)
            await bus.publish(run_id, build_envelope(run_id, seq["n"],
                                                     event_type, 0, data))

        async def _finish(answer: str, status: str = "ok", tokens: int = 0,
                          payload: dict | None = None, model: str = "compact"):
            await emit("model_turn", {"model": model, "content": answer,
                                      "tool_calls": []})
            data = {"status": status, "answer": answer, "iterations": 0,
                    "cost_usd": 0, "total_tokens": tokens,
                    "latency_ms": int((_t.time() - t0) * 1000)}
            if payload:
                data["compact"] = payload
            await emit("run_finish", data)

        instruction = command.strip()[len("/compact"):].strip()
        older, kept = _cp.slice_history(history)
        await emit("run_start", {"message": command})
        await emit("tool_selection", {
            "mode": "compact", "count": 0, "selected": [], "diag": {"via": "compact"}})
        if not older:
            await _finish(_cp.nothing_note(len(history or [])))
            return
        try:
            r = await runtime.complete(
                _cp.build_summary_messages(older, instruction), think=False)
            if not r["content"]:
                raise RuntimeError("the brain returned an empty summary")
        except Exception as e:
            await _finish(f"**compact failed** — {type(e).__name__}: {e}",
                          status="error")
            return
        payload = {"summary": r["content"], "kept_messages": len(kept),
                   "dropped_messages": len(older),
                   "instruction": instruction or None}
        display = r["content"] + _cp.result_footer(len(older), len(kept),
                                                   r["usage"])
        await _finish(display, tokens=int(r["usage"].get("total_tokens") or 0),
                      payload=payload, model=runtime.model)

    async def _imp_reply(run_id: str, command: str, request: Request,
                         conversation_id: str | None, project_id: str | None):
        """/imp[ersonate] + /impstop — the model impersonator (see runtime/imp.py
        for the grammar). Same SSE shape as _slash_reply. A local `set` runs
        model.use(swap:true) directly: typing the command IS the active swap
        decision. A cloud `set` needs the explicit `confirm` keyword first —
        everything in the chat leaves the box. The override is user-bound
        (UserStore.brain_override) and applied to runs in /api/chat below."""
        import time as _t

        from runtime.budget import Budget
        from runtime.tool_base import ToolContext
        from web import server as _srv  # late: tests monkeypatch its helpers
        t0 = _t.time()
        owner = _owner(request)
        username = _user(request)["username"]
        # Role policy: the global admin bearer is admin-equivalent, everyone
        # else takes the account flag (same rule as /api/chat below).
        is_admin = (username == "_token"
                    or bool(_user(request).get("is_admin")))
        seq = {"n": 0}

        async def emit(event_type: str, data: dict) -> None:
            seq["n"] += 1
            check(event_type, data)
            await bus.publish(run_id, build_envelope(run_id, seq["n"],
                                                     event_type, 0, data))

        def _tool_ctx() -> ToolContext:
            if project_id:
                _wr = PJ.files_root(projects_dir, owner, os.path.basename(project_id))
            else:
                _wr = _scratch_root(owner, conversation_id)
            bcfg = runtime.config.get("budgets") or {}
            return ToolContext(
                request_id=run_id, config=runtime.config,
                budget=Budget(max_iterations=1,
                              max_wall_clock_s=float(bcfg.get("max_wall_clock_s") or 0),
                              max_cost_usd=float(bcfg.get("max_cost_usd") or 1.0),
                              max_total_tokens=int(bcfg.get("max_total_tokens") or 100000)),
                owner=owner, work_root=str(_wr) if _wr else None,
                project_id=project_id, is_admin=is_admin,
                vision_enabled=getattr(runtime, "vision_enabled", False))

        async def _list() -> str:
            local_rows = []
            try:
                res = await _srv.ModelList().execute({}, _tool_ctx())
                if res.status == "ok":
                    # only presets with a chat alias (embed/rerank are RAG services)
                    local_rows = [r for r in (res.result or {}).get("presets") or []
                                  if r.get("alias")]
            except Exception:
                pass
            ids = await _srv._litellm_model_ids(runtime)
            local_aliases = {r["alias"] for r in local_rows} | {runtime.model}
            costs = runtime.cost_table or {}
            if ids is None:      # proxy down — fall back to the cost table's names
                cloud = sorted(a for a in costs
                               if a not in local_aliases and not a.startswith("local-"))
            else:
                cloud = sorted(a for a in ids
                               if a not in local_aliases and not str(a).startswith("local-"))
            return imp_mod.format_list(local_rows, cloud, costs,
                                       users.get_brain_override(username),
                                       runtime.model)

        async def _set(parsed: dict) -> str:
            target = parsed["target"]
            presets = (runtime.config.get("models") or {}).get("presets") or {}

            def _spec(alias: str, kind: str, preset: str | None = None) -> dict:
                s = {"alias": alias, "label": preset or alias, "kind": kind}
                if preset:
                    s["preset"] = preset
                if parsed["budget"]:
                    s["budget"] = parsed["budget"]
                if parsed["ctxguard"]:
                    s["ctxguard"] = parsed["ctxguard"]
                return s

            if target in presets:                              # ---- local preset
                if not is_admin:
                    # ModelUse hibernates/loads weights on the box for EVERY
                    # user; a direct .execute() here also bypasses the loop's
                    # admin-only dispatch — refuse non-admins outright
                    # (claude audit 2026-10-06, tier-1 role policy).
                    return ("**refused** — swapping the loaded local model "
                            "reconfigures the box for every user and is "
                            "admin-only. `/imp list` shows what is running; "
                            "ask an admin to swap.")
                p = presets[target]
                alias = p.get("alias")
                if not alias:
                    return (f"`{target}` is not a chat model (no LiteLLM alias — "
                            "the RAG embed/rerank services can't be a brain).")
                if alias == runtime.model:
                    return (f"`{target}` already IS the default brain — nothing to "
                            "impersonate. (`/impstop` clears an active override.)")
                res = await _srv.ModelUse().execute({"preset": target, "swap": True},
                                                    _tool_ctx())
                r = res.result or {}
                if res.status != "ok":
                    return f"**error** — {res.error}"
                if r.get("hint"):      # slot busy / not enough VRAM / …
                    return f"**{r.get('status', 'failed')}** — {r['hint']}"
                spec = _spec(r.get("alias") or alias, "local", target)
                users.set_brain_override(username, spec)
                return imp_mod.format_set(spec, r.get("status", ""))

            # ---- cloud alias ----
            ids = await _srv._litellm_model_ids(runtime)
            if ids is None:
                return ("**error** — the LiteLLM proxy is unreachable, so I can't "
                        f"validate `{target}`. Try again when it's up.")
            if target not in ids:
                return (f"unknown model `{target}` — not a local preset and not a "
                        "LiteLLM alias. `/imp list` shows both.")
            if target == runtime.model:
                return (f"`{target}` already IS the default brain — nothing to "
                        "impersonate. (`/impstop` clears an active override.)")
            if not parsed["confirm"]:
                return imp_mod.format_cloud_warning(target, runtime.cost_table or {})
            spec = _spec(target, "cloud")
            users.set_brain_override(username, spec)
            return _format_imp_cloud_set(spec, runtime.config)

        await emit("run_start", {"message": command})
        await emit("tool_selection", {
            "mode": "slash", "count": 0, "selected": [], "diag": {"via": "imp"}})
        parsed = imp_mod.parse(command)
        act = parsed["action"]
        if act == "error":
            answer = "**error** — " + parsed["error"]
        elif act == "stop":
            had = users.get_brain_override(username)
            users.set_brain_override(username, None)
            answer = (f"impersonation stopped — the brain is back to `{runtime.model}`."
                      if had.get("alias") else
                      "no impersonation was active — the brain already is the default.")
        elif act == "list":
            answer = await _list()
        else:
            answer = await _set(parsed)

        await emit("model_turn", {"model": "imp", "content": answer, "tool_calls": []})
        await emit("run_finish", {
            "status": "ok", "answer": answer, "iterations": 0,
            "cost_usd": 0, "total_tokens": 0,
            "latency_ms": int((_t.time() - t0) * 1000)})

    # ---- shared run launcher (chat endpoint + /goal supervisor) ----
    def _cleanup_task(run_id: str):
        """Done-callback factory: retire the task + replay buffer after a grace
        period. Shared by every run-launching path."""
        def _cleanup(_t: asyncio.Task) -> None:
            async def forget_later():
                from web import server as _srv  # late: tests patch _FORGET_AFTER_S
                await asyncio.sleep(_srv._FORGET_AFTER_S)
                bus.forget(run_id)
                tasks.pop(run_id, None)
                run_owner.pop(run_id, None)
            spawn_background(forget_later(), name=f"bus-forget-{run_id[:8]}")
        return _cleanup

    def _tighter(k: str, cur: float, new: float) -> float:
        return new if not cur else (cur if not new else min(cur, new))

    def _run_budget(username: str, req_budget: dict | None) -> dict:
        # Admin global < per-user < request; each layer may only tighten.
        global_budget = runtime.config.get("budgets") or {}
        run_budget = {k: global_budget[k] for k in _BUDGET_KEYS
                      if global_budget.get(k) is not None}
        if username != "_token":
            for k, v in users.get_budget_defaults(username).items():
                run_budget[k] = (_tighter(k, run_budget[k], v)
                                 if k in run_budget else v)
        for k, v in _coerce_budget(req_budget or {}).items():
            run_budget[k] = (_tighter(k, run_budget[k], v)
                             if k in run_budget else v)
        return run_budget

    async def _launch_agent_run(*, username: str, message: str,
                                history: list | None = None,
                                conversation_id: str | None = None,
                                project_id: str | None = None,
                                share_private: bool = False,
                                auto_confirm: bool = False,
                                think: bool = True,
                                req_tools: list | None = None,
                                req_budget: dict | None = None,
                                prefs: dict | None = None,
                                extra_system: str | None = None,
                                extra_roots: list | None = None,
                                images: list | None = None,
                                run_overrides_extra: dict | None = None,
                                model_override: str | None = None,
                                temporary: bool = False,
                                req_disabled_tools: list[str] | None = None,
                                persona: str | None = None):
        """Launch one agent run with the full web-layer governance: global /
        per-user / per-request budget layering (tighten-only), the /imp brain
        override, global tool toggles, and the bus event wiring. Both /api/chat
        and the /goal supervisor go through here so the two can never drift.
        Returns (run_id, task) — await the task for the result dict, or just
        stream the bus."""
        from web import server as _srv  # late: tests patch _imp_local_alive
        run_id = uuid.uuid4().hex
        owner = username
        prefs = prefs or {}
        # Role policy (security.admin_only_tools, audit #1): the global admin
        # bearer (_token) is admin-equivalent (web/server.py treats it as
        # is_admin), everyone else takes the account flag. Non-admin runs
        # never see admin-only tools (the loop hides AND refuses them) and can
        # never self-grant auto-confirm — the client-supplied flag is dropped
        # here, server-side, before the run is launched.
        is_admin = (username == "_token"
                    or bool((users.get(username) or {}).get("is_admin")))
        extra_system, model_override, req_tools = _apply_persona(
            owner, persona, runtime,
            extra_system=extra_system, model_override=model_override,
            req_tools=req_tools)
        auto_confirm = bool(auto_confirm) and is_admin
        allow, disabled = prewarmer.tool_request(username, is_admin, req_tools)
        if temporary:
            disabled = set(disabled) | {"memory.append", "memory.delete"}
        if req_disabled_tools:
            disabled = set(disabled) | _expand_disabled_patterns(
                req_disabled_tools, runtime.registry)

        imp_notice = {"text": None, "sent": False}

        async def on_event(event: dict) -> None:
            await _publish_with_notice(bus, run_id, event, imp_notice)

        # The agent's structural workspace for this run: the active project's
        # files dir, else this chat's owner-scoped scratch dir. None -> the run
        # falls back to its ephemeral per-run tmp only.
        if project_id:
            _wr = PJ.files_root(projects_dir, owner, os.path.basename(project_id))
        else:
            _wr = _scratch_root(owner, conversation_id)
        work_root = str(_wr) if _wr else None
        # Plugin-declared project tools (project_tools hook): a plugin knows
        # what THIS project carries (e.g. graphify: a graph exists, and its
        # augment_project_context hint will advertise graph.*), while the
        # keyword selector only sees the message text. Fired only when the
        # selector gets to choose (req_tools None) — an explicit caller
        # allowlist stays authoritative.
        _force_tools: list[str] = []
        if req_tools is None and _wr is not None:
            _force_tools = prewarmer.project_forced_tools(owner, project_id)
        run_budget = _run_budget(username, req_budget)
        # ---- model impersonator (/imp): the user-bound brain override --------
        imp = {} if username == "_token" else users.get_brain_override(username)
        imp_model = None
        imp_ctxguard = None
        if imp.get("alias"):
            if imp.get("kind") == "local" and not await _srv._imp_local_alive(runtime, imp):
                # Dead slot: the GPU was swapped under this override (model.use by
                # anyone). Clear it and run on the default brain, telling the user.
                users.set_brain_override(username, None)
                imp_notice["text"] = (
                    f"⚠ impersonated model `{imp.get('label') or imp['alias']}` is no "
                    "longer live on its slot — the override was cleared; this run "
                    f"uses the default brain (`{runtime.model}`).")
            else:
                imp_model = imp["alias"]
                if imp.get("budget"):      # another tighten-only ceiling layer
                    b = float(imp["budget"])
                    run_budget["max_cost_usd"] = (
                        _tighter("max_cost_usd", run_budget["max_cost_usd"], b)
                        if "max_cost_usd" in run_budget else b)
                if imp.get("ctxguard"):
                    imp_ctxguard = int(imp["ctxguard"])
        ro = {"compaction": prefs.get("compaction"),
              "parallel_tools": prefs.get("parallel_tools"),
              "sampling": prefs.get("sampling"),
              "sub_budget": prefs.get("sub_budget"),
              "architect_threshold": prefs.get("architect_threshold"),
              "architect_mode": prefs.get("architect_mode"),
              # Per-user timezone for the system-prompt datetime; "" → config.
              "timezone": ("" if username == "_token"
                           else users.get_timezone(username)) or None}
        if username != "_token":
            _ui = users.get_custom_instructions(username)
            if _ui.get("about") or _ui.get("style"):
                ro["user_instructions"] = _ui
        if project_id:
            _pmeta = PJ.read_meta(projects_dir, owner, os.path.basename(project_id))
            _pi = str((_pmeta or {}).get("instructions") or "").strip()
            if _pi:
                ro["project_instructions"] = _pi
        # Absent means "resolve the active preset's context". An explicit zero
        # remains the supported way to disable the pressure guard.
        if imp_ctxguard is not None:
            ro["context_tokens"] = imp_ctxguard
        if _force_tools:
            ro["force_tools"] = _force_tools
        if run_overrides_extra:
            ro.update(run_overrides_extra)
        _check_brain_scope(runtime.config, model_override or imp_model or runtime.model)
        coro = runtime.run(
            message,
            share_private=share_private,
            auto_confirm=auto_confirm,
            think=think,
            tools=allow,
            disabled_tools=disabled,
            budget_overrides=run_budget,
            run_overrides=ro,
            model=model_override or imp_model,
            run_id=run_id,
            on_event=on_event,
            confirm_provider=provider,
            ask_provider=qprovider,
            history=history,
            extra_system=extra_system,
            owner=owner,
            is_admin=is_admin,
            work_root=work_root,
            project_id=project_id,
            extra_roots=extra_roots,
            images=images,
            # Per-chat scratch key: concurrent runs in different chats of the
            # same project share the project files root — without the key
            # each run start wiped the other's temp files (audit #23 C1).
            scratch_key=conversation_id,
            stream=True,
        )
        task = asyncio.create_task(coro)
        tasks[run_id] = task
        run_owner[run_id] = owner
        task.add_done_callback(_cleanup_task(run_id))

        async def _postmortem() -> None:
            # Watchdog (web/watchdog.py): distressed runs get a coroner's
            # report in the admin area. Detached — never affects the run.
            try:
                result = await task
            except asyncio.CancelledError:
                return
            except Exception:
                return
            try:
                await watchdog_mod.maybe_report(
                    runtime, reports, run_id=run_id, owner=owner, result=result)
            except Exception:
                pass
        spawn_background(_postmortem(), name=f"postmortem-{run_id[:8]}")

        async def _reflect() -> None:
            # In-chat correction capture (runtime/reflect.py): an explicit
            # correction ("no, use X instead of Y") in a SUCCESSFUL session
            # never reaches the flag/eval improvement loop — this is the
            # path that teaches it. Detached, local-model-only, dedup'd
            # into the proposals inbox; nothing auto-applies.
            try:
                result = await task
            except (asyncio.CancelledError, Exception):
                return
            try:
                if not isinstance(result, dict) or result.get("status") != "ok":
                    return
                from runtime import reflect as _reflect_mod
                await _reflect_mod.maybe_capture(
                    runtime, message=message,
                    answer=str(result.get("answer") or ""),
                    run_ids=[run_id], owner=owner)
            except Exception:
                pass
        spawn_background(_reflect(), name=f"reflect-{run_id[:8]}")
        return run_id, task

    # ---- /goal: a user-bound objective pursued across runs (web/goals.py) ----
    goal_tasks: dict[str, asyncio.Task] = {}

    def _goal_kick(username: str) -> None:
        """(Re)start the user's goal supervisor; no-op while one is live."""
        t = goal_tasks.get(username)
        if t is not None and not t.done():
            return

        def _state_root(owner, goal):
            """The loop iteration's workspace — same resolution the launcher
            uses (project files dir, else the chat's scratch dir)."""
            pid = goal.get("project_id")
            if pid:
                return PJ.files_root(projects_dir, owner, os.path.basename(pid))
            row = chats.get_current(owner) or {}
            cid = (row.get("chat") or {}).get("cid")
            return _scratch_root(owner, cid)

        deps = SimpleNamespace(runtime=runtime, users=users, chats=chats,
                               launch=_launch_agent_run,
                               state_root=_state_root)
        # Background goal supervisors outlive the triggering chat turn; clear
        # any per-turn chat_scope so start, resume, and boot restore behave
        # consistently and never silently spend on cloud specialists.
        scope_token = cloud_gate.chat_scope.set("")
        try:
            goal_tasks[username] = spawn_background(
                goals_mod.supervise(deps, username), name=f"goal-{username}")
        finally:
            cloud_gate.chat_scope.reset(scope_token)

    s.goal_kick = _goal_kick   # web/routes_procs.py resumes goals on startup
    # /api/v1 (web/routes_api_v1.py) launches through the same governed seam
    # as /api/chat — attaching keeps the closure (budget layering, /imp, tool
    # policy, bus wiring) single-sourced instead of copied.
    s.launch_agent_run = _launch_agent_run

    async def _goal_reply(run_id: str, command: str, request: Request,
                          project_id: str | None = None):
        """/goal [objective [| done when: X]] | pause | resume | stop — the
        slash surface for web/goals.py. Same SSE shape as _imp_reply. A goal
        started inside a project keeps it: every turn runs rooted in the
        project's files dir."""
        import time as _t
        t0 = _t.time()
        owner = _owner(request)
        u = _user(request)
        username = u["username"]
        seq = {"n": 0}

        async def emit(event_type: str, data: dict) -> None:
            seq["n"] += 1
            check(event_type, data)
            await bus.publish(run_id, build_envelope(run_id, seq["n"],
                                                     event_type, 0, data))

        await emit("run_start", {"message": command})
        await emit("tool_selection", {
            "mode": "slash", "count": 0, "selected": [], "diag": {"via": "goal"}})
        if username == "_token":
            answer = "goals are user-bound — log in to use /goal."
        else:
            gcfg = goals_mod.config(runtime)
            parsed = goals_mod.parse(command)
            act = parsed["action"]
            goal = users.get_goal(username)
            if act == "error":
                answer = "**error** — " + parsed["error"]
            elif act == "status":
                answer = goals_mod.format_status(goal, gcfg["max_turns"])
            elif act == "stop":
                had = bool(goal.get("objective"))
                users.set_goal(username, None)
                answer = "goal stopped and cleared." if had else "no goal was set."
            elif act == "pause":
                if goal.get("status") == "active":
                    goal["status"] = "paused"
                    users.set_goal(username, goal)
                    answer = "goal paused — `/goal resume` continues."
                else:
                    answer = "no active goal to pause."
            elif act == "resume":
                if goal.get("check") and not u.get("is_admin"):
                    raise HTTPException(403, "goal checks require an administrator")
                if not goal.get("objective"):
                    answer = "no goal to resume — start one with `/goal <objective>`."
                elif goal.get("status") == "active":
                    answer = "the goal is already running."
                else:
                    goal["status"] = "active"
                    # A deliberate resume grants one fresh attempt before quiet
                    # no-progress detection can pause the goal again.
                    goal["progress_fingerprint"] = ""
                    goal["quiet_streak"] = 0
                    users.set_goal(username, goal)
                    _goal_kick(username)
                    answer = "goal resumed — the next turn launches now."
            else:                                       # start
                if parsed.get("check") and not u.get("is_admin"):
                    # `| check:` runs its command via the shell as the service
                    # user (web/goals.py _run_check) — a non-admin check is
                    # arbitrary code execution as that user (audit #1).
                    answer = ("**refused** — deterministic `| check:` commands "
                              "run as the service user and are admin-only. Set "
                              "the goal without one; the judge checks the "
                              "'done when' criterion instead.")
                    await emit("model_turn", {"model": "goal", "content": answer,
                                              "tool_calls": []})
                    await emit("run_finish", {
                        "status": "ok", "answer": answer, "iterations": 0,
                        "cost_usd": 0, "total_tokens": 0,
                        "latency_ms": int((_t.time() - t0) * 1000)})
                    return
                goal = {"objective": parsed["objective"],
                        "criterion": parsed["criterion"], "status": "active",
                        "turn": 0, "tokens_total": 0,
                        "started_at": _t.strftime("%Y-%m-%dT%H:%M:%S"), "log": []}
                if parsed.get("fresh"):
                    goal["fresh"] = True
                if parsed.get("check"):
                    goal["check"] = parsed["check"]
                if project_id:
                    goal["project_id"] = project_id
                users.set_goal(username, goal)
                if not ((chats.get_current(owner) or {}).get("chat") or {}).get("turns"):
                    # No live chat snapshot: create one so goal turns have
                    # somewhere visible to land on every device.
                    chats.set_current(owner, {
                        "id": None, "cid": uuid.uuid4().hex,
                        "title": ("🔄 " if parsed.get("fresh") else "🎯 ")
                                 + parsed["objective"][:60],
                        "saved": False, "turns": []})
                _goal_kick(username)
                where = (f"in project `{project_id}` — every turn works there.\n"
                         if project_id else "")
                if parsed.get("fresh"):
                    answer = (f"loop set {where}— iteration 1/{gcfg['max_turns']} "
                              "launches now.\n"
                              f"**{parsed['objective']}**\n"
                              f"done when: {parsed['criterion']}\n"
                              "Every iteration starts with a FRESH context — "
                              "STATE.md in the workspace carries the memory "
                              "between iterations.\n"
                              "`/goal` shows status · `/goal stop` ends it. Any "
                              "message you send pauses it; `/goal resume` "
                              "continues.")
                else:
                    answer = (f"goal set {where}— turn 1/{gcfg['max_turns']} launches now.\n"
                              f"**{parsed['objective']}**\n"
                              f"done when: {parsed['criterion']}\n"
                              "`/goal` shows status · `/goal stop` ends it. Any "
                              "message you send pauses it; `/goal resume` continues.")
        await emit("model_turn", {"model": "goal", "content": answer,
                                  "tool_calls": []})
        await emit("run_finish", {
            "status": "ok", "answer": answer, "iterations": 0,
            "cost_usd": 0, "total_tokens": 0,
            "latency_ms": int((_t.time() - t0) * 1000)})

    # ---- chat / stream ----
    @app.post("/api/chat/prewarm")
    async def prewarm_chat(req: PrewarmRequest, request: Request):
        return await prewarmer.prewarm(req, _user(request))

    @app.post("/api/chat")
    async def chat(req: ChatRequest, request: Request):
        token = cloud_gate.chat_scope.set(req.model_scope)
        try:
            return await _chat_with_scope(req, request)
        finally:
            cloud_gate.chat_scope.reset(token)

    async def _chat_with_scope(req: ChatRequest, request: Request):
        prewarmer.cancel()
        run_id = uuid.uuid4().hex
        u = _user(request)

        # ---- /wgs: skill-authoring session — agent loop, playbook force-loaded ----
        # Every other slash command bypasses the model (see below); /wgs needs
        # it, so it rewrites itself into a normal run with writing-great-skills
        # pinned via extra_system — a forced-load pointer: the run is told to
        # skill.load the playbook and follow it.
        # ---- /selftest: help/errors are instant; real checks are scoped agent runs ----
        _selftest_handled, extra_system = await _selftest_prepare(
            run_id, req, runtime=runtime, owner=_owner(request),
            fast_reply=_fast_reply, tasks=tasks, run_owner=run_owner,
            cleanup_task=_cleanup_task)
        if _selftest_handled:
            return {"run_id": run_id}
        extra_roots = None

        _wgs = req.message.strip()
        if _wgs == "/wgs" or _wgs.startswith("/wgs "):
            req.message = _wgs[4:].strip() or (
                "I want to write or improve a skill. Ask me what it should do.")
            extra_system = (
                "\n\n— Skill-authoring mode (/wgs) —\n"
                "The user invoked /wgs: load the playbook NOW via "
                "skill.load name=\"writing-great-skills\" and follow it for the "
                "rest of this conversation. Its bundled GLOSSARY.md defines the "
                "bold terms — read it when you need a definition.")

        # ---- /llmwiki: wiki-maintenance session — agent loop, wiki skill force-
        # loaded, and the wiki dir granted as an extra writable root (fs.* stays
        # confined elsewhere). Project chat → wiki inside the project, deleted
        # with it; bare chat → the owner's global wiki.
        _lw = req.message.strip()
        if _lw == "/llmwiki" or _lw.startswith("/llmwiki "):
            req.message = _lw[len("/llmwiki"):].strip() or (
                "Show me the current state of the wiki: read index.md and "
                "summarize what is there.")
            wiki_root = _wiki_root(_owner(request), req.project_id)
            if wiki_root is not None:
                extra_roots = [str(wiki_root)]
                extra_system = (
                    "\n\n— Wiki mode (/llmwiki) —\n"
                    "The user invoked /llmwiki: load the wiki playbook NOW via "
                    "skill.load name=\"wiki\" and follow it for the rest of "
                    f"this conversation. The wiki lives at `{wiki_root}` — that "
                    "directory is readable and writable in this run; view, "
                    "create, modify and remove pages there as requested.")
            else:
                extra_system = (
                    "\n\n— Wiki mode (/llmwiki) —\nThe project this chat "
                    "belonged to no longer exists, so its wiki is gone too. "
                    "Tell the user that briefly; do not write any files.")

        # ---- /charter: project-charter interview — agent loop, charter skill
        # force-loaded, project wiki granted as an extra writable root. The
        # interview's answers land as the wiki's first pages; the wiki extractor
        # then carries them into the project graph. Requires a project.
        _ch = req.message.strip()
        if _ch == "/charter" or _ch.startswith("/charter "):
            req.message = _ch[len("/charter"):].strip() or (
                "Start the charter interview for this project.")
            wiki_root = (_wiki_root(_owner(request), req.project_id)
                         if req.project_id else None)
            if wiki_root is not None:
                extra_roots = [str(wiki_root)]
                extra_system = (
                    "\n\n— Charter mode (/charter) —\n"
                    "The user invoked /charter: load the charter playbook NOW "
                    "via skill.load name=\"project-charter\" and follow it for "
                    f"this conversation. The project wiki lives at `{wiki_root}`"
                    " — that directory is readable and writable in this run.")
            else:
                extra_system = (
                    "\n\n— Charter mode (/charter) —\n"
                    + ("No project is active, so there is no project wiki to "
                       "charter. Tell the user briefly to create or select a "
                       "project first; do not write any files."
                       if not req.project_id else
                       "The project this chat belonged to no longer exists, so "
                       "its wiki is gone too. Tell the user that briefly; do "
                       "not write any files."))

        # ---- Attachments: grant the owner's upload dir as an extra root ----
        # Uploaded files live outside the run's work_root, so without this
        # neither fs.* nor code.run (and especially not the devbox container,
        # which mounts only the granted roots) can reach the very files the
        # [Attached files] note points the agent at.
        if req.attachments:
            extra_roots = (extra_roots or []) + [str(_owner_dir(request))]

        _sk_reply, _sk_extra = _prepare_skill_slash(req, runtime, _owner(request))
        if _sk_reply is not None:
            task = asyncio.create_task(_fast_reply(run_id, _sk_reply, _owner(request)))
            tasks[run_id] = task
            run_owner[run_id] = _owner(request)
            task.add_done_callback(_cleanup_task(run_id))
            return {"run_id": run_id}
        if _sk_extra is not None:
            extra_system = _sk_extra

        # ---- Skill named in plain text: pin the load mechanically ----
        # The brain can ignore both the user's "use the X skill" and the
        # prompt's "Named skill? Load it." directive (seen live: j-space-loop
        # skipped skill.load entirely despite an explicit instruction). Same
        # enforcement philosophy as /wgs and /charter: when the message names
        # an installed skill, the run is TOLD to load it — a harness
        # guarantee, not a prompt hope. Slash modes above already pinned
        # theirs (extra_system set), so they skip this.
        if extra_system is None and not req.message.strip().startswith("/"):
            extra_system = _named_skill_system(
                req.message, _owner_skills(runtime, _owner(request)).keys())

        # ---- Slash commands: /goal, /imp, /compact, /help, /<tool> — no agent loop ----
        _sl = req.message.strip()
        if _sl.startswith("/") and not req.attachments:
            if _sl == "/goal" or _sl.startswith("/goal ") \
                    or _sl == "/loop" or _sl.startswith("/loop "):
                # User-bound objective pursued across runs (web/goals.py).
                # /loop = the fresh-context sibling (Ralph pattern).
                coro = _goal_reply(run_id, _sl, request, req.project_id)
            elif imp_mod.is_imp(_sl):
                # Model impersonator: user-bound brain override (runtime/imp.py).
                coro = _imp_reply(run_id, _sl, request, req.conversation_id,
                                  req.project_id)
            elif _sl == "/compact" or _sl.startswith("/compact "):
                # Summarizes the chat with the local brain (one call) — the
                # only slash command that touches a model; it needs history.
                coro = _compact_reply(run_id, _sl, request, req.history or [])
            else:
                coro = _slash_reply(run_id, _sl, request, req.conversation_id,
                                    req.project_id)
            task = asyncio.create_task(coro)
            tasks[run_id] = task
            run_owner[run_id] = _owner(request)
            task.add_done_callback(_cleanup_task(run_id))
            return {"run_id": run_id}

        # ---- Smoke-test fast-path: a bare "test" as the very first message ----
        # The classic first thing a new user types. Answer with a liveness
        # probe of the model endpoint instead of spending an agent run on it.
        # Bare "test" only (any casing/punctuation), no attachments, no
        # history, no project — in a project "test" more likely means "run the
        # tests", and real test requests keep reaching skills, tools, the loop.
        _st = req.message.strip().lower().strip("!?.… ")
        if (_st == "test" and not req.attachments and not req.project_id
                and not req.history and not req.conversation_id):
            task = asyncio.create_task(_smoke_reply(run_id, _owner(request)))
            tasks[run_id] = task
            run_owner[run_id] = _owner(request)
            task.add_done_callback(_cleanup_task(run_id))
            return {"run_id": run_id}

        # ---- Fast-path: instant reply for greetings/thanks/bye ----
        qr = _maybe_quick_reply(quick_reply, req, u)
        if qr:
            # Same bookkeeping as a real run: run_owner gates /api/stream, and
            # the done-callback retires the task + replay buffer afterwards.
            task = asyncio.create_task(_fast_reply(run_id, qr, _owner(request)))
            tasks[run_id] = task
            run_owner[run_id] = _owner(request)
            task.add_done_callback(_cleanup_task(run_id))
            return {"run_id": run_id}

        # /goal auto-pause: a real message takes priority over an unattended
        # goal. Slash commands and quick replies (handled above) don't pause.
        if u["username"] != "_token":
            _g = users.get_goal(u["username"])
            if _g.get("status") == "active":
                _g["status"] = "paused"
                users.set_goal(u["username"], _g)

        # Opportunistic, throttled cleanup of expired unsaved outputs + abandoned scratch.
        if time.time() - _sweep_state["last"] > 600:
            _sweep_state["last"] = time.time()
            try:
                sweep(outputs_dir, output_ttl_hours)
                sweep_scratch(chat_scratch_dir, chat_scratch_ttl_hours)
            except Exception:
                pass

        message = _augment_with_attachments(request, req.message, req.attachments)
        recall_query = message
        message = _augment_with_project(request, message, req.project_id)
        images = (_image_urls_for(request, req.attachments)
                  if getattr(runtime, "vision_enabled", False) else None)
        chat_model_override, extra_ro = await _chat_mode_overrides(
            req, runtime, chat_mode, recall_query)
        run_id, _task = await _launch_agent_run(
            username=u["username"], message=message, history=req.history,
            conversation_id=req.conversation_id, project_id=req.project_id,
            share_private=req.share_private, auto_confirm=req.auto_confirm,
            think=req.think, req_tools=req.tools,
            req_budget=req.budget_overrides,
            prefs={"compaction": req.compaction,
                   "parallel_tools": req.parallel_tools,
                   "sampling": req.sampling,
                   "sub_budget": req.sub_budget,
                   "architect_threshold": req.architect_threshold,
                   "architect_mode": req.architect_mode},
            extra_system=extra_system, extra_roots=extra_roots, images=images,
            run_overrides_extra=extra_ro,
            model_override=chat_model_override,
            temporary=req.temporary,
            req_disabled_tools=req.disabled_tools,
            persona=req.persona)
        return {"run_id": run_id}

    # ---- voice channel (native/voice clients; server-managed conversation) ----
    def _history_from_turns(turns: list[dict]) -> list[dict]:
        h: list[dict] = []
        for t in turns:
            if t.get("user_message"):
                h.append({"role": "user", "content": t["user_message"]})
            h.append({"role": "assistant", "content": t.get("answer", "")})
        return h

    @app.post("/api/voice")
    async def voice(req: VoiceRequest, request: Request):
        vcfg = runtime.config.get("voice", {}) or {}
        if not vcfg.get("enabled", False):
            raise HTTPException(status_code=404, detail="voice channel disabled")
        if not (req.text or "").strip():
            raise HTTPException(status_code=400, detail="empty text")
        owner = _owner(request)

        # Continue an existing owned conversation, else start a fresh one. A
        # supplied id is only honoured if it belongs to this user (no cross-user
        # writes); otherwise a new id is minted and returned.
        cid = req.conversation_id
        chat = chats.get(cid, owner) if (cid and owner is not None) else None
        if chat:
            turns = list(chat["turns"]); conversation_id = cid
        else:
            turns = []; conversation_id = uuid.uuid4().hex
        project_id = (chat or {}).get("project_id")

        # Voice command: "create a project [called X]". Deterministic — promote
        # this conversation into a project (sweeping any files made so far),
        # bind the chat to it, and confirm by voice. No agent run needed.
        if owner is not None and _CREATE_PROJECT_RE.match(req.text or ""):
            m = _CREATE_PROJECT_RE.match(req.text)
            name = (m.group("name") or "").strip().strip('"\'.')
            if not name:
                name = (chat or {}).get("title") or "Voice project"
            meta = _promote_chat_to_project(owner, {"id": conversation_id,
                    "title": (chat or {}).get("title"), "turns": turns}, name)
            reply = (f"Done. I've created the project {meta['name']} and saved this "
                     f"conversation and its files into it. Anything we make from here "
                     f"goes in there too.")
            turns.append({"user_message": req.text, "answer": reply,
                          "run_id": None, "status": "ok"})
            chats.upsert(conversation_id, (chat or {}).get("title"), turns,
                         owner=owner, project_id=meta["id"])
            return {"conversation_id": conversation_id, "run_id": None,
                    "text": reply, "status": "ok", "project_id": meta["id"]}

        # Safe unattended toolset: drop confirmation-gated tools and cloud
        # llm.call (no UI to approve them on a voice turn), and the user's own
        # disabled tools. The brain still answers directly; tools are optional.
        # Kept for chat mode too (voice:false) — same unattended-client logic.
        gated = {t.name for t in runtime.registry.all()
                 if getattr(t, "requires_confirmation", False)}
        remote = set((runtime.config.get("privacy", {}) or {}).get("remote_llm_tools", []))
        disabled = set(users.get_global_disabled_tools())
        # The per-user schedule gate holds here too (code audit 2026-10-14):
        # voice is unattended, but the account boundary isn't about UI.
        disabled |= _schedule_tool_gate(
            users, owner or "",
            bool((users.get(owner) or {}).get("is_admin")) if owner else False)
        allow = [t.name for t in runtime.registry.all()
                 if t.name not in gated and t.name not in remote and t.name not in disabled]

        # voice:false = chat client on the same server-managed conversation:
        # full markdown persona (no overlay), thinking on, normal budgets/model.
        run_id = uuid.uuid4().hex
        vbudget = _run_budget(
            owner or "_token", (vcfg.get("budget") or None) if req.voice else None)

        async def on_event(event: dict) -> None:
            await bus.publish(run_id, event)

        async def _go():
            # If this conversation is bound to a project, give the agent the
            # project context so its work centres there.
            msg = _augment_with_project(request, req.text, project_id) if project_id else req.text
            _wr = (PJ.files_root(projects_dir, owner, os.path.basename(project_id))
                   if project_id else _scratch_root(owner, conversation_id))
            result = await runtime.run(
                msg, think=not req.voice,
                extra_system=vcfg.get("persona") if req.voice else None,
                budget_overrides=vbudget,
                model=vcfg.get("model") if req.voice else None,
                tools=allow, run_id=run_id, on_event=on_event,
                confirm_provider=_DenyVoiceConfirm(), ask_provider=qprovider,
                history=_history_from_turns(turns),
                owner=owner, is_admin=bool(_user(request).get("is_admin")),
                work_root=(str(_wr) if _wr else None),
                project_id=project_id, scratch_key=conversation_id, stream=True,
                run_overrides={"recall_query": req.text})
            if owner is not None:   # persist the turn for continuity
                turns.append({"user_message": req.text, "answer": result.get("answer", ""),
                              "run_id": run_id, "status": result.get("status")})
                try:
                    chats.upsert(conversation_id, None, turns,
                                 owner=owner, project_id=project_id)
                except Exception:
                    pass
                # Keep files made this turn inside the project.
                if project_id:
                    try:
                        _sweep_outputs_into_project(owner, [run_id], project_id)
                    except Exception:
                        pass
            return result

        if req.stream:
            task = asyncio.create_task(_go())
            tasks[run_id] = task
            run_owner[run_id] = owner

            def _cleanup(_t: asyncio.Task) -> None:
                async def forget_later():
                    from web import server as _srv  # late: tests patch _FORGET_AFTER_S
                    await asyncio.sleep(_srv._FORGET_AFTER_S)
                    bus.forget(run_id); tasks.pop(run_id, None); run_owner.pop(run_id, None)
                spawn_background(forget_later(), name=f"bus-forget-{run_id[:8]}")
            task.add_done_callback(_cleanup)
            # app opens GET /api/stream/{run_id} (same Bearer token) for tokens
            return {"conversation_id": conversation_id, "run_id": run_id}

        run_owner[run_id] = owner
        try:
            result = await _go()
        finally:
            run_owner.pop(run_id, None)
            bus.forget(run_id)
        return {"conversation_id": conversation_id, "run_id": run_id,
                "text": result.get("answer", ""), "status": result.get("status")}

    @app.get("/api/stream/{run_id}")
    async def stream(run_id: str, request: Request, after: int = 0,
                     last_event_id: str | None = Header(default=None)):
        if not _can_access_run(request, run_id):
            raise HTTPException(status_code=404, detail="no such run")
        after = max(after, int(last_event_id) if last_event_id and last_event_id.isdigit() else 0)
        return _sse_run_events(bus, run_id, request, after)

    @app.post("/api/approve/{run_id}")
    async def approve(run_id: str, req: ApproveRequest, request: Request):
        if not _can_access_run(request, run_id):
            raise HTTPException(status_code=404, detail="no such run")
        ok = provider.resolve(run_id, req.confirmation_id, req.approved)
        if not ok:
            raise HTTPException(status_code=404, detail="no pending confirmation")
        return {"ok": True}

    @app.post("/api/answer/{run_id}")
    async def answer(run_id: str, req: AnswerRequest, request: Request):
        if not _can_access_run(request, run_id):
            raise HTTPException(status_code=404, detail="no such run")
        ok = qprovider.resolve(run_id, req.ask_id, {"answers": req.answers})
        if not ok:
            raise HTTPException(status_code=404, detail="no pending questions")
        return {"ok": True}

    @app.post("/api/cancel/{run_id}")
    async def cancel(run_id: str, request: Request):
        if not _can_access_run(request, run_id):
            raise HTTPException(status_code=404, detail="no such run")
        t = tasks.get(run_id)
        if t and not t.done():
            t.cancel()
            return {"ok": True, "cancelled": True}
        return {"ok": True, "cancelled": False}

    @app.get("/api/health")
    async def health():
        return {"ok": True, "version": __version__,
                "tools": len(runtime.registry.all())}

    # ---- tools (global admin-controlled enable/disable) ----
    @app.get("/api/tools")
    async def list_tools(request: Request):
        disabled = set(users.get_global_disabled_tools())
        out = []
        for t in sorted(runtime.registry.all(), key=lambda x: x.name):
            out.append({
                "name": t.name,
                "namespace": t.name.split(".")[0],
                "description": getattr(t, "description", "") or "",
                "private": bool(getattr(t, "private", False)),
                "requires_confirmation": bool(getattr(t, "requires_confirmation", False)),
                "parameters": getattr(t, "parameters", {}) or {},
                "enabled": t.name not in disabled,
            })
        owner = _owner(request)
        skills_map = _owner_skills(runtime, owner)
        skill_rows = [
            {"name": name, "description": str(meta.get("description") or ""),
             "origin": str(meta.get("origin") or "builtin")}
            for name, meta in sorted(skills_map.items())
        ]
        from runtime import paths as _paths
        from runtime import user_library as _ulib
        from tools.chain import engine as _chain_engine
        chain_rows = [
            {"name": c["name"], "description": str(c.get("description") or ""),
             "origin": str(c.get("origin") or "builtin"),
             "steps": int(c.get("steps") or 0)}
            for c in _chain_engine.list_chains(
                runtime.config, user_dir=_paths.user_chains_dir(owner))
            if "error" not in c
        ]
        return {
            "tools": out, "skills": skill_rows, "chains": chain_rows,
            "prompts": _ulib.list_prompts(owner),
            "personas": _ulib.list_personas(owner),
        }


# "create a project [called X]" spoken to the voice channel. Anchored so it
# only fires on a clear imperative, not when 'project' appears mid-sentence.
_CREATE_PROJECT_RE = re.compile(
    r"^\s*(?:jaynet[,.\s]+)?(?:please[,.\s]+)?"
    r"(?:create|make|start|set\s*up|save\s+(?:this|it|the\s+chat)\s+as)\s+"
    r"(?:a\s+|an\s+)?(?:new\s+)?project"
    r"(?:\s+(?:called|named|titled|for)\s+(?P<name>.+?))?\s*[.!]?\s*$",
    re.IGNORECASE)
