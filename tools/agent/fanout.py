"""agent.fanout — map/merge: run SEVERAL independent subtasks as parallel children.

The missing parallelization pattern: a task that decomposes into independent
pieces ("summarize each of these 5 files", "audit these 3 modules") currently
serializes in ONE context — every subtask's tool chatter piles into the same
conversation. This tool fans the pieces out as concurrent sub-agents (one
ctx.spawn each, all of spawn's guarantees: narrowed tools, parent ceilings,
confirmation routing) and returns every child's distilled report together, so
the brain merges from envelopes instead of transcripts.

Two honest caveats, inherited from agent.spawn's physics:
- Parallel SPEEDUP only exists across different backing models (brain on one
  card + specialist on another, or cloud children). Children on the same
  local brain share one GPU and run one at a time — the fan-out still buys
  context isolation, just not wall-clock.
- Every child spends against the PARENT's remaining budget: 8 children ×
  their sub-budgets is your ceiling, not 8 new ones.
"""

from __future__ import annotations

import asyncio
import math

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


async def _resolve_swarm_targets(
    ctx: ToolContext, plans: list[dict], n_tasks: int,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Dynamically size and place swarm replicas for `n_tasks` based on live
    free VRAM/RAM — never evicting the brain or any running model.

    Works seamlessly with ONE multi-GPU swarm preset (spawning 1, 2, ... N
    replicas dynamically on whichever GPUs have room) or multiple distinct
    swarm presets.
    """
    from tools.model.catalog import (
        launch_swarm_replica,
        live_swarm_replicas,
        plan_swarm_placements,
    )
    presets = ((ctx.config.get("models") or {}).get("presets") or {})
    exact_names: list[str] = []
    for p in plans:
        if p.get("mode") == "cloud" or p.get("allround") or p.get("brain"):
            continue
        pname = str(p.get("preset") or "")
        if pname and pname not in exact_names:
            exact_names.append(pname)
    if not exact_names:
        return [], []

    # 1. Discover already-running replicas across all swarm presets.
    live_by_preset: dict[str, list[dict]] = {}
    probe_results = await asyncio.gather(
        *(live_swarm_replicas(ctx.config, n) for n in exact_names))
    live_targets: list[tuple[str, str]] = []
    for pname, reps in zip(exact_names, probe_results, strict=True):
        live_by_preset[pname] = reps
        for r in reps:
            live_targets.append((str(r["target"]), pname))

    # 2. Compute how many replicas `n_tasks` actually needs.
    slots = _slots_per_replica(ctx.config, exact_names[0])
    needed = max(1, math.ceil(n_tasks / max(1, slots)))
    if len(live_targets) >= needed or not getattr(ctx, "is_admin", False):
        return live_targets, []

    # 3. Dynamically place and boot ONLY the deficit that fits in live VRAM/RAM.
    deficit = needed - len(live_targets)
    planned: list[tuple[dict, dict]] = []
    for pname in exact_names:
        if deficit <= 0:
            break
        pcfg = presets.get(pname) or {}
        if not pcfg or (pcfg.get("remote_host") or "").strip():
            continue
        live_idx = {int(r["idx"]) for r in live_by_preset.get(pname, [])}
        batch = await plan_swarm_placements(
            ctx, pname, pcfg,
            needed_replicas=len(live_idx) + deficit,
            live_indices=live_idx)
        for pl in batch:
            planned.append((pl, pcfg))
            deficit -= 1
            if deficit <= 0:
                break

    if not planned:
        return live_targets, []

    booted = await asyncio.gather(
        *(launch_swarm_replica(ctx, pl, pcfg) for pl, pcfg in planned))
    started: list[str] = []
    for item in booted:
        if not item:
            continue
        live_targets.append((str(item["target"]), str(item["preset"])))
        gpu_s = f"gpu{item['gpu']}" if item.get("gpu") else "cpu"
        started.append(f"{item['preset']}@{gpu_s}:{item['port']}")
    return live_targets, started


async def _co_resident_boot_strength(
    ctx: ToolContext, plans: list[dict],
) -> tuple[list[tuple[str, str]], list[str]]:
    """Auto-boot one stopped non-swarm preset ONLY when it fits alongside
    running models (zero evictions — never touches the brain)."""
    if not getattr(ctx, "is_admin", False):
        return [], []
    from tools.model.catalog import ModelUse, plan_eviction
    presets = ((ctx.config.get("models") or {}).get("presets") or {})
    for plan in plans:
        if plan.get("mode") != "swap" or plan.get("allround") or plan.get("brain"):
            continue
        pname = str(plan.get("preset") or "")
        pcfg = presets.get(pname) or {}
        if not pcfg or (pcfg.get("remote_host") or "").strip():
            continue
        if await plan_eviction(ctx, pcfg, include_brain=False):
            continue
        res = await ModelUse().execute({"preset": pname, "swap": False}, ctx)
        if res.status == "ok":
            tgt = str(plan.get("target") or plan.get("alias") or "")
            if tgt:
                return [(tgt, pname)], [pname]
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
    plans = await strength_plans(ctx.config, strength)
    # A top-ranked cloud worker can take the whole batch. Keep it out of
    # local replica placement and GPU probes.
    if plans and plans[0].get("mode") == "cloud":
        first = plans[0]
        return [(first["target"], first["preset"])], [], None
    if strength == _SWARM_STRENGTH:
        swarm_targets, started = await _resolve_swarm_targets(
            ctx, plans, n_tasks)
        if swarm_targets:
            return swarm_targets, started, None

    live_exact = [
        p for p in plans
        if p.get("mode") == "live" and not p.get("allround") and not p.get("brain")
    ]
    if not live_exact and strength != _SWARM_STRENGTH:
        booted, started = await _co_resident_boot_strength(ctx, plans)
        if booted:
            return booted, started, None

    model = await route_strength(ctx.config, strength)
    plan = next((p for p in plans
                 if p.get("mode") != "swap"
                 and p.get("alias") == model), None)
    if plan:
        return [(str(plan["target"]), str(plan.get("preset") or ""))], [], None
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
        "tool call (just call it). Pass `strength=\"swarm\"` to run truly in "
        "parallel across multi-slot / multi-GPU swarm worker replicas (auto-"
        "loaded alongside the brain when VRAM permits); single-slot local "
        "models still serialize on their GPU. All spend counts against your "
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
                                   "For non-swarm fan-outs, omit to inherit your "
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
                                   "model — the harness picks the live "
                                   "specialist carrying the tag. Ignored "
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
        fallbacks_by_target: dict[str, list[str]] = {}
        if strength:
            from tools.model.catalog import live_strength_fallbacks
            for tgt, pname in targets:
                if tgt and tgt not in fallbacks_by_target:
                    fallbacks_by_target[tgt] = await live_strength_fallbacks(
                        ctx.config, strength, tgt, primary_preset=pname)

        # Lean worker prompt when agent.worker_prompt is on and strength routing
        # targets specialized/swarm workers (keeps 1.7B swarm workers focused).
        worker_base = None
        if strength and bool((ctx.config.get("agent") or {}).get(
                "worker_prompt", False)):
            from runtime import worker_prompt as _worker_prompt
            worker_base = _worker_prompt.resolve(strength, ctx.config)

        base = (args.get("name") or "fanout").strip() or "fanout"
        child_tools = args.get("tools")
        if child_tools is None and strength == _SWARM_STRENGTH:
            # Small swarm workers (e.g. 1.7B sharing ctx across parallel slots)
            # do fast map-reduce reasoning/extraction — omit the 122-tool
            # schema dump (~32k tokens) unless the caller passes `tools=[...]`.
            child_tools = []

        per_budget = _fanout_per_child_budget(
            args.get("budget"), getattr(ctx, "budget", None), max(1, len(tasks)))

        async def one(i: int, task: str) -> dict:
            entry = {"task": task[:_TASK_PREVIEW], "name": f"{base}-{i + 1}"}
            tgt, _ = targets[i % len(targets)]
            fb = fallbacks_by_target.get(tgt or "", [])
            try:
                child = await ctx.spawn(
                    task,
                    tools=child_tools,
                    model=tgt,
                    name=entry["name"],
                    budget=per_budget or None,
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
            return ToolResult(status="error", result=result,
                              tool_name=self.name,
                              error="every child failed — see children[].error")
        # Partial failure is signal, not a tool error: the brain merges what
        # succeeded and sees per-child errors inline.
        return ToolResult(status="ok", tool_name=self.name, result=result)
