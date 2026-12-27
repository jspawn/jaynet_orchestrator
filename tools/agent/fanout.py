"""agent.fanout — map/merge: run SEVERAL independent subtasks as parallel children.

The missing parallelization pattern: a task that decomposes into independent
pieces ("summarize each of these 5 files", "audit these 3 modules") currently
serializes in ONE context — every subtask's tool chatter piles into the same
conversation. This tool fans the pieces out as concurrent sub-agents (one
ctx.spawn each, all of spawn's guarantees: narrowed tools, parent ceilings,
confirmation routing) and returns every child's distilled report together, so
the brain merges from envelopes instead of transcripts.

Two honest caveats, inherited from agent.spawn's physics:
- A concurrent backend can batch independent contexts on the same loaded
  brain. Single-slot servers still serialize inference.
- Every child spends against the PARENT's remaining budget: 8 children ×
  their sub-budgets is your ceiling, not 8 new ones.
"""

from __future__ import annotations

import asyncio
import math

from runtime.research import partial_sources
from runtime.tool_base import Tool, ToolContext, ToolResult
from tools.agent.spawn import _resolve_spawn_model
from tools.llm.cloud_models import valid_model_names

_MAX_TASKS = 32
_TASK_PREVIEW = 120       # chars of each task echoed back in the result
_SWARM_STRENGTH = "swarm"
_DEFAULT_SWARM_SLOTS = 4


def _slots_per_replica(config: dict, preset_name: str) -> int:
    """Concurrent request slots one replica of `preset_name` handles."""
    from runtime.preset_store import profile_for
    prof = profile_for(config, f"local-preset-{preset_name}")
    raw = prof.get("concurrency")
    if isinstance(raw, int) and raw > 0:
        return raw
    presets = ((config.get("models") or {}).get("presets") or {})
    alias = str((presets.get(preset_name) or {}).get("alias") or "")
    conc = ((config.get("orchestrator") or {}).get("local_concurrency") or {})
    raw = conc.get(alias)
    if isinstance(raw, int) and raw > 0:
        return raw
    return _DEFAULT_SWARM_SLOTS


async def _swarm_plans(config, *, public=False):
    """Include only the assigned local brain. Never start another copy of it."""
    from runtime.preset_store import internal_preset_alias, preset_allowed, slot_preset_name
    from tools.model.catalog import strength_plans
    plans = await strength_plans(config, _SWARM_STRENGTH)
    models = config.get("models") or {}
    presets = models.get("presets") or {}
    name = slot_preset_name(config, "brain")
    p = presets.get(name) or {}
    prefer = public and (config.get("eval") or {}).get("public_prefer_brain_swarm") is True
    if (not name or p.get("alias") != "local-orchestrator" or p.get("archived")
            or not str(p.get("served_id") or "").strip() or p.get("remote_host") or not preset_allowed(config, name)
            or not (prefer or _SWARM_STRENGTH in (p.get("strengths") or []))):
        return plans
    shared = dict(mode="shared", preset=name, target=internal_preset_alias(name))
    if prefer:
        return [shared, *plans]
    order = dict.fromkeys([*(models.get("routing_order") or []), *presets])
    rank = {key: i for i, key in enumerate(order)}
    i = next((i for i, plan in enumerate(plans)
              if plan.get("allround") or rank.get(plan["preset"], len(rank)) > rank[name]), len(plans))
    return [*plans[:i], shared, *plans[i:]]


def _assign_research(ctx, tasks, child_tools):
    plan = getattr(ctx.run_tree, "discovery", None)
    if (not plan or plan.disabled or ctx.private_taint or ctx.run_depth or not child_tools
            or not set(child_tools).intersection(_PUBLIC_WEB)):
        return tasks
    return [plan.assign(task) for task in tasks]


async def _limited_spawn(spawn, gate, *args, **kwargs):
    if gate is None:
        return await spawn(*args, **kwargs)
    async with gate:
        return await spawn(*args, **kwargs)


def _shared_gate(config, strength, targets):
    from runtime.preset_store import slot_preset_name
    brain = slot_preset_name(config, "brain")
    if brain and strength == _SWARM_STRENGTH and targets[0][1] == brain:
        return asyncio.Semaphore(_slots_per_replica(config, brain))
    return None


async def _resolve_swarm_targets(
    ctx: ToolContext, plan: dict, n_tasks: int,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Scale replicas of one ranked preset without displacing the brain."""
    from tools.model.catalog import (
        launch_swarm_replica,
        live_swarm_replicas,
        plan_swarm_placements,
    )
    name = plan["preset"]
    pcfg = ((ctx.config.get("models") or {}).get("presets") or {}).get(name) or {}
    if (pcfg.get("remote_host") or "").strip():
        return [], []
    reps = await live_swarm_replicas(ctx.config, name)
    targets = [(str(r["target"]), name) for r in reps]
    slots = _slots_per_replica(ctx.config, name)
    needed = max(1, math.ceil(n_tasks / max(1, slots)))
    if plan["mode"] == "shared" or len(targets) >= needed or not pcfg or not getattr(ctx, "is_admin", False):
        return targets, []
    placements = await plan_swarm_placements(
        ctx, name, pcfg, needed_replicas=needed,
        live_indices={int(r["idx"]) for r in reps})
    started = []
    booted = await asyncio.gather(
        *(launch_swarm_replica(ctx, pl, pcfg) for pl in placements))
    for item in booted:
        if not item:
            continue
        targets.append((str(item["target"]), name))
        gpu_s = f"gpu{item['gpu']}" if item.get("gpu") else "cpu"
        started.append(f"{name}@{gpu_s}:{item['port']}")
    return targets, started


async def _co_resident_boot_strength(
    ctx: ToolContext, plan: dict,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Try one ranked candidate. Fan-out has no eviction/restore lifecycle."""
    if not getattr(ctx, "is_admin", False):
        return [], []
    from tools.model.catalog import ModelUse, plan_eviction
    presets = ((ctx.config.get("models") or {}).get("presets") or {})
    name = plan["preset"]
    pcfg = presets.get(name) or {}
    if not pcfg or (pcfg.get("remote_host") or "").strip():
        return [], []
    # Include the brain in the conflict *check* and refuse any eviction.
    if await plan_eviction(ctx, pcfg, include_brain=True):
        return [], []
    res = await ModelUse().execute({"preset": name, "swap": False}, ctx)
    if res.status == "ok":
        return [(plan["target"], name)], [name]
    return [], []


async def _resolve_strength_targets(
    ctx: ToolContext, strength: str, n_tasks: int = 1,
) -> tuple[list[tuple[str, str]], list[str], str | None]:
    """Resolve `strength` to `[(model_target, primary_preset), ...]`.

    For `strength == "swarm"`, dynamically scales and spreads replicas across
    eligible GPUs/RAM based on `n_tasks` and live headroom without evicting the
    brain. For other strengths, preserves single-primary priority order.
    """
    from runtime.preset_store import slot_preset_name
    from tools.model.catalog import (
        live_slot,
        preferred_brain,
        route_strength,
        strength_plans,
    )
    plans = (await _swarm_plans(ctx.config) if strength == _SWARM_STRENGTH
             else await strength_plans(ctx.config, strength))
    # Placement is a feasibility check within the quality order. Neither
    # spare capacity nor an already-running lower tier buys priority.
    for plan in plans:
        mode = plan["mode"]
        if strength == _SWARM_STRENGTH and mode in ("swap", "live", "shared") and not plan.get("allround"):
            targets, started = await _resolve_swarm_targets(ctx, plan, n_tasks)
            if targets:
                return targets, started, None
        if mode == "shared":
            continue
        if mode != "swap":
            return [(plan["target"], plan["preset"])], [], None
        if strength != _SWARM_STRENGTH and not plan.get("allround"):
            targets, started = await _co_resident_boot_strength(ctx, plan)
            if targets:
                return targets, started, None

    if not plans:
        # Legacy live-only routing extensions have no catalog identity.
        model = await route_strength(ctx.config, strength)
        if model:
            return [(model, "")], [], None
    brain = preferred_brain(ctx.config)
    live = await live_slot(ctx.config, slot="brain")
    if (brain and live and live.get("preset") == brain["preset"]
            and slot_preset_name(ctx.config, "brain") == brain["preset"]):
        return [("local-orchestrator", str(brain["preset"]))], [], None
    return [], [], (
        f"no live specialist tagged '{strength}' — boot it with model.ensure "
        "first (or ensure enough free VRAM for co-resident launch), or pass "
        "an explicit model"
    )


def _fanout_per_child_budget(args_budget: dict | None, pb, n_tasks: int) -> dict:
    """Evenly slice remaining parent token/cost caps across N parallel workers."""
    per_budget = dict(args_budget or {})
    if pb is None or n_tasks <= 1:
        return per_budget
    if pb.max_total_tokens and "max_total_tokens" not in per_budget:
        rem_t = max(0, pb.max_total_tokens - pb.total_tokens)
        if rem_t >= n_tasks:
            per_budget["max_total_tokens"] = rem_t // n_tasks
    if pb.max_cost_usd and "max_cost_usd" not in per_budget:
        rem_c = max(0.0, pb.max_cost_usd - pb.cost_usd)
        if rem_c > 0:
            per_budget["max_cost_usd"] = rem_c / n_tasks
    return per_budget


_PUBLIC_WEB = ("web.search", "web.fetch", "web.request", "web.extract")
_PUBLIC_WORKER_TOOLS = (*_PUBLIC_WEB, "fs.read", "fs.list", "fs.write")


async def _public_replicas(ctx, policy, name, preset, count, started):
    """At most one harness-managed launch batch. No slot swaps or elevated worker tools."""
    from runtime.preset_store import preset_allowed
    from tools.model.catalog import launch_swarm_replica, live_swarm_replicas, plan_swarm_placements

    if not preset_allowed(ctx.config, name) or preset.get("archived"):
        return []
    replicas = await live_swarm_replicas(ctx.config, name)
    if (not policy.swarm_pending or ctx.run_depth or policy.first or policy.blocked
            or ctx.private_taint or preset.get("alias") != "local-swarm"
            or not preset.get("preset") or not policy.confined(ctx)):
        return replicas
    needed = math.ceil(count / max(1, _slots_per_replica(ctx.config, name)))
    if len(replicas) >= needed:
        return replicas
    placements = await plan_swarm_placements(
        ctx, name, preset, needed_replicas=needed,
        live_indices={int(r["idx"]) for r in replicas})
    if not placements or not policy.swarm_pending:
        return replicas
    policy.swarm_pending = False
    outcomes = await asyncio.gather(
        *(launch_swarm_replica(ctx, placement, preset) for placement in placements),
        return_exceptions=True)
    started.extend(item["target"] for item in outcomes if isinstance(item, dict))
    # ServeStart can report success while still loading. Only route to a
    # matching served identity, even if that leaves us with the default brain.
    return await live_swarm_replicas(ctx.config, name)


async def _research_batch(ctx, args, count, strength, started=None):
    """Select verified local replicas for independent public searches."""
    from runtime import eval_privacy
    policy = eval_privacy.current()
    tools = args.get("tools")
    if not policy or count < 2 or args.get("model") or strength not in ("", _SWARM_STRENGTH):
        return [], tools
    if tools is None:
        tools = [t for t in _PUBLIC_WORKER_TOOLS if t in policy.allowed]
    if (not isinstance(tools, list) or not all(isinstance(t, str) for t in tools)
            or not set(_PUBLIC_WEB).intersection(tools, policy.allowed)
            or not set(tools).issubset(_PUBLIC_WORKER_TOOLS)):
        return [], args.get("tools")
    try:
        plans = await _swarm_plans(ctx.config, public=True)
    except (OSError, TimeoutError):
        return [], tools
    for plan in plans:
        if plan.get("allround") or plan["mode"] not in ("live", "swap", "shared"):
            continue
        name = plan["preset"]
        preset = ctx.config.get("models", {}).get("presets", {}).get(name, {})
        if not preset or preset.get("remote_host"):
            continue
        try:
            replicas = await _public_replicas(
                ctx, policy, name, preset, count, started if started is not None else [])
        except (OSError, TimeoutError):
            continue
        if replicas:
            return [(r["target"], name) for r in replicas], tools
    return [], tools


async def _fallbacks(ctx, strength, targets):
    from runtime import eval_privacy
    from tools.model.catalog import live_strength_fallbacks
    chains = {}
    if strength and not eval_privacy.current():
        for target, preset in targets:
            if target and target not in chains:
                chains[target] = await live_strength_fallbacks(
                    ctx.config, strength, target, primary_preset=preset)
    return chains


def _failure_reason(child):
    if child.get("private_tainted"):
        return "private"
    status = child.get("status")
    return status if status in {"stuck", "unverified", "budget_exceeded", "cancelled"} else "error"


class AgentFanout(Tool):
    name = "agent.fanout"
    description = (
        "Map/merge: run SEVERAL independent subtasks as parallel sub-agents "
        "and get all their distilled results back together (each child's "
        "working transcript stays in ITS context, never yours). Pass `tasks` "
        "as complete, standalone instructions — children see none of this "
        "conversation. All children share one `tools` subset / `model` / "
        "`strength` routing (same rules as agent.spawn). You merge the "
        "returned reports — that's the reduce step. Use when a task splits "
        "into independent pieces (summarize/audit/extract/transform N things, "
        "or best-of-N); overkill for one subtask (use agent.spawn) or one "
        "tool call (just call it). Pass `strength=\"swarm\"` for parallel work "
        "on a swarm-enabled brain or dedicated replicas. Single-slot servers "
        "serialize inference. All spend counts against your "
        "own budget ceilings."
    )
    private = True

    @property
    def parameters(self) -> dict:
        models = valid_model_names(None)
        return {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array", "items": {"type": "string"},
                    "description": f"Independent subtasks, each a complete, "
                                   f"standalone instruction (max {_MAX_TASKS}). "
                                   "Use plain strings, e.g. [\"Check source\", \"Verify date\"]. "
                                   "State per task what to return.",
                },
                "name": {
                    "type": "string",
                    "description": "Label prefix for traces/UI (children become "
                                   "'<name>-1', '<name>-2', …). Default 'fanout'.",
                },
                "tools": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Restrict EVERY child to these tool names "
                                   "(a subset of your own). For strength='swarm', "
                                   "omit for fast tool-free reasoning/map workers "
                                   "(defaults to []); pass specific tools only "
                                   "when workers must read files or call APIs. "
                                   "Other strengths use their defaults or inherit your "
                                   "tools.",
                },
                "model": {
                    "type": "string",
                    "enum": models,
                    "description": "Brain for ALL children (same alias rules "
                                   "as agent.spawn; a live serve.start'd "
                                   "alias also works). Omit for the default "
                                   "local brain. A cloud model sends every "
                                   "child's conversation off-box — same "
                                   "approval/privacy gates as agent.spawn.",
                },
                "strength": {
                    "type": "string",
                    "description": "Route all children by capability tag "
                                   "('coding', …) instead of an explicit "
                                   "model. Pick the first feasible preset in catalog "
                                   "priority order without displacing the brain. Ignored "
                                   "when `model` is set.",
                },
                "budget": {
                    "type": "object",
                    "description": "Per-child sub-budget caps (max_cost_usd, "
                                   "max_iterations, max_total_tokens, "
                                   "max_wall_clock_s); each clamped to your "
                                   "remaining allowance.",
                },
            },
            "required": ["tasks"],
        }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        if ctx.spawn is None:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error="sub-agents are not available in this runtime")
        raw_tasks = args.get("tasks")
        if not isinstance(raw_tasks, list) or not raw_tasks:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error="tasks must be a non-empty array of strings")
        tasks = [str(t).strip() for t in raw_tasks]
        tasks = [t for t in tasks if t]
        if not tasks:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error="every task was empty")
        if len(tasks) > _MAX_TASKS:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error=f"too many tasks ({len(tasks)}) — "
                                    f"fan out at most {_MAX_TASKS} children; "
                                    "batch the rest in a second call")

        # Model/strength resolution mirrors agent.spawn (friendly aliases,
        # live serve aliases, strength-tag routing) plus multi-replica round-
        # robin and co-resident auto-boot for `strength="swarm"`.
        model = args.get("model")
        targets: list[tuple[str | None, str]] = []
        started: list[str] = []
        if model:
            resolved = _resolve_spawn_model(model, ctx)
            if resolved is None:
                return ToolResult(status="error", result=None,
                                  tool_name=self.name,
                                  error=f"unknown model '{model}'. valid: "
                                        f"{', '.join(valid_model_names(ctx.config))}")
            targets = [(resolved, "")]
        strength = (args.get("strength") or "").strip()
        swarm, child_tools = await _research_batch(ctx, args, len(tasks), strength, started)
        if swarm:
            targets, strength = swarm, _SWARM_STRENGTH
        if not targets and strength:
            resolved_targets, started, err = await _resolve_strength_targets(
                ctx, strength, n_tasks=len(tasks))
            if err:
                return ToolResult(status="error", result=None,
                                  tool_name=self.name, error=err)
            targets = [(m, p) for m, p in resolved_targets]
        if not targets:
            targets = [(None, "")]

        # Per-target fallback chains (verified live & payload-compatible).
        fallbacks_by_target = await _fallbacks(ctx, strength, targets)

        # Lean worker prompt when agent.worker_prompt is on and strength routing
        # targets specialized/swarm workers (keeps 1.7B swarm workers focused).
        from runtime import worker_prompt
        worker_base = None
        if strength and (ctx.config.get("agent") or {}).get("worker_prompt", False):
            worker_base = worker_prompt.resolve(strength, ctx.config)

        base = (args.get("name") or "fanout").strip() or "fanout"
        if child_tools is None and strength in worker_prompt.DIRECT_TOOLS:
            child_tools = list(worker_prompt.DIRECT_TOOLS[strength])

        per_budget = _fanout_per_child_budget(
            args.get("budget"), getattr(ctx, "budget", None), max(1, len(tasks)))

        tasks = _assign_research(ctx, tasks, child_tools)
        gate = _shared_gate(ctx.config, strength, targets)

        async def one(i: int, task: str) -> dict:
            entry: dict = {"task": task[:_TASK_PREVIEW], "name": f"{base}-{i + 1}"}
            tgt, _ = targets[i % len(targets)]
            fb = fallbacks_by_target.get(tgt or "", [])
            try:
                from runtime.tool_base import strategy_options
                child = await _limited_spawn(
                    ctx.spawn, gate, task,
                    **strategy_options(ctx, strength),
                    tools=child_tools,
                    model=tgt,
                    name=entry["name"],
                    budget=per_budget or None,
                    **({"research_swarm": True} if swarm else {}),
                    **({"base_system": worker_base} if worker_base else {}),
                    **({"sampling": {"fallbacks": [{tgt: fb}]}}
                       if tgt and fb else {}),
                )
            except Exception as e:
                entry.update(status="error",
                             error=f"{type(e).__name__}: {e}")
                return entry
            entry.update(status=child.get("status"),
                         answer=child.get("answer"),
                         files_changed=child.get("files_changed") or [],
                         sub_run_id=child.get("run_id"))
            if child.get("research_dir") and child.get("status") != "ok":
                # Mixed batches serialize children too. Never promote unfinished model text.
                entry["answer"] = None
                entry.update(partial_sources(child))
            if child.get("private_tainted"):
                entry["private_tainted"] = True
            if child.get("research_dir"):
                entry["research_dir"] = child["research_dir"]
            if child.get("error"):
                entry["error"] = child["error"]
            return entry

        from runtime import cloud_gate
        svc = getattr(ctx.spawn, "__self__", None)
        batch_cloud = (
            targets[0][0]
            if len(tasks) > 1 and len(targets) == 1 and targets[0][0]
            and not cloud_gate.is_local_alias(targets[0][0], ctx.config)
            and svc is not None and hasattr(svc, "cloud_batch_approval")
            else None
        )
        if batch_cloud and svc is not None:
            preview = "; ".join(t[:120] for t in tasks[:3])
            async with svc.cloud_batch_approval(
                    batch_cloud, len(tasks), preview) as batch_err:
                if batch_err:
                    return ToolResult(status="error", result=None,
                                      tool_name=self.name, error=batch_err)
                children = await asyncio.gather(*[one(i, t)
                                                  for i, t in enumerate(tasks)])
        else:
            children = await asyncio.gather(*[one(i, t)
                                              for i, t in enumerate(tasks)])
        ok = sum(1 for c in children if c.get("status") == "ok")
        failed = len(children) - ok
        unique_models = [m for m, _ in targets if m]
        primary_model = unique_models[0] if unique_models else None
        result = {
            "children": children,
            "succeeded": ok,
            "failed": failed,
            "model": primary_model or "(default brain)",
        }
        if len(unique_models) > 1:
            result["models"] = unique_models
        if started:
            result["started"] = started
        if strength and unique_models:
            routed_str = ", ".join(unique_models)
            result["routed"] = f"strength '{strength}' → {routed_str}"
        if failed == len(children):
            # Error messages alone reach the model. Keep arbitrary child errors out.
            reasons = ", ".join(_failure_reason(c) for c in children)
            return ToolResult(status="error", result=result, tool_name=self.name,
                              error=f"every child failed (in task order: {reasons}). "
                                    "Try a narrower task or check the source directly.")
        # Partial failure is signal, not a tool error: the brain merges what
        # succeeded and sees per-child errors inline.
        return ToolResult(status="ok", tool_name=self.name, result=result)
