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


def _match_span(block: str, terms: list[str]) -> tuple[int, int]:
    """Find the earliest matching character span in `block` (preserving exact offsets)."""
    pattern = "|".join(re.escape(t) for t in terms)
    m = re.search(pattern, block, re.IGNORECASE)
    if m:
        return m.start(), m.end()
    # Fallback for Unicode casefold expansions (e.g. 'ß' <-> 'ss').
    folded_parts: list[str] = []
    char_map: list[int] = []
    for idx, ch in enumerate(block):
        f = ch.casefold()
        folded_parts.append(f)
        char_map.extend([idx] * len(f))
    folded = "".join(folded_parts)
    best_pos = -1
    best_len = 0
    for t in terms:
        pos = folded.find(t)
        if pos >= 0 and (best_pos < 0 or pos < best_pos):
            best_pos, best_len = pos, len(t)
    if best_pos < 0 or not char_map:
        return 0, 0
    start = char_map[best_pos]
    end_idx = min(len(char_map) - 1, best_pos + max(0, best_len - 1))
    return start, char_map[end_idx] + 1


def _excerpt(block: str, block_start: int, terms: list[str], window: int) -> tuple[int, str, bool]:
    """Center an excerpt of at most `window` chars around a matching span."""
    if len(block) <= window:
        return block_start, block, False
    m_start, m_end = _match_span(block, terms)
    span_len = max(1, m_end - m_start)
    if span_len >= window:
        rel_start = m_start
        rel_end = min(len(block), m_start + window)
    else:
        half = (window - span_len) // 2
        rel_start = max(0, m_start - half)
        rel_end = min(len(block), rel_start + window)
        if rel_end == len(block):
            rel_start = max(0, rel_end - window)
    return block_start + rel_start, block[rel_start:rel_end], True


def _search_blocks(text: str, query: str, cap: int) -> tuple[str, int, int, bool]:
    """Return (content, total_hits, shown_hits, omitted_material)."""
    terms = _terms(query)
    if not terms:
        return "", 0, 0, False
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
        return "", 0, 0, False
    # Prefer blocks matching more terms when trimming to cap, then restore document order.
    hits.sort(key=lambda item: (-item[0], item[1]))
    chosen: list[tuple[int, str]] = []
    used = 0
    omitted = False
    for _, start, block in hits:
        # Reserve space for the [offset=N]\n header using the worst-case digit width.
        header_reserve = len(f"[offset={start + len(block)}]\n")
        window = min(1600, max(1, cap - header_reserve))
        abs_start, snippet, trimmed = _excerpt(block, start, terms, window)
        piece = f"[offset={abs_start}]\n{snippet}"
        sep = 2 if chosen else 0
        if chosen and used + sep + len(piece) > cap:
            omitted = True
            continue
        if len(piece) > cap:
            piece = piece[:cap]
            trimmed = True
        if trimmed:
            omitted = True
        chosen.append((abs_start, piece))
        used += sep + len(piece)
    chosen.sort(key=lambda item: item[0])
    joined = "\n\n".join(piece for _, piece in chosen)
    if len(joined) > cap:
        joined = joined[:cap]
        omitted = True
    if len(chosen) < len(hits):
        omitted = True
    return joined, len(hits), len(chosen), omitted


def search_text(text: str, query: str, cap: int) -> tuple[str, int]:
    """Return matching paragraphs/lines from text with [offset=N] anchors."""
    content, matches, _, _ = _search_blocks(text, query, cap)
    return content, matches


def find_result(url: str, text: str, via: str, query: str, cap: int,
                *, clipped: bool = False, cached: bool = False) -> ToolResult:
    content, matches, shown, omitted = _search_blocks(text, query, cap)
    routing = {"cached_section": True} if cached else {}
    if not matches:
        result: dict = {
            "url": url, "via": via, "find": query, "matches": 0,
            "content": f"No matches for {query!r} in page ({len(text)} chars).",
            "truncated": clipped, "original_length": len(text),
            "sections": _sections(text, 0),
        }
        if clipped:
            result["hint"] = "PDF extraction limit reached. Later pages may be missing."
        return ToolResult("ok", result, routing=routing)
    result = {
        "url": url, "via": via, "find": query, "matches": matches,
        "shown_matches": shown,
        "content": content, "truncated": omitted or clipped,
        "original_length": len(text),
    }
    if omitted:
        result["omitted"] = True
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
    if result.get("find"):
        result.setdefault("sections", _sections(text, 0))
        extra = ("Refine find='term1|term2' or pass offset=<N> from a section "
                 "(zero-network over cached text).")
        existing = result.get("hint")
        result["hint"] = f"{existing} {extra}" if existing else extra
        return
    end = result.get("offset", 0) + len(result["content"])
    if end >= len(text):
        return
    result["sections"] = _sections(text, end)
    suffix = ("Reuse web.fetch with this URL and find='term1|term2' "
              "(zero-network search over cached text) or a section offset.")
    existing = result.get("hint")
    result["hint"] = f"{existing}. {suffix}" if existing else suffix


def recall(ctx, url, offset, cap, *, find: str = ""):
    if (not offset and not find) or not (key := _key(ctx, url)):
        return None
    saved = ctx.run_tree.sections.get(key)
    if not saved:
        return None
    text, via, clipped = saved
    if find:
        found = find_result(url, text, via, find, cap, clipped=clipped, cached=True)
        if found.result.get("truncated"):
            _hint(found.result, text)
        return found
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
