"""Extended user self-service routes:
- Personal RAG / Knowledge manager (`/api/user/rag/*`)
- Self-service user schedules (`/api/user/schedules*`)
- Personal prompt templates & personas (`/api/user/prompts*`, `/api/user/personas*`)
- Personal HTTP-only MCP servers (`/api/user/mcp*`)
- 1-click chat model switcher (`POST /api/chat/model`)

All endpoints require an authenticated user and are strictly scoped to
`_owner(request)` (never exposing or mutating other users' data).
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

from fastapi import File, Form, HTTPException, Request, UploadFile

from runtime import paths as _paths
from runtime import user_library as ulib
from runtime.budget import Budget
from runtime.scheduler import (
    ScheduleStore,
    ScheduleStoreError,
    parse_cron,
    parse_every,
    parse_when,
)
from runtime.tool_base import ToolContext
from runtime.work_store import WorkStore
from tools.mcp import client as mcp_client
from tools.rag import store as rag_store
from tools.web.search_fetch import ssrf_refusal
from web import projects as PJ
from web.ctx import read_upload_capped
from web.routes_user import _require_named_user


def _rag_db_path(runtime) -> str:
    return str(((runtime.config.get("tools") or {}).get("rag") or {})
               .get("db_path") or _paths.RAG_DB)


def _check_slug(kind: str, name: str) -> str:
    clean = (name or "").strip()
    if not ulib.valid_slug(clean):
        raise HTTPException(
            status_code=400,
            detail=f"invalid {kind} name '{clean}' (letters, digits, dash, underscore)")
    return clean


def _register_rag_routes(app, s) -> None:
    runtime = s.runtime
    _owner = s._owner
    max_mb = min(int(getattr(s, "max_upload_mb", 25)), 25)

    @app.get("/api/user/rag/collections")
    async def user_rag_collections(request: Request):
        owner = _require_named_user(_owner(request))
        cols = rag_store.list_collections_for_owner(_rag_db_path(runtime), owner)
        return {"collections": cols}

    @app.get("/api/user/rag/collections/{collection}")
    async def user_rag_sources(collection: str, request: Request):
        owner = _require_named_user(_owner(request))
        coll = (collection or "").strip()
        if not coll:
            raise HTTPException(status_code=400, detail="collection required")
        sources = rag_store.list_sources_for_owner(_rag_db_path(runtime), owner, coll)
        return {"collection": coll, "sources": sources}

    @app.post("/api/user/rag/index")
    async def user_rag_index(
        request: Request,
        collection: str = Form(...),
        source: str = Form(""),
        text: str = Form(""),
        file: UploadFile | None = File(None),
    ):
        owner = _require_named_user(_owner(request))
        coll = collection.strip()[:80]
        if not coll:
            raise HTTPException(status_code=400, detail="collection name is required")
        content_text = (text or "").strip()
        src_label = (source or "").strip()[:240]
        if file is not None and file.filename:
            raw = await read_upload_capped(
                file, max_mb * 1024 * 1024, f"file exceeds {max_mb} MB limit")
            fname = os.path.basename(file.filename)
            src_label = src_label or fname
            ext = Path(fname).suffix.lower()
            if ext in (".pdf", ".docx", ".xlsx"):
                from tools.doc.extract import extract_text
                with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tf:
                    tf.write(raw)
                    tmp_path = Path(tf.name)
                try:
                    content_text, meta = await asyncio.to_thread(
                        extract_text, tmp_path, max_chars=rag_store._MAX_RAG_CHARS)
                    if meta.get("warning"):
                        raise HTTPException(status_code=400, detail=str(meta["warning"]))
                except ValueError as e:
                    raise HTTPException(status_code=400, detail=str(e)) from None
                finally:
                    tmp_path.unlink(missing_ok=True)
            else:
                content_text = raw[:rag_store._MAX_RAG_CHARS].decode("utf-8", errors="replace")
        if not content_text.strip():
            raise HTTPException(status_code=400, detail="provide text or a readable file")
        ctx = ToolContext(
            request_id="user-rag-index", config=runtime.config,
            budget=Budget(max_iterations=1, max_wall_clock_s=120.0,
                          max_cost_usd=0.0, max_total_tokens=0),
            owner=owner, is_admin=False)
        res = await rag_store.RagIndex().execute(
            {"collection": coll, "text": content_text, "source": src_label or "manual"},
            ctx)
        if res.status != "ok":
            raise HTTPException(status_code=502, detail=res.error or "indexing failed")
        return {"ok": True, **(res.result if isinstance(res.result, dict) else {})}

    @app.delete("/api/user/rag/collections/{collection}")
    async def user_rag_delete_collection(collection: str, request: Request):
        owner = _require_named_user(_owner(request))
        n = rag_store.delete_collection_for_owner(_rag_db_path(runtime), owner, collection)
        return {"ok": True, "deleted_chunks": n}

    @app.delete("/api/user/rag/source")
    async def user_rag_delete_source(collection: str, source: str, request: Request):
        owner = _require_named_user(_owner(request))
        n = rag_store.delete_source_for_owner(
            _rag_db_path(runtime), owner, collection, source)
        return {"ok": True, "deleted_chunks": n}


def _register_user_schedule_routes(app, s) -> None:
    runtime = s.runtime
    users = s.users
    _user = s._user
    _owner = s._owner

    def _sched_store() -> ScheduleStore:
        cfg = (runtime.config.get("tools") or {}).get("schedule", {}) or {}
        return ScheduleStore(cfg.get("store", str(_paths.DATA / "schedules.json")))

    def _work_store() -> WorkStore:
        return WorkStore(s.web_cfg.get("chats_db") or str(_paths.CHATS_DB))

    def _check_sched_perm(request: Request) -> str:
        owner = _require_named_user(_owner(request))
        u = _user(request)
        if not (bool(u.get("is_admin")) or users.get_schedules_allowed(owner)):
            raise HTTPException(
                status_code=403,
                detail="schedules are not enabled for your account (ask an admin to enable them)")
        return owner

    def _view(e: dict) -> dict:
        d = dict(e)
        d.setdefault("last_status", None)
        pid = e.get("project_id")
        if pid:
            meta = PJ.read_meta(s.projects_dir, e.get("owner"), os.path.basename(str(pid)))
            d["project_name"] = (meta or {}).get("name")
        else:
            d["project_name"] = None
        return d

    def _sched_call(fn):
        try:
            return fn()
        except ScheduleStoreError as e:
            raise HTTPException(status_code=503, detail=str(e)) from None

    @app.get("/api/user/schedules")
    async def user_list_schedules(request: Request):
        owner = _require_named_user(_owner(request))
        u = _user(request)
        allowed = bool(u.get("is_admin")) or users.get_schedules_allowed(owner)
        items = [_view(e) for e in _sched_call(lambda: _sched_store().list(owner=owner))]
        return {"allowed": allowed, "schedules": items}

    @app.post("/api/user/schedules")
    async def user_create_schedule(req: dict, request: Request):
        owner = _check_sched_perm(request)
        body = req or {}
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            raise HTTPException(status_code=400, detail="prompt is required")
        kind = str(body.get("kind") or "every").strip().lower()
        entry: dict = {
            "owner": owner, "prompt": prompt[:4000], "kind": kind,
            "project_id": None, "enabled": bool(body.get("enabled", True)),
            "created_by": owner, "auto_approve_tools": [],
        }
        try:
            if kind == "once":
                entry["next_fire"] = parse_when(str(body.get("when") or ""))
            elif kind == "every":
                entry["every_s"] = parse_every(str(body.get("every") or ""))
                entry["next_fire"] = time.time() + entry["every_s"]
            elif kind == "cron":
                entry["cron"] = str(body.get("cron") or "").strip()
                entry["next_fire"] = parse_cron(entry["cron"], time.time())
            else:
                raise HTTPException(
                    status_code=400, detail=f"unknown kind '{kind}' (once|every|cron)")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        pid_raw = str(body.get("project_id") or "").strip()
        if pid_raw:
            pid = os.path.basename(pid_raw)
            if PJ.files_root(s.projects_dir, owner, pid) is None:
                raise HTTPException(status_code=400, detail=f"no such project '{pid}'")
            entry["project_id"] = pid
        saved = _sched_call(lambda: _sched_store().add(entry))
        return {"ok": True, "schedule": _view(saved)}

    @app.put("/api/user/schedules/{sid}")
    async def user_toggle_schedule(sid: str, req: dict, request: Request):
        owner = _check_sched_perm(request)
        store = _sched_store()
        entries = _sched_call(lambda: store.list(owner=owner))
        entry = next((e for e in entries if e.get("id") == sid), None)
        if entry is None:
            raise HTTPException(status_code=404, detail="no such schedule")
        enabled = bool((req or {}).get("enabled", True))
        _sched_call(lambda: store.set_enabled(sid, enabled))
        if not enabled:
            _work_store().cancel_source(sid, "schedule disabled by owner")
        return {"ok": True, "enabled": enabled}

    @app.delete("/api/user/schedules/{sid}")
    async def user_delete_schedule(sid: str, request: Request):
        owner = _require_named_user(_owner(request))
        if not _sched_call(lambda: _sched_store().remove(sid, owner)):
            raise HTTPException(status_code=404, detail="no such schedule")
        _work_store().cancel_source(sid, "schedule deleted by owner")
        return {"ok": True, "deleted": sid}

    @app.get("/api/user/schedules/{sid}/history")
    async def user_schedule_history(sid: str, request: Request):
        owner = _require_named_user(_owner(request))
        entry = next((e for e in _sched_store().list(owner=owner) if e.get("id") == sid), None)
        if entry is None:
            raise HTTPException(status_code=404, detail="no such schedule")
        return {"runs": _work_store().history(schedule_id=sid)}


def _register_prompts_personas_mcp(app, s) -> None:
    runtime = s.runtime
    _owner = s._owner
    _user = s._user

    @app.get("/api/user/prompts")
    async def user_list_prompts(request: Request):
        return {"prompts": ulib.list_prompts(_owner(request))}

    @app.put("/api/user/prompts/{name}")
    async def user_save_prompt(name: str, req: dict, request: Request):
        owner = _require_named_user(_owner(request))
        slug = _check_slug("prompt", name)
        body = req or {}
        tmpl = str(body.get("template") or "").strip()
        if not tmpl:
            raise HTTPException(status_code=400, detail="template is required")
        item = ulib.save_prompt(
            owner, slug,
            title=str(body.get("title") or slug),
            description=str(body.get("description") or ""),
            template=tmpl,
        )
        return {"ok": True, "prompt": item}

    @app.delete("/api/user/prompts/{name}")
    async def user_delete_prompt(name: str, request: Request):
        owner = _require_named_user(_owner(request))
        if not ulib.delete_prompt(owner, _check_slug("prompt", name)):
            raise HTTPException(status_code=404, detail="no such prompt")
        return {"ok": True, "deleted": name}

    @app.get("/api/user/personas")
    async def user_list_personas(request: Request):
        return {"personas": ulib.list_personas(_owner(request))}

    @app.put("/api/user/personas/{name}")
    async def user_save_persona(name: str, req: dict, request: Request):
        owner = _require_named_user(_owner(request))
        slug = _check_slug("persona", name)
        body = req or {}
        skills = body.get("skills") or []
        if isinstance(skills, str):
            skills = [x.strip() for x in skills.split(",") if x.strip()]
        tools = body.get("tools") or []
        if isinstance(tools, str):
            tools = [x.strip() for x in tools.split(",") if x.strip()]
        item = ulib.save_persona(
            owner, slug,
            title=str(body.get("title") or slug),
            icon=str(body.get("icon") or "✦"),
            description=str(body.get("description") or ""),
            instructions=str(body.get("instructions") or ""),
            model=str(body.get("model") or ""),
            skills=skills,
            tools=tools,
        )
        return {"ok": True, "persona": item}

    @app.delete("/api/user/personas/{name}")
    async def user_delete_persona(name: str, request: Request):
        owner = _require_named_user(_owner(request))
        if not ulib.delete_persona(owner, _check_slug("persona", name)):
            raise HTTPException(status_code=404, detail="no such persona")
        return {"ok": True, "deleted": name}

    @app.get("/api/user/mcp")
    async def user_list_mcp(request: Request):
        return {"servers": ulib.list_user_mcp(_owner(request))}

    @app.put("/api/user/mcp/{name}")
    async def user_save_mcp(name: str, req: dict, request: Request):
        owner = _require_named_user(_owner(request))
        slug = _check_slug("mcp server", name)
        body = req or {}
        url = str(body.get("url") or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise HTTPException(
                status_code=400, detail="valid http:// or https:// URL required")
        if not bool(_user(request).get("is_admin")):
            why = await ssrf_refusal(parsed.hostname)
            if why:
                raise HTTPException(status_code=400, detail=f"URL refused: {why}")
        item = ulib.save_user_mcp(
            owner, slug, url=url, description=str(body.get("description") or ""))
        mcp_client.reset_cache(slug, owner=owner)
        return {"ok": True, "server": item}

    @app.delete("/api/user/mcp/{name}")
    async def user_delete_mcp(name: str, request: Request):
        owner = _require_named_user(_owner(request))
        slug = _check_slug("mcp server", name)
        if not ulib.delete_user_mcp(owner, slug):
            raise HTTPException(status_code=404, detail="no such MCP server")
        mcp_client.reset_cache(slug, owner=owner)
        return {"ok": True, "deleted": name}

    @app.post("/api/user/mcp/{name}/test")
    async def user_test_mcp(name: str, request: Request):
        owner = _require_named_user(_owner(request))
        slug = _check_slug("mcp server", name)
        entry = ulib.get_user_mcp(owner, slug)
        if entry is None:
            raise HTTPException(status_code=404, detail="no such MCP server")
        parsed = urlparse(entry["url"])
        if not bool(_user(request).get("is_admin")) and parsed.hostname:
            why = await ssrf_refusal(parsed.hostname)
            if why:
                raise HTTPException(status_code=400, detail=f"URL refused: {why}")
        mcp_client.reset_cache(slug, owner=owner)
        try:
            http_only = {"url": entry["url"], "confirm": True}
            tools_list = await mcp_client.list_tools(
                runtime.config, slug,
                mcp_client.timeout_s(runtime.config, http_only),
                owner=owner, server_cfg=http_only)
        except mcp_client.McpError as e:
            raise HTTPException(status_code=502, detail=str(e)) from None
        return {"ok": True, "tools": tools_list}


def _register_model_switcher(app, s) -> None:
    runtime = s.runtime
    users = s.users
    _user = s._user

    @app.post("/api/chat/model")
    async def switch_chat_model(req: dict, request: Request):
        """1-click model switcher (GUI counterpart to /imp)."""
        from web import server as _srv
        u = _user(request)
        username = u["username"]
        if username == "_token":
            raise HTTPException(status_code=400,
                                detail="model switcher requires a signed-in user account")
        body = req or {}
        target = str(body.get("target") or "").strip()
        if not target or target in ("default", "off", "stop"):
            users.set_brain_override(username, None)
            return {"ok": True, "override": {}, "default_brain": runtime.model}

        presets = (runtime.config.get("models") or {}).get("presets") or {}
        if target in presets:
            p = presets[target]
            alias = str(p.get("alias") or "").strip()
            if not alias:
                raise HTTPException(status_code=400, detail=f"preset '{target}' has no alias")
            if alias == runtime.model:
                users.set_brain_override(username, None)
                return {"ok": True, "override": {}, "default_brain": runtime.model}
            spec = {"alias": alias, "label": target, "kind": "local", "preset": target}
            live = await _srv._imp_local_alive(runtime, spec)
            if not live:
                if not bool(u.get("is_admin")):
                    raise HTTPException(
                        status_code=403,
                        detail=f"local preset '{target}' is not currently running — "
                               "only administrators can load or swap models on this host")
                ctx = ToolContext(
                    request_id="model-switcher", config=runtime.config,
                    budget=Budget(max_iterations=1, max_wall_clock_s=180.0,
                                  max_cost_usd=0.0, max_total_tokens=0),
                    owner=username, is_admin=True)
                res = await _srv.ModelUse().execute({"preset": target}, ctx)
                rdict = res.result if isinstance(res.result, dict) else {}
                bad_status = str(rdict.get("status") or "").lower() in (
                    "busy", "error", "refused", "failed")
                if res.status != "ok" or bad_status or not await _srv._imp_local_alive(runtime, spec):
                    why = res.error or rdict.get("hint") or rdict.get("message") or "preset did not become live"
                    raise HTTPException(
                        status_code=502,
                        detail=f"could not start local preset '{target}': {why}")
            users.set_brain_override(username, spec)
            return {"ok": True, "override": users.get_brain_override(username)}

        # Cloud alias (must be known in cost_table / non-local)
        costs = runtime.cost_table or {}
        if target in costs and not target.startswith("local-"):
            if not body.get("confirm"):
                raise HTTPException(
                    status_code=409,
                    detail={"needs_confirm": True, "target": target,
                            "message": f"Cloud model '{target}' sends chat content off-box. Confirm to switch."})
            spec = {"alias": target, "label": target, "kind": "cloud"}
            if body.get("budget"):
                spec["budget"] = body["budget"]
            if body.get("ctxguard"):
                spec["ctxguard"] = body["ctxguard"]
            users.set_brain_override(username, spec)
            return {"ok": True, "override": users.get_brain_override(username)}

        raise HTTPException(status_code=404, detail=f"unknown model '{target}'")


def register(app, s) -> None:
    _register_rag_routes(app, s)
    _register_user_schedule_routes(app, s)
    _register_prompts_personas_mcp(app, s)
    _register_model_switcher(app, s)
