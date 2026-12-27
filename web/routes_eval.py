"""Eval harness admin routes: CRUD for eval cases (custom layer), AI drafting
(local model only, same constraint as Studio drafts), background runs,
results/trends and the gated improvement-proposals inbox.

Same shape as web/routes_studio.py — the admin gate is the auth middleware in
web/server.py; no per-route decorator. Custom cases live in
$JAYNET_DATA/custom/evals, layered over the repo evals/ seeds (custom wins on id
clash; builtins are never written or deleted through here). All runtime.paths
lookups happen AT CALL TIME so tests can point the area at tmp dirs.

Nothing auto-applies: accepting a proposal is an explicit admin click. New
behavioral lessons append versioned per-brain snapshots; legacy global edits
and ready-to-paste issue files retain their original review trail.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import yaml
from fastapi import HTTPException, Request

from runtime import eval_privacy, eval_runner, gate_prompt, harness_experiments, paths
from runtime.eval_cases import get_case, load_cases, parse_case, validate_case_dict
from runtime.eval_store import EvalStore
from runtime.proc import spawn_background
from runtime.tool_base import ToolContext
from tools.chain.engine import _NAME_OK
from tools.llm.cloud_models import _call_via_litellm, valid_model_names
from web.models import (
    EvalBenchmarkRequest,
    EvalDraftRequest,
    EvalExperimentRequest,
    EvalPutRequest,
    EvalRunRequest,
    EvalScheduleRequest,
    EvalValidateRequest,
)
from web.routes_brain_overlays import _clean_fix_text
from web.routes_brain_overlays import register as register_brain_overlay_routes
from web.routes_studio import _strip_fence

# Drafts never leave the box: fixed LOCAL alias, never a request parameter.
_DRAFT_ALIAS = "local-orchestrator"

# One suite at a time (an asyncio.Lock, not threads — runs are in-process
# coroutines); the last summary stays in memory for the run-status poll.
# `cancelling` is the admin-cancel flag, polled between cases by the runner.
_RUN_LOCK = asyncio.Lock()
_SUITE_STATE: dict = {"running": False, "current": None, "last": None,
                      "cancelling": False}

_PRIV_CAP = 2000        # chars of private context handed to the test-drafter
_PROPOSALS_MARKER = gate_prompt.PROPOSALS_MARKER

# Delta mode (skip_stable): fraction of stable cases re-included as a random
# spot-check — a stable case that silently went bad must still surface.
_STABLE_SAMPLE_RATE = 0.1

# Compact schema spec for the drafting system prompts (kept in sync with
# runtime/eval_cases.py: validate_case_dict is the source of truth).
_CASE_SPEC = """\
An eval case is one YAML file:
  id: my-case                 # letters/digits/dash/underscore
  name: short human title
  tags: [web, freshness]      # bulk-run by tag
  driver: scripted            # scripted | adaptive (a driver model writes follow-ups)
  turns:
    - user: "first user message"
    - user: "follow-up question"
  expect:                     # deterministic checks, all optional
    must_use_tools: [web.search]          # every listed tool must be called
    must_use_any_tools: [code.run, code.execute]  # at least one of them
    must_not_use_tools: [llm.call]
    answer_contains_any: ["{year}"]  # {year}/{next_year} auto-substituted
    answer_exact_any: ["42"]  # normalized EXACT match of the final answer
    checker: |                # Python grading script run after the last turn,
      import sys; sys.exit(0) # cwd = case work dir, EVAL_ANSWER = final answer
    max_iterations: 10        # per harness turn
    ask_reply: "yes, proceed" # canned answer for ask.user cards
  container: {image: tag, workdir: /app}  # optional: run inside a podman container
  judge_rubric: |
    Pass if the answer is current and sources are cited.
Every case needs a name, at least one turn, and a judge_rubric (the judge
grades the transcript against it). `expect` keys beyond the ones listed are
rejected. Scenarios are non-private by construction: never reference real
user data."""


def _parse_brains(raw: str | None) -> list[str] | None:
    """Split & validate single or comma-separated brain labels."""
    if not raw:
        return None
    out: list[str] = []
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        if not _NAME_OK.match(s):
            raise HTTPException(status_code=400,
                                detail=f"invalid brain label '{s}'")
        if s not in out:
            out.append(s)
    return out or None


def _current_labels(config: dict) -> list[str]:
    """Normalized labels (dash/underscore-free, lowercase) that map to a
    CURRENT catalog preset (name, alias or served_id — results record
    served_ids). The benchmark UI shows these by default; old brains and
    harness variants (guards_off, …) hide behind 'show archived'."""
    out = set()
    for key, p in ((config.get("models") or {}).get("presets") or {}).items():
        for v in (key, p.get("alias"), p.get("served_id")):
            if v:
                norm = str(v).strip().replace("-", "").replace("_", "").lower()
                out.add(norm)
                out.add(norm + "public")
    return sorted(out)


def _benchmark_variant(v, runtime, labels: set, alias_cache: dict) -> dict:
    """Validate one benchmark variant spec → the dict run_suite consumes.
    `labels` is the route's seen-label set (duplicate check lives here);
    `alias_cache` makes alias resolution lazy — only paid when a variant
    actually pins a model. Every invalid field is a 400 HERE, at the API
    boundary: a typo'd ablation (guard, tool, prompt) would silently run
    with the full harness and fake the measurement."""
    label = (v.label or "").strip()
    # the compare endpoint transports labels comma-separated — the
    # case-id charset keeps every label selectable
    if not _NAME_OK.match(label):
        raise HTTPException(status_code=400,
                            detail=f"invalid variant label '{label}' "
                                   "(letters, digits, dash, underscore)")
    if label in labels:
        raise HTTPException(status_code=400,
                            detail=f"duplicate variant label '{label}'")
    if not 1 <= v.reps <= 10:
        raise HTTPException(status_code=400,
                            detail="reps must be 1-10")
    if v.sampling is not None and not isinstance(v.sampling, dict):
        raise HTTPException(status_code=400,
                            detail="sampling must be an object, e.g. "
                                   '{"temperature": 0, "seed": 42}')
    harness = (v.harness or "full").strip()
    if harness not in ("full", "brain"):
        raise HTTPException(status_code=400,
                            detail=f"invalid harness '{v.harness}' on "
                                   f"'{label}' — 'full' or 'brain'")
    model = (v.model or "").strip() or None
    if model is not None:
        # a typo'd alias would burn every rep and record nothing
        if "aliases" not in alias_cache:
            alias_cache["aliases"] = set(valid_model_names(runtime.config))
        if model not in alias_cache["aliases"]:
            raise HTTPException(
                status_code=400,
                detail=f"unknown model '{model}'. valid: "
                       f"{', '.join(sorted(alias_cache['aliases']))}")
    allowed = list(dict.fromkeys(
        str(name).strip() for name in (v.allowed_presets or [])
        if str(name).strip())) or None
    if allowed:
        from runtime.preset_store import preset_name_for_alias
        models = runtime.config.get("models") or {}
        presets = models.get("presets") or {}
        slotted = {name for name in (models.get("slots") or {}).values() if name}
        inactive = [name for name in allowed
                    if name not in presets
                    or (presets[name].get("archived") and name not in slotted)]
        if inactive:
            raise HTTPException(
                status_code=400,
                detail=f"unknown or inactive allowed_presets on '{label}': "
                       + ", ".join(inactive))
        if model and preset_name_for_alias(runtime.config, model) not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"model '{model}' is outside allowed_presets on '{label}'")
    labels.add(label)
    disabled_skills = [str(s).strip() for s in (v.disabled_skills or [])
                       if str(s).strip()]
    for sk in disabled_skills:
        if not _NAME_OK.match(sk):
            raise HTTPException(
                status_code=400,
                detail=f"invalid skill name '{sk}' on '{label}' "
                       "(letters, digits, dash, underscore)")
    # Guard ablation: a typo'd guard name would silently run the
    # ablation with all rails on — reject it up front (loud at case
    # load, never mid-run).
    guards_off = [str(g).strip() for g in (v.guards_off or [])
                  if str(g).strip()]
    bad_guards = eval_runner.check_guards_off(guards_off)
    if bad_guards:
        raise HTTPException(
            status_code=400,
            detail=f"unknown guard(s) on '{label}': "
                   f"{', '.join(bad_guards)} — known guards: "
                   + ", ".join(sorted(eval_runner.known_guard_names())))
    # Control arms (docs/harness-lessons.md #1): an empty list
    # means "no restriction" (None), never "zero tools". Unknown
    # tool names are rejected up front — same loud-at-load
    # contract as guards_off.
    tools_only = [str(t).strip() for t in (v.tools_only or [])
                  if str(t).strip()] or None
    if tools_only:
        bad_tools = eval_runner.check_tools_only(runtime, tools_only)
        if bad_tools:
            raise HTTPException(
                status_code=400,
                detail=f"unknown tool(s) on '{label}': "
                       f"{', '.join(bad_tools)}")
    base_system = (v.base_system or "").strip() or None
    if base_system is not None:
        if not _NAME_OK.match(base_system):
            raise HTTPException(
                status_code=400,
                detail=f"invalid base_system '{base_system}' on "
                       f"'{label}' (letters, digits, dash, underscore)")
        if not (paths.HOME / "prompts" / f"{base_system}.md").is_file():
            raise HTTPException(
                status_code=400,
                detail=f"unknown base_system '{base_system}' on "
                       f"'{label}' — prompts/{base_system}.md "
                       "not found")
    return {"label": label, "model": model, "allowed_presets": allowed,
            **({"strategy_level": v.strategy_level} if getattr(v, "strategy_level", None) else {}),
            "sampling": v.sampling, "reps": v.reps,
            "harness": harness,
            "disabled_skills": disabled_skills,
            "guards_off": guards_off,
            "tools_only": tools_only,
            "base_system": base_system}


def _register_tool_value_route(app, runtime) -> None:
    """Eval: the tool_value report as a button (playbook §6's
    telemetry). Reads the trace DB read-only, off the event loop."""

    @app.get("/api/admin/evals/tool-value")
    async def admin_eval_tool_value(min_calls: int = 25):
        from runtime import tool_value as tv
        db = str((runtime.config.get("trace") or {}).get("db_path") or "")

        def _run() -> dict:
            if not db or not Path(db).exists():
                return {"ok": False, "note": "no trace DB — run the agent first"}
            tools, runs = tv.collect(db)
            if not tools:
                return {"ok": False, "note": "no tool_result events yet"}
            return {"ok": True,
                    "text": tv.report(tools, runs, max(1, min_calls), False)}
        return await asyncio.to_thread(_run)


def _register_experiment_routes(app, runtime, users, store_factory, hooks) -> None:
    """Harness experiment API, split out to keep the main route registrar small."""

    async def _experiment_job(case, experiment_id: str) -> None:
        _SUITE_STATE.update(running=True, current=experiment_id, last=None)
        store = None
        try:
            store = store_factory()
            def progress(stage):
                _SUITE_STATE["current"] = f"{experiment_id}: {stage}"
            summary = await harness_experiments.run_experiment(
                runtime, case, store, experiment_id,
                disabled_tools=set(users.get_global_disabled_tools()),
                progress=progress,
                should_stop=lambda: bool(_SUITE_STATE["cancelling"]))
            _SUITE_STATE["last"] = {"harness_experiment": True, **summary}
        finally:
            if store is not None:
                store.close()
            hooks()[2]()

    @app.post("/api/admin/evals/experiments")
    async def eval_experiment_start(req: EvalExperimentRequest):
        if not 1 <= req.reps <= 3:
            raise HTTPException(status_code=400,
                                detail="reps must be between 1 and 3")
        if not 1 <= req.steps <= 2:
            raise HTTPException(status_code=400,
                                detail="steps must be between 1 and 2")
        resolve_cases, acquire_lock, release_lock = hooks()
        case = resolve_cases(req.id.strip(), "")[0]
        if case.driver != "scripted":
            raise HTTPException(
                status_code=400,
                detail="matched experiments currently require a scripted case")
        await acquire_lock()
        try:
            store = store_factory()
            try:
                exp = harness_experiments.create_experiment(
                    store, case, req.reps, req.steps)
            finally:
                store.close()
        except Exception:
            release_lock()
            raise
        try:
            spawn_background(_experiment_job(case, exp["id"]),
                             name=f"harness-experiment-{exp['id']}")
        except Exception:
            store = store_factory()
            try:
                exp["status"], exp["stage"] = "error", "failed"
                exp["error"] = "could not start background experiment"
                store.update_harness_experiment(exp)
            finally:
                store.close()
            release_lock()
            raise
        return {"started": True,
                "experiment": harness_experiments.list_row(exp)}

    @app.get("/api/admin/evals/experiments")
    async def eval_experiment_list(limit: int = 50):
        store = store_factory()
        try:
            rows = store.harness_experiments(limit)
        finally:
            store.close()
        return {"experiments": [harness_experiments.list_row(e) for e in rows]}

    @app.get("/api/admin/evals/experiments/{experiment_id}")
    async def eval_experiment_detail(experiment_id: str):
        store = store_factory()
        try:
            exp = store.get_harness_experiment(experiment_id)
        finally:
            store.close()
        if exp is None:
            raise HTTPException(status_code=404,
                                detail=f"no harness experiment '{experiment_id}'")
        return {"experiment": exp}

    @app.post("/api/admin/evals/experiments/{experiment_id}/proposals")
    async def eval_experiment_proposals(experiment_id: str):
        store = store_factory()
        try:
            try:
                proposals = harness_experiments.create_proposals(
                    store, experiment_id)
            except ValueError as e:
                raise HTTPException(status_code=409, detail=str(e)) from e
        finally:
            store.close()
        return {"proposals": proposals}


def register(app, s):
    runtime = s.runtime
    users = s.users
    flags = s.flags
    reports = s.reports
    # Agent-initiated eval.run (tools/eval/run.py) must honour the same
    # global disabled list as the admin route — tools/ can't import web/,
    # so the runner calls back through this hook (audit B5).
    eval_runner.set_disabled_hook(users.get_global_disabled_tools)
    _register_tool_value_route(app, runtime)

    def _store() -> EvalStore:
        return EvalStore(paths.EVAL_DB)

    def _builtin_file(case_id: str) -> Path:
        return paths.HOME / "evals" / f"{case_id}.yaml"

    def _custom_file(case_id: str) -> Path:
        return paths.CUSTOM_EVALS_DIR / f"{case_id}.yaml"

    def _check_id(case_id: str) -> None:
        if not _NAME_OK.match(case_id or ""):
            raise HTTPException(status_code=400,
                                detail=f"invalid case id '{case_id}' (letters, "
                                       f"digits, dash, underscore)")

    def _validate_yaml(fallback_id: str, text: str) -> list[str]:
        try:
            raw = yaml.safe_load(text)
        except yaml.YAMLError as e:
            return [f"not valid YAML: {e}"]
        return validate_case_dict(fallback_id, raw)

    # ---- list + read (fixed paths before /{case_id}) ----
    @app.get("/api/admin/evals")
    async def eval_list():
        store = _store()
        try:
            latest = store.latest_by_test()
            catalog = load_cases()
            disabled = store.disabled_cases({c.id for c in catalog if "opt-in" in c.tags})
        finally:
            store.close()
        out = []
        for c in catalog:
            row = {"id": c.id, "name": c.name, "tags": c.tags,
                   "driver": c.driver, "origin": c.origin,
                   "enabled": c.id not in disabled}
            last = latest.get(c.id)
            if last:
                row["last"] = {"passed": bool(last["passed"]),
                               "score": last["score"], "ts": last["ts"]}
            out.append(row)
        return {"cases": out}

    @app.get("/api/admin/evals/run-status")
    async def eval_run_status():
        return {"running": _SUITE_STATE["running"],
                "current": _SUITE_STATE["current"],
                "last": _SUITE_STATE["last"],
                "cancelling": _SUITE_STATE["cancelling"]}

    @app.post("/api/admin/evals/cancel")
    async def eval_cancel():
        """Stop the running suite/benchmark after the current case. The case
        in flight finishes (and is recorded); every later case is skipped."""
        if not _SUITE_STATE["running"]:
            raise HTTPException(status_code=409,
                                detail="no eval suite is running")
        _SUITE_STATE["cancelling"] = True
        return {"ok": True}

    @app.post("/api/admin/evals/judge-calibration")
    async def eval_judge_calibration():
        """QA-8: grade the frozen calibration pairs (evals/judge-calibration.json)
        with the CURRENT judge model and report agreement with the known-correct
        verdicts. The judge is the harness's ground truth — measure it before
        trusting its proposals, especially after switching judge models."""
        return await eval_runner.run_judge_calibration(
            runtime.config, eval_runner.config(runtime.config))

    @app.get("/api/admin/evals/results")
    async def eval_results(test_id: str | None = None, limit: int = 50,
                           brain: str | None = None, days: int | None = None,
                           live_only: bool = False, unlabelled: bool = False):
        brains = _parse_brains(brain)
        since = None
        if days is not None:
            if days < 0 or days > 3650:
                raise HTTPException(status_code=400,
                                    detail="days must be between 0 (all time) "
                                           "and 3650")
            since = None if days == 0 else time.time() - days * 86400
        store = _store()
        try:
            rows = store.results(test_id or None, limit, brain=brains,
                                 since_ts=since, live_only=live_only, unlabelled=unlabelled)
        finally:
            store.close()
        for r in rows:      # the transcript blob is for the detail view, not lists
            r.pop("transcript", None)
        return {"results": rows}

    @app.get("/api/admin/evals/trend/{case_id}")
    async def eval_trend(case_id: str, brain: str | None = None, days: int = 0):
        if not 0 <= days <= 3650:
            raise HTTPException(status_code=400, detail="days must be between 0 and 3650")
        _check_id(case_id)
        brains = _parse_brains(brain)
        store = _store()
        try:
            trend = store.trend(case_id, brain=brains,
                                since_ts=time.time() - days * 86400 if days else None)
        finally:
            store.close()
        return {"trend": trend}

    @app.get("/api/admin/evals/proposals")
    async def eval_proposals(status: str | None = None):
        store = _store()
        try:
            props = store.proposals(status or None)
        finally:
            store.close()
        return {"proposals": props}

    # ---- procedure miner: distill a procedure draft from pass/fail history.
    # Nothing auto-applies — the draft returns for review; saving it via the
    # Studio writes `draft: true`, invisible to the model until cleared.
    @app.post("/api/admin/evals/mine-procedure")
    async def eval_mine_procedure(request: Request):
        from runtime import procedure_miner
        body = await request.json()
        case_id = (body.get("id") or "").strip()
        _check_id(case_id)
        if get_case(case_id) is None:
            raise HTTPException(status_code=404,
                                detail=f"no eval case '{case_id}'")
        store = _store()
        try:
            out = await procedure_miner.mine_from_case(runtime.config, store,
                                                       case_id)
        finally:
            store.close()
        if out.get("status") != "ok":
            raise HTTPException(status_code=422,
                                detail=out.get("error") or "mining failed")
        return out

    # ---- statistics (literal paths stay above /{case_id}) ----
    @app.get("/api/admin/evals/strategies")
    def eval_strategies(days: int = 30, brain: str | None = None):
        if not 0 <= days <= 3650:
            raise HTTPException(status_code=400, detail="days must be between 0 and 3650")
        brains = _parse_brains(brain)
        store = _store()
        try:
            return store.strategy_report(time.time() - days * 86400 if days else None, brains)
        finally:
            store.close()

    @app.get("/api/admin/evals/delegations")
    def eval_delegations(days: int = 30, brain: str | None = None):
        if not 0 <= days <= 3650:
            raise HTTPException(status_code=400, detail="days must be between 0 and 3650")
        brains = _parse_brains(brain)
        store = _store()
        try:
            trace_db = getattr(getattr(runtime, "trace", None), "db_path", None)
            return store.delegation_report(
                time.time() - days * 86400 if days else None, brains,
                trace_db=trace_db)
        finally:
            store.close()

    @app.get("/api/admin/evals/stats")
    async def eval_stats(days: int = 30, brain: str | None = None):
        if days < 0 or days > 3650:
            raise HTTPException(status_code=400,
                                detail="days must be between 0 (all time) "
                                       "and 3650")
        brains = _parse_brains(brain)
        since = None if days == 0 else time.time() - days * 86400
        store = _store()
        try:
            out = {"days": days,
                   "brain": ",".join(brains) if brains else None,
                   "brains": brains or [],
                   "kpis": store.kpis(since, brain=brains),
                   "privacy": store.privacy_stats(since, brain=brains),
                   "overview": store.overview(since, brain=brains),
                   "per_case": store.per_case_stats(since, brain=brains),
                   "series": store.series(since, brain=brains),
                   "versions": store.versions()}
        finally:
            store.close()
        return out

    def _parse_ts(value: str, name: str, end_of_day: bool = False) -> float:
        """Epoch float or YYYY-MM-DD (local); dates given as a window END are
        inclusive of the whole day."""
        v = (value or "").strip()
        try:
            return float(v)
        except ValueError:
            pass
        try:
            ts = datetime.strptime(v, "%Y-%m-%d").timestamp()
        except ValueError:
            raise HTTPException(status_code=400,
                                detail=f"{name}: expected an epoch timestamp "
                                       f"or YYYY-MM-DD, got '{value}'")
        return ts + 86399.999 if end_of_day else ts

    @app.get("/api/admin/evals/compare")
    async def eval_compare(a_from: str, a_to: str, b_from: str, b_to: str,
                           brain: str | None = None, live_only: bool = False):
        af = _parse_ts(a_from, "a_from")
        at = _parse_ts(a_to, "a_to", end_of_day=True)
        bf = _parse_ts(b_from, "b_from")
        bt = _parse_ts(b_to, "b_to", end_of_day=True)
        store = _store()
        try:
            rows = store.compare(af, at, bf, bt, brain=_parse_brains(brain), live_only=live_only)
        finally:
            store.close()
        return {"a": {"from": af, "to": at}, "b": {"from": bf, "to": bt},
                "cases": rows}

    # ---- scheduled suite runs (literal paths stay above /{case_id}) ----
    _SCHED_MIN_S, _SCHED_MAX_S = 3600, 30 * 86400     # 1 h … 30 d

    def _resolve_selector(selector: str) -> list:
        """'case:<id>' → that one case; 'tag:<tag>' → every case carrying it.
        Anything else is a 400, an unresolvable one a 404 (via _resolve_cases)."""
        kind, _, value = (selector or "").partition(":")
        if kind == "case":
            return _resolve_cases(value.strip(), "")
        if kind == "tag":
            return _resolve_cases("", value.strip())
        raise HTTPException(status_code=400,
                            detail="selector must be 'case:<id>' or 'tag:<tag>'")

    @app.get("/api/admin/evals/schedules")
    async def eval_schedules_list():
        store = _store()
        try:
            return {"schedules": store.schedules()}
        finally:
            store.close()

    @app.post("/api/admin/evals/schedules")
    async def eval_schedules_add(req: EvalScheduleRequest):
        every_s = int(req.every_hours * 3600)
        if not _SCHED_MIN_S <= every_s <= _SCHED_MAX_S:
            raise HTTPException(status_code=400,
                                detail="every_hours must be 1-720")
        # refuse a selector that resolves to nothing (a typo would silently
        # never fire, or blow up unattended every interval)
        cases = _resolve_selector(req.selector)
        store = _store()
        try:
            row = store.add_schedule(selector=req.selector, every_s=every_s)
        finally:
            store.close()
        return {"schedule": row, "cases": len(cases)}

    @app.delete("/api/admin/evals/schedules/{sid}")
    async def eval_schedules_delete(sid: str):
        store = _store()
        try:
            if not store.delete_schedule(sid):
                raise HTTPException(status_code=404,
                                    detail=f"no eval schedule '{sid}'")
        finally:
            store.close()
        return {"ok": True}

    @app.put("/api/admin/evals/schedules/{sid}")
    async def eval_schedules_toggle(sid: str, request: Request):
        body = await request.json()
        if "enabled" not in body:
            raise HTTPException(status_code=400,
                                detail="body must carry an 'enabled' boolean")
        store = _store()
        try:
            row = store.set_schedule_enabled(sid, bool(body["enabled"]))
        finally:
            store.close()
        if row is None:
            raise HTTPException(status_code=404,
                                detail=f"no eval schedule '{sid}'")
        return {"schedule": row}

    @app.get("/api/admin/evals/strength-matrix")
    async def eval_strength_matrix(days: int = 0):
        """Measured-strength matrix: per (brain label × strength) pass rates.
        Cases count under every strength their tags exercise
        (runtime/eval_strengths); live runs and benchmark reps both feed it.
        Priors (tools/model/priors) seed cold-start; THIS is the measured
        truth routing will eventually consult."""
        if days < 0 or days > 3650:
            raise HTTPException(status_code=400,
                                detail="days must be between 0 (all time) "
                                       "and 3650")
        since = None if days == 0 else time.time() - days * 86400
        store = _store()
        try:
            from tools.model.catalog import strength_registry
            registry = strength_registry(runtime.config)
            rows = store.strength_matrix(since, registry=registry)
        finally:
            store.close()
        # registry travels with the cells: the UI renders every DEFINED
        # strength as a column (unmeasured ones stay empty) so the matrix
        # doubles as a coverage map, not just a result table.
        return {"cells": rows, "registry": sorted(registry)}

    @app.get("/api/admin/evals/guards")
    async def eval_guard_names():
        """The legal `guards_off` ablation names (three guard registries +
        named dispatch gates) — the benchmark variant form offers them as
        completion candidates. Registered BEFORE /{case_id}: literal routes
        must precede the parameterized one (FastAPI matches in order)."""
        return {"guards": sorted(eval_runner.known_guard_names())}

    # Literal experiment routes must precede /{case_id}. Hooks are lazy because
    # the shared case/lock helpers are defined further down this closure.
    _register_experiment_routes(
        app, runtime, users, _store,
        lambda: (_resolve_cases, _acquire_suite_lock, _release_suite_lock))

    @app.get("/api/admin/evals/{case_id}")
    async def eval_get(case_id: str):
        _check_id(case_id)
        custom = _custom_file(case_id)
        path = custom if custom.is_file() else _builtin_file(case_id)
        if not path.is_file():
            raise HTTPException(status_code=404, detail=f"no eval case '{case_id}'")
        case = get_case(case_id)
        body = case.to_dict() if case else {"id": case_id}
        body["yaml"] = path.read_text(encoding="utf-8", errors="replace")
        body["origin"] = "custom" if path == custom else "builtin"
        return body

    # ---- create / update (custom layer only) ----
    @app.put("/api/admin/evals/{case_id}")
    async def eval_put(case_id: str, req: EvalPutRequest):
        _check_id(case_id)
        errors = _validate_yaml(case_id, req.yaml)
        try:
            raw = yaml.safe_load(req.yaml)
        except yaml.YAMLError:
            raw = None
        if isinstance(raw, dict) and raw.get("id") and str(raw["id"]) != case_id:
            errors.append(f"body id '{raw['id']}' does not match the path id "
                          f"'{case_id}'")
        if errors:
            raise HTTPException(status_code=400, detail={"errors": errors})
        d = paths.CUSTOM_EVALS_DIR
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{case_id}.yaml").write_text(req.yaml, encoding="utf-8")
        return {"ok": True}

    @app.delete("/api/admin/evals/{case_id}")
    async def eval_delete(case_id: str):
        _check_id(case_id)
        custom = _custom_file(case_id)
        if not custom.is_file():
            if _builtin_file(case_id).is_file():
                raise HTTPException(status_code=403,
                                    detail=f"eval case '{case_id}' is builtin — "
                                           f"only custom cases can be deleted "
                                           f"(duplicate it first)")
            raise HTTPException(status_code=404,
                                detail=f"no eval case '{case_id}'")
        custom.unlink()
        return {"ok": True}

    @app.put("/api/admin/evals/{case_id}/enabled")
    async def eval_set_enabled(case_id: str, request: Request):
        """Deactivate/reactivate a case. Disabled cases drop out of bulk
        selectors (run-all, tag, scheduled runs) but keep their results
        history and can still be run explicitly — for cases a weaker brain
        can't pass yet. Works for builtin and custom cases alike (the state
        lives in eval.db, not the YAML)."""
        _check_id(case_id)
        body = await request.json()
        if "enabled" not in body:
            raise HTTPException(status_code=400,
                                detail="body must carry an 'enabled' boolean")
        if get_case(case_id) is None:
            raise HTTPException(status_code=404,
                                detail=f"no eval case '{case_id}'")
        store = _store()
        try:
            store.set_case_enabled(case_id, bool(body["enabled"]))
        finally:
            store.close()
        return {"ok": True, "enabled": bool(body["enabled"])}

    # ---- validate without writing ----
    @app.post("/api/admin/evals/validate")
    async def eval_validate(req: EvalValidateRequest):
        try:
            raw = yaml.safe_load(req.yaml)
        except yaml.YAMLError:
            raw = None
        fallback = str(raw.get("id")) if isinstance(raw, dict) and raw.get("id") \
            else "case"
        errors = _validate_yaml(fallback, req.yaml)
        return {"ok": not errors, "errors": errors}

    # ---- draft with AI (LOCAL model only) ----
    @app.post("/api/admin/evals/draft")
    async def eval_draft(req: EvalDraftRequest):
        if not (req.prompt or "").strip():
            raise HTTPException(status_code=400,
                                detail="prompt may not be empty")
        system = ("You are drafting a new behavioural eval case for the JayNet "
                  "orchestrator. Output ONLY the case's YAML — no prose, no "
                  "explanation, no markdown code fences.\n\n"
                  "## Target format\n" + _CASE_SPEC)
        ctx = ToolContext(request_id="eval-draft", config=runtime.config,
                          budget=None, is_admin=True)
        res = await _call_via_litellm(_DRAFT_ALIAS, req.prompt, None,
                                      system, False, None, ctx)
        if res.status != "ok":
            raise HTTPException(status_code=502,
                                detail=f"draft via {_DRAFT_ALIAS} failed: "
                                       f"{res.error or 'unknown error'}")
        text = _strip_fence(str(res.result or ""))
        # An invalid draft is not an error — the admin fixes it in the editor.
        errors = _validate_yaml("case", text)
        return {"yaml": text, "ok": not errors, "errors": errors}

    # ---- run cases in the background ----
    def _delta_pick(cases: list, stable: set[str]) -> list:
        """Delta mode: drop stable cases (passed their last 3 runs) but keep a
        random ~10% spot-check sample of them (at least 1) — a stable case
        that silently went bad must still have a chance to surface."""
        import random
        keep = [c for c in cases if c.id not in stable]
        dropped = [c for c in cases if c.id in stable]
        if dropped:
            k = max(1, round(len(dropped) * _STABLE_SAMPLE_RATE))
            keep.extend(random.sample(dropped, min(k, len(dropped))))
        return keep

    def _resolve_cases(case_id: str, tag: str, all_: bool = False,
                       ids: list[str] | None = None) -> list:
        """Bulk selectors skip disabled cases. Explicit selections always run."""
        ids = [i.strip() for i in (ids or []) if i and i.strip()]
        if sum([bool(case_id), bool(tag), bool(all_), bool(ids)]) != 1:
            raise HTTPException(status_code=400,
                                detail="pass exactly one of id (one case), "
                                       "ids (multi-selection), tag (bulk) "
                                       "or all (whole library)")
        if case_id:
            case = get_case(case_id)
            if case is None:
                raise HTTPException(status_code=404,
                                    detail=f"no eval case '{case_id}'")
            return [case]
        if ids:
            cases, missing = [], []
            for cid in dict.fromkeys(ids):      # dedup, keep order
                c = get_case(cid)
                (cases if c is not None else missing).append(c if c is not None else cid)
            if missing:
                raise HTTPException(status_code=404,
                                    detail="no eval case(s): "
                                           + ", ".join(missing))
            return cases
        store = _store()
        try:
            catalog = load_cases()
            disabled = store.disabled_cases({c.id for c in catalog if "opt-in" in c.tags})
        finally:
            store.close()
        if all_:
            cases = [c for c in catalog if c.id not in disabled]
            if not cases:
                raise HTTPException(status_code=404,
                                    detail="no enabled eval cases to run")
            return cases
        cases = [c for c in catalog
                 if tag in c.tags and c.id not in disabled]
        if not cases:
            raise HTTPException(status_code=404,
                                detail=f"no enabled eval cases tagged '{tag}'")
        return cases

    async def _acquire_suite_lock():
        """409 when busy, else hold the lock BEFORE returning — checking
        locked() and letting the background task acquire it races (two
        back-to-back POSTs both pass). Also arms a fresh cancel flag."""
        if _RUN_LOCK.locked():
            raise HTTPException(status_code=409,
                                detail="an eval suite is already running")
        await _RUN_LOCK.acquire()
        _SUITE_STATE["cancelling"] = False

    def _release_suite_lock():
        _SUITE_STATE.update(running=False, current=None, cancelling=False)
        _RUN_LOCK.release()

    async def _suite_job(cases: list) -> None:
        """Suite job body shared by the admin Run button and scheduled fires.
        The CALLER holds the run lock (released here either way)."""
        _SUITE_STATE.update(running=True, current=cases[0].id, last=None)
        try:
            store = _store()
            try:
                def progress(cid, row):
                    _SUITE_STATE["current"] = cid
                summary = await eval_runner.run_suite(
                    runtime, cases, store,
                    disabled_tools=set(users.get_global_disabled_tools()),
                    progress=progress,
                    should_stop=lambda: bool(_SUITE_STATE["cancelling"]))
                # run-status is polled every few seconds — keep the
                # payload at aggregate size, transcripts stay in eval.db
                summary.pop("results", None)
                _SUITE_STATE["last"] = summary
            finally:
                store.close()
        finally:
            _release_suite_lock()

    async def _prepare_cases(cases, variants, mode=None, delta=False):
        try:
            selected = await asyncio.to_thread(eval_privacy.select_cases, cases, runtime, variants, mode)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Could not verify the public BrowseComp dataset") from exc
        if not delta:
            return selected
        labels = {c.id: eval_runner.result_label(runtime, c, None) for c in selected}
        store = _store()
        try:
            stable = {label: store.stable_passes(brain=label) for label in set(labels.values())}
        finally:
            store.close()
        return _delta_pick(selected, {cid for cid, label in labels.items() if cid in stable[label]})

    def _research_counts(cases):
        total = sum("browsecomp" in c.tags for c in cases)
        return ({"browsecomp": total, "public_cases": sum(bool(c.public_digest) for c in cases)}
                if total else {})

    @app.post("/api/admin/evals/run")
    async def eval_run(req: EvalRunRequest):
        cases = _resolve_cases((req.id or "").strip(), (req.tag or "").strip(),
                               bool(req.all), ids=req.ids)
        await _acquire_suite_lock()
        try:
            cases = await _prepare_cases(cases, [None], req.public_research,
                                         req.skip_stable and (req.all or bool((req.tag or "").strip())))
            spawn_background(_suite_job(cases), name="eval-suite")
        except BaseException:
            _release_suite_lock()
            raise
        return {"started": True, "cases": len(cases), **_research_counts(cases)}

    # ---- scheduled-suite ticker (the endpoints live above /{case_id}) ----
    async def _eval_sched_tick() -> None:
        """Fire due scheduled suites. Skips while any suite runs (admin Run,
        benchmark, or an earlier fire) — the entry stays due and retries next
        tick. Marked fired BEFORE the run: a crash is at-most-once, never a
        double suite."""
        store = _store()
        try:
            due = store.due_schedules()
        finally:
            store.close()
        for entry in due[:2]:
            if _RUN_LOCK.locked():
                continue
            try:
                cases = _resolve_selector(entry["selector"])
            except HTTPException:
                # selector went stale (case deleted/renamed) — disable the
                # schedule instead of erroring every tick
                store = _store()
                try:
                    store.set_schedule_enabled(entry["id"], False)
                finally:
                    store.close()
                continue
            await _RUN_LOCK.acquire()     # uncontested: completes inline
            try:
                _SUITE_STATE["cancelling"] = False
                cases = await _prepare_cases(cases, [None])
                store = _store()
                try:
                    store.mark_schedule_fired(entry["id"])
                finally:
                    store.close()
                spawn_background(_suite_job(cases), name="eval-suite")
            except BaseException:
                _release_suite_lock()
                raise

    s.eval_sched_tick = _eval_sched_tick   # tests drive the tick directly
    app.state.eval_sched_tick = _eval_sched_tick

    async def _start_eval_scheduler() -> None:
        async def loop() -> None:
            while True:
                await asyncio.sleep(60)
                try:
                    await _eval_sched_tick()
                except Exception as e:
                    print(f"[eval-scheduler] tick failed: {e}")
        app.state.eval_sched_task = spawn_background(loop(), name="eval-scheduler")
        print("[eval-scheduler] enabled (tick 60s)")

    s.startup_hooks.append(_start_eval_scheduler)

    # ---- benchmark: the same suite under N variants (model × sampling) ----
    _BM_MAX_VARIANTS = 8
    _BM_MAX_TOTAL_RUNS = 150

    @app.get("/api/admin/evals/benchmark/brains")
    async def eval_benchmark_brains():
        store = _store()
        try:
            return {"brains": store.brains(),
                    "current_labels": _current_labels(runtime.config)}
        finally:
            store.close()

    @app.get("/api/admin/evals/benchmark/compare")
    async def eval_benchmark_compare(brains: str, days: int = 0):
        labels = [b.strip() for b in (brains or "").split(",") if b.strip()]
        if not labels or len(labels) > _BM_MAX_VARIANTS:
            raise HTTPException(status_code=400,
                                detail=f"pass 1-{_BM_MAX_VARIANTS} comma-"
                                       "separated brain labels")
        if days < 0 or days > 3650:
            raise HTTPException(status_code=400,
                                detail="days must be between 0 (all time) "
                                       "and 3650")
        since = None if days == 0 else time.time() - days * 86400
        store = _store()
        try:
            rows = store.compare_brains(labels, since)
        finally:
            store.close()
        return {"brains": labels, "cases": rows}

    @app.post("/api/admin/evals/benchmark/run")
    async def eval_benchmark_run(req: EvalBenchmarkRequest):
        cases = _resolve_cases((req.id or "").strip(), (req.tag or "").strip(),
                               ids=req.ids)
        variants = []
        labels: set = set()
        alias_cache: dict = {}
        for v in req.variants:
            variants.append(_benchmark_variant(v, runtime, labels,
                                               alias_cache))
        if not variants or len(variants) > _BM_MAX_VARIANTS:
            raise HTTPException(status_code=400,
                                detail=f"pass 1-{_BM_MAX_VARIANTS} variants")
        total = len(cases) * sum(v.reps for v in req.variants)
        if total > _BM_MAX_TOTAL_RUNS:
            raise HTTPException(status_code=400,
                                detail=f"{total} runs requested — cap is "
                                       f"{_BM_MAX_TOTAL_RUNS}; trim cases, "
                                       "variants or reps")
        await _acquire_suite_lock()
        try:
            cases = await _prepare_cases(cases, variants, req.public_research)
        except BaseException:
            _release_suite_lock()
            raise

        async def _job():
            _SUITE_STATE.update(running=True, current=cases[0].id, last=None)
            try:
                store = _store()
                try:
                    # one ceiling across ALL suites of the benchmark — each
                    # suite has its own cap, but 80 cloud suites would still
                    # be real money without a benchmark-level stop
                    cap = float(eval_runner.config(runtime.config)
                                ["benchmark_max_cost_usd"])
                    spent = 0.0
                    stopped_early = False
                    cancelled = False
                    suites = []
                    benchmark_id = uuid.uuid4().hex
                    for v in variants:
                        for rep in range(v["reps"]):
                            if _SUITE_STATE["cancelling"]:
                                cancelled = True
                                break
                            if spent >= cap:
                                stopped_early = True
                                break
                            tag_progress = (
                                f"{v['label']} rep {rep + 1}")

                            def progress(cid, row, t=tag_progress):
                                _SUITE_STATE["current"] = f"{t}: {cid}"
                            summary = await eval_runner.run_suite(
                                runtime, cases, store,
                                disabled_tools=set(
                                    users.get_global_disabled_tools()),
                                variant={**v, "_benchmark_id": benchmark_id}, progress=progress,
                                should_stop=lambda: bool(
                                    _SUITE_STATE["cancelling"]))
                            summary.pop("results", None)
                            spent += float(summary.get("cost_usd") or 0)
                            suites.append({"label": v["label"],
                                           "rep": rep + 1, **summary})
                        if stopped_early or cancelled:
                            break
                    _SUITE_STATE["last"] = {
                        "benchmark": True, "cases": len(cases),
                        "suites": len(suites),
                        "passed": sum(s["passed"] for s in suites),
                        "failed": sum(s["failed"] for s in suites),
                        "invalid": sum(s.get("invalid", 0) for s in suites),
                        "stopped_early": stopped_early,
                        "cancelled": cancelled,
                        "cost_usd": round(sum(s["cost_usd"]
                                              for s in suites), 6)}
                finally:
                    store.close()
            finally:
                _release_suite_lock()

        try:
            spawn_background(_job(), name="eval-benchmark")
        except Exception:
            _RUN_LOCK.release()
            raise
        return {"started": True, "cases": len(cases),
                "variants": len(variants), "runs": total, **_research_counts(cases)}

    # ---- proposals inbox (gated improvement loop) ----
    _TWEAK_CAP = 5            # accepted tweak bullets per artifact, then consolidate

    def _count_bullets(text: str) -> int:
        return gate_prompt.count_tweak_bullets(text)

    def _apply_prompt_tweak(prop: dict) -> str:
        from runtime import gate_prompt
        # Accepted tweaks extend the live overlay, never the git-managed
        # shipped prompt (deploys stay conflict-free).
        overlay = gate_prompt.overlay_path(runtime.config)
        if overlay.is_file():
            text = overlay.read_text(encoding="utf-8", errors="replace")
        else:
            text = gate_prompt.shipped_path(runtime.config,
                                            runtime.config_path) \
                .read_text(encoding="utf-8", errors="replace")
        if _count_bullets(text) >= _TWEAK_CAP:
            raise ValueError(
                f"prompt already carries {_TWEAK_CAP} accepted tweaks — "
                "consolidate them into the prose first")
        if _PROPOSALS_MARKER not in text:
            text = text.rstrip() + "\n\n" + _PROPOSALS_MARKER + "\n"
        date = datetime.now(UTC).strftime("%Y-%m-%d")
        text = (text.rstrip() + f"\n- {date} [{prop['test_id']}] "
                f"{_clean_fix_text(prop['fix'])}\n")
        gate_prompt.save_overlay(runtime.config, text)
        # Take effect immediately: the runtime caches the prompt at boot
        # (audit B3) — mirror the admin Harness → Prompts subtab's apply path.
        runtime.system_prompt = text
        return str(overlay)

    def _apply_skill_tweak(prop: dict) -> str:
        """Append the tweak to the skill's custom-layer copy (copying the
        builtin skill down first if untouched) — same overlay philosophy as
        the gate prompt. Takes effect on the next skill.load."""
        name = (prop.get("target") or "").strip()
        if not _NAME_OK.match(name):
            raise ValueError(f"skill-tweak needs a valid skill name as target "
                             f"(got '{name or '—'}')")
        import shutil
        builtin = paths.SKILLS_DIR / name
        custom = paths.CUSTOM_SKILLS_DIR / name
        if not custom.is_dir():
            if not builtin.is_dir():
                raise ValueError(f"no skill '{name}' to tweak")
            custom.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(builtin, custom)
        md = custom / "SKILL.md"
        if not md.is_file():
            # A manually-broken skill dir (no SKILL.md) — a discoverable
            # skill always has one (audit A2).
            raise ValueError(f"skill '{name}' has no SKILL.md to tweak")
        text = md.read_text(encoding="utf-8", errors="replace")
        if _count_bullets(text) >= _TWEAK_CAP:
            raise ValueError(
                f"skill '{name}' already carries {_TWEAK_CAP} accepted "
                "tweaks — consolidate them into the instructions first")
        if _PROPOSALS_MARKER not in text:
            text = text.rstrip() + "\n\n" + _PROPOSALS_MARKER + "\n"
        date = datetime.now(UTC).strftime("%Y-%m-%d")
        text = (text.rstrip() + f"\n- {date} [{prop['test_id']}] "
                f"{_clean_fix_text(prop['fix'])}\n")
        md.write_text(text, encoding="utf-8")
        # skill.load reads through the layered discovery cache — drop it so
        # the tweak is live on the NEXT load, not just after a restart
        # (same as the Studio skill-write path).
        from runtime.skills import skills_cache_clear
        skills_cache_clear()
        return str(md)

    def _apply_tool_description(prop: dict) -> str:
        """Replace a tool's description via the custom-layer overrides file
        (builtin tool code stays pristine); applies live immediately."""
        from runtime import tool_overrides
        name = (prop.get("target") or "").strip()
        known = {t.name for t in runtime.registry.all()}
        if name not in known:
            raise ValueError(f"tool-description needs a known tool as target "
                             f"(got '{name or '—'}')")
        content = (prop.get("proposed_content") or "").strip()
        if not content:
            raise ValueError("tool-description proposal has no "
                             "proposed_content (the replacement description)")
        ov = tool_overrides.load()
        ov[name] = content
        path = tool_overrides.save(ov)
        tool_overrides.apply(runtime.registry, ov)
        return str(path)

    # Config proposals apply through the admin override path — but only
    # behavioural knobs, never paths/secrets/tool maps.
    _CONFIG_WHITELIST = harness_experiments.CONFIG_WHITELIST

    def _apply_config(prop: dict) -> str:
        import yaml as _yaml
        key = (prop.get("target") or "").strip()
        if key not in _CONFIG_WHITELIST:
            raise ValueError(
                f"config target '{key or '—'}' is not whitelisted "
                f"(one of {', '.join(sorted(_CONFIG_WHITELIST))})")
        raw = (prop.get("proposed_content") or "").strip()
        if not raw:
            raise ValueError("config proposal has no proposed_content value")
        try:
            value = _yaml.safe_load(raw)
        except _yaml.YAMLError as e:
            raise ValueError(f"proposed value is not a valid scalar: {e}")
        if isinstance(value, (dict, list)):
            raise ValueError("config proposals accept scalar values only")
        cur = users.get_config_overrides()
        cur[key] = value
        users.set_config_overrides(cur)
        parts = key.split(".")
        d = runtime.config
        for p in parts[:-1]:
            d = d.setdefault(p, {})
        d[parts[-1]] = value
        return f"override {key} = {value!r}"

    def _write_issue(prop: dict) -> str:
        d = paths.DATA / "eval-issues"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{prop['id']}-{prop['test_id']}.md"
        date = datetime.now(UTC).strftime("%Y-%m-%d")
        f.write_text(
            f"# {prop['what']}\n\n"
            f"Eval case `{prop['test_id']}` · result "
            f"#{prop.get('result_id') or '?'} · {date}\n\n"
            f"## What\n{prop['what']}\n\n"
            f"## Likely cause\n{prop['cause']}\n\n"
            f"## Suggested fix\n{prop['fix']}\n\n"
            f"---\nJudge notes: eval.db results row "
            f"#{prop.get('result_id') or '?'} (admin Eval → Proposals / eval.report).\n",
            encoding="utf-8")
        return str(f)

    def _accept_legacy(prop: dict) -> dict:
        store = _store()
        try:
            accepted = store.set_proposal_status(prop["id"], "accepted")
        finally:
            store.close()
        assert accepted is not None
        prop = accepted
        applied, path = "none", None
        cls = prop["classification"]
        try:
            if cls == "prompt-tweak":
                applied, path = "prompt", _apply_prompt_tweak(prop)
            elif cls == "skill-tweak":
                applied, path = "skill", _apply_skill_tweak(prop)
            elif cls == "tool-description":
                applied, path = "tool", _apply_tool_description(prop)
            elif cls == "config":
                applied, path = "config", _apply_config(prop)
            elif cls == "bug-for-dev":
                applied, path = "issue", _write_issue(prop)
        except ValueError as e:
            # Legacy global proposals retain their original status semantics.
            return {"proposal": prop, "applied": "none", "path": None,
                    "note": str(e)}
        return {"proposal": prop, "applied": applied, "path": path}

    register_brain_overlay_routes(app, runtime, _store, _accept_legacy)

    @app.post("/api/admin/evals/proposals/{pid}/reject")
    async def eval_proposal_reject(pid: int):
        store = _store()
        try:
            prop = store.set_proposal_status(pid, "rejected")
        finally:
            store.close()
        if prop is None:
            raise HTTPException(status_code=404, detail=f"no proposal #{pid}")
        return {"proposal": prop, "applied": "none", "path": None}

    # ---- turn a user flag into a draft eval case ----
    @app.post("/api/admin/flags/{flag_id}/make-test")
    async def eval_make_test(flag_id: str):
        flag = flags.get(flag_id)
        if not flag:
            raise HTTPException(status_code=404, detail="no such flag")
        lines = [f"A user flagged a chat session as broken. "
                 f"Their comment: {flag['comment'] or '(none)'}"]
        for rep in reports.for_runs(flag["run_ids"]):
            lines.append(f"\n## Coroner report ({rep['trigger']}, "
                         f"run ended {rep['status']})\n{rep['report']}")
        # Private context ONLY on the user's explicit opt-in — and even then
        # just the message/final answer, capped.
        if flag.get("include_private") and flag["run_ids"]:
            db = runtime.config["trace"]["db_path"]
            if Path(db).exists():
                conn = sqlite3.connect(db, timeout=10)
                try:
                    q = ",".join("?" * len(flag["run_ids"]))
                    for r in conn.execute(
                            f"SELECT user_message, final_answer FROM runs "
                            f"WHERE id IN ({q})", flag["run_ids"]):
                        lines.append(f"\n## User message (private, opt-in)\n"
                                     f"{(r[0] or '')[:_PRIV_CAP]}")
                        lines.append(f"## Final answer\n{(r[1] or '')[:_PRIV_CAP]}")
                finally:
                    conn.close()
        lines.append("\nTurn this failure into a regression eval case that "
                     "would have caught it. Output ONLY the case YAML.")
        system = ("You are writing a behavioural eval case for the JayNet "
                  "orchestrator from a post-mortem. Output ONLY the case's "
                  "YAML — no prose, no explanation, no markdown code fences.\n\n"
                  "## Target format\n" + _CASE_SPEC)
        # Local-only, same posture as eval_draft (audit S1): the payload can
        # carry coroner reports and — on explicit opt-in — private chat
        # content; none of it may leave the box.
        ctx = ToolContext(request_id="eval-make-test", config=runtime.config,
                          budget=None, is_admin=True)
        res = await _call_via_litellm(_DRAFT_ALIAS, "\n".join(lines), None,
                                      system, False, None, ctx)
        if res.status != "ok":
            raise HTTPException(status_code=502,
                                detail=f"draft via {_DRAFT_ALIAS} failed: "
                                       f"{res.error or 'unknown error'}")
        text = _strip_fence(str(res.result or ""))
        errors = _validate_yaml("case", text)
        suggested = f"flag-{flag_id[:8]}"
        try:
            case = parse_case(suggested, text, "custom")
            suggested = case.id
        except ValueError:
            pass
        return {"yaml": text, "suggested_id": suggested,
                "ok": not errors, "errors": errors}
