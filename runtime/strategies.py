"""Task strategies are independent of the serving model and never grant tools."""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from . import discovery
from .turn_guards import _exec_failure, _gate_write_like

LEVELS = ("off", "lightweight", "standard", "deep")
FAMILIES = {
    "research": ("discover", "expand", "verify", "synthesize"),
    "osint": ("identify", "correlate", "verify", "attribute"),
    "coding": ("understand", "design", "implement", "verify", "report"),
    "bugtrace": ("reproduce", "isolate", "diagnose", "repair", "retest"),
    "security": ("scope", "inspect", "assess", "remediate", "verify"),
    "reasoning": ("decompose", "solve", "challenge", "conclude"),
    "writing": ("audience", "outline", "draft", "edit"),
    "creative": ("explore", "select", "develop", "refine"),
    "vision": ("observe", "identify", "interpret", "verify"),
    "ocr": ("segment", "extract", "validate", "reconstruct"),
    "dom-analysis": ("inspect", "map", "locate", "validate"),
    "stt": ("listen", "transcribe", "review"),
    "multi-step": ("plan", "execute", "checkpoint", "validate"),
    "orchestration": ("decompose", "assign", "monitor", "integrate"),
    "swarm": ("distribute", "coordinate", "verify", "merge"),
    "allround": ("direct",),
}
ALIASES = {"photo-vision": "vision", "screenshot-vision": "vision", "ocr-vision": "ocr",
           "visual-web": "dom-analysis", "uncensored": "allround"}
_GUIDE = {
    "research": "Try independent clues. Follow primary sources and distinguish observations from hypotheses.",
    "osint": "Use public evidence within scope. Disambiguate subjects, cross-check sources and attribute uncertainty.",
    "coding": "Inspect the affected contract, choose a minimal change and check it after editing.",
    "bugtrace": "Reproduce the symptom, isolate a cause and test the smallest repair against the original failure.",
    "security": "Stay within the requested scope. Separate observed impact from possible risk and validate mitigations.",
    "reasoning": "Separate givens from assumptions. Solve the constraints, then check a boundary case or counterexample.",
    "writing": "Preserve the intended audience, voice and facts. Review length, required points and ending before delivery.",
    "creative": "Consider distinct approaches silently. Develop one consistent voice and revise for the requested form.",
    "vision": "Locate visual evidence before interpreting it. Separate visible details from inferred ones.",
    "ocr": "Read regions in order. Recheck digits and labels, retain structure and mark illegible text.",
    "dom-analysis": "Map the visible page and identify stable elements. Confirm state changes before reporting success.",
    "stt": "Preserve speech order and speaker changes. Check names and numbers and flag unclear segments.",
    "multi-step": "Track dependencies, finish prerequisites first and check each requested deliverable.",
    "orchestration": "Separate independent work from dependencies. Reconcile child results against the original requirements.",
    "swarm": "Stay within the assigned scope. Return distinct evidence, failed attempts and gaps for the parent.",
}
_REVIEW = {
    "reasoning": "Test the proposed conclusion against a counterexample or an independent calculation.",
    "writing": "Review the draft against the audience, requested length and supplied facts.",
    "creative": "Keep the chosen voice consistent. Remove repetition and check the ending.",
    "vision": "Recheck the specific region supporting the answer. Mark ambiguous details as uncertain.",
    "ocr": "Cross-check labels and numeric fields against the original regions.",
    "stt": "Review uncertain names and changes of speaker without guessing.",
    "dom-analysis": "Confirm the target element and its state using the latest page observation.",
    "multi-step": "Check completed prerequisites and address the remaining deliverables in order.",
    "osint": "Check whether the sources are independent and rule out identity mismatches.",
    "orchestration": "Check the returned work against each dependency before integrating.",
    "swarm": "Resolve conflicting observations and preserve any unresolved gaps.",
}
_INTENTS = (
    ("security", r"security (?:audit|review)|audit .*security|threat model"),
    ("bugtrace", r"debug|bug hunt|bughunt|root cause|diagnose|fix (?:the |this )?(?:bug|crash|regression)"),
    ("coding", r"implement|refactor|write (?:a |the )?(?:function|script|program)|add (?:a |the )?(?:test|feature)"),
    ("ocr", r"ocr|extract text from"),
    ("dom-analysis", r"inspect (?:the )?dom|analy[sz]e (?:the )?webpage"),
    ("vision", r"describe (?:the |this )?(?:image|photo|screenshot)"),
    ("stt", r"transcribe (?:the |this )?(?:audio|recording|speech)"),
    ("creative", r"(?:write|compose|create) (?:a |an |the )?(?:short story|story|poem|novel|scene)"),
    ("writing", r"rewrite|proofread|draft|write (?:a |an |the )?(?:email|letter|message|article|essay)"),
    ("reasoning", r"prove|solve|reason through|work out|derive"),
    ("orchestration", r"coordinate|orchestrate|delegate these"),
    ("multi-step", r"multi-step|step.by.step plan"),
)
_SMALL = re.compile(r"\b(?:typo|one[- ]liner|single word|just the answer|quick fix)\b", re.I)
_DEEP = re.compile(r"\b(?:comprehensive|thorough|deep|multi-step|end.to.end|exhaustive)\b", re.I)
_CODE = {"coding", "bugtrace", "security"}
_EXEC = {"code.run", "code.execute"}
_VERIFY = {"code.check", "test.run", "lint.run"}
_CHILD = {"specialist.delegate", "code.delegate", "agent.spawn", "agent.fanout"}
_PROC_OVERLAP = {
    "debug-and-fix": {"bugtrace", "coding"},
    "implement-from-spec": {"coding"},
    "research-and-verify": {"research"},
    "web-research": {"research"},
    "coupled-systems": {"coding", "multi-step", "orchestration"},
}


def _infer(question):
    for family, pattern in _INTENTS:
        if re.search(r"\b(?:" + pattern + r")\b", question[:2000], re.I):
            return family
    return "allround"


def _level(settings, family, override, question):
    level = override or settings.get(family, "inherit")
    if level == "inherit":
        level = settings.get("default", "auto")
    if level in LEVELS:
        return level
    if family == "allround" or _SMALL.search(question):
        return "lightweight"
    if family in {"security", "bugtrace"} or len(question) > 800 or _DEEP.search(question):
        return "deep"
    return "standard"


def install(rs, ctx, question, notes, overrides):
    question = question if isinstance(question, str) else ""
    strength = overrides.get("_strategy_strength")
    if not isinstance(strength, str) or strength not in FAMILIES and strength not in ALIASES:
        strength = ""
    family = ALIASES.get(strength, strength)
    if family in {"", "allround"}:
        family = _infer(question)
    if family == "allround":
        routed = getattr(rs, "routed_strength", "")
        if isinstance(routed, str) and (routed in FAMILIES or routed in ALIASES):
            family = ALIASES.get(routed, routed)
            strength = strength or routed
    settings = (ctx.config.get("agent") or {}).get("strategies") or {}
    settings = settings if isinstance(settings, dict) else {}
    override = overrides.get("_strategy_level")
    if not ctx.run_depth and (notes or discovery.eligible(rs, ctx, question)):
        family = "research"
    level = _level(settings, family, override, question)
    if family == "research" and level in ("standard", "deep"):
        discovery.install(rs, ctx, question, notes)
        if not ctx.run_depth and rs.discovery is None:
            level = "lightweight"
    if family == "allround" and level != "off":
        level = "lightweight"
    rs.strategy = Strategy(family, strength or family, level, rs.discovery,
                           getattr(ctx.run_tree, "strategy_board", None), bool(ctx.run_depth))


@dataclass
class StrategyBoard:
    """Only numeric outcomes cross the worker boundary. Never share file or conversation data."""
    completed: Counter = field(default_factory=Counter)
    failed: Counter = field(default_factory=Counter)

    def finish(self, family, ok):
        self.completed[family] += 1
        self.failed[family] += int(not ok)


@dataclass
class Strategy:
    family: str
    strength: str
    level: str
    planner: discovery.Discovery | None = None
    board: StrategyBoard | None = None
    worker: bool = False
    counts: Counter = field(default_factory=Counter)
    phases: Counter = field(default_factory=Counter)
    phase: str = ""
    last_hint: str = ""
    last_failure: str | None = None
    checked: bool | None = None
    last_children: int = 0

    @property
    def enabled(self):
        return self.level in ("standard", "deep")

    def _signal(self, p):
        name, result = p["name"], p["result"]
        data = result.result if isinstance(result.result, dict) else {}
        is_exec = name in _EXEC or name == "code.check"
        failed, signature = _exec_failure(name, result) if is_exec else (result.status != "ok", None)
        if name in _VERIFY and not failed:
            if data.get("ok") is False or (isinstance(data.get("exit_code"), int) and data["exit_code"] != 0):
                failed = True
        if failed:
            self.counts["errors"] += 1
            if signature:
                self.counts["repeat_failures"] += int(signature == self.last_failure)
                self.last_failure = signature
        if name in _CHILD:
            self.counts["delegations"] += 1
        is_write = _gate_write_like(name, p.get("args"))
        if name in _VERIFY:
            if result.status != "ok":
                failed = True
            if failed or data.get("ok") is True or data.get("exit_code") == 0 or name != "code.check":
                self.checked = not failed
                self.counts["checks"] += 1
        elif name in _EXEC and not is_write and self.counts["edits"]:
            if failed or data.get("ok") is True or data.get("exit_code") == 0 or result.status == "ok":
                self.checked = not failed
                self.counts["checks"] += 1
        elif not failed and (is_write or (name in _CHILD and data.get("files_changed"))):
            self.counts["edits"] += 1
            self.checked = None
        elif not failed:
            self.counts["reads"] += 1

    def observe(self, plans, rs):
        if self.planner:
            self.planner.observe(plans, rs)
        edits = self.counts["edits"]
        for plan in plans:
            if not plan.get("blocked"):
                self._signal(plan)
        # Parallel siblings have no guaranteed happens-before relationship.
        if self.counts["edits"] > edits:
            self.checked = None

    def _phase(self, rs):
        if not self.enabled:
            return "direct"
        if self.planner:
            return FAMILIES[self.family][self.planner.stage]
        phases = FAMILIES[self.family]
        pressure, _ = rs.budget.pressure()
        if rs.wrap_up or pressure >= 0.95:
            return phases[-1]
        if self.family in _CODE:
            return self._code_phase(pressure, phases)
        if self.family in {"orchestration", "swarm"} and self.counts["delegations"]:
            return phases[2]
        if self.counts["errors"] or self.counts["checks"] or self.counts["reads"] >= 2:
            return phases[-2]
        if self.counts["reads"] or self.counts["edits"]:
            return phases[2 if pressure >= 0.6 else 1]
        return phases[0]

    def _code_phase(self, pressure, phases):
        if self.counts["edits"]:
            if self.checked:
                return phases[-1]
            if self.checked is False:
                return "diagnose" if self.family == "bugtrace" else phases[2]
            return "verify" if self.family == "coding" else phases[-1]
        if self.family == "bugtrace" and self.counts["errors"]:
            if self.counts["reads"] >= 2:
                return "repair"
            return "diagnose" if self.counts["repeat_failures"] else "isolate"
        if self.family == "security":
            if self.counts["reads"] > 1 and pressure >= 0.6:
                return "remediate"
            return "assess" if self.counts["reads"] > 1 else "inspect" if self.counts["reads"] else "scope"
        if pressure >= 0.8:
            return phases[-1]
        return phases[2] if pressure >= 0.35 else phases[1] if self.counts["reads"] else phases[0]

    def _hint(self, rs):
        if self.family in _CODE:
            if self.checked is False:
                if self.counts["repeat_failures"]:
                    return "The same failure recurred. Change the hypothesis and isolate the smallest failing case."
                return "Inspect the failing check before changing anything else. Recheck the original failure after a repair."
            if self.counts["edits"] and self.checked is None:
                return ("Check the latest change using an available verifier. "
                        "If verification is unavailable, report that limitation.")
            if self.checked and self.counts["edits"]:
                return "Report what the check covered and any remaining limitations."
            if self.counts["reads"] >= 4 and self.level == "deep":
                return "Stop repeating inspection. State the discriminating observation and test the leading hypothesis."
        if self.level == "deep" and self.board and not self.worker:
            total = sum(self.board.completed.values())
            if total > self.last_children:
                self.last_children = total
                if sum(self.board.failed.values()):
                    return "Some worker calls failed. Verify missing points independently or report the gap."
                return "Reconcile worker reports with the original task and check disagreements."
        if self.level == "deep" and rs.task.stagnant >= 2:
            return "This approach is repeating. Revisit the weakest assumption or report the unresolved gap."
        if self.phase in FAMILIES[self.family][-2:]:
            return _REVIEW.get(self.family, "")
        return ""

    def before_turn(self, rs):
        if self.planner:
            self.planner.before_turn(rs)
        current = self._phase(rs)
        self.phases[current] += 1
        self.phase = current
        if (not self.enabled or self.planner or rs.wrap_up or rs.recovery_calls_left is not None
                or rs.research_swarm or rs.research_worker):
            return
        hint = self._hint(rs)
        if not self.last_hint:
            if self.family in _PROC_OVERLAP.get(getattr(rs, "proc_name", None) or "", ()):
                self.last_hint = _GUIDE.get(self.family, "")
                return
            hint = _GUIDE.get(self.family, "")
        if hint and hint != self.last_hint and self.counts["nudges"] < (5 if self.level == "deep" else 3):
            rs.messages.append({"role": "system", "content": (
                "Working guidance within the requested scope. " + hint +
                " Preserve the requested output format. Do not include process notes.")})
            self.last_hint = hint
            self.counts["nudges"] += 1

    def prepare(self, rs, messages):
        if self.planner:
            messages = self.planner.prepare(rs, messages)
        rs.research_telemetry["strategy"] = {"family": self.family, "level": self.level, "phase": self.phase}
        return messages

    def finish(self, rs):
        if self.board and self.worker:
            self.board.finish(self.family, rs.status == "ok")
        from .eval_integrity import ACTIVE
        snapshot = {"family": self.family, "strength": self.strength, "level": self.level,
                "role": "worker" if self.worker else "brain", "phases": dict(self.phases),
                "edits": self.counts["edits"], "checks": self.counts["checks"],
                "checked": self.checked, "nudges": self.counts["nudges"],
                "failures": self.counts["errors"], "ok": rs.status == "ok"}
        if self.board and not self.worker:
            snapshot["children"] = sum(self.board.completed.values())
            snapshot["child_failures"] = sum(self.board.failed.values())
        if (state := ACTIVE.get()) and len(state.strategies) < 128:
            state.strategies.append(snapshot)
        return snapshot
