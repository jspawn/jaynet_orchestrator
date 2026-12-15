"""Skill catalog completeness and named-skill force-load nudging."""
import asyncio
from pathlib import Path

import pytest

import runtime
from runtime.skills import discover_skills, render_catalog
from web.routes_run import _named_skill

ROOT = Path(runtime.__file__).resolve().parent.parent


def test_every_discovered_skill_has_a_description():
    skills = discover_skills(ROOT / "skills")
    assert skills, "no skills discovered — wrong root?"
    missing = [name for name, s in skills.items() if not s["description"]]
    assert missing == []


def test_rendered_catalog_has_no_blank_descriptions():
    catalog = render_catalog(discover_skills(ROOT / "skills"))
    entries = [line for line in catalog.splitlines() if line.startswith("- **")]
    assert entries, "catalog rendered no skill entries"
    for line in entries:
        assert not line.rstrip().endswith("—"), line


def _spy_run(app, seen):
    async def fake_run(message, **kw):
        seen["message"] = message
        seen["extra_system"] = kw.get("extra_system")
        await kw["on_event"]({"type": "run_finish", "seq": 1})
        return {"answer": "ok"}
    app.state.runtime.run = fake_run


def test_named_skill_matching():
    names = {"j-space": {}, "tdd": {}, "wiki": {}, "deep-research": {}}
    assert _named_skill("Use the j-space skill for this task.", names) == "j-space"
    assert _named_skill("please load the TDD skill first", names) == "tdd"
    assert _named_skill("use skill deep-research on this", names) == "deep-research"
    assert _named_skill("can you use tdd here?", names) is None
    assert _named_skill("write me a wiki page", names) is None
    assert _named_skill("just a question", names) is None


@pytest.mark.asyncio
async def test_named_skill_pins_force_load_and_skips_unnamed(web_app, web_client):
    app = web_app(stub_run=False)
    app.state.runtime.skills = {"j-space": {}, "tdd": {}}
    seen = {}
    _spy_run(app, seen)
    async with web_client(app) as c:
        r = await c.post("/api/chat",
                         json={"message": "Use the j-space skill for this task."})
        rid = r.json()["run_id"]
        await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
    assert seen and seen["extra_system"] is not None
    assert 'skill.load name="j-space"' in seen["extra_system"]
    assert "Skill named: j-space" in seen["extra_system"]

    seen.clear()
    async with web_client(app) as c:
        r = await c.post("/api/chat", json={"message": "just a question"})
        rid = r.json()["run_id"]
        await asyncio.wait_for(c.get(f"/api/stream/{rid}"), timeout=10)
    assert seen["extra_system"] is None
