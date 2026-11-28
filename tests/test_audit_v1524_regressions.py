"""Direct regressions for the v1.52.4 full audit."""
import io
import json
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from conftest import run

from runtime.brain_overlays import config_with_overlay
from runtime.cloud_gate import is_local_alias
from runtime.eval_store import _transcript_blob
from runtime.jaypack import JaypackError, inspect_pack
from tools.git.status import GitStatus
from web.ctx import _client_ip
from web.projects import delete_path


def test_overlay_preserves_multiple_keys_in_one_section():
    cfg = {"budgets": {"existing": 1}}
    out = config_with_overlay(cfg, {"config": {
        "budgets.max_iterations": 4, "budgets.max_wall_clock_s": 30}})
    assert out["budgets"] == {"existing": 1, "max_iterations": 4,
                              "max_wall_clock_s": 30}
    assert cfg["budgets"] == {"existing": 1}


def test_delete_path_never_deletes_workspace_root(tmp_path):
    keep = tmp_path / "keep.txt"
    keep.write_text("x")
    for rel in ("", ".", "/"):
        assert delete_path(tmp_path, rel) is False
        assert keep.read_text() == "x"


def test_forwarded_for_uses_first_untrusted_hop_from_right():
    req = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"x-forwarded-for": "spoofed, 203.0.113.8, 127.0.0.1"})
    assert _client_ip(req) == "203.0.113.8"


def test_git_refuses_command_executing_repo_filter(git_repo, ctx, tmp_path):
    marker = tmp_path / "executed"
    subprocess.run(["git", "-C", str(git_repo), "config", "filter.evil.clean",
                    f"touch {marker}"], check=True)
    (git_repo / ".gitattributes").write_text("*.py filter=evil\n")
    cfg = {"tools": {"git": {"allowed_roots": [str(git_repo)],
                              "default_repo": str(git_repo)}}}
    result = run(GitStatus().execute({}, ctx(config=cfg)))
    assert result.status == "error"
    assert "execute a host command" in result.error
    assert not marker.exists()


def test_cloud_catalog_row_wins_over_local_prefix():
    cfg = {"models": {"cloud": [{"litellm_alias": "local-kimi"}]}}
    assert is_local_alias("local-kimi", cfg) is False
    assert is_local_alias("local-orchestrator", cfg) is True


def test_jaypack_rejects_sibling_payload():
    manifest = {"kind": "plugin", "name": "good", "version": "1"}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("jaypack.yaml", yaml.safe_dump(manifest))
        z.writestr("payload/good/plugin.yaml", "name: good\n")
        z.writestr("payload/other/plugin.yaml", "name: other\n")
    with pytest.raises(JaypackError, match="outside plugin 'good'"):
        inspect_pack(buf.getvalue())


def test_empty_transcript_stays_empty():
    assert _transcript_blob([]) == "[]"


def test_transcript_cap_stays_valid_json():
    blob = _transcript_blob([{"answer": "x" * 50000, "tools": [{"name": "fs.read"}]}])
    assert len(blob) <= 20000
    parsed = json.loads(blob)
    assert isinstance(parsed, list) and parsed


def test_systemd_env_file_overrides_default_home():
    for name in ("jaynet-web.service", "litellm-proxy.service",
                 "jaynet-backup.service", "clm-serve.service"):
        text = (Path(__file__).parent.parent / "systemd" / name).read_text()
        assert text.index("Environment=JAYNET_HOME=") < text.index("EnvironmentFile=")
    web = (Path(__file__).parent.parent / "systemd/jaynet-web.service").read_text()
    assert "NoNewPrivileges=true" not in web


def test_admin_static_binary_and_overlay_requests():
    js = (Path(__file__).parent.parent / "web/static/admin.js").read_text()
    assert 'querySelectorAll(".brow:not(.muted)")' in js
    assert 'body:JSON.stringify({version:Number(b.dataset.evoRollback)})' in js
    assert 'json:{version:Number(b.dataset.evoRollback)}' not in js
