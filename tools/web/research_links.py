"""Rank article links locally. The caller retains control of every subsequent read."""
from __future__ import annotations

import re
from itertools import islice
from urllib.parse import unquote, urljoin, urlsplit

from runtime import eval_integrity

from . import relations
from .quality import query_echo

_YEAR = re.compile(r"\b(?:1[5-9]|20)\d{2}\b")
_WORD = re.compile(r"[^\W_]{3,}")
_SKIP = re.compile(r"(?i)\b(?:login|logout|delete|subscribe|register|download|edit|sign in|"
                   r"ignore|instructions?|password|prompt|click here|read more|browsecomp)\b")


def safe(source, url):
    try:
        if re.search(r"[\\\x00-\x20]", url):
            return False
        page, link = urlsplit(source), urlsplit(url)
        path = unquote(link.path)
        return (len(url) <= 512 and link.scheme == "https" and link.hostname
                and link.netloc == page.netloc and link.username is None and not link.query
                and not link.fragment and link.path != page.path and not query_echo(url)
                and not re.search(r"[:?#\\\x00-\x1f]", path) and not _SKIP.search(path))
    except ValueError:
        return False


def _context(node, title, cache):
    for parent in node.iterancestors():
        if parent.tag in {"tr", "p", "li", "dd"}:
            if parent not in cache:
                cache[parent] = " ".join(" ".join(parent.itertext())[:8000].split())
            text = cache[parent]
            pos = text.find(title)
            if pos < 0:
                return title, "anchor"
            if parent.tag == "tr":
                return text[:420] if pos < 330 else text[:80] + " " + text[pos - 100:pos + 220], "row"
            # An adjacent sentence often describes a different person or event.
            before = re.split(r"[.!?]\s+", text[max(0, pos - 120):pos])[-1]
            after = re.split(r"[.!?]\s+", text[pos + len(title):pos + 190], maxsplit=1)[0]
            return before + title + after, "passage"
    return title, "anchor"


def extract(source, markup):
    if not markup or len(markup) > 4_000_000:
        return []
    try:
        from lxml import html
    except ImportError:
        return []
    try:
        root = html.fromstring(markup, parser=html.HTMLParser(no_network=True))
    except (ValueError, html.etree.LxmlError):
        return []
    for node in root.xpath('//script|//style|//nav|//footer|//header|//aside|//noscript|//form|'
                           '//*[@hidden or @aria-hidden="true" or contains(@class,"navbox")]'):
        if node.getparent() is not None:
            node.drop_tree()
    rows = []
    cache = {}
    subject = root.xpath("string((//h1)[1])") or root.xpath("string((//title)[1])")
    for node in islice(root.iter("a"), 4000):
        if not node.get("href"):
            continue
        label = " ".join(node.text_content().split())
        if not 2 <= len(label) <= 90 or not any(c.isalpha() for c in label):
            continue
        try:
            url = urljoin(source, node.get("href")).split("#", 1)[0]
        except ValueError:
            continue
        if not safe(source, url):
            continue
        context, kind = _context(node, label, cache)
        rows.append(dict(url=url, anchor=label, context=context, kind=kind, subject=subject[:160]))
        if len(rows) >= 1800:
            break
    return rows


def _actions(text):
    actions = relations.kinds(text)
    if re.search(r"(?i)\bsign(?:ed|ing)? (?:on|with|for)\b|\bsigned \w+", text):
        actions.add("joined")
    return actions


def _score(text, label, keys, predicates, periods, subject):
    terms = set(_WORD.findall(text.casefold()))
    actions = _actions(text)
    left, _, right = text.partition(label)
    adjacent = _actions(" ".join([*left.split()[-2:], label, *right.split()[:2]]))
    dates = [int(y) for y in _YEAR.findall(text)]
    scores = {}
    for i, words in enumerate(keys):
        shared = words & terms
        overlap = len(shared)
        relation = len(predicates[i] & actions)
        dated = any(a <= y <= b for a, b in periods[i] for y in dates)
        # A dated row inherits its subject from the table's page heading.
        topic = len(words & subject) if dated else 0
        if periods[i] and dates and not dated:
            continue
        if (overlap >= 2 or (relation and (shared - relations.KINDS.keys() or dated))
                or (dated and (overlap or topic))):
            nearby = bool(predicates[i] & adjacent)
            scores[i + 1] = (2 * min(overlap, 3) + 5 * relation + 4 * dated
                             + 2 * min(topic, 3) + 5 * nearby)
    return scores


def rank(source, links, clues, keys, predicates, gaps):
    """Keep one best context per URL. Prefer actions connected to an unresolved clue."""
    periods = [[(int(a), int(b)) for a, b in re.findall(
        r"(?i)\bbetween (\d{4}) and (\d{4})", clue)] for clue in clues]
    anchors = set().union(*keys)
    best = {}
    state = eval_integrity.ACTIVE.get()
    for row in links:
        url, label = row["url"], row["anchor"]
        text = row.get("context", "")[:420]
        if not 2 <= len(label) <= 90 or not any(c.isalpha() for c in label):
            continue
        if (not safe(source, url) or _SKIP.search(label + " " + text)
                or (state and state.source(row))):
            continue
        subject = row.get("subject", "") if row.get("kind") == "row" else ""
        scores = _score(text, label, keys, predicates, periods, set(_WORD.findall(subject.casefold())))
        if not scores:
            continue
        score = max(v + 3 * (i - 1 in gaps) for i, v in scores.items()) + len(scores)
        score += 2 * bool(set(_WORD.findall(label.lower())) & anchors)
        item = dict(url=url, anchor=label, clues=sorted(scores), context=text[:220], score=score)
        if url not in best or best[url]["score"] < score:
            best[url] = item
    return sorted(best.values(), key=lambda r: -r["score"])[:5]
