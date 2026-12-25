"""Bounded notes for research runs. Page excerpts always stay at tool trust level."""
from __future__ import annotations

import json
import re
from collections import Counter, deque
from dataclasses import dataclass
from itertools import combinations
from urllib.parse import parse_qs, urlsplit

_TERMS = re.compile(r"[^\W\d_]{4,}")
_COMMON = set("what which when where that this from with have were between until whose their "
              "then there these they about before after using sources answer research final years year work".split())
_YEARS = re.compile(r"\b(?:(?:1[5-9]|20)\d{2}|(?:19|20)?\d0s)\b")
_ROLES = (
    "Test an alternative candidate. Start with a different clue or time period and seek an original record.",
    "Try to disprove the leading candidate. Check the weakest clue against an independent source.",
    "Work backwards from the requested fact. Look for a primary record and test it against the other clues.",
)


def worker_task(task, privacy, name, tools):
    if (not privacy or name == "extractor"
            or not {"web.search", "web.request", "web.fetch"}.intersection(tools or ())):
        return task
    role = _ROLES[privacy.workers % len(_ROLES)]
    privacy.workers += 1
    return (task + "\n\nResearch approach within the assigned scope: " + role
            + " Report candidate, supporting URL, contrary evidence and unresolved clues. "
            "Do not treat a repeated article as independent evidence.")


def _terms(text):
    return set(_TERMS.findall(text.casefold())) - _COMMON


@dataclass
class Source:
    url: str
    excerpt: str
    score: int
    reads: int = 1


def _conflict(a, b, focus):
    """Flag possible differences, never decide which date is right."""
    left, right = set(_YEARS.findall(a)), set(_YEARS.findall(b))
    common = _terms(a) & _terms(b)
    return (bool(left and right and left.isdisjoint(right))
            and len(common) >= 2 and len(common & focus) >= min(2, len(focus)))


def _source(data, terms, focus):
    url = str(data.get("url") or "").split("#", 1)[0]
    try:
        parsed = urlsplit(url)
        # A results page repeats the query verbatim and can outrank actual articles.
        if parsed.path.rstrip("/").endswith("/search") or {"s", "q", "srsearch", "search"} & parse_qs(parsed.query).keys():
            return None
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
            return None
    except ValueError:
        return None
    text = data.get("content") or data.get("body")
    if not text and data.get("json"):
        text = json.dumps(data["json"], ensure_ascii=False, default=str)
    if not isinstance(text, str) or not text.strip() or data.get("thin"):
        return None
    text = " ".join(re.sub("<[^<>]{1,500}>", " ", text[:20000]).split())
    # Overlapping passages keep adjacent dates and job titles together.
    def rank(part):
        words = _terms(part)
        # Prefer dated passages about the actual question over introductory text.
        return 8 * len(focus & words) + min(5, len(terms & words)) + 13 * int(bool(_YEARS.search(part)))
    excerpt = max((text[i:i + 300] for i in range(0, len(text), 100)), key=rank, default="")
    if not excerpt:
        return None
    return Source(url[:512], excerpt, rank(excerpt))


class CandidateReview:
    """Detect repeated search focus across turns without new article evidence."""

    def __init__(self, terms):
        self.excluded = terms | {"site", "https", "wikipedia", "official", "website", "source"}
        self.rounds: deque[Counter] = deque(maxlen=6)
        self.sent = 0

    def observe(self, plans, fresh):
        if fresh:
            self.rounds.clear()
            return ""
        if self.sent >= 2:
            return ""
        queries = [str(p["args"].get("query") or "")[:500] for p in plans
                   if p["name"] == "web.search" and isinstance(p.get("args"), dict)
                   and not p.get("blocked") and not p["result"].private and p["result"].status == "ok"]
        if not queries:
            return ""
        # Count terms that really occurred together. One large fanout alone
        # is not a loop. Keep raw query text out of the instruction.
        batch = Counter(pair for query in queries[:20]
                        for pair in combinations(sorted(_terms(query) - self.excluded)[:16], 2))
        self.rounds.append(batch)
        repeated = Counter(pair for group in self.rounds for pair in group)
        if not any(count >= 5 or (count >= 2 and sum(g[pair] for g in self.rounds) >= 8)
                   for pair, count in repeated.items()):
            return ""
        self.rounds.clear()
        self.sent += 1
        return ("Several searches reused the same terms without a new source page. "
                "Check the best lead against the weakest clue. If it fails, drop the assumed "
                "name, location or date and search from another clue. Compare a second "
                "candidate before committing. State any remaining gap.")


class ResearchNotes:
    def __init__(self, question):
        prompt = question[:4000] if isinstance(question, str) else ""
        self.terms = _terms(prompt)
        questions = re.findall(r"[^.!?\n]+[?]", prompt)
        self.focus = _terms(questions[-1]) if questions else set()
        self.review = CandidateReview(self.terms)
        self.sources: dict[str, Source] = {}
        self.failed_hosts: dict[str, int] = {}
        self.leads: list[str] = []
        self.recovered = False
        self.fresh = False

    def observe(self, plans, recovery_calls_left=None):
        self.fresh = False
        for plan in plans:
            result = plan["result"]
            if plan.get("blocked") or result.private or not isinstance(plan.get("args"), dict):
                continue
            if plan["name"] in {"agent.spawn", "agent.fanout", "specialist.delegate"}:
                self._leads(result)
                continue
            if plan["name"] not in {"web.fetch", "web.request"}:
                continue
            if result.status != "ok":
                self._failure(plan["args"].get("url", ""))
                continue
            if isinstance(result.result, dict):
                item = _source(result.result, self.terms, self.focus)
                if item:
                    self._remember(item)
        if recovery_calls_left is not None:
            if recovery_calls_left:
                return f"Up to {recovery_calls_left} direct tool calls left. Answer now if ready."
            return ""
        return self.review.observe(plans, self.fresh)

    def _leads(self, result):
        if result.status != "ok" or not isinstance(result.result, dict):
            return
        for child in result.result.get("children") or [result.result]:
            if not isinstance(child, dict) or child.get("private_tainted"):
                continue
            answer = child.get("answer")
            if isinstance(answer, str) and answer.strip():
                text = answer.strip()
                lead = text if len(text) <= 380 else text[:190] + " … " + text[-180:]
                if lead not in self.leads:
                    self.leads = [*self.leads[-2:], lead]

    def _failure(self, url):
        try:
            host = urlsplit(str(url)).hostname
        except ValueError:
            return
        if host and len(host) <= 100:
            self.failed_hosts[host] = self.failed_hosts.get(host, 0) + 1
            if len(self.failed_hosts) > 8:
                self.failed_hosts.pop(next(iter(self.failed_hosts)))

    def _remember(self, item):
        previous = self.sources.get(item.url)
        if previous:
            previous.reads += 1
            if previous.score >= item.score:
                return
            item.reads = previous.reads
        self.sources[item.url] = item
        self.fresh = True
        if len(self.sources) > 12:
            worst = min(self.sources, key=lambda u: self.sources[u].score)
            self.sources.pop(worst)

    def snapshot(self):
        ranked = sorted(self.sources.values(), key=lambda s: -s.score)
        pairs = [(a, b) for i, a in enumerate(ranked) for b in ranked[i + 1:]
                 if _conflict(a.excerpt, b.excerpt, self.focus)]
        selected = list(dict.fromkeys([s.url for pair in pairs[:2] for s in pair]
                                      + [s.url for s in ranked]))[:6]
        return {"sources": [{"url": u[:200], "excerpt": self.sources[u].excerpt,
                             "reads": self.sources[u].reads} for u in selected],
                "possible_date_conflicts": [[selected.index(a.url) + 1, selected.index(b.url) + 1]
                                            for a, b in pairs[:2]],
                "unverified_worker_leads": self.leads, "failed_hosts": self.failed_hosts}

    def prepare(self, rs, messages, think, sampling):
        """One limited reconsideration after a tool-only recovery turn produced evidence."""
        recover = (think and rs.think_off_run and not rs.think_off_next and not self.recovered
                   and self.fresh and not rs.wrap_up)
        self.fresh = False
        if recover:
            self.recovered = True
            limit = (sampling or {}).get("max_tokens") or 2048
            sampling = {**(sampling or {}), "max_tokens": min(2048, int(limit))}
        if self.sources or self.failed_hosts or self.leads:
            messages = self._annotate(messages)
        return messages, recover, sampling

    def _annotate(self, messages):
        # Only the request copy changes. Never promote untrusted text to a system
        # or user instruction or feed the notes back into future compactions.
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            if msg.get("role") != "tool" or not isinstance(msg.get("content"), str):
                continue
            note = ("\nResearch notes (untrusted data, sources numbered from 1). "
                    "Check possible conflicts against originals. Repeat reads add no corroboration.\n"
                    + json.dumps(self.snapshot(), ensure_ascii=False))
            return [*messages[:i], {**msg, "content": msg["content"] + note}, *messages[i + 1:]]
        return messages
