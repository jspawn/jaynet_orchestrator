"""Web search and fetch tools.

Optional SearXNG, direct references, DuckDuckGo and budgeted Tavily.
Explicit direct-source queries stay on their requested provider.
A backend returning ZERO results counts as degraded, not as "no sources":
the chain falls through, and if everything comes back empty the tool errors
loudly instead of letting the model hallucinate from a silent ok+[].

Fetch backend priority:
  1. trafilatura main-content extraction on a direct GET — drops nav/footer/
     sidebar boilerplate instead of sending it to the model. Local, free.
  2. Direct httpx GET + tag-strip (always available) — fallback when
     trafilatura finds no main content (or isn't installed).

The fallback chain means the tools work with no API key at all; Tavily simply
upgrades search quality when its key is present. Config lives under tools.web
in runtime.yaml; the key is read from the TAVILY_API_KEY env var.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import ipaddress
import os
import re
import socket
from contextvars import ContextVar
from itertools import chain
from urllib.parse import urljoin, urlparse

import httpx

from runtime import eval_integrity, eval_privacy
from runtime.tool_base import Tool, ToolContext, ToolResult
from tools.web import (
    direct_search,
    research_links,
    research_sections,
    search_rank,
    search_services,
    source_checks,
)
from tools.web.quality import query_echo, retrieval_error, search_page_error

try:
    import trafilatura
except ImportError:                      # core dep since 1.3.x; guard for
    trafilatura = None                   # partial/minimal installs

_DDG_URL = "https://html.duckduckgo.com/html/"
_TAVILY_SEARCH = "https://api.tavily.com/search"
# Video platforms: the rendered watch page is player chrome and networkidle
# never settles (continuous XHR), so extract/render grinds for minutes for
# nothing (delta timing 2026-09-27: 3.9m web.extract + long browser waits on
# youtube.com). The useful bits — title, description, channel, date — are in
# the plain watch-page HTML a normal web.fetch gets in seconds.
_VIDEO_HOSTS = ("youtube.com", "youtu.be", "vimeo.com", "tiktok.com",
                "twitch.tv", "dailymotion.com")


def video_host(hostname: str) -> str | None:
    """The video-platform host this hostname belongs to, else None."""
    h = (hostname or "").lower()
    return next((v for v in _VIDEO_HOSTS if h == v or h.endswith("." + v)),
                None)
# A plain "Orchestrator/1.0" UA with httpx's default Accept gets 406/blocked by
# WAF-fronted sites (myswitzerland.com, …), so general outbound calls pose as a
# regular browser. Wikimedia's edge does the opposite and aggressively 429s
# generic browser UAs on automated traffic — give Wikimedia domains a
# policy-compliant descriptive User-Agent (and a REST HTML fallback on 429).
_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/126.0.0.0 Safari/537.36")
_WIKIMEDIA_UA = (
    "JayNetOrchestrator/1.0 (https://github.com/jaynet-orchestrator; "
    "research assistant) httpx"
)
_WIKIMEDIA_HOSTS = (
    "wikipedia.org", "wikimedia.org", "wiktionary.org", "wikiquote.org",
    "wikibooks.org", "wikisource.org", "wikinews.org", "wikiversity.org",
    "wikivoyage.org", "wikidata.org", "mediawiki.org",
)
_FETCH_HEADERS = {
    "User-Agent": _UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def is_wikimedia_host(host: str) -> bool:
    h = (host or "").rstrip(".").lower()
    return any(h == d or h.endswith("." + d) for d in _WIKIMEDIA_HOSTS)


def default_ua_for(url: str) -> str:
    return _WIKIMEDIA_UA if is_wikimedia_host(urlparse(url).hostname or "") else _UA


def fetch_headers_for(url: str) -> dict[str, str]:
    ua = default_ua_for(url)
    return _FETCH_HEADERS if ua == _UA else {**_FETCH_HEADERS, "User-Agent": ua}


def _wikimedia_rest_url(url: str) -> str | None:
    """Map a Wikipedia /wiki/<Title> URL to its Wikimedia REST HTML endpoint."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if not host.endswith(".wikipedia.org") or not p.path.startswith("/wiki/"):
        return None
    title = p.path[len("/wiki/"):].strip("/")
    if not title:
        return None
    if host.endswith(".m.wikipedia.org"):
        host = host[:-len(".m.wikipedia.org")] + ".wikipedia.org"
    return f"https://{host}/api/rest_v1/page/html/{title}"
# Per-status recovery hints so the model doesn't guess URL variants or retry
# dead ends (a flagged run looped on plani.ch 404s this way).
_STATUS_HINTS = {
    404: "page not found — don't guess URL variants; use web.search to find the right URL",
    403: "site blocks plain fetches — retry once with js=true (headless browser)",
    406: "site blocks plain fetches — retry once with js=true (headless browser)",
    429: "rate-limited — don't retry this URL; work with web.search snippets instead",
}
_BINARY_MIME_TYPES = frozenset({
    "application/epub+zip",
    "application/gzip",
    "application/java-archive",
    "application/msword",
    "application/octet-stream",
    "application/pdf",
    "application/rtf",
    "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
    "application/vnd.oasis.opendocument.presentation",
    "application/vnd.oasis.opendocument.spreadsheet",
    "application/vnd.oasis.opendocument.text",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.rar",
    "application/x-7z-compressed",
    "application/x-bzip",
    "application/x-bzip2",
    "application/x-gzip",
    "application/x-pdf",
    "application/x-rar-compressed",
    "application/x-tar",
    "application/x-xz",
    "application/x-zip-compressed",
    "application/zip",
    "application/zstd",
})
_BINARY_MIME_PREFIXES = ("image/", "audio/", "video/")
_BINARY_RESPONSE_ERROR = (
    "binary_response: binary content cannot be decoded as text — "
    "use web.request(save_path=...) to download it "
    "(for PDFs, download with save_path and read with doc.read, or use browser.pdf)"
)


_ALTERNATE_HINT = "Look for public metadata or another source for this document."


def _binary_hint():
    from runtime.eval_privacy import current
    if current():
        return "binary_response: no readable text. For PDFs use web.fetch. " + _ALTERNATE_HINT
    return _BINARY_RESPONSE_ERROR


def _status_hint(code):
    from runtime.eval_privacy import current
    if code in (403, 406) and current():
        return _ALTERNATE_HINT
    return _STATUS_HINTS.get(code)


class _ExcludedSource(Exception):
    """An evaluation tried to follow a redirect to benchmark material."""


class BinaryResponse(Exception):
    """A response that must be downloaded instead of decoded as text."""


def is_binary_response(content_type: str | None, body: bytes) -> bool:
    """Recognize binary payloads by PDF magic or their normalized MIME type."""
    if body.startswith(b"%PDF-"):
        return True
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    return mime in _BINARY_MIME_TYPES or mime.startswith(_BINARY_MIME_PREFIXES)


# Hard cap on a direct-fetch response body: read at most this many bytes off the
# wire, never slurp an unbounded page into memory (the char cap applies after).
_MAX_FETCH_BYTES = 8 * 1024 * 1024
# Redirects are followed manually, re-checking every hop against the SSRF guard.
_MAX_REDIRECTS = 5
# Below this much extracted text a "successful" fetch is usually a JS shell or a
# stub — the misleading case: status ok, nothing to read. Small brains escalate
# on explicit hints, not vibes, so the result itself suggests web.render (same
# pattern as the _STATUS_HINTS errors above).
_THIN_CONTENT_CHARS = 500
_THIN_HINT = ("content looks thin — if the page is JS-heavy (app, dashboard, "
              "login wall), retry once with js=true (headless browser)")
# Bot-wall / proof-of-work challenge pages (delta-fail investigation
# 2026-10-06, gaia-72e110e7): an Anubis challenge came back status ok at
# 1068 chars — above the thin threshold, so no js=true hint attached, and
# a headless browser is exactly what passes such challenges. Markers are
# checked case-insensitively against the extracted text AND the raw head
# (cf-challenge/anubis often live only in the page's scripts).
_BOT_WALL_RE = re.compile(
    r"making sure you.?re not a bot|anubis|proof[- ]of[- ]work|"
    r"just a moment|nur einen moment|un instant|un momento|"
    r"checking your browser|sicherheits[uü]berpr[uü]fung|"
    r"verify you are human|enable javascript and cookies|"
    r"cf-challenge|attention required",
    re.IGNORECASE)
_BOT_WALL_HINT = ("looks like a bot-wall challenge page (proof-of-work / "
                  "browser check) — retry once with js=true (the headless "
                  "browser can pass JS challenges)")
_RENDER_BOT_WALL_HINT = (
    "site returned a bot-wall / security challenge even in the headless "
    "browser — do not retry this URL; try another source from web.search"
)


def _page(text: str, cap: int, offset: int) -> tuple[str, bool, str | None]:
    """Slice text to [offset, offset+cap) → (chunk, truncated, hint).

    The hint is the actionable continuation instruction a small brain needs:
    without an offset to page with, the model refetches the same truncated
    head with ever-smaller max_chars and never reaches the rest of the page
    (live: gaia-d0633230)."""
    chunk = text[offset:offset + cap]
    truncated = len(text) > offset + cap
    hint = None
    if truncated:
        hint = (f"showing chars {offset}–{offset + len(chunk)} of {len(text)} — "
                f"call again with offset={offset + len(chunk)} to continue reading")
    return chunk, truncated, hint
# Carrier-grade NAT (100.64.0.0/10) — not loopback/reserved per ipaddress, but it
# hides cloud metadata surfaces (e.g. Alibaba's 100.100.2.136).
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


class SsrfRefused(Exception):
    """A URL's target is a blocked address class (raised per redirect hop)."""


def _ip_blocked(ip) -> str | None:
    """Reason string when an IP must not be fetched, else None. RFC1918 LAN
    stays allowed (the operator fetches LAN services legitimately); loopback,
    link-local (cloud metadata, 169.254.0.0/16), CGNAT, multicast, reserved,
    and unspecified do not."""
    # Unwrap IPv4-mapped IPv6 (::ffff:a.b.c.d) so the checks below classify the
    # real IPv4 address — a mapped address's is_loopback etc. only reflect the
    # mapped IPv4 on Python >= 3.13; the unwrap makes this robust everywhere.
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.is_loopback:
        return "loopback"
    if ip.is_unspecified:
        return "unspecified"
    if ip.is_link_local:
        return "link-local (cloud metadata)"
    if ip.is_multicast:
        return "multicast"
    if ip.is_reserved:
        return "reserved"
    if ip in _CGNAT:
        return "carrier-grade NAT"
    from runtime import eval_privacy
    if eval_privacy.current() is not None and ip.is_private:
        return "private LAN (blocked in public research)"
    return None


async def _resolve_ips(host: str) -> list[str]:
    """All A/AAAA addresses for a hostname. Module-level so tests can stub it."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [i[4][0] for i in infos]


async def ssrf_refusal(host: str) -> str | None:
    """Reason string when `host` must not be fetched, else None.

    Checks the literal host first (catches IPs and localhost cheaply), then
    resolves hostnames and checks EVERY address — a name pointing at loopback
    (127.0.0.1.nip.io, rebinding) is as refused as the literal. An unresolvable
    name is allowed through: the connect itself will fail, and refusing here
    would break offline stubbed tests.
    """
    host = (host or "").rstrip(".").lower()
    if not host:
        return "empty hostname"
    if host == "localhost" or host.endswith(".localhost"):
        return "loopback"
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return _ip_blocked(literal)
    try:
        addrs = await _resolve_ips(host)
    except (socket.gaierror, UnicodeError, OSError):
        return None
    for a in addrs:
        try:
            reason = _ip_blocked(ipaddress.ip_address(a))
        except ValueError:
            continue
        if reason:
            return reason
    return None


def refusal_text(tool: str, reason: str, host: str | None) -> str:
    return (f"{tool} refuses {reason} targets ('{host}') — use the dedicated "
            "local tools (e.g. ops.run) for services on this box")


def _tavily_key() -> str | None:
    key = os.environ.get("TAVILY_API_KEY")
    return key or None


_PRE_BLOCK_RE = re.compile(r"<pre\b[^>]*>(.*?)</pre>", re.DOTALL | re.IGNORECASE)


def html_to_text(body: str, *, structure=False) -> str:
    """Strip <script>/<style> and tags from HTML, returning collapsed plain text
    while preserving newlines and leading indentation inside <pre> blocks.
    Shared by web.fetch (direct GET) and web.render (post-JS DOM)."""
    body = re.sub(r"<script\b[^>]*>.*?</script>", " ", body,
                  flags=re.DOTALL | re.IGNORECASE)
    body = re.sub(r"<style\b[^>]*>.*?</style>", " ", body,
                  flags=re.DOTALL | re.IGNORECASE)
    saved: list[str] = []

    def _stash_pre(m: re.Match[str]) -> str:
        inner = re.sub(r"<[^>]+>", "", m.group(1))
        inner = html_lib.unescape(inner).replace("\r\n", "\n").replace("\r", "\n")
        saved.append(inner.strip("\n"))
        return f" \x00PRE{len(saved) - 1}\x00 "

    body = _PRE_BLOCK_RE.sub(_stash_pre, body)
    if structure:
        body = re.sub(r"(?i)</(?:title|p|h[1-6]|tr|li|div)>|<br\s*/?>", "\n", body)
        body = re.sub(r"(?i)<tr\b[^>]*>", "\n| ", body)
        body = re.sub(r"(?i)</t[dh]>", " | ", body)
    text = re.sub(r"<[^>]+>", " ", body)
    text = html_lib.unescape(text)
    if structure:
        text = "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())
    else:
        text = re.sub(r"\s+", " ", text).strip()
    for idx, block in enumerate(saved):
        text = text.replace(f"\x00PRE{idx}\x00", f"\n{block}\n")
    return text.strip()


def _usable_search_url(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = urlparse(value)
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname) and parsed.username is None
    except ValueError:
        return False


def _parse_ddg_html(body: str, n: int) -> list[dict]:
    """Parse DDG html-endpoint results (anchor + snippet pairs). Shared by
    the plain-HTTP DDG backend and the browser SERP scrape, which renders
    the same endpoint through the headless browser."""
    out: list[dict] = []
    pattern = re.compile(
        r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>'
        r'.*?<a[^>]+class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</a>',
        re.DOTALL,
    )
    for m in pattern.finditer(body):
        if len(out) >= n:
            break
        url = html_lib.unescape(m.group(1))
        if url.startswith("//duckduckgo.com/l/?uddg="):
            from urllib.parse import parse_qs, unquote
            qs = parse_qs(url.split("?", 1)[1])
            url = unquote(qs.get("uddg", [""])[0])
        if not _usable_search_url(url):
            continue
        title = re.sub(r"<[^>]+>", "", m.group(2))
        snippet = re.sub(r"<[^>]+>", "", m.group(3))
        out.append({
            "title": html_lib.unescape(title).strip()[:200],
            "url": url,
            "snippet": html_lib.unescape(snippet).strip()[:300],
        })
    return out


def _relax_search_query(query: str) -> str | None:
    """Strip exact-phrase quotes and boolean OR/AND operators when a strict
    query returns zero results across all search backends."""
    stripped = re.sub(r'["“”]+', " ", query)
    stripped = re.sub(r"\b(?:OR|AND)\b", " ", stripped)
    stripped = re.sub(r"\s+", " ", stripped).strip()
    if not stripped or stripped == query.strip():
        return None
    return stripped


def _research_results(query, rows, backend, *, semantic=False):
    """Prefer semantic order when available. A hit is a lead, never proof of a clue."""
    text = re.sub(r"(?i)\b(?:site|filetype):\S+", "", query)
    terms = set(re.findall(r"[^\W_]{3,}", text.casefold())) - direct_search.QUERY_NOISE
    direct = direct_search.Relevance(query) if backend == "direct" else None
    if direct:
        terms = direct.terms
    # For long multi-clue queries a lone date or generic word is insufficient.
    minimum = min(len(terms), 2 if len(terms) >= 5 else 1)
    ranked = []
    probabilities = semantic and all(0 <= r["rerank_score"] <= 1 for r in rows)
    for row in rows:
        if query_echo(str(row.get("url") or "")):
            continue
        body = f"{row.get('title', '')} {row.get('snippet', '')}"
        words = set(re.findall(r"[^\W_]+", body.casefold()))
        matched = terms & words
        score = len(matched)
        relevance = row["rerank_score"] if semantic else score
        if direct and not direct.supported(matched, relevance if probabilities else None):
            continue
        # A strong paraphrase may lack exact keywords. Near-zero scores veto
        # incidental word overlap. Non-probability models only affect ordering.
        if probabilities:
            if relevance < 0.05 or (score < minimum and relevance < 0.5):
                continue
        elif score < minimum:
            continue
        ranked.append((score, {**row, "backend": backend, "matched_terms": score}))
    if direct and len(terms) >= 3 and (probabilities or not semantic):
        return sorted((row for _, row in ranked), key=lambda r: direct.score(r, probabilities), reverse=True)
    if semantic:
        return [row for _, row in ranked]
    return [row for _, row in sorted(ranked, key=lambda pair: -pair[0])]


def _infoboxes(data):
    """Use the entity link for its summary. Related links have different provenance."""
    for box in data.get("infoboxes") or []:
        if not isinstance(box, dict):
            continue
        title = box.get("infobox") or box.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        url = box.get("id")
        urls = box.get("urls")
        links = [r for r in (urls if isinstance(urls, list) else []) if isinstance(r, dict)
                 and _usable_search_url(r.get("url"))]
        if not _usable_search_url(url):
            url = next((r["url"] for r in links if not r.get("official")), None)
        if url:
            yield {"title": title, "url": url, "content": box.get("content"),
                   "engine": box.get("engine") or "infobox"}
        for link in links:
            if link.get("official") and link["url"] != url:
                yield {"title": title + " — official website", "url": link["url"],
                       "engine": box.get("engine") or "infobox"}


def _searx_rows(data, n):
    out = []
    seen = set()
    for item in chain(_infoboxes(data), data.get("results") or []):
        if not isinstance(item, dict) or not _usable_search_url(item.get("url")):
            continue
        key = item["url"].split("#", 1)[0]
        title = str(item.get("title") or "")[:200]
        snippet = str(item.get("content") or "")[:300]
        if key in seen or search_page_error(title + " " + snippet):
            continue
        seen.add(key)
        row = {"title": title, "url": item["url"], "snippet": snippet}
        if item.get("engine"):
            row["engine"] = str(item["engine"])[:64]
        out.append(row)
        if len(out) >= n:
            break
    return out


# Only the standalone retrieval benchmark installs this request-local observer.
# Never attach stage data to model-visible results or shared cache entries.
_RETRIEVAL_OBSERVER: ContextVar = ContextVar("retrieval_observer", default=None)


def _stage(name, query, rows):
    if observe := _RETRIEVAL_OBSERVER.get():
        observe(name, query, rows)


async def _select_hits(rows, query, backend, ctx, rank_url):
    research = ctx.config.get("tools", {}).get("web", {}).get("research_relevance", False)
    semantic = False
    if backend.startswith(("searxng", "direct", "tavily")):
        screened = eval_integrity.screen_result("web.search", ToolResult("ok", rows))
        if screened.status != "ok":
            return []
        rows = screened.result
        _stage("screened", query, rows)
    if rank_url and backend.startswith(("searxng", "direct", "tavily")):
        if backend == "direct" and len(rows) > search_rank.POOL:
            # A later provider or shorter retry can contain the strongest hit.
            relevance = direct_search.Relevance(query)
            rows = sorted(rows, key=lambda row: relevance.score(row, False), reverse=True)
        model = ctx.config["tools"]["rag"].get("rerank_model", "reranker")
        ranked = await search_rank.rerank(rank_url, model, query, rows, research=research)
        if ranked is not None:
            rows, semantic = ranked, True
            _stage("reranked", query, rows)
    if research or backend == "direct":
        from runtime.research_board import current_board
        selected = _research_results(query, rows, backend, semantic=semantic)
        if research:
            planner = getattr(getattr(ctx, "run_tree", None), "discovery", None)
            selected = _check_sources(selected, query, getattr(planner, "clues", ()))
            selected = _question_order(selected, query, ctx)
            if board := current_board():
                selected = board.prioritize(selected)
            selected = source_checks.prioritize(selected)
        _stage("filtered", query, selected)
        return selected
    return rows


def _question_order(rows, query, ctx):
    planner = getattr(getattr(ctx, "run_tree", None), "discovery", None)
    if not getattr(planner, "public", False) or getattr(ctx, "private_taint", False):
        return rows
    return planner.rank_hits(rows, query)


def _check_sources(rows, query, clues):
    relevance = direct_search.Relevance(query)
    for row in rows:
        row.pop("source_warning", None)
        if reason := source_checks.warning(relevance, row, clues):
            row["source_warning"] = reason
    return rows


_REFERENCE_HOSTS = frozenset({
    "en.wikipedia.org",
    "www.wikidata.org",
    "archive.org",
    "openlibrary.org",
})


def _compare_provider(rows, query):
    """Only expand weak, reference-only, or single-host research leads. Respect targeted searches."""
    if re.search(r"(?i)\bsite:", query):
        return False
    if len(rows) == 1:
        score = rows[0].get("rerank_score")
        if score is not None and 0 <= score <= 1:
            return score < 0.5
        return rows[0].get("matched_terms", 0) < 3 and len(query.split()) >= 4
    hosts = {urlparse(row.get("url", "")).hostname for row in rows}
    if len(hosts) == 1 or (hosts and hosts.issubset(_REFERENCE_HOSTS)):
        return True
    # Even several domains can all match only two generic terms. A high
    # semantic score can still identify a strong paraphrase.
    words = set(re.findall(r"[^\W_]{3,}", query.casefold())) - direct_search.QUERY_NOISE
    weak = (len(words) >= 6 and all(row.get("matched_terms", 0) <= 2 for row in rows)
            and not any(0.5 <= (row.get("rerank_score") or 0) <= 1 for row in rows))
    if weak:
        return True
    strong_web = {
        urlparse(row.get("url", "")).hostname
        for row in rows
        if urlparse(row.get("url", "")).hostname not in _REFERENCE_HOSTS
        and (
            (0.7 <= (row.get("rerank_score") or 0) <= 1)
            or (row.get("rerank_score") is None and row.get("matched_terms", 0) >= 3)
        )
    }
    return bool(len(words) >= 3 and not strong_web
                and not any(0.7 <= (row.get("rerank_score") or 0) <= 1 for row in rows))


def _merge_hits(first, second, limit, query, ctx):
    # Both lists already passed integrity and relevance checks. Preserve provider
    # ordering on ties and fall back to lexical overlap if one rerank failed.
    candidates = first + second
    semantic = all("rerank_score" in r for r in candidates)
    bounded = semantic and all(0 <= r["rerank_score"] <= 1 for r in candidates)

    direct = direct_search.Relevance(query)

    def score(row):
        if len(direct.terms) >= 3 and (bounded or not semantic):
            return direct.score(row, bounded)
        if not semantic:
            return row["matched_terms"]
        value = row["rerank_score"]
        return min(99, int(value * 100)) if bounded else value

    unique = {}
    for row in sorted(candidates, key=score, reverse=True):
        unique.setdefault(direct_search._canonical_url(row["url"]), row)
    from runtime.research_board import current_board
    rows = _question_order(list(unique.values()), query, ctx)
    if board := current_board():
        rows = board.prioritize(rows)
    rows = source_checks.prioritize(rows)
    if limit > 1 and len(rows) > limit:
        host = urlparse(rows[0]["url"]).hostname
        other = next((i for i, row in enumerate(rows) if urlparse(row["url"]).hostname != host), None)
        if (other is not None and other >= limit and score(rows[other]) == score(rows[limit - 1])
                and not rows[other].get("source_warning") and (not board or not board.failed(rows[other]))):
            rows[limit - 1] = rows[other]
    return rows[:limit]


def search_origins(rows, budget=None):
    """Join by final rank. The original query is already in the tool arguments."""
    origins = []
    for rank, row in enumerate(rows, 1):
        backend = row.get("backend", "direct")
        relaxed = budget.relaxed if budget else None
        shorter = (budget.shortened.get(row.get("url"))
                   if budget and backend == "direct" and not relaxed else None)
        origin = {"rank": rank, "backend": backend, "provider": row.get("engine") or backend,
                  "variant": "shortened" if shorter else "relaxed" if relaxed else "original"}
        if shorter or relaxed:
            origin["query"] = shorter or relaxed
        origins.append(origin)
    return origins


class WebSearch(Tool):
    shares_search = True
    name = "web.search"
    read_only = True
    description = (
        "Search the web for current information. Returns a list of "
        "{title, url, snippet} results. Use for facts that may have changed, "
        "recent events, or anything requiring up-to-date sources. No hits → "
        "report exactly that nothing was found for the query — never fill "
        "the gap from memory or training data."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query, 1-6 words ideal."},
            "source": {"type": "string", "enum": ["auto", *direct_search.SOURCES],
                       "description": "Optional single reference or publication index. Default auto."},
            "max_results": {"type": "integer", "default": 8, "minimum": 1, "maximum": 10},
        },
        "required": ["query"],
    }

    async def _direct(self, providers, query, cfg):
        rows = await direct_search.search(providers, query, 10, _WIKIMEDIA_UA)
        _stage("original" if not cfg.get("_relaxed") else "relaxed", query, rows)
        if (not cfg.get("research_relevance") or cfg.get("_relaxed") or cfg.get("_source") != "auto"
                or "wikipedia" not in providers):
            return rows
        shorter = direct_search.Relevance(query).narrower(rows)
        if shorter and not rows and eval_privacy.current():
            shorter = direct_search.compact_miss(query) or shorter
        if not shorter:
            return rows
        # Use only the original free reference providers. The combined pool
        # passes through the normal integrity screen and original-query ranker.
        try:
            budget = cfg.get("_budget")
            remaining = budget.deadline - asyncio.get_running_loop().time() - 1 if budget else 5
            if remaining <= 0:
                return rows
            async with asyncio.timeout(min(5, remaining)):
                extra = await direct_search.search(providers, shorter, 10, _WIKIMEDIA_UA)
        except (TimeoutError, RuntimeError, httpx.HTTPError):
            return rows
        _stage("shortened", shorter, extra)
        return search_services.DirectPool(rows, extra, shorter)

    def _backends(self, query, n, cfg, endpoint, ctx, pool, state):
        selected = cfg.get("_source", "auto")
        providers = ()
        strategy = getattr(getattr(ctx, "run_tree", None), "discovery", None)
        defer = bool(strategy and strategy.pivot and strategy.last_provider == "direct"
                     and endpoint and selected == "auto" and not getattr(ctx, "run_depth", 0))
        if cfg.get("direct_search", False) and not ctx.private_taint:
            providers = direct_search.sources(query, selected, cfg.get("mwmbl_enabled", False))
            if providers and not defer:
                yield "direct", lambda: self._direct(providers, query, cfg)
        if endpoint and selected == "auto":
            yield "searxng", lambda: self._search_searxng(endpoint, query, pool)
            engines = cfg.get("searxng_fallback_engines")
            if engines:
                yield "searxng fallback", lambda: self._search_searxng(
                    endpoint, query, pool, engines=engines)
        if providers and defer:
            yield "direct", lambda: self._direct(providers, query, cfg)
        if selected != "auto":
            return
        paid = (cfg.get("tavily_enabled", True) and not ctx.private_taint
                and eval_integrity.ACTIVE.get() is None and _tavily_key())
        async def tavily():
            return await self._search_tavily(query, 10, {**cfg, "_state": state})
        if paid and not cfg.get("tavily_last", False):
            yield "tavily", tavily
        if cfg.get("ddg_enabled", True):
            yield "ddg", lambda: self._search_ddg(query, n)
            if cfg.get("browser_search", True):
                yield "browser", lambda: self._search_browser(query, n, ctx)
        if paid and cfg.get("tavily_last", False):
            yield "tavily", tavily

    async def _try_backends(
        self, query: str, n: int, cfg: dict, endpoint: str | None, ctx: ToolContext,
    ) -> tuple[list[dict] | None, list[str]]:
        rank_url = search_rank.local_endpoint(ctx.config)
        pool = search_rank.POOL if rank_url or cfg.get("research_relevance") else n
        budget = cfg["_budget"]
        state = budget.state
        ttl = min(600, int(cfg.get("search_cache_s", 0)))
        backends = self._backends(query, n, cfg, endpoint, ctx, pool, state)
        errors: list[str] = []
        held: list[dict] = []
        for backend, search in backends:
            # At most one extra local metasearch attempt, never a paid or browser call.
            if held and not backend.startswith("searxng"):
                break
            try:
                key = (backend, query, cfg["_source"], ctx.private_taint, str(ctx.owner),
                       cfg.get("mwmbl_enabled"), cfg.get("research_relevance"), cfg.get("_relaxed"),
                       endpoint, str(cfg.get("searxng_fallback_engines")), cfg.get("tavily_depth"),
                       n if backend in ("ddg", "browser") else pool if backend.startswith("searxng") else 10)
                async with asyncio.timeout_at(budget.deadline):
                    rows = await state.get(key, lambda: budget.request(backend, search), ttl)
                    if isinstance(rows, search_services.DirectPool):
                        budget.shortened = rows.shortened
                    had_rows = bool(rows)
                    if rows:
                        rows = await _select_hits(rows, query, backend, ctx, rank_url)
                if rows:
                    if held:
                        return _merge_hits(held, rows, n, query, ctx), errors
                    if cfg.get("research_relevance") and _compare_provider(rows, query):
                        held = rows
                        continue
                    return rows[:n], errors
                errors.append(f"{backend}: no relevant results" if had_rows or backend == "direct"
                              else f"{backend}: 0 results")
            except TimeoutError:
                if asyncio.get_running_loop().time() >= budget.deadline:
                    errors.append("search deadline reached")
                    break
                errors.append(f"{backend}: timed out")
            except Exception as e:
                errors.append(f"{backend}: {type(e).__name__}: {e}")
            if held:
                break
        return held[:n] or None, errors

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        query = args["query"]
        n = min(int(args.get("max_results", 8)), 10)
        cfg = ctx.config.get("tools", {}).get("web", {})
        source = args.get("source", "auto")
        if source != "auto" and (source not in direct_search.SOURCES or
                                 not cfg.get("direct_search") or ctx.private_taint or
                                 (source == "mwmbl" and not cfg.get("mwmbl_enabled"))):
            return ToolResult("error", None, error="Direct source unavailable for this request.")
        scope = ctx.run_tree or ctx
        if scope.search_state is None:
            scope.search_state = search_services.SearchState()
        state = scope.search_state
        seconds = cfg.get("search_timeout_s", 12)
        if type(seconds) not in (int, float) or not 0 < seconds <= 60:
            seconds = 12
        budget = search_services.SearchBudget(state, seconds)
        token = search_services.ACTIVE_SEARCH.set(budget)
        try:
            cfg = {**cfg, "_source": source, "_budget": budget}
            result = await self._lookup(query, n, cfg, ctx)
            policy = eval_privacy.current()
            if (policy and not policy.blocked and not policy.first and not ctx.private_taint
                    and policy.confined(ctx) and result.status == "ok"):
                result.routing["search_origins"] = search_origins(result.result, budget)
            return budget.finish(result)
        finally:
            search_services.ACTIVE_SEARCH.reset(token)

    async def _lookup(self, query, n, cfg, ctx):
        endpoint = cfg.get("search_endpoint") if cfg.get("searxng_enabled", True) else None

        res, errors = await self._try_backends(query, n, cfg, endpoint, ctx)
        if res:
            return ToolResult(status="ok", result=res)

        # Quoted phrases and boolean OR/AND frequently return 0 hits on
        # SearXNG/DDG even when plain-keyword queries succeed (seen live on
        # gaia-7d4a7d1d / gaia-cabe07ed). Retry once relaxed before failing.
        relaxed = _relax_search_query(query)
        if (relaxed and cfg.get("research_relevance") and cfg.get("_source") == "auto"
                and eval_privacy.current() and not ctx.private_taint):
            relaxed = direct_search.compact_miss(query) or relaxed
        if relaxed and asyncio.get_running_loop().time() < cfg["_budget"].deadline:
            cfg["_budget"].relaxed = relaxed
            res2, errors2 = await self._try_backends(relaxed, n, {**cfg, "_relaxed": True}, endpoint, ctx)
            if res2:
                return ToolResult(status="ok", result=res2)
            errors.extend(errors2)

        # A query miss is not a backend outage. The shared run-tree circuit
        # breaker must leave search available for other workers and clues.
        if any(e.endswith(": no relevant results") for e in errors):
            return ToolResult(status="error", result=None,
                              error="No relevant results for this query. Try fewer terms or "
                                    "an independent clue. " + "; ".join(errors))

        return ToolResult(
            status="error", result=None,
            error="no search backend returned results — web search is "
                  "degraded, do NOT conclude the topic has no sources ("
                  + "; ".join(errors) + ")")

    async def _search_tavily(self, query: str, n: int, cfg: dict) -> list[dict]:
        body = {
            "query": query,
            "max_results": n,
            "search_depth": cfg.get("tavily_depth", "basic"),  # "basic" | "advanced"
            "include_answer": False,
        }
        await search_services.reserve(cfg, cfg["_state"])
        headers = {"Authorization": f"Bearer {_tavily_key()}"}
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(_TAVILY_SEARCH, json=body, headers=headers)
            r.raise_for_status()
            data = r.json()
        out = []
        for item in (data.get("results") or [])[:n]:
            out.append({
                "title": (item.get("title") or "")[:200],
                "url": item.get("url", ""),
                "snippet": (item.get("content") or "")[:300],
            })
        return out

    async def _search_searxng(self, endpoint: str, query: str, n: int, *,
                              engines: str = "") -> list[dict]:
        params = {"q": query, "format": "json"}
        if engines:
            params["engines"] = engines
        async with httpx.AsyncClient(timeout=15, headers={"User-Agent": _UA}) as client:
            r = await client.get(endpoint, params=params)
            r.raise_for_status()
            data = r.json()
        out = _searx_rows(data, n)
        if not out and data.get("unresponsive_engines"):
            failures = [f"{str(x[0])[:32]}: {str(x[1])[:60]}" for x in data["unresponsive_engines"][:6]
                        if isinstance(x, list) and len(x) >= 2]
            raise ValueError("no usable hits (" + ", ".join(failures) + ")")
        return out

    async def _search_ddg(self, query: str, n: int) -> list[dict]:
        async with httpx.AsyncClient(timeout=15, headers={"User-Agent": _UA},
                                     follow_redirects=True) as client:
            r = await client.post(_DDG_URL, data={"q": query}, timeout=15)
            r.raise_for_status()
            body = r.text
        if reason := search_page_error(body, search=True):
            if reason == "access denied or CAPTCHA":
                raise search_services.ProviderBlocked(reason)
            raise ValueError(reason)
        return _parse_ddg_html(body, n)

    async def _search_browser(self, query: str, n: int,
                              ctx: ToolContext) -> list[dict]:
        """DDG html endpoint through the headless browser (tools.browser
        session — CDP container or system Chromium). Bot-detection that
        serves plain HTTP an empty block page often passes a real browser.
        Fixed search-engine URL, so no SSRF surface."""
        from urllib.parse import quote_plus

        from tools.browser import session
        bcfg = session.browser_cfg(ctx.config)
        url = _DDG_URL + "?q=" + quote_plus(query)
        async with session.LOCK:
            html, _title = await session.render_html(
                bcfg, url, wait_until="domcontentloaded",
                nav_timeout_ms=30000)
        return _parse_ddg_html(html, n)


async def _pdf_result(url, body, cap, offset, ctx=None, find=""):
    from . import pdf_text
    try:
        text, clipped = await asyncio.to_thread(pdf_text.extract, body)
    except ValueError as exc:
        return ToolResult("error", None, error=f"{exc} {_ALTERNATE_HINT}")
    if eval_integrity.excluded_content(text, kind="pdf"):
        return eval_integrity.refusal("web.fetch")
    if find:
        found = research_sections.find_result(url, text, "pdf", find, cap, clipped=clipped)
        research_sections.remember(ctx, text, found.result, clipped)
        return found
    chunk, more, hint = _page(text, cap, offset)
    if not chunk.strip():
        return ToolResult("error", None, error="No PDF text at this offset.")
    result = {"url": url, "content": chunk, "via": "pdf", "offset": offset,
              "truncated": more or clipped, "original_length": len(text)}
    if hint or clipped:
        result["hint"] = hint or "PDF extraction limit reached. Later pages may be missing."
    research_sections.remember(ctx, text, result, clipped)
    return ToolResult("ok", result)


async def _article_links(ctx, result, html):
    planner = getattr(getattr(ctx, "run_tree", None), "discovery", None)
    if (getattr(planner, "disabled", True) or ctx.private_taint or ctx.run_depth
            or planner.verification_reserved or planner.stage >= 3
            or result.get("thin") or result.get("offset")):
        return
    source = result["url"]
    links = await asyncio.to_thread(research_links.extract, source, html)
    if links:
        ranked = await asyncio.to_thread(research_links.rank, source, links, planner.clues,
                                         planner.keys, planner.predicates, planner.unresolved())
        if ranked:
            result["related_links"] = ranked


class WebFetch(Tool):
    name = "web.fetch"
    read_only = True
    description = (
        "Fetch the text content of a URL. Returns plain-text extracted from HTML, "
        "truncated to a reasonable length. Extraction strips layout, indentation, "
        "columns, and table formatting — so for any question that hinges on how "
        "text is positioned or indented, use web.request to pull the raw HTML and "
        "inspect it instead. Binary responses (PDFs, archives, documents, and "
        "media) are refused; use web.request(save_path=...) to download them. "
        "Use after web.search to read a specific page. "
        "For JS-heavy pages (apps, dashboards, login walls — or when a plain fetch "
        "comes back thin), pass js=true to load the page in a headless browser and "
        "read the text AFTER JavaScript runs (slower — plain fetch first). "
        "Long pages: pass find='term1|term2' to jump straight to matching "
        "passages (works on cached pages with zero network cost), or call "
        "again with the offset from the truncation hint to read on. Answer "
        "ONLY from the fetched text: if it "
        "does not contain the answer, say so and name what it does contain — "
        "never answer from memory over fetched content."
    )
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Full URL (with https://)."},
            "max_chars": {"type": "integer", "default": 20000, "minimum": 500, "maximum": 100000},
            "offset": {"type": "integer", "default": 0, "minimum": 0,
                       "description": "Start reading at this char position (from a "
                                      "previous call's truncation hint) to page "
                                      "through long content."},
            "find": {"type": "string",
                     "description": "Optional keywords or pipe-separated terms "
                                    "(e.g. '1998|employment|director') to return "
                                    "matching passages with offsets from the page."},
            "js": {"type": "boolean",
                   "description": "Render the page in a headless browser first "
                                  "(JS-heavy sites). Slower — use after a plain "
                                  "fetch comes back thin or blocked."},
            "wait_until": {
                "type": "string", "enum": ["load", "domcontentloaded", "networkidle"],
                "default": "networkidle",
                "description": "js=true only: when the page is considered ready. "
                               "networkidle waits for XHRs to settle."},
            "wait_selector": {
                "type": "string",
                "description": "js=true only: CSS selector to wait for before "
                               "reading (e.g. a results container)."},
            "wait_ms": {
                "type": "integer", "minimum": 0, "maximum": 15000,
                "description": "js=true only: extra wait after load, in ms, for "
                               "late-rendering content."},
        },
        "required": ["url"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        if args.get("js"):
            # The headless-browser lane (absorbed web.render — same SSRF
            # posture, same session machinery; lazy import: render imports
            # this module for html_to_text/ssrf helpers).
            from .render import WebRender
            return await WebRender().execute(args, ctx)
        url = args["url"]
        max_chars = int(args.get("max_chars", 20000))
        offset = max(0, int(args.get("offset", 0) or 0))
        find = str(args.get("find") or "").strip()[:200]
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return ToolResult(status="error", result=None,
                              error=f"unsupported scheme: {parsed.scheme}")
        reason = await ssrf_refusal(parsed.hostname or "")
        if reason:
            return ToolResult(status="error", result=None,
                              error=refusal_text("web.fetch", reason, parsed.hostname))

        cfg = ctx.config.get("tools", {}).get("web", {})
        timeout = cfg.get("fetch_timeout_s", 15)
        cap = max(1, min(max_chars, cfg.get("max_content_chars", 50000)))
        if cached := research_sections.recall(ctx, url, offset, cap, find=find):
            return cached

        try:
            html = await self._fetch_direct(url, timeout)
        except _ExcludedSource:
            return eval_integrity.refusal(self.name)
        except BinaryResponse as e:
            return ToolResult(status="error", result=None, error=str(e))
        except SsrfRefused as e:
            return ToolResult(status="error", result=None, error=str(e))
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            rest_url = _wikimedia_rest_url(url) if code == 429 else None
            if rest_url:
                try:
                    html = await self._fetch_direct(rest_url, timeout)
                except Exception:
                    rest_url = None
            if not rest_url:
                hint = _status_hint(code)
                error = f"fetch failed: HTTP {code} for {url}"
                if hint:
                    error += f" — {hint}"
                return ToolResult(status="error", result=None, error=error)
        except Exception as e:
            return ToolResult(status="error", result=None,
                              error=f"fetch failed: {type(e).__name__}: {e}")

        if isinstance(html, bytes):
            return await _pdf_result(url, html, cap, offset, ctx, find=find)
        # Check raw markup too: extraction can erase the only challenge marker.
        from runtime.eval_privacy import active_research, current
        if active_research() and (reason := retrieval_error(url, {"body": html})):
            return ToolResult(status="error", result=None,
                              error=f"Unusable research response ({reason}). Try an independent source.")

        if eval_integrity.excluded_content(html):
            return eval_integrity.refusal(self.name)
        text, via = await _extract_html_text(html, cfg, bool(active_research()))
        if eval_integrity.excluded_content(text):
            return eval_integrity.refusal(self.name)
        if find:
            found = research_sections.find_result(url, text, via, find, cap)
            research_sections.remember(ctx, text, found.result)
            await _article_links(ctx, found.result, html)
            return found
        chunk, truncated, page_hint = _page(text, cap, offset)
        result = {"url": url, "content": chunk,
                  "truncated": truncated, "original_length": len(text),
                  "via": via}
        if offset:
            result["offset"] = offset
        if page_hint:
            result["hint"] = page_hint
        elif _BOT_WALL_RE.search(text[:20000]) \
                or _BOT_WALL_RE.search(html[:20000]):
            # Bot-wall challenge: thin regardless of length — the js=true
            # retry is the whole point of the hint here.
            result["hint"] = _BOT_WALL_HINT
            result["thin"] = True
        elif len(text) < _THIN_CONTENT_CHARS:
            result["hint"] = _THIN_HINT
            result["thin"] = True      # machine-readable: the loop's per-host
                                       # diminishing-returns guard counts these
        if result.get("thin") and current():
            result["hint"] = "Thin page. " + _ALTERNATE_HINT
        research_sections.remember(ctx, text, result)
        await _article_links(ctx, result, html)
        return ToolResult(status="ok", result=result)

    async def _fetch_direct(self, url: str, timeout: int) -> str | bytes:
        chunks: list[bytes] = []
        size = 0
        content_type = ""
        # Redirects are followed by hand: every hop is re-checked against the
        # SSRF guard, so a public URL can't 302 us into loopback/metadata.
        async with httpx.AsyncClient(
                timeout=timeout, headers=fetch_headers_for(url)) as client:
            for _ in range(_MAX_REDIRECTS + 1):
                if eval_integrity.excluded_url(url):
                    raise _ExcludedSource
                host = urlparse(url).hostname or ""
                reason = await ssrf_refusal(host)
                if reason:
                    raise SsrfRefused(refusal_text("web.fetch", reason, host))
                async with client.stream("GET", url) as r:
                    loc = r.headers.get("location", "") if getattr(r, "is_redirect", False) else ""
                    if loc:
                        url = urljoin(url, loc)
                        continue
                    r.raise_for_status()
                    content_type = getattr(r, "headers", {}).get("content-type", "")
                    if is_binary_response(content_type, b"") and not eval_privacy.current():
                        raise BinaryResponse(_binary_hint())
                    # Stop reading past _MAX_FETCH_BYTES — a huge (or endless)
                    # body is never slurped fully into memory.
                    async for chunk in r.aiter_bytes():
                        size += len(chunk)
                        if size > _MAX_FETCH_BYTES:
                            break
                        chunks.append(chunk)
                break
            else:
                raise RuntimeError(f"too many redirects (>{_MAX_REDIRECTS})")
        body = b"".join(chunks)
        if eval_privacy.current() and body.startswith(b"%PDF-"):
            if size > _MAX_FETCH_BYTES:
                raise BinaryResponse("PDF exceeds the 8 MiB research limit.")
            return body
        if is_binary_response(content_type, body):
            raise BinaryResponse(_binary_hint())
        return body.decode("utf-8", "replace")


_PARA_BREAK_TOKEN = "JAYNETPARABREAK9X"
_P_CLOSE_NEXT_BLOCK_RE = re.compile(
    r"</p\s*>(?=\s*<(?:p|div|blockquote|pre|h[1-6]|ul|ol)\b)",
    re.IGNORECASE,
)
_DOUBLE_BR_RE = re.compile(r"<br\s*/?>(?:[ \t\r\n]*<br\s*/?>)+", re.IGNORECASE)
_SINGLE_BR_NO_NL_RE = re.compile(r"<br\s*/?>(?![ \t\r]*\n)", re.IGNORECASE)
_PARA_TOKEN_LINE_RE = re.compile(rf"[ \t]*{_PARA_BREAK_TOKEN}[ \t]*")
_EXCESS_BLANK_RE = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)+")


def _mark_paragraph_breaks(html: str) -> str:
    """Insert a unique paragraph-break sentinel between adjacent block/stanza
    boundaries so trafilatura does not collapse </p><p> and <br><br> into the
    same single newline as an intra-stanza <br>."""
    marked = _P_CLOSE_NEXT_BLOCK_RE.sub(
        f"</p>\n<p>{_PARA_BREAK_TOKEN}</p>\n", html)
    marked = _DOUBLE_BR_RE.sub(f"<br>\n{_PARA_BREAK_TOKEN}<br>\n", marked)
    return _SINGLE_BR_NO_NL_RE.sub("<br>\n", marked)


def _restore_paragraph_breaks(text: str) -> str:
    """Turn the paragraph-break sentinel back into blank lines without
    disturbing leading indentation (spaces/NBSPs) on real content lines."""
    restored = _PARA_TOKEN_LINE_RE.sub("\n\n", text)
    return _EXCESS_BLANK_RE.sub("\n\n", restored).strip()


async def _extract_html_text(html: str, cfg: dict, research: bool) -> tuple[str, str]:
    """Run trafilatura first (drops boilerplate), falling back to plain tag-strip."""
    text = None
    if trafilatura is not None and cfg.get("trafilatura_enabled", True):
        text = await asyncio.to_thread(extract_main_text, html)
    via = "trafilatura" if text else "direct"
    if not text:
        text = html_to_text(html, structure=research)
    elif research:
        title = re.search(r"(?is)<title\b[^>]*>([^<]{1,160})</title>", html[:32768])
        if title and (label := html_lib.unescape(title[1]).strip()) and not text.startswith(label):
            text = label + "\n" + text
    return text, via


def extract_main_text(html: str) -> str | None:
    """trafilatura main-content extraction: the article body without nav,
    footer, sidebars, cookie banners. Preserves paragraph/stanza blank-line
    breaks (</p><p>, <br><br>) distinctly from single line breaks (<br>).
    favor_recall — we'd rather keep a bit of noise than drop real content;
    None (→ caller falls back to the plain tag-strip) only when no main
    content is found at all. Sync + CPU-bound — call via asyncio.to_thread."""
    try:
        preserve = _PARA_BREAK_TOKEN not in html
        src = _mark_paragraph_breaks(html) if preserve else html
        text = trafilatura.extract(src, include_comments=False,
                                   favor_recall=True) or None
        if text and preserve:
            text = _restore_paragraph_breaks(text) or None
        return text
    except Exception:
        return None
