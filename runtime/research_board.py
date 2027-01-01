"""Small in-memory exchange for one verified public research case."""
from __future__ import annotations

import re
from collections import Counter, deque
from urllib.parse import urlsplit

from tools.web.quality import query_echo


def current_board():
    from .eval_integrity import ACTIVE
    state = ACTIVE.get()
    if state:
        p = state.privacy
        if p.public and p.research and not p.first and not p.blocked:
            return p.board
    return None


def _safe(value):
    from .eval_integrity import ACTIVE
    state = ACTIVE.get()
    return state and not state.source(value)


def _key(url):
    key = str(url or "").split("#", 1)[0]
    try:
        parsed = urlsplit(key)
        if (len(key) <= 512 and parsed.scheme in ("https", "http") and parsed.hostname
                and not parsed.username and not parsed.password and not query_echo(key)):
            return key
    except ValueError:
        pass
    return ""


def _failure(error):
    text = str(error or "")[:400].lower()
    for pattern, reason in (("403|captcha|access denied", "access denied"),
                            ("404|410", "missing"), ("expected pdf|application shell", "no document"),
                            ("429|rate limit", "rate limited")):
        if re.search(pattern, text):
            return reason
    return "unavailable"


class ResearchBoard:
    """Synchronous updates on the case event loop. Never store chat or file contents."""

    def __init__(self):
        self.pages: dict[str, dict] = {}
        self.failures: dict[str, str] = {}
        self.reports: deque[dict] = deque(maxlen=12)
        self.readers = None
        self.sequence = 0
        self.revisits: Counter[int] = Counter()
        self.topics: deque[tuple[set[str], set[tuple]]] = deque(maxlen=24)
        self.repeated = 0

    def join(self):
        self.sequence += 1
        return self.sequence

    def overlap(self, topic, phrases):
        repeated = any(len(phrases & past) >= 2 or
                       len(topic & old) >= max(3, min(len(topic), len(old)) / 2)
                       for old, past in self.topics)
        if topic or phrases:
            self.topics.append((topic, phrases))
        self.repeated += int(repeated)
        return repeated

    def failure(self, url, error):
        key = _key(url)
        if key and key not in self.pages and len(self.failures) < 128 and _safe(key):
            self.failures[key] = _failure(error)

    def page(self, author, item):
        key = _key(item.url)
        if not key or not _safe((key, item.excerpt)):
            return
        self.failures.pop(key, None)
        previous = self.pages.get(key)
        if previous:
            if previous["reader"] != author and author not in previous["seen"]:
                previous["seen"].add(author)
                self.revisits[author] += 1
            return
        if len(self.pages) >= 64:
            del self.pages[next(iter(self.pages))]
        self.pages[key] = dict(reader=author, url=key, excerpt=item.excerpt[:220],
                               score=item.score, seen={author})

    def report(self, author, answer):
        if answer and _safe(answer):
            text = " ".join(answer.split())
            self.reports.append({"worker": author, "report": text if len(text) <= 320
                                 else text[:160] + " … " + text[-160:]})

    def failed(self, row):
        return _key(row.get("url")) in self.failures

    def prioritize(self, rows):
        """Stable demotion of failed URLs. Keep them available for a deliberate retry."""
        if not self.failures:
            return rows
        return sorted(rows, key=self.failed)

    def snapshot(self, author):
        # One recent source per reader before filling spare slots.
        pages = [p for p in reversed(self.pages.values()) if author not in p["seen"]]
        pages.sort(key=lambda p: -p["score"])
        picked: dict[int, dict] = {}
        for page in pages:
            picked.setdefault(page["reader"], page)
        selected = list(picked.values())[:4]
        for page in pages:
            if len(selected) == 4:
                break
            if page not in selected:
                selected.append(page)
        return {
            "peer_pages": [{k: p[k] for k in ("reader", "url", "excerpt")} for p in selected],
            "unverified_reports": [r for r in self.reports if r["worker"] != author][-3:],
            "failed_reads": [{"url": k, "reason": self.failures[k]} for k in list(self.failures)[-4:]],
        }
