"""Reversible, source-scoped cleanup of unmodified Benchlab imports."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from datetime import UTC, datetime

import yaml

from runtime import paths

_PREFIX = {"browsecomp": "bc-", "terminal-bench": "tb-", "bfcl": "bfcl-"}
_BATCH = re.compile(r"(\d{8}T\d{6}Z)-(browsecomp|terminal-bench|bfcl)-[a-f0-9]{12}")
_ID = re.compile(r"(?:bc|tb|bfcl)-[a-zA-Z0-9_-]+")


def _expected_tb(bench, name):
    """Reconstruct the generated YAML without staging files or calling Podman."""
    imp = bench.importer
    root = bench._tb_tasks_root()
    if not root:
        raise imp.SkipTask("Missing Terminal-Bench catalog")
    task = bench._task_dir(root, name)
    base = imp.tb_image_tag(task)
    verifier = imp.tb_verifier_image_tag(task)
    tests = task / "tests"
    if not verifier and not (tests / "test.sh").is_file():
        deps = imp.test_deps({p.relative_to(tests).as_posix(): p.read_text(
            encoding="utf-8", errors="replace") for p in tests.rglob("*.py")
            if p.is_file() and not p.is_symlink()})
        base = imp.test_layer_tag(base, deps)
    data = paths.DATA / "benchlab"
    compose = imp.tb_compose_dir(task)
    return imp.tb_task_to_case(
        task, base, None if verifier else data / "tests" / name,
        compose_stage=data / "compose" / name if compose else None,
        client_service=compose[1] if compose else "main", verifier_image=verifier)


def _digest(path):
    if path.is_symlink() or not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _legacy_import(path, case, digest):
    """Require a byte-exact canonical import even for the previous checker."""
    from runtime.harbor_checker import upgrade
    if not digest or path.is_symlink() or path.stat().st_size > 1_000_000:
        return False
    try:
        old = yaml.safe_load(path.read_bytes())["expect"]["checker"]
        if not isinstance(old, str) or upgrade(old) != case["expect"]["checker"]:
            return False
        previous = {**case, "expect": {**case["expect"], "checker": old}}
        text = yaml.safe_dump(previous, sort_keys=False, allow_unicode=True, width=100)
        return hashlib.sha256(text.encode()).hexdigest() == digest
    except (KeyError, TypeError, RecursionError):
        return False


def installed_catalog(bench, source, catalog):
    """Keep upstream order and only include byte-identical generated cases."""
    directory = paths.CUSTOM_EVALS_DIR
    candidates = {p.stem for p in directory.glob(_PREFIX[source] + "*.yaml")}
    rows, skipped = catalog
    eligible, hashes = [], {}
    for category, cid, item in rows:
        if cid not in candidates or not _ID.fullmatch(cid):
            continue
        try:
            case = _expected_tb(bench, item) if source == "terminal-bench" else item
            text = yaml.safe_dump(case, sort_keys=False, allow_unicode=True, width=100)
            digest = hashlib.sha256(text.encode()).hexdigest()
            path = directory / (cid + ".yaml")
            actual = _digest(path)
            if actual == digest or (source == "terminal-bench" and _legacy_import(path, case, actual)):
                eligible.append((category, cid, cid))
                hashes[cid] = actual
        except (OSError, ValueError, bench.importer.SkipTask, yaml.YAMLError):
            continue
    return (eligible, skipped), hashes, sorted(candidates - hashes.keys())


def _root():
    root = paths.CUSTOM_EVALS_DIR / ".benchlab-archive"
    if root.is_symlink():
        raise ValueError("Archive directory must not be a symlink")
    return root


def _manifest(batch):
    match = _BATCH.fullmatch(batch)
    if not match:
        raise ValueError("Invalid archive ID")
    folder = _root() / batch
    manifest = folder / "manifest.json"
    if folder.is_symlink() or manifest.is_symlink() or not manifest.is_file():
        raise ValueError("Archive unavailable")
    hashes = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(hashes, dict) or not hashes:
        raise ValueError("Invalid archive manifest")
    for cid, digest in hashes.items():
        if (not _ID.fullmatch(cid) or not cid.startswith(_PREFIX[match[2]])
                or not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)):
            raise ValueError("Invalid archived case")
    return folder, hashes


def list_batches():
    batches = []
    for folder in sorted(_root().glob("*"), reverse=True):
        try:
            _, hashes = _manifest(folder.name)
        except (OSError, ValueError):
            continue
        if any((folder / (cid + ".yaml")).exists() for cid in hashes):
            batches.append({"id": folder.name, "count": len(hashes)})
    return batches


def _transfer(src, dst, hashes):
    """Preflight the whole batch, then link without overwriting existing IDs."""
    for cid, digest in hashes.items():
        name = cid + ".yaml"
        if _digest(src / name) != digest or os.path.lexists(dst / name):
            raise ValueError(f"{cid} changed, is missing or conflicts. No cases moved.")
    linked, removed = [], []
    try:
        for cid in hashes:
            name = cid + ".yaml"
            os.link(src / name, dst / name, follow_symlinks=False)
            linked.append(name)
        for name in linked:
            if not (src / name).samefile(dst / name):
                raise ValueError("Case changed during cleanup")
            (src / name).unlink()
            removed.append(name)
    except (OSError, ValueError):
        for name in removed:
            os.link(dst / name, src / name, follow_symlinks=False)
        for name in linked:
            (dst / name).unlink()
        raise


def archive_cases(source, hashes, eligible=None):
    if not hashes or any(not _ID.fullmatch(cid) or not cid.startswith(_PREFIX[source])
                         for cid in hashes):
        raise ValueError("Invalid cleanup selection")
    for cid, digest in (eligible or {}).items():
        if cid not in hashes and _digest(paths.CUSTOM_EVALS_DIR / (cid + ".yaml")) != digest:
            raise ValueError(f"{cid} changed since preview. Refresh the selection.")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    batch = f"{stamp}-{source}-{secrets.token_hex(6)}"
    folder = _root() / batch
    folder.mkdir(parents=True, mode=0o700)
    manifest = folder / "manifest.json"
    manifest.write_text(json.dumps(hashes), encoding="utf-8")
    try:
        _transfer(paths.CUSTOM_EVALS_DIR, folder, hashes)
    except (OSError, ValueError):
        if not any(folder.glob("*.yaml")):
            manifest.unlink()
            folder.rmdir()
        raise
    return {"batch": batch, "archived": len(hashes)}


def restore(batch):
    folder, hashes = _manifest(batch)
    _transfer(folder, paths.CUSTOM_EVALS_DIR, hashes)
    (folder / "manifest.json").unlink()
    folder.rmdir()
    return {"batch": batch, "restored": len(hashes)}
