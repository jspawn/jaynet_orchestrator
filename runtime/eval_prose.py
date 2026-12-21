"""Opt-in literal writing checks, independent of subjective review."""
import re
import unicodedata


def _fold(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _contains(text: str, phrase: str) -> bool:
    needle = _fold(phrase)
    return bool(re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", text))


_SIGNATURE = re.compile(
    r"(?:^|\n)[ \t]*(?:cheers|thanks|thank you|best(?: wishes| regards)?|regards|warmly|"
    r"kind regards|sincerely|yours truly)[,!]?[ \t]*(?:\n[ \t]*|,[ \t]+)"
    r"[^\W\d_][\w'’.-]*(?:[ \t]+[\w'’.-]+){0,3}[ \t]*$", re.I)


def prose_failures(rules: dict, answer: str) -> list[str]:
    if not answer.strip():
        return ["empty final prose"]
    text = _fold(answer)
    failures = []
    for label, choices in rules.get("facts", {}).items():
        if not any(_contains(text, phrase) for phrase in choices):
            failures.append(f"missing phrase for {label}")
    for phrase in rules.get("forbidden", []):
        if _contains(text, phrase):
            failures.append(f"forbidden phrase {phrase!r}")
    count = len(answer.split())
    if rules.get("min_words") and count < rules["min_words"]:
        failures.append(f"{count} words below minimum {rules['min_words']}")
    if rules.get("max_words") and count > rules["max_words"]:
        failures.append(f"{count} words above maximum {rules['max_words']}")
    if rules.get("unsigned") and _SIGNATURE.search(answer.strip()):
        failures.append("unexpected named sign-off")
    return failures
