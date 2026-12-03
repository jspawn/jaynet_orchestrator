"""Cache-only construction for the web chat's Turn-1 pre-warm request.

The real run still owns request-specific messages, history, tools and guards.
This module reproduces only its static system/tool prefix; no chat, trace or
budget state is created.
"""

from __future__ import annotations

import hashlib
import json


async def prepare_turn(runtime, *, model: str, think: bool,
                       requested: list[str] | None, is_admin: bool,
                       disabled: set[str], force_tools: list[str] | None = None,
                       architect_threshold: int | None = None,
                       chat_mode: bool = False,
                       owner: str | None = None,
                       user_instructions: dict | None = None,
                       project_instructions: str | None = None,
                       timezone: str | None = None,
                       ) -> tuple[list[dict], list[dict]]:
    """Build the same initial system prompt and schemas as an empty chat run."""
    from runtime import brain_overlays
    from runtime.loop import (
        _admin_only_patterns,
        _brain_code_gate,
        _brain_dispatch_active,
        _brain_gate_active,
        _maybe_brain_gate_schema_notes,
        _patch_run_config,
        _reachable_tools,
        _tool_policy_match,
    )
    from runtime.preset_store import profile_for
    from runtime.tool_overrides import apply_schema

    ro: dict = {"architect_threshold": architect_threshold}
    if chat_mode:
        ro["chat_mode"] = True
    if timezone:
        ro["timezone"] = timezone
    if user_instructions and (
            user_instructions.get("about") or user_instructions.get("style")):
        ro["user_instructions"] = user_instructions
    if project_instructions and str(project_instructions).strip():
        ro["project_instructions"] = str(project_instructions).strip()
    ro, run_config, _ = brain_overlays.prepare_run(
        runtime.config, model, ro, None, _patch_run_config)
    disabled = set(disabled)
    if not is_admin:
        admin_names = {
            t.name for t in runtime.registry.all()
            if getattr(t, "admin_only", False)
            or _tool_policy_match(t.name, _admin_only_patterns(run_config))
        }
        # Match runtime.run's role policy and defense in depth.
        disabled |= admin_names
    from runtime.chat_mode import filter_chat_tools
    tool_mode = profile_for(run_config, model).get("tool_selection")
    allowed = runtime.selector.select("", requested=requested, disabled=disabled,
                                      mode=tool_mode)
    allowed = filter_chat_tools(allowed, chat_mode=chat_mode,
                                explicit=requested is not None,
                                registry=runtime.registry, disabled=disabled)
    brain_gate = _brain_gate_active(run_config, 0, chat_mode=chat_mode)
    dispatch_gate = _brain_dispatch_active(run_config, 0, chat_mode=chat_mode)
    allowed = _brain_code_gate(run_config, runtime.registry, allowed, 0,
                               disabled, chat_mode=chat_mode)
    known = {t.name for t in runtime.registry.all()}
    for name in force_tools or []:
        if (allowed is not None and name in known and name not in disabled
                and name not in allowed):
            allowed.append(name)
    schema = apply_schema(runtime.registry.openai_schemas(allowed),
                          ro.get("tool_descriptions"))
    schema = _maybe_brain_gate_schema_notes(schema, brain_gate, dispatch_gate)
    threshold = ro.get("architect_threshold")
    if threshold is None:
        threshold = (run_config.get("architect") or {}).get("threshold", 0)
    reachable = _reachable_tools(
        allowed, explicit_tools=requested is not None,
        tool_expansion=False, tool_ceiling=None, disabled=disabled)
    system = await runtime._system_prompt(
        depth=0, eff_threshold=int(threshold or 0), run_overrides=ro,
        run_config=run_config, reachable_tools=reachable,
        disabled_tools=disabled, owner=owner)
    return ([{"role": "system", "content": system},
             {"role": "user", "content": " "}], schema)


def fingerprint(runtime, *, model: str, messages: list[dict],
                tools_schema: list[dict], think: bool) -> str:
    """Fingerprint the exact pre-warm body, including template-affecting knobs."""
    from runtime.model_client import _system_first_for, _turn_body

    body = _turn_body(
        model, messages, tools_schema,
        {"max_tokens": 1, "temperature": 0}, think, stream=False,
        extra_local=runtime._local_aliases, think_switch=runtime._think_aliases,
        reasoning_budget=runtime._reasoning_budget_for(model),
        system_first=_system_first_for(runtime.config, model))
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()
