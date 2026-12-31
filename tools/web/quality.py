"""Conservative checks for unusable web research responses."""
import re
from urllib.parse import parse_qs, unquote_plus, urlsplit

_CHALLENGE = re.compile(
    r'anomaly-modal|id=["\']challenge-form|/cdn-cgi/challenge-platform/|'
    r'<title[^>]*>\s*(?:just a moment|access denied|captcha|robot check|attention required)|'
    r'please (?:verify|confirm) (?:that )?you (?:are|.re) (?:a )?human|'
    r'our systems have detected unusual traffic|unfortunately, bots use duckduckgo too',
    re.I)
_NO_HITS = re.compile(
    r'no results (?:found|for)|did not match any documents|no matches found|'
    r'no search results|class=["\']no-results', re.I)


def _listing(host, path):
    """Generated topic pages. Keep individual posts, jobs and product pages."""
    # Some sites encode long search terms in a path instead of ?q=.
    if host == "trabajo.org" or host.endswith(".trabajo.org"):
        if path.startswith(("/empleo-", "/empleos-", "/jobs-")) and path.count("+") >= 3:
            return True
    if path.startswith(("/search/", "/tag/")) and len(re.findall(r"[^\W_]+", unquote_plus(path))) >= 7:
        return True
    return (((host == "instagram.com" or host.endswith(".instagram.com")) and path.startswith("/popular/"))
            or ((host == "etsy.com" or host.endswith(".etsy.com")) and re.match(r"^/(?:[a-z]{2}(?:-[a-z]{2})?/)?market/", path) is not None)
            or ((host == "jora.com" or host.endswith(".jora.com")) and ("-jobs-in-" in path or path.endswith("-jobs")))
            or (host == "pikwizard.com" and path.startswith("/s/template/")))


def query_echo(url: str) -> bool:
    """Generated result lists often repeat the question in both title and URL."""
    try:
        parts = urlsplit(url)
        path = parts.path.casefold().rstrip("/")
        host = parts.hostname or ""
        return (_listing(host, path) or path.endswith("/search") or "/crossword-solver/" in path
                or "/fb-answers/" in path or "/search/books/" in path
                or "/search-documents/" in path or "/photos-images/" in path
                or ((host == "linkedin.com" or host.endswith(".linkedin.com"))
                    and path.startswith("/jobs/") and not path.startswith("/jobs/view/"))
                or bool({"s", "q", "srsearch", "search"} & parse_qs(parts.query).keys()))
    except ValueError:
        return True


def search_page_error(text: str, *, search: bool = False) -> str:
    sample = text[:32000]
    if not text.strip():
        return "empty response"
    if _CHALLENGE.search(sample):
        return "access denied or CAPTCHA"
    if search and _NO_HITS.search(sample):
        return "empty search page"
    return ""


def _document_error(path, data, text):
    sample = text[:32000].strip()
    html = ("html" in str(data.get("content_type", "")).lower()
            or re.match(r"<(?:!doctype\s+html|html|head|body)\b", sample, re.I))
    if path.lower().endswith(".pdf") and html:
        return "expected PDF but received HTML, seek document metadata or another copy"
    if data.get("offset") or data.get("truncated"):
        return ""
    if html:
        # Ignore scripts and styles when checking for a title-only application shell.
        visible = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " ", sample)
        visible = " ".join(re.sub(r"<[^>]*>", " ", visible).split())
        if not visible and len(text) <= 32000 and re.search(r"<script\b", sample, re.I):
            return "empty application shell"
    else:
        visible = sample
    if visible.casefold().strip(".… ") in {"dspace", "loading", "please enable javascript",
                                         "you need to enable javascript to run this app"}:
        return "application shell without document content"
    return ""


def retrieval_error(url: str, data: dict) -> str:
    """Only called on anonymous research GETs. Preserve generic HTTP semantics elsewhere."""
    status = data.get("status_code", 200)
    if isinstance(status, int) and status >= 400:
        return f"HTTP {status}"
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    search = ("search" in parts.path.lower()
              or bool({"q", "s", "srsearch"} & parse_qs(parts.query).keys()))
    if "json" in data:
        obj = data["json"]
        if search and isinstance(obj, dict) and (
                obj.get("results") == [] or (isinstance(obj.get("query"), dict)
                                             and obj["query"].get("search") == [])):
            return "empty search results"
        return ""
    text = data.get("body", data.get("content"))
    if not isinstance(text, str):
        return ""
    if search and "<rss" in text[:500] and "</rss>" in text and "<item" not in text:
        return "empty search feed"
    return search_page_error(text, search=search) or _document_error(parts.path, data, text)
