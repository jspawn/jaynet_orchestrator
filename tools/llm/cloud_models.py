"""Cloud LLM tools — a single consolidated `llm.call` tool.

The orchestrator delegates self-contained subtasks to a cloud model by calling
`llm.call` with a `model` alias chosen by cost/capability. One tool with a
`model` enum (rather than N near-identical tools) keeps the tool-schema prefix
small and cache-friendly — see guide §3.7.

Token-efficiency principles:
- Each call builds a SELF-CONTAINED prompt from `task` (+ optional `payload`).
  No conversation history is forwarded — the orchestrator owns that.
- Optional `system` override and `format: "json"` per call.
- Optional `images` (data URLs or workspace image paths) make a call
  multimodal; with no explicit `model` the call routes to the local vision
  slot (tools.llm.vision_model, default local-vision) instead of a cloud model.
- Thinking/reasoning models (Qwen3.5, Gemini) emit a chain-of-thought that we
  do NOT forward to the orchestrator: we read only `choices[0].message.content`.
  For the cheap/fast tier we also DISABLE thinking at the provider so a trivial
  task doesn't burn hundreds of reasoning tokens.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import time
from typing import Any

import httpx

from runtime.paths import LITELLM_BASE as _LITELLM_BASE
from runtime.tool_base import (
    Tool,
    ToolContext,
    ToolResult,
    resolve_in_roots,
    work_roots,
)

# alias -> litellm.yaml model_name. Four external models, pick by need.
# These are the DEFAULTS — the live map comes from the cloud_models DB table
# (admin → Models → Presets → Cloud models), layered via set_active() on startup and
# after every admin edit.
_DEFAULT_MODEL_MAP = {
    # preferred frontier (reasoning, coding, long-doc; 1M ctx, always-on thinking)
    "kimi":    "kimi-k3",
    # coding assistance (strong open-source coder, 1M context)
    "glm":     "glm-5.2",
    # reasoning (strong, mid-cost)
    "gemini":  "gemini-pro",
    # cheap cloud checks (fast, cheap)
    "qwen":    "qwen-plus",
}

_DEFAULT_ROLES = {
    "kimi":   "Kimi K3 (Moonshot), frontier MoE, 1M context, always-on "
              "reasoning — the default for anything non-trivial.",
    "glm":    "GLM 5.2, alternate coder + 1M context.",
    "gemini": "Gemini Pro, alternate reasoner / second opinion.",
    "qwen":   "Qwen 3.6 Plus, cheap/fast bulk checks.",
}

# Aliases where we force thinking OFF by default.
_DEFAULT_THINKING_OFF = {"qwen-plus"}

# The live, DB-layered view: {friendly: {litellm_alias, thinking, role, ...}}.
_ACTIVE: dict = {}


def _base(ctx: ToolContext) -> str:
    return ((ctx.config.get("orchestrator") or {}).get("litellm_base")
            or _LITELLM_BASE)


def set_active(cloud: dict) -> None:
    """Swap the active cloud catalog (called by cloud_store.load_into_config)."""
    global _ACTIVE
    _ACTIVE = dict(cloud or {})


def _maps(config: dict | None = None):
    """(friendly->litellm map, thinking-off set, roles) — DB-layered config
    wins, module defaults otherwise."""
    cloud = ((config or {}).get("models") or {}).get("cloud") or _ACTIVE
    if not cloud:
        return (dict(_DEFAULT_MODEL_MAP), set(_DEFAULT_THINKING_OFF),
                dict(_DEFAULT_ROLES))
    m = {k: v["litellm_alias"] for k, v in cloud.items()}
    off = {v["litellm_alias"] for k, v in cloud.items()
           if v.get("thinking") == "off"}
    roles = {k: v.get("role") or "" for k, v in cloud.items()}
    return m, off, roles


def resolve_model_alias(name: str | None, config: dict | None = None) -> str | None:
    """Normalize a model name to a litellm.yaml model_name.

    Accepts a friendly alias (glm, gemini, qwen) OR a real litellm alias
    (glm-5.2, gemini-pro, qwen-plus, local-specialist, local-vision, …) and
    returns the litellm alias. Tolerant of case and _/- differences. Returns
    None if the name matches nothing.
    """
    if not name:
        return None
    model_map, _, _ = _maps(config)
    litellm_aliases = set(model_map.values()) | {"local-orchestrator",
                                                 "local-specialist",
                                                 "local-vision"}
    if name in model_map:
        return model_map[name]
    if name in litellm_aliases:
        return name
    if config:
        from runtime.preset_store import parse_internal_preset_alias
        presets = ((config.get("models") or {}).get("presets") or {})
        pname, _ = parse_internal_preset_alias(name, presets)
        if pname:
            p = presets.get(pname) or {}
            if not p.get("archived") and p.get("alias") and (
                    p.get("port") or (p.get("remote_host") or "").strip()):
                return name
    norm = name.strip().lower().replace("_", "-")
    if norm in litellm_aliases:
        return norm
    for k, v in model_map.items():
        if k.replace("_", "-") == norm:
            return v
    return None


def valid_model_names(config: dict | None = None) -> list[str]:
    """Everything a caller may pass: friendly aliases + real litellm aliases."""
    model_map, _, _ = _maps(config)
    return sorted(set(model_map) | set(model_map.values())
                  | {"local-orchestrator", "local-specialist", "local-vision"})


# ---- images (multimodal calls) ----------------------------------------------
_IMAGE_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}
_IMAGE_MAX_BYTES = 10 * 1024 * 1024


def _vision_candidates(config: dict | None,
                       strength: str | None = None) -> list[str]:
    """Ordered active, allowed, vision-capable catalog presets with static/remote
    `local-preset-<name>` deployments in LiteLLM.

    Priority tiers (catalog order preserved within each tier):
    0. Exact `strength` tag holders (when `strength` is given, else `"vision"`).
    1. General `"vision"` tag holders (fallback when a specialized tag has none).
    2. Other presets with `alias == 'local-vision'`.
    3. Any other vision-capable preset (`caps.vision == True`).
    """
    from runtime.preset_store import preset_allowed
    wanted = (strength or "").strip() or "vision"
    presets = (((config or {}).get("models") or {}).get("presets") or {})
    tiers: tuple[list[str], list[str], list[str], list[str]] = ([], [], [], [])
    for name, p in presets.items():
        if not isinstance(p, dict) or p.get("archived"):
            continue
        if not (p.get("caps") or {}).get("vision"):
            continue
        if not p.get("alias") or not (
                p.get("port") or (p.get("remote_host") or "").strip()):
            continue
        if not preset_allowed(config or {}, name):
            continue
        strengths = list(p.get("strengths") or [])
        if wanted in strengths:
            tiers[0].append(name)
        elif wanted != "vision" and "vision" in strengths:
            tiers[1].append(name)
        elif p.get("alias") == "local-vision":
            tiers[2].append(name)
        else:
            tiers[3].append(name)
    return tiers[0] + tiers[1] + tiers[2] + tiers[3]


def _vision_model(config: dict | None) -> str:
    """The alias image calls route to when no explicit model is given.

    If a local override (e.g. stale ``local-specialist``) resolves to a
    text-only slot while ``local-vision`` is assigned a vision-capable
    preset (or vision-capable presets exist in the catalog for on-demand
    routing), prefer ``local-vision`` instead of sending images to a known
    text-only server.
    """
    cfg = config or {}
    configured = (str((cfg.get("tools") or {}).get("llm", {})
                      .get("vision_model") or "").strip() or "local-vision")
    if configured != "local-vision" and ((cfg.get("models") or {}).get("slots")):
        from runtime.cloud_gate import is_local_alias
        from runtime.preset_store import vision_for_alias
        if (is_local_alias(configured, cfg)
                and not vision_for_alias(cfg, configured)
                and (vision_for_alias(cfg, "local-vision")
                     or _vision_candidates(cfg))):
            return "local-vision"
    return configured


async def _emit_vision_progress(ctx: ToolContext, label: str,
                                *, ok: bool | None = None) -> None:
    _emit = getattr(ctx, "emit", None)
    if not _emit:
        return
    payload: dict = {"label": label, "type": "stage"}
    if ok is not None:
        payload["ok"] = ok
    with contextlib.suppress(Exception):
        await _emit("progress", payload)


async def _wait_vision_preset(config: dict, preset_name: str,
                              wait_s: float) -> bool:
    """Poll `live_preset` until the swapped-in vision model answers."""
    from tools.model.catalog import live_preset
    deadline = time.monotonic() + max(0.0, wait_s)
    delay = 0.5
    while True:
        if await live_preset(config, preset_name):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(delay, remaining))
        delay = min(2.0, delay * 2)


async def _restore_vision_evicted(ctx: ToolContext, evicted: list[dict],
                                  *, prior_restore=None) -> tuple[list[str], bool]:
    """Restore any models evicted for an on-demand vision swap."""
    from tools.model.catalog import restore_evicted
    if prior_restore is not None:
        notes = [str(prior_restore)]
    elif evicted:
        notes = await restore_evicted(ctx, evicted)
    else:
        return [], False
    failed = any(n.startswith("FAILED") for n in notes)
    if failed:
        await _emit_vision_progress(
            ctx,
            "restore FAILED — evicted models may be down, check Admin → Models → Servers",
            ok=False,
        )
    return notes, failed


def _vision_lock():
    # One transaction per event loop, including restoration after the call.
    loop = asyncio.get_running_loop()
    lock = getattr(loop, "_jaynet_vision_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        setattr(loop, "_jaynet_vision_lock", lock)
    return lock


async def _call_local_vision_on_demand(*args, **kwargs):
    async with _vision_lock():
        return await _vision_transaction(*args, **kwargs)


async def _vision_transaction(
    task: str, payload: str | None, system: str | None, want_json: bool,
    think: bool | None, ctx: ToolContext, images: list[str],
    *, strength: str | None = None,
) -> ToolResult:
    """Route a `local-vision` image call across catalog vision presets.

    Mirrors `specialist.delegate`: walk vision-capable presets in priority
    order (matching `strength`, then general `vision`, then other vision
    presets). If the highest-priority preset is already live, reuse it with
    zero swap cost; otherwise swap it in via `ModelUse`, send the call to its
    exact `local-preset-*` deployment, and restore any evicted models (e.g.
    the 2-GPU brain) in `finally` before returning.
    """
    from runtime.preset_store import allowed_presets, internal_preset_alias
    from tools.model.catalog import ModelUse, live_preset

    cfg = ctx.config or {}
    cands = _vision_candidates(cfg, strength=strength)
    if not cands:
        if allowed_presets(cfg) is not None:
            return ToolResult(
                status="error", result=None,
                error="no vision-capable preset is in this run's allowed_presets",
            )
        return ToolResult(
            status="error", result=None,
            error=_vision_error("no vision preset is assigned to the vision "
                                "slot or available in the catalog"),
        )

    live_hits = dict(zip(
        cands,
        await asyncio.gather(*(live_preset(cfg, n) for n in cands)),
        strict=True,
    ))
    presets = ((cfg.get("models") or {}).get("presets") or {})
    llm_cfg = ((cfg.get("tools") or {}).get("llm") or {})
    try:
        wait_s = float(llm_cfg.get("vision_swap_wait_s", 120))
    except (TypeError, ValueError):
        wait_s = 120.0
    swap_back = bool((cfg.get("models") or {}).get("swap_back", True))
    route_label = (strength or "").strip() or "vision"
    failures: list[str] = []

    for name in cands:
        if live_hits.get(name):
            return await _call_via_litellm(
                internal_preset_alias(name), task, payload, system,
                want_json, think, ctx, images=images,
            )
        p = presets.get(name) or {}
        if (p.get("remote_host") or "").strip():
            failures.append(f"remote vision preset '{name}' is offline")
            continue
        if (getattr(ctx, "owner", None) is not None
                and not getattr(ctx, "is_admin", False)):
            failures.append(f"vision preset '{name}' needs a GPU swap "
                            "(admin-only for shared-host safety)")
            continue
        await _emit_vision_progress(
            ctx, f"{route_label} → swapping in '{name}' (loading takes a moment)…")
        setattr(ctx, "_allow_brain_evict", True)
        try:
            res = await ModelUse().execute(
                {"preset": name, "swap": True, "include_brain": True}, ctx)
        finally:
            setattr(ctx, "_allow_brain_evict", False)
        launch = res.result or {}
        evicted = list(launch.get("evicted") or [])
        launch_state = str(launch.get("status") or launch.get("state") or "")
        ok = (res.status == "ok"
              and (not launch.get("hint") or launch_state == "starting"))
        if ok:
            ok = await _wait_vision_preset(cfg, name, wait_s)
        if ok:
            await _emit_vision_progress(
                ctx, f"vision preset '{name}' loaded — analyzing image", ok=True)
            try:
                return await _call_via_litellm(
                    internal_preset_alias(name), task, payload, system,
                    want_json, think, ctx, images=images,
                )
            finally:
                if evicted and swap_back:
                    await _emit_vision_progress(
                        ctx, "handing the hardware back — restoring evicted models…")
                    await _restore_vision_evicted(ctx, evicted)

        err = f"could not swap in '{name}' ({res.error or launch.get('status')})"
        notes, restore_failed = await _restore_vision_evicted(
            ctx, evicted, prior_restore=launch.get("restore"))
        if restore_failed:
            return ToolResult(
                status="error", result=None,
                error=_vision_error(f"{err}; restore failed: {'; '.join(notes)}"),
            )
        failures.append(err)

    return ToolResult(
        status="error", result=None,
        error=_vision_error("; ".join(failures) or "no local vision preset could be loaded"),
    )


def _load_images(images: list, ctx: ToolContext) -> tuple[list[str], str | None]:
    """images arg → data URLs. Entries may already BE data URLs; anything else
    is a file path confined to the run's work roots (same rule as fs.*)."""
    out: list[str] = []
    for item in images:
        item = str(item or "").strip()
        if not item:
            return [], "images entries must be non-empty strings"
        if item.startswith("data:"):
            out.append(item)
            continue
        try:
            p = resolve_in_roots(work_roots(ctx), item)
        except (PermissionError, FileNotFoundError) as e:
            return [], str(e)
        mime = _IMAGE_MIME.get(p.suffix.lower())
        if not mime:
            return [], (f"unsupported image type {p.suffix!r} ({p.name}) — "
                        "supported: png, jpg, jpeg, webp, gif, bmp")
        size = p.stat().st_size
        if size > _IMAGE_MAX_BYTES:
            return [], (f"image too large: {p.name} is "
                        f"{size / (1024 * 1024):.1f}MB — the limit is 10MB; "
                        "downscale or crop it first")
        b64 = base64.b64encode(p.read_bytes()).decode()
        out.append(f"data:{mime};base64,{b64}")
    return out, None


def _timeout_s(config: dict | None, vision: bool) -> float:
    """HTTP cap for one llm.call. Vision goes to reasoning-capable local
    models: a 27B with an 8k reasoning budget at ~40 tok/s needs minutes,
    not the 120s a quick cloud call does."""
    llm = ((config or {}).get("tools") or {}).get("llm") or {}
    if vision:
        return float(llm.get("vision_timeout_s") or 600)
    return float(llm.get("timeout_s") or 120)


def _vision_error(err: str) -> str:
    """Wrap a local-vision endpoint failure with the actionable fix."""
    if "Timeout" in err:
        return (f"the local vision endpoint timed out ({err}). The slot IS "
                "running — the model just did not answer within the call "
                "budget (large image and/or long reasoning). Retry, or raise "
                "tools.llm.vision_timeout_s.")
    return (f"the local vision endpoint failed ({err}). The vision slot is "
            "not running or has no preset assigned — assign a vision preset "
            "(e.g. presets/vision-qwen2.5-vl-3b.conf) to the 'vision' slot in "
            "Admin → Models → Presets (Boot model slots), then retry.")


_INVALID_COMPLETION_ERR = "upstream returned an invalid chat completion response"


def _extract_completion(data: Any) -> tuple[str | None, dict, str | None]:
    """Validate a non-streaming OpenAI chat completion payload."""
    if not isinstance(data, dict):
        return None, {}, _INVALID_COMPLETION_ERR
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return None, {}, _INVALID_COMPLETION_ERR
    first = choices[0]
    if not isinstance(first, dict):
        return None, {}, _INVALID_COMPLETION_ERR
    msg = first.get("message")
    if not isinstance(msg, dict):
        return None, {}, _INVALID_COMPLETION_ERR
    raw_content = msg.get("content")
    if raw_content is not None and not isinstance(raw_content, str):
        return None, {}, _INVALID_COMPLETION_ERR
    usage = data.get("usage")
    return raw_content or "", (usage if isinstance(usage, dict) else {}), None


def _parse_stream_chunk(chunk: Any) -> tuple[str | None, dict | None, bool]:
    """Validate one SSE chunk; returns `(delta_text, usage_dict, ok)`."""
    if not isinstance(chunk, dict):
        return None, None, False
    raw_usage = chunk.get("usage")
    if raw_usage is not None and not isinstance(raw_usage, dict):
        return None, None, False
    choices = chunk.get("choices")
    if choices is None:
        return None, raw_usage, True
    if not isinstance(choices, list):
        return None, None, False
    if not choices:
        return None, raw_usage, True
    first = choices[0]
    if not isinstance(first, dict):
        return None, None, False
    delta = first.get("delta")
    if delta is not None and not isinstance(delta, dict):
        return None, None, False
    piece = delta.get("content") if isinstance(delta, dict) else None
    if piece is not None and not isinstance(piece, str):
        return None, None, False
    return (piece or None), raw_usage, True


async def _stream_litellm(
    body: dict, headers: dict, model: str, vision_target: bool,
    ctx: ToolContext, start: float, on_token,
) -> tuple[str | None, dict, ToolResult | None]:
    """Run the streaming SSE branch for `_call_via_litellm`."""
    body["stream"] = True
    body["stream_options"] = {"include_usage": True}
    parts: list[str] = []
    usage: dict = {}
    try:
        async with httpx.AsyncClient(
                timeout=_timeout_s(ctx.config, vision_target)) as client:
            async with client.stream("POST", f"{_base(ctx)}/v1/chat/completions",
                                     json=body, headers=headers) as r:
                if r.status_code >= 400:
                    raw = await r.aread()
                    err = (f"HTTP {r.status_code}: "
                           f"{raw.decode('utf-8','replace')[:500]}")
                    return None, {}, ToolResult(
                        status="error", result=None,
                        error=(_vision_error(err) if vision_target else err),
                        latency_ms=int((time.monotonic() - start) * 1000))
                async for line in r.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    p = line[5:].strip()
                    if p == "[DONE]":
                        break
                    try:
                        chunk = json.loads(p)
                    except json.JSONDecodeError:
                        continue
                    delta, chunk_usage, ok = _parse_stream_chunk(chunk)
                    if not ok:
                        return None, {}, ToolResult(
                            status="error", result=None,
                            error=(_vision_error(_INVALID_COMPLETION_ERR)
                                   if vision_target else _INVALID_COMPLETION_ERR),
                            latency_ms=int((time.monotonic() - start) * 1000))
                    if chunk_usage:
                        usage = chunk_usage
                    if delta:
                        parts.append(delta)
                        await on_token(delta, "llm.call", model)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        return None, {}, ToolResult(
            status="error", result=None,
            error=(_vision_error(err) if vision_target else err),
            latency_ms=int((time.monotonic() - start) * 1000))
    return "".join(parts), usage, None


async def _call_via_litellm(alias: str, task: str, payload: str | None,
                            system: str | None, want_json: bool,
                            think: bool | None, ctx: ToolContext,
                            images: list[str] | None = None) -> ToolResult:
    """Shared implementation. Returns a ToolResult carrying content + token usage."""
    _, thinking_off, _ = _maps(ctx.config)
    model = resolve_model_alias(alias, ctx.config)
    from runtime.cloud_gate import guard_model_request, local_only_refusal
    from runtime.preset_store import alias_allowed
    if model is None:
        error = (f"unknown model alias '{alias}'. "
                 f"valid: {', '.join(valid_model_names(ctx.config))}")
        return ToolResult(status="error", result=None, error=error)
    if refusal := local_only_refusal(model, ctx.config):
        return ToolResult(status="error", result=None, error=refusal)
    if not alias_allowed(ctx.config, model):
        return ToolResult(status="error", result=None,
                          error=f"model '{model}' is not in this run's allowed_presets")
    # Image call aimed at any local slot (default vision slot OR explicit
    # local-vision / local-preset-*): gets the long vision_timeout_s budget
    # and the actionable vision-slot error wrapper (live: gaia-cca530fc hit
    # the 120s cloud timeout on explicit model="local-vision").
    from runtime.cloud_gate import is_local_alias
    vision_target = bool(images) and (
        model == resolve_model_alias(_vision_model(ctx.config), ctx.config)
        or is_local_alias(model, ctx.config)
    )

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    user_content = task if not payload else f"{task}\n\n---\n\n{payload}"
    if images:
        # OpenAI multimodal shape: text block + one image block per data URL.
        messages.append({"role": "user", "content":
                         [{"type": "text", "text": user_content}]
                         + [{"type": "image_url", "image_url": {"url": u}}
                            for u in images]})
    else:
        messages.append({"role": "user", "content": user_content})

    body: dict = {
        "model": model,
        "messages": messages,
        "temperature": 0.0 if images else 0.3,
    }
    try:
        guard_model_request(ctx.config, body)
    except ValueError as e:
        return ToolResult(status="error", result=None, error=str(e))

    # Emit progress so the UI shows what's being sent to the cloud model.
    _emit = getattr(ctx, "emit", None)
    if _emit:
        prompt_preview = user_content[:300] + ("…" if len(user_content) > 300 else "")
        try:
            await _emit("progress", {
                "label": f"→ {model}" + (f" (system: {system[:80]}…)" if system and len(system) > 80 else f" (system: {system})" if system else ""),
                "type": "stage"})
            await _emit("progress", {
                "label": f"prompt: {prompt_preview}",
                "type": "prose"})
        except Exception:
            pass

    if want_json:
        body["response_format"] = {"type": "json_object"}

    # Resolve thinking: explicit `think` wins; else default per (resolved) alias.
    if think is None:
        think = model not in thinking_off
    if not think:
        # DashScope (Qwen) honours enable_thinking; Gemini honours a 0 budget.
        # LiteLLM forwards unknown keys to the provider; drop_params strips any
        # a given backend rejects, so this is safe to send broadly.
        if model.startswith("qwen"):
            body["extra_body"] = {"enable_thinking": False}
        elif model.startswith("gemini"):
            body["reasoning_effort"] = "none"

    headers = {"Authorization": "Bearer " + os.environ.get("LITELLM_MASTER_KEY", "")}
    start = time.monotonic()
    on_token = getattr(ctx, "on_token", None)

    if on_token:
        # Streaming path: forward the cloud model's tokens to the UI live, then
        # assemble the same content + usage the non-streaming path produces.
        streamed, usage, err_res = await _stream_litellm(
            body, headers, model, vision_target, ctx, start, on_token)
        if err_res is not None:
            return err_res
        content = streamed or ""
    else:
        try:
            async with httpx.AsyncClient(
                    timeout=_timeout_s(ctx.config, vision_target)) as client:
                r = await client.post(f"{_base(ctx)}/v1/chat/completions",
                                      json=body, headers=headers)
                r.raise_for_status()
                data = r.json()
        except httpx.HTTPStatusError as e:
            err = f"HTTP {e.response.status_code}: {e.response.text[:500]}"
            return ToolResult(status="error", result=None,
                              error=(_vision_error(err) if vision_target else err),
                              latency_ms=int((time.monotonic() - start) * 1000))
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            return ToolResult(status="error", result=None,
                              error=(_vision_error(err) if vision_target else err),
                              latency_ms=int((time.monotonic() - start) * 1000))
        # Extract ONLY the final content — never the reasoning/thinking blocks.
        extracted, usage, bad = _extract_completion(data)
        if bad is not None:
            return ToolResult(status="error", result=None,
                              error=(_vision_error(bad) if vision_target else bad),
                              latency_ms=int((time.monotonic() - start) * 1000))
        content = extracted or ""

    cached = 0
    ptd = usage.get("prompt_tokens_details")
    if isinstance(ptd, dict):
        cached = ptd.get("cached_tokens", 0)

    # Emit completion stats so the activity feed shows what happened.
    if _emit:
        pt = usage.get("prompt_tokens", 0)
        ct = usage.get("completion_tokens", 0)
        ms = int((time.monotonic() - start) * 1000)
        try:
            await _emit("progress", {
                "label": f"← {model}: {pt} in / {ct} out / {ms}ms" + (f" ({cached} cached)" if cached else ""),
                "type": "tool", "ok": True})
        except Exception:
            pass

    return ToolResult(
        status="ok",
        result=content,
        tokens_used={
            "model": model,
            "prompt": usage.get("prompt_tokens", 0),
            "completion": usage.get("completion_tokens", 0),
            "cached": cached,
        },
        latency_ms=int((time.monotonic() - start) * 1000),
    )


class CallCloudLLM(Tool):
    name = "llm.call"
    read_only = True
    description = (
        "Delegate a self-contained task to a cloud LLM. Pick `model` by "
        "cost/capability. Pass a complete, standalone task — no conversation "
        "history is shared. With `images`, it becomes a multimodal call: "
        "omit `model` to use the local vision slot."
    )

    @property
    def parameters(self) -> dict:
        # Built from the ACTIVE cloud catalog (DB-layered via set_active), so
        # admin edits to the model list apply without a code change.
        model_map, _, roles = _maps(None)
        enum = sorted(model_map)
        model_desc = " ".join(
            f"{k}: {roles.get(k) or model_map[k]}" for k in enum)
        enum.append("local-vision")
        model_desc += (" local-vision: local multimodal model for image "
                       "understanding — up only while the vision slot has a "
                       "preset assigned.")
        return {
            "type": "object",
            "properties": {
                "model": {
                    "type": "string",
                    "enum": enum,
                    "description": model_desc,
                },
                "task": {
                    "type": "string",
                    "description": "What to do. Specific and self-contained.",
                },
                "payload": {
                    "type": "string",
                    "description": "Optional content to act on (text to summarize, code, etc.).",
                },
                "images": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional images for a multimodal call. Each entry is a "
                        "data URL or a workspace path to an image file "
                        "(png/jpg/jpeg/webp/gif/bmp, ≤10MB). When set and `model` "
                        "is omitted, the call routes to the local vision preset "
                        "matching `strength` (default general `vision`)."),
                },
                "strength": {
                    "type": "string",
                    "description": (
                        "Optional vision specialist strength tag when `images` "
                        "is set and routing locally (e.g. 'vision' for general "
                        "reasoning/diagrams/triage, 'screenshot-vision' for GUI/"
                        "webpages, 'ocr-vision' for documents/tables/charts, "
                        "'photo-vision' for natural photos/scenes). Omit for "
                        "general-purpose 'vision'."),
                },
                "system": {
                    "type": "string",
                    "description": "Optional system prompt override.",
                },
                "format": {
                    "type": "string",
                    "enum": ["text", "json"],
                    "description": "Output format. 'json' requests a JSON object.",
                },
                "think": {
                    "type": "boolean",
                    "description": (
                        "Force the model's thinking/reasoning on or off. Omit to use "
                        "the per-model default (off for cheap tiers, on "
                        "otherwise; always-on-reasoning models ignore this). "
                        "Turn on for hard reasoning; off to save tokens/latency."),
                },
            },
            "required": ["task"],
        }

    def result_is_private(self, result, args, context):
        from runtime.cloud_gate import reads_workspace_image
        return reads_workspace_image(self.name, args) or super().result_is_private(result, args, context)

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        images_arg = [str(i) for i in (args.get("images") or [])]
        model = args.get("model")
        if not model and images_arg:
            # No explicit model: route image calls at the local vision slot.
            model = _vision_model(ctx.config)
        if not model:
            return ToolResult(status="error", result=None,
                              error="model is required for a text-only call "
                                    "(omit it only when passing images)")
        data_urls = None
        if images_arg:
            data_urls, err = _load_images(images_arg, ctx)
            if err:
                return ToolResult(status="error", result=None, error=err)
        from runtime import caveman as _caveman
        system = args.get("system")
        if getattr(ctx, "spawn", None) is not None and not data_urls:
            # Agent-loop text result: another model consumes it. Skip for
            # direct /llm.call (user-facing) and multimodal image calls
            # (vision OCR / visual transcriptions need exact, uncompressed text).
            system = _caveman.append(system or "", ctx.config,
                                     "model_to_model") or None
        strength = (args.get("strength") or "").strip() or None
        if data_urls and resolve_model_alias(model, ctx.config) == "local-vision":
            from runtime import worker_prompt
            from runtime.preset_store import slot_preset_name
            if system is None:
                system = worker_prompt.image_prompt(strength, ctx.config)
            presets = (((ctx.config or {}).get("models") or {}).get("presets") or {})
            if presets and (strength or not slot_preset_name(ctx.config, "vision")):
                return await _call_local_vision_on_demand(
                    args["task"], args.get("payload"), system,
                    args.get("format") == "json", args.get("think"),
                    ctx, data_urls, strength=strength,
                )
        return await _call_via_litellm(
            model, args["task"], args.get("payload"),
            system, args.get("format") == "json",
            args.get("think"), ctx, images=data_urls,
        )
