"""doc.extract — pull text out of PDF / Excel / DOCX files in one call.

The light lane, deliberately: pypdf reads PDFs that have a text layer,
openpyxl reads .xlsx, and .docx is a zip of XML the stdlib can strip. Both
third-party deps are pure Python and optional (requirements-tools.txt),
imported lazily — a missing one is a clear error, never a crash.

What this is NOT: OCR. A scanned PDF has no text layer and yields almost
nothing here — the tool says so and points at the `pdf` skill (the
pypdfium2/rapidocr throwaway-venv path). Layout-perfect tables aren't the
goal either; rows come out pipe-joined. If a document's structure IS the
question, that is the docling-class plugin's job (parked in
ToDos_for_later.md), not this tool's.
"""

from __future__ import annotations

import asyncio
import re
import time
import zipfile
from contextlib import suppress
from pathlib import Path
from xml.sax.saxutils import unescape

from runtime.tool_base import Tool, ToolContext, ToolResult, resolve_in_roots, work_roots

CONVERTIBLE = (".pdf", ".xlsx", ".docx")
_MAX_CHARS = 200_000     # a bounded excerpt; the file stays for deeper slicing
_MAX_PDF_PAGES = 500
_MAX_PDF_SECONDS = 30.0


def extract_text(p: Path, *, max_chars: int = _MAX_CHARS) -> tuple[str, dict]:
    """(text, meta) for a convertible document. Raises ValueError with a
    clear, model-actionable message on missing deps / unreadable files."""
    suffix = p.suffix.lower()
    if suffix == ".pdf":
        return _pdf_text(p, max_chars=max_chars)
    if suffix == ".xlsx":
        return _xlsx_text(p)
    if suffix == ".docx":
        return _docx_text(p)
    raise ValueError(f"unsupported type {suffix!r} — convertible: "
                     + ", ".join(CONVERTIBLE))


def _pdf_text(p: Path, *, max_chars: int = _MAX_CHARS,
              max_pages: int = _MAX_PDF_PAGES,
              max_seconds: float = _MAX_PDF_SECONDS) -> tuple[str, dict]:
    try:
        from pypdf import PdfReader
    except ImportError:
        raise ValueError("pypdf not installed — add it with `uv pip install "
                         "--python .venv/bin/python -r requirements-tools.txt`") from None
    t0 = time.monotonic()
    parts: list[str] = []
    total_chars = 0
    text_chars = 0
    pages_read = 0
    capped = False
    try:
        reader = PdfReader(str(p))
        total_pages = len(reader.pages)
        for i, pg in enumerate(reader.pages):
            if i >= max_pages or total_chars >= max_chars or (time.monotonic() - t0) >= max_seconds:
                capped = True
                break
            chunk = (pg.extract_text() or "").strip()
            pages_read += 1
            text_chars += len(chunk)
            header = f"── page {i + 1} ──\n"
            remaining = max_chars - total_chars
            piece = (header + chunk)[:remaining]
            parts.append(piece)
            total_chars += len(piece) + 2
            if len(header) + len(chunk) > remaining:
                capped = True
                break
    except Exception as e:
        raise ValueError(f"PDF unreadable: {type(e).__name__}: {e}") from None
    meta: dict = {"pages": total_pages, "pages_read": pages_read,
                  "excerpt_capped": capped}
    text = "\n\n".join(parts)
    if pages_read and text_chars / pages_read < 40 and not capped:
        meta["warning"] = ("almost no text layer — likely a scanned PDF. "
                           "Load the `pdf` skill for the OCR path instead.")
    return text, meta


def _check_xlsx_archive(p: Path) -> None:
    """Inflate each member with actual-byte caps before openpyxl parses it."""
    with zipfile.ZipFile(p) as archive:
        if len(archive.infolist()) > 2048:
            raise ValueError("xlsx has too many archive members")
        total = 0
        for info in archive.infolist():
            if info.is_dir():
                continue
            member = 0
            with archive.open(info) as stream:
                while chunk := stream.read(1024 * 1024):
                    member += len(chunk)
                    total += len(chunk)
                    if member > 64 * 1024 * 1024 or total > 128 * 1024 * 1024:
                        raise ValueError("xlsx uncompressed content exceeds safety caps")


def _xlsx_text(p: Path) -> tuple[str, dict]:
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise ValueError("openpyxl not installed — add it with `uv pip install "
                         "--python .venv/bin/python -r requirements-tools.txt`")
    wb = None
    try:
        _check_xlsx_archive(p)
        wb = load_workbook(str(p), read_only=True, data_only=True)
        parts = []
        total = 0
        capped = False
        for ws in wb.worksheets:
            rows = [f"== sheet: {ws.title} =="]
            total += len(rows[0]) + 1
            for row in ws.iter_rows(values_only=True):
                if total >= _MAX_CHARS:
                    capped = True
                    break
                line = " | ".join("" if c is None else str(c) for c in row)
                remaining = _MAX_CHARS - total
                rows.append(line[:remaining])
                total += min(len(line), remaining) + 1
                if len(line) >= remaining:
                    capped = True
                    break
            parts.append("\n".join(rows))
            if capped:
                break
    except Exception as e:
        raise ValueError(f"xlsx unreadable: {type(e).__name__}: {e}")
    finally:
        with suppress(Exception):
            if wb is not None:
                wb.close()
    return "\n\n".join(parts), {"sheets": len(parts), "excerpt_capped": capped}


def _docx_text(p: Path) -> tuple[str, dict]:
    try:
        with zipfile.ZipFile(p) as z:
            with z.open("word/document.xml") as f:
                raw = f.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise ValueError("document.xml exceeds the 16 MiB extraction cap")
            xml = raw.decode("utf-8", "replace")
    except Exception as e:
        raise ValueError(f"docx unreadable: {type(e).__name__}: {e}")
    # Paragraph and break tags become newlines, everything else drops.
    xml = re.sub(r"</w:p>|<w:br\s*/>", "\n", xml)
    text = unescape(re.sub(r"<[^>]+>", "", xml))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, {"paragraphs": text.count("\n") + 1 if text else 0}


class DocExtract(Tool):
    name = "doc.extract"
    description = ("Extract text from a document file (.pdf with a text layer, "
                   ".xlsx, .docx) in one call — no venv, no job. Returns bounded "
                   "text plus page/sheet counts. For huge results, slice the file "
                   "with code.run instead of re-extracting. Scanned PDFs (no text "
                   "layer) are flagged — load the `pdf` skill for OCR. rag.index "
                   "converts these formats automatically when given a path.")
    private = True
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string",
                     "description": "Document file inside the workspace roots "
                                    "(.pdf / .xlsx / .docx)."},
        },
        "required": ["path"],
    }

    def result_is_private(self, result: ToolResult, args: dict,
                          ctx: ToolContext) -> bool:
        """Keep extracting a public web.request download untainted when the run
        has no private files or prior taint. Fail-closed otherwise."""
        if not super().result_is_private(result, args, ctx):
            return False
        if result.private:
            return True
        extra_priv = set(((ctx.config or {}).get("privacy") or {})
                         .get("private_tool_namespaces") or ())
        if "doc" in extra_priv:
            return True
        if (getattr(ctx, "has_private_files", True)
                or getattr(ctx, "private_taint", False)):
            return True
        payload = result.result if isinstance(result.result, dict) else {}
        extracted = str(payload.get("path") or "")
        if not extracted:
            return True
        try:
            resolved = str(Path(extracted).resolve())
        except OSError:
            return True
        return resolved not in (getattr(ctx, "public_downloads", None) or ())

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        try:
            p = resolve_in_roots(work_roots(ctx), args["path"])
        except (PermissionError, FileNotFoundError) as e:
            return ToolResult(status="error", result=None, error=str(e))
        try:
            text, meta = await asyncio.to_thread(extract_text, p)
        except ValueError as e:
            return ToolResult(status="error", result=None, error=str(e))
        truncated = len(text) > _MAX_CHARS or bool(meta.pop("excerpt_capped", False))
        if truncated:
            text = text[:_MAX_CHARS]
        return ToolResult(status="ok", tool_name=self.name, result={
            "path": str(p), "chars": len(text), "truncated": truncated,
            **meta,
            "text": text,
            **({"note": f"excerpt capped at {_MAX_CHARS} chars — slice the "
                        "file with code.run for the rest"} if truncated else {}),
        })
