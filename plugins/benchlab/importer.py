"""benchlab importer — convert modern public agent benchmarks into JayNet eval cases.

Supported sources:

  terminal-bench   Terminal-Bench 4.1 (Harbor format, Apache-2.0) cloned by
                   bench.fetch from harbor-framework/terminal-bench@v4.1.0.
                   Each task dir carries task.toml + instruction.md +
                   environment/ (Dockerfile or docker_image, optional
                   docker-compose.yaml) + tests/ (test.sh writing
                   /logs/verifier/reward.txt, optional separate verifier
                   Dockerfile, or pytest fallback). Runs inside a rootless
                   podman container with host-side hidden test staging (or
                   separate verifier container) and deterministic grading
                   (judge: off).
  browsecomp       OpenAI BrowseComp (browse_comp_test_set.csv, public blob,
                   no token). Rows are XOR-decrypted with their per-row canary
                   at import time and converted into exact-match research cases
                   (ids bc-NNNN, tag browsecomp).
  bfcl             Berkeley Function Calling Leaderboard v4 (Apache-2.0, no
                   token): single-turn Python + live categories from gorilla
                   as stub-tool cases with deterministic argument matching
                   (judge: off).

Every produced case is validated with runtime.eval_cases.validate_case_dict
before writing and parsed back afterwards; only tb-*/bc-*/bfcl-* files the
importer owns are ever overwritten.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath

import yaml

from runtime.bfcl_match import sanitize_name
from runtime.eval_cases import parse_case, validate_case_dict
from runtime.podman import podman as _shared_podman

log = logging.getLogger(__name__)


class SkipTask(Exception):
    """A benchmark task that cannot become a sound eval case on this host."""


# ---- shared HTTP + ID helpers -------------------------------------------------

_ID_OK = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")
_IMAGE_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}$")


def sanitize_task_id(prefix: str, name: str) -> str:
    """`tb-`/`bc-`/`bfcl-` + a case-id-safe form of the upstream task name."""
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(name)).strip("-_").lower()
    clean = re.sub(r"-{2,}", "-", clean) or "task"
    if not clean[0].isalnum():
        clean = "x" + clean
    cid = f"{prefix}-{clean}"
    if not _ID_OK.match(cid):
        raise SkipTask(f"cannot derive a valid case id from '{name}'")
    return cid


def _http_get(url: str, token: str | None = None, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "jaynet-benchlab"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace").strip()[:300]
        except OSError:
            detail = ""
        msg = f"HTTP {e.code} from {url}"
        if detail:
            msg += f" — {detail}"
        raise RuntimeError(msg) from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"cannot reach {url}: {e.reason}") from e


# ---- Terminal-Bench 4.1 (Harbor format, podman containers) --------------------

TB_REPO_URL = os.environ.get(
    "BENCHLAB_TB_REPO",
    "https://github.com/harbor-framework/terminal-bench.git",
)
TB_REPO_REF = os.environ.get("BENCHLAB_TB_REF", "v4.1.0")
TB_VERSION_TAG = "tb-4.1"
TB_FULL_TURN_WALL_CLOCK_S = 1200
TB_DEFAULT_VERIFIER_TIMEOUT_S = 420
_PODMAN_BUILD_TIMEOUT_S = 3600
_PODMAN_PULL_TIMEOUT_S = 600
_TB_COMPOSE_NAMES = ("docker-compose.yaml", "docker-compose.yml")
_CANARY_COMMENT_RE = re.compile(
    r"^\s*<!--\s*harbor-canary\b[^>]*-->\s*\n?", re.I | re.M)


def _podman(*args: str, timeout: int = 120) -> tuple[int, bytes]:
    """One podman call: (exit_code, combined_output); never raises."""
    return _shared_podman(*args, timeout=timeout)


def _has_harbor_tasks(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    return any(p.is_dir() and (p / "task.toml").is_file()
               for p in directory.iterdir())


def find_tb_tasks_root(cache: Path) -> Path | None:
    """Locate the directory containing Harbor task folders (either
    `<cache>/tasks/<name>` or `<cache>/<name>`)."""
    cache = Path(cache)
    for candidate in (cache / "tasks", cache):
        if _has_harbor_tasks(candidate):
            return candidate
    return None


def _read_task_toml(task_dir: Path) -> dict:
    toml_path = task_dir / "task.toml"
    if not toml_path.is_file():
        raise SkipTask(f"no task.toml in {task_dir.name}")
    try:
        data = tomllib.loads(toml_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise SkipTask(f"bad task.toml: {e}") from e
    return data if isinstance(data, dict) else {}


def _read_instruction(task_dir: Path) -> str:
    inst_path = task_dir / "instruction.md"
    if not inst_path.is_file():
        raise SkipTask("no instruction.md")
    raw = inst_path.read_text(encoding="utf-8", errors="replace")
    cleaned = _CANARY_COMMENT_RE.sub("", raw).strip()
    if not cleaned:
        raise SkipTask("instruction.md is empty")
    return cleaned


def _int_opt(mapping: dict, key: str, default: int = 0) -> int:
    val = mapping.get(key)
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _dict_opt(mapping: dict, key: str) -> dict:
    val = mapping.get(key)
    return val if isinstance(val, dict) else {}


def parse_tb_task(task_dir: Path) -> dict:
    """Parse one Harbor-format Terminal-Bench task directory."""
    task_dir = Path(task_dir)
    if not task_dir.is_dir():
        raise SkipTask(f"no such task directory: {task_dir.name}")
    cfg = _read_task_toml(task_dir)
    instruction = _read_instruction(task_dir)
    env = _dict_opt(cfg, "environment")
    agent = _dict_opt(cfg, "agent")
    verifier = _dict_opt(cfg, "verifier")
    meta = _dict_opt(cfg, "metadata")
    task_sec = _dict_opt(cfg, "task")
    env_dir = task_dir / "environment"
    df = env_dir / "Dockerfile"
    dockerfile = df if df.is_file() else None
    tests_dir = task_dir / "tests"
    vdf = tests_dir / "Dockerfile"
    verifier_df = vdf if vdf.is_file() else None
    verifier_separate = (
        str(verifier.get("environment_mode") or "").strip().lower() == "separate"
        or verifier_df is not None
    )
    raw_artifacts = cfg.get("artifacts")
    artifacts = ([str(a).strip() for a in raw_artifacts
                  if isinstance(a, str) and a.strip()]
                 if isinstance(raw_artifacts, list) else [])
    docker_image = str(env.get("docker_image") or "").strip()
    return {
        "name": task_dir.name,
        "instruction": instruction,
        "description": str(task_sec.get("description") or "").strip(),
        "difficulty": str(meta.get("difficulty") or "").strip(),
        "category": str(meta.get("category") or "").strip(),
        "env": env,
        "agent": agent,
        "verifier": verifier,
        "env_dir": env_dir if env_dir.is_dir() else task_dir,
        "dockerfile": dockerfile,
        "docker_image": docker_image,
        "verifier_dockerfile": verifier_df,
        "verifier_separate": verifier_separate,
        "artifacts": artifacts,
        "gpus": _int_opt(env, "gpus", 0),
        "memory_mb": _int_opt(env, "memory_mb", 0),
        "allow_internet": bool(env.get("allow_internet", True)),
    }


def scan_tb_catalog(root: Path) -> dict[str, dict]:
    """Scan a Harbor tasks directory; reports per-task metadata and any
    local-host skip reason (e.g. GPU required, missing Dockerfile/image,
    missing tests)."""
    root = Path(root)
    out: dict[str, dict] = {}
    if not root.is_dir():
        return out
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        if not (d / "task.toml").is_file():
            continue
        try:
            info = parse_tb_task(d)
        except SkipTask as e:
            out[d.name] = {"skip_reason": str(e)}
            continue
        reason = ""
        if info["gpus"] > 0:
            reason = f"requires {info['gpus']} container GPU(s)"
        elif info["dockerfile"] is None and not info["docker_image"]:
            reason = "no environment/Dockerfile or docker_image"
        elif not _has_harbor_tests(d / "tests"):
            reason = "no tests/test.sh or pytest tests"
        out[d.name] = {
            "difficulty": info["difficulty"],
            "category": info["category"],
            "gpus": info["gpus"],
            "memory_mb": info["memory_mb"],
            "skip_reason": reason,
        }
    return out


def _has_harbor_tests(tests_dir: Path) -> bool:
    if not tests_dir.is_dir():
        return False
    if (tests_dir / "test.sh").is_file():
        return True
    return any(f.is_file() and f.name.startswith("test")
               for f in tests_dir.rglob("*.py"))


# ---- image qualification, builds & optional pytest layer ----------------------

def _qualify_image_name(name: str) -> str:
    """Fully-qualify a short image reference so rootless podman never stalls
    on interactive short-name resolution prompts."""
    name = str(name).strip()
    if "/" not in name:
        return f"docker.io/library/{name}"
    first = name.split("/", 1)[0]
    if "." in first or ":" in first or first == "localhost":
        return name
    return f"docker.io/{name}"


_FROM_RE = re.compile(
    r"^([ \t]*FROM[ \t]+(?:--platform=\S+[ \t]+)?)(\S+)([^\n]*)$", re.M | re.I)
_FROM_AS_RE = re.compile(
    r"^[ \t]*FROM[ \t]+(?:--platform=\S+[ \t]+)?\S+[ \t]+AS[ \t]+(\S+)",
    re.M | re.I)


def _qualify_dockerfile_text(src: str) -> tuple[str, list[str]]:
    stages = {m.group(1).lower() for m in _FROM_AS_RE.finditer(src)}
    bases: list[str] = []

    def _rep(m: re.Match) -> str:
        name = m.group(2)
        if name.lower() in stages or name.lower() == "scratch" or "$" in name:
            return m.group(0)
        qualified = _qualify_image_name(name)
        bases.append(qualified)
        return m.group(1) + qualified + m.group(3)

    return _FROM_RE.sub(_rep, src), bases


def _qualify_dockerfile(df: Path) -> list[str]:
    """Rewrite FROM image names in a staged Dockerfile in place; returns
    referenced base images for pre-pull."""
    src = df.read_text(encoding="utf-8", errors="replace")
    out, bases = _qualify_dockerfile_text(src)
    if out != src:
        df.write_text(out, encoding="utf-8")
    return bases


def _build_qualified_dockerfile(context_dir: Path, dockerfile: Path,
                                tag: str) -> tuple[int, bytes]:
    """Build `dockerfile` against `context_dir` after qualifying short FROM
    references in a temp Containerfile copy (never mutates the git clone and
    never stalls on hosts without podman short-name aliasing)."""
    src = dockerfile.read_text(encoding="utf-8", errors="replace")
    out, _ = _qualify_dockerfile_text(src)
    if out == src:
        return _podman("build", "-t", tag, "-f", str(dockerfile),
                       str(context_dir), timeout=_PODMAN_BUILD_TIMEOUT_S)
    fd, tmp_name = tempfile.mkstemp(prefix="benchlab-df-", suffix=".Containerfile")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(out)
        return _podman("build", "-t", tag, "-f", tmp_name,
                       str(context_dir), timeout=_PODMAN_BUILD_TIMEOUT_S)
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def tb_image_tag(task_dir: Path) -> str:
    """Return the podman image tag for a Harbor task: either a content-hashed
    local build tag (`benchlab-tb-<name>-<hash>`) for `environment/Dockerfile`
    or the qualified `environment.docker_image` reference."""
    info = parse_tb_task(task_dir)
    if info["dockerfile"] is not None:
        env_dir = info["env_dir"]
        h = hashlib.sha256()
        h.update(info["dockerfile"].read_bytes())
        for f in sorted(env_dir.rglob("*")):
            if f.is_file():
                h.update(f.relative_to(env_dir).as_posix().encode())
        slug = re.sub(r"[^a-z0-9]+", "-", task_dir.name.lower()).strip("-") or "task"
        return f"benchlab-tb-{slug}-{h.hexdigest()[:12]}"
    if info["docker_image"]:
        qualified = _qualify_image_name(info["docker_image"])
        if not _IMAGE_OK.fullmatch(qualified):
            raise SkipTask(f"unsafe docker_image reference: {info['docker_image']!r}")
        return qualified
    raise SkipTask("no environment/Dockerfile or environment.docker_image")


def tb_verifier_image_tag(task_dir: Path) -> str | None:
    """Return a content-hashed verifier image tag when the Harbor task uses a
    separate verifier container (`tests/Dockerfile`), else None."""
    info = parse_tb_task(task_dir)
    vdf = info["verifier_dockerfile"]
    if not info["verifier_separate"] or vdf is None:
        return None
    tests_dir = task_dir / "tests"
    h = hashlib.sha256()
    h.update(vdf.read_bytes())
    for f in sorted(tests_dir.rglob("*")):
        if f.is_file() and not f.is_symlink():
            h.update(f.relative_to(tests_dir).as_posix().encode())
    slug = re.sub(r"[^a-z0-9]+", "-", task_dir.name.lower()).strip("-") or "task"
    return f"benchlab-tb-{slug}-v-{h.hexdigest()[:12]}"


def build_tb_image(task_dir: Path, tag: str) -> str:
    """Ensure the task's base image exists locally: returns 'cached',
    'built' (from environment/Dockerfile), or 'pulled' (docker_image)."""
    rc, _ = _podman("image", "exists", tag)
    if rc == 0:
        return "cached"
    info = parse_tb_task(task_dir)
    if info["dockerfile"] is not None:
        rc, out = _build_qualified_dockerfile(
            info["env_dir"], info["dockerfile"], tag)
        if rc != 0:
            tail = out.decode("utf-8", "replace")[-400:].strip()
            raise SkipTask(f"image build failed: {tail or 'podman build error'}")
        return "built"
    rc, out = _podman("pull", tag, timeout=_PODMAN_PULL_TIMEOUT_S)
    if rc != 0:
        tail = out.decode("utf-8", "replace")[-400:].strip()
        raise SkipTask(f"image pull failed ({tag}): {tail or 'podman pull error'}")
    return "pulled"


def build_tb_verifier_image(task_dir: Path, tag: str) -> str:
    """Build or reuse a Harbor separate-mode verifier image (`tests/Dockerfile`)."""
    rc, _ = _podman("image", "exists", tag)
    if rc == 0:
        return "cached"
    info = parse_tb_task(task_dir)
    vdf = info["verifier_dockerfile"]
    if vdf is None:
        raise SkipTask("separate verifier mode requested without tests/Dockerfile")
    rc, out = _build_qualified_dockerfile(task_dir / "tests", vdf, tag)
    if rc != 0:
        tail = out.decode("utf-8", "replace")[-400:].strip()
        raise SkipTask(f"verifier image build failed: {tail or 'podman build error'}")
    return "built"


LAYER_VERSION = "3"
_PIP_MAP = {
    "cv2": "opencv-python-headless",
    "PIL": "pillow",
    "sklearn": "scikit-learn",
    "yaml": "pyyaml",
    "bs4": "beautifulsoup4",
    "imagehash": "ImageHash",
    "dateutil": "python-dateutil",
    "Crypto": "pycryptodome",
    "jwt": "pyjwt",
}
_IMPORT_RE = re.compile(r"^\s*(?:from|import)\s+([A-Za-z0-9_]+)", re.M)
_DEP_SKIP = {"pytest", "unittest", "tests", "test", "conftest",
             "utils", "util", "common", "helpers", "helper", "run_tests"}


def test_deps(test_files: dict[str, str]) -> list[str]:
    """Sorted third-party pip packages imported by fallback pytest files."""
    local: set[str] = set()
    for rel in test_files:
        p = PurePosixPath(rel)
        if p.suffix == ".py":
            local.add(p.stem)
        if len(p.parts) > 1:
            local.add(p.parts[0])
    deps: set[str] = set()
    for rel, src in test_files.items():
        if not rel.endswith(".py"):
            continue
        for mod in _IMPORT_RE.findall(src):
            if mod in _DEP_SKIP or mod in local or mod in sys.stdlib_module_names:
                continue
            deps.add(_PIP_MAP.get(mod, mod.lower()))
    return sorted(deps)


def test_layer_tag(base_tag: str, deps: list[str]) -> str:
    h = hashlib.sha256()
    h.update(LAYER_VERSION.encode())
    h.update(base_tag.encode())
    for d in deps:
        h.update(d.encode())
    return f"{base_tag}-t{h.hexdigest()[:12]}"


def build_test_layer(base_tag: str, deps: list[str]) -> str:
    """Thin pytest + test-deps layer used only for tasks lacking tests/test.sh."""
    tag = test_layer_tag(base_tag, deps)
    rc, _ = _podman("image", "exists", tag)
    if rc == 0:
        return tag
    ctx = tempfile.mkdtemp(prefix="benchlab-test-layer-")
    try:
        lines = [f"FROM {base_tag}",
                 "RUN python3 -m pip install --quiet pytest 2>/dev/null "
                 "|| pip3 install --quiet pytest 2>/dev/null "
                 "|| python3 -m pip install --quiet --break-system-packages "
                 "pytest"]
        for dep in deps:
            lines.append(
                f"RUN python3 -m pip install --quiet {dep} 2>/dev/null "
                f"|| pip3 install --quiet {dep} 2>/dev/null "
                f"|| python3 -m pip install --quiet --break-system-packages {dep} "
                f"|| echo 'benchlab: optional test dep {dep} did not install'")
        (Path(ctx) / "Containerfile").write_text("\n".join(lines) + "\n",
                                                 encoding="utf-8")
        rc, out = _podman("build", "-t", tag, "-f",
                          str(Path(ctx) / "Containerfile"), ctx,
                          timeout=_PODMAN_BUILD_TIMEOUT_S)
    finally:
        shutil.rmtree(ctx, ignore_errors=True)
    if rc != 0:
        tail = out.decode("utf-8", "replace")[-400:].strip()
        raise SkipTask(f"test layer build failed (deps: "
                       f"{', '.join(deps) or 'none'}): {tail or 'error'}")
    return tag


# ---- compose staging (multi-service Harbor tasks) -----------------------------

def _pick_client_service(services: dict) -> str:
    for preferred in ("main", "client"):
        if preferred in services:
            return preferred
    return str(next(iter(services)))


def tb_compose_dir(task_dir: Path) -> tuple[Path, str] | None:
    """Return `(compose_dir, client_service)` when the task ships a
    multi-service compose stack under `environment/` (or the task root)."""
    task_dir = Path(task_dir)
    for base in (task_dir / "environment", task_dir):
        if not base.is_dir():
            continue
        for name in _TB_COMPOSE_NAMES:
            f = base / name
            if not f.is_file():
                continue
            try:
                doc = yaml.safe_load(
                    f.read_text(encoding="utf-8", errors="replace")) or {}
            except yaml.YAMLError:
                return None
            services = doc.get("services") if isinstance(doc, dict) else None
            if isinstance(services, dict) and len(services) > 1:
                return base, _pick_client_service(services)
            return None
    return None


def _stage_compose_service(svc_name: str, svc: dict, client_service: str,
                           dest: Path, pulls: set[str]) -> bool:
    changed = False
    if svc_name != client_service:
        img = svc.get("image")
        if isinstance(img, str) and "$" not in img:
            qualified = _qualify_image_name(img)
            pulls.add(qualified)
            if qualified != img:
                svc["image"] = qualified
                changed = True
    build = svc.get("build")
    if build is None:
        return changed
    ctx_dir, dockerfile = dest, "Dockerfile"
    if isinstance(build, str):
        ctx_dir = dest / build
    elif isinstance(build, dict):
        ctx_dir = dest / str(build.get("context") or ".")
        dockerfile = str(build.get("dockerfile") or "Dockerfile")
    df = ctx_dir / dockerfile
    if not all(p.resolve().is_relative_to(dest.resolve()) for p in (ctx_dir, df)):
        raise ValueError("compose build path escapes the staged task")
    if df.is_file():
        pulls.update(_qualify_dockerfile(df))
    return changed


def _ignore_symlinks(directory: str, names: list[str]) -> set[str]:
    base = Path(directory)
    return {n for n in names if (base / n).is_symlink()}


def stage_tb_compose(task_dir: Path, stage_root: Path) -> tuple[Path, str]:
    """Copy a multi-service task's compose directory to
    `<stage_root>/<task-name>/`, qualify short image names and Dockerfile
    FROMs in the copy, and pre-pull missing images."""
    task_dir = Path(task_dir)
    found = tb_compose_dir(task_dir)
    if found is None:
        raise SkipTask(f"no multi-service compose file in {task_dir.name}")
    src_dir, client_service = found
    dest = Path(stage_root) / task_dir.name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src_dir, dest, ignore=_ignore_symlinks)
    compose_file = next(dest / n for n in _TB_COMPOSE_NAMES
                        if (dest / n).is_file())
    doc = yaml.safe_load(
        compose_file.read_text(encoding="utf-8", errors="replace"))
    services = doc.get("services") or {}
    pulls: set[str] = set()
    changed = False
    for svc_name, svc in services.items():
        if isinstance(svc, dict):
            if _stage_compose_service(svc_name, svc, client_service, dest, pulls):
                changed = True
    if changed:
        compose_file.write_text(yaml.safe_dump(doc, sort_keys=False),
                                encoding="utf-8")
    for img in sorted(pulls):
        rc, _ = _podman("image", "exists", img)
        if rc == 0:
            continue
        rc, out = _podman("pull", img, timeout=_PODMAN_PULL_TIMEOUT_S)
        if rc != 0:
            tail = out.decode("utf-8", "replace")[-300:].strip()
            raise SkipTask(f"sibling image pull failed ({img}): "
                           f"{tail or 'podman pull error'}")
    return dest, client_service


# ---- Harbor test staging & verifier checker -----------------------------------

def stage_tb_tests(task_dir: Path, stage_root: Path) -> Path:
    """Copy the task's `tests/` directory verbatim host-side (outside the
    agent's reach); the container checker copies it into `/tests` at grade
    time and runs Harbor's `tests/test.sh` (or pytest fallback)."""
    task_dir = Path(task_dir)
    tests = task_dir / "tests"
    if not _has_harbor_tests(tests):
        raise SkipTask("no tests/test.sh or pytest tests to grade with")
    dest = Path(stage_root) / task_dir.name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(tests, dest, ignore=_ignore_symlinks)
    return dest


_HARBOR_CHECKER_TEMPLATE = '''\
import json, os, subprocess, sys

CID = os.environ["EVAL_CONTAINER_ID"]
WORKDIR = os.environ.get("EVAL_CONTAINER_WORKDIR") or "/app"
TESTS = @TESTS_DIR@
TIMEOUT_S = @TIMEOUT_S@

def _run(*argv, timeout):
    return subprocess.run(list(argv), stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=timeout)

_run("podman", "exec", CID, "rm", "-rf", "/tests", "/logs/verifier", timeout=20)
_run("podman", "exec", CID, "mkdir", "-p", "/logs/verifier", timeout=20)
proc = _run("podman", "cp", TESTS, CID + ":/tests", timeout=20)
if proc.returncode != 0:
    print("podman cp failed:", proc.stdout.decode("utf-8", "replace")[-500:])
    sys.exit(1)

has_script = _run("podman", "exec", CID, "test", "-f",
                  "/tests/test.sh", timeout=10).returncode == 0
if has_script:
    proc = _run("podman", "exec", "-e", "TEST_DIR=/tests",
                "--workdir", WORKDIR, CID,
                "bash", "/tests/test.sh", timeout=TIMEOUT_S)
else:
    proc = _run("podman", "exec", "-e", "TEST_DIR=/tests",
                "--workdir", WORKDIR, CID,
                "python3", "-m", "pytest", "/tests", "-q", timeout=TIMEOUT_S)

# Harbor verifiers write reward to /logs/verifier/reward.txt (or reward.json)
# and may exit 0 even on reward 0 — always honor the reward file when present.
passed = None
r_txt = _run("podman", "exec", CID, "cat", "/logs/verifier/reward.txt", timeout=10)
if r_txt.returncode == 0 and r_txt.stdout.strip():
    try:
        passed = float(r_txt.stdout.decode("utf-8", "replace").strip().splitlines()[0]) >= 1.0
    except ValueError:
        passed = False
if passed is None:
    r_json = _run("podman", "exec", CID, "cat", "/logs/verifier/reward.json", timeout=10)
    if r_json.returncode == 0 and r_json.stdout.strip():
        try:
            payload = json.loads(r_json.stdout.decode("utf-8", "replace"))
            passed = isinstance(payload, dict) and float(payload.get("reward", 0)) >= 1.0
        except (ValueError, TypeError):
            passed = False
if passed is None:
    passed = proc.returncode == 0

if not passed:
    print(proc.stdout.decode("utf-8", "replace")[-3000:])
sys.exit(0 if passed else 1)
'''


_HARBOR_SEPARATE_CHECKER_TEMPLATE = '''\
import json, os, posixpath, shutil, subprocess, sys, tempfile

CID = os.environ["EVAL_CONTAINER_ID"]
WORKDIR = os.environ.get("EVAL_CONTAINER_WORKDIR") or "/app"
VERIFIER_IMAGE = @VERIFIER_IMAGE@
ARTIFACTS = @ARTIFACTS@
TIMEOUT_S = @TIMEOUT_S@

def _run(*argv, timeout):
    return subprocess.run(list(argv), stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=timeout)

def _clean_path(raw):
    p = posixpath.normpath(str(raw or "").strip())
    if not p.startswith("/") or p == "/" or ".." in p.split("/"):
        return None
    return p

start = _run("podman", "run", "-d", "--entrypoint", "", VERIFIER_IMAGE,
             "sleep", "infinity", timeout=60)
if start.returncode != 0:
    print("verifier start failed:", start.stdout.decode("utf-8", "replace")[-500:])
    sys.exit(1)
vcid = start.stdout.decode("utf-8", "replace").strip().splitlines()[-1]
stage = tempfile.mkdtemp(prefix="benchlab-artifacts-")
try:
    paths = ARTIFACTS or [WORKDIR]
    for idx, raw in enumerate(paths):
        norm = _clean_path(raw)
        if not norm:
            continue
        dst = os.path.join(stage, f"art-{idx}")
        cp_out = _run("podman", "cp", f"{CID}:{norm}", dst, timeout=60)
        if cp_out.returncode != 0 or not os.path.exists(dst):
            continue
        if os.path.isdir(dst):
            _run("podman", "exec", vcid, "rm", "-rf", norm, timeout=20)
            _run("podman", "exec", vcid, "mkdir", "-p", norm, timeout=20)
            _run("podman", "cp", os.path.join(dst, "."), f"{vcid}:{norm}", timeout=60)
        else:
            parent = posixpath.dirname(norm) or "/"
            _run("podman", "exec", vcid, "mkdir", "-p", parent, timeout=20)
            _run("podman", "cp", dst, f"{vcid}:{norm}", timeout=60)

    _run("podman", "exec", vcid, "mkdir", "-p", "/logs/verifier", timeout=20)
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
    if passed is None:
        passed = proc.returncode == 0

    if not passed:
        print(proc.stdout.decode("utf-8", "replace")[-3000:])
    sys.exit(0 if passed else 1)
finally:
    _run("podman", "rm", "-f", vcid, timeout=30)
    shutil.rmtree(stage, ignore_errors=True)
'''


def build_container_checker(tests_dir=None, *,
                            timeout_s: int = TB_DEFAULT_VERIFIER_TIMEOUT_S,
                            verifier_image: str | None = None,
                            artifacts: list[str] | None = None) -> str:
    """Harbor container checker: either runs a separate verifier container
    image (copying declared artifacts from the agent container first) or
    stages host-side `/tests` into the agent container, runs `tests/test.sh`
    (or pytest fallback), and grades from `/logs/verifier/reward.txt`
    (or `reward.json`, falling back to exit code)."""
    timeout_s = max(60, min(int(timeout_s or TB_DEFAULT_VERIFIER_TIMEOUT_S), 1200))
    if verifier_image:
        return (_HARBOR_SEPARATE_CHECKER_TEMPLATE
                .replace("@VERIFIER_IMAGE@", repr(str(verifier_image)))
                .replace("@ARTIFACTS@", repr(list(artifacts or [])))
                .replace("@TIMEOUT_S@", str(timeout_s)))
    return (_HARBOR_CHECKER_TEMPLATE
            .replace("@TESTS_DIR@", repr(str(tests_dir)))
            .replace("@TIMEOUT_S@", str(timeout_s)))


def _rewrite_instruction_full(instruction: str) -> str:
    return (instruction.strip()
            + "\n\nWork in /app — your current working directory. Host file "
              "tools (fs.*) see /app as the project root: use RELATIVE paths "
              "with them; absolute /app/... paths are for the terminal "
              "(code.run/code.execute) only.")


def tb_task_to_case(task_dir: Path, image: str,
                    tests_stage: Path | None = None, *,
                    compose_stage: Path | None = None,
                    client_service: str = "main",
                    verifier_image: str | None = None) -> dict:
    """Convert one Harbor-format Terminal-Bench 4.1 task into a container
    eval case (deterministic Harbor verifier, judge: off)."""
    info = parse_tb_task(task_dir)
    if info["gpus"] > 0:
        raise SkipTask(f"task requires {info['gpus']} container GPU(s)")
    if not verifier_image and tests_stage is None:
        raise SkipTask("either verifier_image or tests_stage is required")
    container: dict = {
        "image": str(image),
        "workdir": "/app",
        "network": info["allow_internet"],
    }
    compose_found = tb_compose_dir(task_dir)
    if compose_found is not None:
        if compose_stage is None:
            raise SkipTask("multi-service task — stage_tb_compose must stage "
                           "+ qualify + pre-pull the stack first")
        container["compose"] = str(Path(compose_stage).resolve())
        container["client_service"] = client_service or compose_found[1]
    agent_timeout = _int_opt(info["agent"], "timeout_sec", TB_FULL_TURN_WALL_CLOCK_S)
    turn_cap = min(max(agent_timeout, 120), TB_FULL_TURN_WALL_CLOCK_S)
    verifier_timeout = _int_opt(
        info["verifier"], "timeout_sec", TB_DEFAULT_VERIFIER_TIMEOUT_S)
    return {
        "id": sanitize_task_id("tb", info["name"]),
        "name": f"Terminal-Bench 4.1: {info['name']}",
        "tags": ["bench", "tb", TB_VERSION_TAG],
        "driver": "scripted",
        "turns": [{"user": _rewrite_instruction_full(info["instruction"])}],
        "judge": False,
        "container": container,
        "budget": {"turn_wall_clock_s": turn_cap},
        "expect": {"checker": build_container_checker(
            tests_stage, timeout_s=verifier_timeout,
            verifier_image=verifier_image, artifacts=info["artifacts"])},
    }


# ---- BrowseComp (OpenAI public CSV, canary XOR decryption, no token) ----------

BROWSECOMP_CSV_URL = os.environ.get(
    "BENCHLAB_BROWSECOMP_URL",
    "https://openaipublic.blob.core.windows.net/simple-evals/browse_comp_test_set.csv",
)
BROWSECOMP_DEFAULT_LIMIT = 25
BROWSECOMP_JUDGE_RUBRIC = "Exact-match case: pass iff deterministic checks passed."
BROWSECOMP_SUFFIX = (
    "Research carefully using primary sources. Finish your reply with a single "
    "line in the exact format:\n"
    "FINAL ANSWER: [your concise exact answer]"
)


def _bc_derive_key(password: str, length: int) -> bytes:
    digest = hashlib.sha256(password.encode("utf-8")).digest()
    return digest * (length // len(digest)) + digest[:length % len(digest)]


def decrypt_browsecomp(ciphertext_b64: str, canary: str) -> str:
    """OpenAI simple-evals BrowseComp SHA-256 XOR decryption."""
    raw = base64.b64decode(ciphertext_b64)
    key = _bc_derive_key(canary, len(raw))
    return bytes(a ^ b for a, b in zip(raw, key, strict=True)).decode("utf-8")


def fetch_browsecomp_rows(limit: int | None = BROWSECOMP_DEFAULT_LIMIT) -> list[dict]:
    """Download OpenAI's BrowseComp CSV and return the first `limit` rows."""
    raw = _http_get(BROWSECOMP_CSV_URL, None, timeout=90).decode("utf-8", "replace")
    reader = csv.DictReader(io.StringIO(raw))
    rows: list[dict] = []
    cap = None if limit is None else max(1, int(limit))
    for row in reader:
        rows.append(dict(row))
        if cap is not None and len(rows) >= cap:
            break
    return rows


def browsecomp_row_to_case(row: dict, index: int) -> dict:
    """Convert one BrowseComp CSV row (encrypted with canary or plaintext)
    into an answer_exact_any research eval case."""
    raw_problem = str(row.get("problem") or "").strip()
    raw_answer = str(row.get("answer") or "").strip()
    canary = str(row.get("canary") or "").strip()
    if not raw_problem or not raw_answer:
        raise SkipTask(f"row {index} missing problem or answer")
    if canary:
        try:
            problem = decrypt_browsecomp(raw_problem, canary).strip()
            answer = decrypt_browsecomp(raw_answer, canary).strip()
        except Exception as e:
            raise SkipTask(f"row {index} decrypt failed: {e}") from e
    else:
        problem, answer = raw_problem, raw_answer
    if not problem or not answer:
        raise SkipTask(f"row {index} empty after decryption")
    short = problem if len(problem) <= 68 else problem[:65].rstrip() + "..."
    return {
        "id": f"bc-{int(index):04d}",
        "name": f"BrowseComp #{int(index):04d}: {short}",
        "tags": ["bench", "browsecomp"],
        "driver": "scripted",
        "turns": [{"user": problem + "\n\n" + BROWSECOMP_SUFFIX}],
        "expect": {"answer_exact_any": [answer]},
        "judge_rubric": BROWSECOMP_JUDGE_RUBRIC,
    }


def browsecomp_cases(limit: int | None = BROWSECOMP_DEFAULT_LIMIT
                     ) -> tuple[list[dict], list[dict]]:
    """Fetch + convert the first `limit` BrowseComp rows."""
    rows = fetch_browsecomp_rows(limit)
    cases: list[dict] = []
    skipped: list[dict] = []
    for idx, row in enumerate(rows, start=1):
        try:
            cases.append(browsecomp_row_to_case(row, idx))
        except SkipTask as e:
            skipped.append({"row": idx, "reason": str(e)})
    return cases, skipped


# ---- BFCL v4 (gorilla repo over HTTP, no token) -------------------------------

BFCL_BASE_URL = (
    "https://raw.githubusercontent.com/ShishirPatil/gorilla/main/"
    "berkeley-function-call-leaderboard/bfcl_eval/data")
BFCL_CATEGORIES = {
    "simple_python": True, "multiple": True, "parallel": True,
    "parallel_multiple": True, "irrelevance": False,
    "live_simple": True, "live_multiple": True, "live_irrelevance": False,
}
BFCL_DEFAULT_LIMIT = 15

_BFCL_TYPE_MAP = {"string": "string", "integer": "integer", "float": "number",
                  "boolean": "boolean", "array": "array", "tuple": "array",
                  "dict": "object", "any": "string"}


def _bfcl_parameter_schema(spec: dict) -> dict:
    """Convert one BFCL parameter, retaining its nested JSON-Schema shape."""
    spec = dict(spec or {})
    t = _BFCL_TYPE_MAP.get(str(spec.get("type") or "any"), "string")
    out: dict = {"type": t}
    if spec.get("description"):
        out["description"] = str(spec["description"])
    if spec.get("enum"):
        out["enum"] = list(spec["enum"])
    if t == "object":
        nested = spec.get("properties")
        if isinstance(nested, dict):
            out["properties"] = {
                str(name): _bfcl_parameter_schema(child)
                for name, child in nested.items()
            }
        if "required" in spec:
            out["required"] = [str(r) for r in (spec.get("required") or [])]
    if t == "array" and isinstance(spec.get("items"), dict):
        out["items"] = _bfcl_parameter_schema(spec["items"])
    return out


def _bfcl_schema(fn: dict) -> dict:
    params = fn.get("parameters") or {}
    props = {
        str(pname): _bfcl_parameter_schema(spec)
        for pname, spec in (params.get("properties") or {}).items()
    }
    return {"type": "object", "properties": props,
            "required": [str(r) for r in (params.get("required") or [])]}


def _bfcl_tool_name(fn_name: str) -> str:
    return "bfcl." + sanitize_name(fn_name).replace(".", "_")


def fetch_bfcl_category(category: str) -> dict:
    if category not in BFCL_CATEGORIES:
        raise RuntimeError(f"unknown BFCL category '{category}' "
                           f"(one of {', '.join(BFCL_CATEGORIES)})")
    try:
        raw = _http_get(f"{BFCL_BASE_URL}/BFCL_v4_{category}.json", None)
        rows = [json.loads(line) for line in
                raw.decode("utf-8", "replace").splitlines() if line.strip()]
        answers: dict = {}
        if BFCL_CATEGORIES[category]:
            gt_raw = _http_get(f"{BFCL_BASE_URL}/possible_answer/"
                               f"BFCL_v4_{category}.json", None)
            for line in gt_raw.decode("utf-8", "replace").splitlines():
                if line.strip():
                    d = json.loads(line)
                    answers[str(d.get("id"))] = d.get("ground_truth") or []
    except RuntimeError as e:
        raise RuntimeError(f"cannot fetch BFCL {category}: {e}") from e
    return {"rows": rows, "answers": answers}


def bfcl_row_to_case(category: str, row: dict,
                     ground_truth: list | None) -> dict:
    rid = str(row.get("id") or "")
    question = row.get("question") or []
    if not rid or len(question) != 1 or not question[0]:
        raise SkipTask(f"{rid or '?'}: not a single-turn row")
    system_text = ""
    content = ""
    for msg in question[0]:
        if not isinstance(msg, dict):
            raise SkipTask(f"{rid}: malformed message in turn")
        role = str(msg.get("role") or "")
        text = str(msg.get("content") or "").strip()
        if role == "system" and text:
            system_text = text
        elif role == "user" and text:
            content = text
    if not content:
        raise SkipTask(f"{rid}: no user message in turn")
    name = f"BFCL {category}: {content[:60]}"
    if system_text:
        content = f"[system: {system_text}]\n\n{content}"
    stubs: list[dict] = []
    for fn in row.get("function") or []:
        fname = str(fn.get("name") or "")
        if not fname:
            raise SkipTask(f"{rid}: function without a name")
        stubs.append({"name": _bfcl_tool_name(fname),
                      "description": str(fn.get("description") or ""),
                      "parameters": _bfcl_schema(fn)})
    expect_calls: list[dict] = []
    for call in ground_truth or []:
        if not isinstance(call, dict) or len(call) != 1:
            raise SkipTask(f"{rid}: malformed ground truth call {call!r}")
        fname, params = next(iter(call.items()))
        expect_calls.append({_bfcl_tool_name(fname): params})
    return {
        "id": sanitize_task_id("bfcl", rid.replace("_", "-")),
        "name": name,
        "tags": ["bench", "bfcl", "bfcl-" + category.replace("_", "-")],
        "driver": "scripted",
        "turns": [{"user": content}],
        "judge": False,
        "stub_tools": stubs,
        "expect": {"tool_calls": expect_calls},
    }


def bfcl_cases(categories: list[str] | None = None,
               limit: int | None = BFCL_DEFAULT_LIMIT
               ) -> tuple[list[dict], list[dict]]:
    cases: list[dict] = []
    skipped: list[dict] = []
    for cat in (categories or list(BFCL_CATEGORIES)):
        try:
            data = fetch_bfcl_category(cat)
        except RuntimeError as e:
            skipped.append({"category": cat, "reason": str(e)})
            continue
        cap = None if limit is None else max(1, int(limit))
        for row in data["rows"][:cap]:
            try:
                gt = None
                if BFCL_CATEGORIES[cat]:
                    gt = data["answers"].get(str(row.get("id")))
                    if gt is None:
                        raise SkipTask(f"{row.get('id')}: no ground truth")
                cases.append(bfcl_row_to_case(cat, row, gt))
            except SkipTask as e:
                skipped.append({"id": str(row.get("id") or "?"),
                                "reason": str(e)})
    return cases, skipped


# BrowseComp has no official topic labels. Score distinct clues in the
# question only. Keep group membership out of the signed eval case itself.
_TOPIC_WORDS = {
    "Sports": "cricket match tournament athlete football league stadium championship coach olympic soccer wicket rugby medal team",
    "Games": "videogame gameplay console developer playstation nintendo xbox steam rpg",
    "Music": "music musician singer song album composer band concert track orchestra soundtrack lyrics",
    "Film and TV": "film movie actor actress episode television tv director cinema screenplay cast documentary",
    "Books and media": "book author novel publisher journalist newspaper magazine writer poet poem memoir publication",
    "Science and research": "research journal study dissertation thesis university professor scientific scholar species researcher academic paper phd",
    "Places and travel": "city town village river park mountain airport distance kilometer mile island map street road monument location museum",
    "History and politics": "history war battle king queen government military president election minister army empire historical political governor",
    "Business and technology": "company business founder technology software product corporate ceo startup founded industry corporation brand acquisition",
}
_TOPIC_PATTERNS = {name: re.compile(r"\b(?:" + words.replace(" ", "|") + r")s?\b")
                   for name, words in _TOPIC_WORDS.items()}


def browsecomp_topic(question: str) -> str:
    text = question.lower()
    scores = {name: len(set(pattern.findall(text))) for name, pattern in _TOPIC_PATTERNS.items()}
    if re.search(r"\bvideo[- ]games?\b", text):
        scores["Games"] += 4
    best = max(scores, key=scores.__getitem__)
    return best if scores[best] else "Other"


def validate_limits(args: dict) -> None:
    overrides = args.get("category_limits", {})
    if not isinstance(overrides, dict):
        raise ValueError("category_limits must be an object")
    if any(type(args[k]) is not int or args[k] < 1 for k in ("limit", "per_category") if k in args):
        raise ValueError("Limits must be positive integers")
    if overrides and "per_category" not in args:
        raise ValueError("Set per_category before overriding category limits")
    if any(type(v) is not int or v < 0 for v in overrides.values()):
        raise ValueError("Category limits must be non-negative integers")


def select_cases(rows: list, args: dict, out_dir: Path) -> tuple[list, dict]:
    """Apply caps in source order. Preview and import use the same selection."""
    validate_limits(args)
    per = args.get("per_category")
    total = args.get("limit")
    overrides = args.get("category_limits", {})
    installed = {f.stem for f in out_dir.glob("*.yaml")}
    selected: list = []
    groups: dict[str, dict] = {}
    for category, cid, item in rows:
        cap = overrides.get(category, per)
        group = groups.setdefault(category, {"name": category, "available": 0,
                                             "selected": 0, "existing": 0})
        group["available"] += 1
        if ((cap is not None and group["selected"] >= cap)
                or (total is not None and len(selected) >= total)):
            continue
        group["selected"] += 1
        group["existing"] += int(cid in installed)
        selected.append(item)
    if overrides.keys() - groups.keys():
        raise ValueError("Unknown category. Refresh the preview.")
    existing = sum(g["existing"] for g in groups.values())
    return selected, {"available": len(rows), "selected": len(selected),
                      "new": len(selected) - existing, "existing": existing,
                      "categories": [groups[k] for k in sorted(groups)]}


# ---- writing & legacy cleanup -------------------------------------------------

def write_cases(cases: list[dict], out_dir: Path) -> dict:
    """Validate, dump and write each case as <id>.yaml into out_dir."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    imported: list[str] = []
    failed: list[dict] = []
    for case in cases:
        cid = str(case.get("id") or "?")
        try:
            errors = validate_case_dict(cid, case)
            if errors:
                raise ValueError("; ".join(errors))
            text = yaml.safe_dump(case, sort_keys=False, allow_unicode=True,
                                  width=100)
            parse_case(cid, text, "custom")
            (out_dir / f"{cid}.yaml").write_text(text, encoding="utf-8")
            imported.append(cid)
        except (ValueError, OSError, yaml.YAMLError) as e:
            log.warning("benchlab: case %s failed to write: %s", cid, e)
            failed.append({"id": cid, "error": str(e)})
    return {"imported": imported, "failed": failed, "dir": str(out_dir)}


def is_legacy_case(path: Path) -> bool:
    """True for retired benchlab imports: gaia-* and pre-4.1 tb-* cases."""
    stem = path.stem
    if stem.startswith("gaia-"):
        return True
    if not stem.startswith("tb-"):
        return False
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, yaml.YAMLError):
        return False
    if not isinstance(raw, dict):
        return False
    tags = raw.get("tags") or []
    return TB_VERSION_TAG not in tags


def prune_legacy_cases(out_dir: Path) -> dict:
    """Remove retired gaia-* and pre-4.1 tb-* YAMLs from the custom evals dir.
    Never touches tb-4.1, bc-*, bfcl-*, or user-authored custom cases."""
    out_dir = Path(out_dir)
    removed: list[str] = []
    if out_dir.is_dir():
        for f in sorted(out_dir.glob("*.yaml")):
            if is_legacy_case(f):
                f.unlink(missing_ok=True)
                removed.append(f.stem)
    return {"removed": removed, "count": len(removed), "dir": str(out_dir)}
