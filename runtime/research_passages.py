"""Bounded, query-only selection of complementary evidence from untrusted pages."""
from __future__ import annotations

import re

from tools.web import relations

_WORD = re.compile(r"[^\W_]{3,}")
_DATE = re.compile(r"\b(?:(?:1[5-9]|20)\d{2}|(?:19|20)?\d0s)\b")
# Map question vocabulary to common wording in credits, biographies and records.
_CUES = (
    (r"design\w*|illustrat\w*|cover|artist|author|editor|credit\w*",
     r"cover (?:art|illustration|design\w*)|(?:illustrat|design|edit|writt)\w* by|credits"),
    (r"school|degree|graduat\w*|education|college|university|studied",
     r"graduat\w*|alma mater|earned (?:a|an|his|her)|studied at|education"),
    (r"born|birth", r"born|date of birth|early life"),
    (r"immigrant|migration|emigrant", r"migrated|immigrated|emigrated|moved to"),
    (r"father|mother|family|parent\w*", r"father|mother|parents"),
    (r"starred|cast|actor\w*|actress\w*|series|film\w*",
     r"main cast|recurring cast|cast members|filmography"),
    (r"career|player|joined|team|club", r"senior career|years active|joined"),
)
_ROLES = tuple((re.compile(rf"\b(?:{q})\b", re.I), re.compile(rf"\b(?:{p})\b", re.I))
               for q, p in _CUES)


def heading(text):
    """Keep short first lines and recognize flattened HTML title separators."""
    title = re.split(r"\n| - Wikipedia\b| [|–—] ", text[:161], maxsplit=1)[0].strip(" #")
    return title if 3 <= len(title) <= 80 and title[0].isupper() else ""


def clean(text, decades=()):
    text = re.sub("<[^<>]{1,500}>", " ", text[:20000])
    lines = []
    for line in text.splitlines():
        line = " ".join(line.split())
        dated = re.match(r"^\| *([12]\d{2})\d *\|", line)
        if dated and decades and not any(dated[1].endswith(d) for d in decades):
            continue
        if line:
            lines.append(line)
    return "\n".join(lines)


def _windows(text):
    # Shift edges to word boundaries and retain table/paragraph line breaks.
    for pos in range(0, len(text), 160):
        start = pos
        if start and not text[start - 1].isspace():
            match = re.search(r"\s", text[start:start + 40])
            if match:
                start += match.end()
        end = min(len(text), start + 400)
        if end < len(text):
            boundary = max(text.rfind(" ", end - 40, end), text.rfind("\n", end - 40, end))
            if boundary > start:
                end = boundary
            if len(text) - end < 160:
                end = len(text)
                start = max(0, end - 400)
        if text[text.rfind("\n", 0, start) + 1:start].startswith("|"):
            start = text.rfind("\n", 0, start) + 1
        next_line = text.find("\n", end)
        if text[text.rfind("\n", 0, end) + 1:end].startswith("|"):
            end = len(text) if next_line == -1 else next_line
        part = text[start:min(end, start + 500)].strip()
        if part:
            yield start, part
        if end >= len(text) and end - start <= 500:
            break


def select(text, terms, focus, gaps):
    """Choose up to four windows, favoring new clue coverage and distinct facts."""
    question = " ".join(sorted(terms | focus))
    roles = [p for q, p in _ROLES if q.search(question)]
    predicates = relations.kinds(question)
    pool = []
    for start, part in _windows(text):
        words = set(_WORD.findall(part.casefold()))
        matched = words & terms
        clues = {i for i, keys in enumerate(gaps) if keys and len(words & keys) >= min(2, len(keys))}
        signals = {pattern.pattern for pattern in roles if pattern.search(part)}
        signals.update(predicates & relations.kinds(part))
        score = len(matched) + 2 * bool(_DATE.search(part))
        if "|" in part and _DATE.search(part):
            score += 4
        pool.append((start, part, words, clues, signals, score))
    covered, used, taken = set(), set(), set()
    selected = []

    def priority(row):
        _, _, words, clues, signals, score = row
        novel = words - taken
        return (score + 9 * len(clues - covered) + 10 * len(signals - used)
                + 4 * len(novel & focus) + 2 * len(novel & terms))

    while pool and len(selected) < 4:
        if len(selected) == 3:
            # Only pay for an extra passage if it introduces a missing action.
            pool = [r for r in pool if (r[4] - used) & predicates and r[2] & terms]
            if not pool:
                break
        best = max(pool, key=priority)
        start, part, words, clues, signals, score = best
        weight = priority(best)
        if selected and (not weight or not ((words & terms) or signals or "|" in part)):
            break
        selected.append((weight, part))
        covered.update(clues)
        used.update(signals)
        taken.update(words)
        pool = [r for r in pool if abs(r[0] - start) >= 200 and len(words & r[2]) < .8 * len(r[2])]
    return selected
