"""Destination-alias cloud gate (security audit S1).

The loop's privacy/confirmation gates are tool-NAME based
(`privacy.remote_llm_tools: [llm.call]`), but several tools reach a cloud MODEL
behind a local-sounding tool name: council.debate panelists, eval.compare
models, verify.* verifier overrides, and agent.spawn / chain `agent` steps
(ctx.spawn model=). This module
makes "cloud" a property of the destination ALIAS so all of them enforce the
loop's two gate semantics:

  1. private taint + no share_private -> refuse (a tool cannot ask the human
     the way the loop's llm.call gate can; ctx.spawn CAN ask and does);
  2. confirmation.confirm_cloud_calls -> human approval before the call
     (tools via their `needs_confirmation` override, ctx.spawn inline).

Local aliases never gate. "Local" = the `local-*` prefix, a key of
`orchestrator.local_concurrency`, or the internal alias of a preset whose
concrete deployment is local — mirroring `AgentRuntime._local_aliases`.
Unknown/empty aliases are NOT local: the gate fails closed.
"""

from __future__ import annotations

from contextvars import ContextVar

# Inherited by chat tasks, slash commands and nested workers. Background
# callers outside a chat keep their existing explicit cloud policy.
chat_scope: ContextVar[str] = ContextVar("chat_model_scope", default="")


def model_scope(config: dict) -> str:
    return chat_scope.get() or (config.get("models") or {}).get("model_scope", "")


def local_only(config: dict) -> bool:
    return model_scope(config) == "local"


def local_only_refusal(alias: str | None, config: dict) -> str | None:
    if local_only(config) and alias and not is_local_alias(alias, config):
        return (f"Local only blocks cloud model '{alias}'. "
                "Select All models to use it.")
    return None


def guard_model_request(config: dict, body: dict) -> None:
    if not local_only(config):
        return
    if not is_local_alias(body.get("model"), config):
        raise ValueError("Local only blocks this cloud model. Select All models to use it.")
    # Keep compatible, verified local failover. Reject any other chain.
    targets = [target for group in body.get("fallbacks") or []
               for chain in group.values() for target in chain]
    if not targets or cloud_targets(targets, config):
        body.pop("fallbacks", None)
        body["disable_fallbacks"] = True


def local_aliases(config: dict) -> frozenset:
    """Local aliases, including internal aliases of local preset deployments."""
    aliases = set(((config.get("orchestrator") or {}).get("local_concurrency")) or {})
    from runtime.preset_store import internal_preset_alias
    for name, preset in ((config.get("models") or {}).get("presets") or {}).items():
        # Mirror AgentRuntime.__init__: an internal alias is local only when
        # its concrete deployment has a local-concurrency entry.
        if preset.get("alias") in aliases:
            aliases.add(internal_preset_alias(name))
    return frozenset(aliases)


def is_local_alias(alias: str | None, config: dict) -> bool:
    """True if calls to this alias stay on-box. Explicit cloud catalog rows
    win over the local-* naming convention."""
    if not alias:
        return False
    cloud = ((config.get("models") or {}).get("cloud") or [])
    cloud_aliases = ({str(k) for k in cloud} if isinstance(cloud, dict) else {
        str(r.get("litellm_alias") or r.get("name") or "")
        for r in cloud if isinstance(r, dict)})
    if isinstance(cloud, dict):
        cloud_aliases.update(str(r.get("litellm_alias") or "")
                             for r in cloud.values() if isinstance(r, dict))
    if alias in cloud_aliases:
        return False
    return alias.startswith("local-") or alias in local_aliases(config)


def cloud_targets(aliases, config: dict) -> list[str]:
    """The subset of `aliases` whose calls would leave the box."""
    return [a for a in aliases if not is_local_alias(a, config)]


def confirm_cloud_enabled(config: dict) -> bool:
    """Mirror of the loop's confirmation.confirm_cloud_calls switch.
    In Local only scope cloud calls are blocked outright rather than prompted."""
    if local_only(config):
        return False
    return bool((config.get("confirmation") or {}).get("confirm_cloud_calls", True))


def privacy_refusal(ctx, aliases) -> str | None:
    """Refusal message when a cloud target would carry private-tainted content
    off-box from a TOOL (council.debate, eval.compare), else None.

    Tools see the run's taint state via ctx.private_taint but have no
    confirm-provider seam, so unlike the loop's llm.call gate (which can ask
    the human per call) a tainted run is a hard REFUSE here — fail safe."""
    if local_only(ctx.config) and cloud_targets(aliases, ctx.config):
        return "Local only blocks cloud models for this turn."
    if getattr(ctx, "share_private", False) or not getattr(ctx, "private_taint", False):
        return None
    cloud = cloud_targets(aliases, ctx.config)
    if not cloud:
        return None
    return ("blocked by privacy: the conversation contains private tool results and "
            f"{', '.join(cloud)} is a cloud model, and this tool cannot ask for the "
            "per-call approval the llm.call gate offers — the call was refused. "
            "Use a local model instead, or ask the user to enable 'share with cloud' "
            "for this run.")


def spawn_gate(model: str | None, config: dict, *, private_taint: bool,
               share_private: bool) -> str | None:
    """Gate decision for a sub-agent on `model` (the loop's ctx.spawn choke
    point — covers agent.spawn and chain `agent` steps). Returns None for a
    local target (no gate), "privacy" when the run is tainted and sharing is
    not allowed (needs the privacy confirmation, never auto-approved), or
    "confirm" when confirm_cloud_calls requires a standard approval."""
    model = model or (config.get("orchestrator") or {}).get("model")
    if not model or is_local_alias(model, config):
        return None
    if private_taint and not share_private:
        return "privacy"
    if confirm_cloud_enabled(config):
        return "confirm"
    return None


def reads_workspace_image(name: str, args: dict) -> bool:
    return name == "llm.call" and any(
        not str(image).strip().startswith("data:") for image in (args.get("images") or []))


def remote_call_is_cloud(name: str, args: dict, config: dict) -> bool:
    """Target-aware version of the loop's remote_llm_tools check.

    Membership in privacy.remote_llm_tools makes a tool CAPABLE of reaching
    a cloud model, but the gate must follow the destination alias, not the
    tool name: llm.call aimed at local-specialist, or an image call routing
    to the local vision slot, stays on-box and must not gate. Unresolvable
    or unknown targets fail closed (treated as cloud)."""
    remote = set(((config.get("privacy") or {}).get("remote_llm_tools")) or [])
    if name not in remote and not reads_workspace_image(name, args):
        return False
    target = _call_target(name, args, config)
    return not (target and is_local_alias(target, config))


def _call_target(name: str, args: dict, config: dict) -> str | None:
    """The LiteLLM alias a remote-capable tool call will actually hit, when
    determinable from the args (llm.call today); None otherwise."""
    if name != "llm.call":
        return None
    # Lazy: tools/ sits above runtime/ in the import layering.
    from tools.llm.cloud_models import _vision_model, resolve_model_alias
    model = args.get("model")
    model = model.strip() if isinstance(model, str) else ""
    if not model and args.get("images"):
        # Mirror of CloudModels.execute: image calls with no explicit model
        # route to the vision slot (default local-vision).
        model = _vision_model(config)
    if not model:
        return None
    return resolve_model_alias(model, config) or model
