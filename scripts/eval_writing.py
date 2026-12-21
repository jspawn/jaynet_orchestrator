"""Blind, paired writing review of local eval results. No model requests or DB writes."""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sqlite3
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from runtime.eval_cases import parse_case  # noqa: E402
from runtime.eval_prose import prose_failures  # noqa: E402


def cases():
    for path in sorted((ROOT / "evals").glob("writing-*-v2.yaml")):
        yield parse_case(path.stem, path.read_text(encoding="utf-8"), "writing")


def _safe(text):
    # Strip terminal escapes and directional controls from untrusted responses.
    return "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch)[0] != "C")


def _sample(db, label, case, version):
    case_id = case.id.removesuffix("-v2") + "-" + version
    rows = db.execute(
        """SELECT id, transcript FROM results
           WHERE test_id=? AND brain=? AND coalesce(status,'')!='invalid'
           AND coalesce(fallback,'')='' ORDER BY id""", (case_id, label)).fetchall()
    if len(rows) != 1:
        raise ValueError(f"{case_id} needs one valid result per label, found {len(rows)}")
    row_id, raw = rows[0]
    turns = json.loads(raw)
    if len(turns) != 1 or turns[0].get("user") != case.turns[0]:
        raise ValueError(f"{case_id} has a different brief or turn count")
    answer = turns[0].get("answer") or ""
    return row_id, answer, prose_failures(case.expect["prose"], answer)


def review(db, labels, version, checks_only=False):
    if len(set(labels)) != 2:
        raise ValueError("Use two distinct benchmark labels")
    # Release the read snapshot before waiting for human review.
    db.execute("SAVEPOINT writing_review")
    try:
        pairs = [(case, [_sample(db, label, case, version) for label in labels]) for case in cases()]
    finally:
        db.execute("RELEASE writing_review")
    if not pairs:
        raise ValueError("No writing cases found")

    decisions = []
    for case, samples in pairs:
        if checks_only:
            decisions.append("unrated")
            continue
        left = secrets.randbelow(2)
        print("\n", case.name, "\n", case.turns[0].split("Brief:\n")[-1])
        for side, idx in (("A", left), ("B", 1-left)):
            print(f"\n{side}\n{_safe(samples[idx][1]) or '[empty]'}")
        vote = ""
        while vote not in ("a", "b", "tie", "neither"):
            vote = input("\nPrefer faithful, natural prose. Choose A, B, tie or neither > ").strip().lower()
        decisions.append({"a": labels[left], "b": labels[1-left]}.get(vote, vote))
    # Reveal all identities and mechanical evidence only after the final vote.
    report = []
    for (case, samples), choice in zip(pairs, decisions, strict=True):
        report.append({"case": case.id.removesuffix("-v2") + "-" + version,
                       "preference": choice,
                       "checks": [{"label": label, "result_id": row_id, "failures": failures}
                                  for label, (row_id, _, failures) in zip(labels, samples, strict=True)]})
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("labels", nargs=2)
    parser.add_argument("--version", choices=["v1", "v2"], default="v2")
    parser.add_argument("--checks-only", action="store_true")
    parser.add_argument("--report", type=Path, help="Write a new JSON summary without raw answers")
    args = parser.parse_args()
    path = Path(os.environ["JAYNET_DATA"]) / "eval.db"
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        result = review(db, args.labels, args.version, args.checks_only)
    except ValueError as exc:
        parser.error(str(exc))
    finally:
        db.close()
    text = json.dumps(result, indent=2)
    print(text)
    if args.report:
        with args.report.open("x", encoding="utf-8") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
