"""Local model readiness and transport failures for unattended evaluation."""
from __future__ import annotations

import asyncio
import logging
import re

log = logging.getLogger(__name__)
READY_TIMEOUT_S = 150.0
POLL_S = 2.0


class GenerationAborted(RuntimeError):
    """An explicit backend abort delivered inside an otherwise successful response."""


def check_abort(data):
    choices = data.get("choices") or []
    error = str(data.get("error") or "").lower()
    if ((choices and choices[0].get("finish_reason") == "abort")
            or "upstream generation aborted" in error or "engine aborted the request" in error):
        raise GenerationAborted("model server aborted generation")


def interrupted(error: object) -> bool:
    """Recognise runtime transport errors, never arbitrary model or tool output."""
    text = str(error or "").removeprefix("[Internal error: ").removeprefix("RuntimeError: ")
    if text.startswith(("GenerationAborted:", "ConnectError:", "ConnectTimeout:", "ReadError:", "RemoteProtocolError:")):
        return True
    if not re.match(r"LiteLLM 5\d\d for model ", text):
        return False
    return any(marker in text.lower() for marker in (
        "connection error", "connection refused", "all connection attempts failed",
        "engine aborted the request", "upstream generation aborted", "server disconnected",
    ))


def brain_preset(config, model):
    """Pin the requested local slot. Never poll a specialist or a cloud variant."""
    from runtime.preset_store import preset_name_for_alias, slot_preset_name
    name = slot_preset_name(config, "brain")
    if not name or preset_name_for_alias(config, model) != name:
        return None
    preset = (config.get("models", {}).get("presets") or {}).get(name) or {}
    if preset.get("port") and not preset.get("remote_host"):
        return name
    return None


async def ready(config, model, stop=None):
    """Poll the actual /v1/models identity without the live-slot cache or a generation."""
    from tools.model.catalog import live_preset
    name = brain_preset(config, model)
    if not name:
        return True
    deadline = asyncio.get_running_loop().time() + READY_TIMEOUT_S
    while not (stop and stop()):
        if await live_preset(config, name):
            return True
        left = deadline - asyncio.get_running_loop().time()
        if left <= 0:
            log.warning("eval brain %s did not become ready", name)
            return False
        await asyncio.sleep(min(left, POLL_S))
    return False


async def before_retry(config, model, exc):
    """After ordinary backoff and outside the model semaphore."""
    from runtime.eval_integrity import ACTIVE
    state = ACTIVE.get()
    if state is None or not interrupted(f"{type(exc).__name__}: {exc}"):
        return
    if not await ready(config, model):
        state.backend_unavailable = True
        raise exc
