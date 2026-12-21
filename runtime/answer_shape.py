"""Conservative, explicit constraints on the shape of a final answer."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

_COUNTS = "one two three four five six seven eight nine ten eleven twelve".split()
_N = r"(?:[1-9][0-9]{0,2}|" + "|".join(_COUNTS) + ")"
_DIRECT = (r"(?:return|give(?: me)?|list|answer(?: with| in)?|write|output|provide|"
           r"respond with|reply with|report|what is|what's) (?:(?:only|just) (?:with )?)?")
_HEX = re.compile(
    _DIRECT + r"(?:(?:the|a|an) )?(?:exactly )?(" + _N + r")[ -]digit "
    r"hex(?:adecimal)?(?: (?:color |colour )?(?:code|value|number|string|color|colour))?"
    r"(?: \(?(without (?:a |the )?(?:# |0x )?prefix|no prefix)\)?)?"
    r"(?: (?:of|for) .+| only)?")
_HEX_DIGITS = re.compile(_DIRECT + r"(?:exactly )?(" + _N + r") hex(?:adecimal)? digits(?: only)?")
_AMBIGUOUS = re.compile(
    r"\b(?:if|unless|when|except|otherwise|and explain|or|instead|at least|at most|up to|between|not)\b")
_LENGTH = re.compile(
    _DIRECT + r"(?:(?:the |your )?(?:final )?(?:answer|result|code) (?:in|as) )?"
    r"(?:a |an |the )?(?:string of )?(?:exactly )?(" + _N + r")[ -](?:plain (?=lines?\b))?(characters?|letters?|digits?|words?|lines?)"
    r"(?: (?:code|string|answer|identifier|id|token|name|summary|response))?(?: only)?")
_COUNT = re.compile(
    _DIRECT + r"(?:a )?(?:(?:comma[ -]separated )?list of )?(?:exactly )?(" + _N + r") "
    r"(?:comma[ -]separated )?(?:items|entries|values|names|cities|numbers|strings|words|"
    r"results|labels|elements|countries|colors|colours|codes|"
    r"[a-z]+ names)(?=$| (?:in|as|separated|only|one per) |,| only$)")
_ORDER = re.compile(r"\b(reverse alphabetical|alphabetical|ascending(?: numerical| numeric)?|"
                    r"descending(?: numerical| numeric)?|numerical ascending|numerical descending) order\b")
_LIST = re.compile(r"\b(?:comma[ -]separated|separated by commas|one per line)\b")
_LIST_START = re.compile(_DIRECT + r"|(?:sort|order|arrange|put) |(?:the )?(?:answer|output) must ")
_NUMERIC = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
_BARE = re.compile(
    r"^(?:(?:answer|respond|reply)(?: with)?|return|give(?: me)?|output|provide) "
    r"(?:(?:only|just) (?:with )?.+|.{1,100} (?:only|alone))$|"
    r"^(?:the |final )?answer only$")
# Match the requested artifact, avoiding scalar requests such as "email address".
_PROSE_ONLY = re.compile(
    _DIRECT + r"(?:(?:a|an|the|your) )?(?:(?:final|revised|rewritten|edited|finished) )?"
    r"(?:prose|e-?mail(?: body)?|letter body|message|reply|story|article|revision|rewrite|draft)"
    r"(?: only| alone)?")
_PAIR = re.compile(r"[^,]+ and [^,]+,? separated by (?:a )?commas?$")
_WRAPPER = re.compile(
    r"^(?:#{1,6}\s|```|(?:the )?(?:final )?(?:answer|result|value)(?: is\b|\s*:)|"
    r"here(?: is|'s) (?:the|your)\b|i (?:found|confirmed|verified|calculated)\b)|"
    r"(?:^|,\s*)(\*{1,2}|_{1,2}|`)[^,\n]+\1(?=,|$)", re.I | re.M)
_NUMBER_ONLY = re.compile(
    r"(?:answer|reply|respond|return|give(?: me)?|output) (?:with )?(?:only |just )?"
    r"(?:with )?(?:the |a )?(?:number|integer|numeric value|decimal)(?: only| alone)?$")


def _bare_directive(line: str) -> bool:
    if _AMBIGUOUS.search(line) or re.search(
            r"\b(?:where|which|program|function|script|markdown|paragraph|"
            r"essay|explanation of|code block|poem|report on|table|source code|patch|diff|file|query)\b", line):
        return False
    return bool(_BARE.fullmatch(line))


def _number(raw: str) -> int:
    return int(raw) if raw.isdigit() else _COUNTS.index(raw) + 1


@dataclass(frozen=True)
class AnswerShape:
    width: int = 0
    unit: str = ""
    bare_hex: bool = False
    count: int = 0
    separator: str = ""
    order: str = ""
    answer_only: bool = False
    numeric_only: bool = False
    prose_only: bool = False

    @classmethod
    def parse(cls, lines: list[str]) -> AnswerShape:
        widths = set()
        counts = set()
        separators = set()
        orders = set()
        strict = [line for line in lines if _bare_directive(line)]
        for line in strict:
            if line.count(" and ") == 1 and _PAIR.fullmatch(line):
                counts.add(2)
                separators.add(",")
        for line in lines:
            if _AMBIGUOUS.search(line):
                continue
            # A question may begin with context, e.g. "After moving, what is ...?"
            question = line.rpartition(", what is ")
            direct = "what is " + question[2] if question[1] else line
            if m := _HEX.fullmatch(direct):
                widths.add((_number(m[1]), "hex", bool(m[2])))
            elif m := _HEX_DIGITS.fullmatch(line):
                widths.add((_number(m[1]), "hex", True))
            elif m := _LENGTH.fullmatch(line):
                widths.add((_number(m[1]), m[2].rstrip("s"), False))
            if (not _LIST_START.match(line)
                    or re.search(r"\b(?:where|that|which|program|function|script|algorithm|json|table|sentence)\b", line)):
                continue
            if (m := _COUNT.match(line)) and ("words" not in m[0] or _LIST.search(line)):
                counts.add(_number(m[1]))
            for sep in _LIST.findall(line):
                separators.add("\n" if sep == "one per line" else ",")
            if m := _ORDER.search(line):
                orders.add(m[1])
            elif re.search(r"\balphabetically(?:,|$)", line):
                orders.add("alphabetical")
        if len(widths) > 1 or len(counts) > 1 or len(separators) > 1 or len(orders) > 1:
            return cls()
        width, unit, bare_hex = next(iter(widths), (0, "", False))
        sep = next(iter(separators), "")
        count = next(iter(counts), 0)
        if not orders and not count:
            sep = ""
        return cls(width, unit, bare_hex, count, sep, next(iter(orders), ""),
                   answer_only=bool(strict),
                   prose_only=any(_PROSE_ONLY.fullmatch(line) for line in strict),
                   numeric_only=any(_NUMBER_ONLY.fullmatch(line) for line in strict))

    def labels(self) -> list[str]:
        labels = []
        if self.answer_only:
            labels.append("answer only, without labels, Markdown or explanation")
        if self.width:
            unit = "hex digit" if self.unit == "hex" else self.unit
            unit += "s" if self.width != 1 else ""
            labels.append(f"exactly {self.width} {unit}" + (" without prefix" if self.bare_hex else ""))
        if self.count:
            labels.append(f"exactly {self.count} item" + ("s" if self.count != 1 else ""))
        if self.order:
            labels.append(f"{self.order} order")
        return labels

    def _width_issue(self, value: str) -> str:
        if self.unit == "hex":
            digits = value if self.bare_hex else re.sub(r"^(?:#|0[xX])", "", value)
            if len(digits) != self.width or not re.fullmatch(r"[a-fA-F0-9]+", digits):
                suffix = " without a prefix" if self.bare_hex else ""
                return f"Return exactly {self.width} hexadecimal digits{suffix}."
        elif self.width:
            size = len(value)
            if self.unit == "word":
                size = len(value.split())
            elif self.unit == "line":
                size = len(value.splitlines())
            elif self.unit == "digit" and not (value.isascii() and value.isdigit()):
                size = -1
            elif self.unit == "letter" and not value.isalpha():
                size = -1
            if size != self.width:
                return f"Return exactly {self.width} {self.unit}" + ("s." if self.width != 1 else ".")
        return ""

    def bare_issue(self, raw: str, *, words: bool) -> str:
        """Check raw text only for explicit answer-only instructions."""
        if self.numeric_only and not words and not _NUMERIC.fullmatch(raw):
            return "Return just the number without a label or explanation."
        multiline = self.prose_only or self.unit == "line" or self.separator == "\n" or (
            self.count and not self.separator)
        if (_WRAPPER.search(raw) or (not multiline and "\n" in raw)
                or (not self.prose_only and re.search(r"(?i)\s(?:because|as explained above)\s", raw))):
            return "Return only the requested value without Markdown, labels or explanations."
        return ""

    def violation(self, value: str) -> str:
        if issue := self._width_issue(value):
            return issue
        if not (self.order or self.count):
            return ""
        sep = self.separator
        if not sep:
            sep = "\n" if "\n" in value else ","
        items = [x.strip() for x in value.split(sep)]
        if self.count and (len(items) != self.count or not all(items)):
            return f"Return exactly {self.count} nonempty items." if self.count != 1 else "Return one item."
        if self.separator == "," and len(items) == 1 and "\n" in value:
            return "Separate the final items with commas."
        if self.separator == "\n" and len(items) == 1 and "," in value:
            return "Put one item on each line."
        if not self.order or len(items) < 2:
            return ""
        if sep == "\n":
            items = [re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", item) for item in items]
        if "alphabetical" in self.order:
            keys = [x.casefold() for x in items]
            ordered = keys == sorted(keys, reverse="reverse" in self.order)
        elif all(_NUMERIC.fullmatch(x) for x in items):
            numbers = [Decimal(x) for x in items]
            ordered = numbers == sorted(numbers, reverse="descending" in self.order)
        else:
            return ""
        if not ordered:
            return f"Put the final items in {self.order} order."
        return ""
