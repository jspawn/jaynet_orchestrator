"""Model-server lifecycle — the engine behind the `serve.*` tools.

Promotes the gpu-serve skill's manual `job.start` recipe into a managed thing:
launch a llama-server (a second brain, an embedder, a reranker) pinned to a GPU,
wait until it answers, track it in a registry, and tear it down to free VRAM.
Filesystem is the source of truth (one dir per server under `state_dir/<name>/`),
mirroring the job runner so liveness survives an orchestrator restart.

Stdlib + httpx only. The detached-launch mechanics deliberately match
`tools/job/runner.py` (own session, GPU_MAX_HW_QUEUES, optional rdna4-env source).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import signal
import socket
import subprocess
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx

from runtime.env import env as _env
from runtime.tool_base import scrub_env

log = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError):
        return False
    try:  # treat zombies as dead (same guard the job runner uses)
        with open(f"/proc/{pid}/stat") as f:
            state = f.read().rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except OSError:
        return True


def pid_cmdline(pid: int | None) -> str:
    """/proc/<pid>/cmdline as one string ('' if unreadable). Linux only. Used to
    verify a recorded pid still belongs to THIS server before signaling its
    group — pids get recycled, and server.json can survive restarts indefinitely."""
    if not pid:
        return ""
    try:
        raw = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError):
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()


def pid_start_time(pid: int | None) -> int | None:
    """/proc/<pid>/stat starttime (clock ticks since boot) — the pid-reuse
    identity anchor. Survives `exec`: run.sh execs into the launch command, so
    a cmdline marker can't tell a recycled pid from the real server, but a
    changed start time always can. None when unreadable."""
    if not pid:
        return None
    try:
        # field 22 overall → index 19 of the fields after the comm ")"
        return int(Path(f"/proc/{int(pid)}/stat").read_text()
                   .rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


# ----------------------------- registry --------------------------------------

def _server_dir(state_dir: str | Path, name: str) -> Path:
    name = str(name)
    if not re.fullmatch(r"[A-Za-z0-9._-]+", name) or name in (".", ".."):
        raise ValueError(f"invalid server name: {name!r}")
    root = Path(state_dir).resolve()
    d = (root / name).resolve()
    if d.parent != root:
        raise ValueError(f"server name escapes state directory: {name!r}")
    return d


def read_server(state_dir: str | Path, name: str) -> dict | None:
    p = _server_dir(state_dir, name) / "server.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def write_server(state_dir: str | Path, entry: dict) -> None:
    d = _server_dir(state_dir, entry["name"])
    d.mkdir(parents=True, exist_ok=True)
    # Atomic (tmp + replace): a crash mid-write must not strand a running
    # server invisible to the serve layer (audit D2).
    tmp = d / "server.json.tmp"
    tmp.write_text(json.dumps(entry, indent=2), encoding="utf-8")
    tmp.replace(d / "server.json")


def delete_server(state_dir: str | Path, name: str) -> None:
    p = _server_dir(state_dir, name) / "server.json"
    try:
        p.unlink()
    except OSError:
        pass


def list_servers(state_dir: str | Path) -> list[dict]:
    root = Path(state_dir)
    if not root.is_dir():
        return []
    out = []
    for d in sorted(root.iterdir()):
        e = read_server(state_dir, d.name) if d.is_dir() else None
        if e:
            out.append(e)
    return out


def taken_ports(state_dir: str | Path) -> set[int]:
    """Ports held by currently-alive serve-managed servers (ignores stale
    server.json entries whose processes exited across a web restart)."""
    return {int(e["port"]) for e in list_servers(state_dir)
            if e.get("port") and pid_alive(e.get("pid"))}


# ----------------------------- ports & vram -----------------------------------

def pick_free_port(preferred: int, reserved: set[int], host: str = "127.0.0.1") -> int:
    port = preferred
    for _ in range(200):
        if port not in reserved and _port_free(host, port):
            return port
        port += 1
    raise RuntimeError("no free port found")


def _port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def read_vram(ctx) -> list[dict] | None:
    """[{index, card, used_gib, total_gib, free_gib}] per GPU, or None if it
    can't be read (then headroom checks are advisory)."""
    try:
        from tools.gpu.status import _parse_rocm_smi, _resolve
        smi = _resolve("rocm-smi", ctx) or _resolve("rocm_smi", ctx)
        if smi:
            raw = subprocess.run([smi, "--showmeminfo", "vram", "--json"],
                                 capture_output=True, text=True, timeout=20).stdout
            out = []
            for g in _parse_rocm_smi(raw):
                card = g.get("card", "")
                idx = int("".join(ch for ch in card if ch.isdigit()) or -1)
                used, total = g.get("vram_used_gib"), g.get("vram_total_gib")
                free = round(total - used, 2) if (used is not None and total is not None) else None
                out.append({"index": idx, "card": card, "used_gib": used,
                            "total_gib": total, "free_gib": free})
            if out:
                return out
        # CUDA boxes: nvidia-smi fallback (same shape; free = total - used).
        nvi = _resolve("nvidia-smi", ctx)
        if nvi:
            raw = subprocess.run(
                [nvi, "--query-gpu=index,memory.used,memory.total",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=20).stdout
            out = []
            for line in raw.splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) != 3:
                    continue
                idx, used_mib, total_mib = int(parts[0]), float(parts[1]), float(parts[2])
                out.append({"index": idx, "card": f"card{idx}",
                            "used_gib": round(used_mib / 1024, 2),
                            "total_gib": round(total_mib / 1024, 2),
                            "free_gib": round((total_mib - used_mib) / 1024, 2)})
            return out or None
        return None
    except Exception:
        return None


def gpu_free_gib(ctx, gpu: str) -> float | None:
    vram = read_vram(ctx)
    if not vram:
        return None
    try:
        want = int(str(gpu).split(",")[0])   # first GPU if a list
    except ValueError:
        return None
    for g in vram:
        if g["index"] == want:
            return g["free_gib"]
    return None


def gpus_free_gib(ctx, gpus: list[str]) -> dict[str, float | None]:
    """Free GiB per card for a list of GPU ids: {"0": 28.4, "1": None, …}.
    None per card means 'unreadable' (advisory) — one rocm-smi/nvidia-smi
    call total, so the swap planner doesn't probe card by card."""
    vram = read_vram(ctx) or []
    by_idx = {g["index"]: g["free_gib"] for g in vram}
    out: dict[str, float | None] = {}
    for g in gpus:
        try:
            out[str(g)] = by_idx.get(int(str(g)))
        except ValueError:
            out[str(g)] = None
    return out


# ----------------------------- launch -----------------------------------------

def launch_server(state_dir: str | Path, name: str, command: str, *, cwd: str,
                  gpu: str | None, source_env: bool, env_setup: str | None,
                  env_extra: dict | None = None,
                  device_env: str = "HIP_VISIBLE_DEVICES") -> dict:
    """Start `command` detached, pinned to `gpu` (a comma list like "0,1"
    spans cards — passed through verbatim). Mirrors the job runner: own
    session (survives parent), GPU_MAX_HW_QUEUES=1, secret-scrubbed
    environment, optional rdna4-env source. `device_env` is the visibility
    variable the preset's binary wants (HIP_/CUDA_VISIBLE_DEVICES, …).
    Returns {pid, log_dir, stdout, stderr}."""
    d = _server_dir(state_dir, name)
    d.mkdir(parents=True, exist_ok=True)
    Path(cwd).mkdir(parents=True, exist_ok=True)

    env = scrub_env(os.environ.copy())   # audit B14: llama-server needs no secrets
    env.setdefault("GPU_MAX_HW_QUEUES", "1")
    if gpu is not None:
        env[device_env] = str(gpu)
    env.update({k: str(v) for k, v in (env_extra or {}).items()})

    source_line = ""
    if source_env and env_setup:
        # JAYNET_/ORCH_ dual read for $VAR references in the config value
        # (runtime.env.env warns once when the legacy ORCH_LLAMA supplies it)
        _llama = _env("ORCH_LLAMA")
        if _llama is not None:
            os.environ.setdefault("JAYNET_LLAMA", _llama)
        env_setup = os.path.expanduser(os.path.expandvars(env_setup))
        if Path(env_setup).exists():
            source_line = f"source {shlex.quote(env_setup)}\n"

    run_sh = d / "run.sh"
    run_sh.write_text(
        "#!/usr/bin/env bash\nset -o pipefail\n"
        f"{source_line}exec {command}\n")
    run_sh.chmod(0o755)

    stdout_log, stderr_log = d / "stdout.log", d / "stderr.log"
    with stdout_log.open("wb") as out, stderr_log.open("wb") as err:
        proc = subprocess.Popen(["bash", str(run_sh)], cwd=cwd, env=env,
                                stdout=out, stderr=err, stdin=subprocess.DEVNULL,
                                start_new_session=True)
    return {"pid": proc.pid, "pid_start": pid_start_time(proc.pid),
            "log_dir": str(d),
            "stdout": str(stdout_log), "stderr": str(stderr_log),
            "gpus": env.get(device_env)}


def stop_server(entry: dict, grace_s: float = 6.0) -> bool:
    """SIGTERM the server's process group, then SIGKILL if it lingers.

    Pid-reuse guard: the recorded start time must still match (/proc stat) —
    run.sh `exec`s into the launch command, so a cmdline marker can't tell a
    recycled pid from the real server, but a changed start time always can.
    Legacy entries without pid_start fall back to the old cmdline checks.
    On mismatch we refuse to kill (return False) and let the caller decide."""
    pid = entry.get("pid")
    if not pid or not pid_alive(pid):
        return False
    marker = str(Path(entry["log_dir"]) / "run.sh") if entry.get("log_dir") else ""

    def identity_ok() -> bool:
        ps = entry.get("pid_start")
        if ps is not None:
            cur = pid_start_time(int(pid))
            return cur is not None and int(cur) == int(ps)
        cmdline = pid_cmdline(int(pid))
        if marker and marker in cmdline:
            return True
        # post-exec legacy entry: a path token of the recorded command (e.g.
        # the start-model.sh dispatcher path) rides in cmdline
        for tok in (entry.get("command") or "").split():
            if "/" in tok and tok in cmdline:
                return True
        return False

    if not identity_ok():
        return False
    try:
        pgid = os.getpgid(int(pid))
    except OSError:
        pgid = int(pid)
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return False
    def _pgroup_alive() -> bool:
        """True if any non-zombie process still belongs to `pgid`."""
        try:
            entries = os.listdir("/proc")
        except OSError:
            return False
        for name in entries:
            if not name.isdigit():
                continue
            try:
                fields = Path(f"/proc/{name}/stat").read_text().rsplit(")", 1)[1].split()
                if fields[0] != "Z" and int(fields[2]) == pgid:
                    return True
            except (OSError, ValueError, IndexError):
                continue
        return False

    deadline = time.time() + grace_s
    while time.time() < deadline:
        if not pid_alive(pid) and not _pgroup_alive():
            return True
        time.sleep(0.2)
    # Escalate to SIGKILL on the whole process group when either the leader is
    # still verified ours OR the leader exited while grandchildren remain in
    # the leaderless group (audit B8 — never skip SIGKILL just because the
    # leader died cleanly on SIGTERM). Skip only if the PID was recycled by an
    # unrelated process (pid_alive(pid) and not identity_ok()).
    if identity_ok() or (not pid_alive(pid) and _pgroup_alive()):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
    return True


def tail(path: str | Path, n: int = 20) -> str:
    """Return the newest lines after reading at most the final 64 KiB."""
    try:
        with Path(path).open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 65536))
            raw = f.read()
        lines = raw.decode("utf-8", errors="replace").splitlines()
        if size > 65536 and lines:
            lines = lines[1:]               # discard a partial first line
        return "\n".join(lines[-n:])
    except OSError:
        return ""


# ----------------------------- health & model id ------------------------------

async def wait_healthy(base_url: str, timeout_s: float, pid: int | None = None) -> bool:
    deadline = time.time() + timeout_s
    async with httpx.AsyncClient(timeout=5) as c:
        while time.time() < deadline:
            if pid is not None and not pid_alive(pid):
                return False
            for path in ("/health", "/v1/models"):
                try:
                    r = await c.get(base_url + path)
                    if r.status_code == 200:
                        return True
                except httpx.HTTPError:
                    pass
            await asyncio.sleep(1.0)
    return False


async def health_now(base_url: str) -> dict:
    async with httpx.AsyncClient(timeout=5) as c:
        try:
            r = await c.get(base_url + "/health")
            return {"ok": r.status_code == 200, "code": r.status_code,
                    "body": r.text[:200]}
        except httpx.HTTPError as e:
            return {"ok": False, "code": None, "body": str(e)[:200]}


class EndpointAuth(Exception):
    """The endpoint answered 401/403 — either no api_key_env is configured on
    the preset, or the key it names is wrong."""


async def query_model_ids(base_url: str, api_key: str | None = None) -> list[str] | None:
    """All model ids the server reports on /v1/models (None when unreachable
    or not a recognised shape). llama-server serves exactly one; vLLM/Ollama
    may list several — callers matching a preset's served_id should scan them
    all. Two wire shapes exist in the wild: OpenAI `{"data": [{"id": …}]}`
    (newer llama.cpp, vLLM, …) and legacy llama.cpp `{"models": [{"id"/"name"/
    "model": …}]}` — some builds still serve the legacy one, and a readiness
    check that only reads `data` never fires there. `api_key` sends a Bearer
    header for keyed adopted servers.
    Raises EndpointAuth on 401/403 so callers can say "key required" instead of
    misreporting the endpoint as empty."""
    headers = {"Authorization": "Bearer " + api_key} if api_key else None
    async with httpx.AsyncClient(timeout=5) as c:
        try:
            r = await c.get(base_url + "/v1/models", headers=headers)
            if r.status_code in (401, 403):
                raise EndpointAuth(
                    f"{base_url} requires an API key (HTTP {r.status_code})")
            body = r.json()
            entries = body.get("data")
            keys: tuple[str, ...] = ("id",)
            if not isinstance(entries, list):
                entries = body.get("models")
                keys = ("id", "name", "model")
            if not isinstance(entries, list):
                return None
            out = []
            for m in entries:
                if not isinstance(m, dict):
                    continue
                for k in keys:
                    if m.get(k):
                        out.append(m[k])
                        break
            return out
        except (httpx.HTTPError, json.JSONDecodeError):
            return None


async def query_model_id(base_url: str) -> str | None:
    ids = await query_model_ids(base_url)
    return ids[0] if ids else None


# ----------------------------- LiteLLM registration ---------------------------

async def litellm_register(admin_base: str, key: str, alias: str,
                           base_url: str, served_id: str) -> tuple[bool, str]:
    """Best-effort: register a served model as a LiteLLM alias so the existing
    call path (`agent.spawn(model=alias)`, `llm.call`) can reach it. Returns
    (ok, detail-or-model_id). Depends on the proxy allowing runtime model adds."""
    body = {"model_name": alias,
            "litellm_params": {"model": f"openai/{served_id}",
                               "api_base": base_url + "/v1", "api_key": "sk-local"}}
    async with httpx.AsyncClient(timeout=10) as c:
        try:
            r = await c.post(admin_base + "/model/new", json=body,
                             headers={"Authorization": "Bearer " + key})
            if r.status_code < 300:
                mid = ""
                try:
                    mid = (r.json().get("model_info") or {}).get("id", "")
                except json.JSONDecodeError:
                    pass
                return True, mid
            return False, f"HTTP {r.status_code}: {r.text[:160]}"
        except httpx.HTTPError as e:
            return False, str(e)[:160]


async def litellm_deregister(admin_base: str, key: str, model_id: str) -> bool:
    if not model_id:
        return False
    async with httpx.AsyncClient(timeout=10) as c:
        try:
            r = await c.post(admin_base + "/model/delete", json={"id": model_id},
                             headers={"Authorization": "Bearer " + key})
            return r.status_code < 300
        except httpx.HTTPError:
            return False


# ----------------------------- lazy GPU sidecars ------------------------------

_GPU_RELEASERS: dict[str, Callable[[], Awaitable[bool | None]]] = {}


def register_gpu_releaser(
    name: str, fn: Callable[[], Awaitable[bool | None]],
) -> None:
    """Register an async callback that tears down a lazy warm GPU sidecar
    (e.g. omnivoice tts-server) before a model swap claims the GPUs."""
    _GPU_RELEASERS[str(name)] = fn


async def release_gpu_daemons() -> list[str]:
    """Best-effort: stop every registered warm GPU sidecar so tight full-card
    swaps (e.g. 397B Saber TP2) never OOM on an idle sidecar's VRAM."""
    released: list[str] = []
    for name, fn in list(_GPU_RELEASERS.items()):
        try:
            if await fn():
                released.append(name)
        except Exception:
            log.debug("gpu releaser %s failed", name, exc_info=True)
    return released
