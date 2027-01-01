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


# An explicit subject early in the question can tie a later clue back to
# the request. Don't infer one from a search result or a generated answer.
_SUBJECTS = frozenset((
    "actor actress architect artist author band book building character city club college company "
    "composer country designer developer director engineer festival film founder game hotel illustrator "
    "journalist monument movie museum musician novel organisation organization painter paper person "
    "player politician programmer researcher restaurant school scientist series singer software song "
    "team thesis university village writer").split())
_GENERIC = _NOISE | frozenset((
    "also any answer based character details different earlier facts famous following founder "
    "give history identify inclusive information list more movie named originally played previously "
    "published released role series someone specific spoke surname tell title wonder writing another "
    "january february march april may june july august september october november december").split())


def subject(question):
    """Prefer an explicit head noun near the start. Stop at a secondary clause."""
    words = _WORD.findall(question[:150])[:8]
    for i, word in enumerate(words):
        if word.casefold() == "of" and i and words[i - 1].casefold() in {"name", "title"}:
            continue
        if word.casefold() in {"for", "by", "of", "after", "before", "from", "with", "about"}:
            break
        if word.casefold() not in _SUBJECTS:
            continue
        parts = [word]
        if (i and (words[i - 1].istitle() or words[i - 1].isupper())
                and words[i - 1].casefold() not in _GENERIC | {"a", "an", "research", "find", "investigate"}):
            parts.insert(0, words[i - 1])
        if i + 1 < len(words) and words[i + 1].casefold() == "founder":
            parts.append(words[i + 1])
        if i + 2 < len(words) and words[i + 1] == "in" and words[i + 2].isupper():
            parts.append(words[i + 2])
        return " ".join(parts)
    return ""


def generic(query, *, standalone=True):
    """Preserve quoted terms, explicit scopes, proper names and short entity searches."""
    if re.search(r'["“”:]', query) or _INITIALS.search(query):
        return False
    words = _WORD.findall(query)
    if any(w.isupper() and len(w) >= 2 for w in words) or _NAME.fullmatch(query.strip()):
        return False
    useful = {w.casefold() for w in words if not w.isdigit()} - _GENERIC
    if not useful:
        return True
    if standalone and len(useful) == 1 and len(words) >= 3:
        return not any(w.isdigit() or w[0].isupper() for w in words)
    return False


def anchored(subject, phrase):
    """Only combine words from the original question. Keep proper names intact."""
    if not subject:
        return phrase
    known = set(subject.casefold().split())
    rest = [word for word in phrase.split() if word.casefold() not in known]
    if not rest or generic(" ".join(rest), standalone=False):
        return ""
    query = " ".join([subject, *rest])
    return query if len(query) <= 100 and not _UNSAFE.search(query) else ""


def rank_for_question(rows, query, subject, terms):
    """Promote evidence for independent question terms within a small rank window."""
    asked = set(_WORD.findall(query.casefold()))
    remaining = terms - asked - _GENERIC
    topic = set(subject.casefold().split())

    def priority(item):
        index, row = item
        text = f"{row.get('title', '')} {row.get('snippet', '')}"
        words = set(_WORD.findall(text.casefold()))
        extra = remaining & words
        credit = min(3, len(extra)) + int(bool(topic and topic <= words))
        return index - credit

    return [row for _, row in sorted(enumerate(rows), key=priority)]
