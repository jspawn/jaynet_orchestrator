"""Managed child processes with log capture and auto-restart.

Launches long-running services (brain, embedding, reranker) as child processes,
captures their stdout/stderr into bounded ring buffers, and restarts on crash.
Commands are shlex-split argv, never shell command lines; environment overrides
belong in the process's env mapping.

Usage:
    pm = ProcessManager()
    pm.add("brain", cmd="...", env={...}, restart=True)
    await pm.start_one("brain")   # non-blocking, returns immediately
    pm.status()                 # {"brain": {"pid": 123, "alive": True, ...}}
    pm.logs("brain", lines=50)  # last 50 log lines
    await pm.stop_all()         # SIGKILL all, wait for exit
"""

from __future__ import annotations

import asyncio
import codecs
import collections
import os
import re
import shlex
import signal
import time
from dataclasses import dataclass, field

# The one manager the web layer wired up (routes_procs) — tools reach it
# through this handle (e.g. model.use's swap stopping a boot-posture slot
# server through the manager instead of fighting its auto-restart). None in
# CLI/test contexts, where no managed processes exist.
CURRENT: ProcessManager | None = None


@dataclass
class ManagedProcess:
    name: str
    command: str
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    restart: bool = True
    restart_delay: float = 5.0
    start_delay: float = 0.0      # delay before first launch (stagger GPU loads)
    max_restarts: int = 20
    kill_signal: int = signal.SIGKILL
    max_log_lines: int = 2000

    # Runtime state
    pgid: int | None = field(default=None, init=False, repr=False)
    proc: asyncio.subprocess.Process | None = field(default=None, repr=False)
    log: collections.deque = field(default_factory=lambda: collections.deque(maxlen=2000), repr=False)
    started_at: float | None = None
    restarts: int = 0
    _task: asyncio.Task | None = field(default=None, repr=False)
    _stopping: bool = False


class ProcessManager:
    def __init__(self):
        self._procs: dict[str, ManagedProcess] = {}

    def add(self, name: str, command: str, *,
            env: dict[str, str] | None = None,
            cwd: str | None = None,
            restart: bool = True,
            restart_delay: float = 5.0,
            start_delay: float = 0.0,
            kill_signal: int = signal.SIGKILL,
            max_log_lines: int = 2000) -> None:
        existing = self._procs.get(name)
        if existing and ((existing.proc and existing.proc.returncode is None)
                         or (existing._task and not existing._task.done())):
            raise ValueError(f"process {name!r} is already managed and running")
        self._procs[name] = ManagedProcess(
            name=name, command=command,
            env=env or {}, cwd=cwd,
            restart=restart, restart_delay=restart_delay,
            start_delay=start_delay,
            kill_signal=kill_signal,
            max_log_lines=max_log_lines,
        )
        self._procs[name].log = collections.deque(maxlen=max_log_lines)

    async def stop_all(self) -> None:
        for mp in self._procs.values():
            mp._stopping = True
            await self._kill(mp)
            if mp._task and not mp._task.done():
                mp._task.cancel()
                try:
                    await mp._task
                except (asyncio.CancelledError, Exception):
                    pass

    async def stop_one(self, name: str) -> bool:
        mp = self._procs.get(name)
        if not mp:
            return False
        mp._stopping = True
        await self._kill(mp)
        if mp._task and not mp._task.done():
            mp._task.cancel()
            # Await the supervisor like stop_all does: without this a restart
            # could report success while the cancelled loop was still waiting
            # on the dying process — start_one then saw a live task, created
            # no new supervisor, and the slot stayed down (readiness audit
            # BE-6).
            try:
                await mp._task
            except (asyncio.CancelledError, Exception):
                pass
        return True

    async def start_one(self, name: str) -> bool:
        mp = self._procs.get(name)
        if not mp:
            return False
        mp._stopping = False
        mp.restarts = 0
        if mp._task is None or mp._task.done():
            mp._task = asyncio.create_task(self._run_loop(mp))
        return True

    async def remove(self, name: str) -> bool:
        """Stop AND unregister a process added at runtime (plugin-managed
        sidecars, e.g. jevify) — a hot-disabled plugin must not leave an
        orphan entry in status(), nor a live process it no longer owns."""
        if name not in self._procs:
            return False
        await self.stop_one(name)
        del self._procs[name]
        return True

    def status(self) -> dict[str, dict]:
        out = {}
        for name, mp in self._procs.items():
            alive = mp.proc is not None and mp.proc.returncode is None
            out[name] = {
                "pid": mp.proc.pid if mp.proc else None,
                "alive": alive,
                "started_at": mp.started_at,
                "uptime_s": round(time.time() - mp.started_at, 1) if mp.started_at and alive else None,
                "restarts": mp.restarts,
                "exit_code": mp.proc.returncode if mp.proc and not alive else None,
                "stopping": mp._stopping,
                "command": mp.command[:200],
            }
        return out

    def logs(self, name: str, lines: int = 100) -> list[str]:
        mp = self._procs.get(name)
        if not mp:
            return []
        items = list(mp.log)
        return items[-lines:] if lines < len(items) else items

    # llama-server prints one of these per accepted speculative step:
    #   slot update_slots: id  0 | task 42 | accepted  2/ 3 draft tokens
    _ACCEPT_RE = re.compile(r"accepted\s+(\d+)\s*/\s*(\d+)\s+draft tokens")

    def stats(self, name: str) -> dict:
        """Log-derived stats over the in-memory ring buffer (recent lifetime
        of the process — up to max_log_lines back). Currently: MTP speculative
        acceptance (weighted accepted/drafted across all draft events)."""
        mp = self._procs.get(name)
        if not mp:
            return {}
        accepted = drafted = events = 0
        for line in mp.log:
            m = self._ACCEPT_RE.search(line)
            if m:
                accepted += int(m.group(1))
                drafted += int(m.group(2))
                events += 1
        if not events:
            return {}
        out = {"mtp_events": events}
        if drafted:
            out["mtp_acceptance"] = round(accepted / drafted, 3)
            out["mtp_accepted"] = accepted
            out["mtp_drafted"] = drafted
        return out

    def names(self) -> list[str]:
        return list(self._procs.keys())

    # --- internals ---

    async def _run_loop(self, mp: ManagedProcess) -> None:
        # Stagger start: wait before first launch (e.g. let brain load before specialist)
        if mp.start_delay > 0 and mp.restarts == 0:
            mp.log.append(f"[pm] waiting {mp.start_delay}s before first start (start_delay)")
            await asyncio.sleep(mp.start_delay)
        while not mp._stopping:
            try:
                await self._spawn(mp)
                await self._read_output(mp)
                # EOF alone does not set returncode. Reap before restart logic
                # so a reader failure can never duplicate a still-live process.
                if mp.proc:
                    await mp.proc.wait()
                if mp.pgid is not None:
                    await self._kill(mp)
                code = mp.proc.returncode if mp.proc else -1
                mp.log.append(f"[pm] process exited with code {code}")
                if mp._stopping or not mp.restart:
                    break
                mp.restarts += 1
                if mp.restarts > mp.max_restarts:
                    mp.log.append(f"[pm] max restarts ({mp.max_restarts}) reached, giving up")
                    break
                mp.log.append(f"[pm] restarting in {mp.restart_delay}s (restart #{mp.restarts})")
                await asyncio.sleep(mp.restart_delay)
            except asyncio.CancelledError:
                await self._kill(mp)
                break
            except Exception as e:
                mp.log.append(f"[pm] error: {e}")
                if mp._stopping or not mp.restart:
                    break
                # A spawn-time failure (typo'd cwd, missing binary) never
                # reached the clean-exit path, so restarts went uncounted and
                # the cap never engaged — infinite retry (audit B4).
                mp.restarts += 1
                if mp.restarts > mp.max_restarts:
                    mp.log.append(f"[pm] max restarts ({mp.max_restarts}) reached, giving up")
                    break
                await asyncio.sleep(mp.restart_delay)

    async def _spawn(self, mp: ManagedProcess) -> None:
        from runtime.tool_base import scrub_env
        env = {**scrub_env(dict(os.environ)), **mp.env}
        mp.log.append(f"[pm] starting: {mp.command[:200]}")
        argv = shlex.split(mp.command)
        if not argv:
            raise ValueError("empty managed-process command")
        mp.proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,  # merge stderr into stdout
            env=env,
            cwd=mp.cwd,
            start_new_session=True,       # process group without preexec_fn
            limit=1024 * 1024,            # reader capacity; output uses chunks
        )
        mp.started_at = time.time()
        mp.pgid = mp.proc.pid
        mp.log.append(f"[pm] started pid={mp.proc.pid}")

    async def _read_output(self, mp: ManagedProcess) -> None:
        assert mp.proc and mp.proc.stdout
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        while True:
            try:
                chunk = await mp.proc.stdout.read(65536)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                mp.log.append(f"[pm] stdout reader error: {e}")
                break
            if not chunk:
                break  # EOF — process exited
            text = pending + decoder.decode(chunk)
            if len(text) > 1024 * 1024:
                mp.log.append("[pm] overlong progress line truncated")
                text = text[-65536:]
            *lines, pending = text.split("\n")
            for line in lines:
                mp.log.append(line.rstrip("\r"))
        pending += decoder.decode(b"", final=True)
        if pending:
            mp.log.append(pending.rstrip("\r"))

    async def _kill(self, mp: ManagedProcess) -> None:
        proc = mp.proc
        if proc is None:
            return
        pgid, mp.pgid = mp.pgid, None
        if pgid is None:
            if proc.returncode is not None:
                return
            try:
                pgid = os.getpgid(proc.pid)
            except ProcessLookupError:
                return
        try:
            os.killpg(pgid, mp.kill_signal)
            mp.log.append(f"[pm] sent signal {mp.kill_signal} to pgid {pgid}")
        except (ProcessLookupError, PermissionError):
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except TimeoutError:
            mp.log.append("[pm] force kill after timeout")
        finally:
            # The leader can exit before its children release the GPU or pipes.
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                if proc.returncode is None:
                    proc.kill()
        if proc.returncode is None:
            await proc.wait()
