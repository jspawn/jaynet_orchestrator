"""Bounded checks for concrete tool schemas. Never coerce model arguments."""
import math

_TYPES = {
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: type(v) is int,
    "number": lambda v: type(v) is int or (isinstance(v, float) and math.isfinite(v)),
    "string": lambda v: isinstance(v, str),
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "null": lambda v: v is None,
}


def _object_issue(schema, value, path, depth):
    props = schema.get("properties", {})
    if not isinstance(props, dict):
        return None
    required = schema.get("required")
    if isinstance(required, list):
        for key in required:
            if isinstance(key, str) and key not in value:
                return f"Missing required argument {path + key!r}. Supply the user's value or ask for it."
    for key, item in value.items():
        if not isinstance(key, str):
            return "Argument keys must be strings."
        if key not in props and schema.get("additionalProperties") is False:
            return f"Unknown argument {path + key!r}. Use only declared fields."
        field = props.get(key, schema.get("additionalProperties"))
        if issue := argument_issue(field, item, path + key, depth + 1):
            return issue
    return None


def argument_issue(schema, value, path="", depth=0):
    """Return one actionable problem, leaving unions and custom schemas to the tool."""
    if depth > 24:
        return "Tool arguments exceed the supported nesting depth."
    if not isinstance(schema, dict) or any(k in schema for k in ("oneOf", "anyOf", "$ref")):
        return None
    if value is None and schema.get("nullable") is True:
        return None
    kind = schema.get("type")
    if isinstance(kind, str) and kind in _TYPES and not _TYPES[kind](value):
        expected = "an unquoted JSON boolean (true or false)" if kind == "boolean" else f"JSON {kind}"
        return f"Argument {path!r} requires {expected}."
    # Model lists are discovery hints. The model resolver also accepts
    # live aliases registered after the schema was presented.
    choices = None if path == "model" else schema.get("enum")
    if isinstance(choices, list) and choices and not any(
            value == x and isinstance(value, bool) == isinstance(x, bool) for x in choices):
        return f"Argument {path!r} must be one of the declared choices."
    if isinstance(value, dict):
        return _object_issue(schema, value, path + "." if path else "", depth)
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            if issue := argument_issue(schema["items"], item, f"{path}[{i}]", depth + 1):
                return issue
    return None
