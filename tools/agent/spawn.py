"""Sub-agents — `agent.spawn`.

Delegate a self-contained subtask to a nested, bounded agent. The child runs its
own loop with its OWN context (its intermediate tool chatter never enters the
parent's conversation — only the distilled result returns), its own trace, and a
sub-budget carved from the parent's remaining allowance. Use it to keep the
parent's context lean on multi-step work, to give a subtask a narrower tool set,
or to run a subtask on a different model.

The heavy lifting (budget carve-out, depth cap, allowlist intersection,
confirmation routing back to the parent) lives in the loop's `ctx.spawn`; this
tool is a thin, well-described front door the brain can call.

Guarantees worth knowing:
- A child can only use tools the PARENT was already allowed — never an escalation.
- A child's confirmation-gated tool (fs.write, git.commit, …) still prompts the
  human, on the parent's stream.
- The child's spend counts against the parent's ceilings.
- Marked private: a sub-agent may have touched private tools, so its result
  can't be forwarded to a remote LLM unless the run allows private sharing.
- Cloud gate (audit S1): a child on a non-local `model` sends its WHOLE
  conversation off-box, so ctx.spawn applies the loop's llm.call gates to the
  destination alias — private-tainted run + no share_private needs the privacy
  approval (never auto-confirmed), otherwise confirmation.confirm_cloud_calls
  decides. Local aliases never gate.
"""

from __future__ import annotations

from runtime.research import partial_sources
from runtime.tool_base import Tool, ToolContext, ToolResult
from tools.llm.cloud_models import resolve_model_alias, valid_model_names


def _resolve_spawn_model(model: str, ctx: ToolContext) -> str | None:
    """Resolve a spawn target to a LiteLLM alias. The static alias map (shared
    with llm.call) wins first; otherwise accept the `litellm_alias` of a
    currently-running serve.start'd server — its call_hint already advertises
    `agent.spawn model='<alias>'`, so the name must resolve here. Returns None
    for unknown names (caller hard-errors)."""
    resolved = resolve_model_alias(model, ctx.config)
    if resolved is not None:
        return resolved
    from runtime import serving as S
    from tools.serve.lifecycle import _state_dir
    for s in S.list_servers(_state_dir(ctx)):
        alias = s.get("litellm_alias")
        if alias and alias == model and S.pid_alive(s.get("pid")):
            return alias
    return None


class AgentSpawn(Tool):
    name = "agent.spawn"
    description = (
        "Spawn a nested sub-agent for a self-contained subtask and get back only "
        "its final result (its intermediate steps stay out of your context). Give a "
        "complete, standalone `task` — the child sees none of this conversation. "
        "For coding or specialist-model work (anything needing code.run/code.patch "
        "or swapping in a stopped tagged specialist), use `specialist.delegate` "
        "instead — agent.spawn runs within YOUR own tool ceiling on an already-live "
        "model. Optionally restrict it to a `tools` subset (e.g. "
        "['web.search','web.fetch'] for a research child; can only narrow, never "
        "exceed, your own tools), run it on a different live `model` or capability "
        "`strength`, or cap its `budget`. Best for a single multi-step subtask "
        "(e.g. research-then-summarise) where the working detail shouldn't clutter "
        "the main thread. Overkill for a single tool call — just make that call "
        "yourself. For running SEVERAL independent subtasks in parallel and "
        "merging their results, use `agent.fanout` instead — agent.spawn is for "
        "one child at a time. If you must spawn multiple children, note that "
        "children on the default local model share one GPU and run one at a time, "
        "so parallel speedup needs different models (specialist/cloud); a brain "
        "child alongside a specialist child does overlap (two cards)."
    )
    private = True

    @property
    def parameters(self) -> dict:
        # Model enum built from the ACTIVE catalog (like llm.call), so the brain
        # picks a real alias instead of inventing one.
        models = valid_model_names(None)
        return {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": "Complete, standalone instruction for the sub-agent. "
                               "It has no access to this conversation, so include all "
                               "needed context and state what to return.",
            },
            "name": {
                "type": "string",
                "description": "Short label for traces/UI, e.g. 'research' or 'coder'.",
            },
            "tools": {
                "type": "array", "items": {"type": "string"},
                "description": "Restrict the child to these tool names (a subset of "
                               "your own). Omit for the strength default or inherited tools.",
            },
            "model": {
                "type": "string",
                "enum": models,
                "description": "Brain for the child. Must be one of the enum "
                               "values: a friendly alias (kimi, glm, gemini, qwen), "
                               "a litellm alias (glm-5.2, local-specialist, …), or "
                               "local-orchestrator (the default local brain). The "
                               "alias of a live serve.start'd model also works even "
                               "though it isn't listed. Omit to use the default "
                               "local brain. A CLOUD (non-local) brain sends the "
                               "child's whole conversation off-box: it requires "
                               "human approval, and is refused when this run holds "
                               "private tool results without 'share with cloud'.",
            },
            "strength": {
                "type": "string",
                "description": "Route the child by CAPABILITY TAG instead of an "
                               "explicit model ('research', 'writing', 'swarm', … "
                               "— the strength tags from your system prompt): the "
                               "harness picks an already-live preset carrying the "
                               "tag (does NOT swap in stopped specialists — for "
                               "coding or specialist swaps, use specialist.delegate). "
                               "Ignored when `model` is set.",
            },
            "budget": {
                "type": "object",
                "description": "Optional sub-budget caps (max_cost_usd, "
                               "max_iterations, max_total_tokens, max_wall_clock_s); "
                               "each is clamped to your remaining allowance. Default "
                               "max_iterations is small (config "
                               "agent.default_sub_iterations) — for multi-source "
                               "research/gathering tasks pass an explicit higher "
                               "cap (e.g. max_iterations: 24) so the child isn't "
                               "cut off mid-collection.",
            },
            "verify": {
                "description": "Ground-truth done-check. A command string (e.g. "
                               "'pytest -q' or 'ruff check .') or {command, protect, "
                               "max_checks}. The child is NOT done until this exits 0; "
                               "on failure it sees the output and keeps working. It may "
                               "not edit the test/check files to pass (they're hash-"
                               "guarded). Use whenever the subtask has a real check — "
                               "it's what makes the loop trustworthy.",
            },
            "resume_id": {
                "type": "string",
                "description": "Optional `child_id` from an earlier agent.spawn "
                               "result in this run to continue that sub-agent's "
                               "conversation with a follow-up `task` instead of "
                               "starting fresh.",
            },
        },
        "required": ["task"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        if ctx.spawn is None:
            return ToolResult(status="error", result=None,
                              error="sub-agents are not available in this runtime")
        task = (args.get("task") or "").strip()
        if not task:
            return ToolResult(status="error", result=None, error="task is required")
        # Normalize the model the same way llm.call does, so friendly aliases
        # ('glm' / 'gemini' / 'qwen') resolve to their litellm aliases here too
        # (the brain often reuses llm.call's short names); a live serve.start'd
        # alias also resolves. Unknown -> a helpful, actionable error.
        model = args.get("model")
        if model:
            resolved = _resolve_spawn_model(model, ctx)
            if resolved is None:
                return ToolResult(status="error", result=None,
                                  error=f"unknown model '{model}'. "
                                        f"valid: {', '.join(valid_model_names(ctx.config))}")
            model = resolved
        # Capability routing: strength="coding"/"security"/… asks the harness
        # for whatever LIVE specialist carries the tag — the brain names the
        # capability, the harness tracks which model currently provides it.
        strength = (args.get("strength") or "").strip()
        fallbacks = []
        if model is None and strength:
            from runtime.preset_store import slot_preset_name
            from tools.model.catalog import (
                live_slot,
                live_strength_fallbacks,
                preferred_brain,
                route_strength,
                strength_plans,
                strength_registry,
                tagged_presets,
            )
            model = await route_strength(ctx.config, strength)
            plan = next((p for p in await strength_plans(ctx.config, strength)
                         if p.get("mode") != "swap"
                         and p.get("alias") == model), None)
            if plan:
                model = plan["target"]
            if model:
                fallbacks = await live_strength_fallbacks(
                    ctx.config, strength, model,
                    primary_preset=(plan or {}).get("preset", ""))
            else:
                brain = preferred_brain(ctx.config)
                live = await live_slot(ctx.config, slot="brain")
                if brain and live and live.get("preset") == brain["preset"] \
                        and slot_preset_name(ctx.config, "brain") == brain["preset"]:
                    model = "local-orchestrator"
            if model is None:
                tagged = tagged_presets(ctx.config, strength)
                if tagged:
                    names = ", ".join(f"{t['preset']} (stopped)"
                                      for t in tagged)
                    return ToolResult(
                        status="error", result=None,
                        error=f"no live specialist tagged '{strength}' — "
                              f"{names}. Boot it with model.ensure first, or "
                              "pass an explicit model.")
                known = sorted(strength_registry(ctx.config))
                hint = (f"known tags: {', '.join(known)}" if known else
                        "no tags registered (models.strengths in runtime.yaml)")
                return ToolResult(
                    status="error", result=None,
                    error=f"no live specialist and no preset tagged "
                          f"'{strength}' — {hint}")
        from runtime.tool_base import role_sampling
        # Passed only when set — custom/plugin spawn wrappers with older
        # signatures must keep working when no role temperature applies.
        # §4b: the child's own preset profile.role_temperature wins for the
        # tags it pins (model-aware lookup, global table as fallback).
        _rs = dict(role_sampling(ctx.config, strength, model=model) or {})
        if model and fallbacks:
            _rs["fallbacks"] = [{model: fallbacks}]
        resume_id = (args.get("resume_id") or "").strip() or None
        from runtime import worker_prompt
        worker_base = None
        tools = args.get("tools")
        if strength and not resume_id:
            if (ctx.config.get("agent") or {}).get("worker_prompt", False):
                worker_base = worker_prompt.resolve(strength, ctx.config)
            if tools is None and strength in worker_prompt.DIRECT_TOOLS:
                tools = list(worker_prompt.DIRECT_TOOLS[strength])
        from runtime.tool_base import strategy_options
        child = await ctx.spawn(
            task,
            **strategy_options(ctx, strength),
            tools=tools,
            **({"base_system": worker_base} if worker_base else {}),
            model=model,
            name=args.get("name"),
            budget=args.get("budget"),
            verify=args.get("verify"),
            **({"sampling": _rs} if _rs else {}),
            **({"resume_id": resume_id} if resume_id else {}),
        )
        # Surface the child's distilled answer + just enough metadata to reason
        # about it. The child's full step-by-step lives in its own trace run.
        from runtime.tool_base import cutoff_child_answer
        answer, cutoff_hint = cutoff_child_answer(child)
        result = {
            "agent": args.get("name") or "sub-agent",
            "status": child.get("status"),
            "verified": child.get("verified"),          # True/False/None (no check)
            "files_changed": child.get("files_changed") or [],
            **partial_sources(child),
            **({"research_dir": child["research_dir"]} if child.get("research_dir") else {}),
            **({"private_tainted": True} if child.get("private_tainted") else {}),
            "answer": answer,
            "sub_run_id": child.get("run_id"),
            "budget": child.get("budget"),
        }
        if child.get("child_id"):
            result["child_id"] = child["child_id"]
        if cutoff_hint:
            result["hint"] = cutoff_hint
        if strength and model:
            result["routed"] = f"strength '{strength}' → {model}"
        if child.get("error"):
            result["error"] = child["error"]
        status = "ok" if child.get("status") == "ok" else "error"
        return ToolResult(status=status, result=result,
                          error=(None if status == "ok"
                                 else child.get("error") or child.get("status")))
