"""Sub-agent spawning (extracted from AgentRuntime.run(), audit #1 phase 2).

The run()-local `spawn` closure — child allowlist narrowing, sub-budget
carving against the parent's REMAINING allowance, nested confirm/ask
routing, the cloud spawn gate, child event forwarding and parent budget
reconciliation — as a per-run service. The loop builds one SpawnService and
hands `ctx.spawn = svc.spawn` to tools. The small public helpers it shares
with the slash-command path (_NestedConfirm/_NestedAsk/_child_progress_fwd)
and _child_budget live here; loop.py re-exports them for existing imports.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import cloud_gate, eval_privacy

log = logging.getLogger(__name__)
# Single-batch cloud approval for agent.fanout so N parallel workers on the
# same cloud model prompt once instead of opening N concurrent modals.
_BATCH_CLOUD_GRANT: ContextVar[dict | None] = ContextVar(
    "spawn_batch_cloud_grant", default=None)


def _child_budget(req: dict | None, db: dict | None, default_sub_iterations: int,
                  rem_cost: float, rem_tok: int, rem_wall: float) -> dict:
    """Assemble a spawned sub-agent's budget.

    Precedence per dimension: the spawn call's own `req` (budget arg) > config
    `db` (agent.default_budget) > the parent's REMAINING allowance (cost/tokens/
    wall) or `default_sub_iterations` (iterations). Cost/tokens/wall are clamped to
    the parent's remaining, so a child can never out-spend its parent; iterations
    are per-run and not clamped against the parent's remaining iterations.
    A remaining allowance of 0 means the parent's dimension is DISABLED — the
    child then defaults to disabled too and any explicit cap is NOT clamped
    against it (Budget.check reads a 0 ceiling as "no ceiling"). The spawn call
    site refuses to spawn at all when an ENABLED parent dimension is already
    exhausted, so a 0 reaching here only ever means "disabled", never "spent".
    """
    req = req or {}
    db = db or {}
    it = req.get("max_iterations", db.get("max_iterations", default_sub_iterations))
    wall = float(req.get("max_wall_clock_s", db.get("max_wall_clock_s", rem_wall)))
    if rem_wall:
        wall = rem_wall if wall <= 0 else min(wall, rem_wall)
    cost = float(req.get("max_cost_usd", db.get("max_cost_usd", rem_cost)))
    if rem_cost:
        cost = rem_cost if cost <= 0 else min(cost, rem_cost)
    tok = int(req.get("max_total_tokens", db.get("max_total_tokens", rem_tok)))
    if rem_tok:
        tok = rem_tok if tok <= 0 else min(tok, rem_tok)
    return {
        "max_cost_usd": cost,
        "max_total_tokens": tok,
        "max_iterations": int(it),
        "max_wall_clock_s": wall,
    }


def _narrow_share_private(parent: bool, requested: bool | None) -> bool:
    """A child may narrow but never widen the parent's privacy permission."""
    return bool(parent) and (parent if requested is None else bool(requested))


class _NestedConfirm:
    """Routes a sub-agent's confirmation request up to the parent run, so a
    child's confirmation-gated tool (e.g. fs.write) still prompts the human on
    the parent's live stream, against the parent's run_id."""

    def __init__(self, provider, parent_emit, parent_run_id: str):
        self._provider = provider
        self._emit = parent_emit
        self._run_id = parent_run_id

    async def confirm(self, run_id: str, name: str, args: dict, emit,
                      reason: str | None = None) -> bool:
        # Ignore the child's run_id/emit; use the parent's so the request and the
        # eventual /approve line up with what the UI is already listening to.
        return await self._provider.confirm(self._run_id, name, args, self._emit,
                                            reason=reason)


class _NestedAsk:
    """Routes a sub-agent's ask.user request up to the parent run, so a child's
    questions surface on the parent's live stream and resolve against the
    parent's run_id (the UI is only listening to the parent)."""

    def __init__(self, provider, parent_emit, parent_run_id: str):
        self._provider = provider
        self._emit = parent_emit
        self._run_id = parent_run_id

    async def ask(self, run_id: str, questions: list, emit):
        return await self._provider.ask(self._run_id, questions, self._emit)


def _child_progress_fwd(emit, on_todos=None, forward_todos=True):
    """Forward a spawned child's events to the parent's stream as compact
    progress lines (tool ✓/✗, commentary snippet, thinking, nested spawns).
    `emit` is an async (type, data) callable — the loop binds its own
    iteration, the slash path binds its run stream. A child's full-snapshot
    `todos` events are forwarded as-is when `forward_todos` (the ToDos panel
    shows the child's live progress); `on_todos`, when given, also syncs the
    parent's own TodoList state. The loop's spawn passes BOTH only for
    children meant to take over the parent's list (the architect's executor)
    — a plain sub-agent's internal list stays invisible so it can't silently
    replace the parent's plan (audit T3)."""
    async def _fwd(ev: dict) -> None:
        d = ev.get("data") or {}
        et = ev.get("type")
        if et == "tool_result":
            mark = "✓" if d.get("status") == "ok" else "✗"
            await emit("progress", {"label": f"↳ {d.get('tool', '?')} {mark}",
                                    "type": "tool",
                                    "ok": d.get("status") == "ok"})
        elif et == "model_turn":
            content = (d.get("content") or "").strip()
            if content:
                short = content[:150] + ("…" if len(content) > 150 else "")
                await emit("progress", {"label": f"↳ {short}", "type": "prose"})
        elif et == "model_start":
            await emit("progress", {"label": "↳ thinking…", "type": "thinking"})
        elif et == "subagent_start":
            await emit("progress", {"label": f"↳ spawn {d.get('name', 'sub-agent')}…",
                                    "type": "spawn"})
        elif et == "todos":
            if not forward_todos and on_todos is None:
                return                      # child's internal list: keep it invisible (audit T3)
            items = d.get("items") or []
            if on_todos is not None:
                try:
                    on_todos(items)
                except Exception:
                    log.exception("on_todos sync raised (continuing)")
            if forward_todos:
                await emit("todos", {"items": items})
        elif et == "progress":
            await emit("progress", d)           # bubble nested up
    return _fwd


_MAX_CHILD_SESSIONS = 16
_MAX_SESSION_HISTORY = 20


@dataclass
class SpawnService:
    """Per-run ctx.spawn provider. Holds the run plumbing the former closure
    captured; `spawn` is the verbatim extraction."""

    runtime: Any                  # AgentRuntime
    run_config: dict              # run-local config, including model restrictions
    rs: Any                       # RunState
    emit: Any
    depth: int
    max_depth: int
    brain_gate: bool
    agent_cfg: dict
    run_overrides: dict
    run_id: Any
    confirm_provider: Any
    ask_provider: Any
    share_private: bool           # the run's outer share_private
    auto_confirm: bool
    disabled_tools: Any
    work_root: Any
    extra_roots: Any
    run_tmp: Any
    project_id: Any
    owner: Any
    is_admin: bool
    think: bool
    parent_tool_ceiling: list[str] | None = None
    parent_ctx: Any = None
    # Reservation ledger for concurrent sub-agents (audit B1): prevents N
    # parallel children from each claiming 100% of the parent's remaining
    # token/cost ceiling before siblings finish.
    _budget_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _reserved_cost: float = field(default_factory=float, init=False, repr=False)
    _reserved_tokens: int = field(default_factory=int, init=False, repr=False)
    # Bounded in-memory child session store so a parent can resume/steer an
    # existing sub-agent by `child_id` without losing its prior turns.
    _sessions: dict[str, dict[str, Any]] = field(default_factory=dict, init=False, repr=False)

    def _lookup_session(self, resume_id: str | None) -> tuple[str | None, dict[str, Any] | None, dict | None]:
        rid = str(resume_id or "").strip()
        if not rid:
            return None, None, None
        sess = self._sessions.get(rid)
        if sess is None:
            known = ", ".join(self._sessions) or "none"
            return None, None, {
                "status": "error", "answer": "",
                "error": f"unknown resume_id '{rid}' (active sessions: {known})",
            }
        return rid, sess, None

    def session_info(self, resume_id: str | None) -> dict[str, Any] | None:
        """Read-only snapshot of a stored child session (e.g. for delegate
        worktree continuity before provisioning a new workspace)."""
        rid = str(resume_id or "").strip()
        if not rid:
            return None
        sess = self._sessions.get(rid)
        if sess is None:
            return None
        out = dict(sess)
        if isinstance(sess.get("meta"), dict):
            out["meta"] = dict(sess["meta"])
        return out

    def update_session_meta(self, child_id: str | None, **meta: Any) -> None:
        """Attach or update auxiliary metadata (such as retained worktree info)
        on an existing child session."""
        cid = str(child_id or "").strip()
        sess = self._sessions.get(cid)
        if sess is None:
            return
        cur = dict(sess.get("meta") or {})
        cur.update(meta)
        sess["meta"] = cur

    @staticmethod
    def _merge_session(
        sess: dict[str, Any] | None, *,
        model: str | None, tools: list[str] | None, name: str | None,
        work_root_path: str | None, base_system: str | None,
        vision: bool | None, tool_expansion: bool,
        tool_ceiling: list[str] | None,
    ) -> tuple[str | None, list[str] | None, str | None, str | None,
               str | None, bool | None, bool, list[str] | None]:
        if sess is None:
            return (model, tools, name, work_root_path, base_system,
                    vision, tool_expansion, tool_ceiling)
        model = model if model is not None else sess["model"]
        tools = tools if tools is not None else sess["tools"]
        name = name or sess["name"]
        work_root_path = work_root_path or sess["work_root"]
        base_system = base_system if base_system is not None else sess["base_system"]
        vision = vision if vision is not None else sess["vision"]
        if not tool_expansion and sess["tool_expansion"]:
            tool_expansion = True
            tool_ceiling = tool_ceiling if tool_ceiling is not None else sess["tool_ceiling"]
        return (model, tools, name, work_root_path, base_system,
                vision, tool_expansion, tool_ceiling)

    def _save_session(
        self, cid: str, *, prev_history: list[dict[str, Any]], task: str,
        child: dict, model: str | None, child_tools: list[str] | None,
        child_ceiling: list[str] | None, tool_expansion: bool,
        work_root: Any, name: str | None, base_system: str | None,
        vision: bool | None, child_share: bool, initial_taint: bool, strategy_strength=None,
    ) -> None:
        answer = str(child.get("answer") or "")
        hist = list(prev_history) + [
            {"role": "user", "content": task},
            {"role": "assistant", "content": answer},
        ]
        if len(hist) > _MAX_SESSION_HISTORY:
            hist = hist[-_MAX_SESSION_HISTORY:]
        prev_meta = (self._sessions.get(cid) or {}).get("meta")
        self._sessions[cid] = {
            "history": hist,
            "strategy_strength": strategy_strength,
            "model": model,
            "tools": list(child_tools) if child_tools is not None else None,
            "tool_ceiling": list(child_ceiling) if child_ceiling is not None else None,
            "tool_expansion": bool(tool_expansion),
            "work_root": work_root,
            "name": name,
            "base_system": base_system,
            "vision": vision,
            "share_private": bool(child_share),
            "private_tainted": bool(initial_taint or child.get("private_tainted")),
            "meta": dict(prev_meta) if isinstance(prev_meta, dict) else {},
        }
        while len(self._sessions) > _MAX_CHILD_SESSIONS:
            oldest = next(iter(self._sessions))
            self._sessions.pop(oldest, None)

    def _session_inputs(
        self, sess: dict[str, Any] | None, parent_taint: bool,
    ) -> tuple[list[dict[str, Any]] | None, bool]:
        if sess is None:
            return None, parent_taint
        return list(sess["history"]), (parent_taint or bool(sess.get("private_tainted")))

    def _finish_session(
        self, child: Any, resumed_cid: str | None, *,
        prev_history: list[dict[str, Any]] | None, **save_kw: Any,
    ) -> None:
        if not isinstance(child, dict):
            return
        cid = resumed_cid or uuid.uuid4().hex[:8]
        self._save_session(cid, prev_history=(prev_history or []),
                           child=child, **save_kw)
        child["child_id"] = cid

    async def _reserve_budget(
        self, pb, req: dict, *, research_swarm: bool = False,
    ) -> tuple[dict | None, float, int, dict | None]:
        """Atomically carve and reserve a sub-budget from remaining allowance."""
        db = {**(self.agent_cfg.get("default_budget") or {}),
              **(self.run_overrides.get("sub_budget") or {})}
        if research_swarm:
            limit = (self.run_config.get("eval") or {}).get("public_swarm_iterations", 32)
            db.setdefault("max_iterations", limit if type(limit) is int and limit > 0 else 32)
        async with self._budget_lock:
            rem_cost = max(0.0, pb.max_cost_usd - pb.cost_usd - self._reserved_cost)
            rem_tok = max(0, pb.max_total_tokens - pb.total_tokens - self._reserved_tokens)
            raw_wall = (pb.max_wall_clock_s - pb.elapsed_s) if pb.max_wall_clock_s else 0.0
            if pb.max_cost_usd and rem_cost <= 0:
                return None, 0.0, 0, {
                    "status": "error", "answer": "",
                    "error": f"parent cost budget is exhausted or reserved "
                             f"(${pb.cost_usd:.4f} spent + ${self._reserved_cost:.4f} reserved "
                             f"of ${pb.max_cost_usd:.4f}); refused"}
            if pb.max_total_tokens and rem_tok <= 0:
                return None, 0.0, 0, {
                    "status": "error", "answer": "",
                    "error": f"parent token budget is exhausted or reserved "
                             f"({pb.total_tokens} spent + {self._reserved_tokens} reserved "
                             f"of {pb.max_total_tokens}); refused"}
            if pb.max_wall_clock_s and raw_wall <= 0:
                return None, 0.0, 0, {
                    "status": "error", "answer": "",
                    "error": f"parent wall-clock budget is exhausted "
                             f"({pb.elapsed_s:.0f}s of {pb.max_wall_clock_s:.0f}s "
                             f"spent); a sub-agent would run with no time "
                             f"allowance — refused"}
            tree = getattr(self.parent_ctx, "run_tree", None)
            window = (pb.max_wall_clock_s or 0) * 0.2
            reserve = max(0, min(self.agent_cfg.get("child_reserve_s", 15), window))
            minimum = max(0, min(self.agent_cfg.get("child_min_remaining_s", 20), window))
            if pb.max_wall_clock_s and raw_wall <= reserve + minimum:
                return None, 0.0, 0, {"status": "error", "answer": "",
                                      "error": "Remaining time reserved for parent synthesis."}
            rem_wall = raw_wall - reserve if pb.max_wall_clock_s else 0.0
            child_overrides = _child_budget(
                req, db,
                self.agent_cfg.get("default_sub_iterations", 16),
                rem_cost, rem_tok, rem_wall)
            res_cost = float(child_overrides.get("max_cost_usd") or 0.0) if pb.max_cost_usd else 0.0
            res_tok = int(child_overrides.get("max_total_tokens") or 0) if pb.max_total_tokens else 0
            if tree and not tree.claim_child():
                return None, 0.0, 0, {"status": "error", "answer": "",
                                      "error": "Shared child budget exhausted. Synthesize existing findings."}
            self._reserved_cost += res_cost
            self._reserved_tokens += res_tok
            return child_overrides, res_cost, res_tok, None

    def _resolve_child_tools(
        self, tools: list[str] | None, tool_expansion: bool,
        tool_ceiling: list[str] | None,
    ) -> tuple[list[str] | None, list[str] | None, dict | None]:
        """Compute narrowed child tool list + expansion ceiling, or an error."""
        from runtime.loop import _BRAIN_GATED_CODE_TOOLS
        rs = self.rs
        child_tools = tools
        child_ceiling = None
        if tool_expansion:
            child_allowed = set(tool_ceiling or [])
            if self.parent_tool_ceiling is not None:
                parent_allowed = set(self.parent_tool_ceiling)
                if self.brain_gate:
                    parent_allowed |= _BRAIN_GATED_CODE_TOOLS
                child_allowed &= parent_allowed
            child_ceiling = sorted(child_allowed)
            child_tools = (
                child_ceiling if child_tools is None
                else [t for t in child_tools if t in child_allowed])
        elif rs.allowed is not None:
            child_allowed = set(rs.allowed)
            if self.brain_gate:
                child_allowed |= _BRAIN_GATED_CODE_TOOLS
            child_tools = (
                list(rs.allowed) if child_tools is None
                else [t for t in child_tools if t in child_allowed])
        if tools and not child_tools:
            permitted = child_ceiling if child_ceiling is not None else rs.allowed
            return None, None, {
                "status": "error", "answer": "",
                "error": f"none of the requested tools {tools} are "
                         f"permitted in this run — permitted: "
                         f"{', '.join(sorted(permitted or []))}"}
        return child_tools, child_ceiling, None

    def _resolve_child_work_root(
        self, work_root_path: str | None,
    ) -> tuple[str | None, dict | None]:
        """Validate optional per-child workspace override against run roots."""
        if not work_root_path:
            return self.work_root, None
        cand = Path(work_root_path).resolve()
        roots = [Path(r).resolve() for r in
                 ([self.work_root] if self.work_root else [])
                 + [str(r) for r in (self.extra_roots or [])]
                 + [str(self.run_tmp)]]
        if not any(cand == r or r in cand.parents for r in roots):
            return None, {
                "status": "error", "answer": "",
                "error": f"work_root_path {cand} is outside this "
                         "run's allowed roots — refused"}
        return str(cand), None

    async def spawn(self, task: str, *, tools: list[str] | None = None,
                    model: str | None = None, name: str | None = None,
                    budget: dict | None = None,
                    share_private: bool | None = None,
                    verify=None, todos_sync: bool = False,
                    work_root_path: str | None = None,
                    base_system: str | None = None,
                    sampling: dict | None = None,
                    vision: bool | None = None,
                    tool_expansion: bool = False,
                    tool_ceiling: list[str] | None = None,
                    resume_id: str | None = None, research_swarm: bool = False,
                    strategy_strength: str | None = None) -> dict:
        from runtime.preset_store import alias_allowed
        policy = eval_privacy.current()
        eff_model = model or getattr(self.runtime, "model", None)
        if policy and (not self.work_root or verify or resume_id
                       or (work_root_path and Path(work_root_path).resolve() != Path(self.work_root).resolve())
                       or not cloud_gate.is_local_alias(eff_model, self.run_config)):
            return {"status": "error", "answer": "",
                    "error": "Public research requires fresh local workers without commands"}
        resumed_cid, sess, sess_err = self._lookup_session(resume_id)
        if sess_err is not None:
            return sess_err
        (model, tools, name, work_root_path, base_system,
         vision, tool_expansion, tool_ceiling) = self._merge_session(
            sess, model=model, tools=tools, name=name,
            work_root_path=work_root_path, base_system=base_system,
            vision=vision, tool_expansion=tool_expansion,
            tool_ceiling=tool_ceiling)
        if refusal := cloud_gate.local_only_refusal(model, self.run_config):
            return {"status": "error", "answer": "", "error": refusal}
        if model and not alias_allowed(self.run_config, model):
            return {"status": "error", "answer": "",
                    "error": f"model '{model}' is not in this run's allowed_presets"}
        if vision is None and model:
            from runtime.preset_store import vision_for_alias
            vision = vision_for_alias(self.run_config, model)
        rs = self.rs
        emit = self.emit
        budget_obj = rs.budget
        if self.depth + 1 > self.max_depth:
            return {"status": "error", "answer": "",
                    "error": f"max sub-agent depth ({self.max_depth}) reached; "
                             "a sub-agent cannot spawn deeper here"}
        child_tools, child_ceiling, tools_err = self._resolve_child_tools(
            tools, tool_expansion, tool_ceiling)
        if tools_err is not None:
            return tools_err
        child_confirm = (_NestedConfirm(self.confirm_provider, emit, self.run_id)
                         if self.confirm_provider is not None else None)
        child_ask = (_NestedAsk(self.ask_provider, emit, self.run_id)
                     if self.ask_provider is not None else None)
        child_share = _narrow_share_private(self.share_private, share_private)
        gate_err = await self._check_cloud_gate(
            model, task, name, child_share, sess, emit)
        if gate_err is not None:
            return gate_err
        _child_wr, wr_err = self._resolve_child_work_root(work_root_path)
        if wr_err is not None:
            return wr_err
        # Carve and RESERVE a sub-budget clamped to the parent's REMAINING
        # unreserved allowance (audit B1). Parallel children cannot oversubscribe
        # the parent's cost or token ceilings; unused reservation is released
        # unconditionally in `finally` when the child returns, errors, or cancels.
        pb = budget_obj
        # Internal fanout routing decision. Never accepted from model-supplied budget fields.
        research_swarm = bool(policy and research_swarm)
        child_overrides, res_cost, res_tok, budget_err = await self._reserve_budget(
            pb, budget or {}, research_swarm=research_swarm)
        if budget_err is not None or child_overrides is None:
            return budget_err or {"status": "error", "answer": "", "error": "budget refused"}

        async def _release_reservation(child_res: dict | None = None) -> None:
            nonlocal res_cost, res_tok
            async with self._budget_lock:
                self._reserved_cost = max(0.0, self._reserved_cost - res_cost)
                self._reserved_tokens = max(0, self._reserved_tokens - res_tok)
                res_cost = 0.0
                res_tok = 0
                if isinstance(child_res, dict):
                    cs_ = child_res.get("budget", {})
                    ct_ = cs_.get("tokens", {})
                    budget_obj.cost_usd += cs_.get("cost_usd", 0.0)
                    budget_obj.tokens_prompt += ct_.get("prompt", 0)
                    budget_obj.tokens_completion += ct_.get("completion", 0)
                    budget_obj.tokens_cached += ct_.get("cached", 0)

        child = None
        invocation_id = uuid.uuid4().hex[:12]
        try:
            from .research import worker_task
            if policy:
                _child_wr = str(policy.worker_root(_child_wr))
            task = worker_task(task, eval_privacy.active_research(), name, child_tools, swarm=research_swarm)
            await emit("subagent_start", budget_obj.iterations, {
                "name": name or "sub-agent", "depth": self.depth + 1,
                "model": model or self.runtime.model, "tools": child_tools,
                "task": task[:500], "invocation_id": invocation_id,
            })
            async def _child_emit(t, d):
                await emit(t, budget_obj.iterations, d)

            def _sync_child_todos(items):
                rs.todo_list.replace(items)
            _child_progress = _child_progress_fwd(
                _child_emit,
                on_todos=_sync_child_todos if todos_sync else None,
                forward_todos=todos_sync)
            # Router controls are harness-generated, never user sampler overrides.
            # Keep them in a separate run-override channel so a request cannot
            # smuggle an allowlist-bypassing fallback chain through `sampling`.
            sampling = dict(sampling or {})
            router_controls = {k: sampling.pop(k) for k in
                               ("fallbacks", "disable_fallbacks") if k in sampling}
            # Keep sandbox boundaries and store/container redirections across the
            # child boundary. Without these, an eval child silently falls back to
            # the live memory/RAG/project stores instead of its per-case sandbox.
            child_run_overrides = {
                k: self.run_overrides[k] for k in ("tools_patch", "config_patch", "_strategy_level")
                if k in (self.run_overrides or {})}
            strategy_strength = strategy_strength or (sess or {}).get("strategy_strength")
            if strategy_strength:
                child_run_overrides["_strategy_strength"] = strategy_strength
            if research_swarm:
                child_run_overrides["_research_swarm"] = True
            if policy:
                router_controls = {"disable_fallbacks": True}
            if sampling or router_controls:
                child_run_overrides.update({
                    "sampling": sampling, "sampling_force": True,
                    **({"router_controls": router_controls}
                       if router_controls else {})})
            child_history, child_init_taint = self._session_inputs(
                sess, bool(rs.private_taint))
            child = await self.runtime.run(
                task, share_private=child_share, tools=child_tools,
                disabled_tools=self.disabled_tools,
                auto_confirm=self.auto_confirm, on_event=_child_progress,
                confirm_provider=child_confirm, ask_provider=child_ask, model=model,
                depth=self.depth + 1, budget_overrides=child_overrides,
                history=child_history,
                # Children run STREAMED so their model turns are covered by the
                # stall watchdog — the non-streaming path has only the coarse
                # total turn timeout, so a hung child backend would otherwise
                # sit for up to turn_timeout_s. The child's token events are
                # simply ignored by the _child_progress handler above.
                owner=self.owner, work_root=_child_wr,
                extra_roots=self.extra_roots,
                project_id=self.project_id,
                # Role policy inherits: a non-admin run's children stay non-admin.
                is_admin=self.is_admin,
                think=self.think, stream=True,
                verify=verify,
                # Worker mode (agent.worker_prompt via specialist.delegate):
                # swap the child's base prompt from the full gate prompt to
                # the lean worker prompt — None keeps the gate prompt.
                base_system=base_system,
                # Per-role sampling (agent.role_temperature): pinned onto the
                # child even when it runs on a specialist alias — the whole
                # point is to override that preset's server-side defaults for
                # this kind of work (execution cold, ideation warm).
                _run_tree=getattr(self.parent_ctx, "run_tree", None),
                run_overrides=child_run_overrides or None,
                # Per-run vision override (specialist.delegate looks up the
                # target slot's caps.vision): None = inherit the brain flag.
                vision=vision,
                initial_private_taint=child_init_taint,
                # tools.load may widen the child's initial focus only up to the
                # parent's permitted ceiling; direct caller-fixed runs stay fixed.
                tool_expansion=tool_expansion, tool_ceiling=child_ceiling,
            )
            if child and child.get("private_tainted"):
                rs.private_taint.add(max(0, len(rs.messages) - 1))
                if self.parent_ctx is not None:
                    self.parent_ctx.private_taint = True
            self._finish_session(
                child, resumed_cid,
                prev_history=child_history, task=task,
                model=model, child_tools=child_tools,
                child_ceiling=child_ceiling, tool_expansion=tool_expansion,
                work_root=_child_wr, name=name, base_system=base_system,
                vision=vision, child_share=child_share,
                initial_taint=child_init_taint, strategy_strength=strategy_strength,
            )
        finally:
            if tree := getattr(self.parent_ctx, "run_tree", None):
                tree.active -= 1
            await _release_reservation(child)
        cs = child.get("budget", {}) if isinstance(child, dict) else {}
        await emit("subagent_finish", budget_obj.iterations, {
            "name": name or "sub-agent", "depth": self.depth + 1,
            "status": child.get("status"), "sub_run_id": child.get("run_id"),
            "budget": cs, "invocation_id": invocation_id,
        })
        # The web /cancel cancels THIS task once per run. If it landed while
        # the child ran, the child's own CancelledError handler swallowed it
        # and returned a normal "cancelled" dict — the request is still
        # pending on this task, so re-raise or the parent would keep looping,
        # unaware it was cancelled. (Reconciliation above still ran.)
        cur = asyncio.current_task()
        if cur is not None and cur.cancelling() > 0:
            raise asyncio.CancelledError
        if policy:
            assert _child_wr is not None
            child["research_dir"] = Path(_child_wr).name
        return child

    async def _check_cloud_gate(self, model: str | None, task: str,
                                name: str | None, child_share: bool,
                                sess: dict | None, emit) -> dict | None:
        tainted = bool(self.rs.private_taint or (sess and sess.get("private_tainted")))
        gate = cloud_gate.spawn_gate(model, self.run_config,
                                     private_taint=tainted,
                                     share_private=child_share)
        if not gate:
            return None
        grant = _BATCH_CLOUD_GRANT.get()
        if (grant and grant.get("svc") is self and grant.get("model") == model
                and grant.get("remaining", 0) > 0
                and (not tainted or grant.get("privacy_ok"))):
            grant["remaining"] -= 1
            return None
        gate_args = {"task": task[:500], "model": model,
                     "name": name or "sub-agent"}
        if gate == "privacy":
            ok = await self.runtime._confirm_privacy(
                "agent.spawn", gate_args, self.run_id, emit,
                self.confirm_provider, config=self.run_config)
            if not ok:
                return {"status": "error", "answer": "",
                        "error": f"blocked by privacy: the conversation contains "
                                 f"private tool results and spawning a sub-agent "
                                 f"on cloud model '{model}' was not approved. Use "
                                 f"a local model instead, or ask the user to "
                                 f"enable 'share with cloud' for this run."}
            return None
        ok = await self.runtime._confirm(
            "agent.spawn", gate_args, self.run_id, self.auto_confirm,
            emit, self.confirm_provider, config=self.run_config)
        if not ok:
            return {"status": "error", "answer": "",
                    "error": f"declined: human did not approve spawning a "
                             f"sub-agent on cloud model '{model}'"}
        return None

    @asynccontextmanager
    async def cloud_batch_approval(self, model: str, count: int,
                                   task_preview: str):
        """Approve a parallel fan-out batch on one cloud model with a single
        prompt instead of N concurrent modals. Yields None if approved/not
        needed, or an error string if declined/blocked."""
        tainted = bool(self.rs.private_taint)
        gate = cloud_gate.spawn_gate(model, self.run_config,
                                     private_taint=tainted,
                                     share_private=self.share_private)
        if not gate:
            yield None
            return
        gate_args = {"task": task_preview[:500], "model": model,
                     "name": f"fanout ({count} workers)"}
        if gate == "privacy":
            ok = await self.runtime._confirm_privacy(
                "agent.fanout", gate_args, self.run_id, self.emit,
                self.confirm_provider, config=self.run_config)
            if not ok:
                yield (f"blocked by privacy: the conversation contains private "
                       f"tool results and spawning {count} workers on cloud "
                       f"model '{model}' was not approved.")
                return
        else:
            ok = await self.runtime._confirm(
                "agent.fanout", gate_args, self.run_id, self.auto_confirm,
                self.emit, self.confirm_provider, config=self.run_config)
            if not ok:
                yield (f"declined: human did not approve spawning {count} "
                       f"workers on cloud model '{model}'")
                return
        token = _BATCH_CLOUD_GRANT.set({
            "svc": self, "model": model, "remaining": count,
            "privacy_ok": gate == "privacy",
        })
        try:
            yield None
        finally:
            _BATCH_CLOUD_GRANT.reset(token)
