"""Isolated, single-brain BrowseComp control. Never used by the web runtime."""
from __future__ import annotations

import json
import os
from contextvars import ContextVar

import httpx

from . import eval_privacy
from .loop import AgentRuntime

REMOTE = "deepseek/deepseek-v4.1-flash-1214"
LOCAL = "local-orchestrator"
ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
# web.extract spawns a streaming child that needs fs.write. A solo trial
# can inspect the same public page directly without granting either capability.
TOOLS = ("web.search", "web.fetch", "web.request")


# Keep per-turn controls out of model-provided parameters and proxy messages.
_EFFORT = ContextVar("solo_effort", default="none")


def turn_budget(rs, tools, think, sampling):
    """Completion ceilings include reasoning. Only the evidence review may think."""
    context = rs.research_telemetry.get("research_context", {})
    if not tools or rs.wrap_up or context.get("cutoff_recovery"):
        phase, ceiling = "final", 1024
    elif think and context.get("bounded_thinking"):
        phase, ceiling = "review", 2048
    elif rs.budget.iterations == 1:
        phase, ceiling = "discovery", 1024
    else:
        phase, ceiling = "tools", 1536
    limit = min(ceiling, int((sampling or {}).get("max_tokens") or ceiling))
    effort = "low" if phase == "review" else "none"
    rs.research_telemetry["research_context"] = dict(
        context, solo_phase=phase, requested_effort=effort, completion_limit=limit)
    return effort, {**(sampling or {}), "max_tokens": limit}


def variant_for(model):
    if model not in (REMOTE, LOCAL):
        raise ValueError("Unknown solo brain")
    label = "ds41-1214" if model == REMOTE else LOCAL
    return {"label": label + "-solo-web-auto", "model": model, "harness": "brain",
            "strategy_level": "auto", "tools_only": list(TOOLS), "reps": 1}


def check_request(body, model):
    policy = eval_privacy.current()
    if (not policy or not policy.root or policy.first or policy.blocked
            or policy.workers or not policy.allowed.issubset(TOOLS)):
        raise ValueError("Solo research requires a verified, untainted public run")
    if body.get("model") != model or body.get("fallbacks") or body.get("stream"):
        raise ValueError("Unexpected solo model or routing")
    if any(t["function"]["name"] not in TOOLS for t in body.get("tools", [])):
        raise ValueError("Unexpected tool in solo request")


class SoloRuntime(AgentRuntime):
    """Use the regular turn loop and parser. Pin the model at HTTP dispatch."""

    def __init__(self, brain, **kwargs):
        self.variant = variant_for(brain)
        super().__init__(**kwargs)
        self.model = brain
        self.cost_table[REMOTE] = {"input": 0.02, "output": 0.10}
        self.config["eval"]["public_auto_swarm"] = False
        self._http = httpx.AsyncClient(transport=SoloTransport(brain), follow_redirects=False)

    async def _run_model_turn(self, rs, call_messages, turn_tools, call_think, emit,
                              emit_token, emit_cost, *, model, sampling, stream):
        effort, sampling = turn_budget(rs, turn_tools, call_think, sampling)
        token = _EFFORT.set(effort)
        try:
            return await super()._run_model_turn(
                rs, call_messages, turn_tools, effort != "none", emit, emit_token, emit_cost,
                model=model, sampling=sampling, stream=stream)
        finally:
            _EFFORT.reset(token)

    def permits(self, variant):
        return self.model == REMOTE and variant == variant_for(REMOTE)


class SoloTransport(httpx.AsyncHTTPTransport):
    """Check every call, including retries. Never pass proxy credentials upstream."""

    def __init__(self, brain):
        super().__init__(trust_env=False)
        self.brain = brain

    async def handle_async_request(self, request):
        body = json.loads(request.content)
        check_request(body, self.brain)
        if self.brain == REMOTE:
            payload = {k: body[k] for k in ("model", "messages", "tools", "tool_choice",
                                             "max_tokens", "temperature", "top_p") if k in body}
            payload["reasoning"] = {"effort": _EFFORT.get()}
            request = httpx.Request("POST", ENDPOINT, json=payload,
                                    headers={"Authorization": "Bearer " + os.environ["OPENROUTER_API_KEY"]},
                                    extensions=request.extensions)
        elif (self.brain != LOCAL or not body.get("disable_fallbacks")
              or str(request.url) != "http://127.0.0.1:4000/v1/chat/completions"):
            raise ValueError("Unexpected local model route")
        elif _EFFORT.get() == "low":
            # A bare enable_thinking=true selects high on both Saber brains.
            # Leave disabled turns and tool-free readers on the boolean switch.
            template = body.get("chat_template_kwargs") or {}
            if template.get("enable_thinking") is True:
                template["reasoning_effort"] = "low"
                headers = request.headers.copy()
                headers.pop("content-length", None)
                request = httpx.Request(request.method, request.url, json=body,
                                        headers=headers, extensions=request.extensions)
        response = await super().handle_async_request(request)
        if response.is_success:
            await response.aread()
            served = response.json().get("model")
            if served != self.brain:
                raise ValueError(f"Unexpected served model {served!r}")
        return response
