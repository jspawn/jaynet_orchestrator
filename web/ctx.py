"""Shared constants/helpers for the web layer (server.py + route modules)."""

from __future__ import annotations

import os

from fastapi import HTTPException
from fastapi.responses import FileResponse

from runtime.env import env

_COOKIE = "jaynet_session"


def _trusted_proxy_ips() -> set[str]:
    """Peers allowed to assert X-Forwarded-For — the same list uvicorn's
    --forwarded-allow-ips is given (JAYNET_FORWARDED_ALLOW_IPS in the env
    file; default matches uvicorn's own)."""
    raw = env("ORCH_FORWARDED_ALLOW_IPS", "127.0.0.1")
    return {ip.strip() for ip in raw.split(",") if ip.strip()}


def _client_ip(request) -> str | None:
    """Client IP for throttle keying: the peer address, or X-Forwarded-For
    when the peer is a configured trusted proxy. When uvicorn runs with
    --proxy-headers it has already rewritten request.client for trusted
    peers (and the result is no longer in the trusted set), so this is safe
    in both deployment shapes. None when the request carries no peer."""
    peer = request.client.host if request.client else None
    if peer and peer in _trusted_proxy_ips():
        xff = request.headers.get("x-forwarded-for", "")
        trusted = _trusted_proxy_ips()
        # Proxies append each hop on the right. Leftmost values are client-
        # supplied and therefore unusable for throttling or lockout keys.
        for hop in reversed(xff.split(",")):
            candidate = hop.strip()
            if candidate and candidate not in trusted:
                return candidate
    return peer


class BodyTooLarge(Exception):
    """Request body exceeded its cap mid-stream (the body-cap middleware in
    web/server.py maps this to a 413)."""


async def read_capped(request, limit: int, detail: str) -> bytes:
    """Read a request body with a running byte counter; 413 past `limit` even
    for chunked bodies (no Content-Length to pre-check)."""
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > limit:
        raise HTTPException(status_code=413, detail=detail)
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=413, detail=detail)
        chunks.append(chunk)
    return b"".join(chunks)


async def read_upload_capped(file, limit: int, detail: str) -> bytes:
    """Read a multipart UploadFile with a running byte counter; 413 past
    `limit`. (The body-cap middleware already bounds the wire bytes; this caps
    the decoded file part itself.)"""
    chunks: list[bytes] = []
    total = 0
    while chunk := await file.read(1024 * 1024):
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=413, detail=detail)
        chunks.append(chunk)
    return b"".join(chunks)

# Admin-set global budget keys (see create_app): the ceiling layers every run
# stacks under.
_BUDGET_KEYS = ("max_iterations", "max_wall_clock_s", "max_cost_usd", "max_total_tokens")

# Upload classification. Images can't be seen by the local text brain, so they're
# stored and offered to vision-capable models/tools; text is inlined into the
# message; everything else is noted by path for a tool to inspect.
_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".tif", ".tiff"}
_TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".yaml", ".yml",
             ".toml", ".ini", ".cfg", ".conf", ".log", ".xml", ".html", ".htm",
             ".css", ".py", ".js", ".ts", ".jsx", ".tsx", ".sh", ".bash", ".sql",
             ".rs", ".go", ".c", ".h", ".cpp", ".java", ".rb", ".php", ".lua",
             ".tex", ".rst", ".env", ".gitignore", ".dockerfile"}
_MAX_INLINE_CHARS = 12000   # cap inlined text so one upload can't blow the context

# Media types for inline preview (open-in-tab). Text-like types are served as
# text/plain so the browser shows them rather than downloading; html stays html.
_PREVIEW_MEDIA = {
    ".pdf": "application/pdf",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml",
    ".bmp": "image/bmp", ".ico": "image/x-icon",
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8",
    ".markdown": "text/plain; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".csv": "text/plain; charset=utf-8", ".tsv": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8", ".xml": "text/plain; charset=utf-8",
    ".yaml": "text/plain; charset=utf-8", ".yml": "text/plain; charset=utf-8",
    ".py": "text/plain; charset=utf-8", ".js": "text/plain; charset=utf-8",
    ".css": "text/plain; charset=utf-8",
    # Audio/video: rendered by <audio>/<video> players inline in the chat.
    ".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg",
    ".oga": "audio/ogg", ".opus": "audio/opus", ".flac": "audio/flac",
    ".m4a": "audio/mp4", ".aac": "audio/aac",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm",
    ".ogv": "video/ogg", ".mov": "video/quicktime",
}


def _safe_name(name: str) -> str:
    """Reduce an arbitrary client filename to a single safe path component."""
    name = os.path.basename((name or "").strip().replace("\\", "/").split("/")[-1])
    out = "".join(c if (c.isalnum() or c in "._- ") else "_" for c in name).strip(". ")
    return (out or "file")[:120]


def _classify(filename: str) -> str:
    ext = os.path.splitext(filename.lower())[1]
    if ext in _IMAGE_EXT:
        return "image"
    if ext in _TEXT_EXT:
        return "text"
    return "binary"


def _sandbox_headers(filename: str) -> dict:
    """CSP headers for serving user/agent-produced files same-origin. HTML and
    SVG execute script in our origin, so they get a sandbox (no script) —
    everything else renders normally."""
    media = _PREVIEW_MEDIA.get(os.path.splitext(filename.lower())[1], "")
    if media.split(";")[0] in ("text/html", "image/svg+xml"):
        return {"Content-Security-Policy": "sandbox"}
    return {}


def _preview_response(path, download_name: str | None = None) -> FileResponse:
    """Preview only explicit safe media; every other type is an attachment.

    FileResponse's mimetypes guess would otherwise serve .shtml/.xhtml as
    executable same-origin markup without the HTML sandbox header.
    """
    media = _PREVIEW_MEDIA.get(os.path.splitext(path.name.lower())[1])
    if media is None:
        return FileResponse(str(path), media_type="application/octet-stream",
                            filename=download_name or path.name)
    headers = {"Content-Disposition": "inline", "X-Content-Type-Options": "nosniff",
               **_sandbox_headers(path.name)}
    return FileResponse(str(path), media_type=media, headers=headers)
