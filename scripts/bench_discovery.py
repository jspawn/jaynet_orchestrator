"""Offline discovery benchmark over public article captures, links and labeled queries."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from scripts.bench_retrieval import key

_STOP = frozenset("and the its has was were for this that with from had who when what which their".split())


def terms(query):
    """Literal tokens only. Never pass query operators through to FTS."""
    return list(dict.fromkeys(w for w in re.findall(r"[^\W_]+", query.casefold()[:512])
                              if len(w) >= 2 and w not in _STOP))[:20]


def index(db, records):
    db.execute("CREATE VIRTUAL TABLE docs USING fts5(url UNINDEXED, title, body, tokenize='porter unicode61')")
    for url, title, body in records:
        # Keep local passage matches comparable across short and long articles.
        for pos in range(0, max(1, min(len(body), 20000)), 1000):
            db.execute("INSERT INTO docs VALUES (?,?,?)", (key(url), title[:160], body[pos:min(pos + 1200, 20000)]))
            if pos + 1200 >= len(body):
                break


def rank(db, queries):
    """Fuse at most one vote per URL per query, regardless of page length."""
    scores = defaultdict(float)
    for query in dict.fromkeys(queries):
        expr = " OR ".join(f'"{word}"' for word in terms(query))
        if not expr:
            continue
        hits = db.execute("SELECT url FROM docs WHERE docs MATCH ? ORDER BY bm25(docs,0,3,1),url", (expr,))
        seen = set()
        for url, in hits:
            if url in seen:
                continue
            seen.add(url)
            scores[url] += 1 / (10 + len(seen))
            if len(seen) >= 50:
                break
    return sorted(scores, key=lambda u: (-scores[u], u))


def link_pool(pages, seeds):
    """Restrict outgoing links to the pages reached from this case's queries."""
    for page in pages:
        if key(page["url"]) not in seeds:
            continue
        for link in page.get("links", []):
            if key(link["url"]) not in seeds:
                yield link["url"], link["anchor"], link.get("context", "")


def positions(ranking, targets):
    return [i for i, url in enumerate(ranking, 1) if url in targets]


def measure(cases, pages):
    if not cases or not pages or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("Supply pages and a nonempty list of uniquely identified cases")
    rows = []
    with closing(sqlite3.connect(":memory:")) as db:
        index(db, ((p["url"], p.get("title", ""), p["content"]) for p in pages))
        for case in cases:
            queries = case["queries"]
            if not queries or not case["urls"]:
                raise ValueError("Missing queries or target URLs")
            articles = rank(db, queries)
            seeds = set(map(key, case["seeds"]))
            with closing(sqlite3.connect(":memory:")) as links:
                index(links, link_pool(pages, seeds))
                candidates = rank(links, queries)
                urls = {u for u, in links.execute("SELECT DISTINCT url FROM docs")}
            targets = set(map(key, case["urls"]))
            rows.append(dict(id=case["id"], outgoing=len(urls), linked=len(urls & targets),
                             link_ranks=positions(candidates, targets), links=candidates[:5],
                             local_ranks=positions(articles, targets), local_top5=articles[:5]))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("pages", type=Path)
    args = parser.parse_args()
    results = measure(json.loads(args.cases.read_text()), json.loads(args.pages.read_text()))
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
