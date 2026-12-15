"""runtime.proc — the shared subprocess runner (process-group kill on
timeout, no orphans, no zombies) and the tracked background-task helper
(spawn_background / shutdown_background)."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import time

import pytest
from conftest import run

from runtime import proc as P


def _dead(pid: int, within: float = 3.0) -> bool:
    """Poll until the pid is fully gone (reaped — a zombie still 'exists'
    for os.kill(pid, 0), so this passing means no zombie AND no orphan)."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


# ---- run(): capture + exit codes ----------------------------------------------


def test_run_captures_streams_and_exit_code():
    rc, out, err = run(P.run(["bash", "-c", "echo hi; echo oops >&2; exit 3"]))
    assert rc == 3
    assert out == b"hi\n"
    assert err == b"oops\n"


def test_run_shell_with_env_and_merged_stderr():
    rc, out, err = run(P.run(
        "echo val=$FOO; echo oops >&2", shell=True, merge_stderr=True,
        env={"FOO": "bar", "PATH": os.environ.get("PATH", "")}))
    assert rc == 0
    assert b"val=bar" in out and b"oops" in out
    assert err == b""


def test_run_missing_program_raises_oserror():
    with pytest.raises(OSError):
        run(P.run(["/no/such/binary-xyz"]))


def test_run_output_cap_truncates_but_drains(tmp_path):
    """Audit 2026-10-06 #14: communicate() buffered the child's ENTIRE
    output in memory. Now: the pipe is drained to the end (the child never
    deadlocks on a full buffer) but only output_cap bytes per stream are
    kept, with a truncation marker."""
    big = 200_000
    rc, out, err = run(P.run(
        ["bash", "-c", f"head -c {big} /dev/zero | tr '\\0' 'A'; "
                       f"head -c {big} /dev/zero | tr '\\0' 'B' >&2"],
        output_cap=10_000))
    assert rc == 0                                   # ran to completion
    assert out.startswith(b"A" * 100)
    assert b"truncated by proc.run" in out and len(out) < 11_000
    assert b"truncated by proc.run" in err and len(err) < 11_000


def test_run_output_cap_under_limit_untouched():
    rc, out, err = run(P.run(["bash", "-c", "echo small"], output_cap=1024))
    assert rc == 0 and out == b"small\n" and b"truncated" not in out


# ---- run(): timeout / cancellation kill the whole tree -------------------------


def test_timeout_kills_process_group_and_reaps(tmp_path):
    """The timeout path SIGTERMs/SIGKILLs the child's whole process group —
    a grandchild (`sleep 60`) must not survive holding the pipes (the h5i
    30s-hang bug), and the direct child must be reaped, not zombied."""
    child_pid = tmp_path / "child.pid"
    grand_pid = tmp_path / "grand.pid"
    script = (f"echo $$ > {child_pid}; sleep 60 & echo $! > {grand_pid}; wait")
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        run(P.run(["bash", "-c", script], timeout=1))
    assert time.monotonic() - t0 < 15      # never waits out the 60s sleeps
    pid = int(child_pid.read_text())
    gpid = int(grand_pid.read_text())
    assert _dead(pid), "direct child survived (or was left a zombie)"
    assert _dead(gpid), "grandchild survived the timeout — group not killed"


def test_cancellation_kills_process_group(tmp_path):
    grand_pid = tmp_path / "grand.pid"
    script = f"sleep 60 & echo $! > {grand_pid}; wait"

    async def main():
        task = asyncio.create_task(P.run(["bash", "-c", script]))
        for _ in range(200):               # poll for the grandchild's pid file
            if grand_pid.exists():
                break
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(main())
    assert _dead(int(grand_pid.read_text()))


# ---- spawn_background / shutdown_background ------------------------------------


def test_spawn_background_tracks_and_logs_failure(caplog):
    async def main():
        async def boom():
            raise ValueError("kaboom")
        t = P.spawn_background(boom(), name="test-boom")
        assert t in P._BG_TASKS
        await asyncio.sleep(0.1)           # let it finish + done callback run
        assert t.done()
        assert t not in P._BG_TASKS        # discarded on completion

    with caplog.at_level(logging.ERROR, logger="runtime.proc"):
        run(main())
    assert any("test-boom" in r.getMessage() for r in caplog.records)
    assert any(r.exc_info and isinstance(r.exc_info[1], ValueError)
               for r in caplog.records)


def test_spawn_background_success_is_silent(caplog):
    async def main():
        async def ok():
            return 42
        t = P.spawn_background(ok(), name="test-ok")
        assert await t == 42
        await asyncio.sleep(0.05)
        assert t not in P._BG_TASKS

    with caplog.at_level(logging.ERROR, logger="runtime.proc"):
        run(main())
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_shutdown_background_cancels_and_awaits():
    async def main():
        started = asyncio.Event()

        async def long():
            started.set()
            await asyncio.sleep(60)

        t = P.spawn_background(long(), name="test-long")
        await started.wait()
        assert t in P._BG_TASKS
        await P.shutdown_background()
        await asyncio.sleep(0.05)          # flush done callbacks
        assert t.cancelled()
        # own task discarded; the set may still hold foreign-loop tasks left
        # by earlier web tests (they can never be awaited from this loop)
        assert t not in P._BG_TASKS

    run(main())


def test_shutdown_background_ignores_foreign_loop_tasks():
    """Tasks spawned on another (test-scoped) loop must not break shutdown:
    gathering cross-loop tasks raises ValueError — this bit the full suite,
    where earlier web tests leave tracked tasks bound to closed loops."""
    foreign = asyncio.new_event_loop()

    async def make():
        P.spawn_background(asyncio.sleep(60), name="foreign-loop")
        await asyncio.sleep(0)                     # let it actually start

    foreign.run_until_complete(make())
    assert any(not t.done() for t in P._BG_TASKS)
    run(P.shutdown_background())                   # must not raise
    # cleanup: cancel on the loop that owns the task
    foreign.run_until_complete(P.shutdown_background())
    foreign.close()


def test_shutdown_background_logs_cancellation_resistant_task(caplog):
    async def main():
        started = asyncio.Event()
        stop = asyncio.Event()

        async def stubborn():
            started.set()
            while not stop.is_set():
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    continue

        task = P.spawn_background(stubborn(), name="stubborn-shutdown")
        await started.wait()
        await P.shutdown_background(timeout=0.01)
        stop.set()
        await task

    with caplog.at_level(logging.WARNING, logger="runtime.proc"):
        run(main())
    assert "stubborn-shutdown" in caplog.text


def test_kill_group_sigkills_group_even_when_term_exit_is_immediate(monkeypatch):
    class _Proc:
        pid = 123

        async def wait(self):
            return 0

    sent = []
    monkeypatch.setattr(os, "getpgid", lambda pid: 123)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: sent.append(sig))
    run(P._kill_group(_Proc()))
    # The leader exiting does not prove SIGTERM-ignoring grandchildren exited.
    assert sent == [signal.SIGTERM, signal.SIGKILL]


def test_reap_uses_capped_stream_reader(monkeypatch):
    class _Stream:
        def __init__(self):
            self.chunks = [b"x" * 20000, b""]

        async def read(self, _n):
            return self.chunks.pop(0)

    class _Proc:
        def __init__(self):
            self.stdout = _Stream()
            self.stderr = None

        async def wait(self):
            return 0

        async def communicate(self):
            raise AssertionError("unbounded communicate() must not be used")

    caps = []
    real_read = P._read_capped

    async def capped(stream, cap):
        caps.append(cap)
        return await real_read(stream, cap)

    monkeypatch.setattr(P, "_read_capped", capped)
    run(P._reap(_Proc(), output_cap=10))
    assert caps == [10]


@pytest.mark.asyncio
async def test_communicate_capped_bounds_memory_and_kills_pgroup(tmp_path):
    from runtime.proc import communicate_capped
    from runtime.serving import pid_alive
    p = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        "import sys; sys.stdout.write('A'*20000 + 'TAIL_MARKER\\n'); sys.stdout.flush()",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    out, err, timed_out = await communicate_capped(p, timeout=10, cap=2048)
    assert not timed_out and b"[earlier output truncated" in out
    assert len(out) <= 2048 + 128 and b"TAIL_MARKER" in out and err == b""

    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(gc.pid))\n"
        "time.sleep(30)\n"
    )
    p2 = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out2, _, timed_out2 = await communicate_capped(p2, timeout=0.6, cap=1024)
        assert timed_out2 is True and out2 == b""
        if pid_file.exists():
            gc_pid = int(pid_file.read_text().strip())
            for _ in range(20):
                if not pid_alive(gc_pid):
                    break
                await asyncio.sleep(0.05)
            assert not pid_alive(gc_pid)
    finally:
        try:
            os.killpg(p2.pid, signal.SIGKILL)
        except OSError:
            pass
