"""Summarize isolated reader comparisons after inference. Never read labels during research."""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote

from runtime.eval_cases import parse_case
from runtime.eval_matching import MATCHER_VERSION, literal_exact, matches_exact_answer
from scripts.bench_evidence import normalize
from scripts.bench_search_handoff import LOCAL


def key(url):
    return str(url or "").split("#")[0].rstrip("/")


def _tokens(stats, kind, event):
    role = "reader" if kind == "source_reader" else "brain"
    if role == "reader" and not event.get("model"):
        return
    if event.get("served_model") != LOCAL:
        raise ValueError("Unexpected model in solo results")
    usage = event["usage"]
    stats[role + "_calls"] += 1
    prompt = int(usage["prompt_tokens"])
    stats[role + "_prompt"] += prompt
    stats[role + "_peak"] = max(stats[role + "_peak"], prompt)
    stats[role + "_completion"] += int(usage["completion_tokens"])


def _inspect(stats, event, leads, read, labels):
    if event["status"] != "ok":
        return
    if event.get("private"):
        raise ValueError("Unexpected private tool result")
    tool = event["tool"]
    if tool == "web.search":
        try:
            hits = json.loads(event["result_preview"])["result"]
        except ValueError:
            stats["clipped_searches"] += 1
            return
        for hit in hits:
            title = hit.get("title", "")
            haystack = " " + normalize(title + " " + unquote(hit.get("url", ""))) + " "
            if any(" " + label + " " in haystack for label in labels):
                leads.add(key(hit["url"]))
    if tool in ("web.fetch", "web.request"):
        read.add(key(event["args"]["url"]))


def timing(events):
    """Split wall time by serial loop phase, counting parallel waits once."""
    elapsed = Counter()
    previous = started = None
    phase = ""
    for ts, kind, event in events:
        if kind == "model_start":
            started = ts
        if kind == "model_turn" and started is not None:
            elapsed["brain_s"] += ts - started
            started = None
        if kind == "tool_result":
            if previous is not None and event.get("tool", "").startswith("web."):
                elapsed["web_s"] += ts - previous
            phase = "inspect"
        if kind == "source_reader" and phase == "inspect" and previous is not None:
            elapsed["inspect_s"] += ts - previous
        # Usage events immediately precede their reader event. Include that wait.
        if kind != "cost" or phase != "inspect":
            previous = ts
        if kind == "model_start":
            phase = "brain"
    return {key: round(elapsed[key], 3) for key in ("web_s", "brain_s", "inspect_s")}


def _trace_answer(events):
    for _, kind, event in reversed(events):
        if kind == "run_finish" and isinstance(event.get("answer"), str):
            return event["answer"]
    return ""


def measure(db, row, labels, case=None):
    stats = Counter(dict.fromkeys((
        "brain_calls", "brain_prompt", "brain_peak", "brain_completion",
        "reader_calls", "reader_prompt", "reader_peak", "reader_completion",
        "clues", "covered", "fallbacks", "clipped_searches", "digest_peak_bytes"), 0))
    leads, read, shown = set(), set(), set()
    events = [(ts, k, json.loads(p)) for ts, k, p in db.execute(
        "SELECT ts,kind,payload_json FROM events WHERE run_id=? ORDER BY id", (row["trace"],))]
    for _, kind, event in events:
        if kind in ("model_turn", "source_reader"):
            _tokens(stats, kind, event)
            stats["fallbacks"] += int(bool(event.get("fallback")))
        if kind == "tool_result":
            _inspect(stats, event, leads, read, labels)
        if kind == "model_start":
            discovery = event.get("discovery", {})
            for field in ("clues", "covered"):
                stats[field] = max(stats[field], discovery.get(field, 0))
            ctx = event.get("reader_context", {})
            shown.update(key(url) for url in ctx.get("urls", ()))
            stats["digest_peak_bytes"] = max(stats["digest_peak_bytes"], ctx.get("bytes", 0))
    if not stats["brain_calls"]:
        raise ValueError("Missing brain trace")
    full_answer = row.get("full_answer") or _trace_answer(events) or row.get("answer") or ""
    exact = row["exact"]
    lit_exact = row.get("literal_exact", row["exact"])
    if case is not None and (expected := (case.expect or {}).get("answer_exact_any")):
        exact = matches_exact_answer(full_answer, expected, tags=case.tags)
        lit_exact = literal_exact(full_answer, expected)
    return {k: row[k] for k in ("stage", "case", "mode", "status", "seconds", "claims",
                                "trace", "answer")} | {
        "exact": exact, "literal_exact": lit_exact,
        "exact_matcher_version": MATCHER_VERSION,
    } | dict(stats) | timing(events) | {
        "unique_reads": len(read), "digest_urls": len(shown),
        "labelled_urls": len(leads), "labelled_read": len(leads & read),
        "total_tokens": sum(stats[role + suffix] for role in ("brain", "reader")
                            for suffix in ("_prompt", "_completion"))}


def score(state, cases):
    rows = []
    with closing(sqlite3.connect((state / "trace.db").resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for stage in ("replay", "live"):
            for case in cases:
                labels = {normalize(a) for a in case.expect["answer_exact_any"]} - {""}
                for mode in ("off", "passages", "facts"):
                    path = state / stage / f"{mode}-{case.id}.json"
                    if path.is_file():
                        row = json.loads(path.read_text())
                        if (row["case"], row["mode"], row["stage"]) != (case.id, mode, stage):
                            raise ValueError("Result identity mismatch")
                        rows.append(measure(db, row, labels, case=case))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    parser.add_argument("cases", type=Path, nargs="+")
    args = parser.parse_args()
    cases = [parse_case(p.stem, p.read_text(), "custom") for p in args.cases]
    rows = score(args.state, cases)
    if not rows:
        parser.error("No completed trials")
    with (args.state / "reader_trials.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    for stage, mode in sorted({(r["stage"], r["mode"]) for r in rows}):
        group = [r for r in rows if (r["stage"], r["mode"]) == (stage, mode)]
        totals = {k: round(sum(r[k] for r in group), 2) for k in (
            "seconds", "total_tokens", "covered", "clues", "unique_reads", "labelled_read", "labelled_urls")}
        print(stage, mode, f'{sum(r["exact"] for r in group)}/{len(group)}', totals)


if __name__ == "__main__":
    main()
