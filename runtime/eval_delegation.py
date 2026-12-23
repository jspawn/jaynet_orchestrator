"""Compact evidence for direct eval delegations and matched brain-only controls."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from statistics import fmean

from runtime import paths

log = logging.getLogger(__name__)
TOOLS = ("specialist.delegate", "code.delegate")


def _timings(items, fields):
    """Only retain structured attempt metadata, never error bodies."""
    if not isinstance(items, list):
        return []
    clean = []
    for item in items:
        if not isinstance(item, dict):
            continue
        row = {}
        for key in fields:
            value = item.get(key)
            if key.endswith("_s"):
                if type(value) in (int, float) and 0 <= value < math.inf:
                    row[key] = value
            elif key == "preset" and isinstance(value, str):
                row[key] = value[:200]
            elif key == "outcome" and value in ("ready", "load_failed", "probe_failed"):
                row[key] = value
            elif key in ("ok", "restore_failed") and isinstance(value, bool):
                row[key] = value
        clean.append(row)
    return clean


def _route(raw):
    if isinstance(raw, str) and raw.startswith("{"):
        try:
            route = json.loads(raw)
            if not isinstance(route, dict):
                return {}
            keys = ("requested_strength", "trigger", "depth", "model", "selected_preset")
            result = {key: route[key] for key in keys
                      if key in route and isinstance(route[key], (str, int, type(None)))}
            if "swaps" in route or "children" in route:
                result["swaps"] = _timings(route.get("swaps"), (
                    "preset", "load_s", "outcome", "restore_s", "restore_failed"))
                result["children"] = _timings(route.get("children"), ("preset", "elapsed_s", "ok"))
            return result
        except ValueError:
            pass
    return {}


def _events(db, ids):
    """Read only routing metadata. Never retain prompts, arguments or answers."""
    result = defaultdict(list)
    ids = list(set(ids))
    for start in range(0, len(ids), 400):
        batch = ids[start:start + 400]
        marks = ",".join("?" for _ in batch)
        rows = db.execute(f"""
            SELECT run_id, kind, iteration,
                json_extract(payload_json, '$.served_model'),
                json_extract(payload_json, '$.tool'),
                json_extract(payload_json, '$.status'),
                coalesce(json_extract(payload_json, '$.routing.resolved_strength'),
                         json_extract(payload_json, '$.args.strength')),
                json_extract(payload_json, '$.sub_run_id'),
                json_extract(payload_json, '$.name'), json_extract(payload_json, '$.routing')
            FROM events WHERE run_id IN ({marks}) AND json_valid(payload_json)
              AND kind IN ('run_finish','model_turn','subagent_finish','tool_result')
        """, batch)
        for rid, kind, iteration, served, tool, status, strength, child, name, routing in rows:
            if kind == "tool_result" and tool not in TOOLS:
                result[rid].append(("parent_tool", None, None, None, None, None, {}, iteration))
                continue
            result[rid].append((kind, served, status, strength, child, name, _route(routing), iteration))
    return result


def _model(events):
    models = {served for kind, served, *_ in events if kind == "model_turn"}
    return next(iter(models)) if len(models) == 1 else None


def _parent(events):
    calls = [e for e in events if e[0] == "tool_result"]
    last_tool = max((e[7] or 0 for e in events if e[0] == "parent_tool"), default=-1)
    children = [e for e in events if e[0] == "subagent_finish"]
    # Older tool events have no child ID. Only infer an unambiguous single
    # delegation bearing the specialist tool's "preset [reason]" child label.
    legacy = None
    if len(calls) == len(children) == 1 and " [" in str(children[0][5]):
        legacy = children[0][4]
    return {"complete": any(e[0] == "run_finish" for e in events),
            "model": _model(events),
            "calls": [{"child": child or legacy,
                       "strength": str(strength or "Unspecified")[:100],
                       **route, "ok": status == "ok",
                       "followup": status != "ok" and last_tool > (turn or 0)}
                      for _, _, status, strength, child, _, route, turn in calls]}


def read_traces(ids, path):
    if not ids:
        return {}
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)) as db:
            parents = {rid: _parent(events) for rid, events in _events(db, ids).items()}
            calls = [c for p in parents.values() for c in p["calls"]]
            children = _events(db, [c["child"] for c in calls if c["child"]])
            for call in calls:
                call["specialist"] = _model(children.get(call["child"], []))
            return parents
    except sqlite3.Error:
        return {}


def _evidence(ids, traces):
    if not ids or any(not traces.get(rid, {}).get("complete") for rid in ids):
        return None
    models = {traces[rid]["model"] for rid in ids}
    return {"model": next(iter(models)) if len(models) == 1 else None,
            "calls": [c for rid in ids for c in traces[rid]["calls"]]}


def _served_matches(served: str, target: str) -> bool:
    return bool(served and target) and (served == target or served.endswith("/" + target))


def _preset_for_served(config: dict | None, served: str | None, alias: str | None) -> str:
    from runtime.preset_store import preset_name_for_alias
    cfg = config or {}
    if served:
        direct = preset_name_for_alias(cfg, served)
        if direct:
            return direct
    presets = ((cfg.get("models") or {}).get("presets") or {})
    if alias:
        from_alias = preset_name_for_alias(cfg, alias)
        if from_alias:
            preset = presets.get(from_alias)
            sid = str(preset.get("served_id") or "") if isinstance(preset, dict) else ""
            if not served or (sid and _served_matches(served, sid)):
                return from_alias
    if served:
        matches = [
            name for name, preset in presets.items()
            if isinstance(preset, dict) and not preset.get("archived")
            and _served_matches(served, str(preset.get("served_id") or ""))
        ]
        if len(matches) == 1:
            return matches[0]
    return ""


def snapshot(ctx, provenance, judge):
    """Persist routing before trace retention. Only match within one benchmark."""
    try:
        from runtime.eval_runner import _BRAIN_VARIANT_EXCLUDED
        path = getattr(getattr(ctx.runtime, "trace", None), "db_path", paths.TRACE_DB)
        data = _evidence(ctx.run_ids, read_traces(ctx.run_ids, path))
        if data is None:
            return None
        variant = ctx.variant or {}
        alias = variant.get("model") or getattr(ctx.runtime, "model", None)
        data["brain"] = _preset_for_served(ctx.runtime.config, data["model"], alias)
        presets = ((ctx.runtime.config.get("models") or {}).get("presets") or {})
        for call in data["calls"]:
            served = call.get("specialist")
            if served:
                matches = [name for name, preset in presets.items()
                           if isinstance(preset, dict) and _served_matches(served, preset.get("served_id"))]
                if len(matches) == 1:
                    call["served_preset"] = matches[0]
        data["harness"] = variant.get("harness", "full")
        if variant.get("_benchmark_id") and data["model"]:
            options = {k: v for k, v in variant.items() if k not in ("label", "reps", "harness")}
            # The brain harness itself removes these tools, including via
            # disabled_tools in auto-selection mode. Match all other tools.
            tools = set(ctx.disabled_tools or ctx.tools or []) - _BRAIN_VARIANT_EXCLUDED
            key = [options, data["model"], data["brain"], judge, provenance, sorted(tools)]
            data["match"] = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
        return json.dumps(data)
    except Exception:
        log.warning("Eval delegation evidence unavailable", exc_info=True)
        return None


def substitutions(raw: str | None) -> list[tuple[str, str]]:
    """Confirmed per-call replacements, independent of the proxy fallback log.

    A preset allowlist alone says nothing about the requested worker. Require
    evidence of a different worker in this same delegation, never across calls.
    """
    if not raw:
        return []
    pairs: dict[tuple[str, str], None] = {}
    for call in json.loads(raw)["calls"]:
        selected = call.get("selected_preset")
        served = call.get("served_preset")
        alias = (call.get("specialist") or "").split("/")[-1]
        if alias.startswith("local-preset-"):
            served = alias.removeprefix("local-preset-")
        actual = served or selected or call.get("specialist")
        if not actual or not (call.get("specialist") or call.get("children")):
            continue
        requested = [s.get("preset") for s in call.get("swaps", [])
                     if s.get("outcome") in ("load_failed", "probe_failed")]
        requested.extend(c.get("preset") for c in call.get("children", [])
                         if c.get("ok") is False)
        for name in [*requested, selected]:
            if name and name != actual:
                pairs[name, actual] = None
    return list(pairs)


def _observations(rows, trace_db=None):
    from runtime.eval_store import _parse_run_ids
    ids = {r["id"]: _parse_run_ids(r["run_ids"]) for r in rows if not r["delegation_json"]}
    traces = read_traces([rid for group in ids.values() for rid in group], trace_db or paths.TRACE_DB)
    for row in rows:
        if row["delegation_json"]:
            try:
                data = json.loads(row["delegation_json"])
            except ValueError:
                data = None
            yield row, data if isinstance(data, dict) and isinstance(data.get("calls"), list) else None
        else:
            yield row, _evidence(ids[row["id"]], traces)


def _delta(samples, controls):
    # Pair within a benchmark first, then give each distinct case one vote.
    by_case = defaultdict(list)
    for key, runs in samples.items():
        if not key[1] or not controls.get(key):
            continue
        base = controls[key]
        timed = [[r["elapsed_s"] for r in group if r["passed"] and (r["elapsed_s"] or 0) > 0]
                 for group in (runs, base)]
        gain = fmean(r["passed"] for r in runs) - fmean(r["passed"] for r in base)
        by_case[key[0]].append((gain, *(map(fmean, timed) if all(timed) else (None, None))))
    gains, times = {}, []
    for case_id, pairs in by_case.items():
        gains[case_id] = fmean(p[0] for p in pairs)
        measured = [p for p in pairs if p[1] is not None]
        if measured:
            times.append((fmean(p[1] for p in measured), fmean(p[2] for p in measured)))
    return gains, {"matched": len(gains), "gain": fmean(gains.values()) if gains else None,
            "timed": len(times), "time_change": (
                fmean(t[0] for t in times) / fmean(t[1] for t in times) - 1 if times else None)}


def _diagnostics(calls):
    swaps = defaultdict(list)
    children = defaultdict(list)
    for call in calls:
        for swap in call.get("swaps", []):
            swaps[swap.get("preset") or "Unknown"].append(swap)
        for child in call.get("children", []):
            children[child.get("preset") or call.get("specialist") or "Unknown"].append(child)

    def mean(rows, key):
        values = [r[key] for r in rows if key in r]
        return fmean(values) if values else None

    failures = [c for c in calls if not c["ok"] and "followup" in c]
    return {
        "failures": len(failures),
        "followups": sum(c["followup"] for c in failures),
        "swaps": [{"preset": name, "attempts": len(rows),
                   "load_failed": sum(r.get("outcome") == "load_failed" for r in rows),
                   "probe_failed": sum(r.get("outcome") == "probe_failed" for r in rows),
                   "restore_failed": sum(bool(r.get("restore_failed")) for r in rows),
                   "load_s": mean(rows, "load_s"), "restore_s": mean(rows, "restore_s")}
                  for name, rows in swaps.items()],
        "children": [{"preset": name, "runs": len(rows), "ok": sum(bool(r.get("ok")) for r in rows),
                      "elapsed_s": mean(rows, "elapsed_s")} for name, rows in children.items()],
    }


def _summary(route, entries, controls):
    brain, label, specialist, strength, trigger = route
    cases, samples = defaultdict(list), defaultdict(list)
    calls = []
    for row, data in entries:
        cases[row["test_id"]].append(row["passed"])
        samples[row["test_id"], data.get("match")].append(row)
        calls.extend(data["calls"])
    gains, deltas = _delta(samples, controls)
    details = [{"id": k, "passes": sum(v), "runs": len(v), "gain": gains.get(k)}
               for k, v in sorted(cases.items())]
    attempts = defaultdict(list)
    for c in calls:
        attempts[c["specialist"] or "Unknown", c["strength"]].append(c["ok"])
    breakdown = [{"model": m, "strength": s, "completed": sum(v), "calls": len(v)}
                 for (m, s), v in sorted(attempts.items())]
    return {"brain": brain, "trigger": trigger, "label": label, "specialist": specialist, "strength": strength,
            "calls": len(calls), "completed": sum(c["ok"] for c in calls),
            "cases": details, "runs": len(entries), "breakdown": breakdown,
            "pass_rate": fmean(fmean(v) for v in cases.values()),
            "diagnostics": _diagnostics(calls), **deltas}


def report(rows, trace_db=None):
    groups, controls = defaultdict(list), defaultdict(list)
    unknown = delegated = baseline = 0
    for row, data in _observations(rows, trace_db=trace_db):
        if not data:
            unknown += 1
            continue
        calls = data["calls"]
        if not calls:
            if data.get("harness") == "brain" and data.get("match"):
                controls[row["test_id"], data["match"]].append(row)
                baseline += 1
            continue
        delegated += 1
        routes = {(c["specialist"], c["strength"]) for c in calls}
        specialist, strength = next(iter(routes)) if len(routes) == 1 else ("Multiple routes", "Mixed")
        brain = data.get("brain") or data.get("model") or "Unknown"
        triggers = {c.get("trigger") for c in calls}
        trigger = next(iter(triggers)) if len(triggers) == 1 else "mixed"
        groups[brain, row["brain"] or None, specialist or "Unknown", strength, trigger].append((row, data))
    summaries = [_summary(route, entries, controls) for route, entries in groups.items()]
    return {"runs": len(rows), "unknown": unknown, "delegated": delegated, "controls": baseline,
            "routes": sorted(summaries, key=lambda r: r["pass_rate"])}
