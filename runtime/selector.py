"""Per-run tool selection.

Decide ONCE per request which tools to expose to the orchestrator, then freeze
that set for the whole run. Freezing is the point: the tool schemas are a stable
prefix, so a fixed set stays prompt-cache-friendly. The bounded exception is
`tools.load`: the model may explicitly pull in more categories mid-run (capped,
each load busts the prefix cache once) when this initial guess missed.

Modes (config: tool_selection.mode):
  all     - expose everything (default; zero behaviour change)
  static  - expose only the caller-provided allowlist (--tools); else all
  auto    - deterministic keyword->namespace heuristic on the user message,
            plus a configured always-on core set. No extra LLM call, so the
            decision is cheap, reproducible, and cache-stable within a run.

An explicit caller allowlist (e.g. `--tools web,code`) always wins, regardless
of mode. Namespace shorthands expand: `web` -> every `web.*` tool.
"""

from __future__ import annotations

import logging

from .registry import ToolRegistry

log = logging.getLogger(__name__)

# Friendly category names → tool namespaces. This is the vocabulary the gate
# prompt's tools table and the tools.load description advertise; without it a
# model typing `tools.load("coding")` hits "unknown tool or category" exactly
# when it needs the escape hatch. Keep in sync with prompts/orchestrator-gate.md.
# git/schedule/chain/mcp resolve as namespaces directly and need no alias.
CATEGORY_ALIASES: dict[str, list[str]] = {
    "coding":       ["code", "lint", "test", "architect"],
    "files":        ["fs", "archives", "pdf"],
    "research":     ["research", "web", "arxiv", "browser"],
    "infra":        ["serve", "model", "ops", "job", "eval", "council"],
    "knowledge":    ["rag", "kg", "memory", "docs"],
    "verification": ["verify", "trace"],
    "integration":  ["chain", "mcp"],
}


class ToolSelector:
    def __init__(self, registry: ToolRegistry, config: dict):
        self.registry = registry
        sel = config.get("tool_selection") or {}
        self.mode: str = sel.get("mode", "all")
        # Namespaces always exposed in `auto` mode. `llm` by default because
        # delegating to cloud models is the orchestrator's primary job —
        # hiding it would cripple the model more than it would save.
        self.core: set[str] = set(sel.get("core_namespaces", ["llm"]))
        # {namespace: [keyword, ...]} — if any keyword appears in the user
        # message, that namespace's tools are added (auto mode).
        self.keywords: dict[str, list[str]] = sel.get("keyword_namespaces", {})
        # Keywords that mean "exercise everything" (e.g. selftest) — auto mode
        # then exposes ALL tools, since a subset would strand producer/consumer
        # chains (fs.read without fs.write) and make the test meaningless.
        self.full_keywords: list[str] = [k.lower() for k in sel.get("full_toolset_keywords", [])]
        # Optional hard cap on number of tools exposed (None = unlimited).
        self.max_tools: int | None = sel.get("max_tools")

    def select(self, user_message: str, requested: list[str] | None = None,
               disabled: set[str] | None = None,
               history_hint: str | None = None,
               mode: str | None = None) -> list[str] | None:
        """Return a frozen allowlist of tool names, or None meaning 'all tools'.

        Called once, before the loop starts. The result is held constant for the
        whole run so the tool-schema prefix never changes mid-conversation.

        `requested` distinguishes "no preference" (None → auto/all per mode)
        from an explicit list — an explicitly EMPTY list (or one matching
        nothing known) returns [], i.e. no tools at all, never 'all'.

        `history_hint` (auto mode only): bounded text from the chat's recent
        turns, keyword-matched the same way as the message. Keeps a namespace
        sticky across a conversation — a follow-up like "now their email"
        carries no keyword, but the earlier "query the ERP" turn does (live
        2026-10-14: the follow-up re-selected from scratch, the brain knew
        erp_demo.search from the transcript, couldn't call it, and burned 24
        turns trying to execute it as shell code).

        disabled: globally disabled tools to exclude even in auto mode.
        mode: optional per-preset override; an explicit allowlist still wins.
        """
        names = [t.name for t in self.registry.all()]
        if disabled:
            names = [n for n in names if n not in disabled]
        mode = mode or self.mode

        if requested is not None:           # explicit allowlist always wins
            allow = self._expand(requested, names)
            chosen_via = "static"
            self._diag = {"via": "static", "requested": requested}
        elif mode == "auto":
            msg = (user_message or "").lower()
            full_hit = next((k for k in self.full_keywords if k in msg), None)
            if full_hit:
                # "Test everything" request: expose the full set (minus disabled).
                self._diag = {"via": "auto", "full_toolset": full_hit}
                log.info("Tool selection (auto): full toolset, keyword %r (%d tools)",
                         full_hit, len(names))
                return names
            allow, diag = self._auto(user_message, names, history_hint)
            chosen_via = "auto"
            self._diag = diag
        else:                               # "all" or "static" without a list
            if disabled:
                # Returning None here would mean "every tool" downstream, silently
                # dropping the disabled filter — materialize the set minus disabled.
                self._diag = {"via": mode, "note": "all minus disabled"}
                log.info("Tool selection (%s): %d/%d tools (disabled filtered)",
                         mode, len(names), len(self.registry.all()))
                return names
            self._diag = {"via": mode, "note": "no filtering"}
            return None

        # Preserve registry order, drop anything unknown, apply optional cap.
        ordered = [n for n in names if n in allow]
        # Hidden legacy aliases yield to their canonical twin BEFORE the cap:
        # the alias exists so old saved payloads keep working, but the
        # model-facing vocabulary is the canonical name (live: the cap cut
        # specialist.delegate and kept code.delegate, so a prompt saying
        # "use specialist.delegate" had no such tool and the brain
        # agent.spawn'd instead — right model, wrong lane, no delegate
        # budget/verify).
        _tools_all = self.registry.all()
        _canon_by_cls = {type(t): t.name for t in _tools_all
                         if t.name in names
                         and not getattr(t, "hidden", False)}
        _canon: dict[str, str] = {}
        for t in _tools_all:
            if getattr(t, "hidden", False):
                for base in type(t).__mro__[1:]:
                    if base in _canon_by_cls:
                        _canon[t.name] = _canon_by_cls[base]
                        break
        if _canon:
            ordered = list(dict.fromkeys(_canon.get(n, n) for n in ordered))
        if self.max_tools:
            ordered = ordered[: self.max_tools]

        log.info("Tool selection (%s): %d/%d tools -> %s",
                 chosen_via, len(ordered), len(names), ordered)
        if not ordered:
            if requested is not None:
                # An explicit list that selects nothing (empty, or nothing but
                # unknown names) means NO tools — never widen it to 'all', or a
                # sub-agent's narrowed set would escalate past its parent's.
                self._diag["fallback"] = "empty"
                return []
            # An empty AUTO selection would leave the model with no tools at
            # all; fall back to 'all' rather than strand it.
            self._diag["fallback"] = "empty→all"
            return names if disabled else None
        return ordered

    # ---------- internals ----------

    def _expand(self, requested: list[str], names: list[str]) -> set[str]:
        """Expand a caller list of exact names, namespace shorthands, and
        category aliases (the vocabulary the gate prompt's tools table and
        tools.load advertise: coding, files, research, ...)."""
        allow: set[str] = set()
        valid_ns = {n.split(".", 1)[0] for n in names}
        for raw in requested:
            item = raw.strip()
            if not item:
                continue
            # Category alias → its namespaces, then those expand below.
            targets = CATEGORY_ALIASES.get(item, [item])
            for t in targets:
                if t in names:                      # exact tool name
                    allow.add(t)
                elif t in valid_ns:                 # namespace shorthand
                    allow.update(n for n in names if n.split(".", 1)[0] == t)
                else:
                    log.warning("Requested tool/namespace not found: %s", t)
        return allow

    def _auto(self, user_message: str, names: list[str],
              history_hint: str | None = None) -> tuple[set[str], dict]:
        """Deterministic heuristic: core namespaces + keyword-triggered ones.

        core_namespaces can contain both namespace prefixes (e.g. 'web') that
        expand to all web.* tools, and exact tool names (e.g. 'web.search').
        Keywords match the message first, then the bounded history hint — a
        history hit is marked 'ns (history)' in the diagnostics and counts
        against the trivial fast-path the same as a message hit (the context
        carries the tools even when the follow-up phrasing doesn't).

        Returns (allowed_set, diagnostics_dict).
        """
        msg = (user_message or "").lower()
        hint = (history_hint or "").lower()
        allow: set[str] = set()
        core_matched: list[str] = []
        core_missed: list[str] = []
        for c in self.core:
            if "." in c:                            # exact tool name
                if c in names:
                    allow.add(c)
                    core_matched.append(c)
                else:
                    core_missed.append(c)
            else:                                   # namespace prefix
                expanded = [n for n in names if n.split(".", 1)[0] == c]
                allow.update(expanded)
                if expanded:
                    core_matched.append(f"{c}→{len(expanded)}")
                else:
                    core_missed.append(c)
        kw_triggered: dict[str, str] = {}
        for ns, kws in self.keywords.items():
            for kw in (kws or []):      # None tombstone / empty list: skip
                kwl = kw.lower()
                if kwl in msg:
                    kw_triggered[ns] = kw
                elif hint and kwl in hint:
                    kw_triggered[ns] = f"{kw} (history)"
                else:
                    continue
                allow.update(n for n in names if n.split(".", 1)[0] == ns)
                break  # one keyword is enough per namespace
        # If no keywords triggered and the message is short, this is likely a
        # simple question — strip to a minimal set (no fs, no memory writes) for
        # fastest possible prefill.
        trivial = not kw_triggered and len(msg.split()) <= 20
        if trivial:
            # Keep only the absolute essentials for a conversational reply
            # (tools.load stays: it is the escape hatch when "trivial" mis-scored)
            minimal = {"web.search", "web.fetch", "ask.user", "skill.list",
                       "skill.load", "llm.call", "deliver.files", "note.set",
                       "memory.search", "todos", "run.badge", "tools.load"}
            allow = {t for t in allow if t in minimal}
        diag = {
            "via": "auto",
            "trivial": trivial,
            "core_count": len([c for c in core_matched if "→" not in c]) + sum(int(c.split("→")[1]) for c in core_matched if "→" in c),
            "core_matched": core_matched,
            "core_missed": core_missed,
            "kw_triggered": kw_triggered,
            "total": len(allow),
        }
        return allow, diag
