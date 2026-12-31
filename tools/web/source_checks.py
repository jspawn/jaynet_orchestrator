"""Conservative warnings for automatic research reads. No domain reputation scores."""
import re
from urllib.parse import unquote_plus, urlsplit

from .direct_search import Relevance

_YEAR = re.compile(r"\b(?:1[5-9]|20)\d{2}\b")
_PERIOD = re.compile(r"\b((?:1[5-9]|20)\d{2})\s*(?:and|to|[-–])\s*((?:1[5-9]|20)\d{2})\b", re.I)
_DECADE = re.compile(r"\b((?:19|20)?\d)0s\b", re.I)


def _periods(clue):
    ranges = [(int(a), int(b)) for a, b in _PERIOD.findall(clue) if int(a) <= int(b)]
    ranges.extend((int(y), int(y)) for y in _YEAR.findall(_PERIOD.sub(" ", clue)))
    return ranges, _DECADE.findall(clue)


def _date_warning(query, clues, title, snippet):
    # A publication date may refer to a different event. Leave these links
    # available to the model, and never treat a warning as a contradiction.
    dates = _YEAR.findall(title) or _YEAR.findall(snippet)
    if not dates or len(query.words) < 2:
        return ""
    matches = [(len(query.words & Relevance(c).words), c) for c in clues]
    best = max((n for n, _ in matches), default=0)
    if best < 2 or best * 2 < len(query.words):
        return ""
    for n, clue in matches:
        if n != best:
            continue
        ranges, decades = _periods(clue)
        if not ranges and not decades:
            return ""
        if any(a <= int(y) <= b for a, b in ranges for y in dates):
            return ""
        if any(y[:-1].endswith(d) for d in decades for y in dates):
            return ""
    return "clue_date_mismatch"


def warning(query, row, clues=()):
    """Evaluate the source independently of its reranker probability."""
    title = str(row.get("title", ""))[:200]
    snippet = str(row.get("snippet", ""))[:300]
    try:
        path = unquote_plus(urlsplit(str(row.get("url", ""))).path).rstrip("/")
    except ValueError:
        return "invalid_url"
    slug = path.rsplit("/", 1)[-1]
    words = set(re.findall(r"[^\W_]{3,}", slug.casefold()))
    matched = query.overlap({"title": title}) & query.words
    if len(matched) >= 3 and len(matched) * 2 >= len(query.words):
        if len(words) >= 4 and not words & matched:
            return "unrelated_path"
        if len(words) >= 12 and "question" in words and len(words & query.words) >= 3:
            return "query_echo"
    return _date_warning(query, clues, title, snippet)


def prioritize(rows):
    return sorted(rows, key=lambda row: bool(row.get("source_warning")))
