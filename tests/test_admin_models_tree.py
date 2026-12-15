"""Admin models-dir tree + binary --help viewer.

models/tree: flat file listing of JAYNET_MODELS plus a map of which presets
reference which files ($ORCH_MODELS/absolute forms, remotes skipped).
binaries/{name}/help: runs the binary's --help with a per-path cache; the
subprocess seam is faked — no real llama-server ever runs.
"""
import stat
import subprocess

import pytest

import runtime.paths
import web.routes_admin as routes_admin


@pytest.fixture
def models_dir(tmp_path, monkeypatch):
    d = tmp_path / "models"
    (d / "Qwen").mkdir(parents=True)
    (d / "proj").mkdir()
    (d / "Qwen" / "a.gguf").write_bytes(b"gguf")
    (d / "proj" / "b.gguf").write_bytes(b"mmproj")
    (d / "chat.jinja").write_text("{{ template }}")
    monkeypatch.setattr(runtime.paths, "MODELS_DIR", d)
    return d


async def _mk_preset(c, name, conf, **fields):
    body = {"name": name, "conf": conf, **fields}
    r = await c.post("/api/admin/presets", json=body)
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_models_tree_lists_entries(web_app, web_client, models_dir):
    app = web_app()
    async with web_client(app) as c:
        r = await c.get("/api/admin/models/tree")
    assert r.status_code == 200
    j = r.json()
    assert j["models_dir"] == str(models_dir)
    paths = {e["path"]: e for e in j["entries"]}
    assert paths["Qwen"]["type"] == "dir"
    assert paths["Qwen/a.gguf"]["type"] == "file"
    assert paths["Qwen/a.gguf"]["size"] == 4
    assert "chat.jinja" in paths
    # none of OUR files are referenced (seed presets point at their own paths)
    assert "Qwen/a.gguf" not in j["assigned"]
    assert "proj/b.gguf" not in j["assigned"]


@pytest.mark.asyncio
async def test_models_tree_missing_dir_is_empty(web_app, web_client,
                                                tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.paths, "MODELS_DIR", tmp_path / "nope")
    app = web_app()
    async with web_client(app) as c:
        r = await c.get("/api/admin/models/tree")
    assert r.status_code == 200
    assert r.json()["entries"] == []


@pytest.mark.asyncio
async def test_models_tree_assigned(web_app, web_client, models_dir, tmp_path):
    app = web_app()
    outside = tmp_path / "elsewhere.gguf"
    outside.write_bytes(b"x")
    async with web_client(app) as c:
        # $ORCH_MODELS form + absolute MMPROJ
        await _mk_preset(c, "p1",
                         "MODEL_PATH=$ORCH_MODELS/Qwen/a.gguf\n"
                         f"MMPROJ={models_dir}/proj/b.gguf\n")
        # $JAYNET_MODELS form, same file as p1
        await _mk_preset(c, "p2",
                         "MODEL_PATH=${JAYNET_MODELS}/Qwen/a.gguf\n"
                         "TOOLS_TEMPLATE=$ORCH_MODELS/chat.jinja\n")
        # remote preset: never owns local weights — skipped
        await _mk_preset(c, "p3",
                         "MODEL_PATH=$ORCH_MODELS/Qwen/a.gguf\n",
                         remote_host="192.168.1.50", port=8080)
        # outside the models dir — ignored
        await _mk_preset(c, "p4", f"MODEL_PATH={outside}\n")
        r = await c.get("/api/admin/models/tree")
    assert r.status_code == 200
    assigned = r.json()["assigned"]
    assert assigned["Qwen/a.gguf"] == ["p1", "p2"]
    assert assigned["proj/b.gguf"] == ["p1"]
    assert assigned["chat.jinja"] == ["p2"]
    assert all("p3" not in v and "p4" not in v for v in assigned.values())
    assert str(outside) not in assigned


@pytest.fixture
def fake_bin(tmp_path):
    p = tmp_path / "llama-server"
    p.write_text("#!/bin/sh\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return p


async def _register_bin(c, path):
    r = await c.put("/api/admin/binaries", json={
        "binaries": [{"name": "rocm", "path": str(path), "device_env": ""}]})
    assert r.status_code == 200, r.text


@pytest.fixture(autouse=True)
def _clear_help_cache():
    routes_admin._BIN_HELP_CACHE.clear()
    yield
    routes_admin._BIN_HELP_CACHE.clear()


@pytest.mark.asyncio
async def test_binary_help_ok_and_cached(web_app, web_client, fake_bin,
                                         monkeypatch):
    calls = []

    def fake_run(path):
        calls.append(path)
        return "usage: llama-server [options]"   # non-zero exits still fine
    monkeypatch.setattr(routes_admin, "_run_binary_help", fake_run)
    app = web_app()
    async with web_client(app) as c:
        await _register_bin(c, fake_bin)
        r1 = await c.get("/api/admin/binaries/rocm/help")
        r2 = await c.get("/api/admin/binaries/rocm/help")
    assert r1.status_code == 200
    j = r1.json()
    assert j["name"] == "rocm" and j["path"] == str(fake_bin)
    assert "usage: llama-server" in j["help"]
    assert r2.status_code == 200
    assert calls == [str(fake_bin)]          # second call served from cache


@pytest.mark.asyncio
async def test_binary_help_unknown_404(web_app, web_client):
    app = web_app()
    async with web_client(app) as c:
        r = await c.get("/api/admin/binaries/nope/help")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_binary_help_not_executable_400(web_app, web_client, tmp_path):
    app = web_app()
    async with web_client(app) as c:
        await _register_bin(c, tmp_path / "missing-server")
        r = await c.get("/api/admin/binaries/rocm/help")
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_binary_help_timeout_502(web_app, web_client, fake_bin,
                                       monkeypatch):
    def fake_run(path):
        raise subprocess.TimeoutExpired([path, "--help"], 15)
    monkeypatch.setattr(routes_admin, "_run_binary_help", fake_run)
    app = web_app()
    async with web_client(app) as c:
        await _register_bin(c, fake_bin)
        r = await c.get("/api/admin/binaries/rocm/help")
    assert r.status_code == 502
    assert "timed out" in r.json()["detail"]


@pytest.mark.asyncio
async def test_binary_help_no_output_502(web_app, web_client, fake_bin,
                                         monkeypatch):
    monkeypatch.setattr(routes_admin, "_run_binary_help", lambda path: "  \n")
    app = web_app()
    async with web_client(app) as c:
        await _register_bin(c, fake_bin)
        r = await c.get("/api/admin/binaries/rocm/help")
    assert r.status_code == 502


def test_run_binary_help_combines_streams(monkeypatch):
    class _R:
        returncode = 1                    # some builds exit non-zero on --help
        stdout = "usage out\n"
        stderr = "usage err\n"
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _R())
    assert routes_admin._run_binary_help("/x") == "usage out\nusage err\n"


# ---- models/file DELETE (browser trash) ------------------------------------

@pytest.mark.asyncio
async def test_models_delete_file_and_dir(web_app, web_client, models_dir):
    app = web_app()
    async with web_client(app) as c:
        r = await c.request("DELETE", "/api/admin/models/file",
                           json={"path": "Qwen/a.gguf"})
        assert r.status_code == 200
        assert r.json() == {"deleted": "Qwen/a.gguf", "type": "file"}
        assert not (models_dir / "Qwen" / "a.gguf").exists()

        # recursive dir delete: proj/ holds b.gguf
        r = await c.request("DELETE", "/api/admin/models/file", json={"path": "proj"})
        assert r.status_code == 200
        assert r.json()["type"] == "dir"
        assert not (models_dir / "proj").exists()

        # tree reflects the deletions
        r = await c.get("/api/admin/models/tree")
        paths = {e["path"] for e in r.json()["entries"]}
        assert "Qwen/a.gguf" not in paths and "proj" not in paths


@pytest.mark.asyncio
async def test_models_delete_guards(web_app, web_client, models_dir):
    app = web_app()
    async with web_client(app) as c:
        # traversal outside the models dir
        r = await c.request("DELETE", "/api/admin/models/file",
                           json={"path": "../../etc/passwd"})
        assert r.status_code in (400, 404)
        # the models dir itself
        r = await c.request("DELETE", "/api/admin/models/file", json={"path": "."})
        assert r.status_code == 400
        assert models_dir.is_dir()
        # missing entry
        r = await c.request("DELETE", "/api/admin/models/file",
                           json={"path": "nope.gguf"})
        assert r.status_code == 404


@pytest.mark.asyncio
async def test_models_delete_refuses_preset_assigned(web_app, web_client,
                                                     models_dir):
    app = web_app()
    async with web_client(app) as c:
        await _mk_preset(c, "p1", "MODEL_PATH=$ORCH_MODELS/Qwen/a.gguf\n")
        # the assigned file itself
        r = await c.request("DELETE", "/api/admin/models/file",
                           json={"path": "Qwen/a.gguf"})
        assert r.status_code == 409
        assert "p1" in r.json()["detail"]
        for unnormalized in ("Qwen//a.gguf", "Qwen/./a.gguf"):
            r = await c.request("DELETE", "/api/admin/models/file",
                               json={"path": unnormalized})
            assert r.status_code == 409, unnormalized
        assert (models_dir / "Qwen" / "a.gguf").exists()
        # the folder containing it — same guard
        r = await c.request("DELETE", "/api/admin/models/file", json={"path": "Qwen"})
        assert r.status_code == 409
        assert (models_dir / "Qwen").is_dir()
        # unassigned sibling is still deletable
        r = await c.request("DELETE", "/api/admin/models/file",
                           json={"path": "proj/b.gguf"})
        assert r.status_code == 200


@pytest.mark.asyncio
async def test_preset_suggestion_probes_off_the_loop(web_app, web_client,
                                                     monkeypatch):
    import threading

    from runtime import hf_pull, serving

    loop_thread = threading.get_ident()
    probe_threads = []
    suggest_threads = []

    monkeypatch.setattr(
        serving, "read_vram",
        lambda ctx: probe_threads.append(threading.get_ident()) or [])

    def fake_suggest(repo, file, port=None):
        suggest_threads.append(threading.get_ident())
        return {"repo": repo, "file": file, "port": port}

    monkeypatch.setattr(hf_pull, "suggest_preset", fake_suggest)

    app = web_app()
    async with web_client(app) as c:
        r = await c.get("/api/admin/hf/preset-suggestion",
                        params={"repo": "x/y", "file": "m.gguf"})
    assert r.status_code == 200
    assert probe_threads and suggest_threads
    assert all(t != loop_thread for t in probe_threads + suggest_threads)


@pytest.mark.asyncio
async def test_preset_measure_button(web_app, web_client, monkeypatch):
    import asyncio

    import web.routes_admin as RA
    from runtime.tool_base import ToolResult

    RA._MEASURE_JOB.update(name=None, state="idle", result=None, error=None)
    started, release = asyncio.Event(), asyncio.Event()

    async def fake_execute(self, args, ctx):
        assert ctx.is_admin and args["preset"]
        started.set()
        await release.wait()
        return ToolResult(status="ok", tool_name="model.measure",
                          result={"measured": {"total_vram_gib": 12.4,
                                               "ram_gib": 6.1}})
    monkeypatch.setattr("tools.model.measure.ModelMeasure.execute",
                        fake_execute)

    app = web_app()
    async with web_client(app) as c:
        r = await c.post("/api/admin/presets/nope/measure")
        assert r.status_code == 404

        brain = app.state.runtime.config["models"]["presets"]["brain"]
        brain["archived"] = True
        assert (await c.post("/api/admin/presets/brain/measure")
                ).status_code == 400
        brain.pop("archived")
        brain["remote_host"] = "192.168.1.5"
        assert (await c.post("/api/admin/presets/brain/measure")
                ).status_code == 400
        brain.pop("remote_host")
        alias = brain.pop("alias")
        assert (await c.post("/api/admin/presets/brain/measure")
                ).status_code == 400
        brain["alias"] = alias

        r = await c.post("/api/admin/presets/brain/measure")
        assert r.status_code == 200 and r.json()["measuring"] == "brain"
        await asyncio.wait_for(started.wait(), 5)
        assert (await c.post("/api/admin/presets/brain/measure")
                ).status_code == 409
        release.set()

        for _ in range(100):
            s = (await c.get("/api/admin/presets/measure-status")).json()
            if s["state"] != "running":
                break
            await asyncio.sleep(0.05)
        assert s["state"] == "done" and s["name"] == "brain"
        assert s["result"]["measured"]["total_vram_gib"] == 12.4
