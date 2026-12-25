"""Conservative checks for unusable web research responses."""
import re
from urllib.parse import parse_qs, urlsplit

_CHALLENGE = re.compile(
    r'anomaly-modal|id=["\']challenge-form|/cdn-cgi/challenge-platform/|'
    r'<title[^>]*>\s*(?:just a moment|access denied|captcha|robot check|attention required)|'
    r'please (?:verify|confirm) (?:that )?you (?:are|.re) (?:a )?human|'
    r'our systems have detected unusual traffic|unfortunately, bots use duckduckgo too',
    re.I)
_NO_HITS = re.compile(
    r'no results (?:found|for)|did not match any documents|no matches found|'
    r'no search results|class=["\']no-results', re.I)


def query_echo(url: str) -> bool:
    """Generated result lists often repeat the question in both title and URL."""
    try:
        parts = urlsplit(url)
        path = parts.path.casefold().rstrip("/")
        host = parts.hostname or ""
        return (path.endswith("/search") or "/crossword-solver/" in path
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
    return search_page_error(text, search=search)
