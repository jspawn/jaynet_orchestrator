"""Run-local output constraints and bounded evidence tracking.

Only locally derived labels, counters and turn references go back into
system messages. Evidence fingerprints are never used as proof of a fact.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from .run_setup import strip_harness_framing


def _reject_constant(value: str) -> None:
    raise ValueError(value)


@dataclass(frozen=True)
class OutputSpec:
    words: bool = False
    json_only: bool = False
    decimals: int | None = None
    scale: str = ""

    @classmethod
    def parse(cls, request: str) -> OutputSpec:
        text = strip_harness_framing(request).lower()
        # Only direct instructions. A conditional formatting clause or a
        # description of what a program should return isn't an answer contract.
        instructions = [
            " ".join(part.split()).removeprefix("please ")
            for part in re.split(r"[.!?;\n]+", text)
        ]
        words = any(re.match(
            r"(?:(?:write|express|give|spell|render) (?:all |the )?"
            r"(?:numbers?|digits?) in (?:words|plain text)|"
            r"spell out (?:all |the )?(?:numbers?|digits?))\b", line)
                    for line in instructions)
        structured = any(re.fullmatch(
            r"(?:output|respond|reply|return|answer) (?:only )?"
            r"(?:(?:as|in|with) )?(?:valid )?json(?: only)?", line)
                         for line in instructions)
        places = next((m for line in instructions if (m := re.match(
            r"(?:round|give|report|format|return|answer)\b.*?\bto (\d{1,2}) decimal places?\b",
            line))), None)
        scale = re.search(r"\bhow many (hundred|thousand|million|billion)s?\b", text)
        return cls(words, structured, int(places[1]) if places else None,
                   scale[1] if scale else "")

    def labels(self) -> list[str]:
        if self.json_only:
            return ["valid JSON only"]
        labels = ["spell out numbers"] if self.words else []
        if self.decimals is not None:
            labels.append(f"{self.decimals} decimal places")
        if self.scale:
            labels.append(f"report the count in {self.scale}s")
        return labels

    def violation(self, answer: str) -> str:
        if not answer.strip() or not (self.json_only or self.words or self.decimals is not None):
            return ""
        if self.json_only:
            try:
                json.loads(answer, parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                return "Return a single valid JSON value without fences or prose."
            return ""
        # Evaluate an explicitly labelled answer apart from its explanation.
        value = re.split(r"(?im)^\s*final answer\s*:\s*", answer)[-1].strip()
        if not value:
            return "Supply the requested final value after the answer label."
        if self.words and re.search(r"\d", value):
            return "Write numbers in words. The final answer still contains digits."
        if self.decimals is not None and re.fullmatch(r"[+-]?\d+(?:\.\d+)?", value):
            if len(value.partition(".")[2]) != self.decimals:
                return f"Use exactly {self.decimals} decimal places in the final number."
        # A bare number cannot tell us the unit of the underlying quantity.
        return ""


def _digest(value: str) -> bytes:
    sample = value if len(value) <= 16384 else value[:8192] + value[-8192:]
    normalized = " ".join(sample.split())
    return hashlib.blake2s(normalized.encode(errors="replace"), digest_size=12).digest()


def _signals(name: str, result) -> list[str] | None:
    """None means no observation. An empty list means no usable evidence."""
    data = result.result
    if name == "web.search" and isinstance(data, list):
        return [row["url"].split("#", 1)[0] for row in data[:20]
                if isinstance(row, dict) and isinstance(row.get("url"), str)]
    if not isinstance(data, dict):
        return None
    if name == "code.check":
        if data.get("ok") is False or data.get("exit_code") not in (None, 0):
            return None  # failure guards own failed commands
        return [str(data.get(k) or "") for k in ("stdout", "stderr")]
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


_ADVICE = {
    3: "Identify the one missing fact before trying another lookup or check.",
    5: "Change method or source. Avoid repeating the same calculation or lookup.",
    8: "Synthesize supported findings. If blocked, explain the gap or seek independent help.",
}


@dataclass
class TaskState:
    """Track evidence across batches, independent of the editable plan."""
    enabled: bool = False
    validate: bool = False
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

    def observe(self, plans: list[dict], turn: int) -> None:
        if not self.enabled:
            return
        observed = fresh = False
        for plan in plans:
            result = plan["result"]
            name = plan["name"]
            if plan.get("blocked"):
                continue
            if result.status != "ok":
                if name in ("web.search", "web.fetch", "web.request", "code.check"):
                    self.last_failure = name, turn
                continue
            if name in ("fs.write", "fs.edit", "code.patch", "specialist.delegate",
                        "deliver.files", "test.run"):
                fresh = True
                continue
            signals = _signals(name, result)
            if signals is None:
                continue
            observed = True
            for value in signals:
                if not value.strip():
                    continue
                key = _digest(value)
                if key not in self.seen:
                    fresh = True
                    self.recent[name] = turn
                    self.seen[key] = None
                    if len(self.seen) > 256:
                        del self.seen[next(iter(self.seen))]
        if fresh:
            self.stagnant = 0
            self.pending = ""
        if not observed:
            return
        self.observed += 1
        if not fresh:
            self.stagnant += 1
        self.pending = _ADVICE.get(self.stagnant, "")

    def summary(self, rs) -> str:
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
        if not self.pending and self.observed >= 8:
            parts.append("Check what remains unresolved against the request before collecting more.")
        return "\n".join(parts)
