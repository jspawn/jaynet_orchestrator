"""pageindex SDK client — config resolution + lazy client factory.

The `pageindex` pip package (MIT) builds a hierarchical TREE INDEX of a long
document with an LLM; the JayNet brain then navigates that tree via the
doc.* tools (titles/summaries/page ranges → exact pages) instead of
vector-similarity chunk retrieval. Indexing goes through the JayNet LiteLLM
proxy — the SDK's local mode just needs an OpenAI-compatible endpoint.

The SDK is imported INSIDE get_client() so loading the plugin never requires
the package: the manifest's dependency check reports it as missing instead.

Owner scoping (audit 2026-10-05 finding 3): with no storage_path configured,
each web account's indexes live in <data>/pageindex/<owner> — one account's
doc.tree/doc.pages can never resolve another's doc_id. The ownerless
CLI/token path keeps the legacy <data>/pageindex root; indexes built before
the scoping change stay there (reachable from the CLI path; web accounts
re-index on demand — an index is one rebuild from the source PDF).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

_DEFAULTS: dict[str, Any] = {
    "model": "openai/local-specialist",  # litellm model string; the alias after
                                         # openai/ is served by the JayNet proxy
    "storage_path": "",                  # "" = <data>/pageindex[/<owner>]
    "api_base": "",                      # "" = orchestrator.litellm_base
    "api_key": "",                       # "" = $LITELLM_MASTER_KEY or sk-local
    "build_timeout_s": 600,              # killable subprocess cap for doc.index build
}

_BUILD_WORKER = Path(__file__).resolve().parent / "build_worker.py"
_RESULT_PREFIX = "__PAGEINDEX_RESULT__:"
_ERROR_PREFIX = "__PAGEINDEX_ERROR__:"


def _owner_dir(owner: str) -> str:
    """Owner as a safe single path segment (usernames are free-form)."""
    d = re.sub(r"[^A-Za-z0-9_.-]", "_", str(owner or "")).lstrip(".")
    return d or "_"


def delete_owner_storage(config: dict, owner: str) -> str | None:
    """Delete a removed account's index directory (account deletion cleanup —
    web/routes_admin.py). Only for the default per-owner layout: an explicitly
    configured storage_path is a shared, operator-managed location and is
    never touched. An index is one rebuild from the source document, so this
    loses nothing durable. Returns the deleted path or None."""
    if not owner:
        return None
    cfg = ((config or {}).get("plugins") or {}).get("pageindex") or {}
    if str(cfg.get("storage_path") or "").strip():
        return None
    from runtime.paths import DATA
    d = DATA / "pageindex" / _owner_dir(owner)
    if not d.is_dir():
        return None
    shutil.rmtree(d)
    return str(d)


def settings(config: dict, owner: str = "") -> dict:
    cfg = ((config or {}).get("plugins") or {}).get("pageindex") or {}
    out: dict[str, Any] = dict(_DEFAULTS)
    for k in out:
        if k in cfg and cfg[k] is not None:
            out[k] = cfg[k]
    if not str(out["storage_path"] or "").strip():
        from runtime.paths import DATA
        base = DATA / "pageindex"
        out["storage_path"] = str(base / _owner_dir(owner) if owner else base)
    if not str(out["api_base"] or "").strip():
        from runtime.paths import LITELLM_BASE
        out["api_base"] = str(((config or {}).get("orchestrator") or {})
                              .get("litellm_base") or LITELLM_BASE).rstrip("/")
    if not str(out["api_key"] or "").strip():
        # Local servers accept any non-empty key; the proxy may be keyless on
        # localhost (same rule as graphify/model_client).
        out["api_key"] = os.environ.get("LITELLM_MASTER_KEY") or "sk-local"
    return out


class PageIndexError(Exception):
    """Missing SDK, or the client can't be constructed."""


class PageIndexTimeoutError(PageIndexError):
    """doc.index build exceeded its wall-clock cap and its worker was killed."""


def model_alias(config: dict) -> str:
    """The LiteLLM alias indexing traffic goes to. The model string is
    "openai/<alias>" (provider prefix + the alias the JayNet proxy serves) —
    strip the prefix for locality checks."""
    m = str(settings(config)["model"] or "").strip()
    return m.split("/", 1)[-1] if "/" in m else m


def privacy_refusal(config: dict, ctx) -> str | None:
    """Cloud gate on the indexing LLM call path (audit #27 C3): doc.index
    build sends the WHOLE document text to whatever alias
    plugins.pageindex.model names — "nothing leaves the box" only holds while
    that alias is local. A cloud alias follows the core rules
    (runtime/cloud_gate): a private-tainted run without share_private is
    REFUSED here (a tool cannot offer the per-call privacy approval the
    loop's llm.call gate can), and the standard confirm_cloud_calls approval
    is requested earlier via the tool's needs_confirmation. Local aliases
    never gate."""
    from runtime import cloud_gate
    alias = model_alias(config)
    if cloud_gate.is_local_alias(alias, config):
        return None
    return cloud_gate.privacy_refusal(ctx, [alias])


# One client per resolved settings tuple — the SDK holds a storage handle and
# the connection to the proxy, so rebuilding it per call would be wasteful.
_CLIENTS: dict[tuple, Any] = {}


def get_client(config: dict, owner: str = ""):
    try:
        from pageindex import PageIndexClient
    except ImportError as e:
        raise PageIndexError(
            "the 'pageindex' pip package is not installed — run "
            "`pip install pageindex` into the JayNet venv and restart "
            "(see plugins/pageindex/README.md)") from e
    except Exception as e:
        # Present but broken (a dependency of the SDK raising at import time
        # surfaces as something other than ImportError) — report it as a
        # broken install, not as "not installed".
        raise PageIndexError(
            f"the 'pageindex' package failed to import "
            f"({type(e).__name__}: {e}) — the install looks broken; "
            "reinstall it into the JayNet venv and restart "
            "(see plugins/pageindex/README.md)") from e
    s = settings(config, owner)
    key = (s["model"], s["storage_path"], s["api_base"], s["api_key"])
    client = _CLIENTS.get(key)
    if client is None:
        Path(s["storage_path"]).mkdir(parents=True, exist_ok=True)
        client = PageIndexClient(index={
            "model": s["model"],
            "storage_path": s["storage_path"],
            "backend": {"api_base": s["api_base"], "api_key": s["api_key"]},
        })
        _CLIENTS[key] = client
    return client


def build_timeout_s(config: dict, budget=None) -> float:
    """Effective wall-clock cap (seconds) for one `doc.index` build pass.

    Reads `plugins.pageindex.build_timeout_s` (default 600s) and clamps to the
    run's remaining wall-clock budget when one is active, so a stalled PDF
    parser can never outlive the run or hang the server.
    """
    raw = settings(config).get("build_timeout_s", _DEFAULTS["build_timeout_s"])
    try:
        cap = float(raw)
    except (TypeError, ValueError):
        cap = float(_DEFAULTS["build_timeout_s"])
    if cap <= 0:
        cap = float(_DEFAULTS["build_timeout_s"])
    if budget is not None:
        max_wc = float(getattr(budget, "max_wall_clock_s", 0) or 0)
        if max_wc > 0:
            remaining = max_wc - float(getattr(budget, "elapsed_s", 0) or 0)
            if remaining > 0:
                cap = min(cap, max(10.0, remaining))
    return cap


def _parse_worker_output(stdout_text: str, stderr_text: str, rc: int) -> dict:
    for line in reversed(stdout_text.splitlines()):
        if line.startswith(_RESULT_PREFIX):
            data = json.loads(line[len(_RESULT_PREFIX):])
            return data if isinstance(data, dict) else {}
        if line.startswith(_ERROR_PREFIX):
            err = json.loads(line[len(_ERROR_PREFIX):])
            msg = err.get("error") if isinstance(err, dict) else str(err)
            raise PageIndexError(str(msg or "pageindex worker failed"))
    detail = (stderr_text or stdout_text).strip().splitlines()
    tail = detail[-1][:300] if detail else f"exit code {rc}"
    raise PageIndexError(f"pageindex worker exited abnormally ({tail})")


async def _run_build_subprocess(s: dict, pdf_path: str, *,
                                timeout_s: float,
                                worker_script: Path | None = None) -> dict:
    """Execute `submit_document` in a killable subprocess group."""
    from runtime import proc as _proc

    worker = worker_script or _BUILD_WORKER
    Path(s["storage_path"]).mkdir(parents=True, exist_ok=True)
    argv = [
        sys.executable, str(worker),
        "--model", str(s["model"]),
        "--storage-path", str(s["storage_path"]),
        "--api-base", str(s["api_base"]),
        "--pdf", str(pdf_path),
    ]
    from runtime.tool_base import scrub_env
    env = scrub_env(dict(os.environ))
    # Pass api_key via env (never argv) so it stays out of ps listings.
    env["PAGEINDEX_API_KEY"] = str(s["api_key"])
    try:
        rc, out_b, err_b = await _proc.run(argv, env=env, timeout=timeout_s)
    except TimeoutError as exc:
        raise PageIndexTimeoutError(
            f"pageindex build timed out after {int(round(timeout_s))}s "
            "(worker terminated) — for shorter PDFs or if indexing stalls on "
            "this file, use doc.extract instead"
        ) from exc
    out_s = out_b.decode("utf-8", errors="replace")
    err_s = err_b.decode("utf-8", errors="replace")
    return _parse_worker_output(out_s, err_s, rc)


async def submit_document_isolated(config: dict, owner: str, pdf_path: str, *,
                                   budget=None) -> dict:
    """Build a PageIndex tree with a killable subprocess and bounded timeout.

    Validates SDK availability first via `get_client()`. When an in-memory
    test stub sits in `sys.modules["pageindex"]` (no `__file__`), calls it
    in-thread with the same timeout; for the real installed SDK, runs
    `build_worker.py` via `runtime.proc.run` so timeouts/cancellations kill
    the worker process group cleanly instead of leaking a spinning thread.
    """
    client = get_client(config, owner)
    timeout_s = build_timeout_s(config, budget=budget)
    sdk_mod = sys.modules.get("pageindex")
    if sdk_mod is not None and not getattr(sdk_mod, "__file__", None):
        try:
            out = await asyncio.wait_for(
                asyncio.to_thread(client.submit_document, str(pdf_path)),
                timeout=timeout_s)
        except TimeoutError as exc:
            raise PageIndexTimeoutError(
                f"pageindex build timed out after {int(round(timeout_s))}s — "
                "for shorter PDFs or if indexing stalls on this file, use "
                "doc.extract instead"
            ) from exc
        return out if isinstance(out, dict) else {}
    return await _run_build_subprocess(
        settings(config, owner), str(pdf_path), timeout_s=timeout_s)
