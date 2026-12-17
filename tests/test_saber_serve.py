"""Saber lifecycle wrapper: detached container stays managed by JayNet."""
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "saber-serve.sh"


def _fake_runtime(tmp_path):
    repo = tmp_path / "upstream"
    tools = repo / "tools"
    tools.mkdir(parents=True)
    (tools / "serve_27b.sh").write_text("""#!/usr/bin/env bash
# --host ${HOST:-127.0.0.1} --port $PORT (JayNet loopback patch marker)
set -u
printf 'launcher:%s:CNAME=%s\\n' "$*" "${CNAME:-}" >> "$FAKE_LOG"
if [[ " $* " == *" stop "* ]]; then exit 0; fi
exit "${FAKE_START_RC:-0}"
""")
    (tools / "serve_27b.sh").chmod(0o755)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "podman").write_text("""#!/usr/bin/env bash
set -u
printf 'runtime:%s:CNAME=%s\\n' "$*" "${CNAME:-}" >> "$FAKE_LOG"
case "$1" in
  logs) exec sleep 30 ;;
  wait) touch "$FAKE_LOG.waiting"; exec sleep "${FAKE_WAIT_S:-0.1}" ;;
  inspect) echo 0 ;;
esac
""")
    (bindir / "podman").chmod(0o755)
    return repo, bindir


def _env(tmp_path, repo, bindir):
    log = tmp_path / "calls.log"
    env = os.environ.copy()
    env.update({"SABER_REPO": str(repo), "SABER_CONTAINER": "podman",
                "PATH": f"{bindir}:{env['PATH']}", "FAKE_LOG": str(log),
                "DEVICE": "1", "PORT": "18080", "HOST": "127.0.0.1",
                "CNAME": "saber-jaynet-18080"})
    return env, log


def test_saber_waits_for_detached_container_and_cleans_up(tmp_path):
    repo, bindir = _fake_runtime(tmp_path)
    env, log = _env(tmp_path, repo, bindir)
    result = subprocess.run(
        [str(SCRIPT), "--enable-prefix-caching", "on"], env=env,
        capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert "--tp 1 --no-build --enable-prefix-caching on" in calls
    assert "runtime:logs -f saber-jaynet-18080" in calls
    assert "runtime:wait saber-jaynet-18080" in calls
    assert "runtime:inspect" in calls
    assert "launcher:--tp 1 stop" in calls


def test_saber_sigterm_stops_only_its_container(tmp_path):
    repo, bindir = _fake_runtime(tmp_path)
    env, log = _env(tmp_path, repo, bindir)
    env["FAKE_WAIT_S"] = "30"
    proc = subprocess.Popen([str(SCRIPT)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.time() + 5
    waiting = Path(str(log) + ".waiting")
    while not waiting.exists() and time.time() < deadline:
        time.sleep(0.02)
    assert waiting.exists()
    from tools.model import measure as MM
    assert MM._server_pids_by_port(18080) == [proc.pid]
    proc.send_signal(signal.SIGTERM)
    _, stderr = proc.communicate(timeout=5)
    assert proc.returncode == 143, stderr.decode()
    assert "launcher:--tp 1 stop:CNAME=saber-jaynet-18080" in log.read_text()


def test_saber_start_failure_still_cleans_up(tmp_path):
    repo, bindir = _fake_runtime(tmp_path)
    env, log = _env(tmp_path, repo, bindir)
    env["FAKE_START_RC"] = "7"
    result = subprocess.run([str(SCRIPT)], env=env,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 7
    assert "launcher:--tp 1 stop" in log.read_text()


def test_saber_refuses_unpatched_public_bind(tmp_path):
    repo, bindir = _fake_runtime(tmp_path)
    (repo / "tools" / "serve_27b.sh").write_text("#!/usr/bin/env bash\nexit 0\n")
    env, log = _env(tmp_path, repo, bindir)
    result = subprocess.run([str(SCRIPT)], env=env,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 1
    assert "loopback-host patch" in result.stderr
    assert not log.exists()


def _fake_native(tmp_path):
    repo, bindir = _fake_runtime(tmp_path)
    native = repo / "tools" / "serve_27b_native.sh"
    native.write_text("""#!/usr/bin/env bash
HOST=${HOST:-127.0.0.1}
set -u
printf 'native:%s\\n' "$*" >> "$FAKE_LOG"
if [[ "${FAKE_WAIT:-0}" != 1 ]]; then exit "${FAKE_START_RC:-0}"; fi
trap 'printf 'native:interrupted\\n' >> "$FAKE_LOG"; exit 0' INT
touch "$FAKE_LOG.waiting"
while true; do sleep 1; done
""")
    native.chmod(0o755)
    return repo, bindir


def test_saber_native_runs_in_foreground(tmp_path):
    repo, bindir = _fake_native(tmp_path)
    env, log = _env(tmp_path, repo, bindir)
    env["SABER_RUNTIME"] = "native"
    result = subprocess.run(
        [str(SCRIPT), "--enable-prefix-caching", "on"], env=env,
        capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert "native:--tp 1 --no-build --enable-prefix-caching on" in calls
    assert "runtime:" not in calls


def test_saber_native_sigterm_becomes_process_group_sigint(tmp_path):
    repo, bindir = _fake_native(tmp_path)
    env, log = _env(tmp_path, repo, bindir)
    env.update({"SABER_RUNTIME": "native", "FAKE_WAIT": "1"})
    proc = subprocess.Popen([str(SCRIPT)], env=env, start_new_session=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    waiting = Path(str(log) + ".waiting")
    deadline = time.time() + 5
    while not waiting.exists() and time.time() < deadline:
        time.sleep(0.02)
    assert waiting.exists()
    proc.send_signal(signal.SIGTERM)
    _, stderr = proc.communicate(timeout=5)
    assert proc.returncode == 143, stderr.decode()
    assert "native:interrupted" in log.read_text()


def test_saber_container_runtime_remains_explicit_fallback(tmp_path):
    repo, bindir = _fake_native(tmp_path)
    env, log = _env(tmp_path, repo, bindir)
    env["SABER_RUNTIME"] = "container"
    result = subprocess.run([str(SCRIPT)], env=env,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert "launcher:--tp 1 --no-build" in calls
    assert "runtime:wait saber-jaynet-18080" in calls
    assert "native:" not in calls


@pytest.mark.parametrize("model,launcher,extra_args", [
    ("flashnext", "serve_flashnext_native.sh", ["--fn-vision", "lazy"]),
    ("inkling", "serve_inkling_native.sh", ["--ink-prefix-cache", "2"]),
    ("occamy", "serve_occamy_native.sh", ["--spec-depth", "1"]),
    ("ripple", "ripple_serve_native.sh", ["--max-rows", "64"]),
    ("kolibri", "kolibri_serve_native.sh", ["--max-rows", "16"]),
    ("daisyrose", "serve_daisyrose_native.sh", ["--engine-budget-mib", "30500"]),
    ("qwen4", "serve_qwen4_native.sh", ["--no-capture"]),
])
def test_saber_model_uses_native_launcher_without_27b_tp_args(
        tmp_path, model, launcher, extra_args):
    repo, bindir = _fake_native(tmp_path)
    native = repo / "tools" / launcher
    native.write_text(f"""#!/usr/bin/env bash
HOST=${{HOST:-127.0.0.1}}
set -u
printf '{model}:%s\\n' "$*" >> "$FAKE_LOG"
""")
    native.chmod(0o755)
    env, log = _env(tmp_path, repo, bindir)
    env.update({"SABER_RUNTIME": "native", "SABER_MODEL": model,
                "HIP_DEVICES": "0,1"})
    result = subprocess.run(
        [str(SCRIPT), *extra_args], env=env,
        capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    expected = f"{model}:--no-build {' '.join(extra_args)}"
    assert expected in log.read_text()
    assert "--tp" not in log.read_text()


@pytest.mark.parametrize("wrapper,launcher", [
    ("saber-27b-native.sh", "serve_27b_native.sh"),
    ("saber-flashnext-native.sh", "serve_flashnext_native.sh"),
    ("saber-inkling-native.sh", "serve_inkling_native.sh"),
    ("saber-daisyrose-native.sh", "serve_daisyrose_native.sh"),
    ("saber-ripple-native.sh", "ripple_serve_native.sh"),
    ("saber-kolibri-native.sh", "kolibri_serve_native.sh"),
    ("saber-occamy-native.sh", "serve_occamy_native.sh"),
    ("saber-qwen4-native.sh", "serve_qwen4_native.sh"),
])
def test_native_compatibility_wrappers_delegate_to_unified_checkout(
        tmp_path, wrapper, launcher):
    root = Path(__file__).parents[1]
    repo = tmp_path / "repo"
    tools = repo / "tools"
    tools.mkdir(parents=True)
    log = tmp_path / "argv.log"
    target = tools / launcher
    target.write_text(f"""#!/usr/bin/env bash
printf 'repo=%s args=%s\\n' "${{SABER_REPO:-}}" "$*" > {log}
""")
    target.chmod(0o755)
    env = os.environ.copy()
    env["SABER_REPO"] = str(repo)
    script = root / "scripts" / wrapper
    result = subprocess.run([str(script), "--no-build", "--flag", "1"],
                            env=env, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert log.read_text() == f"repo={repo} args=--no-build --flag 1\n"


def test_saber_qwen4_tp1_passes_tp1_flag(tmp_path):
    repo, bindir = _fake_native(tmp_path)
    native = repo / "tools" / "serve_qwen4_native.sh"
    native.write_text("""#!/usr/bin/env bash
HOST=${HOST:-127.0.0.1}
set -u
printf 'qwen4:%s\\n' "$*" >> "$FAKE_LOG"
""")
    native.chmod(0o755)
    env, log = _env(tmp_path, repo, bindir)
    env.pop("HIP_DEVICES", None)
    env.update({"SABER_RUNTIME": "native", "SABER_MODEL": "qwen4", "DEVICE": "0"})
    result = subprocess.run(
        [str(SCRIPT), "--fn-vision", "lazy"], env=env,
        capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert "qwen4:--tp 1 --no-build --fn-vision lazy" in log.read_text()


def test_occamy_wrapper_names_a_missing_unified_launcher(tmp_path):
    script = Path(__file__).parents[1] / "scripts" / "saber-occamy-native.sh"
    env = os.environ.copy()
    env["SABER_REPO"] = str(tmp_path)
    result = subprocess.run([str(script), "--no-build"], env=env,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 1
    assert "serve_occamy_native.sh" in result.stderr
