"""Readiness audit QA-9: nothing tied the version string to the release
record — the tag convention already broke once (v1.7.0 tagged an ordinary
feature commit) and master sat 5 commits past the newest tag with the
version unchanged. The one number the operator is told to check after an
update must identify the code actually running."""
import re
from pathlib import Path

import runtime

ROOT = Path(__file__).resolve().parent.parent


def test_version_matches_changelog_head():
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    m = re.search(r"^## (\d+\.\d+\.\d+)", changelog, flags=re.M)
    assert m, "CHANGELOG.md has no '## X.Y.Z' entry"
    assert runtime.__version__ == m.group(1), (
        f"runtime.__version__ ({runtime.__version__}) != CHANGELOG top entry "
        f"({m.group(1)}) — bump both in the release commit, then tag "
        f"v{runtime.__version__}")


def test_version_has_matching_release_record():
    version = runtime.__version__
    path = ROOT / "docs" / "releases" / f"v{version}.md"
    assert path.is_file(), f"missing release record: {path}"
    heading = next((line for line in path.read_text(encoding="utf-8").splitlines()
                    if line.startswith("# ")), "")
    assert re.match(rf"^# (?:JayNet )?v{re.escape(version)}(?:\s|$)", heading), (
        f"release heading {heading!r} does not name v{version}")


def test_prose_version_markers_match():
    """Audit #30 D1: the README/guide/development prose markers drifted two
    releases behind twice — the tag gate (scripts/tag_release.py) reads them
    at HEAD, and this test fails CI the moment they drift again."""
    version = runtime.__version__
    series = version.rsplit(".", 1)[0]
    markers = ((ROOT / "README.md",
                rf"Status: \*\*v{re.escape(version)}\*\*"),
               (ROOT / "LEARNING_GUIDE.md",
                rf"JayNet v{re.escape(series)}\.x"),
               (ROOT / "docs" / "development.md",
                rf"Current: \*\*{re.escape(series)}\.x\*\*"))
    for path, pattern in markers:
        assert re.search(pattern, path.read_text(encoding="utf-8")), (
            f"{path.name} version marker is stale — bump it to {version} "
            "in the release commit (tag_release.py --check enforces this)")


def test_systemd_env_file_overrides_default_home():
    for name in ("jaynet-web.service", "litellm-proxy.service",
                 "jaynet-backup.service", "clm-serve.service"):
        text = (ROOT / "systemd" / name).read_text()
        assert text.index("Environment=JAYNET_HOME=") < text.index("EnvironmentFile=")
    web = (ROOT / "systemd" / "jaynet-web.service").read_text()
    assert "NoNewPrivileges=true" not in web


def test_build_tools_prune_respects_relative_symlink(tmp_path):
    import os
    import subprocess

    bin_dir = tmp_path / "bin"
    (bin_dir / "llama.cpp.rocm-b1000" / "bin").mkdir(parents=True)
    (bin_dir / "llama.cpp.rocm-b2000" / "bin").mkdir(parents=True)
    (bin_dir / "llama.cpp.rocm").symlink_to("llama.cpp.rocm-b2000")

    script = ROOT / "scripts" / "build_tools.sh"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = {**os.environ, "BIN_DIR": str(bin_dir), "HOME": str(fake_home)}
    res = subprocess.run(
        ["bash", str(script), "delete", "--stale", "--yes"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert not (bin_dir / "llama.cpp.rocm-b1000").exists()
    assert (bin_dir / "llama.cpp.rocm-b2000").exists()


def test_referenced_screenshots_exist():
    docs = list((ROOT / "docs").glob("*.md")) + [ROOT / "README.md"]
    refs = set()
    for d in docs:
        refs |= set(re.findall(r"screenshots/[\w.-]+\.png",
                               d.read_text(encoding="utf-8")))
    assert refs, "no screenshot references found — the pattern broke?"
    missing = sorted(r for r in refs if not (ROOT / r).exists())
    assert not missing, f"docs reference screenshots that don't exist: {missing}"


def test_conftest_default_root_mkdir_refused(tmp_path):
    import os

    import pytest

    with pytest.raises(RuntimeError, match="default root"):
        Path("/srv/orchestrator/data/guard-probe").mkdir(parents=True, exist_ok=True)
    with pytest.raises(RuntimeError, match="default root"):
        os.makedirs("/srv/orchestrator/data/guard-probe", exist_ok=True)
    (tmp_path / "ok").mkdir()
    assert (tmp_path / "ok").is_dir()
