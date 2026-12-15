"""Slash commands that rewrite into normal agent runs with force-loaded
playbooks (and optional extra writable roots): /wgs, /llmwiki, /charter."""
import asyncio

import pytest

from web import projects as PJ


def _spy_run(app, seen):
    async def fake_run(message, **kw):
        seen["message"] = message
        seen["extra_system"] = kw.get("extra_system")
        seen["extra_roots"] = kw.get("extra_roots")
        await kw["on_event"]({"type": "run_finish", "seq": 1})
        return {"answer": "ok"}
    app.state.runtime.run = fake_run


@pytest.mark.asyncio
async def test_wgs_rewrites_into_agent_run_with_playbook(web_app, web_client):
    app = web_app(stub_run=False)
    seen = {}
    _spy_run(app, seen)
    async with web_client(app) as c:
        r = await c.post("/api/chat", json={"message": "/wgs improve the tdd skill"})
        rid = r.json()["run_id"]
        await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
    assert seen, "runtime.run was never called — /wgs hit the slash fast-path"
    assert seen["message"] == "improve the tdd skill"
    assert "writing-great-skills" in seen["extra_system"]
    assert "skill.load" in seen["extra_system"]


@pytest.mark.asyncio
async def test_wgs_bare_uses_default_prompt(web_app, web_client):
    app = web_app(stub_run=False)
    seen = {}
    _spy_run(app, seen)
    async with web_client(app) as c:
        r = await c.post("/api/chat", json={"message": "/wgs"})
        rid = r.json()["run_id"]
        await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
    assert seen["message"].startswith("I want to write or improve a skill")
    assert "writing-great-skills" in seen["extra_system"]


@pytest.mark.asyncio
async def test_llmwiki_rewrites_into_agent_run(web_app, web_client, tmp_path):
    app = web_app(stub_run=False)
    seen = {}
    _spy_run(app, seen)
    async with web_client(app) as c:
        r = await c.post("/api/chat",
                         json={"message": "/llmwiki add a page about SBB tickets"})
        rid = r.json()["run_id"]
        await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
    assert seen, "runtime.run was never called — /llmwiki hit the slash fast-path"
    assert seen["message"] == "add a page about SBB tickets"
    assert 'skill.load name="wiki"' in seen["extra_system"]
    wiki = str(tmp_path / "wiki" / "admin")
    assert seen["extra_roots"] == [wiki]
    assert wiki in seen["extra_system"]


@pytest.mark.asyncio
async def test_llmwiki_bare_uses_default_prompt(web_app, web_client):
    app = web_app(stub_run=False)
    seen = {}
    _spy_run(app, seen)
    async with web_client(app) as c:
        r = await c.post("/api/chat", json={"message": "/llmwiki"})
        rid = r.json()["run_id"]
        await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
    assert seen["message"].startswith("Show me the current state of the wiki")
    assert 'skill.load name="wiki"' in seen["extra_system"]


@pytest.mark.asyncio
async def test_llmwiki_project_scoped_wiki(web_app, web_client, tmp_path):
    app = web_app(stub_run=False)
    seen = {}
    _spy_run(app, seen)
    meta = PJ.create_project(tmp_path / "projects", "admin", "Demo")
    async with web_client(app) as c:
        r = await c.post("/api/chat", json={"message": "/llmwiki status",
                                            "project_id": meta["id"]})
        rid = r.json()["run_id"]
        await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
    wiki = tmp_path / "projects" / "admin" / meta["id"] / "files" / "wiki"
    assert seen["extra_roots"] == [str(wiki)]
    assert wiki.is_dir()


@pytest.mark.asyncio
async def test_charter_rewrites_into_agent_run(web_app, web_client, tmp_path):
    app = web_app(stub_run=False)
    seen = {}
    _spy_run(app, seen)
    meta = PJ.create_project(tmp_path / "projects", "admin", "Demo")
    async with web_client(app) as c:
        r = await c.post("/api/chat", json={"message": "/charter it's a bot",
                                            "project_id": meta["id"]})
        rid = r.json()["run_id"]
        await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
    assert seen, "runtime.run was never called — /charter hit the slash fast-path"
    assert seen["message"].endswith("it's a bot")
    assert 'skill.load name="project-charter"' in seen["extra_system"]
    wiki = tmp_path / "projects" / "admin" / meta["id"] / "files" / "wiki"
    assert seen["extra_roots"] == [str(wiki)]
    assert str(wiki) in seen["extra_system"]


@pytest.mark.asyncio
async def test_charter_bare_uses_default_prompt(web_app, web_client, tmp_path):
    app = web_app(stub_run=False)
    seen = {}
    _spy_run(app, seen)
    meta = PJ.create_project(tmp_path / "projects", "admin", "Demo")
    async with web_client(app) as c:
        r = await c.post("/api/chat", json={"message": "/charter",
                                            "project_id": meta["id"]})
        rid = r.json()["run_id"]
        await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
    assert "Start the charter interview" in seen["message"]
    assert 'skill.load name="project-charter"' in seen["extra_system"]


@pytest.mark.asyncio
async def test_charter_without_project_writes_nothing(web_app, web_client):
    app = web_app(stub_run=False)
    seen = {}
    _spy_run(app, seen)
    async with web_client(app) as c:
        r = await c.post("/api/chat", json={"message": "/charter"})
        rid = r.json()["run_id"]
        await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
    assert seen["extra_roots"] is None
    assert "no project wiki" in seen["extra_system"]
    assert "do not write any files" in seen["extra_system"]


@pytest.mark.asyncio
async def test_normal_run_gets_no_extra_roots_or_system(web_app, web_client):
    app = web_app(stub_run=False)
    seen = {}
    _spy_run(app, seen)
    async with web_client(app) as c:
        r = await c.post("/api/chat", json={"message": "just a question"})
        rid = r.json()["run_id"]
        await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
    assert seen["extra_roots"] is None
    assert seen["extra_system"] is None
