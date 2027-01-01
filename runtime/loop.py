"""Agent reasoning loop.

A bounded Level-1 agent: model proposes tool calls, runtime executes them,
results fed back, repeats until the model produces a final answer or any
budget ceiling is hit.

Key responsibilities:
- Translate between OpenAI tool-call format and our ToolResult envelope
- Enforce privacy: block private tool results from being passed to remote LLMs
- Detect repeat tool calls (same name+args 3× with no intervening write) → loop guard
  (and after loop_guard.max_rejections refusals, a tools-off wrap-up turn forces the answer)
- Escalate crash-retry loops: N consecutive same-signature execution failures
  (loop_guard.failure_nudge_after) append a strategy-change hint to the tool
  result — execution tools report failures in their payload, invisible to the
  duplicate-call guards
- Update budget on every model turn and tool call
- Log every step to the trace DB

Model-call plumbing lives in runtime/model_client.py (ModelClientMixin) and the
verifier gate in runtime/verify.py (VerifyMixin) — both are composed into
AgentRuntime below; the private names they own are re-exported here so existing
imports (tests, scripts) keep working.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
import tempfile
import time
import uuid
from datetime import UTC
from pathlib import Path

import yaml

from runtime.env import env

from . import brain_overlays, cloud_gate, eval_integrity, eval_privacy, protocol
from .budget import BudgetExceeded
from .context_compaction import compact_messages as _compact_messages_detailed
from .dispatch_guards import (  # noqa: F401  (re-exports for tests/scripts)
    _DEFAULT_STRENGTH_KEYWORDS,
    DISPATCH_GATES,
    DelegateRepeat,
    DispatchGateContext,
    ResearchRecoveryGate,
    _code_file_target,
    _jspace_ledger_target,
    _strength_kw_hit,
    _traj_arg_hint,
    _traj_entry,
)
from .final_guards import (
    FINAL_ANSWER_GUARDS,
    GuardContext,
    _enforce_verifier_veto,
    _mark_empty_cap_unverified,
    _mark_verifier_giveup,
    _needs_verification,
    _reset_answer_guards,
    apply_final_guards,
)
from .model_client import (  # noqa: F401  (re-exported)
    _NULL_ASYNC_CTX,
    ContextWindowExceeded,
    ModelClientMixin,
    ModelTurnStalled,
    _is_local_model,
    _sampler_body,
    _strip_think,
    _turn_body,
    think_family_for,
)
from .registry import ToolRegistry
from .run_setup import (
    _DEFAULT_STATE_FILE_INSTRUCTIONS as _DEFAULT_STATE_FILE_INSTRUCTIONS,  # noqa: F401  (re-exported for tests)
)
from .run_setup import format_output_spec_requirement, parse_run_settings
from .run_state import RunState
from .selector import ToolSelector
from .skills import discover_skills_layered, render_catalog
from .spawn_service import (  # noqa: F401  (re-exported for tests/slash path)
    SpawnService,
    _child_budget,
    _child_progress_fwd,
    _NestedAsk,
    _NestedConfirm,
)
from .stub_tool import RecordingStubTool
from .task_state import OutputSpec, required_bounds
from .tool_base import PARTIAL_SYNTHESIS_MARKER, ToolContext, ToolResult
from .trace import Trace
from .turn_guards import (  # noqa: F401  (_exec_failure re-exported for tests)
    _DELEGATE_TOOLS,
    _POST_TOOL_HINT_SLOTS,
    POST_TOOL_GUARDS,
    PRE_TURN_GUARDS,
    ToolCallView,
    TurnGuardContext,
    _exec_failure,
    _gate_write_like,
)
from .verify import VerifyMixin, _verify_sig

log = logging.getLogger(__name__)


def _empty_expansion_error(namespaces: list[str], requested: set[str],
                           want: set[str], allowed: list[str],
                           tool_ceiling: list[str] | None) -> str:
    have = sorted(want & set(allowed))
    if have:
        return "nothing new to load — already available: " + ", ".join(have)
    if requested and tool_ceiling is not None:
        return "requested tools are not permitted in this run"
    return f"unknown tool or category: {', '.join(namespaces)}"


# Overthinking signal (arXiv 2606.00206): hesitation/branch markers in the
# brain's own assistant turns — the model reaching an answer then talking
# itself out of it. Counted per run, surfaced to the watchdog coroner.
_OVERTHINK_RE = re.compile(r"\b(?:wait|but|alternatively|hmm)\b", re.IGNORECASE)

# Deliverable check: absolute file paths (with extension) named in text.
# Lookbehind excludes URLs (http://...) and path fragments glued to a word;
# the char class excludes templates like incident_<IP>_<timestamp>.txt.
# The lookahead tolerates a trailing sentence period ("...write /app/out.txt.")
_DELIVERABLE_RE = re.compile(
    r"(?<![\w:/.-])/(?:[\w.-]+/)*[\w.-]+\.\w{1,10}(?![\w/-])")

# _strength_kw_hit and _DEFAULT_STRENGTH_KEYWORDS moved to
# runtime/dispatch_guards.py with the dispatch gates (audit #1) — imported
# above and re-exported for existing users.

# Chat-template tool-call markup detection for the final-answer markup
# guard moved to runtime/final_guards.py (audit P2 step 2).

# Tools whose success means a file was created/edited — surfaced as files_changed.
_MUTATOR_TOOLS = {"fs.write", "fs.edit", "code.patch"}

# Default procedure-shape keywords (agent.procedure_selector.shapes overrides).
# A shape tag in a skill's frontmatter marks it as a PROCEDURE — a distilled
# step-by-step for a task shape; a confident keyword match auto-loads it at
# run start. Deliberately narrow: a false positive injects a multi-thousand
# token body for the whole run.
_DEFAULT_PROCEDURE_SHAPES = {
    "implement-from-spec": ["implement the", "research paper",
                            "from the paper", "from scratch",
                            "passes the test", "write /app", "create /app",
                            "convert the"],
    "debug-and-fix": ["failing test", "tests fail", "test fails",
                      "fix the bug", "debug the", "broken build",
                      "fix the failing", "bug in the"],
    "research-and-verify": ["find the official", "official codebase",
                            "official repo", "official implementation",
                            "look up the", "find the source"],
    "coupled-systems": ["cross-cutting refactor", "schema migration",
                        "migration across", "shared state",
                        "keep in sync", "coupled system"],
}

# The stall ladder rung texts moved to runtime/turn_guards.py with the
# stall guard (audit P2 step 3).

# Tools that never produce a work product on their own: bookkeeping (todo
# list, pins, badges) and verify-only exec (code.check — no writes by
# contract). A turn of ONLY these does not reset the stall ladder — D001.
# Legit verify loops interleave fs.edit/fs.write, which DO reset — only
# product-free streaks escalate.
_NO_PRODUCT_TOOLS = frozenset({"todos", "context.pin", "run.badge",
                               "code.check"})


def _tc_function(tc) -> dict:
    """Best-effort access to a tool call's `function` payload. Models sometimes
    emit malformed tool-call entries (missing keys, non-dict values); treat
    anything unexpected as empty so the loop degrades to an error tool-result
    fed back to the model instead of dying as an internal error."""
    if isinstance(tc, dict) and isinstance(tc.get("function"), dict):
        return tc["function"]
    return {}


def _sanitize_assistant_msg(msg: dict) -> dict:
    """Ensure every stored tool_call's `function.arguments` is valid JSON object text.

    A tool call truncated mid-JSON at `max_tokens` (e.g. a huge `fs.write` cut
    off inside its string value) leaves invalid JSON in `arguments`. Replaying
    that raw string on the next turn causes LiteLLM / Jinja templates
    (`tool_call.arguments|items`) to fail with HTTP 400. Sanitizing only the
    copy appended to `rs.messages` keeps Turn-1 dispatch error reporting intact
    while guaranteeing Turn 2 stays valid JSON.
    """
    tcs = msg.get("tool_calls")
    if not isinstance(tcs, list) or not tcs:
        return msg
    changed = False
    clean_tcs = []
    for tc in tcs:
        if not isinstance(tc, dict) or not isinstance(tc.get("function"), dict):
            clean_tcs.append(tc)
            continue
        fn = tc["function"]
        raw = fn.get("arguments")
        valid_obj = False
        if isinstance(raw, str) and raw.strip():
            try:
                valid_obj = isinstance(json.loads(raw), dict)
            except (ValueError, TypeError):
                valid_obj = False
        if valid_obj:
            clean_tcs.append(tc)
            continue
        changed = True
        clean_tcs.append({**tc, "function": {**fn, "arguments": "{}"}})
    return {**msg, "tool_calls": clean_tcs} if changed else msg


def _format_trajectory(entries: list[str]) -> str:
    """Assemble a budget-friendly summary of the run's tool calls (most recent
    kept), folded into the saved answer so a follow-up turn knows what was tried."""
    if not entries:
        return ""
    s = "; ".join(entries[-14:])
    return s[:800] + ("…" if len(s) > 800 else "")




def _deep_merge_dict(base: dict, patch: dict) -> dict:
    import copy
    out = copy.deepcopy(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dict(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _patch_tools_config(config: dict, patch: dict | None) -> dict:
    """Per-run overrides for the `tools:` config section (run_overrides
    "tools_patch": {<namespace>: {<key>: <value>}}). Copies the tools section
    shallowly and only patched namespaces deeply — the shared runtime config is
    never mutated. Used by the eval harness to redirect persistent stores."""
    if not patch:
        return config
    cfg = dict(config)
    tools = dict(config.get("tools") or {})
    for ns, kv in patch.items():
        if isinstance(kv, dict):
            tools[ns] = _deep_merge_dict(tools.get(ns) or {}, kv)
    cfg["tools"] = tools
    return cfg


def _patch_run_config(config: dict, tools_patch: dict | None,
                      section_patch: dict | None) -> dict:
    """tools_patch plus per-run overrides for OTHER top-level sections
    (run_overrides "config_patch": {<section>: {<key>: <value>}}). Internal
    seam — the web layer never copies user input into run_overrides, so only
    server-side callers (the eval harness redirecting web.projects_dir at its
    sandbox) can set it. The shared runtime config is never mutated."""
    cfg = _patch_tools_config(config, tools_patch)
    if not section_patch:
        return cfg
    import copy
    cfg = dict(cfg)
    for section, kv in section_patch.items():
        if section == "tools" or not isinstance(kv, dict):
            continue                     # tools: goes through tools_patch
        merged = copy.deepcopy(config.get(section) or {})
        merged.update(kv)
        cfg[section] = merged
    return cfg


_ACTIVE_JOB_STATES = frozenset({"running", "pending", "queued", "starting"})


def _terminal_job_poll(name: str, result) -> bool:
    """A successful job poll with no active work left to wait for."""
    if not name.startswith("job.") or result.status != "ok" \
            or not isinstance(result.result, dict):
        return False
    payload = result.result
    if name == "job.list":
        jobs = [j for j in (payload.get("jobs") or []) if isinstance(j, dict)]
        return all(str(j.get("state") or "").lower() not in _ACTIVE_JOB_STATES
                   for j in jobs)
    state = str(payload.get("state") or "").lower()
    return bool(state and state not in _ACTIVE_JOB_STATES)


def _compact_messages(messages: list[dict], cfg: dict, pinned: set | None = None) -> int:
    """Compatibility wrapper returning only the compacted-message count."""
    return _compact_messages_detailed(messages, cfg, pinned)["compacted"]


def slash_spawn(runtime, *, run_id=None, owner=None, work_root=None, parent_ctx=None,
                is_admin=False, disabled_tools=None,
                confirm_provider=None, ask_provider=None, emit=None):
    """Build a ctx.spawn for contexts WITHOUT a parent agent run (slash commands).

    A slashed `/<tool>` executes in a bare ToolContext, so spawn-dependent tools
    (specialist.delegate, agent.spawn, architect, …) died with "sub-agents are not
    available". The returned callable runs the child as a depth-1 agent via
    runtime.run: config `agent.default_budget` caps it (the call's `budget` arg
    wins per dimension), confirmations/asks route to the caller's providers
    against its run_id, and child steps forward as progress lines. There is no
    parent budget to reconcile into — the config ceilings are the only clamp.
    is_admin carries the caller's role so a non-admin's spawned child keeps the
    admin-only tool boundary; it fails closed (default False) and every caller
    must pass the role explicitly. disabled_tools carries the caller's tool
    policy (global disable list + per-user gates) into the child run.
    """
    private = bool(getattr(parent_ctx, "private_taint", False))

    async def spawn(task: str, *, tools: list[str] | None = None,
                    model: str | None = None, name: str | None = None,
                    budget: dict | None = None,
                    share_private: bool | None = None, verify=None,
                    todos_sync: bool = False,
                    work_root_path: str | None = None,
                    base_system: str | None = None,
                    sampling: dict | None = None, vision: bool | None = None,
                    tool_expansion: bool = False, tool_ceiling: list[str] | None = None,
                    resume_id: str | None = None, strategy_strength: str | None = None) -> dict:
        nonlocal private
        if resume_id:
            return {"status": "error", "answer": "", "error": "no session to resume in slash mode"}
        if parent_ctx is not None:
            share_private = bool(parent_ctx.share_private and share_private is not False)
        # todos_sync is accepted for signature parity with the loop's spawn;
        # the slash path has no parent list, so child todos events simply
        # forward to the stream (no state to sync). base_system likewise:
        # parity so a slashed specialist.delegate can run worker mode.
        a_cfg = runtime.config.get("agent", {}) or {}
        overrides = dict(a_cfg.get("default_budget") or {})
        overrides.setdefault("max_iterations",
                             int(a_cfg.get("default_sub_iterations", 16)))
        overrides.update(budget or {})

        async def _emit(t, d):
            if emit is not None:
                await emit(t, d)

        async def _nested_emit(t, _i, d):       # _NestedConfirm/Ask emit (t, i, d)
            await _emit(t, d)

        child_confirm = (_NestedConfirm(confirm_provider, _nested_emit, run_id)
                         if confirm_provider is not None else None)
        child_ask = (_NestedAsk(ask_provider, _nested_emit, run_id)
                     if ask_provider is not None else None)
        invocation_id = uuid.uuid4().hex[:12]
        await _emit("subagent_start", {"name": name or "sub-agent", "depth": 1,
                                       "model": model or runtime.model,
                                       "tools": tools, "task": task[:500],
                                       "invocation_id": invocation_id})
        # Same confinement rule as the loop's spawn: a per-child workspace
        # override must stay inside the caller's roots.
        child_wr = work_root
        if work_root_path:
            cand = Path(work_root_path).resolve()
            roots = [Path(r).resolve() for r in ([work_root] if work_root else [])]
            if not any(cand == r or r in cand.parents for r in roots):
                return {"status": "error", "answer": "",
                        "error": f"work_root_path {cand} is outside the "
                                 "caller's roots — refused"}
            child_wr = str(cand)
        # Block disallowed / local-only cloud models BEFORE prompting for approval.
        from runtime.preset_store import alias_allowed
        if refusal := cloud_gate.local_only_refusal(model, runtime.config):
            return {"status": "error", "answer": "", "error": refusal}
        if model and not alias_allowed(runtime.config, model):
            return {"status": "error", "answer": "",
                    "error": f"model alias '{model}' is not allowed for this run"}
        # Cloud gate: a slashed spawn on a cloud alias sends the child's
        # whole conversation off-box, so spawn_gate/confirm_cloud_calls
        # applies here too — D002.
        gate = cloud_gate.spawn_gate(model, runtime.config,
                                     private_taint=private,
                                     share_private=bool(share_private))
        if gate:
            gate_args = {"task": task[:500], "model": model,
                         "name": name or "sub-agent"}
            ok = (confirm_provider is not None and
                  await confirm_provider.confirm(run_id, "agent.spawn",
                                                 gate_args, _nested_emit))
            if not ok:
                return {"status": "error", "answer": "",
                        "error": f"declined: spawning a sub-agent on cloud model "
                                 f"'{model}' was not approved"}
        sampling = dict(sampling or {})
        router_controls = {k: sampling.pop(k) for k in
                           ("fallbacks", "disable_fallbacks") if k in sampling}
        child = await runtime.run(
            task,
            share_private=bool(share_private),
            initial_private_taint=private,
            tools=tools, vision=vision, tool_expansion=tool_expansion,
            tool_ceiling=tool_ceiling,
            model=model,
            depth=1,
            _run_tree=getattr(parent_ctx, "run_tree", None),
            budget_overrides=overrides,
            owner=owner,
            is_admin=is_admin,
            disabled_tools=disabled_tools,
            work_root=child_wr,
            confirm_provider=child_confirm,
            ask_provider=child_ask,
            on_event=_child_progress_fwd(_emit) if emit is not None else None,
            # Streamed so the stall watchdog covers the child's model turns —
            # same reasoning as the loop's own spawn.
            stream=True,
            verify=verify,
            base_system=base_system,
            run_overrides=({**({"sampling": sampling, "sampling_force": True}
                               if sampling or router_controls else {}),
                            **({"_strategy_strength": strategy_strength} if strategy_strength else {}),
                            **({"router_controls": router_controls}
                               if router_controls else {})} or None),
        )
        if child.get("private_tainted"):
            private = True
            if parent_ctx is not None:
                parent_ctx.private_taint = True
        await _emit("subagent_finish", {"name": name or "sub-agent", "depth": 1,
                                        "status": child.get("status"),
                                        "sub_run_id": child.get("run_id"),
                                        "budget": child.get("budget", {}),
                                        "invocation_id": invocation_id})
        return child

    return spawn


# Brain-only coding-tool gate (tools.code.brain_mode: verify). When a coding
# specialist is present, the brain loses the write/run coding tools and gets
# code.check instead, so implementation MUST route through specialist.delegate
# — prompt tripwires were ignorable, a missing tool is not — D003.
_BRAIN_GATED_CODE_TOOLS = frozenset({"code.run", "code.execute", "code.patch"})

# _DELEGATE_TOOLS / _CHECK_TOOLS live in runtime/turn_guards.py with the
# post-tool guards (audit P2 step 3); _DELEGATE_TOOLS is imported above
# (the inline pre-exec gates still use it).

# Compute/fresh-data markers in the user message arm the just-reply bounce
# (agent.just_reply_check): a final answer delivered with ZERO tool calls in
# the whole run bounces once. The trigger fires ONLY on tool-less runs, so
# keyword overreach costs at most one clarifying turn on knowledge questions
# ("how many legs has a dog" → "no tool applies" clears it) — D004.
def _coding_specialist_present(config: dict) -> bool:
    """A specialist slot whose preset carries the 'coding' strength tag."""
    models = config.get("models") or {}
    presets = models.get("presets") or {}
    slots = models.get("slots") or {}
    for slot in ("specialist", "specialist2", "specialist3"):
        p = presets.get(slots.get(slot) or "") or {}
        if "coding" in (p.get("strengths") or []):
            return True
    return False


def _brain_gate_active(config: dict, depth: int, *, chat_mode: bool = False) -> bool:
    if depth != 0 or chat_mode:
        return False
    code_cfg = (config.get("tools") or {}).get("code") or {}
    return (str(code_cfg.get("brain_mode") or "full") in ("verify", "dispatch")
            and _coding_specialist_present(config))


def _history_hint(config: dict, history: list | None) -> str:
    """Bounded text blob of the chat's last few turns for keyword selection:
    keeps a loaded namespace sticky across follow-ups that carry no keyword
    themselves ("now their email" after "query the ERP" — live 2026-10-14,
    the follow-up re-selected from scratch and the brain hallucinated the
    connector tool as shell code for 24 turns). tool_selection.history_turns:
    0 disables."""
    turns = int((config.get("tool_selection") or {}).get("history_turns", 3) or 0)
    if not turns or not history:
        return ""
    bits = [str(t.get("content", ""))[:400]
            for t in history[-turns:] if isinstance(t, dict)]
    return " ".join(bits)[:2000]


def _tool_policy_match(name: str, patterns) -> bool:
    """Match a tool name against role-policy entries (security.admin_only_tools):
    exact, or a trailing-* prefix (`job.*` matches job.start, job.status, …)."""
    for p in patterns:
        p = str(p).strip()
        if not p:
            continue
        if p.endswith("*"):
            if name.startswith(p[:-1]):
                return True
        elif name == p:
            return True
    return False


# Code-side floor for the role policy: a missing or misspelled `security`
# key must never silently turn admin_only_tools off — the shipped config may
# EXTEND this set, never shrink it — D005. These are the tools that reach
# the host as the service user or reconfigure the box. Keep in sync with
# config/runtime.yaml's security section. (schedule.add was once here; it is
# now a normal tool gated per user by the web layer — schedules_allowed flag
# or admin — see web/routes_run.py.)
DEFAULT_ADMIN_ONLY_TOOLS: tuple[str, ...] = (
    "ops.run", "job.*", "serve.*", "model.use", "model.measure", "git.push",
    "mcp.call", "test.run", "code.deps",
)


def _admin_only_patterns(config: dict) -> list[str]:
    """security.admin_only_tools merged over the code-side floor."""
    patterns = list(DEFAULT_ADMIN_ONLY_TOOLS)
    for p in ((config.get("security") or {}).get("admin_only_tools") or []):
        if p not in patterns:
            patterns.append(p)
    return patterns


def _brain_dispatch_active(config: dict, depth: int, *, chat_mode: bool = False) -> bool:
    """dispatch mode = verify PLUS the hard dispatcher profile: the brain's
    own fs.write/fs.edit calls into source files are rejected pre-exec (no
    threshold) — it plans, delegates and verifies, it never authors code.
    The field's consensus fix for 'orchestrator does the work itself'
    (hermes kanban-orchestrator, icdev dispatcher mode): don't persuade,
    remove the capability."""
    if depth != 0 or chat_mode:
        return False
    code_cfg = (config.get("tools") or {}).get("code") or {}
    return (str(code_cfg.get("brain_mode") or "full") == "dispatch"
            and _coding_specialist_present(config))


def _badge_skill_name(config: dict, skill_name) -> str | None:
    """The loaded skill's name when it carries `requires_badge: true` in
    frontmatter (j-space is the shipped one) — the j-space badge gate's
    ARMING signal. Written by the loop's own post-call path (audit #28 C2)
    so ablating the badge-watch NUDGE can't silently disarm the gate.
    Cheap and non-fatal: a discovery error means no watch."""
    try:
        from runtime import paths as _paths
        from runtime.skills import discover_skills_layered_cached
        _skdir = (config.get("skills") or {}).get("dir", str(_paths.SKILLS_DIR))
        _sk = discover_skills_layered_cached(
            _skdir, _paths.CUSTOM_SKILLS_DIR).get(str(skill_name or ""))
        if _sk and _sk.get("requires_badge"):
            return str(_sk["name"])
    except Exception:
        pass
    return None


# Gate-aware descriptions (brain_mode: verify/dispatch): the routing rule is
# appended to the description the gated brain reads at the DECISION point —
# a standing prompt bullet is 30k tokens behind it by then — D006.
# Dispatch wording states the hard rejection, not advice.
_BRAIN_GATE_DESC = {
    "fs.write": " Config, notes, prose and data files only — never author "
                "code inline: implementations go to specialist.delegate, you "
                "verify their result with code.check.",
    "fs.edit": " Prose/config edits only, never inline code — "
               "implementations go to specialist.delegate.",
    "code.check": " Run checks only (tests, linters, builds, small "
                  "computations) — never write or install files through its "
                  "command.",
}
_BRAIN_DISPATCH_DESC = {
    "fs.write": " Deliverables, notes, configs and data files (txt, md, "
                "json, yaml, csv, log, ...) are ALWAYS writable — write them "
                "freely. Only SOURCE-CODE files (py, js, ts, rs, go, sh, "
                "Dockerfile, ...) are REJECTED by the harness: code "
                "implementations go to specialist.delegate, you verify their "
                "result with code.check.",
    "fs.edit": " Prose, config and data-file edits are always fine. Only "
               "SOURCE-CODE edits are REJECTED by the harness — "
               "implementations go to specialist.delegate.",
    "code.check": " Run checks only (tests, linters, builds, small "
                  "computations) — never write or install files through its "
                  "command.",
}


def _brain_gate_schema_notes(tools_schema: list[dict],
                             dispatch: bool = False) -> list[dict]:
    """Append gate wording to the matching tool schemas (copies only —
    the registry's canonical descriptions stay untouched)."""
    notes = _BRAIN_DISPATCH_DESC if dispatch else _BRAIN_GATE_DESC
    out = []
    for s in tools_schema:
        fn = dict(s.get("function") or {})
        note = notes.get(fn.get("name"))
        if note:
            fn["description"] = (fn.get("description") or "") + note
            s = {**s, "function": fn}
        out.append(s)
    return out


def _stub_only_toolset(registry, allowed: list[str] | None) -> bool:
    """True when the run's allowed set is non-empty and EVERY entry resolves
    to a RecordingStubTool — a BFCL-style eval case ('these functions,
    nothing else'). Re-adding code.check there would open a real shell lane
    the case forbids (live: real shell executed during stub cases and fed
    stall-stops). Detection goes by the stub class, not a name prefix."""
    if not allowed:
        return False
    by_name = {t.name: t for t in registry.all()}
    return all(isinstance(by_name.get(n), RecordingStubTool) for n in allowed)


def _subcall_grant_provider(runtime, rs, **options):
    from runtime.subcall import SubcallServer

    lock = asyncio.Lock()

    async def grant(_limits: dict) -> dict:
        async with lock:
            if rs.subcall_server is None:
                server = SubcallServer(runtime, **options)
                try:
                    await server.start()
                except BaseException:
                    await server.close()
                    raise
                rs.subcall_server = server
            return rs.subcall_server.mint_grant()

    return grant


async def _revoke_subcall_grant(rs, grant) -> None:
    if rs.subcall_server is not None:
        rs.subcall_server.revoke_grant(grant)


def _flush_deferred_messages(rs) -> None:
    """Append dispatch-gate notes after the current turn's tool messages."""
    if rs.deferred_messages:
        rs.messages.extend(rs.deferred_messages)
        rs.deferred_messages.clear()


def _maybe_brain_gate_schema_notes(tools_schema: list[dict], active: bool,
                                   dispatch: bool) -> list[dict]:
    """Apply gate wording at initial selection and every later schema rebuild."""
    return (_brain_gate_schema_notes(tools_schema, dispatch=dispatch)
            if active else tools_schema)


def _reachable_tools(allowed: list[str] | None, *,
                     explicit_tools: bool,
                     tool_expansion: bool,
                     tool_ceiling: list[str] | None,
                     disabled: set[str] | None) -> set[str] | None:
    """Finite set of tools reachable in this run, or None when unrestricted.

    Returns None when the full toolset is reachable (`allowed is None`, or
    `tools.load` can expand without a caller ceiling), preserving byte-identical
    system prefixes across normal turns and prewarm. When the toolset is fixed
    or bounded by `tool_ceiling`, returns the finite reachable set so prompt
    blocks do not advertise unavailable tools.
    """
    if allowed is None:
        return None
    can_expand = ("tools.load" in allowed) and (not explicit_tools or tool_expansion)
    if not can_expand:
        return set(allowed)
    if tool_ceiling is not None:
        return set(allowed) | (set(tool_ceiling) - set(disabled or ()))
    return None


def _tool_reachable(reachable: set[str] | None, name: str,
                    disabled: set[str] | None = None) -> bool:
    if disabled and name in disabled:
        return False
    return reachable is None or name in reachable


def _workspace_tools_reachable(reachable: set[str] | None) -> bool:
    return reachable is None or any(
        n.startswith(("fs.", "code.")) for n in reachable)


def _brain_code_gate(config: dict, registry, allowed: list[str] | None,
                     depth: int, disabled: set[str] | None,
                     *, chat_mode: bool = False) -> list[str] | None:
    """Swap the brain's coding tools for code.check under brain_mode: verify.
    Sub-agents (depth>0), full mode, chat mode, and no-coding-specialist
    installs pass through untouched; force_tools/goal appends later may re-add on top."""
    if not _brain_gate_active(config, depth, chat_mode=chat_mode):
        return allowed
    disabled = disabled or frozenset()
    known = {t.name for t in registry.all()}
    out = list(allowed) if allowed is not None else sorted(known)
    out = [n for n in out if n not in _BRAIN_GATED_CODE_TOOLS]
    if "code.check" in known and "code.check" not in disabled \
            and "code.check" not in out \
            and not _stub_only_toolset(registry, allowed):
        out.append("code.check")
    return out


def _workspace_has_private_files(
    *, work_root, run_tmp: Path, extra_roots, project_id,
    run_config: dict, user_message, images, initial_private_taint: bool,
) -> bool:
    """True unless the run starts with a provably empty, non-project scratch
    workspace and no private host roots, attachments, or prior taint.

    Fail-closed: any error inspecting the workspace returns True.
    """
    if initial_private_taint or project_id or extra_roots or images:
        return True
    code_cfg = (run_config.get("tools") or {}).get("code") or {}
    if (code_cfg.get("run") or {}).get("allowed_roots"):
        return True
    ctr = code_cfg.get("container")
    if isinstance(ctr, dict) and str(ctr.get("id") or "").strip():
        return True
    if isinstance(user_message, str) and "--- begin " in user_message:
        return True
    if not work_root:
        return False
    try:
        wr = Path(work_root).resolve()
        tmp = run_tmp.resolve()
        if not wr.exists():
            return False
        for p in wr.rglob("*"):
            if p.is_file():
                rp = p.resolve()
                if rp == tmp or tmp in rp.parents:
                    continue
                return True
    except OSError:
        return True
    return False


def _setup_scratch(work_root: str | None, scratch_key: str | None,
                   run_id: str, depth: int
                   ) -> tuple[Path, tempfile.TemporaryDirectory | None]:
    """The run's scratch dir (ctx.tmp_root) — mid-run temp files that must
    not persist in the project/chat workspace.

    With a work_root (web chat/project runs) it is a STABLE per-conversation
    path, emptied at run START (not end), keyed so concurrent chats and child
    runs never wipe each other's scratch — D007. Without a work_root (CLI) it
    falls back to an ephemeral per-run TemporaryDirectory, removed on ANY
    exit path: explicitly at run end, or via its finalizer if setup raises
    before the loop's own try/except takes over.

    Returns (scratch_path, tmpdir_obj) — the caller keeps tmpdir_obj alive
    for the run's duration (None when the path is the stable one).
    """
    if work_root:
        try:
            _wr = Path(work_root).resolve()
            _scratch = _wr / ".tmp" / "scratch"
            _key = scratch_key or (run_id if depth else None)
            if _key:
                _key = re.sub(r"[^A-Za-z0-9._-]", "_", str(_key))[:64]
                if _key in (".", ".."):
                    _key = uuid.uuid4().hex
                _scratch = _scratch / _key
            # Defensive: never create-or-clean a path that isn't strictly
            # inside the work_root (symlinked work_root, odd mounts).
            if _scratch.resolve() == _scratch:
                _scratch.mkdir(parents=True, exist_ok=True)
                for _stale in _scratch.iterdir():
                    if _stale.is_dir() and not _stale.is_symlink():
                        shutil.rmtree(_stale, ignore_errors=True)
                    else:
                        _stale.unlink(missing_ok=True)
                return _scratch, None
        except Exception:
            log.exception("stable scratch setup failed — per-run tmp fallback")
    tmp_obj = tempfile.TemporaryDirectory(prefix=f"orchrun-{run_id[:8]}-",
                                          ignore_cleanup_errors=True)
    return Path(tmp_obj.name), tmp_obj


def _user_prompt_additions(*, owner: str | None, run_overrides: dict,
                           depth: int, chat_mode: bool, can_skill: bool,
                           disabled_skills: set[str]) -> str:
    """Per-user static prompt additions: personal skills catalog, personal
    custom instructions, and active project instructions. Returns '' when
    unset so the shared system prefix stays byte-identical across users."""
    parts: list[str] = []
    if owner and not chat_mode and can_skill:
        from runtime import paths as _paths
        from runtime.skills import discover_skills, render_user_catalog
        udir = _paths.user_skills_dir(owner)
        if udir is not None and udir.is_dir():
            usk = {k: v for k, v in discover_skills(udir).items()
                   if k not in disabled_skills}
            block = render_user_catalog(usk)
            if block:
                parts.append(block)
    if depth == 0:
        ui = run_overrides.get("user_instructions")
        if isinstance(ui, dict):
            about = str(ui.get("about") or "").strip()
            style = str(ui.get("style") or "").strip()
            if about or style:
                lines = ["## User custom instructions",
                         "Follow these personal preferences unless they conflict "
                         "with safety, tool gating, or an explicit request in this turn:"]
                if about:
                    lines.append(f"About the user:\n{about}")
                if style:
                    lines.append(f"Preferred response style:\n{style}")
                parts.append("\n\n".join(lines))
        pi = str(run_overrides.get("project_instructions") or "").strip()
        if pi:
            parts.append("## Project instructions\n"
                         "Apply these instructions for the active project:\n" + pi)
    return ("\n\n" + "\n\n".join(parts)) if parts else ""


def _mark_query_matches(rs, plans, automatic):
    planner = rs.discovery
    if not planner or not planner.public or planner.disabled or rs.private_taint:
        return

    def normalized(text):
        return " ".join(text.casefold().split()) if isinstance(text, str) else ""

    for plan in plans:
        if plan["name"] != "web.search" or plan["result"].private:
            continue
        args = plan.get("args")
        query = args.get("query") if isinstance(args, dict) else None
        matched = [i for i, option in enumerate(planner.suggestions, 1)
                   if normalized(option["query"]) == normalized(query)]
        trigger = "automatic" if automatic else "manual"
        if plan["result"].routing.get("initial_search"):
            trigger = "diagnostic"
        plan["query_trace"] = {"matched_suggestions": matched, "dispatched": not plan.get("blocked"),
                               "trigger": trigger}


async def _trace_queries(rs, ctx, calls, automatic, emit):
    planner = rs.discovery
    policy = eval_privacy.current()
    if (not planner or not planner.public or planner.disabled or not planner.suggestions
            or rs.private_taint or not policy or policy.first or policy.blocked
            or (automatic and automatic[0] != "web.search") or not policy.confined(ctx)):
        return
    await emit("research_queries", rs.budget.iterations, {
        "suggestions": planner.suggestions, "automatic": bool(automatic),
        "requested": sum(_tc_function(tc).get("name") == "web.search" for tc in calls or [])})


def _fetch_summary(data: dict) -> dict:
    summary: dict = {"status": "ok", "url": data.get("url")}
    if "find" in data:
        summary["find"] = str(data["find"])[:200]
    if "matches" in data:
        summary["matches"] = int(data["matches"])
    if "shown_matches" in data:
        summary["shown_matches"] = int(data["shown_matches"])
    for flag in ("thin", "truncated", "omitted", "indeterminate"):
        if data.get(flag):
            summary[flag] = True
    for num_key in ("offset", "original_length", "captured_chars"):
        if isinstance(data.get(num_key), int):
            summary[num_key] = data[num_key]
    if data.get("hint"):
        summary["hint"] = str(data["hint"])[:240]
    if isinstance(data.get("sections"), list) and data["sections"]:
        summary["sections"] = [
            {"offset": int(s["offset"]), "heading": str(s.get("heading", ""))[:80]}
            for s in data["sections"][:8]
            if isinstance(s, dict) and isinstance(s.get("offset"), int)
        ]
    if data.get("indeterminate"):
        summary["inspection"] = "indeterminate (outside captured coverage)"
    elif data.get("matches") == 0:
        summary["inspection"] = "no matches"
    elif data.get("thin"):
        summary["inspection"] = "thin page skipped"
    else:
        summary["inspection"] = "see evidence"
    return summary


def _model_tool_text(plan):
    result = plan["result"]
    if plan.get("summarize") and result.status == "ok" and not result.private:
        data = result.result
        if plan["name"] == "web.search" and isinstance(data, list):
            return json.dumps({"status": "ok", "leads": [str(h.get("title", ""))[:80]
                                                       for h in data[:10] if isinstance(h, dict)]})
        if (plan["name"] in ("web.fetch", "web.request") and isinstance(data, dict)
                and (data.get("content") or data.get("body") or "matches" in data or data.get("thin"))):
            return json.dumps(_fetch_summary(data))
    return result.to_model_message()


def _append_tool_message(rs, plan, _hints):
    tc, name, result = plan["tc"], plan["name"], plan["result"]
    # Automatic reads have no assistant tool_call. Only their grounded
    # digest belongs in context. Retain privacy taint on any unexpected result.
    if plan.get("reader"):
        if result.private:
            rs.private_taint.add(len(rs.messages))
            rs.messages.append({"role": "user", "content": "[private read withheld]"})
        return

    # Append result to conversation
    msg_idx = len(rs.messages)
    rs.messages.append({
        "role": "tool",
        "tool_call_id": tc.get("id") if isinstance(tc, dict) else None,
        "name": name,
        "content": (_model_tool_text(plan)
                    + "".join(_hints.get(_s, "")
                              for _s in _POST_TOOL_HINT_SLOTS)),
    })
    if result.private:
        rs.private_taint.add(msg_idx)
    # Image payload (e.g. browser.screenshot return_image): show
    # it to the model as a follow-up user message with image
    # blocks — only when THIS run's serving model actually has
    # vision. A blind model gets a text marker instead of silence,
    # so it knows an image existed (and can re-route the work).
    if result.images:
        if rs.vision_enabled:
            blocks = [{"type": "text",
                       "text": f"Image output from {name}:"}]
            blocks += [{"type": "image_url", "image_url": {"url": u}}
                       for u in result.images]
            rs.messages.append({"role": "user", "content": blocks})
        else:
            rs.messages.append({
                "role": "user",
                "content": (f"[image output from {name} not shown — "
                            f"this run's model has no vision; describe "
                            f"it from the tool's text result or hand "
                            f"image work to a vision-capable model]")})
        if result.private:
            rs.private_taint.add(msg_idx + 1)


async def _gate_calls(tool_calls, dispatch_gates, rs, *, summarize=False):
    plans: list[dict] = []
    for tc in tool_calls:
        fn = _tc_function(tc)
        plan = {"tc": tc, "fn": fn, "raw_args": fn.get("arguments"), "summarize": summarize,
                "name": fn.get("name"), "args": None, "result": None}
        # The registered dispatch gates (runtime/dispatch_guards.py,
        # audit #1) resolve each call to either a precomputed result
        # (rejected/declined) or an approved (name, args) — in EXACT
        # historical inline order, sequential and stateful; only
        # execution below may be parallelized.
        for gate in dispatch_gates:
            if await gate.check(plan, rs):
                # Gate-settled (refused/declined/malformed): the
                # call never executed — tools_used records it with
                # the " (blocked)" suffix (_record_tool_results).
                plan["blocked"] = True
                break
        plans.append(plan)
    return plans


def _observe_research(rs, plans, notes):
    if rs.strategy:
        rs.strategy.observe(plans, rs)
    if notes and rs.discovery and not rs.discovery.disabled:
        notes.progress.map_gaps = rs.discovery.unresolved()
    if notes and (review := notes.observe(plans, rs.recovery_calls_left)):
        rs.messages.append({"role": "user", "content": review})


async def _apply_pre_turn_guards(rs, pre_turn_guards, emit, research_notes):
    """Preserve guard order and the interleaving of messages and events."""
    if research_notes:
        research_notes.before_turn(rs)
    if rs.strategy:
        rs.strategy.before_turn(rs)
    for _pg in pre_turn_guards:
        _act = await _pg.check(rs)
        if _act is None:
            continue
        if _act.message is not None:
            rs.messages.append({"role": "system",
                                "content": _act.message})
        for _ev, _data in _act.events:
            await emit(_ev, rs.budget.iterations, _data)
        # Telemetry (audit P2 step 4): one uniform guard_fired
        # event per guard application, IN ADDITION to the
        # guard's own legacy events above — gives each rail a
        # fire rate in trace analysis.
        await emit("guard_fired", rs.budget.iterations,
                   {"name": _pg.name, "phase": "pre_turn",
                    "turn": rs.budget.iterations})


def _empty_response(turn, had_content):
    """Record observable shape only. Never copy reasoning into trace data."""
    msg = turn.get("message") or {}
    if had_content:
        return "stripped"
    if turn.get("reasoning_tail") or msg.get("reasoning_content") or msg.get("reasoning"):
        return "reasoning_only"
    return "no_content"


def _wrap_up_rejected(rs, msg, tool_calls):
    if not rs.wrap_up:
        return False
    if rs.swarm_report_turn:
        from .research import invalid_report
        if not tool_calls and not invalid_report(msg.get("content")):
            return False
        # Discard malformed assistant history, especially unmatched tool IDs.
        rs.messages.pop()
        if rs.swarm_report_turn == rs.budget.iterations and (not rs.budget.max_iterations or
                                                            rs.budget.iterations < rs.budget.max_iterations):
            rs.messages.append({"role": "user", "content": (
                "One final text reply only. Give the strongest finding, source URL and any gap. "
                "No tool calls or markup.")})
            return True
        rs.status = "unverified"
        rs.error_msg = "No usable swarm report within the synthesis allowance."
        rs.final_answer = "No usable worker report."
        return True
    if not tool_calls:
        return False
    rs.status = "stuck"
    rs.error_msg = "loop guard: the model kept re-issuing blocked calls even with tools disabled"
    rs.final_answer = (msg.get("content") or "").strip() or (
        "[Run stopped: the model kept re-issuing blocked tool calls instead of answering]")
    return True


class AgentRuntime(ModelClientMixin, VerifyMixin):
    def __init__(self, config_path: str | Path | None = None,
                 config_overrides: dict | None = None,
                 reconcile_orphans: bool = False):
        from runtime.paths import CONFIG, CUSTOM_SKILLS_DIR, CUSTOM_TOOLS_DIR
        self.config_path = Path(config_path) if config_path else CONFIG
        with self.config_path.open() as f:
            self.config = yaml.safe_load(f) or {}
        if not isinstance(self.config, dict):
            raise ValueError("runtime config must be a mapping")
        # Admin-persisted config overrides (the web layer's UserStore) merge
        # BEFORE registry/plugin discovery below — a plugin toggled in Admin
        # must be visible to plugins.load at boot. The CLI passes nothing.
        for _dp, _val in (config_overrides or {}).items():
            _parts = str(_dp).split(".")
            _d = self.config
            for _p in _parts[:-1]:
                _next = _d.get(_p)
                if not isinstance(_next, dict):
                    # YAML null/scalars cannot be traversed; an explicit dotted
                    # override replaces that subtree with the requested object.
                    _next = {}
                    _d[_p] = _next
                _d = _next
            _d[_parts[-1]] = _val
        # Container bindings are eval-run-local only. A YAML/admin value must not
        # route interactive code into an arbitrary container without the eval gate.
        code_cfg = (self.config.get("tools") or {}).get("code")
        if isinstance(code_cfg, dict) and "container" in code_cfg:
            del code_cfg["container"]
            log.warning("tools.code.container ignored outside eval runner overrides")
        from runtime.config_check import warn_unknown_sections
        warn_unknown_sections(self.config, log)

        orch_root = self.config_path.parent.parent
        tools_root = orch_root / "tools"
        self.registry = ToolRegistry(tools_root)
        self.registry.discover()
        # Custom layer (JAYNET_DATA/custom): admin-created Python tools and
        # declarative API connectors. Both refuse names already registered.
        if CUSTOM_TOOLS_DIR.is_dir():
            self.registry.discover_extra(CUSTOM_TOOLS_DIR)
        # Connectors (declarative YAML → tools): legacy single files and
        # multi-tool packages alike load through the package registry
        # (runtime/connectors.py) — enabled/RO-RW/settings state applied,
        # hot-swappable from the admin Integrations subtab (Harness → Integrations) without a restart.
        from runtime import connectors as _connectors
        _connectors.refresh(self.registry)
        # Plugins (runtime/plugins.py): enabled+available bundles register
        # their tools and hooks here. Disabled/missing-dep plugins are never
        # imported. Status list is kept for the web layer (admin Harness → Plugins subtab,
        # plugin routes, plugin skill layers).
        from runtime import plugins as plugin_loader
        # plugin_handles: live-registration bookkeeping per enabled plugin
        # (tools/hooks/routes it added) — the key to hot-disable without a
        # restart. Filled by load() here and by enable_live() at toggle time.
        self.plugin_handles: dict = {}
        self.plugins = plugin_loader.load(self.config, self.registry,
                                          handles=self.plugin_handles)
        # Idempotent status/wait tools exempt from the duplicate-call loop guard:
        # polling a job repeatedly with the same args is legitimate, not a loop.
        self._poll_safe = {t.name for t in self.registry.all()
                           if getattr(t, "poll_safe", False)}
        log.info("Discovered %d tools: %s",
                 len(self.registry.all()),
                 ", ".join(sorted(t.name for t in self.registry.all())))

        # Custom-layer description overrides (eval-tuned wording; builtin
        # tool code stays pristine).
        from runtime import tool_overrides
        tool_overrides.apply(self.registry)

        # Privacy is declared per-tool via each tool's own `private` flag — the
        # single source of truth (co-located with the tool that knows whether its
        # output is sensitive). Operators may OPTIONALLY force extra namespaces
        # private here without touching tool code; default is none.
        extra_private = set(self.config.get("privacy", {}).get("private_tool_namespaces", []) or [])
        for tool in self.registry.all():
            if tool.name.split(".", 1)[0] in extra_private:
                tool.private = True

        from runtime import gate_prompt
        self.system_prompt, _layer = gate_prompt.load(self.config,
                                                      self.config_path)
        # Dispatch mode (tools.code.brain_mode: dispatch) uses the lean
        # dispatcher variant (prompt diet, audit Tier 2 #10). BOTH prompts
        # load at init and the pick happens PER RUN in _system_prompt with
        # the same predicate the dispatch gate uses — slot moves and config
        # edits apply without a restart, so a boot-time pick can disagree
        # with the gate (audit 2026-10-12, medium #2).
        # Same overlay convention ($JAYNET_DATA/custom/<name>) applies.
        self.dispatch_prompt: str | None
        try:
            self.dispatch_prompt, _ = gate_prompt.load_named(
                self.config, self.config_path,
                str((self.config.get("orchestrator") or {}).get(
                    "dispatch_prompt") or "prompts/orchestrator-dispatch.md"))
        except OSError:
            # A dispatch-prompt path that doesn't exist must not break
            # full/verify installs — the per-run pick falls back to the
            # gate prompt.
            self.dispatch_prompt = None
        self.chat_prompt: str | None
        try:
            self.chat_prompt, _ = gate_prompt.load_named(
                self.config, self.config_path,
                str((self.config.get("orchestrator") or {}).get(
                    "chat_prompt") or "prompts/chat-mode.md"))
        except OSError:
            self.chat_prompt = None

        # Runtime-loadable skills: discover once (builtin + custom layers,
        # custom wins on clashes), inject the lightweight catalog into the
        # system prompt so the model knows what it can load on demand.
        sk_cfg = self.config.get("skills", {}) or {}
        self.skills = discover_skills_layered(
            sk_cfg.get("dir", str(orch_root / "skills")), CUSTOM_SKILLS_DIR)
        self.skill_catalog = render_catalog(self.skills)

        # Hygiene: drop subcall sockets a killed process left behind (probe-
        # before-delete, so sockets of live runs in other processes survive).
        try:
            from runtime.subcall import sweep_stale_sockets
            if swept := sweep_stale_sockets():
                log.info("Swept %d stale subcall socket(s)", swept)
        except Exception:
            log.debug("subcall socket sweep failed", exc_info=True)

        self.trace = Trace(
            self.config["trace"]["db_path"],
            log_content=self.config["trace"]["log_content"],
            retention_days=self.config["trace"].get("retention_days", 0),
            reconcile_orphans=reconcile_orphans,
        )

        self.litellm_base = self.config["orchestrator"]["litellm_base"]
        self.model = self.config["orchestrator"]["model"]
        # Per-backend model-call concurrency. Local llama-servers run a fixed
        # number of slots (-np); firing more concurrent calls than slots just
        # serializes at the server and burns the request timeout while queued.
        # Map each local alias to its slot count here (cloud aliases stay unset →
        # unbounded, since that parallelism runs off-box). See _model_sem.
        self._local_concurrency = dict(
            self.config["orchestrator"].get("local_concurrency") or {})
        from runtime.preset_store import internal_preset_alias
        for name, p in ((self.config.get("models") or {}).get("presets") or {}).items():
            limit = self._local_concurrency.get(p.get("alias"))
            if isinstance(limit, int):
                self._local_concurrency[internal_preset_alias(name)] = limit
        self._model_sems: dict[str, asyncio.Semaphore] = {}
        # Local aliases beyond the local-* prefix (see _is_local_model): the
        # local_concurrency keys are local backends by definition, so they get
        # the jinja thinking switch even without the prefix.
        self._local_aliases = frozenset(self._local_concurrency)
        # Which local aliases actually understand the jinja thinking switch
        # (chat_template_kwargs). Computed LIVE in ModelClientMixin._think_aliases
        # from self.config so DB presets loaded via preset_store.load_into_config
        # AFTER __init__ (web/server.py) and hot-edited caps.thinking apply
        # immediately to both slot aliases and local-preset-* targets.
        from runtime.preset_store import resolve_slot as _resolve_slot
        brain_p = _resolve_slot(self.config, "brain")
        self._think_switch_live = True
        # NOTE: orchestrator.reasoning_budget_tokens is read live per turn in
        # model_client._reasoning_budget_for (Config-tab override hot-applies;
        # the brain preset's profile.reasoning_budget_tokens wins — §4b).

        # Brain identity + capabilities, optionally read from the llama-serve.sh
        # preset that's currently serving the brain. The orchestrator talks to the
        # brain via LiteLLM (self.model stays the LiteLLM alias); the preset only
        # tells us *what* is loaded — notably whether it can see images.
        orch_cfg = self.config["orchestrator"]
        self.brain_info: dict = {}
        # JAYNET_BRAIN_PRESET (env) overrides runtime.yaml's brain_preset, so the same
        # jaynet.env that drives the serving scripts can also point JayNet at
        # the active preset. Empty/unset env falls back to the YAML value.
        preset_path = env("ORCH_BRAIN_PRESET") or orch_cfg.get("brain_preset")
        if preset_path:
            from runtime.serve_preset import preset_info
            self.brain_info = preset_info(preset_path)
        vis_override = orch_cfg.get("vision")  # null=auto, true/false=force
        # An explicit preset caps.vision wins over the conf-file heuristic —
        # this is how an adopted remote server (no local .conf, no MMPROJ)
        # declares it can see images.
        vis_cap = (brain_p.get("caps") or {}).get("vision")
        auto_vision = bool(vis_cap) if vis_cap is not None \
            else bool(self.brain_info.get("vision"))
        if vis_override is None:
            self.vision_enabled = auto_vision
        else:
            self.vision_enabled = bool(vis_override)
        self.cost_table = self.config["costs"]
        self.selector = ToolSelector(self.registry, self.config)

    def refresh_plugins(self) -> None:
        """Recompute the boot-time snapshots that plugin (un)registration
        invalidates — the poll-safe tool set and the skills catalog. Called
        by the plugin hot-reload path (web/routes_plugins.py) after a live
        enable/disable; new runs see the result immediately."""
        from runtime.paths import CUSTOM_SKILLS_DIR
        self._poll_safe = {t.name for t in self.registry.all()
                           if getattr(t, "poll_safe", False)}
        orch_root = self.config_path.parent.parent
        sk_cfg = self.config.get("skills", {}) or {}
        self.skills = discover_skills_layered(
            sk_cfg.get("dir", str(orch_root / "skills")), CUSTOM_SKILLS_DIR)
        self.skill_catalog = render_catalog(self.skills)

    async def _read_sources(self, readers, plans, rs, ctx, model, gates, repeats,
                            emit, emit_cost, post_guards, work_root):
        from .research_readers import fetch_call
        if not readers.active(rs, ctx):
            return
        urls = readers.reserve(plans)
        width = readers.settings["parallel"]
        for start in range(0, len(urls), width):
            if not readers.active(rs, ctx) or rs.wrap_up:
                break
            rs.budget.check()
            calls = [fetch_call(u) for u in urls[start:start + width]]
            batch = await _gate_calls(calls, gates, rs)
            for plan in batch:
                plan.update(reader=True, query_trace={"trigger": "reader"})
            async with readers.fetch_batch:
                if not readers.active(rs, ctx):
                    break
                rs.budget.check()
                await self._execute_approved(batch, True, ctx, repeats)
            await self._record_tool_results(batch, rs, emit, emit_cost, post_guards, work_root=work_root)
            plans.extend(batch)
        await readers.collect(self, rs, ctx, model, plans, emit, emit_cost)

    async def _execute_approved(self, plans, eff_parallel, ctx, repeats):
        # Execute approved calls — concurrently if enabled and >1 pending,
        # except when any call mutates live GPU/model-server state.
        pending = [p for p in plans if p["result"] is None]
        parallel = _can_run_parallel(eff_parallel, pending, self.registry)
        if parallel:
            gathered = await asyncio.gather(
                *[self._execute_tool(p["name"], p["args"], ctx) for p in pending],
                return_exceptions=True)
            for p, r in zip(pending, gathered):
                if isinstance(r, asyncio.CancelledError):
                    raise r
                p["result"] = (
                    ToolResult(status="error", result=None, tool_name=p["name"],
                               error=f"{type(r).__name__}: {r}")
                    if isinstance(r, BaseException) else r)
                repeats.observe(p, self)
        else:
            for p in pending:
                if repeats.refuse(p, self):
                    continue
                p["result"] = await self._execute_tool(p["name"], p["args"], ctx)
                repeats.observe(p, self)

    async def _record_tool_results(self, plans: list[dict], rs: RunState,
                                   emit, emit_cost, post_tool_guards,
                                   work_root=None) -> int:
        """Emit + record + append for one batch of executed tool calls —
        original tool-call order preserved (extracted from run(), audit #1
        phase 2). Per call: tool_result event, trajectory/usage accounting,
        mutation-generation bump, files-touched, repeat-error bookkeeping,
        budget usage, j-space badge state, post-tool guards (hint text
        reassembled in legacy slot order), the tool message append, privacy
        taint and image payloads. Returns the mutation generation from
        BEFORE the batch for the caller's stall bookkeeping."""
        preview_cap = int((self.config.get("web", {}) or {}).get("tool_preview_chars", 8000))
        _mg_before = rs.mutation_gen
        for plan in plans:
            name = plan["name"]
            args = plan["args"]; result = plan["result"]
            eval_integrity.mark_refusal(plan, result)
            plan["terminal_poll"] = _terminal_job_poll(name, result)
            await emit("tool_result", rs.budget.iterations, {
                "tool": name,
                **({"routing": {**result.routing, "trigger": "manual", **plan.get("query_trace", {})}}
                   if result.routing or plan.get("query_trace") else {}),
                **({"sub_run_id": str(result.result.get("sub_run_id"))}
                   if name in ("specialist.delegate", "code.delegate")
                   and isinstance(result.result, dict)
                   and result.result.get("sub_run_id") else {}),
                "args": args,
                "status": result.status,
                "error": result.error,
                "result_preview": (result.to_model_message()[:preview_cap]
                                   if result.status == "ok" else None),
                "latency_ms": result.latency_ms,
                "tokens": result.tokens_used,
                "private": result.private,
            })
            rs.trajectory.append(_traj_entry(name, args, result))
            # Gate-refused calls must be distinguishable from executed ones
            # in tools_used (eval scoring consumes this list — a refused call
            # recorded bare once mis-scored an eval).
            rs.tools_used.append(
                name + " (blocked)" if plan.get("blocked") else name)
            # Loop guard invalidation: a successful call by anything not
            # declared read_only may have changed what later calls return
            # (files via code.run/agent.spawn/archives/..., stores via
            # memory.append/rag.index, services via serve.*) — bump the
            # mutation generation so re-queries after it are fresh, not
            # duplicates. Pure queries and poll-safe probes bump nothing.
            if result.status == "ok" and name not in self._poll_safe:
                _tobj = self.registry.get(name)
                if (_tobj is not None and not getattr(_tobj, "read_only", False)
                        and not eval_privacy.public_request_read(name, args)):
                    rs.mutation_gen += 1
            # #3 typed hand-off: remember files this run created/edited.
            if (result.status == "ok" and name in _MUTATOR_TOOLS
                    and isinstance(args, dict)):
                _p = (args.get("path") or args.get("to")
                      or args.get("dst") or args.get("file"))
                if _p:
                    rs.files_touched.add(str(_p))

            # Proof freshness (Soei / arXiv 2610.39468): a successful check
            # verifies the tree as it was THEN. A later acknowledged write
            # makes checked todos/requirements stale, so the final gate must
            # not accept the old green as proof of the new tree. Failed or
            # refused writes change nothing and keep the existing proof.
            if (result.status == "ok" and not plan.get("blocked")
                    and _gate_write_like(name, args)
                    and not _exec_failure(name, result)[0]
                    and rs.todo_list.invalidate_verified()):
                snap = rs.todo_list.snapshot()
                reqs = list(rs.todo_list.requirements)
                rs._last_todos_emit[0] = snap
                rs._last_reqs_emit[0] = reqs
                await emit("todos", rs.budget.iterations, {
                    "items": snap, "requirements": reqs,
                    "req_checks": {t: dict(c) for t, c in
                                   rs.todo_list.req_checks.items()}})
                rs.todo_list.save_ledger(work_root, rs.ledger_goal)

            # Repeat-error hard block bookkeeping: count identical
            # (tool, args, error) failures so the dispatch gate can
            # refuse the next identical attempt. A success clears
            # only its own (tool, args) entry — other keys' counts
            # persist. The loop guard's own refusals (duplicate/
            # near-dup/repeat-block) don't count; they already
            # escalate via guard_rejections.
            if not plan.get("guard_refused"):
                _rkey = (name, self._repeat_args_sig(
                    name, _tc_function(plan["tc"]).get("arguments")))
                if result.status == "error":
                    _errs = rs.repeat_fails.setdefault(_rkey, {})
                    _eid = self._error_identity(result.error)
                    _errs[_eid] = _errs.get(_eid, 0) + 1
                    if len(rs.repeat_fails) > 50:   # bound the map
                        rs.repeat_fails.pop(
                            next(iter(rs.repeat_fails)))
                elif result.status == "ok":
                    rs.repeat_fails.pop(_rkey, None)
                    # Identical-success repeats: a no-op twin of an
                    # earlier OK call (rewrite loops). Flag it so the
                    # stall ladder treats the turn as no-progress —
                    # the mutation bump alone used to hide these.
                    _n = rs.repeat_ok.get(_rkey, 0) + 1
                    rs.repeat_ok[_rkey] = _n
                    if _n >= 2 or result.routing.get("reused_article"):
                        plan["repeat_ok"] = True
                    if len(rs.repeat_ok) > 50:   # bound the map
                        rs.repeat_ok.pop(
                            next(iter(rs.repeat_ok)))

            # Update budget with tool's own LLM usage (llm.call,
            # council/eval side calls, …)
            if result.tokens_used:
                _tc_before = rs.budget.cost_usd
                rs.budget.add_usage(
                    result.tokens_used.get("model", name),
                    prompt=result.tokens_used.get("prompt", 0),
                    completion=result.tokens_used.get("completion", 0),
                    cached=result.tokens_used.get("cached", 0),
                    cost_table=self.cost_table,
                )
                await emit_cost(result.tokens_used.get("model", name),
                                rs.budget.cost_usd - _tc_before)

            # j-space badge-gate state: the gate's arming (badge_watch)
            # and unlock (badged) signals are recorded HERE, in the loop's
            # own post-call path, so ablating the badge-watch nudge can't
            # silently disarm the gate — D008. Runs before the post-tool
            # guards below so the nudge sees the fresh state in the same
            # pass.
            if name == "run.badge" and result.status == "ok":
                rs.badged = True
            if (name == "skill.load" and result.status == "ok"
                    and isinstance(args, dict)):
                if args.get("name"):
                    rs.loaded_skills.add(str(args["name"]))
                _bsk = _badge_skill_name(self.config, args.get("name"))
                if _bsk:
                    rs.badge_watch = _bsk

            # Post-tool guards: the per-result rails (failure streak,
            # host give-up, verify-arm bookkeeping, delegate soft nudge,
            # badge watch), iterated in their historical SIDE-EFFECT
            # order — the hint text reassembles in the legacy fail →
            # delegate → badge → host order via each guard's slot, so the
            # appended content is byte-identical to the inline era — D009
            # (see runtime/turn_guards.py).
            _call = ToolCallView(name=name, args=args, result=result,
                                 fresh_retry=bool(plan.get("fresh_retry")))
            _hints: dict[str, str] = {}
            for _tg in post_tool_guards:
                _h = await _tg.check(rs, _call)
                if _h is not None:
                    _hints[_tg.slot] = _h
                    # Telemetry (audit P2 step 4): uniform
                    # guard_fired alongside the legacy hint.
                    await emit("guard_fired", rs.budget.iterations,
                               {"name": _tg.name, "phase": "post_tool",
                                "turn": rs.budget.iterations})

            # Preserve direct vision evidence outside the compactable
            # transcript for a later auto-delegation hand-off.
            if (name == "llm.call" and result.status == "ok"
                    and isinstance(args, dict) and args.get("images")
                    and isinstance(result.result, str) and result.result.strip()):
                rs.vision_handoff = result.result.strip()

            _append_tool_message(rs, plan, _hints)
        # Auto-delegation runs inside dispatch, before this turn's tool
        # results exist. Its note must follow those results or strict
        # OpenAI chat templates reject assistant(tool_calls) → system → tool.
        _flush_deferred_messages(rs)
        return _mg_before


    async def run(self, user_message: str, *, share_private: bool = False,
                  budget_overrides: dict | None = None,
                  tools: list[str] | None = None,
                  disabled_tools: set[str] | None = None,
                  auto_confirm: bool = False,
                  run_id: str | None = None,
                  on_event=None,
                  confirm_provider=None,
                  ask_provider=None,
                  history: list[dict] | None = None,
                  model: str | None = None,
                  depth: int = 0,
                  owner: str | None = None,
                  is_admin: bool = False,
                  work_root: str | None = None,
                  project_id: str | None = None,
                  extra_roots: list[str] | None = None,
                  think: bool = True,
                  extra_system: str | None = None,
                  images: list[str] | None = None,
                  run_overrides: dict | None = None,
                  verify=None,
                  base_system: str | None = None,
                  guards_off: list[str] | None = None,
                  scratch_key: str | None = None,
                  vision: bool | None = None,
                  initial_private_taint: bool = False,
                  tool_expansion: bool = False,
                  tool_ceiling: list[str] | None = None,
                  _run_tree=None,
                  stream: bool = False) -> dict:
        """Execute one full agent run. Returns a result dict with answer + metadata.

        on_event:  optional async callable(event: dict) — receives every step as
                   a transport-neutral event. The CLI passes nothing; the web
                   layer passes a bus publisher. Never imported here.
        confirm_provider: optional object with `async confirm(run_id, tool, args,
                   emit) -> bool`. If None, falls back to the TTY/non_interactive
                   prompt (unchanged CLI behaviour).
        history:   optional prior turns as [{role, content}, ...], inserted after
                   the system prompt and before this message — multi-turn memory.
                   The cacheable system+tools prefix stays first; history slots in
                   after it. Cost grows with history length (caller's choice).
        model:     optional brain override for THIS run (e.g. a sub-agent on a
                   different model alias). Defaults to the configured brain.
        vision:    per-run image capability override. None = the brain flag;
                   SpawnService passes the target slot's caps.vision so a
                   text-only specialist never receives image_url blocks.
        extra_roots: additional writable roots for file tools on top of
                   work_root (e.g. a /llmwiki run's wiki dir); inherited by
                   spawned sub-agents.
        depth:     sub-agent nesting depth. 0 = top-level. Children spawned via
                   ctx.spawn run at depth+1, capped by config agent.max_depth.
        is_admin:  role of the account behind this run (security.admin_only_tools).
                   False hides those tools from selection AND refuses them at
                   dispatch. Defaults FALSE — fail closed (claude audit
                   2026-10-06): operator-driven paths (CLI, evals, spawn internals)
                   pass True explicitly; the web layer passes the session's role.
        stream:    if True, the brain's model turns stream token-by-token (and
                   token/cost events are emitted). The CLI leaves this False to
                   keep the proven non-streaming path.
        run_overrides: per-run flexing of compaction/parallel_tools/sampling/
                   architect_threshold/architect_mode/timezone, plus "tools_patch" — per-run
                   overrides for the tools: config section (see
                   _patch_tools_config; the eval harness redirects memory/rag
                   stores into its sandbox this way) — and the internal
                   "config_patch" for other top-level sections (see
                   _patch_run_config; server-side callers only).
        guards_off: optional guard names to REMOVE from the three registries
                   for this run (guard ablation, audit 2026-09-23 — eval
                   benchmark variants run the fixed case list with one rail
                   disabled). None (default) = all guards active.
        """
        run_id = run_id or str(uuid.uuid4())
        # The serving preset's accepted lessons layer below explicit run and
        # experiment overrides. Everything is a run-local view: the shared
        # runtime config, prompt files and tool registry stay untouched.
        _ro, run_config, extra_system = brain_overlays.prepare_run(
            self.config, model or self.model, run_overrides, extra_system,
            _patch_run_config)
        # Per-run config resolution (budgets/compaction/sampling/guard
        # thresholds/...) moved to runtime/run_setup.py (audit #1 follow-up)
        # — the rationale comments moved with it. Aliases below keep the
        # rest of run() readable; `st` is the authoritative source.
        st = parse_run_settings(run_config, run_overrides=_ro,
                                budget_overrides=budget_overrides, model=model,
                                default_model=self.model, depth=depth)
        eff_model = st.eff_model
        eff_sampling = st.sampling
        eff_parallel = st.parallel
        _lg = st.lg_cfg
        final_synthesis_on = st.final_synthesis_on
        max_expansions = st.max_expansions
        a_cfg = st.agent_cfg
        max_depth = st.max_depth
        stall_enabled = st.stall_enabled
        stall_after = st.stall_after
        ctx_tokens = st.context_tokens
        rs = RunState(budget=st.budget)
        rs.private_taint.update((0,) if initial_private_taint else ())
        # Per-run vision: None = the brain flag (depth-0 default); a child
        # run on a text-only specialist passes vision=False so image blocks
        # never reach a server that would hard-error on them.
        rs.vision_enabled = self.vision_enabled if vision is None else bool(vision)

        self.trace.start_run(run_id, user_message, owner=owner)

        # Scratch dir (ctx.tmp_root): mid-run temp files that must not
        # persist. Stable per-conversation path under work_root, wiped at
        # run START; ephemeral TemporaryDirectory without one — D007.
        # Details on _setup_scratch.
        _run_tmp, _run_tmp_obj = _setup_scratch(work_root, scratch_key,
                                                run_id, depth)

        # Single emit seam: writes to the trace AND (if present) to the event
        # sink. Every step in the loop goes through this, so the trace and the
        # live stream never diverge. The protocol check (harness lessons §2)
        # validates every payload against runtime/protocol.py's registry —
        # warn-only in production, raise under STRICT (tests).
        _seq = {"n": 0}

        async def emit(event_type: str, iteration: int, data: dict) -> None:
            protocol.check(event_type, data)
            if state := eval_integrity.ACTIVE.get():
                state.observe(depth, event_type, iteration, data)
            try:
                self.trace.log(run_id, event_type, iteration, data)
            except Exception:
                # Trace is the flight recorder, not the run: a brief store
                # hiccup must not kill in-flight WORK (readiness audit DB-5)
                # — same best-effort posture as the SSE sink below.
                log.exception("trace.log failed (continuing without it)")
            if on_event is not None:
                _seq["n"] += 1
                try:
                    await on_event(protocol.build_envelope(
                        run_id, _seq["n"], event_type, iteration, data))
                except Exception:
                    log.exception("on_event sink raised (continuing)")

        await emit("run_start", 0, {"message": user_message,
                                    "share_private": share_private})

        # Per-run bookkeeping fields (private_taint, recent_calls,
        # trajectory, proc_*, ...) init via their RunState dataclass defaults
        # — see runtime/run_state.py.

        # Select tools ONCE, before the loop starts, and freeze the set for the
        # whole run. The tool schemas are a stable prefix; keeping them constant
        # is what preserves prompt-cache hits across iterations (see guide §3.7).
        # Bounded exception: tools.load may expand the set mid-run (see the
        # ctx.expand_tools seam below) when this initial guess missed.
        disabled_tools = set(disabled_tools or ())
        # Role policy (security.admin_only_tools): a non-admin run never sees
        # these tools — the filter rides the same `disabled_tools` channel as
        # the global admin disable list (selection, tools.load expansion and
        # spawn inheritance all honor it) — and a call that slips through
        # anyway is refused at dispatch below (_admin_only_names).
        _admin_only_names: set[str] = set()
        if not is_admin:
            _patterns = _admin_only_patterns(run_config)
            if _patterns:
                _admin_only_names = {t.name for t in self.registry.all()
                                     if _tool_policy_match(t.name, _patterns)}
            # Capability tier (audit Tier 1): tools that DECLARE admin_only
            # are refused even when no config pattern names them.
            _admin_only_names |= {t.name for t in self.registry.all()
                                  if getattr(t, "admin_only", False)}
            if _admin_only_names:
                disabled_tools = set(disabled_tools or ()) | _admin_only_names
        # History-aware stickiness: the last few turns' text joins the keyword
        # matching, bounded so a long chat can't widen the toolset without
        # limit (see _history_hint).
        from runtime.preset_store import profile_for
        tool_mode = profile_for(run_config, eff_model).get("tool_selection")
        rs.allowed = self.selector.select(user_message, requested=tools,
                                       disabled=disabled_tools,
                                       history_hint=_history_hint(
                                           run_config, history) or None,
                                       mode=tool_mode)
        rs.selector_diag = getattr(self.selector, "_diag", None)
        # Brain-only: under tools.code.brain_mode=verify with a coding
        # specialist present, swap code.run/execute/patch for code.check —
        # implementation routes through specialist.delegate mechanically. The same
        # predicate also bars tools.load from re-adding them mid-run.
        from runtime.chat_mode import filter_chat_tools as _filter_chat_tools
        from runtime.chat_mode import is_chat_mode as _is_chat_mode
        _chat_mode = _is_chat_mode(_ro)
        rs.allowed = _filter_chat_tools(
            rs.allowed, chat_mode=_chat_mode, explicit=tools is not None,
            registry=self.registry, disabled=disabled_tools)
        brain_gate = _brain_gate_active(run_config, depth, chat_mode=_chat_mode)
        dispatch_gate = _brain_dispatch_active(run_config, depth, chat_mode=_chat_mode)
        rs.allowed = _brain_code_gate(run_config, self.registry, rs.allowed,
                                   depth, disabled_tools, chat_mode=_chat_mode)
        # /goal: a supervised run carries a declaration sink in run_overrides
        # (web/goals.py). The two verdict tools must be reachable even when the
        # auto-selector's keywords wouldn't pick them — append them to the
        # frozen set (None means "all tools", nothing to add).
        goal_sink = (_ro.get("goal") or {}).get("declarations")
        if goal_sink is not None and rs.allowed is not None:
            _known = {t.name for t in self.registry.all()}
            for _g in ("goal.complete", "goal.blocked"):
                if _g in _known and _g not in rs.allowed:
                    rs.allowed.append(_g)
        # Project-bound runs may carry tools the keyword selector can't know
        # about (plugin hooks declared them via the web layer, e.g. graphify's
        # graph.* when a project has a graph). Same shape as the goal.* block:
        # append to the frozen set — minus anything the admin disabled.
        _force = _ro.get("force_tools") or []
        if _force and rs.allowed is not None:
            _known = {t.name for t in self.registry.all()}
            for _f in _force:
                if (_f in _known and _f not in disabled_tools
                        and _f not in rs.allowed):
                    rs.allowed.append(_f)
        # Mechanical plan gate: deterministic complex/risky requests force the
        # architect into the toolset, then run it harness-side below. Unlike
        # the legacy model-rated threshold, this cannot be talked past.
        from runtime.plan_gate import prepare_architect
        plan_decision = prepare_architect(
            self, rs, user_message, depth=depth, mode=st.architect_mode,
            threshold=st.architect_threshold, disabled_tools=disabled_tools,
            explicit_tools=tools is not None, chat_mode=_chat_mode)
        from runtime.tool_overrides import apply_schema as _apply_schema
        rs.tools_schema = _apply_schema(
            self.registry.openai_schemas(rs.allowed),
            _ro.get("tool_descriptions"))
        rs.tools_schema = _maybe_brain_gate_schema_notes(
            rs.tools_schema, brain_gate, dispatch_gate)
        from runtime import tool_focus
        rs.tools_schema = tool_focus.emphasize_fields(rs.tools_schema, run_config)
        focus, extra_system = tool_focus.prepare(
            rs.tools_schema, self.registry, run_config, user_message, ask_provider,
            history, depth, extra_system)
        await emit("tool_selection", 0, {
            "mode": self.selector.mode,
            "requested": tools,
            "selected": rs.allowed if rs.allowed is not None else "all",
            # Concrete names even in all-mode: trace.coverage uses this to
            # distinguish tools never called from tools absent from the run.
            "available": [s["function"]["name"] for s in rs.tools_schema],
            "count": len(rs.tools_schema),
            "diag": rs.selector_diag,
        })

        # Message assembly runs after tool selection so fixed/restricted
        # toolsets omit prompt blocks advertising unavailable tools while
        # unrestricted/expandable runs keep a byte-identical static prefix.
        reachable_tools = _reachable_tools(
            rs.allowed, explicit_tools=tools is not None,
            tool_expansion=tool_expansion, tool_ceiling=tool_ceiling,
            disabled=disabled_tools)
        await self._assemble_messages(
            rs, st, user_message=user_message, history=history, images=images,
            depth=depth, extra_system=extra_system, work_root=work_root,
            run_tmp=_run_tmp, base_system=base_system, run_config=run_config,
            reachable_tools=reachable_tools, disabled_tools=disabled_tools,
            owner=owner)

        # Routing nudge, brain-gate toolset note, procedure autoload and
        # adaptive-thinking downgrade: _apply_brain_nudges (returns the
        # possibly-downgraded think flag).
        think = await self._apply_brain_nudges(
            rs, user_message=user_message, depth=depth, brain_gate=brain_gate,
            think=think, emit=emit, run_overrides=_ro, run_config=run_config,
            reachable_tools=reachable_tools, disabled_tools=disabled_tools)

        # Token emitter: forwards streamed deltas as `token` events. scope is
        # "brain" for the orchestrator model, or a tool name (e.g. "llm.call").
        async def emit_token(text: str, scope: str = "brain", model: str | None = None):
            # Streaming clients cannot retract rejected drafts. Keep progress
            # events live and publish checked runs through run_finish only.
            if rs.verify_state.get("active"):
                return
            if on_event is not None and text:
                _seq["n"] += 1
                _data = {"scope": scope, "model": model, "text": text}
                protocol.check("token", _data)
                await on_event(protocol.build_envelope(
                    run_id, _seq["n"], "token", 0, _data))

        # Live cost meter: emit running total after each usage charge.
        async def emit_cost(model: str, delta: float):
            await emit("cost", rs.budget.iterations, {
                "model": model, "delta_usd": round(delta, 6),
                "total_usd": round(rs.budget.cost_usd, 6),
                "total_tokens": rs.budget.total_tokens,
                "tokens_prompt": rs.budget.tokens_prompt,
                "tokens_completion": rs.budget.tokens_completion,
                "tokens_cached": rs.budget.tokens_cached,
            })

        from runtime.research import ResearchNotes
        from runtime.run_tree import RunTree
        research_notes = ResearchNotes(user_message) if eval_privacy.active_research() else None
        if research_notes:
            research_notes.start(rs, depth, swarm=_ro.get("_research_swarm", False))
            if rs.research_swarm:
                final_synthesis_on = False
            rs.research_worker = research_notes.worker
        ctx = ToolContext(
            run_tree=_run_tree or RunTree(run_config), run_depth=depth,
            request_id=run_id,
            config=run_config,
            budget=rs.budget,
            share_private=share_private,
            has_private_files=_workspace_has_private_files(
                work_root=work_root, run_tmp=_run_tmp,
                extra_roots=extra_roots, project_id=project_id,
                run_config=run_config, user_message=user_message,
                images=images, initial_private_taint=initial_private_taint),
            on_token=(emit_token if stream else None),
            stream=stream,
            owner=owner,
            is_admin=is_admin,
            work_root=work_root,
            project_id=project_id,
            extra_roots=extra_roots,
            tmp_root=str(_run_tmp),
            vision_enabled=rs.vision_enabled,
            disabled_skills=frozenset(_ro.get("disabled_skills") or []),
            skill_additions=dict(_ro.get("skill_additions") or {}),
        )
        # Tool-facing event emitter (e.g. deliver.files surfacing a download).
        # Reuses the loop's emit so events get trace + seq + the live sink.
        ctx.private_taint = initial_private_taint
        from runtime.strategies import install as install_strategy
        install_strategy(rs, ctx, user_message, research_notes, _ro)
        if research_notes:
            from .research_readers import install as install_readers
            install_readers(research_notes, rs, ctx, eff_model, user_message)

        async def tool_emit(etype: str, data: dict) -> None:
            await emit(etype, rs.budget.iterations, data)
        ctx.emit = tool_emit
        ctx.watch_job = lambda jid: rs.watched_jobs.append(str(jid))

        # ---- Mediated sub-LLM calls from inside code.run python (RLM primitive) ----
        # Lazily-started per-run unix-socket server; the code tool mints a
        # per-execution grant (token + call cap) and injects it into the sandbox.
        # Policy, budget billing, taint gating and tracing live in
        # runtime/subcall.py — this is just the wiring. Disabled via
        # tools.code.subcalls.enabled: false.
        if (((ctx.config.get("tools") or {}).get("code") or {})
                .get("subcalls") or {}).get("enabled", True):
            ctx.subcall_grant = _subcall_grant_provider(
                self, rs, run_id=run_id, config=ctx.config, default_model=eff_model,
                tainted=lambda: bool(rs.private_taint), budget=rs.budget,
                emit=emit, emit_cost=emit_cost)

        ctx.subcall_revoke = lambda grant: _revoke_subcall_grant(rs, grant)

        # tools.load seam: mid-run toolset expansion. The frozen set is the
        # cache-stability default; this is the bounded escape hatch for when
        # the start-of-run keyword guess missed. Each expansion rebuilds the
        # schema (one prompt-cache bust), so it's capped per run.

        async def _expand_tools(namespaces: list[str]) -> dict:
            if tools is not None and not tool_expansion:
                # Direct caller-fixed sets (CLI --tools) stay fixed. Spawned
                # children opt into bounded expansion with a parent-owned ceiling.
                return {"status": "error",
                        "error": "the tool set was fixed by the caller of this "
                                 "run and cannot be widened from inside"}
            if rs.allowed is None:
                return {"status": "ok", "loaded": [],
                        "note": "all tools are already available in this run"}
            if rs.expansions_used >= max_expansions:
                return {"status": "error",
                        "error": f"tool expansion limit reached ({max_expansions} "
                                 "per run) — continue with the tools you have, or "
                                 "ask the user to rephrase the request"}
            names = [t.name for t in self.registry.all()]
            if disabled_tools:
                names = [n for n in names if n not in disabled_tools]
            want = self.selector._expand(list(namespaces), names)
            requested = set(want)
            if brain_gate:
                # The verify gate removed the brain's coding tools on purpose
                # — tools.load must not smuggle them back mid-run.
                want = {n for n in want if n not in _BRAIN_GATED_CODE_TOOLS}
            want &= set(tool_ceiling) if tool_ceiling is not None else set(want)
            added = [n for n in names if n in want and n not in rs.allowed]
            if not added:
                return {"status": "error",
                        "error": _empty_expansion_error(
                            namespaces, requested, want, rs.allowed, tool_ceiling)}
            rs.allowed.extend(added)           # in-place: ctx.spawn sees it too
            rs.tools_schema = _apply_schema(
                self.registry.openai_schemas(rs.allowed),
                _ro.get("tool_descriptions"))
            rs.tools_schema = _maybe_brain_gate_schema_notes(
                rs.tools_schema, brain_gate, dispatch_gate)
            rs.tools_schema = tool_focus.emphasize_fields(rs.tools_schema, run_config)
            rs.expansions_used += 1
            await emit("tool_selection", rs.budget.iterations, {
                "mode": "expanded", "added": added, "count": len(rs.tools_schema)})
            await emit("progress", rs.budget.iterations, {
                "label": f"+ tools: {', '.join(added)}", "type": "tool", "ok": True})
            return {"status": "ok", "loaded": added,
                    "note": "available from your next turn"}
        ctx.expand_tools = _expand_tools

        # Human-question seam: ask.user awaits `ctx.ask_user(questions)`. Bind the
        # provider to this run's id + emit so the request flows through the live
        # stream/trace and the eventual /api/answer resolves the right Future.
        if ask_provider is not None:
            async def _ask_user(questions, _p=ask_provider):
                return await _p.ask(run_id, questions, emit)
            ctx.ask_user = _ask_user

        # /goal verdict seam: goal.complete/goal.blocked record their declaration
        # into the supervisor's sink (read after the run). Absent on normal runs.
        if goal_sink is not None:
            def _goal_declare(status: str, text: str,
                              _sink=goal_sink) -> None:
                _sink.append({"status": status, "text": text})
            ctx.goal_declare = _goal_declare

        # ---- Sub-agent seam: ctx.spawn(...) runs a nested, bounded agent ----
        share_private_outer = share_private

        # ctx.spawn: the sub-agent provider lives in runtime/spawn_service.py
        # (audit #1 phase 2) — child allowlist narrowing, sub-budget carving,
        # nested confirm/ask, the cloud spawn gate and parent reconciliation.
        spawn_svc = SpawnService(
            parent_ctx=ctx,
            runtime=self, run_config=run_config, rs=rs, emit=emit,
            depth=depth, max_depth=max_depth,
            brain_gate=brain_gate, agent_cfg=a_cfg, run_overrides=_ro,
            run_id=run_id, confirm_provider=confirm_provider,
            ask_provider=ask_provider, share_private=share_private_outer,
            auto_confirm=auto_confirm, disabled_tools=disabled_tools,
            work_root=work_root, extra_roots=extra_roots, run_tmp=_run_tmp,
            project_id=project_id, owner=owner, is_admin=is_admin, think=think,
            parent_tool_ceiling=(tool_ceiling if tool_ceiling is not None else
                                 (list(tools) if tools is not None and not tool_expansion
                                  else None)))
        ctx.spawn = spawn_svc.spawn

        # RunState bookkeeping inits live on the dataclass defaults
        # (runtime/run_state.py) — the rationale comments moved with them.
        # Bounce flags live on the guard instances (runtime/final_guards.py,
        # audit P2 step 2), failure-streak/host-give-up thresholds in the
        # post-tool guards (runtime/turn_guards.py, audit P2 step 3).
        # What remains here is computed from this run's inputs:
        rs.just_reply_armed = st.just_reply_armed(user_message, depth)
        # Delegate/stuck/strength-gate arming (incl. the live-route
        # checks): _arm_delegate_gates; thresholds parsed in run_setup.
        _delegate_available = await self._arm_delegate_gates(
            rs, user_message=user_message, depth=depth, emit=emit,
            config=run_config, chat_mode=_chat_mode)

        # Stall ladder / badge watch / overthinking markers / window fill:
        # thresholds parsed in run_setup, state via RunState defaults
        # (rationale on the fields in runtime/run_state.py).
        # Verifier gate setup (protected-file snapshot + pre-run baseline):
        # _verify_baseline returns the normalized spec (None when off).
        verify_spec = await self._verify_baseline(
            rs, verify, work_root=work_root, ctx=ctx, emit=emit)
        # Goal + progress anchor (fights goal-drift under compaction). The agent
        # keeps its note current via note.set → ctx.set_note; the loop restates
        # goal + note on every turn only when the anchor is enabled (default
        # off — see _build_anchor/_apply_anchor).
        goal_text = user_message if isinstance(user_message, str) else ""
        rs.progress = {"note": ""}
        ctx.set_note = lambda text: rs.progress.__setitem__("note", (text or "")[:4000])
        # Harness todo list (the ToDos side panel). The agent maintains it via
        # the todos tool; the loop owns the state, emits a full-snapshot `todos`
        # event on every change, and appends a persisted rendering after
        # compaction so the current list survives without cache-breaking tails.
        rs._last_todos_emit = [None]             # no-change → no re-emit (audit C1)
        rs._last_reqs_emit = [None]
        # ctx.todos_update is wired to dctx.todos_update below, next to the
        # guard registries (the closure lives on DispatchGateContext now).
        # Deterministic [must] seeding for the requirements gate (/goal
        # criterion, exactness demands): _seed_requirements.
        await self._seed_requirements(rs, st, user_message=user_message,
                                      depth=depth, work_root=work_root,
                                      emit=emit)
        # Anchor/state-file/bounce knobs: parsed in run_setup (the per-turn
        # anchor assembly reads them via st in _turn_anchor).
        state_file_enabled = st.state_file_enabled
        if state_file_enabled:
            # The instruction overlay goes in ONCE at run start as a
            # transcript system note — not folded into the per-turn header:
            # the per-turn injection only exists once the file exists, so a
            # header-only overlay would leave the agent never discovering
            # state.md. The injection header's one-line reminder keeps the
            # pointer alive after compaction takes this note away.
            rs.messages.append({"role": "system",
                                "content": st.state_file_instructions})
        # Salience-aware compaction: results the agent pins via context.pin are
        # protected from stubbing regardless of age (indices are append-stable).
        def _pin_last(reason=""):
            for i in range(len(rs.messages) - 1, -1, -1):
                if rs.messages[i].get("role") == "tool":
                    rs.pinned.add(i)
                    return {"pinned_index": i, "name": rs.messages[i].get("name")}
            return None
        ctx.pin_last = _pin_last
        # #1 no-progress breaker: how many times the verifier failed identically.
        rs.verify_stall = {"sig": None, "count": 0}
        verify_stall_after = st.verify_stall_after
        max_bounces = st.max_bounces
        # Final-answer guards: the bounce chain that runs when the model
        # returns text instead of tool calls, as registered classes — the
        # firing ORDER is load-bearing (see the docstring in
        # runtime/final_guards.py). The loop refreshes gctx.turn/call_think
        # before each pass. agent.max_bounces_per_answer caps the
        # bounce-nudges ONE final answer may earn — counted per answer (a
        # turn with tool calls resets); 0 disables — D010.
        # Last candidate that passed every answer-shape guard (cap/trunc/
        # empty/markup) — the fallback a bounce-capped shape guard returns
        # instead of accepting broken markup — D010.
        # Reset alongside answer_bounces when tool work starts a new answer.
        _last_clean_answer: str | None = None
        # Guard ablation (audit 2026-09-23): eval benchmark variants pass
        # guards_off to drop named rails; default None = every guard active.
        _guards_off = set(guards_off or ())
        repeats = DelegateRepeat.for_request(user_message, focus, _guards_off)
        # Guard registries + dispatch-gate pipeline (incl. ablation):
        # _build_guards; order within each registry is load-bearing.
        gctx, fa_guards, dispatch_gates, pre_turn_guards, post_tool_guards = \
            self._build_guards(
                ctx, rs, st, emit, user_message=user_message, depth=depth,
                eff_model=eff_model, guards_off=_guards_off,
                is_admin=is_admin, admin_only_names=_admin_only_names,
                delegate_available=_delegate_available, brain_gate=brain_gate,
                dispatch_gate=dispatch_gate, share_private=share_private,
                auto_confirm=auto_confirm, run_id=run_id,
                confirm_provider=confirm_provider)

        from runtime.plan_gate import maybe_auto_architect
        from runtime.recall import prefetch_recall, raw_recall_query
        try:
            auto_handled = await maybe_auto_architect(
                self, plan_decision, user_message=user_message, depth=depth,
                ctx=ctx, rs=rs, emit=emit,
                confirmation_gate=next(
                    (g for g in dispatch_gates if g.name == "confirmation"), None))
            # An architect-owned answer bypasses the parent's correction loop.
            rs.task.validate &= not auto_handled
            await prefetch_recall(
                self, rs, ctx,
                query=raw_recall_query(_ro.get("recall_query"), user_message),
                collection=_ro.get("recall_collection"), depth=depth,
                disabled_tools=disabled_tools, emit=emit, emit_cost=emit_cost)
            while not auto_handled:
                rs.budget.tick()
                await _deliver_finished_jobs(ctx, rs, emit)
                # In-place transcript compaction (opt-in, cadence-gated to
                # amortize the prompt-cache break): _maybe_compact.
                await self._maybe_compact(rs, st, emit)
                await _apply_pre_turn_guards(rs, pre_turn_guards, emit, research_notes)
                _turn_tools = [] if rs.wrap_up else (focus or rs.tools_schema)
                focus = []
                _turn_tools = ResearchRecoveryGate.schemas(repeats.schemas(_turn_tools), rs)
                _turn_tools = tool_focus.presented(_turn_tools, eval_privacy.current())
                if research_notes:
                    _turn_tools = research_notes.turn_tools(_turn_tools, rs.discovery, rs=rs)
                # Persist the budget note so the next request is a strict
                # append-only extension of this prompt (hybrid prefix caches
                # cannot reuse a snapshot whose ephemeral tail disappeared).
                self._append_budget_note(rs, st.anchor_budget)
                # Working anchor for THIS call only (never stored): state file
                # and optional legacy todo re-injection, placement config-gated.
                _anchor, _anchor_mode = await self._turn_anchor(
                    rs, st, work_root=work_root, goal_text=goal_text)
                call_messages = self._apply_anchor(rs.messages, _anchor, _anchor_mode)
                call_messages, call_think, call_sampling = self._prepare_thinking(
                    rs, call_messages, think, eff_sampling, research_notes, depth)
                automatic = research_notes and research_notes.automatic_action(rs, _turn_tools)
                if automatic:
                    name, arguments, event, reason = automatic
                    # This iteration belongs to the harness. Use the same dispatch,
                    # privacy checks and tool transcript as a model-requested call.
                    tool_calls = [{"id": "call_" + uuid.uuid4().hex, "type": "function",
                                   "function": {"name": name,
                                                "arguments": json.dumps(arguments)}}]
                    msg: dict = {"role": "assistant", "content": None, "tool_calls": tool_calls}
                    rs.messages.append(msg)
                    await emit(event, rs.budget.iterations,
                               {"tool": name, "call_id": tool_calls[0]["id"], "reason": reason})
                else:
                    turn, msg, tool_calls = await self._run_model_turn(
                        rs, call_messages, _turn_tools, call_think,
                        emit, emit_token, emit_cost,
                        model=eff_model, sampling=call_sampling, stream=stream)

                await _trace_queries(rs, ctx, tool_calls, automatic, emit)
                if _wrap_up_rejected(rs, msg, tool_calls):
                    if rs.status == "ok":
                        continue
                    break

                # ---- Termination: no tool calls = final answer ----
                if not tool_calls:
                    # Final-answer guards (audit P2 step 2): the bounce chain
                    # as registered classes, applied by apply_final_guards in
                    # runtime/final_guards.py — firing ORDER IS LOAD-BEARING.
                    answer = msg.get("content") or ""
                    if research_notes and research_notes.exhausted(rs, answer, turn):
                        break
                    if research_notes and (issue := research_notes.retry(rs, answer)):
                        rs.messages.append({"role": "user", "content": issue})
                        await emit("guard_fired", rs.budget.iterations,
                                   {"name": "research_evidence", "phase": "final_answer",
                                    "turn": rs.budget.iterations})
                        continue
                    _fa_nudged, _last_clean_answer = await apply_final_guards(
                        fa_guards, gctx, rs, answer, turn=turn,
                        call_think=call_think, max_bounces=max_bounces,
                        run_id=run_id, emit=emit, guards_off=_guards_off,
                        last_clean=_last_clean_answer)
                    if _fa_nudged:
                        continue
                    # Verifier gate: a text answer isn't "done" for a run that has a
                    # `verify` check — the check must pass. On failure, feed the report
                    # back and keep working (bounded by max_checks and the budget).
                    # NOT a one-shot bounce (bounded retry + its own stall
                    # breaker + break semantics), so it deliberately stays
                    # inline rather than joining the guard registry.
                    # An empty length-capped turn is not an answer candidate:
                    # never charge the verifier for a turn with no claim in it.
                    if _needs_verification(verify_spec, rs.verify_state, answer, turn):
                        _hook = verify_spec.get("hook")
                        if _hook is not None:
                            # Hook form (eval checker): the caller's own check
                            # grades the candidate answer/run state — a failing
                            # check vetoes "done" exactly like a red command.
                            ok, report = await _hook(rs.final_answer)
                        else:
                            ok, report = await self._verify(verify_spec, rs.verify_state, ctx, work_root)
                        rs.verify_state["attempts"] += 1
                        await emit("verify", rs.budget.iterations,
                                   {"ok": ok, "attempt": rs.verify_state["attempts"],
                                    "command": verify_spec["command"], "report": report[:1500]})
                        if ok:
                            rs.verify_state["passed"] = True
                            break
                        # The run-level check supersedes any specialist verdict.
                        rs.delegate_verified = False
                        rs.verify_state["failure"] = report
                        # #1 no-progress breaker: the same failure recurring means
                        # the agent isn't converging — stop early rather than burn
                        # the remaining checks/budget spinning on it.
                        sig = _verify_sig(report)
                        if sig == rs.verify_stall["sig"]:
                            rs.verify_stall["count"] += 1
                        else:
                            rs.verify_stall["sig"], rs.verify_stall["count"] = sig, 1
                        stuck = rs.verify_stall["count"] >= verify_stall_after
                        if stuck or rs.verify_state["attempts"] >= verify_spec["max_checks"]:
                            _mark_verifier_giveup(rs, verify_spec["command"], stuck)
                            await emit("verify_giveup", rs.budget.iterations,
                                       {"stuck": stuck, "attempts": rs.verify_state["attempts"]})
                            break
                        rs.messages.append({"role": "user", "content":
                            "The task is NOT complete. This verifier failure overrides "
                            "earlier successful checks. Diagnose and repair the cause before "
                            "finishing. Preserve the supplied tests and checker. If a test "
                            "you wrote is broken, fix it without weakening its assertions."
                            "\n\n" + report})
                        continue
                    _mark_empty_cap_unverified(rs, verify_spec, answer, turn)
                    break

                # ---- Execute tools ----
                # A turn WITH tool calls ends the current final-answer
                # sequence: the bounce cap counts per ANSWER (audit item 7),
                # not per run — work between two finish attempts starts a
                # new count (and a new well-formed fallback candidate).
                rs.answer_bounces = 0
                _reset_answer_guards(fa_guards)
                _last_clean_answer = None
                # Gating (allowlist, parse, loop-guard, privacy, confirmation) is
                # ALWAYS sequential and stateful; only execution may be parallelized
                # (opt-in: runtime.parallel_tools.enabled). We first resolve each call
                # to either a precomputed result (rejected/declined) or an approved
                # (name,args) to run, then execute, then emit/append in the ORIGINAL
                # order so the transcript, trajectory and privacy taint stay consistent.
                # Expose the taint state on ctx so cloud-reaching TOOLS (council.
                # debate, eval.compare — see runtime/cloud_gate.py) can apply the
                # same privacy rule the loop applies to llm.call below.
                ctx.private_taint = bool(rs.private_taint)
                readers = getattr(research_notes, "readers", None)
                plans = await _gate_calls(tool_calls, dispatch_gates, rs, summarize=bool(readers))
                await self._execute_approved(plans, eff_parallel, ctx, repeats)
                _mark_query_matches(rs, plans, automatic)

                # Emit + record + append — original tool-call order preserved
                # (runtime/loop.py AgentRuntime._record_tool_results, audit #1
                # phase 2). Returns the mutation generation from before this
                # batch for the stall bookkeeping below.
                _mg_before = await self._record_tool_results(
                    plans, rs, emit, emit_cost, post_tool_guards,
                    work_root=work_root)
                if readers:
                    await self._read_sources(
                        readers, plans, rs, ctx, eff_model, dispatch_gates, repeats,
                        emit, emit_cost, post_tool_guards, work_root)
                _observe_research(rs, plans, research_notes)
                _stale_evidence = rs.task.observe(plans, rs.budget.iterations)
                # Stall ladder bookkeeping: a turn that bumped the mutation
                # generation made progress (reset); a turn of ONLY ACTIVE
                # job polls is waiting on work (neutral); anything else —
                # reads, searches, errors, rejections, terminal polls — is a no-progress
                # turn and moves the ladder closer to its next rung.
                # Exception: product-free turns (todo/pin/badge fiddling or
                # verify-only code.check streaks) bump the mutation generation
                # but produce no work product, so they count as no-progress
                # like any read — D013.
                if stall_enabled and stall_after:
                    _no_product = bool(plans) and all(
                        p["name"] in _NO_PRODUCT_TOOLS for p in plans)
                    # No-change turns: every call was a terminal poll or an
                    # identical twin of an earlier success. Active job polls
                    # stay neutral; a terminal result has no work left to wait
                    # for, so repeating it must advance the stall ladder.
                    _no_change = bool(plans) and all(
                        p.get("repeat_ok") or p.get("terminal_poll")
                        for p in plans)
                    # Fresh-diagnostic turns: a code.check-ONLY turn whose
                    # every call is NEW — args not a repeat of an earlier
                    # call AND the result different from the immediately
                    # previous check result — is diagnostic progress the
                    # mutation generation can't see. NEUTRAL: it neither
                    # advances nor resets the ladder — D015. Identical-repeat
                    # check turns still count as no-progress.
                    _fresh_diag = False
                    if plans and all(p["name"] == "code.check" for p in plans):
                        # …but the FIRST check turn of a run is never
                        # "fresh" — there is no previous result to differ
                        # from, and an identical-run streak must keep its
                        # old counting (D015's original case).
                        _prev = rs.last_check_sig
                        _fresh_diag = _prev is not None
                        _last = None
                        for p in plans:
                            _r = p.get("result")
                            _s = (_r.to_model_message()[:4000]
                                  if _r is not None and _r.status == "ok"
                                  else None)
                            if (_s is None or p.get("repeat_ok")
                                    or (_prev is not None and _s == _prev)):
                                _fresh_diag = False
                            else:
                                _prev = _s
                            if _s is not None:
                                _last = _s
                        if _last is not None:
                            rs.last_check_sig = _last
                    # Fresh-research turns: a turn of ONLY web/arxiv/browser
                    # calls — all ok, none an identical-args repeat — is
                    # research progress the mutation generation can't see
                    # either: reading fresh pages IS the work on research
                    # tasks. NEUTRAL, same as fresh diagnostics — D016.
                    # Identical repeats (repeat_ok) and failed fetches still
                    # count as no-progress; near-dup rewordings keep their
                    # own guard's nudge.
                    _fresh_research = bool(plans) and all(
                        p["name"].startswith(("web.", "arxiv.", "browser."))
                        and not p.get("repeat_ok")
                        and p.get("result") is not None
                        and p["result"].status == "ok"
                        for p in plans)
                    if research_notes and research_notes.progress.reset_stall(rs):
                        pass  # New evidence counts even in a mixed batch.
                    elif rs.mutation_gen > _mg_before and not _no_product \
                            and not _no_change:
                        rs.stall_turns = 0
                        # Real progress (the ladder's own reset signal) also
                        # disarms the stall hard-stop — typically a successful
                        # specialist.delegate, the one escape hatch that works
                        # the problem while the stop is armed.
                        rs.stall_hard_stop = False
                    elif ((_fresh_diag or _fresh_research) and not _stale_evidence
                          and not (research_notes and research_notes.search_stalled)):
                        pass            # neutral: fresh diagnostics/research
                    elif not (plans and all(
                            p["name"] in self._poll_safe
                            and not p.get("terminal_poll") for p in plans)):
                        rs.stall_turns += 1

        except asyncio.CancelledError:
            # Cancelled via the web /cancel endpoint (or task cancellation). Note:
            # detached job.* processes keep running by design — only the agent
            # loop stops. Swallow to produce a clean finish + final event.
            rs.status = "cancelled"
            rs.error_msg = "run cancelled"
            rs.final_answer = f"[Run cancelled]\nWork so far: {rs.final_answer or '(none)'}"
            log.info("Run %s cancelled", run_id)
        except BudgetExceeded as e:
            rs.status = "budget_exceeded"
            rs.error_msg = f"{e.reason}: {e.details}"
            log.warning("Budget exceeded: %s", rs.error_msg)
            rs.final_answer = (
                f"[Run terminated: {e.reason}]\n"
                f"Partial result based on work so far: {rs.final_answer or '(no answer produced yet)'}"
            )
            if e.reason == "max_iterations" and final_synthesis_on:
                _syn = await self._final_synthesis(
                    rs, model=eff_model, sampling=eff_sampling, think=think)
                if _syn:
                    rs.final_answer = _syn
                    await emit("progress", rs.budget.iterations, {
                        "label": "iteration budget exhausted — final answer "
                                 "synthesized from the work so far",
                        "type": "guard"})
        except ModelTurnStalled as e:
            # The brain hung (no streamed output within budgets.stall_s) or a turn
            # ran past orchestrator.turn_timeout_s — end gracefully like
            # budget_exceeded: partial work and trajectory stay usable.
            rs.status = "stalled"
            rs.error_msg = str(e)
            log.warning("Run %s stalled: %s", run_id, e)
            rs.final_answer = (
                f"[Run terminated: model stalled]\n"
                f"Partial result based on work so far: {rs.final_answer or '(no answer produced yet)'}"
            )
        except Exception as e:
            await self._handle_run_exception(
                rs, st, e, run_id=run_id, model=eff_model,
                sampling=eff_sampling, think=think, emit=emit)

        if research_notes:
            research_notes.finish(rs)
        return await self._finish_run(
            rs, run_id=run_id, emit=emit, verify_spec=verify_spec,
            ctx_tokens=ctx_tokens, run_tmp_obj=_run_tmp_obj, owner=owner)

    @staticmethod
    def _prepare_thinking(rs, messages, think, sampling, research_notes, depth):
        call_think = think and not rs.think_off_next and not rs.think_off_run
        recovery = False
        if research_notes:
            messages, recovery, sampling = research_notes.prepare(rs, messages, think, sampling)
        if rs.strategy:
            messages = rs.strategy.prepare(rs, messages)
        if research_notes and getattr(research_notes, "readers", None):
            messages = research_notes.readers.annotate(messages, rs)
        if depth == 0 and (state := eval_integrity.ACTIVE.get()):
            if rs.wrap_up:
                state.limit("tools_disabled_for_wrap_up", rs.budget.iterations)
            if recovery:
                state.limit("bounded_thinking_recovery", rs.budget.iterations)
        rs.think_off_next = False
        return messages, call_think or recovery, sampling

    async def _run_model_turn(self, rs, call_messages, turn_tools,
                                call_think, emit, emit_token, emit_cost,
                                *, model, sampling, stream):
        """One model turn: prefill signal, call (streaming or not),
        think-strip, model_turn telemetry, usage accounting, the
        malformed-assistant guard, transcript append. Returns
        (message, tool_calls)."""
        # Signal that the model call is starting — the UI shows a prefill
        # indicator so long prompts don't look hung.
        await emit("model_start", rs.budget.iterations,
                   {"model": model, "stream": stream, **rs.research_telemetry})
        if stream:
            turn = await self._model_turn_streaming(
                call_messages, turn_tools,
                lambda t, scope="brain": emit_token(t, scope, model),
                model=model, think=call_think, sampling=sampling)
        else:
            turn = await self._model_turn(call_messages, turn_tools,
                                          model=model, think=call_think,
                                          sampling=sampling)
        # Strip any <think>…</think> from the answer text before it reaches
        # the user, history, or the trace. (Streaming already routes think
        # to the "reasoning" scope and keeps content clean; this also covers
        # the non-streaming CLI path, where content arrives whole.)
        _m = turn.get("message") or {"role": "assistant", "content": None}
        had_content = bool((_m.get("content") or "").strip())
        if _m.get("content"):
            _m["content"] = _strip_think(
                _m["content"], think_family_for(self.config, model)) or None
            # Overthinking signal: count hesitation markers in the
            # brain's own content (never tool results).
            rs.overthinking_markers += len(_OVERTHINK_RE.findall(_m["content"] or ""))
        usage = turn.get("usage", {})
        # Cache telemetry (docs/harness-lessons.md #4a): the ratio of prompt
        # tokens served from the server-side prefix cache, plus the turn's
        # wall-clock timings (ttft_s only exists on the streaming path).
        _ptd = usage.get("prompt_tokens_details")
        _cached = (int(_ptd.get("cached_tokens") or 0)
                   if isinstance(_ptd, dict) else 0)
        _prompt = int(usage.get("prompt_tokens") or 0)
        await emit("model_turn", rs.budget.iterations, {
            "model": model,
            "served_model": turn.get("served_model") or "",
            "usage": usage,
            "cache_hit_ratio": (round(_cached / _prompt, 3)
                                if _prompt else None),
            "ttft_s": turn.get("ttft_s"),
            "turn_s": turn.get("turn_s"),
            "tool_calls": [
                {"name": _tc_function(tc).get("name"),
                 "args": _tc_function(tc).get("arguments")}
                for tc in (_m.get("tool_calls") or [])
            ],
            "content": _m.get("content") or "",
            "content_len": len(_m.get("content") or ""),
            "finish_reason": turn.get("finish_reason"),
            **({"empty_response": _empty_response(turn, had_content)}
               if not (_m.get("content") or "").strip() and not _m.get("tool_calls") else {}),
        })

        # Track the live window fill for the context-pressure guard.
        # (prompt_tokens counts THIS turn's prompt; the budget counters
        # accumulate spend across turns and can't measure the window.)
        rs.last_prompt_tokens = _prompt or rs.last_prompt_tokens
        if not rs.first_prompt_tokens:
            rs.first_prompt_tokens = _prompt
        _cost_before = rs.budget.cost_usd
        rs.budget.add_usage(
            model,
            prompt=usage.get("prompt_tokens", 0),
            completion=usage.get("completion_tokens", 0),
            cached=_cached,
            cost_table=self.cost_table,
        )
        await emit_cost(model, rs.budget.cost_usd - _cost_before)

        msg = _m
        # Never replay an assistant message with NEITHER content nor
        # tool_calls: a reasoning-only turn cut at the token cap comes
        # back content=None, and re-sending it makes llama.cpp/LiteLLM
        # 400 the next request — D018.
        if msg.get("content") is None and not msg.get("tool_calls"):
            msg = {**msg, "content": ""}
        tool_calls = msg.get("tool_calls") or []
        rs.messages.append(_sanitize_assistant_msg(msg))
        return turn, msg, tool_calls

    async def _maybe_compact(self, rs, st, emit) -> None:
        """Shrink old, large tool results in place (opt-in via
        runtime.compaction.enabled). Each pass that stubs a message breaks
        the prompt-cache prefix at that point, so the pass runs only every
        compaction.every iterations (default 1) — one re-prefill then
        amortizes several stubs instead of one per turn."""
        if st.compaction_every > 1 and rs.budget.iterations % st.compaction_every:
            return
        stats = _compact_messages_detailed(rs.messages, st.compaction, rs.pinned)
        if stats["compacted"]:
            rs.task.compacted = True
            await emit("compaction", rs.budget.iterations, stats)
            if (st.todos_reinject == "compaction"
                    and (rs.todo_list.items or rs.todo_list.requirements)):
                # The tool transcript already carries ordinary todo updates.
                # Restore the current list only when compaction may have
                # removed those updates, and persist the note so later turns
                # remain append-only.
                note = self._build_todos_anchor(rs.todo_list.render())
                if note is not None:
                    rs.messages.append(note)

    def _append_budget_note(self, rs, enabled: bool) -> None:
        """Persist this turn's budget note when enabled; later prompts then
        extend the earlier token stream instead of replacing an ephemeral tail."""
        if enabled:
            rs.messages.append(self._build_budget_anchor(rs.budget))

    async def _turn_anchor(self, rs, st, *, work_root, goal_text):
        """Assemble this turn's volatile prompt tail (never stored in
        rs.messages): state-file anchor and optional legacy todos re-injection.
        Placement comes from the RunSettings anchor fields.
        Returns (anchor_message | None, effective_mode)."""
        anchor_mode = st.anchor_mode
        todos_reinject = st.todos_reinject
        state_file_enabled = st.state_file_enabled
        state_max_chars = st.state_max_chars
        # Working anchor for THIS call only (never stored). Placement is
        # config-gated (default off) so a strict chat template isn't broken.
        _state_anchor = (self._build_state_anchor(
            # Off the event loop (audit #28 D8): the read is
            # tail-bounded, but even a bounded stat+read every
            # turn doesn't belong inline in async turn code.
            *(await asyncio.to_thread(self._read_state_file,
                                      work_root, state_max_chars)))
            if state_file_enabled else None)
        _anchor = self._build_anchor(
            goal_text, rs.progress["note"],
            rs.todo_list.render() if todos_reinject != "compaction" else "",
            state=(_state_anchor if anchor_mode != "off" else None))
        _anchor_mode = anchor_mode
        if (anchor_mode == "off"
                and (rs.todo_list.items or rs.todo_list.requirements)
                and todos_reinject not in ("off", "compaction")):
            # Anchor off, but a live todo list should still survive
            # compaction: re-inject it alone at the configured
            # placement (agent.anchor.todos_reinject, audit T1).
            _anchor = self._build_todos_anchor(rs.todo_list.render(),
                                               state=_state_anchor)
            _anchor_mode = todos_reinject
        elif (_anchor is None
                and (rs.todo_list.items or rs.todo_list.requirements)
                and todos_reinject not in ("off", "compaction")):
            # Anchor ON but no goal anchor (empty goal): the list still
            # gets its re-injection, at the anchor's placement (audit T2).
            _anchor = self._build_todos_anchor(rs.todo_list.render(),
                                               state=_state_anchor)
        if _state_anchor is not None and _anchor_mode == "off":
            # Anchor off and no todos re-injection to ride: the state
            # file still gets its standalone slot at the trailing
            # position (the same slot the todos re-injection uses) —
            # the volatile content goes last so mid-prompt edits don't
            # re-prefill the transcript (llama.cpp prefix cache).
            _anchor = _state_anchor
            _anchor_mode = "trailing"
        elif _anchor is None and _state_anchor is not None:
            # Anchor ON but empty goal and no todos: the state file
            # rides alone at the anchor's placement.
            _anchor = _state_anchor
        return _anchor, _anchor_mode

    @staticmethod
    async def _close_format_requirement(rs, emit):
        """Only the actual validated final answer can retire the generated seed."""
        seed = rs.task.format_requirement
        todos = rs.todo_list
        if seed in todos.requirements and seed not in todos.req_checks and (rs.final_answer or "").strip():
            todos.requirements.remove(seed)
            await emit("todos", rs.budget.iterations, {
                "items": todos.snapshot(), "requirements": list(todos.requirements),
                "req_checks": {t: dict(c) for t, c in todos.req_checks.items()}})

    async def _finish_run(self, rs, *, run_id, emit, verify_spec,
                          ctx_tokens, run_tmp_obj, owner=None) -> dict:
        """Terminal bookkeeping + the result dict — runs on EVERY exit path
        (ok / error / cancelled / budget), after the except clauses have set
        rs.status/final_answer."""
        _enforce_verifier_veto(rs)
        if rs.status == "ok" and rs.task.validate:
            issue = rs.task.spec.violation(rs.final_answer or "")
            if issue:
                rs.status = "unverified"
                rs.error_msg = issue
                await emit("output_validation", rs.budget.iterations,
                           {"issue": issue, "retry": False})
            elif rs.task.format_requirement:
                await self._close_format_requirement(rs, emit)
        summary = rs.budget.summary()
        traj_str = _format_trajectory(rs.trajectory)
        # Open [must] items at the finish (requirements list + todos) — the
        # /goal supervisor reads the DONE WHEN entry as a free "not done"
        # signal instead of relying on the post-hoc judge call alone. Ledger
        # (harness lessons §3): done-but-unverified checked [must]s count too.
        open_must = rs.todo_list.open_must(
            checks_enabled=bool((self.config.get("agent") or {})
                                .get("ledger_checks", True)))
        if rs.subcall_server is not None:
            try:
                await rs.subcall_server.close()
            except Exception:
                log.exception("subcall server close failed (continuing)")
        self.trace.finish_run(run_id, rs.status, rs.final_answer, rs.error_msg, summary)
        # Plugin run-end hook (runtime/hooks.py "on_run_end"): per-run
        # cleanup that must not depend on the model remembering (the h5i
        # plugin closes the run's browser session here). Fires on EVERY
        # terminal path (ok/error/cancelled/budget) — this block is shared.
        # fire() is SYNC and handlers run subprocesses (h5i browser close),
        # so it goes through to_thread — D019.
        from runtime import hooks as _hooks
        await asyncio.to_thread(
            _hooks.fire, "on_run_end", {"request_id": run_id, "owner": owner,
                                        "status": rs.status,
                                        "tools": list(rs.tools_used),
                                        "config": self.config})
        if run_tmp_obj is not None:
            run_tmp_obj.cleanup()    # discard ephemeral per-run scratch (CLI fallback)
        await emit("run_finish", rs.budget.iterations, {
            **({"strategy": rs.strategy.finish(rs)} if rs.strategy else {}),
            "status": rs.status, "answer": rs.final_answer,
            "error": rs.error_msg or None, "budget": summary,
            "trajectory": traj_str,
            "guard_rejections": rs.guard_rejections,
            "overthinking_markers": rs.overthinking_markers,
            "prompt_tokens": rs.first_prompt_tokens,
            "context_tokens": ctx_tokens or None,
            "open_must": open_must,
        })

        return {
            "run_id": run_id,
            "status": rs.status,
            "answer": rs.final_answer,
            "error": rs.error_msg or None,
            "budget": summary,
            "trajectory": traj_str,
            "guard_rejections": rs.guard_rejections,
            "overthinking_markers": rs.overthinking_markers,
            "open_must": open_must,
            "verified": (None if verify_spec is None else rs.verify_state["passed"]),
            "verify_command": (verify_spec["command"] if verify_spec else None),
            # Protected files the tamper guard caught changed-undeclared
            # (None otherwise) — the delegate tool turns this into the
            # allow_test_edits remedy for the calling brain.
            "verify_tampered": rs.verify_state.get("tampered") or None,
            "files_changed": sorted(rs.files_touched),
            "tools_used": rs.tools_used,
            "private_tainted": bool(rs.private_taint),
            **rs.research_handoff,
        }


    async def _arm_delegate_gates(self, rs, *, user_message, depth,
                                  emit, config,
                                  chat_mode: bool = False) -> bool:
        """Arm the delegate/stuck/strength gates; returns whether the
        delegate route exists at all (allowlist + registration check —
        NOT a live-route check; single-model installs stay ungated).

        rs.delegate_ok: available means permitted by this run's allowlist,
        actually registered, AND routing somewhere stronger than the
        default brain (configured coder alias or a live or swappable coding-strength
        specialist — the rule specialist.delegate itself applies) — without
        a real route the gate stays silent, so single-model installs are
        never forced into pointless same-model child spawns.
        """
        if chat_mode:
            return False
        if ((rs.allowed is None or not _DELEGATE_TOOLS.isdisjoint(rs.allowed))
                and any(self.registry.get(t) is not None
                        for t in _DELEGATE_TOOLS)):
            _dcfg = ((config.get("tools") or {}).get("code")
                     or {}).get("delegate") or {}
            if _dcfg.get("model"):
                rs.delegate_ok = True
            else:
                try:
                    # Match specialist.delegate even when every GPU is occupied
                    # by the brain. A cold specialist is still a valid route.
                    from tools.model.catalog import strength_route
                    rs.delegate_ok = bool(await strength_route(config, "coding"))
                except Exception:
                    rs.delegate_ok = False
        delegate_available = ((rs.allowed is None
                               or not _DELEGATE_TOOLS.isdisjoint(rs.allowed))
                              and any(self.registry.get(t) is not None
                                      for t in _DELEGATE_TOOLS))
        # Strength gate — the enforce-mode companion to the routing nudge
        # (the nudge alone doesn't move a small MoE — D020). When the
        # request matches strength keywords for a tag
        # with a live OR swappable route (strength_route plan), inline
        # implementation tools are REJECTED until the first specialist.delegate
        # call (which disarms both gates and performs the swap if needed).
        # Never fires without a route — same rule as the delegate gate.
        _sg = (config.get("agent") or {}).get("strength_gate") or {}
        if (bool(_sg.get("enabled", True)) and depth == 0
                and delegate_available
                and isinstance(user_message, str)):
            _rn = ((config.get("tool_selection") or {})
                   .get("routing_nudge") or {})
            _skws = _rn.get("strength_keywords") or _DEFAULT_STRENGTH_KEYWORDS
            _umsg = user_message.lower()
            for _tag, _kws in _skws.items():
                _tag = str(_tag)
                if _tag == "coding" or not any(
                        _strength_kw_hit(str(k).lower(), _umsg)
                        for k in (_kws or [])):
                    continue
                try:
                    from tools.model.catalog import strength_route as _sr
                    _plan = await _sr(config, _tag)
                except Exception:
                    _plan = {}
                if _plan:
                    rs.strength_gate = (_tag, str(_plan.get("alias")),
                                     str(_plan.get("mode")))
                    await emit("strength_gate", 0,
                               {"tag": _tag, "mode": _plan.get("mode"),
                                "alias": _plan.get("alias"),
                                "preset": _plan.get("preset")})
                break                       # first matching tag decides
        return delegate_available

    async def _verify_baseline(self, rs, verify, *, work_root, ctx, emit):
        """Verifier gate (opt-in) setup. A run with a `verify` check isn't
        "done" when the model stops — the check must pass first. Snapshot
        the protected test/check files now so we can detect the agent
        editing them to force a green, and capture the check's state BEFORE
        the agent starts: a final failure identical to this baseline counts
        as "not worse" in _verify — the agent is never sent chasing (or
        blamed for) red that was already there, and can't "fix" it by
        rewriting tests (the tamper guard above still applies)."""
        verify_spec = self._normalize_verify(verify)
        rs.verify_state = {"attempts": 0, "passed": False,
                        "active": verify_spec is not None,
                        "baseline": (self._snapshot_protected(work_root, verify_spec["protect"])
                                     if verify_spec and verify_spec["protect"] else {})}
        if verify_spec is not None and verify_spec.get("hook") is None \
                and verify_spec.get("expected_exit", 0) == 0:
            # Only the expected-zero contract accepts an identical pre-existing
            # failure as "not worse". Expected-red phases need no pre-run.
            try:
                _pre_code, _pre_out = await self._run_verify_command(
                    verify_spec["command"],
                    Path(work_root) if work_root else Path("."),
                    verify_spec["timeout_s"], ctx)
                rs.verify_state["pre"] = {"code": _pre_code,
                                       "sig": _verify_sig(_pre_out)}
                if _pre_code != 0:
                    await emit("progress", rs.budget.iterations, {
                        "label": "verify baseline: check already fails "
                                 "(pre-existing) — 'not worse' will pass",
                        "type": "verify"})
            except Exception:
                log.exception("verify baseline pre-run failed (continuing without)")
        return verify_spec

    async def _seed_requirements(self, rs, st, *, user_message, depth,
                                 work_root, emit) -> None:
        """Deterministic [must] seeding for the requirements gate.

        /goal: the "done when" criterion is an explicit requirement of every
        supervised turn — seeded harness-side (no model cooperation needed)
        so the requirements gate makes the model verify against it before
        finishing. One-shot bounce per turn; the goal supervisor's own
        completion check stays the verdict. Ledger (harness lessons §3): a
        goal iteration first REHYDRATES the plan its predecessors wrote
        through to ledger.json (same workspace, same criterion), and the
        DONE WHEN entry is ensured, not wholesale-replaced — the historical
        replace predates the ledger and would clobber the hydrated plan.

        Explicit accuracy demand in the user message ("this needs to be
        exact", "don't guess"): seed a verification [must] the same way —
        the requirements bounce then forces a verification pass before the
        final answer instead of a single-sample guess — D021.
        """
        from runtime.chat_mode import is_chat_mode as _is_chat_mode
        if _is_chat_mode(st.run_overrides):
            return
        rs.task.enabled = depth == 0 and bool(st.agent_cfg.get("task_state", True))
        if rs.task.enabled and isinstance(user_message, str):
            rs.task.bounds = required_bounds(user_message)
        if depth == 0 and st.output_spec_gate and isinstance(user_message, str):
            rs.task.spec = OutputSpec.parse(user_message, public_research=bool(eval_privacy.current()))
        _goal_criterion = (st.run_overrides.get("goal") or {}).get("criterion")
        if _goal_criterion:
            rs.ledger_goal = str(_goal_criterion)
            hydrated = rs.todo_list.load_ledger(work_root, rs.ledger_goal)
            rs.todo_list.ensure_requirement(
                f"[must] DONE WHEN: {rs.ledger_goal[:180]}")
            reqs = list(rs.todo_list.requirements)
            if hydrated or reqs != rs._last_reqs_emit[0]:
                rs._last_todos_emit[0] = rs.todo_list.snapshot()
                rs._last_reqs_emit[0] = reqs
                await emit("todos", rs.budget.iterations,
                           {"items": rs.todo_list.snapshot(),
                            "requirements": reqs,
                            "req_checks": {t: c.get("verified") for t, c in
                                           rs.todo_list.req_checks.items()}})
        elif depth == 0 and isinstance(user_message, str):
            seeded = False
            if st.exactness_gate and any(
                k in user_message.lower() for k in st.exactness_keywords
            ):
                _has_council = (rs.allowed is None or "council.vote" in rs.allowed) \
                    and self.registry.get("council.vote") is not None
                _how = ("council.vote self-consistency FIRST; an independent "
                        "recompute may follow as an additional check"
                        if _has_council else "an independent recompute")
                rs.todo_list.ensure_requirement(
                    f"[must] Exactness demanded: verify the answer before "
                    f"finalizing — {_how}, not a single guess; then clear "
                    f"via todos(requirements=[...])")
                seeded = True
            if st.output_spec_gate:
                spec_req = format_output_spec_requirement(user_message)
                if spec_req:
                    from .run_setup import mechanical_format
                    if mechanical_format(user_message, rs.task.spec):
                        spec_req = "[must] Output format (automatic validation): " + ", ".join(
                            rs.task.spec.labels())
                        rs.task.format_requirement = spec_req
                    # Concrete domain-neutral OK/NOT examples stay inline on
                    # the Turn-0 [must] requirement (length < MAX_REQ = 400).
                    rs.todo_list.ensure_requirement(spec_req)
                    seeded = True
            if seeded:
                rs._last_reqs_emit[0] = list(rs.todo_list.requirements)
                await emit("todos", rs.budget.iterations,
                           {"items": [],
                            "requirements": list(rs.todo_list.requirements)})
        if (st.todos_reinject == "compaction"
                and (rs.todo_list.items or rs.todo_list.requirements)):
            # Turn-0 seeds are not in any tool transcript yet. Persist them now
            # so exactness demands and hydrated goal ledgers are visible on the
            # first turn without reintroducing a cache-breaking ephemeral tail.
            note = self._build_todos_anchor(rs.todo_list.render())
            if note is not None:
                rs.messages.append(note)

    def _build_guards(self, ctx, rs, st, emit, *, user_message, depth,
                      eff_model, guards_off, is_admin, admin_only_names,
                      delegate_available, brain_gate, dispatch_gate,
                      share_private, auto_confirm, run_id, confirm_provider):
        """Instantiate the three guard registries + the dispatch-gate
        pipeline. Firing ORDER within each registry is load-bearing (see
        the docstrings in runtime/final_guards.py / turn_guards.py /
        dispatch_gates.py).

        Guard ablation: eval benchmark variants pass guards_off to drop
        named rails; default None = every guard active — D022. The final
        registry is built COMPLETE and ablation skips only the check: the
        pin_answer hook rides the registry position (legacy pin point
        between requirements and deliverable), so building minus ablated
        names would lose the run's accepted answer with the pin guard
        ablated. Dispatch-gate ablation works the same way via each gate's
        `ablatable` flag.
        """
        gctx = GuardContext(runtime=self, ctx=ctx, cfg=st.agent_cfg,
                            user_message=user_message, depth=depth,
                            eff_model=eff_model)
        _guards_off = guards_off
        jspace_badge_gate_on = st.jspace_badge_gate_on
        rs.task.validate = ("output_validation" not in _guards_off
                            and bool(st.agent_cfg.get("output_validation", True)))
        rs.task.enabled = rs.task.enabled and "task_state" not in _guards_off
        if "jspace_badge_gate" in _guards_off:
            jspace_badge_gate_on = False
        fa_guards = [g(gctx) for g in FINAL_ANSWER_GUARDS]
        # Built AFTER the ablation flip so dctx.jspace_badge_gate_on
        # carries it.
        dctx = DispatchGateContext(
            runtime=self, ctx=ctx, rs=rs, emit=emit,
            user_message=user_message, depth=depth,
            delegate_available=delegate_available,
            auto_delegate_after=st.auto_delegate_after,
            stuck_after=st.stuck_after,
            jspace_badge_gate_on=jspace_badge_gate_on,
            is_admin=is_admin, admin_only_names=admin_only_names,
            guard_max=st.guard_max, hard_block_after=st.hard_block_after,
            stall_hard_stop_on=st.stall_hard_stop_on,
            dispatch_gate=dispatch_gate,
            delegate_after=st.delegate_after,
            delegate_enforce=st.delegate_enforce,
            delegate_escalate=st.delegate_escalate,
            brain_gate=brain_gate,
            fresh_retry_enabled=st.fresh_retry_enabled,
            fresh_retry_after=st.fresh_retry_after,
            near_dup_tools=st.near_dup_tools,
            near_dup_threshold=st.near_dup_threshold,
            share_private=share_private, auto_confirm=auto_confirm,
            run_id=run_id, confirm_provider=confirm_provider)
        dispatch_gates = [g(dctx) for g in DISPATCH_GATES
                          if not (g.ablatable and g.name in _guards_off)]
        ctx.todos_update = dctx.todos_update
        tgctx = TurnGuardContext(
            runtime=self, ctx=ctx, stuck_hit=dctx.stuck_hit,
            user_message=user_message, depth=depth,
            warn_fraction=st.warn_fraction, ctx_tokens=st.context_tokens,
            budget_cfg=st.budget_cfg, agent_cfg=st.agent_cfg,
            lg_cfg=st.lg_cfg,
            stall_enabled=st.stall_enabled, stall_after=st.stall_after,
            stall_hard_stop=st.stall_hard_stop_on,
            fresh_retry_enabled=st.fresh_retry_enabled,
            fresh_retry_after=st.fresh_retry_after,
            delegate_after=st.delegate_after,
            delegate_enforce=st.delegate_enforce)
        pre_turn_guards = [g(tgctx) for g in PRE_TURN_GUARDS
                           if g.name not in _guards_off]
        post_tool_guards = [g(tgctx) for g in POST_TOOL_GUARDS
                            if g.name not in _guards_off]
        return gctx, fa_guards, dispatch_gates, pre_turn_guards, post_tool_guards

    async def _assemble_messages(self, rs, st, *, user_message, history,
                                 images, depth, extra_system, work_root,
                                 run_tmp, base_system, run_config=None,
                                 reachable_tools: set[str] | None = None,
                                 disabled_tools: set[str] | None = None,
                                 owner: str | None = None) -> None:
        """Build rs.messages: system prompt, replayed history, datetime note,
        user turn (text or image blocks).

        Ordering is prompt-cache-critical: the cacheable prefix (system +
        tools + replayed history) must stay byte-stable; volatile fragments
        (datetime, nudges) ride as trailing system messages right before the
        user turn so only they need a fresh prefill on the next run.
        """
        system_content = await self._system_prompt(
            depth=depth, eff_threshold=st.architect_threshold,
            run_overrides=st.run_overrides, base_system=base_system,
            run_config=run_config, reachable_tools=reachable_tools,
            disabled_tools=disabled_tools, owner=owner)
        rs.messages = [{"role": "system", "content": system_content}]
        # Prior turns (multi-turn memory) go after the system prompt so the
        # cacheable system+tools prefix is undisturbed. Only user/assistant text
        # turns are replayed — not the internal tool-call transcript.
        # Server-side cap: the client replays its WHOLE chat with each message,
        # and every replayed turn is re-sent (re-prefilled) on every model turn
        # of the run — a long chat otherwise grows each run's cost unbounded.
        # orchestrator.max_history_messages bounds it (0 = unlimited).
        history = list(history or [])
        max_hist = st.max_history
        if max_hist > 0 and len(history) > max_hist:
            history = history[-max_hist:]
            # Don't open the replay on a dangling assistant reply.
            while history and history[0].get("role") == "assistant":
                history.pop(0)
        for h in history:
            role = h.get("role")
            if role in ("user", "assistant") and h.get("content"):
                content = h["content"]
                # If a prior assistant turn carried a trajectory note, replay it so
                # a follow-up ("try again", "continue") knows what was already tried.
                if role == "assistant" and h.get("trajectory"):
                    content = f"{content}\n\n[Tools you ran that turn: {h['trajectory']}]"
                rs.messages.append({"role": role, "content": content})
        # Request- and workspace-specific notes trail the replayed history.
        # Keeping them out of messages[0] makes the gate prompt reusable across
        # chats and children; strict system-first templates translate these
        # notes in model_client._system_first_messages.
        if extra_system:
            rs.messages.append({"role": "system", "content": extra_system.strip()})
        from runtime.chat_mode import is_chat_mode as _is_chat_mode
        _skip_ws = (
            not _workspace_tools_reachable(reachable_tools)
            or (_is_chat_mode(st.run_overrides) and not images
                and not (isinstance(user_message, str)
                         and ("[Project:" in user_message
                              or "[Attached files" in user_message))))
        if work_root and not _skip_ws:
            from runtime.paths import HOME as _ORCH_HOME
            rs.messages.append({"role": "system", "content": (
                f"— Your workspace —\nYour files this run live under `{work_root}`. "
                f"For throwaway scripts/temp files use the scratch dir `{run_tmp}` — NOT a "
                "bare `/tmp/...` path (that's outside your workspace and will be rejected). "
                "`fs.*` paths resolve relative to the workspace root — use RELATIVE paths; "
                "absolute paths outside these two roots are rejected. If you need the "
                "project's own source, it's in THIS workspace, not the live "
                f"`{_ORCH_HOME}/…` install tree. `fs.list .` / `fs.find` to orient first. "
                "Python packages: the env manager here is **uv** and venvs usually have "
                "NO pip inside — never call `.venv/bin/pip` (it doesn't exist). For a "
                "project's dependencies use the `code.deps` tool (it drives uv "
                "correctly); for a one-off, `uv pip install --python <venv-python> "
                "<pkg>`. Never install into the orchestrator's own runtime venv."
            )})
        # The per-run datetime rides as its own one-line system message right
        # before the user's turn — NOT in the system prompt — so the volatile
        # fragment sits after the whole cacheable prefix (system + tools +
        # replayed history) and only this line plus the user message needs a
        # fresh prefill on the next run. Trailing system messages are already
        # proven on this template (budget warnings, wrap-up nudges).
        rs.messages.append({"role": "system",
                            "content": self._datetime_note(st.run_overrides)})
        if images and rs.vision_enabled:
            # OpenAI/LiteLLM multimodal: content becomes a list of blocks. The
            # text part stays first; each image rides as an image_url block. The
            # plain string `user_message` is still used for the trace, the
            # run_start event, and tool selection below.
            content_blocks: list[dict] = [{"type": "text", "text": user_message}]
            for url in images:
                content_blocks.append({"type": "image_url", "image_url": {"url": url}})
            rs.messages.append({"role": "user", "content": content_blocks})
        else:
            rs.messages.append({"role": "user", "content": user_message})

    async def _apply_brain_nudges(self, rs, *, user_message, depth,
                                  brain_gate, think, emit,
                                  run_overrides=None, run_config=None,
                                  reachable_tools: set[str] | None = None,
                                  disabled_tools: set[str] | None = None) -> bool:
        """Depth-0 prompt-tail additions + the adaptive-thinking downgrade.

        Returns the (possibly downgraded) think flag.
        """
        # Deterministic routing nudge: the same keyword signal that picked the
        # toolset also flags work that should be ROUTED, not done inline (the
        # recurring eval failure: the brain implements coding/security tasks
        # itself and never calls the specialist). Rides as its own system
        # message right before the user turn — same trick as the datetime
        # note — so the cacheable prefix stays byte-identical. Brain-only:
        # sub-agents get narrowed toolsets and shouldn't be told to delegate.
        # rs.proc_name/proc_checkpoints record the autoloaded procedure (None
        # when none or sub-agent): its checkpoints feed the stall ladder and
        # the final-answer check below.
        from runtime.chat_mode import is_chat_mode as _is_chat_mode
        if _is_chat_mode(run_overrides):
            return think
        if depth == 0:
            _can_delegate = _tool_reachable(
                reachable_tools, "specialist.delegate", disabled_tools)
            _can_spawn = _tool_reachable(
                reachable_tools, "agent.spawn", disabled_tools)
            _can_code_check = _tool_reachable(
                reachable_tools, "code.check", disabled_tools)
            if brain_gate and (_can_delegate or _can_code_check):
                # The standing prompt still names code.run in its verification
                # bullets — one deterministic note maps those to the gated
                # toolset instead of rewriting every bullet per mode.
                rs.messages.insert(-1, {"role": "system", "content": (
                    "Toolset note for this run: code.run/code.execute/"
                    "code.patch are NOT available to you — a coding "
                    "specialist handles implementation. Wherever your "
                    "instructions say code.run, use code.check instead "
                    "(verify-only: no network, 120s cap — tests, linters, "
                    "build checks, small python computations). Building, "
                    "fixing, installing and long dev loops go to "
                    "specialist.delegate.")})
            if _can_delegate or _can_spawn:
                _nudge, _route_meta = await self._routing_nudge(
                    user_message, config=run_config)
                if _route_meta:
                    # Route telemetry: every depth-0 run logs the routing
                    # source (plugin / keyword / none), the tag, confidence and
                    # latency, and what the keyword router WOULD have picked —
                    # the agreement question is answerable from trace.db — D023.
                    await emit("route_decision", 0, _route_meta)
                    if isinstance(_route_meta.get("tag"), str):
                        rs.routed_strength = _route_meta["tag"]
                if _nudge:
                    rs.messages.insert(-1, {"role": "system", "content": _nudge})
            # Trusted attachment/size/diagnosis signals load instructions without
            # waiting for the brain to discover them. No tools are auto-executed.
            from runtime.skill_gate import autoload_payload, initial_skill_choices, render_autoload
            _skill_cfg = (((run_config or self.config).get("agent") or {})
                          .get("skill_autoload") or {})
            if _skill_cfg.get("enabled", True):
                _disabled = (run_overrides or {}).get("disabled_skills") or ()
                _additions = (run_overrides or {}).get("skill_additions") or {}
                _source = (run_overrides or {}).get("recall_query") or ""
                for _name, _trigger in initial_skill_choices(
                        user_message, source_message=_source,
                        document_chars=int(_skill_cfg.get("document_chars", 12000))):
                    if _name in rs.loaded_skills:
                        continue
                    _payload = autoload_payload(
                        self, _name, allowed=rs.allowed,
                        disabled_skills=_disabled, skill_additions=_additions)
                    if _payload is None:
                        continue
                    rs.loaded_skills.add(_name)
                    rs.messages.insert(-1, {"role": "system", "content":
                                            render_autoload(_payload, _trigger)})
                    await emit("skill_autoload", 0, {
                        "skill": _name, "trigger": _trigger})
            # Procedure auto-selector: a request matching a procedure's shape
            # keywords gets that procedure's body just-in-time (same placement
            # as the nudge) instead of relying on the brain to skill.load it —
            # small models rarely do. One load per run, confident matches
            # only, brain-only.
            _proc = await self._procedure_autoload(
                user_message, rs.allowed,
                skill_additions=(run_overrides or {}).get("skill_additions"),
                disabled_skills=(run_overrides or {}).get("disabled_skills"))
            if _proc and _proc[0] not in rs.loaded_skills:
                rs.proc_name, _pbody, rs.proc_checkpoints = _proc
                rs.loaded_skills.add(rs.proc_name)
                rs.messages.insert(-1, {"role": "system", "content": (
                    f"Procedure auto-loaded for this request "
                    f"(skill: {rs.proc_name}) — follow its steps:\n\n{_pbody}")})
                await emit("procedure_autoload", 0, {"skill": rs.proc_name})

        # Adaptive thinking: a run the selector scored "trivial" (short request,
        # no tool keywords — conversational) skips chain-of-thought to save
        # prefill + first-token latency. Only downgrades think=True → False;
        # an explicit think=False upstream (voice, UI toggle) is already off.
        if think and ((run_config or self.config).get("orchestrator") or {}).get("adaptive_thinking"):
            if (rs.selector_diag or {}).get("trivial"):
                think = False
                await emit("progress", 0, {"label": "thinking: off (trivial request)",
                                           "type": "thinking"})
        if think:
            # Reasoning compression only earns its prompt tokens when the
            # model will actually think (voice/trivial runs stay lean). Keep it
            # out of messages[0]: adaptive thinking must not rewrite the prefix.
            from runtime import caveman as _caveman
            _instruction = _caveman.instruction(
                run_config or self.config, "reasoning").strip()
            if _instruction:
                rs.messages.insert(-1, {"role": "system", "content": _instruction})
        return think

    async def _routing_prompt_lines(self, config: dict, *,
                                    can_delegate: bool,
                                    can_spawn: bool) -> str:
        """Render the semi-static specialist slot and strength-tag lines."""
        if not (can_delegate or can_spawn):
            return ""
        _probe_results: list = []
        try:
            from tools.model.catalog import live_slot as _live_slot

            async def _probe(slot=None):
                try:
                    return await (_live_slot(config) if slot is None
                                  else _live_slot(config, slot=slot))
                except Exception:
                    return None

            # Cold probes used to serialize run startup behind four health
            # checks. Each keeps its own failure fallback; task cancellation
            # still propagates through gather normally.
            _probe_results = list(await asyncio.gather(
                _probe("specialist"), _probe("specialist2"),
                _probe("specialist3")))
        except Exception:
            _probe_results = []
        out = ""
        _slot = _probe_results[0] if _probe_results else None
        if can_delegate and _slot:
            _str = ", ".join(_slot.get("strengths") or []) or "unknown"
            out += (f"\n\nSpecialist model: {_slot['serving']} "
                    f"(strengths: {_str})")
        # Strength-tag directory: what each registered tag means and who (if
        # anyone) currently holds it — the brain asks for a capability by tag
        # (agent.spawn strength="..."), the harness routes it mechanically.
        # Same TTL-cached probes as the slot line: semi-static, cacheable.
        try:
            from tools.model.catalog import strength_registry as _sreg
            _reg = _sreg(config) if can_spawn else None
        except Exception:
            _reg = None
        if _reg:
            _live: dict[str, str] = {}
            from tools.model.catalog import ordered_routes
            for _s in ordered_routes(config, [r for r in _probe_results if r]):
                if _s.get("alias"):
                    for _tag in (_s.get("strengths") or []):
                        _live.setdefault(_tag, _s["alias"])
            _parts = []
            for _tag, _desc in _reg.items():
                _holder = _live.get(_tag)
                _parts.append(f"{_tag} = {_desc}"
                              + (f" (live: {_holder})" if _holder
                                 else " (not live)"))
            out += (
                "\n\nStrength tags (route work with agent.spawn "
                "strength=\"<tag>\"; the harness picks the model): "
                + " · ".join(_parts))
        return out

    async def _system_prompt(self, *, depth: int, eff_threshold: int,
                             run_overrides: dict,
                             base_system: str | None = None,
                             run_config: dict | None = None,
                             reachable_tools: set[str] | None = None,
                             disabled_tools: set[str] | None = None,
                             owner: str | None = None) -> str:
        """Assemble the system prompt for a run.

        Everything in here is reusable (base prompt, skill catalog, gate,
        specialist slot, location) so the system prefix — and the tool schemas
        the chat template renders with it — stays byte-identical across runs.
        Workspace, named-skill and datetime notes are appended later by
        _assemble_messages, just before the user turn, so they never rewrite
        this prefix.

        base_system (specialist.delegate's worker mode, agent.worker_prompt):
        replace the full gate prompt with a lean worker prompt — the routing
        doctrine it teaches is the brain's job, never the worker's. Dispatch
        mode (brain_mode: dispatch) does the same for the BRAIN with the lean
        dispatcher prompt — picked PER RUN via the gate's own predicate, so
        live slot moves / config edits can't split the two (audit 2026-10-12).
        """
        from runtime.chat_mode import is_chat_mode as _is_chat_mode
        chat_mode = _is_chat_mode(run_overrides)
        config = run_config or self.config
        if base_system is not None:
            system_content = base_system
        elif depth == 0 and chat_mode:
            _cp: str | None = getattr(self, "chat_prompt", None)
            system_content = _cp if _cp is not None else self.system_prompt
        elif depth == 0 and _brain_dispatch_active(config, depth):
            # getattr: the test harness builds AgentRuntime via __new__ and
            # never runs the init that sets dispatch_prompt.
            _dsp: str | None = getattr(self, "dispatch_prompt", None)
            system_content = _dsp if _dsp is not None else self.system_prompt
        else:
            system_content = self.system_prompt
        custom_base = base_system is not None or (depth == 0 and chat_mode)
        # Per-run skill exclusion (eval A/B benchmark variants): the catalog
        # is re-rendered without the excluded skills; skill.load also refuses
        # them (ctx.disabled_skills). The cached full catalog is untouched.
        # In Chat Mode (or runs where skill.load isn't reachable) we omit the
        # 30+ agent-skill catalog so restricted/chat runs don't drown in
        # unavailable playbooks.
        _can_skill = _tool_reachable(
            reachable_tools, "skill.load", disabled_tools)
        _ds = set((run_overrides or {}).get("disabled_skills") or [])
        if chat_mode or not _can_skill:
            pass
        elif _ds:
            system_content += "\n\n" + render_catalog(
                {k: v for k, v in self.skills.items() if k not in _ds})
        elif self.skill_catalog:
            system_content += "\n\n" + self.skill_catalog
        if (depth == 0 and not chat_mode and eff_threshold
                and 1 <= eff_threshold <= 4
                and _tool_reachable(reachable_tools, "architect", disabled_tools)):
            system_content += (
                "\n\n— Complexity gate —\nBefore acting, rate this request's "
                "complexity 1-4 (1 = trivial, one obvious step · 2 = simple, a few "
                "tool calls · 3 = involved, multi-step · 4 = complex: multi-file, a "
                "real refactor, or an ambiguous design). If it is "
                f"{eff_threshold} or higher, call the `architect` tool with a "
                "complete, standalone task — it plans, has the specialist poke holes, and "
                "executes in a fresh context — instead of diving in. Below "
                f"{eff_threshold}, just handle the request directly.")
            # Soft nudge, not an auto-load: the j-space gate only works when
            # the model classifies the task itself (and its own doctrine
            # forbids loading machinery the task didn't earn).
            if "j-space" in self.skills and _can_skill:
                system_content += (
                    " Rated 3 or higher? That is loop-grade work — "
                    "`skill.load(\"j-space\")` earns its tokens there: gate, "
                    "ledger, and verification discipline for multi-stage tasks.")
        # Specialist slot + strength-tag directory: brain-only (skipped in
        # worker/chat mode) and only injected when the corresponding routing
        # tool is reachable in this run.
        if not custom_base:
            system_content += await self._routing_prompt_lines(
                config,
                can_delegate=_tool_reachable(
                    reachable_tools, "specialist.delegate", disabled_tools),
                can_spawn=_tool_reachable(
                    reachable_tools, "agent.spawn", disabled_tools))
        # User location (orchestrator.location): semi-static, so it belongs in
        # the cacheable prefix. Set → local/travel/nearby queries can assume
        # it; unset → the model asks instead of guessing.
        _loc = (self.config.get("orchestrator") or {}).get("location")
        if _loc:
            system_content += (
                f"\n\nUser location: {_loc} — assume this for local, travel, "
                "nearby, weather and price queries unless the user says otherwise.")
        else:
            system_content += (
                "\n\nUser location: unknown — if it would materially help "
                "(travel, nearby, weather, local prices), ask the user before "
                "searching.")
        # Caveman handoffs are scoped to model-internal text. Depth-0 gets
        # the outgoing delegation style; children get the incoming report
        # style. Reasoning is added later only when thinking is actually on.
        if not chat_mode:
            from runtime import caveman as _caveman
            system_content += _caveman.instruction(
                self.config, "handoff_in" if depth > 0 else "handoff_out")
        system_content += _user_prompt_additions(
            owner=owner, run_overrides=run_overrides or {},
            depth=depth, chat_mode=chat_mode,
            can_skill=_can_skill, disabled_skills=_ds)
        # NOTE: the current datetime is deliberately NOT part of the system
        # message. It changes every run (minute resolution), which would break
        # the server prompt cache for everything rendered after it (the whole
        # replayed chat history). It is injected as a separate one-line system
        # message just before the new user turn — see _datetime_note().
        return system_content

    def _datetime_note(self, run_overrides: dict) -> str:
        """The run's 'now' as a one-line system message placed right before the
        user's message: maximal salience for time-sensitive answers, and the
        system+tools+history prefix before it stays byte-identical across runs
        (server prompt cache keeps hitting; only this line + the user turn
        re-prefills)."""
        import zoneinfo as _zi
        from datetime import datetime as _dt
        _tz_name = (run_overrides.get("timezone")
                    or (self.config.get("orchestrator") or {}).get("timezone"))
        if _tz_name:
            try:
                _now = _dt.now(_zi.ZoneInfo(_tz_name))
            except Exception:
                _now = _dt.now(UTC).astimezone()
        else:
            _now = _dt.now(UTC).astimezone()  # system timezone
        return (
            f"Current date/time: {_now.strftime('%A, %Y-%m-%d %H:%M %Z')} — "
            "this is the present; your training data is OLDER. For anything "
            "time-sensitive (prices, events, opening times, availability, "
            "versions), never answer from memory and never search for a past "
            f"year — search for the current year ({_now.year})."
        )

    @staticmethod
    def _missing_deliverables(ctx, *texts: str) -> list[str]:
        """Absolute file paths named in the task/answer that don't exist in
        the workspace. Mentioned-but-missing is the signal: input files a task
        references already exist, so a named path that doesn't is almost
        always an unwritten deliverable (the classic small-brain failure:
        solved the task, never called fs.write). Paths outside the workspace
        (/etc/...) can't be checked and are skipped; /app-style fictional
        roots rebase onto the work_root via resolve_in_roots, so container
        paths from task statements check against the real workspace."""
        from runtime.tool_base import resolve_in_roots, work_roots
        roots = work_roots(ctx)
        if not roots:
            return []
        seen: set[str] = set()
        missing: list[str] = []
        for text in texts:
            for m in _DELIVERABLE_RE.finditer(text or ""):
                p = m.group(0)
                if p in seen:
                    continue
                seen.add(p)
                try:
                    rp = resolve_in_roots(roots, p, must_exist=False)
                except (PermissionError, ValueError, OSError):
                    continue          # outside the workspace — not ours to check
                if not rp.exists():
                    missing.append(p)
                if len(missing) >= 5:
                    return missing
        return missing

    async def _strength_route_note(self, tag: str, config: dict | None = None) -> str | None:
        """Recommend the same eligible route the swap-capable delegate will try."""
        from tools.model.catalog import strength_route
        try:
            plan = await strength_route(config or self.config, tag)
        except Exception:
            return None
        if not plan:
            return None
        note = f'Use `specialist.delegate` with strength="{tag}".'
        if tag == "writing":
            note += " Pass the brief and source text."
        if plan.get("mode") == "swap":
            note += f" Delegation loads `{plan['preset']}` automatically and restores displaced models."
        return note

    async def _routing_nudge(self, user_message: str,
                             config: dict | None = None) -> tuple[str | None, dict]:
        """Per-run routing note, placed right before the user turn.

        The gate prompt's Route-don't-do doctrine is a STANDING instruction;
        small brains follow it unreliably. This adds a just-in-time, run-
        specific reminder at the position of maximal salience, driven by the
        same deterministic keyword signal as tool selection — no LLM call in
        core. A plugin may pre-empt the keyword router via the route_request
        hook (runtime/hooks.py — e.g. a decision model classifying the
        request); a routed tag wins the note, but the keyword match is still
        COMPUTED for telemetry — the returned meta dict (source, tag,
        confidence, latency, keyword tags) is the route_decision event, which
        makes hook-vs-keyword agreement measurable from trace.db — D023.
        Deliberately narrower keyword
        sets than tool-loading: loading tools on a false positive is cheap,
        telling the brain to delegate a non-coding request derails it.
        Config: tool_selection.routing_nudge (enabled, code_keywords,
        strength_keywords). Note None when nothing route-worthy fired."""
        cfg = (((config or self.config).get("tool_selection") or {})
               .get("routing_nudge") or {})
        if cfg.get("enabled") is False:
            return None, {}
        msg = (user_message or "").lower()
        if not msg:
            return None, {}
        parts: list[str] = []
        # Plugin router first (e.g. a decision-model plugin): a confident
        # strength tag from route_request beats keyword guessing, and the
        # routed tag wins the note (one voice, not two). Fired in a thread —
        # the ONE hook allowed bounded blocking I/O. Contract: str (the tag)
        # or dict {tag, confidence?, source?} — dict carries the decision
        # model's calibration into the telemetry.
        routed = None
        hook_ms = 0
        try:
            _t0 = time.monotonic()
            from runtime import hooks as _hooks
            for hit in await asyncio.to_thread(
                    _hooks.fire, "route_request", user_message,
                    config or self.config):
                routed = hit
                if routed:
                    break
            hook_ms = round((time.monotonic() - _t0) * 1000)
        except Exception:
            routed = None
        hook_tag = ""
        hook_conf = None
        hook_src = "plugin"
        if isinstance(routed, dict):
            hook_tag = str(routed.get("tag") or "").strip()
            _c = routed.get("confidence")
            if isinstance(_c, (int, float)):
                hook_conf = float(_c)
            elif isinstance(_c, str):
                try:
                    hook_conf = float(_c)
                except ValueError:
                    hook_conf = None
            hook_src = str(routed.get("source") or "plugin")
        elif routed is not None:
            hook_tag = str(routed).strip()

        # The keyword signal is always computed — when the hook routed, it
        # serves as the comparison baseline in telemetry; otherwise it drives
        # the note itself.
        code_kws = cfg.get("code_keywords") or [
            "implement", "refactor", "debug", "compile", "traceback",
            "pytest", "write a function", "write a script", "shell script",
            "source code", "code review", "fix this code", "patch the",
            "unit test",
        ]
        strength_kws = cfg.get("strength_keywords") or _DEFAULT_STRENGTH_KEYWORDS
        kw_tags: list[str] = []
        if any(k in msg for k in code_kws):
            kw_tags.append("coding")
        for tag, kws in strength_kws.items():
            tag = str(tag)
            # Short acronyms match on word boundaries — plain substring would
            # fire "rce" inside "source" or "cve" inside... anything; longer
            # keywords stay substring so stems work ("vuln" → "vulnerable").
            if tag == "coding" or not any(
                    _strength_kw_hit(str(k).lower(), msg)
                    for k in (kws or [])):
                continue
            kw_tags.append(tag)

        meta: dict = {"source": hook_src if hook_tag else
                      ("keyword" if kw_tags else "none"),
                      "keyword_tags": kw_tags}
        if hook_tag:
            meta["tag"] = hook_tag
            if hook_conf is not None:
                meta["confidence"] = round(hook_conf, 3)
            meta["latency_ms"] = hook_ms
            note = await self._strength_route_note(hook_tag, config=config)
            if note:
                parts.append(note)
                return ("Routing note for THIS request: "
                        + " ".join(parts)), meta
            # Routed tag with no live route target → legacy fallthrough: the
            # keyword notes still build; telemetry keeps the hook's pick.
            meta["note_source"] = "keyword"
        if kw_tags:
            meta.setdefault("tag", kw_tags[0])
        if "coding" in kw_tags:
            parts.append(
                "This request is coding work — Route, don't do applies: your "
                "FIRST action is `specialist.delegate` (the specialist implements); "
                "then wait for its result, verify it, deliver that. Do NOT "
                "write the implementation inline.")
        for tag in kw_tags:
            if tag == "coding":
                continue
            note = await self._strength_route_note(tag, config=config)
            if note:
                parts.append(note)
        if not parts:
            return None, meta
        return "Routing note for THIS request: " + " ".join(parts), meta

    async def _procedure_autoload(self, user_message: str, allowed,
                                  skill_additions=None,
                                  disabled_skills=None) -> tuple[str, str, list[str]] | None:
        """Pick a shape-tagged procedure skill for this request, if any.

        Procedures are skills with a `shape:` frontmatter tag — distilled
        step-by-steps for a task shape (implement-from-spec, …). The skill
        catalog ASKS the model to skill.load on a match; small brains rarely
        do, so a confident keyword match loads the body for them at run
        start. Conservative by design: one shape, first match wins, never
        without skill.load in the run's toolset, no LLM call. Config:
        agent.procedure_selector (enabled, shapes). Returns
        (name, body, checkpoints) — checkpoints feed the loop's stall ladder
        and final-answer check."""
        cfg = ((self.config.get("agent") or {})
               .get("procedure_selector") or {})
        if cfg.get("enabled") is False:
            return None
        if not isinstance(user_message, str) or not user_message.strip():
            return None
        if allowed is not None and "skill.load" not in allowed:
            return None
        if self.registry.get("skill.load") is None:
            return None
        msg = user_message.lower()
        shapes = cfg.get("shapes") or _DEFAULT_PROCEDURE_SHAPES
        from runtime import paths as _paths
        from runtime.skills import discover_skills_layered_cached
        sk_dir = (self.config.get("skills") or {}).get(
            "dir", str(_paths.SKILLS_DIR))
        skills = discover_skills_layered_cached(sk_dir,
                                                _paths.CUSTOM_SKILLS_DIR)
        by_shape: dict[str, dict] = {}
        for s in skills.values():
            if s.get("name") in (disabled_skills or ()):
                continue
            sh = (s.get("shape") or "").strip()
            if sh and sh not in by_shape:
                by_shape[sh] = s
        for shape, kws in shapes.items():
            if not any(str(k).lower() in msg for k in (kws or [])):
                continue
            s = by_shape.get(str(shape))
            if s:
                body = s["body"]
                addition = (skill_additions or {}).get(s["name"])
                if addition:
                    body = (body.rstrip() + "\n\n— Experiment addition —\n"
                            + str(addition).strip())
                return s["name"], body, list(s.get("checkpoints") or [])
        return None

    # ---------- Internal helpers ----------

    async def _confirm(self, name: str, args: dict, run_id: str,
                       auto_confirm: bool, emit, confirm_provider=None,
                       config: dict | None = None) -> bool:
        """Ask a human to approve a confirmation-required tool call.

        Whether to ask is driven by the `confirmation` block in runtime.yaml:
          enabled: true|false        # master switch (default: true)
          non_interactive: allow|deny  # no-TTY fallback for the built-in prompt
        A per-run `auto_confirm=True` bypasses the prompt entirely.

        HOW to ask is delegated to `confirm_provider` when given (e.g. the web
        UI's provider emits a confirmation_request and waits for /approve). With
        no provider, the built-in TTY prompt / non_interactive fallback is used,
        preserving the CLI behaviour.
        """
        import sys
        cfg = (config or self.config).get("confirmation", {}) or {}
        if not cfg.get("enabled", True):
            return True
        if auto_confirm:
            return True

        if confirm_provider is not None:
            approved = await confirm_provider.confirm(run_id, name, args, emit)
            decision_src = "provider"
        elif not sys.stdin.isatty():
            approved = cfg.get("non_interactive", "deny") == "allow"
            decision_src = f"non_interactive:{cfg.get('non_interactive', 'deny')}"
        else:
            preview = json.dumps(args, ensure_ascii=False)
            if len(preview) > 400:
                preview = preview[:400] + "…"
            prompt = (f"\n\033[33m[confirm]\033[0m {name}\n  args: {preview}\n"
                      f"  approve? [y/N] ")
            try:
                ans = await asyncio.get_running_loop().run_in_executor(None, input, prompt)
                approved = ans.strip().lower() in ("y", "yes")
            except (EOFError, KeyboardInterrupt):
                approved = False
            decision_src = "tty"
        await emit("confirmation", 0, {"tool": name, "approved": approved, "via": decision_src})
        return approved

    async def _confirm_privacy(self, name: str, args: dict, run_id: str,
                               emit, confirm_provider=None,
                               config: dict | None = None) -> bool:
        """Human decision for a privacy-blocked cloud call (private results in
        context). Asks through the provider when one is attached and the
        confirmation system is enabled; refuses otherwise (non-interactive run,
        gate disabled) — never auto-approves."""
        cfg = (config or self.config).get("confirmation", {}) or {}
        if confirm_provider is None or not cfg.get("enabled", True):
            return False
        reason = ("privacy: this run already saw private tool results — approving "
                  "lets this call (see its args) leave the box to a cloud LLM")
        approved = await confirm_provider.confirm(run_id, name, args, emit,
                                                  reason=reason)
        await emit("confirmation", 0, {"tool": name, "approved": approved,
                                       "via": "privacy"})
        return approved

    @staticmethod
    def _apply_anchor(messages, anchor, mode):
        """Return the message list for a model call with the working anchor placed
        per `mode`; never mutates `messages`.
          off      – no anchor (note.set becomes a no-op).
          system   – fold into the system message (position 0): safe on ANY chat
                     template, at the cost of re-prefilling each turn.
          trailing – append as a trailing system message: cheap (keeps the prompt
                     cache) but needs a template that accepts a system message last.
        """
        if not anchor or mode == "off":
            return messages
        if mode == "trailing":
            return messages + [anchor]
        if messages and messages[0].get("role") == "system":     # "system" (default)
            head = {**messages[0],
                    "content": messages[0]["content"] + "\n\n" + anchor["content"]}
            return [head] + messages[1:]
        return [anchor] + messages

    @staticmethod
    def _build_anchor(goal: str, note: str, todos: str = "", state: dict | None = None):
        """A per-turn 'working anchor' the loop appends to every model call: the
        original goal restated + the agent's live progress note + the current
        todo list + (agent.state_file) the agent's state.md. Never persisted
        into the transcript (so it can't be compacted away) — rebuilt each
        turn."""
        goal = (goal or "").strip()
        if not goal:
            return None
        body = "— Working anchor (always current; not part of the transcript above) —\n"
        body += "GOAL: " + (goal if len(goal) <= 700 else goal[:700] + " …")
        if note:
            body += "\n\nYOUR PROGRESS NOTES (keep current with note.set):\n" + note
        if todos:
            body += "\n\n" + todos
        if state:
            body += "\n\n" + state["content"]
        body += ("\n\nStay on GOAL. If you catch yourself repeating a step that keeps "
                 "failing the same way, change approach or stop — don't spin.")
        return {"role": "system", "content": body}

    @staticmethod
    def _build_todos_anchor(todos: str, state: dict | None = None):
        """Todos-only note for legacy per-turn placement or persisted
        post-compaction recovery when the working anchor is off. The agent's
        state.md (agent.state_file) rides alongside for legacy placement."""
        if not todos and not state:
            return None
        body = ""
        if todos:
            body = ("— Current todo list (always up to date; not part of "
                    "the transcript above) —\n" + todos)
        if state:
            body = (body + "\n\n" if body else "") + state["content"]
        return {"role": "system", "content": body}

    @staticmethod
    def _read_state_file(work_root, max_chars: int = 8000):
        """Read the agent's self-managed state file (<work_root>/state.md) for
        per-turn re-injection (agent.state_file). Returns (content, truncated).
        Cheap and non-fatal: a missing, unreadable, or empty file is just
        ("", False) — no injection, no cost. Content over `max_chars` keeps
        the NEWEST tail (the file's end is where current state lives).

        The bound applies to the READ, not just the injection: fs.write has
        no size cap and supports append, so state.md can grow unboundedly —
        stat() first; over the cap, seek and read only the newest ~cap
        bytes — D024. The caller runs this through asyncio.to_thread.
        """
        if not work_root:
            return "", False
        try:
            cap = int(max_chars)
        except (TypeError, ValueError):
            cap = 8000
        p = Path(work_root) / "state.md"
        try:
            from runtime.workspace_io import open_regular
            with open_regular(p) as f:
                truncated = cap > 0 and f.seek(0, 2) > cap
                if truncated:
                    f.seek(-cap, 2)
                else:
                    f.seek(0)
                text = f.read().decode("utf-8", errors="replace").strip()
        except OSError:
            return "", False
        return (text, truncated) if text else ("", False)

    @staticmethod
    def _build_state_anchor(content: str, truncated: bool = False):
        """State-file re-injection message (agent.state_file): the agent's own
        state.md, re-read from the work_root and rebuilt each turn, never
        persisted into the transcript — so it survives compaction by
        construction. The one-line header restates what the file is so the
        pointer survives compaction too."""
        if not content:
            return None
        head = ("— Your state.md (your self-managed continuity memory: "
                "re-injected at the end of every turn, survives compaction; "
                "keep it current with fs.* edits")
        if truncated:
            head += "; TRUNCATED to the newest content — oldest dropped"
        return {"role": "system", "content": head + " —\n" + content}

    @staticmethod
    def _build_budget_anchor(budget):
        """Iteration-budget readout (agent.anchor.budget, default on): one
        line — "budget: iteration 3/8" (used/limit; just the used count when
        the run is uncapped). The caller persists it before each model turn,
        making the next prompt append-only and preserving cache snapshots."""
        used = int(budget.iterations)
        limit = int(budget.max_iterations or 0)
        line = (f"budget: iteration {used}/{limit}" if limit
                else f"budget: iteration {used}")
        return {"role": "system", "content": line}

    async def _handle_run_exception(self, rs: RunState, st, error: Exception,
                                    *, run_id, model, sampling, think, emit) -> None:
        """Recover a context overflow once; preserve other unexpected errors."""
        if isinstance(error, ContextWindowExceeded):
            rs.status = "error"
            rs.error_msg = f"{type(error).__name__}: {error}"
            rs.final_answer = (
                f"[Internal error: {rs.error_msg}]\n"
                f"Partial result based on work so far: {rs.final_answer or '(no answer produced yet)'}")
            log.warning("Run %s exhausted the context window; attempting one "
                        "compacted final answer", run_id)
            answer = await self._context_recovery(
                rs, st, model=model, sampling=sampling, think=think, emit=emit)
            if answer:
                rs.status = "ok"
                rs.error_msg = ""
                rs.final_answer = answer
            return
        rs.status = "error"
        rs.error_msg = f"{type(error).__name__}: {error}"
        log.exception("Unexpected error in agent loop")
        # Preserve the partial answer like the budget/stall handlers do.
        rs.final_answer = (
            f"[Internal error: {rs.error_msg}]\n"
            f"Partial result based on work so far: {rs.final_answer or '(no answer produced yet)'}"
        )

    async def _context_recovery(self, rs: RunState, st, *, model, sampling,
                                think, emit) -> str | None:
        """One emergency compact + no-tools answer after a context-window 400.
        Recent large results lose their usual recency protection; pins stay."""
        cfg = {**st.compaction, "enabled": True, "keep_last": 0}
        stats = _compact_messages_detailed(rs.messages, cfg, rs.pinned)
        if stats["compacted"]:
            await emit("compaction", rs.budget.iterations,
                       {**stats, "emergency": True})
        answer = await self._final_synthesis(
            rs, model=model, sampling=sampling, think=think, reason="context")
        if answer:
            await emit("progress", rs.budget.iterations, {
                "label": "context window exhausted — recovered a final answer "
                         "from the compacted work",
                "type": "guard"})
        return answer

    async def _final_synthesis(self, rs: RunState, *, model: str | None = None,
                               sampling: dict | None = None,
                               think: bool = True,
                               reason: str = "iteration") -> str | None:
        """One last NO-TOOLS turn after max_iterations or a context overflow.
        Summarize what was gathered instead of dying with no answer. Runs only
        when a tool result exists; any failure returns None so the caller keeps
        the plain termination text. Usage is recorded, never budget-checked."""
        if not any(m.get("role") == "tool" for m in rs.messages):
            return None
        context_recovery = reason == "context"
        directive = (
            "The context window is exhausted — no more steps and no tool calls "
            "are possible. Write the final answer NOW from what you already "
            "gathered. If the task defined an answer format, use it exactly. "
            "Do not call any tool."
            if context_recovery else
            "The iteration budget is exhausted — no more steps and no tool "
            "calls are possible. Write the final answer NOW from what you "
            "already gathered: the findings so far, then a short "
            "'Unverified / not done:' list of what remains. If the task "
            "defined an answer format, use it exactly. Do not call any tool.")
        messages = list(rs.messages) + [{"role": "system", "content": directive}]
        try:
            turn = await self._model_turn(messages, [], model=model,
                                          think=think, sampling=sampling)
        except Exception as e:
            log.info("final synthesis turn failed (%s) — keeping the plain "
                     "termination text", e)
            return None
        msg = turn.get("message") or {}
        if msg.get("tool_calls"):
            log.info("final synthesis turn emitted tool calls — ignored")
            return None
        text = (_strip_think(msg.get("content") or "",
                             think_family_for(self.config, model))).strip()
        if not text:
            return None
        usage = turn.get("usage") or {}
        rs.budget.add_usage(
            model or self.model,
            prompt=usage.get("prompt_tokens", 0),
            completion=usage.get("completion_tokens", 0),
            cached=usage.get("prompt_tokens_details", {}).get("cached_tokens", 0)
                    if isinstance(usage.get("prompt_tokens_details"), dict) else 0,
            cost_table=self.cost_table)
        marker = ("[Recovered after context window exhaustion]"
                  if context_recovery else PARTIAL_SYNTHESIS_MARKER)
        return marker + "\n\n" + text

    def _tool_call_timeout(self, name: str, config: dict | None = None) -> float:
        """Hard per-call timeout for a tool (seconds); 0 = no wrapper. Per-tool
        overrides win over the default. Tools that orchestrate sub-agents are set
        to 0 in config — they're bounded by the budget through their children, so a
        wrapper timeout would wrongly kill them mid-orchestration."""
        tcfg = (config or self.config).get("tools", {}) or {}
        ov = tcfg.get("call_timeout_overrides") or {}
        if name not in ov and name in _DELEGATE_TOOLS:
            # Rename compat: an override written for one delegate name covers
            # the other (code.delegate is the legacy alias of
            # specialist.delegate).
            alt = next(iter(_DELEGATE_TOOLS - {name}))
            if alt in ov:
                name = alt
        raw = ov[name] if name in ov else tcfg.get("call_timeout_s", 180)
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return 180.0

    async def _execute_tool(self, name: str, args: dict, ctx: ToolContext) -> ToolResult:
        from runtime.run_tree import execute_tool
        if refusal := eval_integrity.before_call(name, args):
            return refusal
        tool = self.registry.get(name)
        policy = eval_privacy.current()
        if policy and (refusal := policy.guard(name, tool, args, ctx)):
            return refusal
        if tool is None:
            return ToolResult(status="error", result=None, tool_name=name,
                              error=f"unknown tool: {name}")
        start = time.monotonic()
        timeout = self._tool_call_timeout(
            name, config=getattr(ctx, "config", None))
        try:
            # Structural backstop: no single tool call may exceed its hard timeout,
            # regardless of whether the tool bounds its own I/O. On timeout the call
            # is cancelled and the run continues (the budget still bounds the loop).
            if timeout > 0:
                result = await asyncio.wait_for(execute_tool(name, tool, args, ctx), timeout=timeout)
            else:
                result = await execute_tool(name, tool, args, ctx)
        except TimeoutError:
            log.warning("Tool %s exceeded the %ss call timeout — cancelled", name, timeout)
            return ToolResult(status="error", result=None, tool_name=name,
                              error=f"tool timed out after {timeout:g}s (hard call limit) and was "
                                    "cancelled so the run can continue — narrow the scope or try "
                                    "a different approach",
                              latency_ms=int((time.monotonic() - start) * 1000))
        except Exception as e:
            log.exception("Tool %s raised", name)
            return ToolResult(status="error", result=None, tool_name=name,
                              error=f"{type(e).__name__}: {e}",
                              latency_ms=int((time.monotonic() - start) * 1000))
        if not result.tool_name:
            result.tool_name = name
        if not result.latency_ms:
            result.latency_ms = int((time.monotonic() - start) * 1000)
        # Tools may dynamically mark a sensitive result private even when
        # their class-level default is public, or keep a bare error / clean
        # scratch execution untainted; never erase explicit dynamic taint here.
        if policy and policy.scratch_result(name, result, ctx):
            return eval_integrity.screen_result(name, result)
        _priv_fn = getattr(tool, "result_is_private", None)
        if callable(_priv_fn):
            result.private = bool(_priv_fn(result, args, ctx))
        elif not result.private and getattr(tool, "private", False):
            result.private = (result.status == "ok"
                              or result.result is not None
                              or bool(result.images))
        return eval_integrity.screen_result(name, result)

    def _is_cloud_call(self, name: str, args: dict,
                       config: dict | None = None) -> bool:
        """True if this tool CALL would reach a remote/cloud LLM — the
        remote_llm_tools membership check plus the resolved destination
        alias, so a local-target llm.call (local-specialist, the vision
        slot for image calls) never gates (cloud_gate.remote_call_is_cloud)."""
        return cloud_gate.remote_call_is_cloud(name, args, config or self.config)

    @staticmethod
    def _call_signature(name: str, args: dict) -> str:
        """Stable hash of a tool call for loop detection."""
        s = name + "|" + json.dumps(args, sort_keys=True, default=str)
        return hashlib.sha256(s.encode()).hexdigest()[:16]

    @staticmethod
    def _repeat_args_sig(name: str, raw_args) -> str:
        """Args signature for the repeat-error block, from possibly-UNPARSED
        arguments (the pre-exec gates reject on the raw string). Args that
        don't parse to an object collapse to the empty call — the malformed-
        args gate is what reports that failure, and it gets one stable key."""
        args = raw_args
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (TypeError, ValueError):
                args = {}
        if not isinstance(args, dict):
            args = {}
        return AgentRuntime._call_signature(name, args)

    @staticmethod
    def _error_identity(error) -> str:
        """Stable identity of one tool error for the repeat-error block:
        first line, whitespace-collapsed, capped at 120 chars — the SAME
        failure lands on one key, a DIFFERENT message starts a fresh count."""
        first = str(error or "").strip().split("\n", 1)[0]
        return re.sub(r"\s+", " ", first)[:120]

    @staticmethod
    def _arg_tokens(args) -> frozenset:
        """Normalized token set of a call's string VALUES (keys excluded —
        they're constant per tool and would inflate similarity). Used by the
        near-duplicate guard: reworded queries share most tokens. Boolean
        flags are handled separately (_flag_sig): they switch the execution
        lane, so they decide WHICH calls are comparable at all; numbers stay
        ignored entirely (a bumped max_chars must not dodge the guard)."""
        texts: list[str] = []

        def _walk(v):
            if isinstance(v, str):
                texts.append(v)
            elif isinstance(v, dict):
                for x in v.values():
                    _walk(x)
            elif isinstance(v, (list, tuple)):
                for x in v:
                    _walk(x)

        _walk(args)
        return frozenset(re.findall(r"[a-z0-9]{3,}", " ".join(texts).lower()))

    @staticmethod
    def _flag_sig(args) -> frozenset:
        """Keys of TRUE boolean args (e.g. web.fetch js=true). Flags switch
        the execution lane — a js=true fetch is the headless-browser call, a
        materially different call from the plain GET — so the near-duplicate
        guard only compares calls with the SAME flag signature — D025."""
        flags: list[str] = []

        def _walk(v, key=None):
            if isinstance(v, bool):
                if v and key:
                    flags.append(key)
            elif isinstance(v, dict):
                for k, x in v.items():
                    _walk(x, k)
            elif isinstance(v, (list, tuple)):
                for x in v:
                    _walk(x, key)

        _walk(args)
        return frozenset(flags)

    @staticmethod
    def _jaccard(a: frozenset, b: frozenset) -> float:
        if not a or not b:
            return 0.0
        return len(a & b) / len(a | b)


# Tools that mutate live GPU / model-server state (evict brain, swap models,
# start/stop model or TTS/image servers). Running them concurrently with sibling
# calls in the same turn can evict the brain out from under a parallel
# agent.fanout/chain.run or OOM an incoming swap with a concurrent GPU load.
_GPU_EXCLUSIVE_TOOLS = frozenset({
    "specialist.delegate", "code.delegate",
    "model.use", "model.measure", "serve.start", "serve.stop",
    "image.generate", "audio.speak",
})


def _can_run_parallel(eff_parallel: object, pending: list[dict],
                      registry=None) -> bool:
    enabled = (bool(eff_parallel.get("enabled"))
               if isinstance(eff_parallel, dict) else bool(eff_parallel))
    if not enabled or len(pending) <= 1:
        return False
    for p in pending:
        name = p.get("name")
        if name == "llm.call" and (not isinstance(p.get("args"), dict) or p["args"].get("images")):
            return False
        if name in _GPU_EXCLUSIVE_TOOLS:
            return False
        if registry is not None and name:
            tool = registry.get(name)
            if tool is not None and getattr(tool, "gpu_exclusive", False):
                return False
    return True


async def _deliver_finished_jobs(ctx: ToolContext, rs: RunState, emit) -> None:
    """Inject reactive completion notices for any watched background jobs that
    finished since the previous turn, avoiding blocking job.wait polls."""
    if not rs.watched_jobs:
        return
    from tools.job.runner import poll_watched_jobs
    done = await asyncio.to_thread(poll_watched_jobs, ctx, rs.watched_jobs)
    for j in done:
        ok = j["state"] == "succeeded"
        code_txt = f" (exit {j['exit_code']})" if j.get("exit_code") is not None else ""
        label = f"{'✔' if ok else '✖'} background job '{j['name']}' {j['state']}{code_txt}"
        await emit("progress", rs.budget.iterations,
                   {"label": label, "type": "stage", "ok": ok})
        tail = j.get("log_tail") or "(no output)"
        rs.messages.append({
            "role": "system",
            "content": (
                f"[Background job finished] job_id={j['job_id']} name={j['name']} "
                f"state={j['state']}{code_txt}\nOutput tail:\n{tail}"
            ),
        })
        rs.private_taint.add(len(rs.messages) - 1)
