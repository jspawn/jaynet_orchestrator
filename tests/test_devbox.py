"""devbox: per-run toolchain containers for code.run — lifecycle, network/
taint rules, cwd mapping, idle reaping, and the code.run wiring (devbox
backend when enabled, classic sandbox with a note when not)."""
import asyncio
import json
import time
from datetime import UTC
from pathlib import Path

import pytest

import tools.code.devbox as D
from runtime.tool_base import ToolContext, ToolResult
from tools.code.run import CodeRun

CFG = {"orchestrator": {"model": "local-orchestrator",
                        "litellm_base": "http://x:4000"},
       "tools": {"code": {"devbox": {"enabled": True}}}}


def _ctx(tmp_path, *, taint=False, cfg=None, extra_roots=None):
    return ToolContext(request_id="run1234567890abcdef", config=cfg or CFG,
                       budget=None, work_root=str(tmp_path / "work"),
                       tmp_root=str(tmp_path / "tmp"), private_taint=taint,
                       extra_roots=extra_roots)


@pytest.fixture(autouse=True)
def _podman_on_path(monkeypatch):
    """ensure() checks shutil.which("podman") before the patched _podman is
    ever called, so this file used to pass only on hosts WITH podman
    installed (CI's ubuntu-latest ships it — code audit item 13). Fake the
    lookup so every test passes with and without podman; tests that exercise
    the no-podman path re-patch which() themselves below (their monkeypatch
    runs after this fixture, so it wins)."""
    real = D.shutil.which
    monkeypatch.setattr(D.shutil, "which",
                        lambda c: "/usr/bin/podman" if c == "podman" else real(c))


@pytest.fixture
def podman_calls(monkeypatch, tmp_path):
    """Fake _podman: records argv, serves scripted replies by subcommand.
    Also isolates the devbox state dir — container names are request_id-
    derived, so without this tests leak state into each other."""
    calls = []
    monkeypatch.setattr(D, "_state_dir", lambda ctx: tmp_path / "devbox-state")

    async def fake(*args, timeout=30):
        calls.append(args)
        if args[:2] == ("image", "inspect"):
            return 0, "[]", ""
        if args[0] == "inspect":
            return 1, "", "no such container"
        if args[0] == "run":
            return 0, "container-id", ""
        if args[0] == "exec":
            return 0, "compiled ok", ""
        if args[0] == "stop":
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(D, "_podman", fake)
    monkeypatch.setattr(D, "_image_ok", None)
    return calls


def test_network_cut_on_private_taint(tmp_path):
    ctx = _ctx(tmp_path)
    assert not D._network(ctx)  # private workspace
    ctx.has_private_files = False
    assert D._network(ctx)
    assert D._network(_ctx(tmp_path, taint=True)) is False
    cfg = {"tools": {"code": {"devbox": {"enabled": True, "network": False}}}}
    assert D._network(_ctx(tmp_path, cfg=cfg)) is False


def test_map_cwd(tmp_path):
    ctx = _ctx(tmp_path)
    ctr = {"workdir": "/work", "tmpdir": "/tmp/run"}
    assert D.map_cwd(ctr, tmp_path / "work", ctx) == "/work"
    assert D.map_cwd(ctr, tmp_path / "work" / "src" / "pkg", ctx) == "/work/src/pkg"
    assert D.map_cwd(ctr, tmp_path / "tmp" / "scratch", ctx) == "/tmp/run/scratch"
    with pytest.raises(PermissionError):
        D.map_cwd(ctr, Path("/etc"), ctx)


def test_map_cwd_extra_roots_identity(tmp_path):
    # Extra roots (e.g. the owner's upload dir) mount at their IDENTICAL host
    # path, so attachment paths from the [Attached files] note work verbatim.
    uploads = tmp_path / "data" / "uploads" / "alice"
    ctx = _ctx(tmp_path, extra_roots=[str(uploads)])
    ctr = {"workdir": "/work", "tmpdir": "/tmp/run"}
    assert D.map_cwd(ctr, uploads, ctx) == str(uploads.resolve())
    assert (D.map_cwd(ctr, uploads / "sub", ctx)
            == str((uploads / "sub").resolve()))
    with pytest.raises(PermissionError):
        D.map_cwd(ctr, tmp_path / "data" / "uploads" / "bob", ctx)


def test_ensure_reuses_running_container(tmp_path, monkeypatch):
    calls = []

    async def running(*args, timeout=30):
        calls.append(args)
        if args[0] == "inspect":
            return 0, "true\n", ""
        return 0, "", ""
    monkeypatch.setattr(D, "_podman", running)
    monkeypatch.setattr(D, "_image_ok", None)
    ctr = asyncio.run(D.ensure(_ctx(tmp_path)))
    assert ctr is not None and ctr["name"].startswith("jaynet-devbox-")
    assert not any(c[0] == "run" for c in calls)


def test_ensure_starts_container_with_mounts(tmp_path, podman_calls):
    (tmp_path / "work").mkdir()
    uploads = (tmp_path / "data" / "uploads" / "alice").resolve()
    ctx = _ctx(tmp_path, extra_roots=[str(uploads)])
    ctx.share_private = True
    ctr = asyncio.run(D.ensure(ctx))
    assert ctr is not None and ctr["network"] is True
    run = next(c for c in podman_calls if c[0] == "run")
    argv = " ".join(run)
    assert f"{(tmp_path / 'work').resolve()}:/work:rw" in argv
    # extra roots mount at their identical host path
    assert f"{uploads}:{uploads}:rw" in argv
    assert "--rm" in run and "sleep" in run
    assert "--network" not in run
    assert any(arg.startswith("jaynet-devbox-cargo-") and
               arg.endswith("-online:/usr/local/cargo/registry:rw") for arg in run)


def test_ensure_no_network_when_tainted(tmp_path, podman_calls):
    (tmp_path / "work").mkdir()
    ctr = asyncio.run(D.ensure(_ctx(tmp_path, taint=True)))
    assert ctr["network"] is False
    run = next(c for c in podman_calls if c[0] == "run")
    assert "--network" in run and "none" in run


def test_podman_timeout_tolerates_racing_exit(monkeypatch):
    """kill() on timeout must not blow up when podman exited as the timeout
    fired — the uncaught ProcessLookupError surfaced as 'code.run→error:
    ProcessLookupError:' in eval runs (tb-analyze-access-logs, 2026-08)."""
    import asyncio as aio

    class _Proc:
        pid = 1
        returncode = None

        async def communicate(self):
            raise TimeoutError

        def kill(self):
            raise ProcessLookupError

        async def wait(self):
            return None

    async def _spawn(*a, **kw):
        return _Proc()

    monkeypatch.setattr(aio, "create_subprocess_exec", _spawn)
    rc, out, err = aio.run(D._podman("exec", "c", "true", timeout=0))
    assert rc == 124 and "timed out" in err


def test_ensure_none_without_podman(tmp_path, monkeypatch):
    monkeypatch.setattr(D.shutil, "which", lambda c: None)
    assert asyncio.run(D.ensure(_ctx(tmp_path))) is None


def test_ensure_none_when_image_missing(tmp_path, monkeypatch):
    async def no_image(*args, timeout=30):
        if args[:2] == ("image", "inspect"):
            return 1, "", "no such image"
        return 0, "", ""
    monkeypatch.setattr(D, "_podman", no_image)
    monkeypatch.setattr(D, "_image_ok", None)
    assert asyncio.run(D.ensure(_ctx(tmp_path))) is None


def test_image_probe_reprobes_after_failure(tmp_path, monkeypatch):
    """Enable-before-build order: a failed probe must NOT latch — once the
    image is built, the next call picks it up without a process restart."""
    (tmp_path / "work").mkdir()
    built = {"yes": False}

    async def fake(*args, timeout=30):
        if args[:2] == ("image", "inspect"):
            return (0, "[]", "") if built["yes"] else (1, "", "no such image")
        if args[0] == "inspect":
            return 1, "", "no such container"
        return 0, "", ""
    monkeypatch.setattr(D, "_podman", fake)
    monkeypatch.setattr(D, "_state_dir", lambda ctx: tmp_path / "devbox-state")
    monkeypatch.setattr(D, "_image_ok", None)
    assert asyncio.run(D.ensure(_ctx(tmp_path))) is None      # not built yet
    built["yes"] = True
    assert asyncio.run(D.ensure(_ctx(tmp_path))) is not None  # picked up live


def test_attempt_returns_devbox_result(tmp_path, podman_calls):
    (tmp_path / "work").mkdir()
    r, note = asyncio.run(D.attempt(
        {"command": "cargo build"}, _ctx(tmp_path), tmp_path / "work",
        "cargo build", 120, 200, 12000))
    assert note is None and r is not None and r.status == "ok"
    assert r.result["sandbox"] == "devbox" and r.result["network"] is False
    assert r.result["stdout"] == "compiled ok"
    exe = next(c for c in podman_calls if c[0] == "exec")
    assert "timeout" in exe and "cargo build" in exe


def test_attempt_taint_note(tmp_path, podman_calls):
    (tmp_path / "work").mkdir()
    r, _ = asyncio.run(D.attempt(
        {"command": "cargo build"}, _ctx(tmp_path, taint=True),
        tmp_path / "work", "cargo build", 120, 200, 12000))
    assert r.result["network"] is False
    assert "network: OFF" in r.result["note"]


def test_attempt_explicit_offline_starts_offline(tmp_path, podman_calls):
    (tmp_path / "work").mkdir()
    r, note = asyncio.run(D.attempt(
        {"command": "cargo build", "network": False}, _ctx(tmp_path),
        tmp_path / "work", "cargo build", 120, 200, 12000))
    assert note is None and r.status == "ok" and r.result["network"] is False
    run_call = next(c for c in podman_calls if c[0] == "run")
    assert "--network" in run_call and "none" in run_call
    assert not any(c[0] == "network" for c in podman_calls)


def test_attempt_failure_summary_uses_full_output_before_tail(
        tmp_path, podman_calls, monkeypatch):
    (tmp_path / "work").mkdir()

    async def failing(*args, timeout=30):
        if args[:2] == ("image", "inspect"):
            return 0, "[]", ""
        if args[0] == "inspect":
            return 1, "", ""
        if args[0] == "exec":
            return 1, "E   assert root cause\n" + "noise\n" * 1000, ""
        return 0, "", ""

    monkeypatch.setattr(D, "_podman", failing)
    result, note = asyncio.run(D.attempt(
        {"command": "pytest"}, _ctx(tmp_path), tmp_path / "work",
        "pytest", 10, 10, 100))
    assert note is None and result.status == "ok"
    assert result.result["failure_summary"] == "E   assert root cause"
    assert "root cause" not in result.result["stdout"]


def test_cut_network_recreates_forced_offline(tmp_path, monkeypatch):
    calls = []
    async def disconnect_fails(*args, timeout=30):
        return 1, "", "unsupported"
    async def fresh(ctx, *, force_offline=False):
        calls.append(force_offline)
        return {"name": "new", "network": False}
    monkeypatch.setattr(D, "_podman", disconnect_fails)
    monkeypatch.setattr(D, "ensure", fresh)
    monkeypatch.setattr(D, "_state_dir", lambda ctx: tmp_path)
    ctr = asyncio.run(D._cut_network(_ctx(tmp_path), {"name": "old", "network": True}))
    assert ctr == {"name": "new", "network": False}
    assert calls == [True]


def test_attempt_none_when_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(D.shutil, "which", lambda c: None)
    r, note = asyncio.run(D.attempt(
        {"command": "x"}, _ctx(tmp_path), tmp_path, "x", 10, 10, 100))
    assert r is None and "devbox unavailable" in note


def test_reap_idle_stops_only_stale(tmp_path, podman_calls, monkeypatch):
    monkeypatch.setattr(D, "_state_dir", lambda ctx: tmp_path / "devbox")
    sd = tmp_path / "devbox"
    sd.mkdir()
    (sd / "jaynet-devbox-old.json").write_text(json.dumps(
        {"name": "jaynet-devbox-old", "last_use": time.time() - 7200}))
    (sd / "jaynet-devbox-fresh.json").write_text(json.dumps(
        {"name": "jaynet-devbox-fresh", "last_use": time.time()}))
    asyncio.run(D.reap_idle(_ctx(tmp_path)))
    stops = [c for c in podman_calls if c[0] == "stop"]
    assert len(stops) == 1 and "jaynet-devbox-old" in stops[0]
    assert not (sd / "jaynet-devbox-old.json").exists()
    assert (sd / "jaynet-devbox-fresh.json").exists()


def test_schedule_reap_holds_reference_and_dedupes(tmp_path, monkeypatch):
    """The reaper task must be strongly referenced (an unreferenced
    create_task can be GC'd mid-pass — that's how containers leaked) and
    deduplicated while one pass is still running."""
    async def main():
        started = []

        async def fake_reap(ctx):
            started.append(1)
            await asyncio.sleep(0.05)
        monkeypatch.setattr(D, "reap_idle", fake_reap)
        D._schedule_reap(_ctx(tmp_path))
        D._schedule_reap(_ctx(tmp_path))      # dedup: one pass at a time
        await asyncio.sleep(0)
        assert len(started) == 1
        assert D._REAP_TASKS                  # strong reference held
        await asyncio.sleep(0.15)
        assert not D._REAP_TASKS              # discarded when done
    asyncio.run(main())


# ---- code.run wiring ----

def test_code_run_uses_devbox_when_enabled(project, monkeypatch):
    called = {}

    async def fake_attempt(args, ctx, cwd, command, timeout, ml, mc):
        called["command"] = command
        return ToolResult(status="ok", result={"sandbox": "devbox",
                                               "ok": True}), None
    monkeypatch.setattr(D, "attempt", fake_attempt)
    ctx = ToolContext(request_id="t", config=CFG, budget=None,
                      work_root=str(project))
    r = asyncio.run(CodeRun().execute({"command": "cargo build"}, ctx))
    assert r.status == "ok" and r.tool_name == "code.run"
    assert r.result["sandbox"] == "devbox"
    assert called["command"] == "cargo build"


def test_code_run_devbox_python_wraps_heredoc(tmp_path, monkeypatch):
    """language=python with the devbox enabled: the snippet is wrapped as a
    `python3 -` heredoc (devbox.attempt's bash transport), ORCH_EXEC_OUT/WORK
    point at the /work mount, and the host-side artifact dir + written_files
    are attached to the result."""
    (tmp_path / "work").mkdir()
    captured = {}

    async def fake_attempt(args, ctx, cwd, command, timeout, ml, mc):
        captured["command"] = command
        captured["env"] = args.get("env") or {}
        return ToolResult(status="ok", result={"sandbox": "devbox",
                                               "ok": True}), None

    monkeypatch.setattr(D, "attempt", fake_attempt)
    r = asyncio.run(CodeRun().execute(
        {"command": "print('hi')", "language": "python"}, _ctx(tmp_path)))
    assert r.status == "ok" and r.tool_name == "code.run"
    cmd = captured["command"]
    marker = cmd.split("'")[1]
    assert marker.startswith("ORCH_PY_")
    assert cmd.startswith(f"python3 - <<'{marker}'\n")
    assert cmd.rstrip().endswith(marker)         # heredoc marker closed
    assert "print('hi')" in cmd
    assert "os.chdir(os.environ.get('ORCH_EXEC_WORK')" in cmd
    env = captured["env"]
    assert env["MPLBACKEND"] == "Agg"
    assert env["ORCH_EXEC_WORK"] == "/work/exec-work"
    assert env["ORCH_EXEC_OUT"].startswith("/work/exec-out/py-")
    # host-side view of the same dir (the /work mount) attached for delivery
    out_dir = r.result["out_dir"]
    assert out_dir.startswith(str((tmp_path / "work" / "exec-out").resolve()))
    assert r.result["written_files"] == []


def test_code_run_devbox_disabled_means_classic_path(project):
    # devbox not enabled → no container involvement at all
    ctx = ToolContext(request_id="t",
                      config={"orchestrator": {"model": "m"},
                              "tools": {"code": {}}},
                      budget=None, work_root=str(project))
    r = asyncio.run(CodeRun().execute({"command": "echo hi"}, ctx))
    assert r.status == "ok" and "hi" in r.result["stdout"]


def test_code_run_devbox_gate_unneeds_confirmation(project, monkeypatch):
    # With the devbox enabled and podman on PATH, the container is the
    # sandbox — no confirmation gate even without firejail. Hermetic: fake
    # the sandboxed host + podman instead of depending on what the machine
    # running the suite has installed (CI runners ship podman but no
    # firejail, where the host gate must stay UP — the env-dependent
    # version of this test failed exactly there).
    import tools.code.run as R
    ctx = ToolContext(request_id="t", config=CFG, budget=None,
                      work_root=str(project))
    monkeypatch.setattr(R, "sandbox_missing", lambda prefix: None)
    real_which = R.shutil.which
    monkeypatch.setattr(R.shutil, "which",
                        lambda n: "/usr/bin/podman" if n == "podman"
                        else real_which(n))
    assert CodeRun().needs_confirmation({"command": "x"}, ctx) is False


def test_code_run_devbox_gate_stays_up_when_host_bare(project, monkeypatch):
    # AI-1: devbox + podman may only waive the gate when the host fallback
    # is sandboxed. With the sandbox binary missing, a failed container
    # start would land model-chosen code bare on the host — the gate stays
    # UP (this is the CI-runner shape: podman yes, firejail no).
    import tools.code.run as R
    ctx = ToolContext(request_id="t", config=CFG, budget=None,
                      work_root=str(project))
    monkeypatch.setattr(R, "sandbox_missing", lambda prefix: "firejail")
    real_which = R.shutil.which
    monkeypatch.setattr(R.shutil, "which",
                        lambda n: "/usr/bin/podman" if n == "podman"
                        else real_which(n))
    assert CodeRun().needs_confirmation({"command": "x"}, ctx) is True


def test_attempt_cuts_network_on_late_taint(tmp_path, monkeypatch):
    """The container started untainted (network on); a private tool result
    arrived later in the run — the network must be cut live, not just on
    the next container."""
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(D, "_state_dir", lambda ctx: tmp_path / "devbox-state")
    calls = []

    async def fake(*args, timeout=30):
        calls.append(args)
        if args[0] == "inspect":
            return (1, "", "") if any(c[0] == "rm" for c in calls) else (0, "true\n", "")
        return 0, "", ""
    monkeypatch.setattr(D, "_podman", fake)
    monkeypatch.setattr(D, "_image_ok", None)
    # container started WITHOUT taint → network on (cached in ctr)
    r, _ = asyncio.run(D.attempt(
        {"command": "cargo build"}, _ctx(tmp_path, taint=True),
        tmp_path / "work", "cargo build", 120, 200, 12000))
    disc = [c for c in calls if c[:2] == ("network", "disconnect")]
    assert disc, "late taint did not cut the running container's network"
    assert r.result["network"] is False


# ---- readiness audit BE-1 / QA-2: reaper failure paths --------------------

def test_reap_failed_stop_keeps_state_file(tmp_path, monkeypatch):
    """Readiness audit BE-1/QA-2: the reaper used to unlink its bookkeeping
    UNCONDITIONALLY — a failed stop left the container alive but deleted the
    only record, orphaning it forever (146 leaked containers live). The state
    file must survive a failed stop so the next pass can retry."""
    monkeypatch.setattr(D, "_state_dir", lambda ctx: tmp_path / "devbox")
    sd = tmp_path / "devbox"
    sd.mkdir()
    (sd / "jaynet-devbox-old.json").write_text(json.dumps(
        {"name": "jaynet-devbox-old", "last_use": time.time() - 7200}))
    calls = []

    async def fake(*args, timeout=30):
        calls.append(args)
        if args[0] == "stop":
            return 1, "", "container is wedged"
        return 0, "", ""
    monkeypatch.setattr(D, "_podman", fake)
    asyncio.run(D.reap_idle(_ctx(tmp_path)))
    assert any(c[0] == "stop" for c in calls)
    assert (sd / "jaynet-devbox-old.json").exists()   # NOT deleted on failure


def test_reap_drops_state_file_for_ghost_container(tmp_path, monkeypatch):
    """A stale state file whose container no longer EXISTS (its --rm already
    cleaned up) is pure debt: podman answers 'no such container', and keeping
    the file makes every later sweep pay a failing stop per ghost (live: 102
    ghosts ≈ 60s of serialized podman calls on a run's first exec). Drop it."""
    monkeypatch.setattr(D, "_state_dir", lambda ctx: tmp_path / "devbox")
    sd = tmp_path / "devbox"
    sd.mkdir()
    (sd / "jaynet-devbox-ghost.json").write_text(json.dumps(
        {"name": "jaynet-devbox-ghost", "last_use": time.time() - 7200}))

    async def fake(*args, timeout=30):
        if args[0] == "stop":
            return 125, "", ('Error: no container with name or ID '
                             '"jaynet-devbox-ghost" found: no such container')
        return 0, "", ""
    monkeypatch.setattr(D, "_podman", fake)
    asyncio.run(D.reap_idle(_ctx(tmp_path)))
    assert not (sd / "jaynet-devbox-ghost.json").exists()


def test_reap_sweeps_orphaned_containers_without_state(tmp_path, monkeypatch):
    """Readiness audit BE-1: containers whose state file is gone (crashed web
    process, previously lost bookkeeping) must still be reaped — by name
    prefix, not only by state file."""
    monkeypatch.setattr(D, "_state_dir", lambda ctx: tmp_path / "devbox")
    (tmp_path / "devbox").mkdir()
    calls = []

    async def fake(*args, timeout=30):
        calls.append(args)
        if args[0] == "ps":
            return 0, "jaynet-devbox-orphan1\njaynet-devbox-orphan2\n", ""
        if args[0] == "inspect":
            # Real podman always answers StartedAt; these orphans are old.
            from datetime import datetime
            return 0, datetime.fromtimestamp(time.time() - 7200,
                                             UTC).isoformat(), ""
        return 0, "", ""
    monkeypatch.setattr(D, "_podman", fake)
    asyncio.run(D.reap_idle(_ctx(tmp_path)))
    stops = [c for c in calls if c[0] == "stop"]
    names = {c[-1] for c in stops}
    assert names == {"jaynet-devbox-orphan1", "jaynet-devbox-orphan2"}


def test_ensure_removes_stale_same_name_container(tmp_path, monkeypatch):
    """Readiness audit BE-1: a container that died mid-run keeps its name
    taken (--rm cleanup never ran); ensure() must `rm -f` the stale one
    instead of colliding on `podman run` and downgrading to firejail."""
    monkeypatch.setattr(D, "_state_dir", lambda ctx: tmp_path / "devbox-state")
    (tmp_path / "work").mkdir()
    calls = []

    async def fake(*args, timeout=30):
        calls.append(args)
        if args[:2] == ("image", "inspect"):
            return 0, "[]", ""
        if args[0] == "inspect":
            return 0, "false\n", ""          # exists, not running
        return 0, "", ""
    monkeypatch.setattr(D, "_podman", fake)
    monkeypatch.setattr(D, "_image_ok", None)
    ctr = asyncio.run(D.ensure(_ctx(tmp_path)))
    assert ctr is not None
    rm = next(c for c in calls if c[:2] == ("rm", "-f"))
    assert any(n.startswith("jaynet-devbox-") for n in rm[2:])
    run = next(c for c in calls if c[0] == "run")
    assert rm and calls.index(rm) < calls.index(run)


def test_ensure_retries_once_on_name_collision(tmp_path, monkeypatch):
    """A race that takes our name between inspect and run gets ONE rm+retry
    before falling back to the classic sandbox."""
    monkeypatch.setattr(D, "_state_dir", lambda ctx: tmp_path / "devbox-state")
    (tmp_path / "work").mkdir()
    calls = []
    runs = {"n": 0}

    async def fake(*args, timeout=30):
        calls.append(args)
        if args[:2] == ("image", "inspect"):
            return 0, "[]", ""
        if args[0] == "inspect":
            return 1, "", "no such container"
        if args[0] == "run":
            runs["n"] += 1
            if runs["n"] == 1:
                return 1, "", 'Error: container name "jaynet-devbox-x" is already in use'
            return 0, "container-id", ""
        return 0, "", ""
    monkeypatch.setattr(D, "_podman", fake)
    monkeypatch.setattr(D, "_image_ok", None)
    ctr = asyncio.run(D.ensure(_ctx(tmp_path)))
    assert ctr is not None
    assert runs["n"] == 2
    assert any(c[:2] == ("rm", "-f") for c in calls)


def test_translate_container_command_boundaries():
    """The rewrite fires on path boundaries only — /tmp/eval-x must never
    rewrite inside /tmp/eval-x2 (a sibling with a shared prefix)."""
    from runtime.tool_base import translate_container_command as tr
    mounts = [("/tmp/eval-x", "/work"), ("/tmp/run-9", "/tmp/run")]
    cmd, mapped = tr("cd /tmp/eval-x && ls /tmp/eval-x2 && cat /tmp/eval-x/f.py",
                     mounts)
    assert "cd /work " in cmd and "/tmp/eval-x2" in cmd and "/work/f.py" in cmd
    assert mapped == ["/tmp/eval-x"]
    # quotes, end-of-string, and tmp_root
    cmd, mapped = tr('cat "/tmp/eval-x" && cp /tmp/run-9/log.txt .', mounts)
    assert '"/work"' in cmd and "/tmp/run/log.txt" in cmd
    assert mapped == ["/tmp/eval-x", "/tmp/run-9"]
    # nothing to rewrite
    cmd, mapped = tr("ls -la", mounts)
    assert cmd == "ls -la" and mapped == []


def test_attempt_translates_host_paths(tmp_path, podman_calls):
    """fs.* show the model HOST paths; `cd <host work_root>` inside the
    container fails ('No such file or directory') and got retried 17x in a
    live eval (delegate-strength-routing). attempt() rewrites work_root →
    /work in the command text and tells the model it did."""
    ctx = _ctx(tmp_path)
    cwd = tmp_path / "work"
    cwd.mkdir(parents=True)
    host = str(cwd.resolve())
    cmd = f"cd {host} && python3 -m pytest -q"
    result, note = asyncio.run(D.attempt({"command": cmd}, ctx, cwd, cmd,
                                         30, 200, 12000))
    assert result is not None and result.status == "ok"
    exec_calls = [c for c in podman_calls if c[0] == "exec"]
    assert exec_calls, "no podman exec recorded"
    sent = exec_calls[-1][-1]          # bash -c <command> — the command tail
    assert "cd /work " in sent and host not in sent
    assert result.result.get("path_note", "").startswith(
        "host paths in the command were translated")


def test_reap_skips_young_orphans(tmp_path, monkeypatch):
    """The orphan sweep built its known-set from state files at PASS START —
    a container created mid-pass (the ensure() that scheduled the reaper does
    exactly that) got stopped as a false orphan, and the run's next exec hit
    'no such container' (live: code-bugfix eval turn 2). Fresh containers
    (StartedAt younger than the TTL) are not orphans."""
    monkeypatch.setattr(D, "_state_dir", lambda ctx: tmp_path / "devbox")
    (tmp_path / "devbox").mkdir()
    now = time.time()
    calls = []

    async def fake(*args, timeout=30):
        calls.append(args)
        if args[0] == "ps":
            return 0, "jaynet-devbox-young\njaynet-devbox-old\n", ""
        if args[0] == "inspect":
            ts = now - 60 if "young" in args[-1] else now - 7200
            from datetime import datetime
            return 0, datetime.fromtimestamp(ts, UTC).isoformat(), ""
        return 0, "", ""
    monkeypatch.setattr(D, "_podman", fake)
    asyncio.run(D.reap_idle(_ctx(tmp_path)))
    stopped = {c[-1] for c in calls if c[0] == "stop"}
    assert stopped == {"jaynet-devbox-old"}


def test_reap_parses_real_podman_started_at(tmp_path, monkeypatch):
    """Podman really prints '2026-09-24 04:09:09.791582676 +0200 CEST' — the
    named zone broke fromisoformat, the young-guard never fired, and every
    stateless box was stopped on sight (live: fanout runs lost their devbox
    ~30s in, 'no such container' on the next exec). Unparseable must fail
    SAFE (skip), and the real format must date correctly."""
    from tools.code.devbox import _parse_podman_time
    assert _parse_podman_time("2026-09-24 04:09:09.791582676 +0200 CEST")
    assert _parse_podman_time("2026-09-24T04:09:09.791582+02:00")
    assert _parse_podman_time("garbage") is None

    monkeypatch.setattr(D, "_state_dir", lambda ctx: tmp_path / "devbox")
    (tmp_path / "devbox").mkdir()
    now = time.time()
    calls = []

    def podman_ts(epoch: float) -> str:
        from datetime import datetime
        d = datetime.fromtimestamp(epoch).astimezone()
        return d.strftime("%Y-%m-%d %H:%M:%S.%f %z ") + "CEST"

    async def fake(*args, timeout=30):
        calls.append(args)
        if args[0] == "ps":
            return 0, "jaynet-devbox-young\njaynet-devbox-old\n", ""
        if args[0] == "inspect":
            ts = now - 30 if "young" in args[-1] else now - 7200
            return 0, podman_ts(ts), ""
        return 0, "", ""
    monkeypatch.setattr(D, "_podman", fake)
    asyncio.run(D.reap_idle(_ctx(tmp_path)))
    stopped = {c[-1] for c in calls if c[0] == "stop"}
    assert stopped == {"jaynet-devbox-old"}


def test_attempt_recovers_ghost_container(tmp_path, monkeypatch):
    """exec against a container that vanished mid-run (reaped during a long
    judge pause) must not surface as an ok-wrapped failure the model retries
    forever: drop the stale state, recreate, retry ONCE."""
    monkeypatch.setattr(D, "_state_dir", lambda ctx: tmp_path / "devbox-state")
    monkeypatch.setattr(D, "_image_ok", None)
    calls = []
    execs = [0]

    async def fake(*args, timeout=30):
        calls.append(args)
        if args[:2] == ("image", "inspect"):
            return 0, "[]", ""
        if args[0] == "inspect":
            return 1, "", "no such container"
        if args[0] == "run":
            return 0, "container-id", ""
        if args[0] == "ps":
            return 0, "", ""
        if args[0] == "exec":
            execs[0] += 1
            if execs[0] == 1:
                name = [c for c in calls if c[0] == "run"][-1][2]
                return 125, "", (f'Error: no container with name or ID "{name}" '
                                 "found: no such container")
            return 0, "compiled ok", ""
        return 0, "", ""
    monkeypatch.setattr(D, "_podman", fake)

    ctx = _ctx(tmp_path)
    cwd = tmp_path / "work"
    cwd.mkdir(parents=True)
    result, note = asyncio.run(
        D.attempt({"command": "make"}, ctx, cwd, "make", 30, 200, 12000))
    assert result is not None and result.status == "ok"
    assert result.result["stdout"] == "compiled ok"
    assert execs[0] == 2                              # one retry, not a loop
    runs = [c for c in calls if c[0] == "run"]
    assert len(runs) == 2                             # fresh container created
