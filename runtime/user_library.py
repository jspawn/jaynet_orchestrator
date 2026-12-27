"""Owner-scoped JSON stores for personal prompt templates, personas, and
read-only HTTP MCP servers.

Files live under `JAYNET_DATA/user-custom/<owner>/{prompts,personas,mcp}.json`,
so they inherit the exact same owner isolation and account-deletion cleanup as
personal skills & chains.

Persistence is serialized per-file via a process lock and written atomically
through a same-directory temp file + `os.replace()` (audit B7). Corrupt JSON
files are quarantined as `<file>.corrupt.<ts>` instead of silently dropped.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from runtime import paths

_log = logging.getLogger(__name__)
_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")

_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}


def _file_lock(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        lk = _LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _LOCKS[key] = lk
        return lk


def atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text atomically via a unique same-dir temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    import tempfile
    fd, name = tempfile.mkstemp(dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def valid_slug(name: str) -> bool:
    return bool(_SLUG_RE.match((name or "").strip()))


def _store_path(owner: str | None, filename: str) -> Path | None:
    root = paths.user_custom_root(owner)
    return (root / filename) if root is not None else None


def _quarantine_corrupt(p: Path) -> Path:
    bak = p.with_name(f"{p.name}.corrupt.{int(time.time())}.{uuid.uuid4().hex[:6]}")
    try:
        shutil.copy2(p, bak)
    except OSError:
        pass
    return bak


def _read_map_unlocked(p: Path, *, strict: bool = False) -> dict[str, dict[str, Any]]:
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        raise json.JSONDecodeError("expected JSON object", "", 0)
    except json.JSONDecodeError as e:
        bak = _quarantine_corrupt(p)
        _log.warning("corrupt personal store %s preserved at %s: %s", p, bak, e)
        if strict:
            raise ValueError(
                f"personal store {p.name} is corrupt (backup preserved at {bak.name})") from e
        return {}
    except OSError:
        return {}


def _read_map(owner: str | None, filename: str) -> dict[str, dict[str, Any]]:
    p = _store_path(owner, filename)
    if p is None:
        return {}
    with _file_lock(p):
        return _read_map_unlocked(p, strict=False)


def _mutate_map(owner: str, filename: str, mutator) -> Any:
    p = _store_path(owner, filename)
    if p is None:
        raise ValueError("invalid owner")
    with _file_lock(p):
        data = _read_map_unlocked(p, strict=True)
        result = mutator(data)
        atomic_write_text(p, json.dumps(data, indent=2, ensure_ascii=False))
        return result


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
    entry = {
        "name": name,
        "title": (title or name).strip()[:120],
        "description": (description or "").strip()[:300],
        "template": (template or "").strip()[:8000],
    }

    def _apply(data: dict[str, dict[str, Any]]) -> dict[str, Any]:
        data[name] = entry
        return {**entry, "variables": extract_variables(entry["template"])}

    return _mutate_map(owner, "prompts.json", _apply)


def delete_prompt(owner: str, name: str) -> bool:
    p = _store_path(owner, "prompts.json")
    if p is None:
        return False
    with _file_lock(p):
        data = _read_map_unlocked(p, strict=True)
        if name not in data:
            return False
        del data[name]
        atomic_write_text(p, json.dumps(data, indent=2, ensure_ascii=False))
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

    def _apply(data: dict[str, dict[str, Any]]) -> dict[str, Any]:
        data[name] = entry
        return entry

    return _mutate_map(owner, "personas.json", _apply)


def delete_persona(owner: str, name: str) -> bool:
    p = _store_path(owner, "personas.json")
    if p is None:
        return False
    with _file_lock(p):
        data = _read_map_unlocked(p, strict=True)
        if name not in data:
            return False
        del data[name]
        atomic_write_text(p, json.dumps(data, indent=2, ensure_ascii=False))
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
    entry = {
        "name": name,
        "url": url.strip()[:500],
        "description": (description or "").strip()[:300],
        "transport": "http",
        "confirm": True,
    }

    def _apply(data: dict[str, dict[str, Any]]) -> dict[str, Any]:
        data[name] = entry
        return entry

    return _mutate_map(owner, "mcp.json", _apply)


def delete_user_mcp(owner: str, name: str) -> bool:
    p = _store_path(owner, "mcp.json")
    if p is None:
        return False
    with _file_lock(p):
        data = _read_map_unlocked(p, strict=True)
        if name not in data:
            return False
        del data[name]
        atomic_write_text(p, json.dumps(data, indent=2, ensure_ascii=False))
        return True
