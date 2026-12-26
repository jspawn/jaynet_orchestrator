"""Run-local output constraints and bounded evidence tracking.

Only locally derived labels, counters and turn references go back into
system messages. Evidence fingerprints are never used as proof of a fact.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from .answer_shape import AnswerShape
from .run_setup import strip_harness_framing


def _reject_constant(value: str) -> None:
    raise ValueError(value)


_DECIMAL_RULE = re.compile(
    r"(?:round|give|report|format|return|answer)"
    r"(?: (?:it|(?:the |your )?(?:final )?(?:answer|result|value|number|measurement)"
    r"|[+-]?\d+(?:\.\d+)?))?(?: rounded)? to (\d{1,2}) decimal places?\b")
_QUALIFIER = re.compile(r"\b(?:if|when|unless|except|otherwise|where|that|which)\b")
_TITLE_PRESENCE = re.compile(r" if (?:present|there are (?:some|any)) in the title$")
_FINAL_LABEL = re.compile(
    r"(?im)^[ \t]*(?:#{1,6}[ \t]+)?"
    r"(?:(?P<mark>\*{1,2}|_{1,2}|`)[ \t]*final answer[ \t]*"
    r"(?::[ \t]*(?P=mark)|(?P=mark)[ \t]*:)|final answer[ \t]*:)")


def _answer_value(answer: str) -> str:
    """Scope checks to the last labelled value and unwrap balanced Markdown."""
    start = 0
    for label in _FINAL_LABEL.finditer(answer):
        start = label.end()
    value = answer[start:].strip()
    if "\n" not in value:
        for mark in ("**", "__", "*", "_", "`"):
            if len(value) > 2 * len(mark) and value.startswith(mark) and value.endswith(mark):
                value = value[len(mark):-len(mark)].strip()
    return value


@dataclass(frozen=True)
class OutputSpec:
    words: bool = False
    json_only: bool = False
    decimals: int | None = None
    scale: str = ""
    shape: AnswerShape = field(default_factory=AnswerShape)
    final_line: bool = False

    @classmethod
    def parse(cls, request: str, *, public_research=False) -> OutputSpec:
        if not isinstance(request, str) or not request.strip():
            return cls()
        if public_research and request.rstrip().endswith(
                "Finish your reply with a single line in the exact format:\n"
                "FINAL ANSWER: [your concise exact answer]"):
            return cls(final_line=True)
        text = strip_harness_framing(request).lower()
        # Only direct instructions. A conditional formatting clause or a
        # description of what a program should return isn't an answer contract.
        instructions = [
            " ".join(part.split()).removeprefix("please ")
            for part in re.split(r"[.!?]+(?=\s|$)|[;\n]+", text)
        ]
        words = any(re.match(
            r"(?:(?:write|express|give|spell|render) (?:all |the )?"
            r"(?:numbers?|digits?) in (?:words|plain text)|"
            r"spell out (?:all |the )?(?:numbers?|digits?))\b", line)
                    for line in instructions
                    if not _QUALIFIER.search(_TITLE_PRESENCE.sub("", line)))
        structured = any(re.fullmatch(
            r"(?:output|respond|reply|return|answer) (?:only )?"
            r"(?:(?:as|in|with) )?(?:valid )?json(?: only)?", line)
                         for line in instructions)
        places = next((m for line in instructions
                       if not _QUALIFIER.search(line) and (m := _DECIMAL_RULE.match(line))), None)
        scale = re.search(r"\bhow many (hundred|thousand|million|billion)s?\b", text)
        return cls(words, structured, int(places[1]) if places else None,
                   scale[1] if scale else "", AnswerShape.parse(instructions))

    def labels(self) -> list[str]:
        if self.final_line:
            return ["finish with FINAL ANSWER: followed by the value on the same line"]
        if self.json_only:
            return ["valid JSON only"]
        labels = ["spell out numbers"] if self.words else []
        if self.decimals is not None:
            labels.append(f"{self.decimals} decimal places")
        if self.scale:
            labels.append(f"report the count in {self.scale}s")
        return labels + self.shape.labels()

    def violation(self, answer: str) -> str:
        if self.final_line:
            lines = answer.rstrip().splitlines()
            value = lines[-1].removeprefix("FINAL ANSWER: ").strip() if lines else ""
            if (not value or not lines[-1].startswith("FINAL ANSWER: ")
                    or value.casefold() == "[your concise exact answer]"
                    or len(_FINAL_LABEL.findall(answer)) != 1):
                return "End with exactly one FINAL ANSWER: line containing the concise value."
            return ""
        if not answer.strip() or not (self.json_only or self.words or self.decimals is not None
                                      or self.shape.labels()):
            return ""
        if self.json_only:
            try:
                json.loads(answer, parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                return "Return a single valid JSON value without fences or prose."
            return ""
        # Only allow a labelled value or Markdown when surrounding text is permitted.
        value = _answer_value(answer)
        if self.shape.answer_only:
            if value != answer.strip():
                return "Remove the answer label and Markdown. Return only the requested value."
            if issue := self.shape.bare_issue(value, words=self.words):
                return issue
            if self.decimals is not None and not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", value):
                return "Return only the requested decimal number."
        if not value:
            return "Supply the requested final value after the answer label."
        if self.words and re.search(r"\d", value):
            return "Write numbers in words. The final answer still contains digits."
        if self.decimals is not None and re.fullmatch(r"[+-]?\d+(?:\.\d+)?", value):
            if len(value.partition(".")[2]) != self.decimals:
                return f"Use exactly {self.decimals} decimal places in the final number."
        return self.shape.violation(value)


def _digest(value: str) -> bytes:
    sample = value if len(value) <= 16384 else value[:8192] + value[-8192:]
    normalized = " ".join(sample.split())
    return hashlib.blake2s(normalized.encode(errors="replace"), digest_size=12).digest()


def _check_failed(name: str, data) -> bool:
    return (name == "code.check" and isinstance(data, dict)
            and (data.get("ok") is False or data.get("exit_code") not in (None, 0)))


# Ignore timing noise only in test summaries. Numeric observations elsewhere
# (including measurements in seconds) must remain distinct.
_TEST_TIME = re.compile(r"(\d+ (?:passed|failed|skipped|errors?)) in \d+(?:\.\d+)?s\b")


def _signals(name: str, result) -> list[str] | None:
    """None means no observation. An empty list means no usable evidence."""
    data = result.result
    if name == "web.search" and isinstance(data, list):
        return [row["url"].split("#", 1)[0] for row in data[:20]
                if isinstance(row, dict) and isinstance(row.get("url"), str)]
    if not isinstance(data, dict):
        return None
    if name == "code.check":
        if not any(k in data for k in ("stdout", "stderr", "text", "exit_code")):
            return None
        return [_TEST_TIME.sub(r"\1", str(data.get(k) or ""))
                for k in ("stdout", "stderr", "text")]
    if name in ("fs.read", "doc.extract"):
        return [str(data.get("content") or data.get("text") or "")]
    if name in ("web.fetch", "web.request"):
        if data.get("thin") or (isinstance(data.get("status_code"), int)
                                and data["status_code"] >= 400):
            return []
        if "json" in data:
            try:
                return [json.dumps(data["json"], sort_keys=True)]
            except (TypeError, ValueError, RecursionError):
                return None
        if "body" in data or "content" in data:
            return [str(data.get("body") or data.get("content") or "")]
    return None


# Only compare explicit same-unit bounds. This is a reason to ask for a
# recheck, never proof that a candidate is false.
_SMALL_NUMBERS = "one two three four five six seven eight nine ten eleven twelve".split()
_QUANTITY = r"([1-9]\d{0,3}|" + "|".join(_SMALL_NUMBERS) + r")[ -]+([a-z]{2,30})\b"
_LOWER_BOUND = re.compile(
    r"\b(?:exactly|at least|no fewer than|(?:may|must|can) not (?:\w+ )?fewer than) "
    + _QUANTITY)
_UPPER_BOUND = re.compile(r"\b(?:up to|at most|no more than) " + _QUANTITY)
_RECHECK = ("Recheck the original constraints before another attempt. Separate required rules "
            "from your assumptions and test one minimal example under all the rules. "
            "If it fails, revisit the interpretation or report the conflict. "
            "Do not silently weaken a requirement.")


def _quantity(match: re.Match[str]) -> tuple[int, str]:
    n, unit = match.groups()
    return (int(n) if n.isdigit() else _SMALL_NUMBERS.index(n) + 1, unit.removesuffix("s"))


def _asserted_bounds(pattern: re.Pattern[str], text: str) -> set[tuple[int, str]]:
    # A negation elsewhere in a long sentence may refer to a different rule.
    bounds = set()
    for match in pattern.finditer(text):
        before = text[max(0, match.start() - 60):match.start()]
        after = text[match.end():match.end() + 50]
        if re.search(r"\b(?:not|never|reject(?:ed)?|incorrect|invalid|wrong|instead of|rather than)"
                     r"(?:\s+\w+){0,2}[\s*`\"']+$", before):
            continue
        if re.match(r"[\s*`\"']+(?:is|was|would be) (?:incorrect|invalid|wrong|not allowed)\b", after):
            continue
        bounds.add(_quantity(match))
    return bounds


def required_bounds(request: str) -> set[tuple[int, str]]:
    text = strip_harness_framing(request).lower()
    return _asserted_bounds(_LOWER_BOUND, text) - _asserted_bounds(_UPPER_BOUND, text)


_PIVOT = {
    "code.check": "Check one raw input by hand or with an independent method before another calculation.",
    "web.search": "Open a primary source instead of rephrasing the query.",
}
_DIAGNOSTIC_ADVICE = {
    6: "Six diagnostic turns. If ready, answer. Otherwise switch strategy and verify one "
       "assumption on a minimal example using an independent method.",
    12: "Twelve diagnostic turns. Check the proposed result against every original rule. "
        "If blocked, report the gap or seek independent help.",
}


def _advice(stagnant: int, tool: str, diagnostics: int) -> str:
    if stagnant == 3:
        return ("Switch strategy. Identify the one missing fact. " +
                _PIVOT.get(tool, "Try an independent source or a different way to read the input."))
    if stagnant == 5:
        return "Use the evidence already collected. Test one counterexample or explain the missing fact."
    if stagnant == 8:
        return "Synthesize supported findings. If blocked, explain the gap or seek independent help."
    return _DIAGNOSTIC_ADVICE.get(diagnostics, "") if not stagnant else ""


@dataclass
class TaskState:
    """Track evidence across batches, independent of the editable plan."""
    enabled: bool = False
    validate: bool = False
    format_requirement: str = ""
    compacted: bool = False
    last_snapshot: int = 0
    spec: OutputSpec = field(default_factory=OutputSpec)
    seen: dict[bytes, None] = field(default_factory=dict)
    observed: int = 0
    stagnant: int = 0
    recent: dict[str, int] = field(default_factory=dict)
    last_failure: tuple[str, int] | None = None
    pending: str = ""
    snapshots: int = 0
    diagnostic_turns: int = 0
    bounds: set[tuple[int, str]] = field(default_factory=set)
    strategy_sent: bool = False

    def assumption_conflict(self, answer: str) -> bool:
        if not self.enabled or not self.bounds or "code.check" not in self.recent:
            return False
        return bool(self.bounds.intersection(_asserted_bounds(_UPPER_BOUND, answer.lower())))

    def ladder_advice(self) -> str:
        if not self.enabled or self.strategy_sent or (self.pending and self.snapshots < 8):
            return ""
        if self.diagnostic_turns:
            return "Switch strategy. " + _RECHECK
        if self.observed or self.last_failure:
            return ("Switch strategy. Identify the one missing fact. Use a different accessible "
                    "source or method. If access is blocked, summarize what you can support "
                    "and state the gap instead of retrying the blocked route.")
        return ""

    def _record(self, signals: list[str], name: str, turn: int, *, failed: bool = False) -> bool:
        fresh = False
        for value in signals:
            if not value.strip():
                continue
            key = _digest(value)
            if failed:
                key = b"!" + key
            if key in self.seen:
                continue
            fresh = True
            if not failed:
                self.recent[name] = turn
            self.seen[key] = None
            if len(self.seen) > 256:
                del self.seen[next(iter(self.seen))]
        return fresh

    def observe(self, plans: list[dict], turn: int) -> bool:
        """Return whether comparable evidence has stalled across successive batches."""
        if not self.enabled:
            return False
        observed = fresh = changed = False
        sources: set[str] = set()
        for plan in plans:
            result = plan["result"]
            name = plan["name"]
            if plan.get("blocked"):
                continue
            if result.status != "ok" or _check_failed(name, result.result):
                if name in ("web.search", "web.fetch", "web.request", "code.check"):
                    self.last_failure = name, turn
                    sources.add(name)
                    # Different failure diagnostics can narrow down the cause.
                    fresh |= self._record(_signals(name, result) or [], name, turn, failed=True)
                continue
            if name in ("fs.write", "fs.edit", "code.patch", "specialist.delegate",
                        "deliver.files", "test.run"):
                changed |= not plan.get("repeat_ok")
                continue
            signals = _signals(name, result)
            if signals is None:
                continue
            if self.last_failure and self.last_failure[0] == name:
                self.last_failure = None
            observed = True
            sources.add(name)
            fresh |= self._record(signals, name, turn)
        if changed:
            self.stagnant = self.diagnostic_turns = 0
            self.strategy_sent = False
            self.pending = ""
        if not sources:
            return False
        self.observed += int(observed)
        if changed:
            return False
        self.diagnostic_turns = self.diagnostic_turns + 1 if sources == {"code.check"} else 0
        self.stagnant = 0 if fresh else self.stagnant + 1
        tool = next(iter(sources)) if len(sources) == 1 else ""
        self.pending = _advice(self.stagnant, tool, self.diagnostic_turns)
        if self.bounds and self.diagnostic_turns == 3:
            self.pending = (self.pending + " " + _RECHECK).strip()
        # A single redundant observation amid useful work should not accumulate
        # on the ladder. Existing exact-repeat checks still apply immediately.
        return self.stagnant >= 2

    def summary(self, rs, *, has_advice: bool = False) -> str:
        parts = ["[Task snapshot]", f"Evidence turns {self.observed}, "
                 f"consecutive without new results {self.stagnant}."]
        if self.recent:
            parts.append("Latest distinct results by turn — " + ", ".join(
                f"{name} #{turn}" for name, turn in self.recent.items()) + ".")
        if self.last_failure:
            tool, turn = self.last_failure
            if self.recent.get(tool, 0) < turn:
                parts.append(f"Last unresolved tool error — {tool} #{turn}.")
        items = rs.todo_list.items
        if items:
            closed, total = rs.todo_list.progress()
            remaining = [str(it["id"]) for it in items
                         if it["status"] not in ("done", "skipped")]
            parts.append(f"Plan {closed}/{total} closed. "
                         f"Remaining IDs {', '.join(remaining[:5]) or 'none'}.")
        parts.append(f"Open requirements {len(rs.todo_list.requirements)}, "
                     f"files touched {len(rs.files_touched)}.")
        if labels := self.spec.labels():
            parts.append("Output — " + ", ".join(labels) + ".")
        if not has_advice and self.observed >= 8:
            parts.append("Check what remains unresolved against the request before collecting more.")
        return "\n".join(parts)
