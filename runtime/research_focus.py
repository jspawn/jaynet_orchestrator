"""Bounded search choices for verified public research parents."""
from __future__ import annotations

import re
from collections import deque

from tools.web import relations

_TYPES = frozenset(
    "actor artist author band book city club company designer director film game musician "
    "novel organization player school scientist series singer song team university writer".split())
_WORD = re.compile(r"[^\W_]+")
_DEFINITION = re.compile(r"\b(?:is|was|are|were) (?:an? |the )?([^.;:!?]{1,68})")
_INITIALS = re.compile(r"(?:[A-Z]\.){2,8}")


def subject_fit(query, title, snippet):
    """Prefer the requested subject over works by it or pages mentioning it."""
    wanted = set(_WORD.findall(query.casefold())) & _TYPES
    if len(wanted) != 1:
        return 0
    qualifier = re.search(r"\(([^()]{1,50})\)\s*$", title)
    if qualifier:
        kinds = set(_WORD.findall(qualifier[1].casefold())) & _TYPES
        if kinds:
            return 1 if kinds & wanted else -1
    intro = snippet[:180].casefold()
    definition = _DEFINITION.search(intro)
    if definition:
        kind = next((w for w in _WORD.findall(definition[1]) if w in _TYPES), None)
        if kind:
            return 1 if kind in wanted else -1
    if _INITIALS.fullmatch(title.strip()) and "acronym" in query.casefold():
        return int(bool(wanted.intersection(_WORD.findall(intro))))
    return 0


def _signature(query):
    # Keep numbers, names and quoted phrases. Different constraints can be decisive.
    return frozenset(re.findall(r'"[^"]+"|[-+]?[^\W_]+', query.casefold()))


class SearchWindow:
    """Reserve search slots before a parallel batch. Reads never consume slots."""

    def __init__(self):
        self.recent = deque(maxlen=6)
        self.turn = -1
        self.used = 0
        self.refusals = 0
        self.follow_until = -1

    def after_page(self, turn):
        self.follow_until = turn + 1
        self.recent.clear()

    def focused(self, turn):
        return turn <= self.follow_until

    def reserve(self, query, turn, gaps, labels, narrow, source="auto"):
        if self.turn != turn:
            self.turn, self.used = turn, 0
        words = _signature(query[:512])
        if not words:
            return ""
        words = words | {"source:" + str(source)[:64]}
        reason = self._reason(words, query, turn, gaps, labels, narrow)
        if reason:
            self.refusals += 1
            return reason
        self.recent.append(words)
        self.used += 1
        return ""

    def _reason(self, words, query, turn, gaps, labels, narrow):
        if self.used >= (1 if narrow or self.focused(turn) else 2):
            return "Search batch full. Inspect these results before another lookup."
        if words in self.recent or any(len(old) >= 6 and old < words and len(words - old) == 1
                                       and words - old <= {"official", "website", "online", "information"}
                                       for old in self.recent):
            return "Repeated search. Read a lead or change the subject or relationship."
        if self.focused(turn) and gaps and labels:
            tokens = set(_WORD.findall(query.casefold()))
            named = any(set(_WORD.findall(label.casefold())) <= tokens for label in labels)
            overlap = max(len(keys & tokens) for keys in gaps.values())
            actions = relations.kinds(query)
            missing_action = any(actions & relations.kinds(" ".join(keys)) for keys in gaps.values())
            if not (overlap >= 2 or (named and (overlap or missing_action))):
                return ("Check a discovered name against a missing clue, use two terms from "
                        "an unresolved clue, or open a related source.")
        return ""
