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


def _terms(query: str) -> list[str]:
    parts = query.split("|") if "|" in query else query.split()
    out: list[str] = []
    for raw in parts:
        term = raw.strip().casefold()
        if len(term) >= 2 and term not in out:
            out.append(term)
        if len(out) == 8:
            break
    return out


def search_text(text: str, query: str, cap: int) -> tuple[str, int]:
    """Return matching paragraphs/lines from text with [offset=N] anchors."""
    terms = _terms(query)
    if not terms:
        return "", 0
    splitter = r"(?m)(?:^[^\n]+(?:\n[^\n]+)*)" if "\n\n" in text else r"(?m)^[^\n]+$"
    hits: list[tuple[int, int, str]] = []
    for m in re.finditer(splitter, text):
        block = m.group().strip()
        if not block:
            continue
        folded = block.casefold()
        matched = sum(1 for t in terms if t in folded)
        if matched:
            hits.append((matched, m.start(), block))
    if not hits:
        return "", 0
    # Prefer blocks matching more terms when trimming to cap, then restore document order.
    hits.sort(key=lambda item: (-item[0], item[1]))
    chosen: list[tuple[int, str]] = []
    used = 0
    for _, start, block in hits:
        piece = f"[offset={start}]\n{block[:1600]}"
        if chosen and used + len(piece) + 2 > cap:
            continue
        chosen.append((start, piece[:cap]))
        used += len(piece) + 2
        if used >= cap:
            break
    chosen.sort(key=lambda item: item[0])
    return "\n\n".join(piece for _, piece in chosen)[:cap], len(hits)


def find_result(url: str, text: str, via: str, query: str, cap: int,
                *, clipped: bool = False, cached: bool = False) -> ToolResult:
    content, matches = search_text(text, query, cap)
    routing = {"cached_section": True} if cached else {}
    if not matches:
        result: dict = {
            "url": url, "via": via, "find": query, "matches": 0,
            "content": f"No matches for {query!r} in page ({len(text)} chars).",
            "truncated": clipped, "original_length": len(text),
            "sections": _sections(text, 0),
        }
        return ToolResult("ok", result, routing=routing)
    result = {
        "url": url, "via": via, "find": query, "matches": matches,
        "content": content, "truncated": len(content) >= cap or clipped,
        "original_length": len(text),
    }
    if clipped:
        result["hint"] = "PDF extraction limit reached. Later pages may be missing."
    return ToolResult("ok", result, routing=routing)


def remember(ctx, text, result, clipped=False):
    if (not result.get("truncated") and not result.get("find")) or result.get("thin") or len(text) > _LIMIT:
        return
    url = result["url"]
    key = _key(ctx, url)
    if not key or retrieval_error(url, result):
        return
    state = eval_integrity.ACTIVE.get()
    if not state or state.content_leak(text) or state.source(url):
        return
    cache = ctx.run_tree.sections
    if len(cache) >= 8 and key not in cache:
        cache.pop(next(iter(cache)))
    cache[key] = (text, result["via"], clipped)
    if result.get("truncated"):
        _hint(result, text)


def _hint(result, text):
    end = result.get("offset", 0) + len(result["content"])
    if end >= len(text):
        return
    result["sections"] = _sections(text, end)
    result["hint"] += (". Reuse web.fetch with this URL and find='term1|term2' "
                       "(zero-network search over cached text) or a section offset.")


def recall(ctx, url, offset, cap, *, find: str = ""):
    if (not offset and not find) or not (key := _key(ctx, url)):
        return None
    saved = ctx.run_tree.sections.get(key)
    if not saved:
        return None
    text, via, clipped = saved
    if find:
        return find_result(url, text, via, find, cap, clipped=clipped, cached=True)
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
