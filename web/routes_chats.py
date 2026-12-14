"""Saved chats, current-chat sync and session flagging routes (split out of
web/server.py)."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

from fastapi import HTTPException, Request

from runtime.outputs import delete_output, mark_saved
from runtime.proc import spawn_background
from web import watchdog as watchdog_mod
from web.models import (
    _MINTED_RUN_ID,
    CurrentChatRequest,
    FlagRequest,
    RenameRequest,
    SaveChatRequest,
)


async def _stt_forward(url: str, filename: str, data: bytes) -> str:
    """POST the browser-encoded WAV to the whisper slot; returns the
    transcript text. Module-level so tests can patch this seam (patching
    httpx.AsyncClient itself would break the test client too)."""
    import httpx
    async with httpx.AsyncClient(timeout=300) as cl:
        r = await cl.post(url, data={"response-format": "json"},
                          files={"file": (filename, data, "audio/wav")})
        r.raise_for_status()
        return str((r.json() or {}).get("text") or "").strip()


def _register_chat_extras(app, s):
    chats = s.chats
    outputs_dir = s.outputs_dir
    _user = s._user
    _owner = s._owner
    from web.store import FeedbackStore
    feedback = FeedbackStore(chats.db_path)

    @app.get("/api/chats/search")
    async def search_chats(request: Request, q: str = "",
                           include_archived: bool = False):
        return {"chats": chats.search(
            owner=_owner(request), query=q, include_archived=include_archived)}

    @app.post("/api/chats/bulk")
    async def bulk_chats(req: dict, request: Request):
        owner = _owner(request)
        u = _user(request)
        is_admin = bool(u["is_admin"])
        body = req or {}
        action = str(body.get("action") or "").strip().lower()
        ids = [str(i) for i in (body.get("ids") or []) if i][:200]
        if action not in ("archive", "unarchive", "delete"):
            raise HTTPException(status_code=400, detail="invalid bulk action")
        affected = 0
        for cid in ids:
            if action == "delete":
                existing = chats.get(cid, owner=owner)
                if chats.delete(cid, owner=owner, is_admin=is_admin):
                    affected += 1
                    for t in (existing or {}).get("turns", []):
                        if t.get("run_id"):
                            delete_output(outputs_dir, t["run_id"], owner=owner)
            else:
                res = chats.update_meta(
                    cid, owner=owner, archived=(action == "archive"),
                    is_admin=is_admin)
                if res is not None:
                    affected += 1
        return {"ok": True, "action": action, "affected": affected}

    @app.patch("/api/chats/{chat_id}/meta")
    async def patch_chat_meta(chat_id: str, req: dict, request: Request):
        body = req or {}
        u = _user(request)
        res = chats.update_meta(
            chat_id, owner=_owner(request),
            pinned=bool(body["pinned"]) if "pinned" in body else None,
            archived=bool(body["archived"]) if "archived" in body else None,
            folder=str(body["folder"]) if "folder" in body else None,
            tags=str(body["tags"]) if "tags" in body else None,
            is_admin=bool(u["is_admin"]),
        )
        if res is None:
            raise HTTPException(status_code=404, detail="no such chat")
        return res

    @app.get("/api/feedback")
    async def list_feedback(request: Request):
        owner = _owner(request) or "_token"
        return {"ratings": feedback.list_for_owner(owner)}

    @app.post("/api/feedback")
    async def set_feedback(req: dict, request: Request):
        body = req or {}
        run_id = str(body.get("run_id") or "").strip()
        rating = str(body.get("rating") or "").strip().lower()
        if not run_id or not _MINTED_RUN_ID.match(run_id):
            raise HTTPException(status_code=400, detail="invalid run_id")
        if rating not in ("up", "down", ""):
            raise HTTPException(status_code=400, detail="rating must be 'up', 'down', or ''")
        owner = _owner(request) or "_token"
        return {"ok": True, **feedback.set_rating(
            run_id, owner, rating, note=str(body.get("note") or ""))}


def register(app, s):
    _register_chat_extras(app, s)
    runtime = s.runtime
    chats = s.chats
    flags = s.flags
    reports = s.reports
    outputs_dir = s.outputs_dir
    _user = s._user
    _owner = s._owner

    # ---- speech-to-text (mic button → local whisper stt slot) ----
    # The browser records webm/opus and re-encodes to 16 kHz mono WAV
    # client-side (whisper.cpp has no ffmpeg); this route just forwards the
    # WAV to the stt slot. Local-only — nothing here ever leaves the box.
    def _stt_url() -> str:
        from runtime.paths import STT_URL
        return (str((runtime.config.get("tools", {}).get("audio", {}) or {})
                    .get("stt_url") or "").strip()
                or STT_URL)

    @app.get("/api/stt")
    async def stt_status(request: Request):
        """Mic-button probe: the button only appears when the whisper slot is
        actually reachable (cheap TCP connect, no model call)."""
        from urllib.parse import urlparse
        u = urlparse(_stt_url())
        try:
            r, w = await asyncio.wait_for(
                asyncio.open_connection(u.hostname, u.port or 80), 1.5)
            w.close()
            try:
                await w.wait_closed()
            except Exception:
                pass
            return {"available": True}
        except Exception:
            return {"available": False}

    _STT_MAX = 25 * 1024 * 1024

    @app.post("/api/stt")
    async def stt_transcribe(request: Request):
        form = await request.form()
        f = form.get("file")
        from starlette.datastructures import UploadFile
        if not isinstance(f, UploadFile):
            raise HTTPException(400, "missing audio file")
        data = await f.read()
        if not data:
            raise HTTPException(400, "empty audio")
        if len(data) > _STT_MAX:
            raise HTTPException(413, "audio too large (25MB max)")
        try:
            text = await _stt_forward(_stt_url(),
                                      getattr(f, "filename", "") or "mic.wav",
                                      data)
        except Exception as e:
            import httpx
            if isinstance(e, httpx.HTTPStatusError):
                raise HTTPException(
                    502, f"whisper returned HTTP {e.response.status_code}")
            raise HTTPException(
                503, "stt slot not reachable — assign a whisper preset in "
                     f"Admin → Models → Presets ({type(e).__name__})")
        return {"text": text}

    # ---- saved chats (per user) ----
    @app.get("/api/chats")
    async def list_chats(request: Request, include_archived: bool = False):
        return {"chats": chats.list(owner=_owner(request),
                                    include_archived=include_archived)}

    @app.post("/api/chats")
    async def save_chat(req: SaveChatRequest, request: Request):
        result = chats.upsert(req.id, req.title, [t.model_dump() for t in req.turns],
                              owner=_owner(request), project_id=req.project_id)
        if result is None:   # id exists under a different owner — don't reveal it
            raise HTTPException(status_code=404, detail="no such chat")
        # Saving the chat keeps its runs' delivered files (otherwise swept).
        # run_ids in turns are client-supplied — owner-scoped so a forged id
        # can't pin another user's files.
        owner = _owner(request)
        for t in req.turns:
            if t.run_id:
                mark_saved(outputs_dir, t.run_id, True, owner=owner)
        return result

    @app.get("/api/chats/{chat_id}")
    async def get_chat(chat_id: str, request: Request):
        c = chats.get(chat_id, owner=_owner(request))
        if not c:
            raise HTTPException(status_code=404, detail="no such chat")
        return c

    @app.patch("/api/chats/{chat_id}")
    async def rename_chat(chat_id: str, req: RenameRequest, request: Request):
        u = _user(request)
        if not chats.rename(chat_id, req.title, owner=_owner(request),
                            is_admin=bool(u["is_admin"])):
            raise HTTPException(status_code=404, detail="no such chat")
        return {"ok": True}

    @app.delete("/api/chats/{chat_id}")
    async def delete_chat(chat_id: str, request: Request):
        owner = _owner(request)
        u = _user(request)
        existing = chats.get(chat_id, owner=owner)   # read run_ids before delete
        if not chats.delete(chat_id, owner=owner, is_admin=bool(u["is_admin"])):
            raise HTTPException(status_code=404, detail="no such chat")
        for t in (existing or {}).get("turns", []):
            if t.get("run_id"):
                delete_output(outputs_dir, t["run_id"], owner=owner)
        return {"ok": True, "deleted": chat_id}

    # ---- current chat: the active (possibly unsaved) chat, synced per user --
    # Lets the same in-progress session follow the user across browsers and
    # devices instead of living in one browser's localStorage. The payload is
    # the client's chat snapshot, stored verbatim; last writer wins. Token
    # sessions have no account — they all share the "_token" row (same
    # convention as _owner_dir).
    def _current_owner(request: Request) -> str:
        return _owner(request) or "_token"

    @app.get("/api/current-chat")
    async def get_current_chat(request: Request):
        row = chats.get_current(_current_owner(request))
        return row or {"chat": None, "active_run": None, "updated_at": None}

    @app.put("/api/current-chat")
    async def put_current_chat(req: CurrentChatRequest, request: Request):
        if req.chat is None:   # explicit empty state == cleared session
            chats.clear_current(_current_owner(request))
            return {"ok": True, "updated_at": None}
        return chats.set_current(_current_owner(request), req.chat,
                                 active_run=req.active_run)

    @app.delete("/api/current-chat")
    async def delete_current_chat(request: Request):
        chats.clear_current(_current_owner(request))
        return {"ok": True}

    # ---- flag this session for admin debugging ------------------------------
    # The user marks a broken session ("lots of failed tool calls"); the admin
    # gets a privacy-safe structural log in the Flagged Chats tab. Only runs that
    # actually belong to the caller can be attached — the flag never grants
    # access to anyone else's traces.
    @app.post("/api/flag")
    async def flag_session(req: FlagRequest, request: Request):
        owner = _current_owner(request)
        ids = [r for r in dict.fromkeys(req.run_ids)
               if _MINTED_RUN_ID.match(r or "")][:50]
        if not ids:
            raise HTTPException(status_code=400, detail="no runs to flag yet")
        keep = []
        db = runtime.config["trace"]["db_path"]
        if Path(db).exists():
            conn = sqlite3.connect(db, timeout=10)
            try:
                q = ",".join("?" * len(ids))
                if owner == "_token":   # token runs are traced with owner NULL
                    rows = conn.execute(
                        f"SELECT id FROM runs WHERE id IN ({q}) AND owner IS NULL",
                        ids).fetchall()
                else:
                    rows = conn.execute(
                        f"SELECT id FROM runs WHERE id IN ({q}) AND owner=?",
                        (*ids, owner)).fetchall()
                keep = [r[0] for r in rows]
            finally:
                conn.close()
        if not keep:
            raise HTTPException(status_code=400,
                                detail="none of these runs belong to you")
        flag = flags.create(owner, keep, comment=(req.comment or "")[:2000],
                            conversation_id=req.conversation_id,
                            chat_title=(req.chat_title or "")[:120] or None,
                            include_private=bool(req.include_private))

        async def _coroner_pass() -> None:
            # Watchdog: attach a post-mortem to the flagged runs (background —
            # the flag response doesn't wait on the brain).
            try:
                await watchdog_mod.attach_to_flag(
                    runtime, reports, db, owner, keep)
            except Exception:
                pass
        spawn_background(_coroner_pass(), name=f"coroner-{flag['id']}")
        return {"ok": True, "flag_id": flag["id"], "runs": len(keep)}

    # ---- job completion feed: the chat UI polls this so a detached job
    # (job.start — tests, training, dataset builds) announces itself in the
    # chat when it reaches a terminal state instead of waiting to be asked.
    # The jobs dir is the source of truth (survives restarts); "finished" is
    # the exit_code file's mtime. Owner-filtered; legacy jobs without an owner
    # are hidden because their ownership cannot be established safely.
    @app.get("/api/jobs/finished")
    async def jobs_finished(request: Request):
        owner = _owner(request)
        raw = str((runtime.config.get("tools", {}).get("job", {}) or {})
                  .get("jobs_root") or "").strip()
        if raw:
            root = Path(raw)
        else:
            from runtime.paths import JOBS_DIR
            root = JOBS_DIR
        jobs = await asyncio.to_thread(_collect_finished_jobs, root, owner)
        return {"jobs": jobs}


def _collect_finished_jobs(root: Path, owner, *, limit: int = 20) -> list[dict]:
    """Scan finished jobs for `owner` off the event loop, filter muted jobs,
    select the newest `limit`, and only THEN read bounded log tails."""
    from tools.job.runner import _read_meta, _status_of, job_log_tail
    if not root.is_dir():
        return []
    candidates = []
    for d in root.iterdir():
        if not d.is_dir():
            continue
        meta = _read_meta(d)
        if meta.get("owner") != owner:
            continue
        if not meta.get("notify", True):
            continue
        st = _status_of(d)
        if st.get("state") not in ("succeeded", "failed"):
            continue
        ec = d / "exit_code"
        try:
            finished_at = ec.stat().st_mtime if ec.exists() else None
        except OSError:
            finished_at = None
        candidates.append((finished_at or 0, finished_at, d, meta, st))
    candidates.sort(key=lambda item: item[0], reverse=True)
    out = []
    for _, finished_at, d, meta, st in candidates[:limit]:
        out.append({
            "job_id": meta.get("job_id") or d.name,
            "name": meta.get("name") or d.name,
            "state": st["state"],
            "exit_code": st.get("exit_code"),
            "finished_at": finished_at,
            "log_tail": job_log_tail(d, lines=10, max_chars=800),
        })
    return out
