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
    return ("Before the first call, check what the function and its parameters actually support. "
            "A URL parameter for one service does not grant access to other APIs. "
            "If no function applies, explain the gap without a trial call. Otherwise use a "
            "supplied or documented endpoint. Copy each explicit field literally. Do not expand "
            "an address with inferred city or country details. Preserve names, codes and units "
            "unless the schema requires conversion. Avoid retrying successful calls with guesses.")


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
        elif name == "agent.fanout":
            fn["description"] = ("Run distinct public research tasks in parallel. Omit model and strength "
                                 "for automatic live swarm selection. Each child has a separate "
                                 "research_dir. Merge evidence across candidates before answering.")
            if "tools" in props:
                props["tools"]["description"] = "Optional subset of your public tools for all workers."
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


_EXPLICIT = re.compile(
    r"\s*(?:please\s+)?(?:use|call|invoke)\s+(`?)([\w-]+(?:\.[\w-]+)+)\1\s+"
    r"(exactly once|first)\b", re.I)
_CONDITIONAL = re.compile(r"\b(?:if|unless|when|after|before|or|optional(?:ly)?|instead)\b", re.I)


def requested_tool(request):
    """Only a leading directive with explicit order or count can narrow turn one."""
    match = _EXPLICIT.match(request) if isinstance(request, str) else None
    if not match or _CONDITIONAL.search(re.split(r"[.!?]\s|\n", request[match.end():], maxsplit=1)[0]):
        return None, False
    return match[2], match[3].lower() == "exactly once"


def prepare(schemas, registry, config, request, provider, history, depth, extra):
    guard = config.get("loop_guard") or {}
    focus = clarification(schemas, request, provider, history, guard) if not depth else []
    advice = ("First use ask.user to identify the exact target before searching or deleting."
              if focus else guidance(schemas, registry, guard))
    if not depth and not focus:
        name, once = requested_tool(request)
        focus = [s for s in schemas if s["function"]["name"] == name]
        if focus and once:
            advice = (advice + " Use the requested tool once. After success, use its result "
                      "without repeating the call or substituting another tool.").strip()
    if advice:
        extra = ((extra or "") + "\n" + advice).strip()
    return focus, extra


def presented(schemas, public):
    return public_schemas(schemas) if public else schemas


def _api_scope(properties):
    """A URL field may describe a specific service behind a generic GET name."""
    field = properties.get("url")
    if not isinstance(field, dict):
        return ""
    text = field.get("description") or ""
    if not isinstance(text, str):
        return ""
    prose = re.sub(r"https?://\S+", "", text, flags=re.I)
    if not re.search(r"\bAPI\b", prose, re.I):
        return ""
    if re.search(r"\b(?:example|examples|any URL)\b|e\.g\.", prose, re.I):
        return ""
    return text


def _city_region(properties):
    location = properties.get("location")
    if not isinstance(location, dict) or location.get("type") != "string":
        return False
    if any(k in location for k in ("enum", "const", "pattern")):
        return False
    return bool(re.search(r"\bcity\s*,\s*(?:state|province|region)\b",
                          str(location.get("description", "")), re.I))


def emphasize_fields(schemas, config):
    """Highlight constraints in the tool's own description, keeping arguments intact."""
    if not (config.get("loop_guard") or {}).get("function_guidance", True):
        return schemas
    out = []
    for schema in schemas:
        fn = schema["function"]
        props = (fn.get("parameters") or {}).get("properties") or {}
        if not isinstance(props, dict):
            out.append(schema)
            continue
        notes = []
        scope = _api_scope(props)
        if scope:
            notes.append("Service scope from the url field — " + scope[:400] +
                         " Skip this function for other services, even if the HTTP method matches.")
        if _city_region(props):
            notes.append("When the user supplies a city and region together, copy the entire pair "
                         "into location. Keep the given region and omit extra country suffixes. "
                         "Follow any required codes or enumerated units.")
        flags = [k for k, v in props.items() if isinstance(v, dict) and v.get("type") == "boolean"]
        if flags:
            notes.append("Use unquoted JSON true or false for " + ", ".join(flags) + ".")
        literal = [k for k in props if k.lower() in {"loc", "location", "address", "destination",
                                                     "pickup_address", "origin"}]
        if literal and not _city_region(props):
            notes.append("Copy " + ", ".join(literal) + " exactly as supplied, including "
                         "abbreviations. Only convert when required by this schema.")
        if any(isinstance(v, dict) and v.get("properties") for v in props.values()):
            notes.append("Check required nested fields. Keep structured values in their own "
                         "fields even when also mentioned in a free-text note.")
        if not notes:
            out.append(schema)
            continue
        note = "\n".join(notes)
        out.append({**schema, "function": {**fn, "description": note + "\n" + (fn.get("description") or "")}})
    return out


def _host(url):
    from urllib.parse import urlsplit
    try:
        return (urlsplit(str(url)).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _different_service(scope, url, request):
    """A documentation host is a clue for review, never an authorization rule."""
    host = _host(url)
    if not scope or not host:
        return False

    def hosts(text):
        return {_host(u.rstrip(".,;:!?)]>")) for u in re.findall(r"https?://\S+", text, re.I)} - {""}

    documented = hosts(scope)
    if len(documented) != 1 or host in hosts(request):
        return False
    domain = next(iter(documented))
    if domain.startswith("docs.") and host == "api." + domain[5:]:
        return False
    return host != domain and not host.endswith("." + domain) and not domain.endswith("." + host)


def _changed_region(location, request):
    """Only flag a city matching one explicit, unambiguous user-supplied pair."""
    if not isinstance(location, str) or not location.strip():
        return False
    city = location.split(",")[0].strip()
    if not city or len(city) > 100:
        return False
    # Capitalized place words stop at the next preposition or punctuation.
    word = r"[A-ZÀ-ÖØ-Þ][\w'’-]*"
    pattern = rf"(?<!\w)(?i:{re.escape(city)})\s*,\s*({word}(?:[ \t]+{word}){{0,3}})"
    regions = {m.casefold() for m in re.findall(pattern, request)}
    if len(regions) != 1:
        return False
    parts = [x.strip().casefold() for x in location.split(",")]
    # A compact region code may satisfy a schema asking for abbreviations.
    if len(parts) == 2 and re.fullmatch(r"[A-Z]{2,3}", location.split(",")[1].strip()):
        return False
    return parts[1:] != [next(iter(regions))]


def argument_hint(tool, args, request):
    """Check echoed proposals only. Never suggest repeating a real operation."""
    if (not isinstance(tool, RecordingStubTool) or tool.has_canned_result
            or not isinstance(args, dict) or not isinstance(request, str)):
        return None
    props = tool.parameters.get("properties") or {}
    if not isinstance(props, dict):
        return None
    if _different_service(_api_scope(props), args.get("url"), request):
        return ("The proposed host differs from the service documented in the url field. "
                "The echo contains no retrieved data. If that service cannot answer the request, "
                "stop and explain the missing capability. Do not guess another endpoint.")
    if _city_region(props) and _changed_region(args.get("location"), request):
        return ("The proposed location differs from the city and region supplied together "
                "in the request. Recheck the pair verbatim, including the region and no added "
                "country. Keep the other supplied values unchanged.")
    return None
