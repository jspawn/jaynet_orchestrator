"""Shared async subprocess runner + tracked background tasks.

Two audit fixes live here (Sept 2026 code audit, items 9 and 10):

- `run()` — the ONE copy of the "spawn, communicate with a timeout, kill on
  timeout" pattern that used to be hand-written at ~17 call sites. The child
  always starts its own session (process group) and a timeout kills the
  WHOLE group — the direct child plus grandchildren like a `make test` or
  `sleep` it spawned — then reaps the child, so a timeout never leaves
  orphans holding the pipes open or a zombie behind. This is the pattern
  tools/code/run.py already used; the leaky sites (web/goals.py, tools/ops,
  tools/lint, h5i/graphify/benchlab, …) now delegate here.

- `spawn_background()` — `asyncio.create_task` without the footguns: the
  task is held in a module-level set (a bare create_task can be GC'd
  mid-run), a done callback logs any exception (silent task death is the
  other half of the bug), and `shutdown_background()` cancels + awaits
  everything still live from the server's shutdown path.

NOT for deliberate detached OS processes (subprocess.Popen with
start_new_session for service restarts) — those must outlive this process.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from collections.abc import Coroutine
from typing import Any

_log = logging.getLogger(__name__)

# Grace between SIGTERM and SIGKILL on the timeout path, and the bound on
# draining the pipes after the kill — same values tools/code/run.py used.
_TERM_GRACE_S = 0.5
_DRAIN_TIMEOUT_S = 5

# Per-stream output cap (audit 2026-10-06 #14): communicate() buffers the
# child's ENTIRE stdout/stderr in memory — a `cat`-bomb or a runaway build
# log could grow the server heap without bound. The pipe is still drained
# to the end (a child blocked on a full pipe would deadlock), but only the
# first _OUTPUT_CAP bytes per stream are kept.
_OUTPUT_CAP = 8 * 1024 * 1024
_TRUNCATED_MARK = b"\n[output truncated by proc.run at %d bytes]"


async def _read_capped(stream, cap: int, out_buf: bytearray | None = None) -> bytes:
    """Drain a stream fully, keeping only the first `cap` bytes."""
    buf = out_buf if out_buf is not None else bytearray()
    total = 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if len(buf) < cap:
            buf += chunk[: cap - len(buf)]
    if total > cap:
        buf += _TRUNCATED_MARK % cap
    return bytes(buf)


async def _read_capped_tail(stream, cap: int, out_buf: bytearray | None = None) -> bytes:
    """Drain a stream fully while bounding memory to at most `cap` bytes,
    retaining the TAIL bytes (for test/code runners where errors sit at the end)."""
    buf = out_buf if out_buf is not None else bytearray()
    total = 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if len(chunk) >= cap:
            buf[:] = chunk[-cap:]
        else:
            buf += chunk
            if len(buf) > cap:
                del buf[: len(buf) - cap]
    if total > cap:
        prefix = f"[earlier output truncated; kept last {cap} bytes]\n".encode()
        return prefix + bytes(buf)
    return bytes(buf)


async def communicate_capped(
    proc: asyncio.subprocess.Process,
    timeout: float | None,
    *,
    cap: int = 2 * 1024 * 1024,
    keep_tail: bool = True,
) -> tuple[bytes, bytes, bool]:
    """Bounded replacement for `proc.communicate()` with process-group cleanup
    on BOTH timeout and `asyncio.CancelledError`.

    Returns `(stdout_bytes, stderr_bytes, timed_out)`. Memory stays bounded to
    `cap` bytes per stream even if the child floods stdout/stderr continuously.
    """
    out_buf = bytearray()
    err_buf = bytearray()

    async def _read_one(stream, buf: bytearray) -> bytes:
        if stream is None:
            return b""
        if keep_tail:
            return await _read_capped_tail(stream, cap, buf)
        return await _read_capped(stream, cap, buf)

    def _cap_bytes(raw: bytes | None) -> bytes:
        data = raw or b""
        if len(data) <= cap:
            return data
        if keep_tail:
            prefix = f"[earlier output truncated; kept last {cap} bytes]\n".encode()
            return prefix + data[-cap:]
        return data[:cap]

    async def _collect() -> tuple[bytes, bytes]:
        if not hasattr(proc, "stdout") and not hasattr(proc, "stderr"):
            # Lightweight test doubles may only expose proc.communicate().
            raw_out, raw_err = await proc.communicate()
            return _cap_bytes(raw_out), _cap_bytes(raw_err)
        out, err = await asyncio.gather(
            _read_one(proc.stdout, out_buf),
            _read_one(proc.stderr, err_buf),
        )
        await proc.wait()
        return out, err

    try:
        out, err = await asyncio.wait_for(_collect(), timeout=timeout)
        return out, err, False
    except TimeoutError:
        await _kill_group(proc)
        await _reap(proc, cap)
        return bytes(out_buf), bytes(err_buf), True
    except asyncio.CancelledError:
        await _kill_group(proc)
        await _reap(proc, cap)
        raise


async def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """SIGTERM, then SIGKILL the child's whole process group. Best-effort:
    a race with a natural exit (ProcessLookupError) or a foreign group
    (PermissionError) just ends the attempt."""
    pid = getattr(proc, "pid", None)
    if pid is None:
        try:
            proc.kill()
        except (ProcessLookupError, PermissionError):
            pass
        return
    try:
        # start_new_session makes pgid == pid. Keep that value after the leader
        # exits: grandchildren can still be alive in the now-leaderless group.
        os.killpg(pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=_TERM_GRACE_S)
        except TimeoutError:
            pass
        # Also kill when the direct child exited promptly: its SIGTERM-ignoring
        # grandchildren still need the group-level escalation.
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        # Group signal failed — at least take the direct child down.
        try:
            proc.kill()
        except (ProcessLookupError, PermissionError):
            pass


async def _reap(proc: asyncio.subprocess.Process,
                output_cap: int = _OUTPUT_CAP) -> None:
    """Drain with bounded retention and reap the child after a kill."""
    async def _drain() -> None:
        async def _err() -> bytes:
            return (b"" if proc.stderr is None
                    else await _read_capped(proc.stderr, output_cap))
        await asyncio.gather(
            _read_capped(proc.stdout, output_cap), _err())
        await proc.wait()

    try:
        await asyncio.wait_for(_drain(), timeout=_DRAIN_TIMEOUT_S)
    except Exception:
        pass


async def run(argv: list[str] | str, *,
              cwd: str | None = None,
              env: dict[str, str] | None = None,
              timeout: float | None = None,
              shell: bool = False,
              merge_stderr: bool = False,
              output_cap: int = _OUTPUT_CAP) -> tuple[int, bytes, bytes]:
    """Run one command to completion; return (exit_code, stdout, stderr).

    `argv` is an argv list, or a command string with shell=True. stdin is
    always DEVNULL (these are unattended calls; nothing may block on input).
    With merge_stderr the child's stderr folds into stdout (stderr comes
    back as b""), matching create_subprocess_shell(STDOUT) callers.
    stdout/stderr are capped at output_cap bytes each — the pipe is drained
    to the end regardless, so a chatty child never deadlocks on a full
    buffer.

    On timeout the whole process group is killed (SIGTERM, brief grace,
    SIGKILL) and the child reaped, THEN TimeoutError propagates — the
    caller words its own error message, and no child/grandchild survives.
    A cancelled caller kills the group too before the CancelledError
    propagates.
    """
    stderr_to = (asyncio.subprocess.STDOUT if merge_stderr
                 else asyncio.subprocess.PIPE)
    kwargs = {
        "cwd": cwd, "env": env,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": stderr_to,
        "stdin": asyncio.subprocess.DEVNULL,
        # Own session => own process group, so the timeout kill can take the
        # whole tree and a Ctrl-C of the server never hits the child.
        "start_new_session": True,
    }
    if shell:
        proc = await asyncio.create_subprocess_shell(str(argv), **kwargs)
    else:
        proc = await asyncio.create_subprocess_exec(*argv, **kwargs)

    async def _collect() -> tuple[bytes, bytes]:
        # Bounded replacement for proc.communicate(): drain both streams
        # CONCURRENTLY (a full stderr pipe would otherwise stall the child),
        # then wait for exit.
        async def _err() -> bytes:
            return (b"" if proc.stderr is None
                    else await _read_capped(proc.stderr, output_cap))
        out, err = await asyncio.gather(
            _read_capped(proc.stdout, output_cap), _err())
        await proc.wait()
        return out, err

    try:
        out, err = await asyncio.wait_for(_collect(), timeout)
    except TimeoutError:
        await _kill_group(proc)
        await _reap(proc, output_cap)
        raise
    except asyncio.CancelledError:
        await _kill_group(proc)
        await _reap(proc, output_cap)
        raise
    # Fakes in tests implement the stream seam (stdout/stderr async read +
    # wait) and may omit returncode.
    rc = getattr(proc, "returncode", 0)
    return (rc if rc is not None else 0, out or b"", err or b"")


# ---- tracked background tasks ------------------------------------------------

_BG_TASKS: set[asyncio.Task] = set()


def _on_done(task: asyncio.Task) -> None:
    _BG_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        _log.error("background task %r died with %s: %s",
                   task.get_name(), type(exc).__name__, exc, exc_info=exc)


def spawn_background(coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task:
    """create_task for fire-and-forget work, minus the footguns: a strong
    reference is held until completion (asyncio only weak-refs tasks, so an
    unreferenced one can be GC'd mid-run), the task is named for dumps and
    logs, any exception is logged on completion, and shutdown_background()
    cancels + awaits everything still tracked."""
    task = asyncio.create_task(coro, name=name)
    _BG_TASKS.add(task)
    task.add_done_callback(_on_done)
    return task


async def shutdown_background(timeout: float = 5.0) -> None:
    """Cancel every tracked task still running and await their exit. Called
    from the web server's shutdown path; `timeout` bounds the wait so one
    wedged task can't hang shutdown. Only same-loop tasks are touched:
    tracked tasks bound to another loop (a test artifact — the server runs
    one loop) must neither be cancelled from here nor gathered (gather over
    cross-loop tasks raises ValueError)."""
    loop = asyncio.get_running_loop()
    pending = [t for t in _BG_TASKS if not t.done()
               and t.get_loop() is loop]
    if not pending:
        return
    for t in pending:
        t.cancel()
    # asyncio.wait (unlike wait_for(gather(...))) returns on timeout even when
    # a task suppresses cancellation; wait_for would otherwise wait forever
    # for that same cancellation-resistant task to finish.
    _, still_pending = await asyncio.wait(pending, timeout=timeout)
    if still_pending:
        _log.warning("background tasks still pending after %.1fs shutdown "
                     "timeout: %s", timeout,
                     ", ".join(sorted(t.get_name() for t in still_pending)))
