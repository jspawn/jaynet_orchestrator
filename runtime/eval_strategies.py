"""Case-weighted strategy outcomes with within-benchmark controls."""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from statistics import fmean


def snapshot(ctx, provenance, judge, delegation):
    runs = ctx.integrity.strategies
    if not runs:
        return None
    variant = ctx.variant or {}
    key = None
    if variant.get("_benchmark_id") and delegation:
        try:
            evidence = json.loads(delegation)
        except (ValueError, TypeError, RecursionError):
            evidence = None
        if isinstance(evidence, dict) and evidence.get("model"):
            options = {k: v for k, v in variant.items() if k not in ("label", "reps", "strategy_level")}
            # Include the benchmark ID, tool surface and model provenance. Only
            # strategy level, repetition count and display label may differ.
            group = [options, evidence["model"], evidence.get("brain"), judge,
                     sorted(ctx.disabled_tools or ()), sorted(ctx.tools or ()), provenance]
            key = hashlib.sha256(json.dumps(group, sort_keys=True, default=str).encode()).hexdigest()
    return json.dumps({"match": key, "requested": variant.get("strategy_level"), "runs": runs})


def _load(raw):
    if not raw:
        return None
    try:
        data = json.loads(raw)
        runs = data["runs"]
        if not isinstance(runs, list) or not runs or len(runs) > 128:
            return None
        for item in runs:
            if not all(isinstance(item.get(k), str) for k in ("family", "strength", "level", "role")):
                return None
            if item["role"] not in ("brain", "worker") or item["level"] not in ("off", "lightweight", "standard", "deep"):
                return None
            if not isinstance(item.get("phases"), dict) or not all(
                    type(n) is int and 0 < n <= 1000000 for n in item["phases"].values()):
                return None
            if type(item.get("edits")) is not int or type(item.get("ok")) is not bool:
                return None
        if data.get("match") is not None and not isinstance(data["match"], str):
            return None
        return data
    except (AttributeError, TypeError, KeyError, ValueError, RecursionError):
        return None


def _summary(key, entries, controls):
    label, role, strength, family, level = key
    phases: Counter = Counter()
    cases = defaultdict(list)
    matched = defaultdict(list)
    edits = checked = successful = calls = 0
    for row, group, items in entries:
        case = row["test_id"]
        cases[case].append(row["passed"])
        if level != "off" and group in controls:
            matched[case].append(row["passed"] - fmean(controls[group]))
        for item in items:
            phases.update(item["phases"])
            calls += 1
            successful += item["ok"]
            if item["edits"]:
                edits += 1
                checked += item.get("checked") is True
    return {"label": label, "role": role, "family": family, "strength": strength, "level": level,
            "cases": len(cases), "runs": len(entries), "calls": calls, "ok": successful,
            "pass_rate": fmean(fmean(v) for v in cases.values()),
            "matched": len(matched), "gain": fmean(fmean(v) for v in matched.values()) if matched else None,
            "edits": edits, "checked": checked, "phases": dict(phases)}


def report(rows):
    groups, controls = defaultdict(list), defaultdict(list)
    unknown = 0
    for row in rows:
        data = _load(row["strategy_json"])
        if not data:
            unknown += 1
            continue
        per_run = defaultdict(list)
        for item in data["runs"]:
            key = (row["brain"] or "Unknown", item["role"], item["strength"], item["family"], item["level"])
            per_run[key].append(item)
        for key, items in per_run.items():
            # Worker presence depends on the parent's choices. Never use a
            # worker subset as a control for a whole-case intervention.
            group = None
            if data.get("match") and key[1] == "brain":
                group = (row["test_id"], data["match"], key[2], key[3])
                if data.get("requested") == key[-1] == "off":
                    controls[group].append(row["passed"])
            groups[key].append((row, group, items))
    return {"unknown": unknown, "rows": [_summary(k, groups[k], controls) for k in sorted(groups)]}
