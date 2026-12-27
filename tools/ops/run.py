"""ops.run — a TRUSTED, gated command path for validating/operating the live system.

Unlike code.run (sandboxed: no network, no project venv) this runs a command
directly on the host with the project venv on PATH and loopback network — for
self-validation only: running the project's own tests, curling local services
(the LiteLLM proxy), checking systemd/GPU state.

Guardrails (defence in depth):
  * `requires_confirmation` — the operator approves every call.
  * program allowlist (config `tools.ops.allow`) — argv[0] must be on it.
  * NO shell — argv is exec'd directly (shlex.split), and any shell metacharacter
    (; | & $ ` < > \\ newline) is rejected, so a command can't chain past the
    allowlisted program.
  * network tools (curl/wget/…) are restricted to loopback URLs.
  * bounded wall-clock timeout.
Guardrails are about what the MODEL can reach unprompted — the default
allowlist still includes interpreters (python/python3/pytest/uv), so an
approved Python can run arbitrary code with network access. The confirmation
prompt is the real gate: read the command you approve.
"""

from __future__ import annotations

import asyncio  # noqa: F401 — test seam: tests monkeypatch create_subprocess_exec via this module
import os
import re
import shlex
import time
from urllib.parse import urlparse

import httpx

from runtime.proc import run as proc_run
from runtime.tool_base import Tool, ToolContext, ToolResult, scrub_env

_METACHARS = set(";|&$`<>\n\\")
_NET_PROGS = {"curl", "wget", "http", "https", "httpie"}
_LOOPBACK = {"127.0.0.1", "localhost", "::1", "0.0.0.0", ""}
_DEFAULT_ALLOW = ["pytest", "python", "python3", "curl", "systemctl", "rocm-smi",
                  "nvidia-smi", "ss", "journalctl", "cat", "grep", "ls", "uv"]

# Scheme-less targets a net tool would still connect to (curl/wget happily fetch
# `curl 10.0.0.1:8080`): a bare IP literal, host:port, or host/path. A bare word
# with neither port nor path (e.g. `-o out.json`) is NOT treated as a target.
_SCHEMALESS_TARGET = re.compile(
    r"^(?:\[(?P<ip6>[0-9a-fA-F:]+)\](?::\d+)?(?:/\S*)?"
    r"|(?P<ip4>\d{1,3}(?:\.\d{1,3}){3})(?::\d+)?(?:/\S*)?"
    r"|(?P<host>[A-Za-z0-9][A-Za-z0-9.-]*)(?::\d+(?:/\S*)?|/\S+))$")


def _arg_host(a: str) -> str | None:
    """Host of a network-target arg, including --url=/--proxy= forms."""
    key, sep, value = a.partition("=")
    if key in {"--resolve", "--connect-to", "--config", "--proxy", "--doh-url",
               "--preproxy", "--location", "--location-trusted", "--proxy1.0",
               "--socks4", "--socks5", "--socks4a", "--socks5-hostname"} or re.match(r"^-[^-]*[KxL]", a):
        return "unsafe-custom-route"
    if sep and key == "--url":
        a = value
    if re.match(r"[a-z][a-z0-9+.-]*://", a, re.I):
        try:
            url = urlparse(a)
            if url.scheme in {"http", "https"} and url.hostname:
                return url.hostname
        except ValueError:
            pass
        return "unsafe-scheme"
    m = _SCHEMALESS_TARGET.match(a)
    if m:
        return m.group("ip6") or m.group("ip4") or m.group("host")
    return None


def _cfg(ctx: ToolContext) -> dict:
    return (ctx.config.get("tools", {}) or {}).get("ops", {}) or {}


def _local_curl(args: list[str]) -> bool:
    """Accept a small, unambiguous set of explicit local HTTP operations."""
    values = {"-o", "--output", "-H", "--header", "-X", "--request", "-d",
              "--data", "--data-raw", "--data-binary", "--json", "-m", "--max-time",
              "--connect-timeout", "-w", "--write-out", "-u", "--user"}
    flags = {"--silent", "--show-error", "--fail", "--fail-with-body", "--head",
             "--include", "--verbose", "--compressed", "--insecure", "--get"}
    it = iter(args)
    found = False
    for arg in it:
        if arg in values:
            if next(it, None) is None:
                return False
            continue
        if arg in flags or re.fullmatch(r"-[sSfIivkG]+", arg):
            continue
        if arg == "--url":
            arg = next(it, "")
        if not re.fullmatch(
            r"(?:https?://)?(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])"
            r"(?::[0-9]+)?(?:[/?#]\S*)?", arg, re.I
        ):
            return False
        found = True
    return found


def _validate(command: str, allow: set[str], loopback_only: bool):
    """Return (argv, None) if allowed, else (None, reason)."""
    if any(c in command for c in _METACHARS):
        return None, ("command contains a shell metacharacter (; | & $ ` < > \\) — ops.run "
                      "runs ONE command with no shell, so chaining/pipes/redirects aren't allowed")
    try:
        argv = shlex.split(command)
    except ValueError as e:
        return None, f"could not parse command: {e}"
    if not argv:
        return None, "empty command"
    prog = os.path.basename(argv[0])
    # Bare program names resolve through the scrubbed project PATH. Reject
    # path spellings so /tmp/python cannot impersonate an allowlisted python.
    if argv[0] != prog or prog not in allow:
        return None, (f"'{argv[0]}' is not in the ops.run allowlist "
                      f"({', '.join(sorted(allow))}) — extend tools.ops.allow to permit it")
    if loopback_only and prog == "curl":
        if not _local_curl(argv[1:]):
            return None, "ops.run requires a loopback HTTP URL and supported curl options"
        # Disable automatic curlrc loading, proxy environment and URL expansion.
        argv[1:1] = ["-q", "--noproxy", "*", "--globoff"]
    elif loopback_only and prog in _NET_PROGS:
        for a in argv[1:]:
            host = _arg_host(a)
            if host is not None and host not in _LOOPBACK:
                return None, (f"ops.run only allows loopback URLs; '{a}' targets '{host}'. "
                              "It's for validating LOCAL services, not off-box requests.")
    return argv, None


class OpsRun(Tool):
    name = "ops.run"
    admin_only = True
    description = (
        "Run a TRUSTED host command to validate or operate the LIVE system — project "
        "venv on PATH + loopback network, NO sandbox. Use it to run the project's own "
        "tests against live services, curl local endpoints (the LiteLLM proxy on :4000), "
        "or check systemd/GPU state — the things code.run's sandbox can't reach. One "
        "command, no shell (no pipes/chaining/redirects); the program must be on the "
        "allowlist and network tools may only hit loopback. Confirmation required. NOT "
        "for arbitrary host changes or untrusted computation — use code.run for that."
    )
    private = True
    requires_confirmation = True
    parameters = {
        "type": "object",
        "properties": {
            "command": {"type": "string",
                        "description": "A single command (no pipes/;/&&). e.g. "
                                       "'pytest -q tests/test_verify.py', "
                                       "'curl -s http://127.0.0.1:4000/v1/models', "
                                       "'systemctl --user status jaynet-web'."},
            "timeout_s": {"type": "integer", "default": 120, "minimum": 1, "maximum": 600},
        },
        "required": ["command"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        cfg = _cfg(ctx)
        allow = set(cfg.get("allow", _DEFAULT_ALLOW))
        loopback_only = cfg.get("loopback_only", True)
        command = (args.get("command") or "").strip()
        if not command:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error="command is required")
        argv, reason = _validate(command, allow, loopback_only)
        if reason:
            return ToolResult(status="error", result=None, tool_name=self.name, error=reason)

        from runtime.paths import HOME as _ORCH_HOME
        from runtime.paths import VENV_BIN as _VENV_BIN
        root = cfg.get("project_root", str(_ORCH_HOME))
        venv_bin = cfg.get("venv_bin", str(_VENV_BIN))
        env = scrub_env(dict(os.environ))   # secrets stay out of the subprocess
        env["PATH"] = f"{venv_bin}:{env.get('PATH', '')}"          # project venv first
        timeout = min(int(args.get("timeout_s", cfg.get("timeout_s", 120))), 600)

        start = time.monotonic()
        try:
            rc, out, err = await proc_run(argv, cwd=root, env=env, timeout=timeout)
        except FileNotFoundError:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error=f"program not found: {argv[0]}")
        except TimeoutError:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error=f"command timed out after {timeout}s")
        cap = 20000
        so = out.decode("utf-8", "replace")[:cap]
        se = err.decode("utf-8", "replace")[:cap]
        return ToolResult(status="ok" if rc == 0 else "error", tool_name=self.name, result={
            "command": " ".join(argv), "returncode": rc,
            "stdout": so, "stderr": se,
            "latency_ms": int((time.monotonic() - start) * 1000)})


class OpsStatus(Tool):
    name = "ops.status"
    description = (
        "Check whether the stack is UP — do this FIRST before validating anything "
        "against live services, so you don't loop against a dead proxy. Reports each "
        "configured systemd --user service (active/inactive/failed) and pings each "
        "local endpoint (LiteLLM proxy, brains). Read-only, no confirmation. Use THIS, "
        "not serve.health — serve.* only tracks servers you started with serve.start, "
        "NOT the systemd-managed litellm/brain units, so serve.health can't see them."
    )
    private = True
    read_only = True
    parameters = {"type": "object", "properties": {}, "required": []}

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        scfg = _cfg(ctx).get("status", {}) or {}
        services = scfg.get("services", ["litellm-proxy", "jaynet-web"])
        from runtime.paths import LITELLM_BASE
        pings = scfg.get("pings", {"litellm": f"{LITELLM_BASE}/v1/models"})

        svc: dict[str, str] = {}
        for s in services:
            try:
                _rc, out, _err = await proc_run(
                    ["systemctl", "--user", "is-active", s], timeout=10)
                svc[s] = out.decode("utf-8", "replace").strip() or "unknown"
            except Exception as e:
                svc[s] = f"error: {type(e).__name__}"

        eps: dict[str, dict] = {}
        master_key = os.environ.get("LITELLM_MASTER_KEY")
        async with httpx.AsyncClient(timeout=3) as client:
            for name, url in pings.items():
                try:
                    # Keyed LiteLLM installs can turn an unauthenticated probe
                    # into a 500, falsely reporting an active proxy as down.
                    # Never send the key to the other configured endpoints.
                    headers = ({"Authorization": f"Bearer {master_key}"}
                               if master_key and name == "litellm" else {})
                    r = await client.get(url, headers=headers)
                    info: dict = {"url": url, "up": r.status_code < 500, "status": r.status_code}
                    # For llama.cpp /health endpoints, try to identify which model is loaded
                    if url.endswith("/health") and r.status_code < 500:
                        try:
                            base = url.rsplit("/health", 1)[0]
                            mr = await client.get(f"{base}/v1/models")
                            if mr.status_code == 200:
                                data = mr.json().get("data", [])
                                if data:
                                    info["model_id"] = data[0].get("id", "unknown")
                        except Exception:
                            pass
                    eps[name] = info
                except Exception as e:
                    eps[name] = {"url": url, "up": False, "error": type(e).__name__}

        all_up = (all(v == "active" for v in svc.values()) and
                  all(e.get("up") for e in eps.values()))
        return ToolResult(status="ok", tool_name=self.name, result={
            "all_up": all_up, "services": svc, "endpoints": eps})
