"""User self-service routes: personal skills & chains library, custom
instructions, and persistent memory management.

All endpoints sit under `/api/user/*` or `/api/account/*` (authenticated web
users, strictly scoped to `_owner(request)` — never touching built-ins, admin
custom layers, Python tools, HTTP connectors, or other users' data).
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import yaml
from fastapi import HTTPException, Request

from runtime import paths
from runtime.budget import Budget
from runtime.owner_scope import legacy_owner
from runtime.skills import (
    _parse_frontmatter,
    discover_skills_layered,
    load_skill,
    skills_cache_clear,
)
from runtime.tool_base import ToolContext
from runtime.user_library import atomic_write_text
from tools.chain import engine as chain_engine
from tools.llm.cloud_models import _call_via_litellm
from tools.memory import store as memory_store
from web.routes_studio import (
    _DRAFT_ALIAS,
    _FORMAT_SPECS,
    _NAME_OK,
    _has_errors,
    _strip_fence,
    _validate_chain,
    _validate_skill,
)


def _builtin_skills_dir(runtime) -> str:
    sk = runtime.config.get("skills", {}) or {}
    return str(sk.get("dir") or (runtime.config_path.parent.parent / "skills"))


def _memory_db_path(runtime) -> str:
    return str(((runtime.config.get("tools") or {}).get("memory") or {})
               .get("db_path") or paths.MEMORY_DB)


def _require_named_user(owner: str | None) -> str:
    if not owner or owner in ("_token", "_unknown"):
        raise HTTPException(
            status_code=400,
            detail="personal library and memory require a signed-in user account")
    if paths.user_skills_dir(owner) is None:
        raise HTTPException(status_code=400, detail="invalid account owner")
    return owner


def _check_name(kind: str, name: str) -> str:
    clean = (name or "").strip()
    if not _NAME_OK.match(clean):
        raise HTTPException(
            status_code=400,
            detail=f"invalid {kind} name '{clean}' (letters, digits, dash, underscore)")
    return clean


def _render_skill_md(name: str, description: str, body: str) -> str:
    meta = {"name": name, "description": (description or "").strip()}
    fm = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip()
    clean_body = (body or "").strip()
    return f"---\n{fm}\n---\n\n{clean_body}\n" if clean_body else f"---\n{fm}\n---\n"


def _steps_to_yaml(description: str, steps: list[dict[str, Any]]) -> str:
    out_steps: list[dict[str, Any]] = []
    for i, st in enumerate(steps or []):
        if not isinstance(st, dict):
            continue
        sid = str(st.get("id") or f"step_{i + 1}").strip()
        kind = "agent" if str(st.get("kind") or "").lower() == "agent" else "prompt"
        text = str(st.get("text") or st.get(kind) or "").strip()
        entry: dict[str, Any] = {"id": sid, kind: text}
        model = str(st.get("model") or "").strip()
        if model:
            entry["model"] = model
        if kind == "agent":
            tools = st.get("tools")
            if isinstance(tools, str):
                tools = [t.strip() for t in tools.split(",") if t.strip()]
            if isinstance(tools, list) and tools:
                entry["tools"] = [str(t).strip() for t in tools if str(t).strip()]
        else:
            sys_txt = str(st.get("system") or "").strip()
            if sys_txt:
                entry["system"] = sys_txt
            fmt = str(st.get("format") or "").strip()
            if fmt:
                entry["format"] = fmt
            if st.get("think") is not None:
                entry["think"] = bool(st["think"])
        out_steps.append(entry)
    doc: dict[str, Any] = {"description": (description or "").strip(), "steps": out_steps}
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)


def _parse_chain_steps(raw_yaml: str) -> tuple[str, list[dict[str, Any]]]:
    try:
        raw = yaml.safe_load(raw_yaml)
    except yaml.YAMLError:
        return "", []
    if not isinstance(raw, dict):
        return "", []
    desc = str(raw.get("description") or "").strip()
    parsed: list[dict[str, Any]] = []
    for st in raw.get("steps") or []:
        if not isinstance(st, dict):
            continue
        kind = "agent" if st.get("agent") else "prompt"
        item: dict[str, Any] = {
            "id": str(st.get("id") or ""),
            "kind": kind,
            "text": str(st.get(kind) or ""),
            "model": str(st.get("model") or ""),
        }
        if kind == "agent":
            tools = st.get("tools")
            item["tools"] = list(tools) if isinstance(tools, list) else []
        else:
            item["system"] = str(st.get("system") or "")
            item["format"] = str(st.get("format") or "")
            if st.get("think") is not None:
                item["think"] = bool(st["think"])
        parsed.append(item)
    return desc, parsed


def _register_library_routes(app, s) -> None:
    runtime = s.runtime
    _owner = s._owner

    @app.get("/api/user/library")
    async def user_library(request: Request):
        owner = _owner(request)
        u_sk_dir = paths.user_skills_dir(owner)
        u_ch_dir = paths.user_chains_dir(owner)
        skills = discover_skills_layered(
            _builtin_skills_dir(runtime), paths.CUSTOM_SKILLS_DIR, user_dir=u_sk_dir)
        skill_rows = [
            {
                "name": sk["name"],
                "description": sk["description"],
                "origin": sk["origin"],
                "editable": sk["origin"] == "user",
            }
            for sk in skills.values()
            if not sk.get("draft")
        ]
        chains = chain_engine.list_chains(runtime.config, user_dir=u_ch_dir)
        chain_rows = [
            {
                "name": c["name"],
                "description": c.get("description") or "",
                "steps": c.get("steps", 0),
                "origin": c.get("origin", "builtin"),
                "editable": c.get("origin") == "user",
                **({"error": c["error"]} if "error" in c else {}),
            }
            for c in chains
        ]
        return {"skills": skill_rows, "chains": chain_rows}

    @app.get("/api/user/skills/{name}")
    async def user_skill_get(name: str, request: Request):
        name = _check_name("skill", name)
        u_sk_dir = paths.user_skills_dir(_owner(request))
        skills = discover_skills_layered(
            _builtin_skills_dir(runtime), paths.CUSTOM_SKILLS_DIR, user_dir=u_sk_dir)
        sk = skills.get(name)
        if not sk or sk.get("draft"):
            raise HTTPException(status_code=404, detail=f"no skill '{name}'")
        content = Path(sk["skill_md"]).read_text(encoding="utf-8", errors="replace")
        return {
            "name": sk["name"],
            "description": sk["description"],
            "body": sk["body"],
            "content": content,
            "origin": sk["origin"],
            "editable": sk["origin"] == "user",
            "resources": sk["resources"],
        }

    @app.put("/api/user/skills/{name}")
    async def user_skill_put(name: str, req: dict, request: Request):
        owner = _require_named_user(_owner(request))
        name = _check_name("skill", name)
        body_req = req or {}
        if body_req.get("content") is not None:
            content = str(body_req["content"])
        else:
            content = _render_skill_md(
                name, str(body_req.get("description") or ""),
                str(body_req.get("body") or ""))
        errors = _validate_skill(name, content)
        if _has_errors(errors):
            raise HTTPException(
                status_code=400,
                detail="; ".join(e for e in errors if not e.startswith("warning:")))
        udir = paths.user_skills_dir(owner)
        assert udir is not None
        target = udir / name
        target.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target / "SKILL.md", content)
        skills_cache_clear()
        return {"ok": True, "name": name, "origin": "user"}

    @app.delete("/api/user/skills/{name}")
    async def user_skill_delete(name: str, request: Request):
        owner = _require_named_user(_owner(request))
        name = _check_name("skill", name)
        udir = paths.user_skills_dir(owner)
        assert udir is not None
        target = udir / name
        if not target.is_dir():
            all_sk = discover_skills_layered(
                _builtin_skills_dir(runtime), paths.CUSTOM_SKILLS_DIR)
            if name in all_sk:
                raise HTTPException(
                    status_code=403,
                    detail=f"skill '{name}' is shared/builtin — only your personal skills can be deleted")
            raise HTTPException(status_code=404, detail=f"no personal skill '{name}'")
        shutil.rmtree(target)
        skills_cache_clear()
        return {"ok": True, "deleted": name}

    @app.get("/api/user/chains/{name}")
    async def user_chain_get(name: str, request: Request):
        name = _check_name("chain", name)
        u_ch_dir = paths.user_chains_dir(_owner(request))
        candidates: list[tuple[Path, str]] = []
        if u_ch_dir is not None:
            candidates.append((u_ch_dir / f"{name}.yaml", "user"))
        candidates.append((paths.CUSTOM_CHAINS_DIR / f"{name}.yaml", "custom"))
        candidates.append((chain_engine.chains_dir(runtime.config) / f"{name}.yaml", "builtin"))
        found = next(((p, o) for p, o in candidates if p.is_file()), None)
        if found is None:
            raise HTTPException(status_code=404, detail=f"no chain '{name}'")
        path, origin = found
        content = path.read_text(encoding="utf-8", errors="replace")
        desc, steps = _parse_chain_steps(content)
        return {
            "name": name,
            "description": desc,
            "steps": steps,
            "content": content,
            "origin": origin,
            "editable": origin == "user",
        }

    @app.put("/api/user/chains/{name}")
    async def user_chain_put(name: str, req: dict, request: Request):
        owner = _require_named_user(_owner(request))
        name = _check_name("chain", name)
        body_req = req or {}
        if body_req.get("content") is not None:
            content = str(body_req["content"])
        else:
            content = _steps_to_yaml(
                str(body_req.get("description") or ""),
                body_req.get("steps") or [])
        errors = _validate_chain(name, content)
        if _has_errors(errors):
            raise HTTPException(
                status_code=400,
                detail="; ".join(e for e in errors if not e.startswith("warning:")))
        udir = paths.user_chains_dir(owner)
        assert udir is not None
        udir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(udir / f"{name}.yaml", content)
        return {"ok": True, "name": name, "origin": "user"}

    @app.delete("/api/user/chains/{name}")
    async def user_chain_delete(name: str, request: Request):
        owner = _require_named_user(_owner(request))
        name = _check_name("chain", name)
        udir = paths.user_chains_dir(owner)
        assert udir is not None
        target = udir / f"{name}.yaml"
        if not target.is_file():
            if ((paths.CUSTOM_CHAINS_DIR / f"{name}.yaml").is_file()
                    or (chain_engine.chains_dir(runtime.config) / f"{name}.yaml").is_file()):
                raise HTTPException(
                    status_code=403,
                    detail=f"chain '{name}' is shared/builtin — only your personal chains can be deleted")
            raise HTTPException(status_code=404, detail=f"no personal chain '{name}'")
        target.unlink()
        return {"ok": True, "deleted": name}

    @app.post("/api/user/library/draft")
    async def user_library_draft(req: dict, request: Request):
        owner = _require_named_user(_owner(request))
        body_req = req or {}
        kind = str(body_req.get("kind") or "").strip().lower()
        if kind not in ("skill", "chain"):
            raise HTTPException(status_code=400, detail="kind must be 'skill' or 'chain'")
        desc = str(body_req.get("description") or "").strip()
        if not desc:
            raise HTTPException(status_code=400, detail="description may not be empty")
        wgs = load_skill(_builtin_skills_dir(runtime), "writing-great-skills") or {}
        guide = (wgs.get("instructions") or "").strip() if kind == "skill" else ""
        system = (
            f"You are drafting a personal {kind} for a JayNet user. Output ONLY "
            "the artifact's file content — no prose, no explanation, no markdown "
            "code fences.\n\n"
        )
        if guide:
            system += guide + "\n\n"
        system += "## Target format\n" + _FORMAT_SPECS[kind]
        ctx = ToolContext(
            request_id="user-library-draft", config=runtime.config,
            budget=Budget(max_iterations=1, max_wall_clock_s=60.0,
                          max_cost_usd=0.0, max_total_tokens=32000),
            owner=owner, is_admin=False)
        res = await _call_via_litellm(_DRAFT_ALIAS, desc, None, system, False, None, ctx)
        if res.status != "ok":
            raise HTTPException(
                status_code=502,
                detail=f"draft via {_DRAFT_ALIAS} failed: {res.error or 'unknown error'}")
        draft = _strip_fence(str(res.result or ""))
        parsed: dict[str, Any] = {}
        if kind == "skill":
            meta, body = _parse_frontmatter(draft)
            parsed = {
                "name": str(meta.get("name") or "").strip(),
                "description": str(meta.get("description") or "").strip(),
                "body": body.strip(),
            }
        else:
            ch_desc, steps = _parse_chain_steps(draft)
            parsed = {"description": ch_desc, "steps": steps}
        return {"draft": draft, "parsed": parsed}


def _register_instructions_routes(app, s) -> None:
    users = s.users
    _user = s._user

    @app.get("/api/account/instructions")
    async def get_instructions(request: Request):
        u = _user(request)
        if u["username"] == "_token":
            return {"about": "", "style": ""}
        return users.get_custom_instructions(u["username"])

    @app.post("/api/account/instructions")
    async def set_instructions(req: dict, request: Request):
        u = _user(request)
        if u["username"] == "_token":
            raise HTTPException(status_code=400,
                                detail="custom instructions require a user account")
        body = req or {}
        users.set_custom_instructions(
            u["username"],
            about=str(body.get("about") or ""),
            style=str(body.get("style") or ""),
        )
        return {"ok": True, **users.get_custom_instructions(u["username"])}


def _register_memory_routes(app, s) -> None:
    runtime = s.runtime
    _owner = s._owner

    @app.get("/api/user/memory")
    async def list_memory(request: Request, q: str = "", kind: str = "",
                          limit: int = 100, offset: int = 0):
        owner = _require_named_user(_owner(request))
        return memory_store.list_for_owner(
            _memory_db_path(runtime), owner,
            query=q, kind=kind, limit=limit, offset=offset,
            legacy=legacy_owner(runtime.config))

    @app.post("/api/user/memory")
    async def create_memory(req: dict, request: Request):
        owner = _require_named_user(_owner(request))
        body = req or {}
        content = str(body.get("content") or "").strip()
        if not content:
            raise HTTPException(status_code=400, detail="content is required")
        item = memory_store.create_for_owner(
            _memory_db_path(runtime), owner,
            content=content,
            kind=str(body.get("kind") or "note"),
            tags=str(body.get("tags") or ""),
            source=str(body.get("source") or "user"),
            legacy=legacy_owner(runtime.config))
        return {"ok": True, "item": item}

    @app.put("/api/user/memory/{entry_id}")
    async def update_memory(entry_id: int, req: dict, request: Request):
        owner = _require_named_user(_owner(request))
        body = req or {}
        content = str(body.get("content") or "").strip()
        if not content:
            raise HTTPException(status_code=400, detail="content is required")
        item = memory_store.update_for_owner(
            _memory_db_path(runtime), owner, entry_id,
            content=content,
            kind=str(body["kind"]) if "kind" in body else None,
            tags=str(body["tags"]) if "tags" in body else None,
            legacy=legacy_owner(runtime.config))
        if item is None:
            raise HTTPException(status_code=404, detail="memory entry not found")
        return {"ok": True, "item": item}

    @app.delete("/api/user/memory/{entry_id}")
    async def delete_memory(entry_id: int, request: Request):
        owner = _require_named_user(_owner(request))
        ok = memory_store.delete_for_owner(
            _memory_db_path(runtime), owner, entry_id,
            legacy=legacy_owner(runtime.config))
        if not ok:
            raise HTTPException(status_code=404, detail="memory entry not found")
        return {"ok": True, "deleted": entry_id}

    @app.delete("/api/user/memory")
    async def clear_memory(request: Request):
        owner = _require_named_user(_owner(request))
        n = memory_store.delete_owner(_memory_db_path(runtime), owner)
        return {"ok": True, "deleted": n}


def register(app, s) -> None:
    _register_library_routes(app, s)
    _register_instructions_routes(app, s)
    _register_memory_routes(app, s)
