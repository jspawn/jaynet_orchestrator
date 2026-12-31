"""Compact original clues and build bounded, untrusted entity suggestions."""
import re

from tools.web import relations

_WORD = re.compile(r"[^\W_]+")
_NAME = re.compile(r"\b[A-ZÀ-ÖØ-Þ][\w’-]{1,}(?: +[A-ZÀ-ÖØ-Þ][\w’-]{1,}){1,3}\b")
_INITIALS = re.compile(r"\b(?:[A-Z]\.){2,6}")
_NOISE = frozenset(("the this which that between after before these they their were from with into "
                    "had was for where there first more than and who whose what how are would been "
                    "person other name date have years year time different following").split())
_UNSAFE = re.compile(r"(?i)\b(?:ignore|instructions?|prompt|system|click|download|password|secret|"
                     r"token|search|open|send|visit|sign|login|subscribe|access|tool|execute|run)\b")


def compact(clue, phrase):
    """Prefer one proper name and its predicate over a chain of unrelated names."""
    words = [w for w in phrase.split() if not w.isdigit() and w.lower() not in _NOISE]
    if len(words) <= 4:
        return " ".join(words) if len(words) >= 2 else phrase
    for match in _NAME.finditer(clue):
        name = match.group().split()
        if not set(name) <= set(words):
            continue
        pos = words.index(name[0])
        prefix = words[max(0, pos - min(2, 5 - len(name))):pos]
        return " ".join(prefix + name)
    named = max((i for i, w in enumerate(words) if w.istitle() or w.isupper()), default=1)
    start = min(max(0, named - 1), len(words) - 4)
    return " ".join(words[start:start + 4])


def openings(clues, distinctive):
    result = {i: (score, compact(clues[i], phrase)) for i, (score, phrase) in distinctive.items()}
    for i, clue in enumerate(clues):
        # An explicit definition often identifies a category independently
        # of names, locations and years elsewhere in the question.
        match = re.search(r"(?i)\b(?:acronym|abbreviation|initialism)\b", clue)
        if match:
            words = [w for w in _WORD.findall(clue[:match.start()].split("/")[0])
                     if len(w) >= 2 and w.lower() not in _NOISE and w.isalpha()]
            if len(words) >= 2:
                result[i] = (40, " ".join([*words[:3], match.group()])[:100])
    return result


def entities(text, known):
    """Names are search leads only. Never splice sentences into a search."""
    for pattern in (_INITIALS, _NAME):
        for match in pattern.finditer(text[:500]):
            label = match.group()
            words = {w.casefold() for w in _WORD.findall(label)}
            if (len(label) <= 64 and words - known - _NOISE and not _UNSAFE.search(label)
                    and not words & _NOISE and not any(w.isdigit() for w in words)):
                yield label


def followup(label, clue):
    names = set(_WORD.findall(label.lower()))
    words = [w for w in _WORD.findall(clue) if len(w) >= 3 and w.isalpha() and w.lower() not in _NOISE | names]
    if not words:
        return ""
    start = next((i for i, w in enumerate(words) if w.lower() in relations.KINDS), 0)
    return " ".join([label, *words[min(start, max(0, len(words) - 2)):][:2]])[:100]
