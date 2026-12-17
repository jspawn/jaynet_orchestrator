"""Shared isolated verifier body for new and previously imported Harbor tasks."""
import hashlib

# The checker runs under python -I without project imports. Only replace the
# exact old generated body, preserving each task's image, timeout and artifacts.
_LEGACY = "adc4a9a9b2c8dba0000833f42c2a500655985499178a1bb3cfe2a48b12e6ae19"
_MARKER = "def _run(*argv, timeout):"


def upgrade(script: str) -> str:
    header, marker, body = script.partition(_MARKER)
    if marker and "VERIFIER_IMAGE = " in header and hashlib.sha256(
            (marker + body).encode()).hexdigest() == _LEGACY:
        return header + SEPARATE_BODY
    return script


SEPARATE_BODY = """\
import time

deadline = time.monotonic() + TIMEOUT_S + 180

def _run(*argv, timeout):
    timeout = min(timeout, max(0.1, deadline - time.monotonic()))
    try:
        return subprocess.run(list(argv), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        infra("container operation failed or timed out", -1)

def _clean_path(raw):
    p = posixpath.normpath(str(raw or "").strip())
    if not p.startswith("/") or p == "/" or ".." in p.split("/"):
        return None
    return p

def infra(stage, code):
    print("Harbor infrastructure:", stage, "exit", code)
    sys.exit(86)

def checked(stage, *argv, timeout=20):
    proc = _run("podman", *argv, timeout=timeout)
    if proc.returncode:
        infra(stage, proc.returncode)

def totals():
    report = _run("podman", "exec", vcid, "head", "-c", "65536",
                  "/logs/verifier/ctrf.json", timeout=10)
    try:
        summary = json.loads(report.stdout)["results"]["summary"]
        return " ".join(f"{k}={summary[k]}" for k in ("tests", "passed", "failed", "skipped")
                        if type(summary.get(k)) is int)
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""

start = _run("podman", "run", "-d", "--entrypoint", "", VERIFIER_IMAGE,
             "sleep", "infinity", timeout=60)
if start.returncode != 0:
    infra("verifier start", start.returncode)
vcid = start.stdout.decode("utf-8", "replace").strip().splitlines()[-1]
stage = tempfile.mkdtemp(prefix="benchlab-artifacts-")
try:
    paths = ARTIFACTS or [WORKDIR]
    manifest = []
    for idx, raw in enumerate(paths):
        norm = _clean_path(raw)
        if not norm:
            infra("invalid artifact path", idx)
        dst = os.path.join(stage, f"art-{idx}")
        cp_out = _run("podman", "cp", f"{CID}:{norm}", dst, timeout=60)
        if cp_out.returncode != 0 or not os.path.lexists(dst):
            exists = _run("podman", "exec", CID, "test", "-e", norm, timeout=10)
            if exists.returncode != 1:
                infra(f"export artifact {idx}", cp_out.returncode)
            manifest.append(f"{idx}=missing")
            continue
        if os.path.islink(dst):
            print(f"Unsupported symlink artifact {idx}")
            sys.exit(1)
        if os.path.isdir(dst):
            checked("clear target", "exec", vcid, "rm", "-rf", norm)
            checked("create target", "exec", vcid, "mkdir", "-p", norm)
            source = os.path.join(dst, ".")
            size = sum(os.lstat(os.path.join(d, f)).st_size
                       for d, _, files in os.walk(dst) for f in files)
        else:
            checked("create parent", "exec", vcid, "mkdir", "-p", posixpath.dirname(norm) or "/")
            source = dst
            size = os.stat(dst).st_size
        checked(f"import artifact {idx}", "cp", source, f"{vcid}:{norm}", timeout=60)
        manifest.append(f"{idx}={size}B")

    checked("prepare logs", "exec", vcid, "mkdir", "-p", "/logs/verifier")
    proc = _run("podman", "exec", "-e", "TEST_DIR=/tests", vcid,
                "bash", "/tests/test.sh", timeout=TIMEOUT_S)

    passed = None
    r_txt = _run("podman", "exec", vcid, "cat", "/logs/verifier/reward.txt", timeout=10)
    if r_txt.returncode == 0 and r_txt.stdout.strip():
        try:
            passed = float(r_txt.stdout.decode("utf-8", "replace").strip().splitlines()[0]) >= 1.0
        except ValueError:
            passed = False
    if passed is None:
        r_json = _run("podman", "exec", vcid, "cat", "/logs/verifier/reward.json", timeout=10)
        if r_json.returncode == 0 and r_json.stdout.strip():
            try:
                payload = json.loads(r_json.stdout.decode("utf-8", "replace"))
                if isinstance(payload, dict) and "reward" in payload:
                    passed = float(payload["reward"]) >= 1.0
                elif isinstance(payload, dict) and payload:
                    passed = all(float(v) >= 1.0 for v in payload.values())
                else:
                    passed = False
            except (ValueError, TypeError):
                passed = False
    has_reward = passed is not None
    if not has_reward:
        if proc.returncode in (125, 126, 127):
            infra("verifier exec", proc.returncode)
        passed = proc.returncode == 0
    if not passed:
        reward = "rejected" if has_reward else "absent"
        print(f"Harbor test exit={proc.returncode} reward={reward} {totals()} artifacts:",
              ", ".join(manifest)[:300])
    sys.exit(0 if passed else 1)
finally:
    deadline = time.monotonic() + 30
    try:
        _run("podman", "rm", "-f", vcid, timeout=30)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
"""
