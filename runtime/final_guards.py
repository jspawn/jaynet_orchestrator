"""Final-answer guards (code audit 2026-09-23, P2 step 2 + item 7).

When the model returns TEXT instead of tool calls, a chain of bounce-style
guards decides whether the answer is accepted. Historically this was one
if-chain inside AgentRuntime.run; each guard shared one shape: check a
condition → one-shot flag → emit an event → append a nudge message →
continue. They are now registered classes; the loop (runtime/loop.py)
iterates FINAL_ANSWER_GUARDS and applies the first Nudge returned.

ORDER IS LOAD-BEARING — it is the historical order of the inline if-chain,
kept exactly so event ordering in traces, the web UI and live eval analysis
is unchanged:

 1. cap             empty answer, finish 'length' (thinking ate the cap)
 2. trunc           non-empty answer cut at the completion cap mid-sentence
 3. empty           empty answer, finish != 'length'
 4. markup          leaked tool-call markup as the answer
 5. requirements    open [must] requirements/todos
    ── the loop pins rs.final_answer to the candidate answer here
       (DeliverableGuard.pin_answer), the legacy pin point between the
       requirements and deliverable checks — it happens even when the
       deliverable guard is disabled.
 6. deliverable     task-named files missing from the workspace
 7. verify_delegate delegated implementation, no check tool after it
 8. just_reply      compute/fresh-data request, zero tool calls in the run
 9. procedure       auto-loaded procedure checkpoints unconfirmed
10. assumption_check   possible relaxation of a numeric rule after diagnostics
11. output_validation explicit output constraints on the final candidate

This is already roughly value-ordered for the bounce cap (audit item 7:
"order the guards by value — the current order is already roughly that;
keep it"): the answer-shape guards fire first (a missing or garbled answer
is the most valuable bounce), the work-verification bounces next, the
checklist reminder last. No deviation from the historical order.

Bounce cap (item 7): every bounce costs a full model turn over a growing
context — on a ~30 tok/s brain the historical worst case (8+ bounces on one
answer) meant minutes of stall. The loop caps the bounces ONE final answer
may earn at agent.max_bounces_per_answer (default 3, 0 disables); at the
cap the answer is accepted and a `bounce_cap` event names the guard that
would have fired. Counting is PER ANSWER: a turn with tool calls ends the
answer sequence and resets the count (the loop owns the counter).

Contract: check() is side-effect-free — it inspects and returns a Nudge or
None. The loop sets guard.fired when it APPLIES a nudge, so a nudge
suppressed by the bounce cap leaves the guard unfired (it may legitimately
fire on a later answer). Event names and payload keys are identical to the
inline era on purpose — traces and the UI read them. Every applied nudge
additionally emits one uniform `guard_fired` event ({"name", "phase":
"final_answer", "turn"}) right after the legacy event (audit P2 step 4);
a bounce-capped guard emits only the legacy bounce_cap event.

The verifier gate (agent `verify=` runs) is deliberately NOT here: it is
not a one-shot bounce but a bounded retry loop with its own stall breaker
and break semantics — it stays inline in loop.py (audit step 3+).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from .model_client import _is_local_model
from .run_state import RunState

log = logging.getLogger(__name__)
_RECOVERY_CALLS = 5

# Chat-template tool-call markup that survived parsing and leaked into the
# final answer (live: gaia-cca530fc ended 'ok' with the literal answer
# "</ifm|tool_call>\n</ifm|tool_calls>"). Covers the ifm| variant seen on
# fine-tuned templates plus the common <tool_call>/</tool_call> markers.
_MARKUP_LEAK_RE = re.compile(
    r"</?ifm\|tool_calls?\s*/?>|</?tool_calls?\s*/?>|<\|tool_calls?[^>]*>",
    re.IGNORECASE)


def _markup_leaked(answer: str) -> bool:
    """True when the final answer is ESSENTIALLY leaked tool-call markup —
    the markers present and, once stripped, almost no real text left. Prose
    that merely discusses the markers (chat-template work does) is fine."""
    if not _MARKUP_LEAK_RE.search(answer or ""):
        return False
    return len(_MARKUP_LEAK_RE.sub("", answer).strip()) < 40


@dataclass
class Nudge:
    """One bounce: the loop emits `event` with `data`, appends `message` as
    a user turn and restarts. think_off retries the next model turn with
    thinking disabled; think_off_run keeps thinking disabled for the rest of
    the run (repeated completion-cap ping-pong); wrap_up closes tools for the
    final retry."""
    event: str
    data: dict
    message: str
    think_off: bool = False
    think_off_run: bool = False
    wrap_up: bool = False


@dataclass
class GuardContext:
    """Everything a final-answer guard needs beyond RunState: per-run
    plumbing (fixed when the loop builds the guard chain) plus per-turn
    data (turn, call_think — the loop refreshes both before each pass)."""
    runtime: Any            # AgentRuntime — Any: loop.py imports this module
    ctx: Any                # the run's ToolContext
    cfg: dict               # the agent: config section
    user_message: str
    depth: int
    eff_model: str
    turn: dict = field(default_factory=dict)
    call_think: bool = True


class FinalAnswerGuard:
    """Base + contract for one final-answer guard. `name` is the stable id
    (events, config, the bounce_cap payload). enabled() reads the guard's
    own config key from the agent: section; one-shot-ness is the loop-set
    `fired` flag (see the module docstring for the suppression semantics)."""
    name: str = ""
    #: pin rs.final_answer to the candidate answer BEFORE this guard's
    #: check runs (see the module docstring for the legacy pin point).
    pin_answer: bool = False

    #: Reset one-shot state when real tool work starts a new answer sequence.
    reset_after_tools = False

    def __init__(self, gctx: GuardContext) -> None:
        self.gctx = gctx
        self.fired = False
        self.total_fires = 0
        self.on = self.enabled(gctx.cfg)

    def enabled(self, cfg: dict) -> bool:
        return True

    async def check(self, rs: RunState, answer: str) -> Nudge | None:
        if self.fired or not self.on:
            return None
        return await self._check(rs, answer)

    async def _check(self, rs: RunState, answer: str) -> Nudge | None:
        raise NotImplementedError


def _can_switch_think(gctx: GuardContext, *, require_call_think: bool = True) -> bool:
    """True when the active local model supports the per-turn thinking switch."""
    if require_call_think and not gctx.call_think:
        return False
    rt = gctx.runtime
    model = gctx.eff_model
    think_aliases = getattr(
        rt, "_think_aliases",
        getattr(rt, "_think_switch_aliases", None))
    return _is_local_model(model, rt._local_aliases) and (
        think_aliases is None or model in think_aliases)


def _needs_tool_action(gctx: GuardContext, rs: RunState) -> bool:
    """True when no tool has run yet on a task expecting tool/file work."""
    if rs.research_worker and rs.web_calls == 0:
        return True
    if rs.any_tool_turn >= 0:
        return False
    if rs.just_reply_armed:
        return True
    if rs.verify_state.get("active") and not rs.verify_state.get("passed"):
        return True
    missing_fn = getattr(gctx.runtime, "_missing_deliverables", None)
    if callable(missing_fn) and gctx.ctx is not None:
        return bool(missing_fn(gctx.ctx, gctx.user_message, ""))
    return False


def _public_review_cutoff(rs):
    """A planned review limit does not imply that the tool budget is exhausted."""
    context = rs.research_telemetry.get("research_context", {})
    return (context.get("bounded_thinking") and context.get("evidence_pages", 0) >= 2
            and not rs.research_worker and not rs.private_taint and not rs.stall_hard_stop
            and rs.recovery_calls_left is None)


class CompletionCapGuard(FinalAnswerGuard):
    """A generation cut at the completion cap DURING REASONING comes back
    finish_reason 'length' with no content at all (thinking ate the whole
    budget — seen live: tb-regex-log ended 'ok' with an empty answer after
    8192 tokens of pure thinking). Nudge once per answer sequence for a brief
    direct reply instead of ending the run empty-handed. Tool work re-arms the
    guard, but repeated cap-outs escalate: on the 2nd hit thinking is locked
    off for the rest of the run (gaia-7673d772 / gaia-9318445f ping-ponged
    10–14× between 8192-token thinking and 1-turn tool calls), on the 3rd hit
    tools close for a direct reply except on a bounded research recovery.
    After max_run_fires the guard stops."""
    name = "cap"
    reset_after_tools = True
    max_run_fires = 3

    async def _check(self, rs: RunState, answer: str) -> Nudge | None:
        if answer.strip() or self.gctx.turn.get("finish_reason") != "length":
            return None
        if self.total_fires >= self.max_run_fires:
            return None
        # Retry with thinking OFF when the backend honors the jinja switch:
        # the alternative (think again) just re-burns the cap. Cloud/other
        # backends keep the plain nudge — they run at provider default anyway.
        model = self.gctx.eff_model
        switchable = _can_switch_think(self.gctx, require_call_think=True)
        repeated = self.total_fires >= 1
        # A deliberately short research recovery can exhaust its allowance
        # even though the worker still has useful tool work and budget left.
        if switchable and rs.think_off_run and not rs.wrap_up and rs.tools_schema:
            from .eval_privacy import active_research
            policy = active_research()
            if policy and policy.public and not repeated and _public_review_cutoff(rs):
                return Nudge("model_turn_capped",
                             {"model": model, "think_off": True, "think_off_run": True,
                              "completion_tokens": (self.gctx.turn.get("usage") or {}).get("completion_tokens")},
                             "Evidence review reached its limit. Continue without thinking. "
                             "Check the missing relationship with a short lookup or answer from the sources.",
                             think_off=True, think_off_run=True)
            if policy:
                return Nudge("model_turn_capped",
                             {"model": model, "think_off": True, "think_off_run": True,
                              "recovery_tool_limit": _RECOVERY_CALLS,
                              "completion_tokens": (self.gctx.turn.get("usage") or {})
                              .get("completion_tokens")},
                             f"Finish now or use at most {_RECOVERY_CALLS} direct tool calls "
                             "in total to check the weakest clue. No delegation or further thinking. "
                             "Keep the best-supported candidate unless stronger evidence contradicts it. "
                             "Answer as soon as possible and state any uncertainty.",
                             think_off=True, think_off_run=True)
        force_wrap = self.total_fires >= self.max_run_fires - 1
        lock_think_off = repeated and switchable
        needs_tool = False if force_wrap else _needs_tool_action(self.gctx, rs)
        mid_run = (not force_wrap and not needs_tool
                   and rs.any_tool_turn >= 0 and not rs.wrap_up)
        if rs.research_worker and needs_tool:
            message = ("Your first turn was cut off. Call one available web tool now. "
                       "Report only findings from successful lookups.")
        elif needs_tool:
            message = ("Your previous reply was cut off at the completion-"
                       "token cap during reasoning before calling any tool. "
                       "Do not keep solving this in your head — run a short "
                       "tool call now (fs.write, code.check with "
                       "language=python, web.search, or specialist.delegate), "
                       "then give your final answer.")
        elif mid_run:
            message = ("Your previous reply was cut off at the completion-"
                       "token cap during reasoning and contained no "
                       "answer. Either issue one short tool call to finish "
                       "or verify your work, or reply now — briefly and "
                       "directly.")
        else:
            message = ("Your previous reply was cut off at the completion-"
                       "token cap during reasoning and contained no "
                       "answer. Reply now — briefly and directly, no "
                       "tool calls.")
        if lock_think_off and not force_wrap:
            from .eval_privacy import active_research
            if active_research():
                message += (" Use tools directly. One short reasoning pass may follow fresh evidence. "
                            "Compare conflicting sources and finish within budget.")
            else:
                message += (" Thinking is now disabled for the rest of this run "
                            "to avoid repeated token-cap cutoffs.")
        # Replay the tail of the cut chain-of-thought so the model CONTINUES
        # from where it broke off instead of re-deriving the same chain
        # (and capping again).
        tail = (self.gctx.turn.get("reasoning_tail") or "").strip()
        if tail:
            if needs_tool:
                closing = "\nDo not re-derive in prose — run a short tool call now."
            elif mid_run:
                closing = ("\nDo not restart — run one short verification "
                           "tool call or conclude now.")
            else:
                closing = "\nDo not restart — conclude now."
            message += ("\n\nYour reasoning was cut off; it "
                        "ended with:\n…" + tail[-900:] + closing)
        return Nudge("model_turn_capped",
                     {"model": model, "think_off": switchable,
                      "think_off_run": lock_think_off,
                      "completion_tokens": (self.gctx.turn.get("usage") or {})
                      .get("completion_tokens")},
                     message, think_off=switchable,
                     think_off_run=lock_think_off, wrap_up=force_wrap)


class TruncationGuard(FinalAnswerGuard):
    """NON-empty answer cut at the completion cap (the new signature with
    reasoning_budget_tokens on: visible rambling instead of an empty turn)
    — a half-sentence is not an answer. Nudge once for a concise restate."""
    name = "trunc"

    async def _check(self, rs: RunState, answer: str) -> Nudge | None:
        if not answer.strip() \
                or self.gctx.turn.get("finish_reason") != "length":
            return None
        # Keep thinking OFF on the retry when the backend supports it — if this
        # turn was already a think-off retry of a cap-out (live: tb-regex-log),
        # letting thinking turn back ON just re-burns 8192 empty tokens.
        keep_think_off = _can_switch_think(self.gctx, require_call_think=False)
        if _needs_tool_action(self.gctx, rs):
            message = ("Your previous reply was cut off at the completion-"
                       "token cap mid-sentence before calling any tool. Stop "
                       "deriving in prose — issue a short tool call now "
                       "(fs.write, code.check, or specialist.delegate) to "
                       "complete the work, then give a concise final answer.")
        else:
            message = ("Your previous reply was cut off at the "
                       "completion-token cap mid-sentence. Restate your "
                       "final answer concisely — a few sentences, no "
                       "tool calls.")
        return Nudge("model_turn_truncated",
                     {"model": self.gctx.eff_model,
                      "completion_tokens": (self.gctx.turn.get("usage") or {})
                      .get("completion_tokens")},
                     message, think_off=keep_think_off)


class EmptyFinalGuard(FinalAnswerGuard):
    """Empty final answer with finish 'stop'. Two signatures: (a) a
    thinking-only turn that stopped cleanly — bounce once for a restate;
    (b) completion_tokens hit the reasoning budget exactly (live:
    gaia-4b6bb5f7 — two turns at 4097 = budget 4096+1, zero content both
    times): the think block ate the whole turn, and a same-setup retry
    deterministically reproduces the empty turn, so the retry runs with
    thinking OFF and is told to answer from what it has. finish 'length'
    stays with the cap guard (its second empty turn ends the run)."""
    name = "empty"

    async def _check(self, rs: RunState, answer: str) -> Nudge | None:
        if answer.strip() or self.gctx.turn.get("finish_reason") == "length":
            return None
        try:
            rb = int(self.gctx.runtime._reasoning_budget_for(self.gctx.eff_model) or 0)
        except (TypeError, ValueError):
            rb = 0
        used = int((self.gctx.turn.get("usage") or {})
                   .get("completion_tokens") or 0)
        think_ate = bool(rb) and used >= rb
        if think_ate:
            message = ("Your previous turn spent the entire reasoning "
                       "budget on thinking and contained no answer "
                       "text. Answer now from what you already have — "
                       "briefly and directly, no tool calls.")
        else:
            message = ("Your previous reply contained no answer text at "
                       "all. Restate your final answer now — briefly and "
                       "directly.")
        if rs.task.spec.final_line:
            message = ("No visible answer was received. Use the evidence already gathered. "
                       "Write one line starting with FINAL ANSWER: followed by the concise value "
                       "or a brief statement of what remains unknown. Do not plan another search.")
        return Nudge("empty_final",
                     {"model": self.gctx.eff_model,
                      "finish_reason": self.gctx.turn.get("finish_reason"),
                      "reasoning_exhausted": think_ate},
                     message, think_off=think_ate or rs.task.spec.final_line,
                     wrap_up=rs.task.spec.final_line)


def _bare_tool_reply(rs: RunState, answer: str) -> str | None:
    """NemoChonk sometimes omits [TOOL_CALLS]. Never dispatch answer text."""
    name, marker, args = answer.strip().removeprefix("[TOOL_CALLS]").partition("[ARGS]")
    if not marker or not name or not any(
            (tool.get("function") or {}).get("name") == name for tool in rs.tools_schema):
        return None
    try:
        return name if isinstance(json.loads(args), dict) else None
    except (ValueError, RecursionError):
        return None


class MarkupLeakGuard(FinalAnswerGuard):
    """Leaked tool-call markup as the "answer": template artifacts that
    survived parsing — not empty, so the empty-final bounce never fired.
    Bounce once for plain text."""
    name = "markup"

    async def _check(self, rs: RunState, answer: str) -> Nudge | None:
        if name := _bare_tool_reply(rs, answer):
            # Record only the recognised name and observed syntax. Spelling
            # out the control tokens in the retry hurt short-budget replays.
            data = {"model": self.gctx.eff_model, "tool": name,
                    "tool_calls_marker_present": answer.lstrip().startswith("[TOOL_CALLS]")}
            return Nudge("markup_leak", data,
                         "Your tool request was plain text and did not run. "
                         "If still needed, use a native tool call with the "
                         "tool-call marker before the function name. Otherwise "
                         "give the final answer based on verified results.")
        if not _markup_leaked(answer):
            return None
        return Nudge("markup_leak", {"model": self.gctx.eff_model},
                     "Your previous reply was leaked tool-call markup, "
                     "not an answer. Restate your final answer in plain "
                     "text now — briefly and directly, no markup, no "
                     "tool calls.")


class RequirementsGuard(FinalAnswerGuard):
    """Requirements gate: a final answer while [must]-tagged requirements
    (or [must] todos) are still open means an explicit output requirement
    (format, spelling, "deliver as X") was never verified. Bounce once —
    the model satisfies/verifies and closes them, then answers.
    Verified/removed items don't block; a wrong-but-closed item is the
    model's call, the gate only catches "never checked". Ledger addition
    (harness lessons §3): a done [must] item with a declared machine check
    that was never verified (or failed) blocks too — 'done' is the model's
    say-so, the sandboxed check is the proof."""
    name = "requirements"

    async def _check(self, rs: RunState, answer: str) -> Nudge | None:
        seed = rs.task.format_requirement
        automatic = (seed and rs.task.validate and seed in rs.todo_list.requirements
                     and seed not in rs.todo_list.req_checks)
        open_must = rs.todo_list.open_must(
            checks_enabled=bool(self.gctx.cfg.get("ledger_checks", True)))
        if automatic and seed in open_must:
            # Leave an invalid seed on the ledger. OutputValidationGuard
            # provides the exact correction and terminal validation still runs.
            open_must.remove(seed)
        if not open_must:
            return None
        if rs.wrap_up:
            return Nudge("requirements_gate", {"open": open_must},
                         "Tools are closed. Check the remaining requirements against your draft. "
                         "Keep the supported answer and correct only its presentation. "
                         "Report unresolved gaps.", think_off=True)
        return Nudge("requirements_gate", {"open": open_must}, (
            "Requirements check: these [must] requirements "
            "are still open:\n- " + "\n- ".join(open_must) +
            "\nVerify each against your answer — satisfy "
            "it, then use todos(action='verify', requirement='<matching text>') "
            "or drop it from the requirements list "
            "(call todos(requirements=[]) when all are satisfied, "
            "or todos(requirements=[...]) omitting satisfied entries) — "
            "then give your final answer. An entry marked "
            "'(check not verified)' has a machine check: "
            "make it pass (the check runs when the item is "
            "marked done, or via todos action=verify) — "
            "'done' alone is not proof."))


class DeliverableGuard(FinalAnswerGuard):
    """Deliverable check (agent.deliverable_check): named-but-missing files
    → nudge back once instead of accepting an answer that never delivered."""
    name = "deliverable"
    pin_answer = True

    def enabled(self, cfg: dict) -> bool:
        return bool((cfg.get("deliverable_check") or {}).get("enabled", True))

    async def _check(self, rs: RunState, answer: str) -> Nudge | None:
        missing = self.gctx.runtime._missing_deliverables(
            self.gctx.ctx, self.gctx.user_message, answer)
        if not missing:
            return None
        return Nudge("deliverable_check", {"missing": missing}, (
            "Deliverable check: the task named these files "
            "but they do not exist in your workspace: "
            + ", ".join(missing) + ". If any is a required "
            "deliverable, create it now with fs.write "
            "(large files: several smaller writes), verify "
            "with fs.list, then give your final answer. If "
            "none is a deliverable, say so and finish."))


class VerifyDelegateGuard(FinalAnswerGuard):
    """Verify-the-delegate bounce (agent.verify_delegate_check): a run that
    delegated implementation but ran NO check tool after the last
    delegation gets its final answer bounced once — the specialist's
    report is unverified until proven (live: tb-regex-log delegated twice
    and shipped a regex matching 1/9 dates; code-bugfix checked BEFORE the
    fix, never after). A delegation's deterministic verified=True result already
    satisfies the contract. One-shot; stating why no check applies is an
    acceptable answer."""
    name = "verify_delegate"

    def enabled(self, cfg: dict) -> bool:
        return bool(cfg.get("verify_delegate_check", True))

    async def _check(self, rs: RunState, answer: str) -> Nudge | None:
        if self.gctx.depth != 0 or rs.delegate_turn < 0 \
                or rs.check_turn >= rs.delegate_turn or rs.delegate_verified:
            return None
        return Nudge("verify_check", {"delegate_turn": rs.delegate_turn}, (
            "Verification check: you delegated implementation "
            "to the specialist but never verified what came "
            "back — no check ran after it returned. Run "
            "code.check now (the tests/build, or a concrete "
            "probe of the deliverable), or state briefly why "
            "no check applies — then give your final "
            "answer."))


class JustReplyGuard(FinalAnswerGuard):
    """Just-reply bounce (agent.just_reply_check): compute/fresh-data
    markers in the request + a final answer with ZERO tool calls in the
    run → bounce once (live: just-replied "12000" for a computed 16000,
    multi-hop answers from memory). One-shot; a stated "no tool applies"
    clears it. The arming (keywords, depth) is computed at run start and
    lives in rs.just_reply_armed."""
    name = "just_reply"

    def enabled(self, cfg: dict) -> bool:
        return bool(cfg.get("just_reply_check", True))

    async def _check(self, rs: RunState, answer: str) -> Nudge | None:
        if not rs.just_reply_armed or rs.any_tool_turn >= 0:
            return None
        return Nudge("just_reply_check", {}, (
            "Just-reply check: you are about to answer without "
            "having used a single tool, and the request asks "
            "for a computation, exact count, decode, or current "
            "data. Do the work first — use code.check "
            "(language=python) to compute and assert your exact "
            "final answer against the raw input (character/letter "
            "equality, verbatim item spelling, requested scale/"
            "units), or web.search for fresh facts — then give "
            "your final answer. If the question genuinely needs "
            "no tool (stable common knowledge), state that "
            "briefly and answer."))


class ProcedureGuard(FinalAnswerGuard):
    """Procedure checkpoint check: with an auto-loaded procedure, nudge
    once against ITS checklist before accepting the answer — the
    task-shaped peer of the deliverable check."""
    name = "procedure"

    async def _check(self, rs: RunState, answer: str) -> Nudge | None:
        if not rs.proc_checkpoints:
            return None
        cps = "\n".join(f"{i}. {c}" for i, c in
                        enumerate(rs.proc_checkpoints, 1))
        return Nudge("procedure_check",
                     {"skill": rs.proc_name,
                      "checkpoints": rs.proc_checkpoints}, (
            f"Procedure check ({rs.proc_name}): before finishing, "
            "go through its checklist:\n" + cps + "\nIf any "
            "item is not done yet, do it now (or state briefly "
            "why it does not apply here), then give your final "
            "answer."))


class AssumptionGuard(FinalAnswerGuard):
    """Recheck a stated lower bound that became an upper bound after diagnostics."""
    name = "assumption_check"

    async def _check(self, rs: RunState, answer: str) -> Nudge | None:
        if not rs.task.assumption_conflict(answer):
            return None
        return Nudge(self.name, {"reason": "bound_direction"},
                     "Your answer appears to treat a minimum or exact quantity as a maximum. "
                     "Re-read the original rule and check a boundary example. Recompute under "
                     "the original constraints or explain the conflict. Preserve the requested format.")


class OutputValidationGuard(FinalAnswerGuard):
    """Retry a mechanically invalid answer once, even after todos were cleared."""
    name = "output_validation"

    async def _check(self, rs: RunState, answer: str) -> Nudge | None:
        if not rs.task.validate or not (issue := rs.task.spec.violation(answer)):
            return None
        if rs.task.spec.final_line:
            return Nudge(self.name, {"issue": issue, "retry": True},
                         f"{issue} Give the best supported value directly. If the evidence is "
                         "insufficient, put the unresolved point on that line. Do not describe "
                         "future searches.", think_off=True)
        return Nudge(self.name, {"issue": issue, "retry": True},
                     f"Correct the format of your previous answer. {issue} "
                     "Keep the supported facts and return the corrected answer.")


#: The final-answer guard chain, in firing order — see the module docstring.
#: ORDER IS LOAD-BEARING; append new guards, never reorder silently.
FINAL_ANSWER_GUARDS: list[type[FinalAnswerGuard]] = [
    CompletionCapGuard,
    TruncationGuard,
    EmptyFinalGuard,
    MarkupLeakGuard,
    RequirementsGuard,
    DeliverableGuard,
    VerifyDelegateGuard,
    JustReplyGuard,
    ProcedureGuard,
    AssumptionGuard,
    OutputValidationGuard,
]

#: Guards about the answer's FORM (cut-off, truncated, empty, markup leak) —
#: they all sit before the content guards in the registry, so a candidate
#: whose first hit is a content guard (or none) passed every shape check.
#: The bounce cap uses this to fall back to the last well-formed candidate
#: instead of accepting a broken one (claude audit 2026-10-06 tier-2 #5).
ANSWER_SHAPE_GUARDS = frozenset({"cap", "trunc", "empty", "markup"})


def _reset_answer_guards(fa_guards) -> None:
    """Re-arm guards whose one-shot scope is one answer sequence."""
    for guard in fa_guards:
        if guard.reset_after_tools:
            guard.fired = False


def _needs_verification(verify_spec, verify_state: dict,
                        answer: str, turn: dict) -> bool:
    """A pending check applies only to a real answer candidate. In particular,
    empty completion-capped turns must not consume verification attempts."""
    if verify_spec is None or verify_state["passed"]:
        return False
    return bool(answer.strip()) or turn.get("finish_reason") != "length"


def _mark_verifier_giveup(rs: RunState, command: str, stuck: bool) -> None:
    rs.status = "unverified"
    state = rs.verify_state
    why = (f"stuck on the same failure {rs.verify_stall['count']}× (not converging)"
           if stuck else f"did not pass after {state['attempts']} checks")
    state["giveup"] = why
    rs.error_msg = f"verifier {why}: {command}"
    # The delegate tool forwards this error to the caller for repair.
    if state.get("tampered"):
        rs.error_msg += ("; protected test/check files changed undeclared: "
                         + ", ".join(state["tampered"][:10]))


def _enforce_verifier_veto(rs: RunState) -> None:
    """Never publish a rejected candidate, including through budget synthesis
    or context recovery. Preserve the exit reason and latest check evidence."""
    state = rs.verify_state
    if "failure" not in state or state.get("passed"):
        return
    if rs.status == "ok":
        rs.status = "unverified"
        rs.error_msg = "Verifier failed and no subsequent check passed"
    reason = state.get("giveup") or rs.error_msg or "verification failed"
    rs.final_answer = f"[NOT VERIFIED — {reason}]\n{state['failure']}"


def _mark_empty_cap_unverified(rs: RunState, verify_spec,
                               answer: str, turn: dict) -> None:
    """Do not let an empty cap masquerade as a verified successful finish."""
    if (verify_spec is not None and not rs.verify_state["passed"]
            and not answer.strip() and turn.get("finish_reason") == "length"):
        rs.status = "unverified"
        rs.error_msg = "empty completion-capped turn before verification"


def _recover_draft(rs, answer, last_clean, guards):
    """Reuse only a well-formed research draft after the one empty retry failed."""
    if (answer.strip() or not last_clean or not rs.task.spec.final_line
            or rs.task.spec.violation(last_clean) or rs.verify_state.get("active")
            or rs.status != "ok" or _markup_leaked(last_clean)):
        return answer
    if not any(g.name == "empty" and g.fired for g in guards):
        return answer
    # A failed content check must never be bypassed by draft restoration.
    if any(g.fired and g.name not in ANSWER_SHAPE_GUARDS | {"requirements"} for g in guards):
        return answer
    if any(req != rs.task.format_requirement for req in rs.todo_list.open_must()):
        return answer
    return last_clean


async def apply_final_guards(fa_guards, gctx, rs, answer: str, *,
                             turn: dict, call_think: bool, max_bounces: int,
                             run_id, emit, guards_off: set,
                             last_clean: str | None) -> tuple[bool, str | None]:
    """Run the final-answer guard chain against a candidate answer (extracted
    from AgentRuntime.run(), audit #1 phase 2).

    Returns (nudged, new_last_clean): nudged=True means a guard fired and its
    bounce message was appended — the loop must `continue` into the next
    turn. Otherwise the candidate is accepted (a pin_answer guard or the
    bounce cap already set rs.final_answer where due).

    Firing ORDER is load-bearing (see the module docstring). The first guard
    that fires nudges and the turn restarts. Guards are one-shot per run except
    those with reset_after_tools, which re-arm for each new answer sequence.
    agent.max_bounces_per_answer (audit item 7) caps the bounces ONE answer
    may earn — at the cap the answer is accepted and a bounce_cap event
    names the guard that would have fired, with a fallback to the last
    well-formed candidate for shape guards (claude audit 2026-10-06 #5)."""
    answer = _recover_draft(rs, answer, last_clean, fa_guards)
    gctx.turn = turn
    gctx.call_think = call_think
    _fa_nudge = None
    _fa_fired = None
    _fa_capped = None
    for _guard in fa_guards:
        if _guard.pin_answer:
            # Legacy pin point: the candidate answer becomes the run's
            # final_answer between the requirements and deliverable guards —
            # even when the deliverable guard is disabled.
            rs.final_answer = answer
        if _guard.name in guards_off:
            continue
        _fa_n = await _guard.check(rs, answer)
        if _fa_n is None:
            continue
        if max_bounces and rs.answer_bounces >= max_bounces:
            _fa_capped = _guard
            break
        _guard.fired = True
        _guard.total_fires += 1
        rs.answer_bounces += 1
        _fa_nudge = _fa_n
        _fa_fired = _guard
        break
    if _fa_capped is None and (
            _fa_fired is None
            or _fa_fired.name not in ANSWER_SHAPE_GUARDS):
        # The candidate passed every answer-shape guard (they sit first in
        # the registry): its first hit was a content guard or none. Remember
        # it as the fallback a bounce-capped shape guard returns instead of
        # broken markup.
        if answer.strip():
            last_clean = answer
    if _fa_capped is not None:
        _fallback = (last_clean
                     if _fa_capped.name in ANSWER_SHAPE_GUARDS
                     else None)
        log.info("run %s: bounce cap %d reached — accepting "
                 "the answer; suppressed guard: %s%s",
                 run_id, max_bounces, _fa_capped.name,
                 " (fell back to the last well-formed "
                 "candidate)" if _fallback is not None else "")
        rs.final_answer = (_fallback if _fallback is not None
                           else answer)
        await emit("bounce_cap", rs.budget.iterations,
                   {"guard": _fa_capped.name,
                    "bounces": rs.answer_bounces,
                    "cap": max_bounces,
                    "fallback": _fallback is not None})
    elif _fa_nudge is not None:
        if _fa_nudge.think_off:
            rs.think_off_next = True
        if _fa_nudge.think_off_run:
            rs.think_off_run = True
        if "recovery_tool_limit" in _fa_nudge.data:
            rs.recovery_calls_left = _fa_nudge.data["recovery_tool_limit"]
        if _fa_nudge.wrap_up:
            rs.wrap_up = True
        await emit(_fa_nudge.event, rs.budget.iterations,
                   _fa_nudge.data)
        # Telemetry (audit P2 step 4): uniform guard_fired alongside the
        # guard's legacy event. Not emitted for a bounce-capped guard — it
        # never applied.
        assert _fa_fired is not None
        await emit("guard_fired", rs.budget.iterations,
                   {"name": _fa_fired.name,
                    "phase": "final_answer",
                    "turn": rs.budget.iterations})
        rs.messages.append({"role": "user", "content":
                            _fa_nudge.message})
        return True, last_clean
    if "markup" not in guards_off and _bare_tool_reply(rs, rs.final_answer or ""):
        rs.status = "unverified"
        rs.error_msg = "tool request returned as text and never executed"
        rs.final_answer = f"[NOT VERIFIED — {rs.error_msg}]"
    return False, last_clean
