"""Shared exact-answer matching for evals and research diagnostics."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation

MATCHER_VERSION = 2

_NUMERIC_RE = re.compile(
    r"^\s*([+\-\u2212])?\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*\.?\s*$"
)
_THOUSANDS_RE = re.compile(r"(?<!\d)(\d{1,3}(?:,\d{3})+)(?!\d)")
_SIGNED_NUM_RE = re.compile(r"(?<!\w)[\-\u2212]\s*(?=\d)")
_ZERO_NEG_RE = re.compile(r"(?<!\w)-(0+(?:\.0+)?)\b")
_NEG_SENTINEL = " __neg_sign__ "


def _parse_numeric(text: str) -> Decimal | None:
    """Parse a standalone signed number with optional valid thousands grouping."""
    s = unicodedata.normalize("NFKC", str(text))
    m = _NUMERIC_RE.fullmatch(s)
    if not m:
        return None
    sign, whole, frac = m.groups()
    digits = whole.replace(",", "")
    raw = ("-" if sign in ("-", "\u2212") else "") + digits + (f".{frac}" if frac else "")
    try:
        val = Decimal(raw)
    except InvalidOperation:
        return None
    return Decimal(0) if val == 0 else val


def normalize_exact(s: str) -> str:
    """GAIA-style normalization: case/unicode-fold, preserve numeric signs,
    strip only validated thousands separators (1,000 -> 1000, never 1,5 -> 15),
    normalize trailing .0, drop articles when other tokens remain, and collapse
    punctuation/whitespace."""
    s = unicodedata.normalize("NFKC", str(s)).lower()
    s = _THOUSANDS_RE.sub(lambda m: m.group(1).replace(",", ""), s)
    s = re.sub(r"(\d+)\.0+\b", r"\1", s)
    s = _SIGNED_NUM_RE.sub(_NEG_SENTINEL, s)
    # Keep token boundaries around punctuation; restore protected negative signs.
    no_punct = re.sub(r"[^\w\s]", " ", s)
    no_punct = re.sub(r"\s+", " ", no_punct).strip()
    no_punct = re.sub(r"\b__neg_sign__\s+", "-", no_punct)
    no_punct = _ZERO_NEG_RE.sub(r"\1", no_punct)
    stripped = re.sub(r"\b(a|an|the)\b", " ", no_punct)
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return stripped or no_punct


def year_range(text: str) -> tuple[int, int] | None:
    """A complete span only. Never infer century rollover or expand a possible month."""
    match = re.fullmatch(
        r"(?:(?:from\s+)?([12][0-9]{3})\s+to\s+([12][0-9]{3})"
        r"|([12][0-9]{3})\s*[-–—]\s*([0-9]{2}|[12][0-9]{3}))\.?",
        text.strip(), re.IGNORECASE)
    if not match:
        return None
    first, last = match.groups()[:2] if match[1] else match.groups()[2:]
    start, end = int(first), int(last)
    if len(last) == 2:
        if end <= 12:
            return None
        end += start // 100 * 100
    return (start, end) if start < end else None


def exact_candidates(answer: str) -> list[str]:
    """What the agent 'meant' as its final answer: the marker's answer line,
    text after the last 'final answer:' marker, else the last non-empty line,
    else the whole answer — compared normalized against answer_exact_any."""
    cands: list[str] = []
    parts = re.split(r"final answer\s*[:：]", answer, flags=re.IGNORECASE)
    if len(parts) > 1 and parts[-1].strip():
        marked = parts[-1].strip()
        cands.append(marked.splitlines()[0].strip())
        cands.append(marked)
    lines = [line.strip() for line in answer.splitlines() if line.strip()]
    if lines:
        cands.append(lines[-1])
    cands.append(answer)
    return cands


def matches_exact(candidates: Iterable[str], exact: Iterable[str],
                  *, tags: Iterable[str] = ()) -> bool:
    """Compare extracted candidates against expected exact answers."""
    cand_list = list(candidates)
    exact_list = list(exact)
    wanted_num = {v for n in exact_list if (v := _parse_numeric(n)) is not None}
    wanted_txt = {w for n in exact_list if (w := normalize_exact(n))}
    for cand in cand_list:
        c_num = _parse_numeric(cand)
        if c_num is not None and c_num in wanted_num:
            return True
        norm = normalize_exact(cand)
        if norm and norm in wanted_txt:
            return True
    if "browsecomp" not in set(tags):
        return False
    spans = {span for n in exact_list if (span := year_range(n))}
    return any(year_range(c) in spans for c in cand_list) if spans else False


def matches_exact_answer(answer: str, exact: Iterable[str],
                         *, tags: Iterable[str] = ()) -> bool:
    """Evaluate a full model answer string against expected exact answers."""
    ans = (answer or "").strip()
    if not ans:
        return False
    return matches_exact(exact_candidates(ans), exact, tags=tags)


def literal_normalize(text: str) -> str:
    """Legacy token-folding normalizer retained for side-by-side diagnostics."""
    return " ".join(re.findall(r"[^\W_]+", str(text or "").casefold()))


def literal_exact(answer: str, exact: Iterable[str]) -> bool:
    """Legacy last-line token diagnostic, kept separately from matches_exact."""
    lines = (answer or "").strip().splitlines()
    last = lines[-1].split("FINAL ANSWER:")[-1].strip() if lines else ""
    norm = literal_normalize(last)
    if not norm:
        return False
    wanted = {w for v in exact if (w := literal_normalize(v))}
    return norm in wanted
