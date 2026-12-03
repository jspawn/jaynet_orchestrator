"""Owner-scoped JSON stores for personal prompt templates, personas, and
read-only HTTP MCP servers.

Files live under `JAYNET_DATA/user-custom/<owner>/{prompts,personas,mcp}.json`,
so they inherit the exact same owner isolation and account-deletion cleanup as
personal skills & chains.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from runtime import paths

_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")


def valid_slug(name: str) -> bool:
    return bool(_SLUG_RE.match((name or "").strip()))


def _store_path(owner: str | None, filename: str) -> Path | None:
    root = paths.user_custom_root(owner)
    return (root / filename) if root is not None else None


def _read_map(owner: str | None, filename: str) -> dict[str, dict[str, Any]]:
    p = _store_path(owner, filename)
    if p is None or not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    except (OSError, json.JSONDecodeError):
        return {}
    return {}


def _write_map(owner: str | None, filename: str, data: dict[str, dict[str, Any]]) -> None:
    p = _store_path(owner, filename)
    if p is None:
        raise ValueError("invalid owner")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def extract_variables(template: str) -> list[str]:
    seen: list[str] = []
    for m in _VAR_RE.finditer(template or ""):
        v = m.group(1)
        if v not in seen:
            seen.append(v)
    return seen


# ---- Prompt templates ------------------------------------------------------

def list_prompts(owner: str | None) -> list[dict[str, Any]]:
    data = _read_map(owner, "prompts.json")
    return [
        {**v, "name": k, "variables": extract_variables(str(v.get("template") or ""))}
        for k, v in sorted(data.items())
    ]


def get_prompt(owner: str | None, name: str) -> dict[str, Any] | None:
    data = _read_map(owner, "prompts.json")
    v = data.get(name)
    if not v:
        return None
    return {**v, "name": name, "variables": extract_variables(str(v.get("template") or ""))}


def save_prompt(owner: str, name: str, *, title: str = "",
                description: str = "", template: str = "") -> dict[str, Any]:
    data = _read_map(owner, "prompts.json")
    entry = {
        "name": name,
        "title": (title or name).strip()[:120],
        "description": (description or "").strip()[:300],
        "template": (template or "").strip()[:8000],
    }
    data[name] = entry
    _write_map(owner, "prompts.json", data)
    return {**entry, "variables": extract_variables(entry["template"])}


def delete_prompt(owner: str, name: str) -> bool:
    data = _read_map(owner, "prompts.json")
    if name not in data:
        return False
    del data[name]
    _write_map(owner, "prompts.json", data)
    return True


# ---- Personas / Assistants -------------------------------------------------

def list_personas(owner: str | None) -> list[dict[str, Any]]:
    data = _read_map(owner, "personas.json")
    return [{**v, "name": k} for k, v in sorted(data.items())]


def get_persona(owner: str | None, name: str) -> dict[str, Any] | None:
    data = _read_map(owner, "personas.json")
    v = data.get(name)
    return ({**v, "name": name} if v else None)


def save_persona(owner: str, name: str, *, title: str = "", icon: str = "✦",
                 description: str = "", instructions: str = "",
                 model: str = "", skills: list[str] | None = None,
                 tools: list[str] | None = None) -> dict[str, Any]:
    data = _read_map(owner, "personas.json")
    clean_skills = [str(s).strip()[:64] for s in (skills or []) if str(s).strip()][:12]
    clean_tools = [str(t).strip()[:64] for t in (tools or []) if str(t).strip()][:40]
    entry = {
        "name": name,
        "title": (title or name).strip()[:120],
        "icon": (icon or "✦").strip()[:8] or "✦",
        "description": (description or "").strip()[:300],
        "instructions": (instructions or "").strip()[:4000],
        "model": (model or "").strip()[:120],
        "skills": clean_skills,
        "tools": clean_tools,
    }
    data[name] = entry
    _write_map(owner, "personas.json", data)
    return entry


def delete_persona(owner: str, name: str) -> bool:
    data = _read_map(owner, "personas.json")
    if name not in data:
        return False
    del data[name]
    _write_map(owner, "personas.json", data)
    return True


# ---- Personal HTTP-only MCP servers ----------------------------------------

def list_user_mcp(owner: str | None) -> list[dict[str, Any]]:
    data = _read_map(owner, "mcp.json")
    return [{**v, "name": k, "transport": "http", "confirm": True}
            for k, v in sorted(data.items())]


def get_user_mcp(owner: str | None, name: str) -> dict[str, Any] | None:
    data = _read_map(owner, "mcp.json")
    v = data.get(name)
    return ({**v, "name": name, "transport": "http", "confirm": True} if v else None)


def save_user_mcp(owner: str, name: str, *, url: str,
                  description: str = "") -> dict[str, Any]:
    data = _read_map(owner, "mcp.json")
    entry = {
        "name": name,
        "url": url.strip()[:500],
        "description": (description or "").strip()[:300],
        "transport": "http",
        "confirm": True,
    }
    data[name] = entry
    _write_map(owner, "mcp.json", data)
    return entry


def delete_user_mcp(owner: str, name: str) -> bool:
    data = _read_map(owner, "mcp.json")
    if name not in data:
        return False
    del data[name]
    _write_map(owner, "mcp.json", data)
    return True
