"""Small lexical hints for preserving relationships in public research."""
import re

_WORD = re.compile(r"[^\W_]+")
_RELATIONS = (
    "founded founder founders established cofounder", "born birthplace",
    "worked employed employee employer", "graduated alumni alumnus alumna studied attended",
    "directed director", "designed designer", "published publisher", "wrote written author",
    "reached", "joined", "retired retirement", "scored scoring", "taught teacher", "released release",
    "starred starring actor actress cast", "moved relocated", "formed formation",
    "married spouse", "won winner", "played portrayed", "father", "mother",
    "references referenced", "named", "produced producer", "headquarters headquartered",
)
KINDS = {word: group.split()[0] for group in _RELATIONS for word in group.split()}
_STOP = frozenset(("the a an it they there was he she that who had their his her for by and to of with "
                   "which from this these those after before between what where when please research "
                   "search find check were has also previously someone somewhere first last name "
                   "person different been whose years year same reported prominent be widely related made "
                   "time sent more prior about is as in at on or later than now start started").split())


def kinds(text):
    return {KINDS[w] for w in _WORD.findall(text.casefold()) if w in KINDS}


def relationship(text):
    """Keep a predicate with nearby arguments from the same clause, in source order."""
    best = None
    for clause in re.split(r"[;.!?\n]| / ", text[:512]):
        words = [w for w in _WORD.findall(clause) if w.casefold() not in _STOP and len(w) > 1]
        for i, word in enumerate(words):
            if word.casefold() not in KINDS or i == len(words) - 1:
                continue
            window = words[max(0, i - 2):i + 5]
            # Keep the subject of a short noun phrase when there is room.
            if i == 3 and words[0].isalpha() and not words[0].casefold().endswith(("ed", "ing")):
                window = [words[0], *window[:6]]
            content = [w for w in window if w.casefold() not in KINDS and w.isalpha() and len(w) > 1]
            if len(content) < 2:
                continue
            names = sum(w[0].isupper() for w in content)
            score = 3 * names + min(6, len(content)) + sum(len(w) >= 8 for w in content) + int(i > 0)
            if len(" ".join(window)) <= 100 and (not best or score > best[0]):
                best = (score, " ".join(window))
    return best
