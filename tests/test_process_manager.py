"""Managed-process argv, long-line output, and process-group kill regressions."""
import asyncio
import os
import shlex
import signal
import sys

from runtime.process_manager import ProcessManager


def test_oversized_log_line_is_drained_and_process_reaped():
    async def main():
        pm = ProcessManager()
        pm.add("long-line", shlex.join([
            sys.executable, "-c", "print('x' * 200000)"]), restart=False)
        mp = pm._procs["long-line"]
        await pm.start_one("long-line")
        await asyncio.wait_for(mp._task, timeout=5)
        assert mp.proc.returncode == 0
        assert any(len(line) == 200000 for line in mp.log)

    asyncio.run(main())


def test_sigterm_timeout_escalates_to_process_group(monkeypatch):
    class _Proc:
        pid = 123
        returncode = None

        def __init__(self):
            self.waits = 0

        async def wait(self):
            self.waits += 1
            if self.waits == 1:
                raise TimeoutError
            self.returncode = -9

        def kill(self):
            self.returncode = -9

    signals = []
    monkeypatch.setattr(os, "getpgid", lambda pid: 456)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))
    pm = ProcessManager()
    pm.add("stubborn", "unused", kill_signal=signal.SIGTERM)
    mp = pm._procs["stubborn"]
    mp.proc = _Proc()
    asyncio.run(pm._kill(mp))
    assert (456, signal.SIGKILL) in signals
    assert mp.proc.waits == 2


def test_spawn_errors_count_toward_max_restarts(tmp_path):
    pm = ProcessManager()
    pm.add("bad", "true", cwd=str(tmp_path / "no-such-dir"), restart_delay=0.01)
    mp = pm._procs["bad"]
    mp.max_restarts = 2
    asyncio.run(pm._run_loop(mp))
    assert mp.restarts == 3   # capped: 3 failed attempts, then give up
    assert any("giving up" in line for line in mp.log)


def test_stats_mtp_acceptance_weighted_over_buffer():
    import collections

    pm = ProcessManager()
    pm.add("brain", "true")
    pm._procs["brain"].log = collections.deque([
        "[pm] starting: /srv/orchestrator/scripts/start-model.sh brain",
        "slot update_slots: id  0 | task 1 | accepted  2/ 3 draft tokens",
        "slot update_slots: id  0 | task 2 | accepted  1/ 3 draft tokens",
        "slot print_timing: id  0 | task 2 | eval time = 100.00 ms / 5 runs",
        "slot update_slots: id  0 | task 3 | accepted  3/ 3 draft tokens (restore checkpoint)",
    ], maxlen=2000)
    st = pm.stats("brain")
    assert st["mtp_events"] == 3
    assert st["mtp_accepted"] == 6
    assert st["mtp_drafted"] == 9
    assert st["mtp_acceptance"] == round(6 / 9, 3)


def test_stats_empty_without_draft_lines_or_unknown_process():
    import collections

    pm = ProcessManager()
    pm.add("specialist", "true")
    pm._procs["specialist"].log = collections.deque(
        ["[pm] started pid=1", "some other log line"], maxlen=2000)
    assert pm.stats("specialist") == {}
    assert pm.stats("nonexistent") == {}
