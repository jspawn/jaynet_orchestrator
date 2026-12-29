"""Verified public research in an isolated, non-executable eval workspace."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import tempfile
import threading
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from . import cloud_gate
from .research_board import ResearchBoard
from .tool_base import work_roots

_PUBLIC_SOURCE = "https://openaipublic.blob.core.windows.net/simple-evals/browse_comp_test_set.csv"
_CHECK_MARKER = re.compile(r"\|\s*check\s*:", re.IGNORECASE)
_OFFICIAL_LOCK = threading.Lock()


def _digest(case):
    return hashlib.sha256(json.dumps(case.to_dict(), sort_keys=True).encode()).hexdigest()


@lru_cache(maxsize=1)
def _official_cases_cached():
    """Keep only hashes in memory, never a second answer store or model context."""
    from plugins.benchlab import importer

    from .eval_cases import parse_case
    if importer.BROWSECOMP_CSV_URL != _PUBLIC_SOURCE:
        raise ValueError("Public research requires the official BrowseComp source")
    rows, _ = importer.browsecomp_cases(limit=10000)
    return {r["id"]: _digest(parse_case(r["id"], json.dumps(r, ensure_ascii=False), "custom")) for r in rows}


def _official_cases():
    with _OFFICIAL_LOCK:
        return _official_cases_cached()


_official_cases.cache_clear = _official_cases_cached.cache_clear  # type: ignore[attr-defined]


def approve(cases):
    """Called only from explicit Admin launches, before entering any eval run."""
    if not cases or any(not re.fullmatch(r"bc-[0-9]{4}", c.id) for c in cases):
        raise ValueError("Select only unmodified BrowseComp cases for public research")
    official = _official_cases()
    if any(_digest(c) != official.get(c.id) for c in cases):
        raise ValueError("Selection differs from the official BrowseComp import")
    return [replace(c, public_digest=official[c.id]) for c in cases]


def research_case(case):
    return bool(case.public_digest or {"browsecomp", "research"}.intersection(case.tags))


def select_cases(cases, runtime, variants, mode):
    """Auto verifies each eligible case independently. True requires the entire selection."""
    if mode is False:
        return cases
    if mode is True:
        approved = approve(cases)
        for variant in variants:
            validate(approved[0], runtime, variant)
        return approved
    candidates = {c.id for c in cases if "browsecomp" in c.tags and re.fullmatch(r"bc-[0-9]{4}", c.id)}
    if not candidates:
        return cases
    try:
        for variant in variants:
            _validate_variant(runtime, variant)
        official = _official_cases()
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "BrowseComp verification unavailable (%s), using standard privacy", type(exc).__name__)
        return cases
    return [replace(c, public_digest=official[c.id])
            if c.id in candidates and _digest(c) == official.get(c.id) else c
            for c in cases]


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
    _validate_variant(runtime, variant)


def _validate_variant(runtime, variant):
    alias = (variant or {}).get("model") or getattr(runtime, "model", None)
    if not cloud_gate.is_local_alias(alias, runtime.config):
        # Only the isolated CLI runtime can authorize a pinned cloud transport.
        # No web variant, model alias or configuration flag grants this capability.
        from .eval_solo import SoloRuntime
        if type(runtime) is not SoloRuntime or not runtime.permits(variant):
            raise ValueError("Public research requires a local brain")
    if any((variant or {}).get(k) for k in ("guards_off", "experiment_overlay", "base_system")):
        raise ValueError("Public research cannot use guard or prompt overrides")


def _todos_has_check(args: dict) -> bool:
    if str(args.get("action") or "").strip().lower() == "verify" or args.get("check"):
        return True
    if _CHECK_MARKER.search(str(args.get("title") or "")):
        return True
    for req in args.get("requirements") or ():
        if _CHECK_MARKER.search(str(req)):
            return True
    for item in args.get("items") or ():
        if isinstance(item, dict):
            if item.get("check") or _CHECK_MARKER.search(str(item.get("title") or "")):
                return True
        elif _CHECK_MARKER.search(str(item)):
            return True
    return False


def _read_only(name, args):
    if name == "todos":
        return not _todos_has_check(args)
    if name == "web.request":
        allowed_req = {"url", "method", "max_chars", "timeout_s", "offset"}
        if any(k not in allowed_req and v not in (None, "", {}, [])
               for k, v in args.items()):
            return False
        if str(args.get("method") or "GET").upper() not in ("GET", "HEAD"):
            return False
    if name == "web.extract":
        max_pages = 1 if args.get("max_pages") is None else args.get("max_pages")
        if args.get("render") or args.get("page_url") or max_pages != 1:
            return False
    if name in ("web.request", "web.fetch", "web.extract"):
        try:
            parsed = urlsplit(str(args.get("url") or ""))
            return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
                    and parsed.username is None and not args.get("js"))
        except ValueError:
            return False
    return not any(args.get(k) for k in ("verify", "isolated", "resume_id", "allow_test_edits"))


def public_request_read(name, args):
    """Only isolated, anonymous web requests have read-only dispatch semantics."""
    return (name == "web.request" and current() is not None and isinstance(args, dict)
            and _read_only(name, args))


def public_web_config(config=None):
    """Keep search probes and isolated workers on the same permitted backends."""
    settings = (config or {}).get("eval") or {}
    engines = settings.get("public_search_fallback_engines", "")
    return {"browser_search": False, "tavily_enabled": False,
            "searxng_fallback_engines": engines, "research_relevance": True}


@dataclass
class Privacy:
    public: bool = False
    research: bool = False
    workers: int = 0
    board: ResearchBoard = field(default_factory=ResearchBoard, repr=False)
    # Only the verified harness can grant a placement attempt. Never inherited
    # by ordinary runs or controlled through the model's fanout arguments.
    swarm_pending: bool = False
    question: str = ""
    worker_roots: set[Path] = field(default_factory=set)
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
            # Dispatch can latch the first denial before its event. Nested calls
            # can also surface a denial directly through a worker's tool result.
            self.blocked = 1 if self.research else self.blocked + 1

    def summary(self):
        return {"policy": "public-research" if self.public else "standard",
                "first_private_tool": self.first, "from_child": self.child,
                "blocked_calls": self.blocked, "restricted_calls": self.restricted}

    def bind(self, sandbox, overrides, config=None):
        self.root = Path(sandbox).resolve() / "public"
        self.root.mkdir(mode=0o700)
        self.swarm_pending = bool(self.public and self.research and
                                  (config or {}).get("eval", {}).get("public_auto_swarm", True))
        overrides["architect_mode"] = "direct"
        overrides["router_controls"] = {"disable_fallbacks": True}
        overrides["tools_patch"].update({
            "web": public_web_config(config),
            "code": {"delegate": {"auto_verify": False, "isolated": False, "verify": None}},
        })
        overrides["config_patch"]["agent"] = {
            "verify_delegate_authored_check": False,
            "verify_delegate_review": False,
            "ledger_checks": False,
            "ledger_commits": False,
        }
        overrides["config_patch"]["models"] = {"model_scope": "local"}
        return str(self.root)

    def worker_root(self, parent):
        """Only the harness can allocate child roots. The case owns cleanup."""
        base = Path(parent).resolve()
        if base != self.root and base not in self.worker_roots:
            raise ValueError("Unregistered research workspace")
        path = Path(tempfile.mkdtemp(prefix="worker-", dir=base))
        self.worker_roots.add(path)
        return path

    def confined(self, ctx):
        if self.root is None or ctx.owner != "_eval" or ctx.share_private or ctx.extra_roots:
            return False
        if not ctx.work_root:
            return False
        root = Path(ctx.work_root).resolve()
        if root != self.root and root not in self.worker_roots:
            return False
        return root.is_dir() and root.is_relative_to(self.root) and all(
            r.is_relative_to(root) for r in work_roots(ctx))

    def guard(self, name, tool, args, ctx):
        from .eval_integrity import IntegrityRefusal
        if name.startswith("web.") and (self.first or ctx.private_taint):
            self.blocked = 1
            return IntegrityRefusal(status="error", result=None, tool_name=name,
                                    error="Public research stopped web access after private data.")
        if (name in self.allowed and type(tool) is implementations().get(name)
                and self.confined(ctx) and _read_only(name, args)):
            return None
        self.restricted += 1
        return IntegrityRefusal(status="error", result=None, tool_name=name,
                                error="Unavailable in isolated public research. "
                                "Use anonymous GET or HEAD, no JS, single pages, "
                                "plain todos without checks and fresh workers without resumes.")

    def _result_in_root(self, name, result, ctx) -> bool:
        if name not in {"fs.read", "fs.list", "fs.write"} or not isinstance(result.result, dict):
            return True
        path = result.result.get("path")
        if not path or self.root is None:
            return True
        try:
            return Path(str(path)).resolve().is_relative_to(Path(ctx.work_root).resolve())
        except (OSError, ValueError):
            return False

    def scratch_result(self, name, result, ctx):
        """Only replace class defaults. Never clear explicit taint or sensitive child output."""
        private = (ctx.config.get("privacy") or {}).get("private_tool_namespaces") or []
        payload = result.result if isinstance(result.result, dict) else {}
        child_tainted = bool(payload.get("private_tainted")) or any(
            isinstance(c, dict) and c.get("private_tainted")
            for c in (payload.get("children") or ()))
        return (name in {"fs.read", "fs.list", "fs.write", "agent.spawn", "agent.fanout",
                         "code.delegate", "specialist.delegate"}
                and name.split(".")[0] not in private and self.first is None
                and result.status in ("ok", "error") and not result.private
                and not child_tainted and not result.images
                and not ctx.private_taint and self.confined(ctx)
                and self._result_in_root(name, result, ctx))


def active_research():
    from . import eval_integrity
    state = eval_integrity.ACTIVE.get()
    return state.privacy if state and state.privacy.research else None


def current():
    from .eval_integrity import ACTIVE
    state = ACTIVE.get()
    return state.privacy if state and state.privacy.public else None
