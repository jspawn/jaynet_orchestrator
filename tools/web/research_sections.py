"""Request-scoped continuations for previously downloaded public research pages."""
import re

from runtime import eval_integrity, eval_privacy
from runtime.tool_base import ToolResult

from .quality import query_echo, retrieval_error

_LIMIT = 160_000


def _key(ctx, url):
    policy = eval_privacy.current()
    if (not policy or not policy.research or policy.first or policy.blocked
            or "web.fetch" not in policy.allowed or not getattr(ctx, "request_id", None)
            or ctx.private_taint or not getattr(ctx, "run_tree", None)
            or not policy.confined(ctx) or query_echo(url)):
        return None
    return (ctx.request_id, str(ctx.work_root), url.split("#", 1)[0])


def _sections(text, offset):
    rows = []
    for m in re.finditer(r"(?m)^[^\n]{3,90}$", text):
        title = m.group().strip()
        if m.start() >= offset and title and not title.endswith((".", ",", ";")):
            rows.append({"offset": m.start(), "heading": title})
            if len(rows) == 8:
                break
    return rows


def remember(ctx, text, result, clipped=False):
    if not result.get("truncated") or result.get("thin") or len(text) > _LIMIT:
        return
    url = result["url"]
    key = _key(ctx, url)
    if not key or retrieval_error(url, result):
        return
    state = eval_integrity.ACTIVE.get()
    if not state or state.source(text) or state.source(url):
        return
    cache = ctx.run_tree.sections
    if len(cache) >= 8 and key not in cache:
        cache.pop(next(iter(cache)))
    cache[key] = (text, result["via"], clipped)
    _hint(result, text)


def _hint(result, text):
    end = result.get("offset", 0) + len(result["content"])
    if end >= len(text):
        return
    result["sections"] = _sections(text, end)
    result["hint"] += ". Reuse web.fetch with this URL and a section offset to read cached text."


def recall(ctx, url, offset, cap):
    if not offset or not (key := _key(ctx, url)):
        return None
    saved = ctx.run_tree.sections.get(key)
    if not saved:
        return None
    text, via, clipped = saved
    chunk = text[offset:offset + cap]
    if not chunk.strip():
        return ToolResult("error", None, error="No cached text at this offset.")
    end = offset + len(chunk)
    result = dict(url=url, via=via, content=chunk, offset=offset, original_length=len(text),
                  truncated=end < len(text) or clipped)
    if end < len(text):
        result["hint"] = f"Continue at offset={end}"
        _hint(result, text)
    elif clipped:
        result["hint"] = "PDF extraction limit reached. Later pages may be missing."
    return ToolResult("ok", result, routing={"cached_section": True})
