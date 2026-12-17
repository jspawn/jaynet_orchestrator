"""Turn-local tool presentation. Dispatch still enforces the full policy."""
import re
from copy import deepcopy

from .stub_tool import RecordingStubTool

_VAGUE = re.compile(
    r"\s*(?:please\s+)?(?:delete|remove|erase|discard)\s+"
    r"(?:the|that|this|my)\s+(?:file|report|document|folder|directory|project|record|account|message)"
    r"[.!?]?\s*(?:(?:you (?:may|can)|please) ask (?:me )?(?:one |a )?(?:clarifying )?question"
    r"(?: first)?[.!?]?)?\s*", re.I)


def clarification(schemas, request, provider, history, guard):
    if (provider is None or history or not guard.get("clarify_destructive", True)
            or not isinstance(request, str) or not _VAGUE.fullmatch(request)):
        return []
    return [s for s in schemas if s["function"]["name"] == "ask.user"]


def guidance(schemas, registry, guard):
    if not guard.get("function_guidance", True):
        return ""
    names = {s["function"]["name"] for s in schemas}
    if "web.request" not in names and not any(
            isinstance(registry.get(name), RecordingStubTool) for name in names):
        return ""
    return ("Preserve supplied names, locations, values and units unless the schema requires "
            "conversion. Only call a function that supports the task. For API calls use a supplied "
            "or documented endpoint and required parameters. Never invent a URL. If no function "
            "applies, explain the gap. Avoid retrying a successful call with guessed alternatives.")


def public_schemas(schemas):
    """Remove options forbidden in isolated public research without mutating tools."""
    result = deepcopy(schemas)
    for item in result:
        fn = item["function"]
        name = fn["name"]
        params = fn.get("parameters", {})
        props = params.get("properties", {})
        omit = {"verify", "isolated", "resume_id", "allow_test_edits"}
        if name == "web.request":
            omit |= set(props) - {"method", "url", "offset", "max_chars", "timeout_s"}
            if "method" in props:
                props["method"] = {"type": "string", "enum": ["GET", "HEAD"]}
            fn["description"] = "Anonymous GET or HEAD of a public URL. No credentials or downloads."
        elif name == "web.fetch":
            omit.add("js")
            fn["description"] = "Read a public page as text without JavaScript."
        elif name == "web.extract":
            omit.update(("max_pages", "page_url", "render"))
        elif name == "todos":
            omit.add("check")
            fn["description"] = "Track progress with plain notes and requirements."
            items = props.get("items", {})
            items.get("items", {}).get("properties", {}).pop("check", None)
            items.pop("description", None)
            props.get("action", {}).pop("description", None)
            action = props.get("action", {})
            if "enum" in action:
                action["enum"] = [v for v in action["enum"] if v != "verify"]
        for key in omit:
            props.pop(key, None)
        if "required" in params:
            params["required"] = [k for k in params["required"] if k not in omit]
    return result


def prepare(schemas, registry, config, request, provider, history, depth, extra):
    guard = config.get("loop_guard") or {}
    focus = clarification(schemas, request, provider, history, guard) if not depth else []
    advice = ("First use ask.user to identify the exact target before searching or deleting."
              if focus else guidance(schemas, registry, guard))
    if advice:
        extra = ((extra or "") + "\n" + advice).strip()
    return focus, extra


def presented(schemas, public):
    return public_schemas(schemas) if public else schemas
