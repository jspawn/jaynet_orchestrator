"""Opt-in public research in an isolated, non-executable eval workspace."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from . import cloud_gate
from .tool_base import ToolResult, work_roots

_PUBLIC_SOURCE = "https://openaipublic.blob.core.windows.net/simple-evals/browse_comp_test_set.csv"


def _digest(case):
    return hashlib.sha256(json.dumps(case.to_dict(), sort_keys=True).encode()).hexdigest()


@lru_cache(maxsize=1)
def _official_cases():
    """Keep only hashes in memory, never a second answer store or model context."""
    from plugins.benchlab import importer

    from .eval_cases import parse_case
    if importer.BROWSECOMP_CSV_URL != _PUBLIC_SOURCE:
        raise ValueError("Public research requires the official BrowseComp source")
    rows, _ = importer.browsecomp_cases(limit=10000)
    return {r["id"]: _digest(parse_case(r["id"], json.dumps(r, ensure_ascii=False), "custom")) for r in rows}


def approve(cases):
    """Called only from explicit Admin launches, before entering any eval run."""
    if not cases or any(not re.fullmatch(r"bc-[0-9]{4}", c.id) for c in cases):
        raise ValueError("Select only unmodified BrowseComp cases for public research")
    official = _official_cases()
    if any(_digest(c) != official.get(c.id) for c in cases):
        raise ValueError("Selection differs from the official BrowseComp import")
    return [replace(c, public_digest=official[c.id]) for c in cases]


@lru_cache(maxsize=1)
def implementations():
    # Match the implementation as well as its name. No plugin or stub overrides.
    from tools.agent.fanout import AgentFanout
    from tools.agent.spawn import AgentSpawn
    from tools.agent.todos import TodosTool
    from tools.code.delegate import CodeDelegate
    from tools.fs.ops import FsList, FsRead, FsWrite
    from tools.specialist.delegate import SpecialistDelegate
    from tools.web.extract import WebExtract
    from tools.web.request import WebRequest
    from tools.web.search_fetch import WebFetch, WebSearch
    return {cls.name: cls for cls in (AgentFanout, AgentSpawn, TodosTool, CodeDelegate,
            FsList, FsRead, FsWrite, SpecialistDelegate, WebExtract, WebRequest, WebFetch, WebSearch)}


def validate(case, runtime, variant):
    if not case.public_digest:
        return
    if _digest(case) != case.public_digest or _official_cases().get(case.id) != case.public_digest:
        raise ValueError("Public case changed after verification")
    alias = (variant or {}).get("model") or getattr(runtime, "model", None)
    if not cloud_gate.is_local_alias(alias, runtime.config):
        raise ValueError("Public research requires a local brain")
    if any((variant or {}).get(k) for k in ("guards_off", "experiment_overlay", "base_system")):
        raise ValueError("Public research cannot use guard or prompt overrides")


def _read_only(name, args):
    if name == "web.request":
        if set(args) - {"url", "method", "max_chars", "timeout_s", "offset"}:
            return False
        if str(args.get("method", "GET")).upper() not in ("GET", "HEAD"):
            return False
    if name == "web.extract" and (args.get("render") or args.get("page_url")
                                  or args.get("max_pages", 1) != 1):
        return False
    if name in ("web.request", "web.fetch", "web.extract"):
        try:
            parsed = urlsplit(str(args.get("url") or ""))
            return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
                    and parsed.username is None and not args.get("js"))
        except ValueError:
            return False
    return not any(args.get(k) for k in ("verify", "isolated", "resume_id", "allow_test_edits"))


@dataclass
class Privacy:
    public: bool = False
    root: Path | None = None
    allowed: frozenset[str] = field(default_factory=frozenset)
    first: str | None = None
    child: bool = False
    blocked: int = 0
    restricted: int = 0

    def observe(self, depth, event):
        if event.get("private") and self.first is None:
            self.first = event.get("tool") or "unknown"
            self.child = depth > 0
        if str(event.get("error") or "").startswith("blocked by privacy"):
            self.blocked += 1

    def summary(self):
        return {"policy": "public-research" if self.public else "standard",
                "first_private_tool": self.first, "from_child": self.child,
                "blocked_calls": self.blocked, "restricted_calls": self.restricted}

    def bind(self, sandbox, overrides):
        self.root = Path(sandbox).resolve() / "public"
        self.root.mkdir(mode=0o700)
        overrides["architect_mode"] = "direct"
        overrides["router_controls"] = {"disable_fallbacks": True}
        overrides["tools_patch"].update({
            "web": {"browser_search": False, "tavily_enabled": False},
            "code": {"delegate": {"auto_verify": False, "isolated": False}},
        })
        overrides["config_patch"]["agent"] = {
            "verify_delegate_authored_check": False, "verify_delegate_review": False}
        return str(self.root)

    def confined(self, ctx):
        if self.root is None or ctx.owner != "_eval" or ctx.share_private or ctx.extra_roots:
            return False
        if not ctx.work_root or Path(ctx.work_root).resolve() != self.root:
            return False
        return self.root.is_dir() and all(r.is_relative_to(self.root) for r in work_roots(ctx))

    def guard(self, name, tool, args, ctx):
        if name.startswith("web.") and (self.first or ctx.private_taint):
            self.blocked += 1
            return ToolResult(status="error", result=None, tool_name=name,
                              error="Public research stopped web access after private data.")
        if (name in self.allowed and type(tool) is implementations().get(name)
                and self.confined(ctx) and _read_only(name, args)):
            return None
        self.restricted += 1
        return ToolResult(status="error", result=None, tool_name=name,
                          error="Unavailable in isolated public research. Use anonymous web reads and scratch notes.")

    def scratch_result(self, name, result, ctx):
        """Only replace class defaults. Never clear explicit taint or sensitive child output."""
        private = (ctx.config.get("privacy") or {}).get("private_tool_namespaces") or []
        return (name in {"fs.read", "fs.list", "fs.write", "agent.spawn", "agent.fanout",
                         "code.delegate", "specialist.delegate"}
                and name.split(".")[0] not in private and self.first is None
                and result.status == "ok" and not result.private and not result.images
                and not ctx.private_taint and self.confined(ctx))


def current():
    from .eval_integrity import ACTIVE
    state = ACTIVE.get()
    return state.privacy if state and state.privacy.public else None
