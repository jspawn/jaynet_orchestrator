"""Tests for user-scoped skills & chains, personal/project custom instructions,
user memory manager API, and /skill + /chain slash shortcuts.

Hermetic: USER_CUSTOM_DIR, CUSTOM_*, builtin skills/chains, and memory DB all
point at tmp_path.
"""
from __future__ import annotations

from contextlib import asynccontextmanager

import httpx
import pytest

from runtime import paths
from runtime.loop import _user_prompt_additions
from runtime.skills import skills_cache_clear
from runtime.slash import run_slash
from runtime.tool_base import ToolContext, ToolResult
from tools.chain.list import ChainList
from tools.chain.run import ChainRun
from tools.skill.load import SkillList, SkillLoad


@pytest.fixture
def env_app(web_app, tmp_path, monkeypatch):
    app = web_app()
    custom = tmp_path / "custom"
    ucustom = tmp_path / "user-custom"
    monkeypatch.setattr(paths, "CUSTOM_DIR", custom)
    monkeypatch.setattr(paths, "CUSTOM_SKILLS_DIR", custom / "skills")
    monkeypatch.setattr(paths, "CUSTOM_CHAINS_DIR", custom / "chains")
    monkeypatch.setattr(paths, "USER_CUSTOM_DIR", ucustom)

    builtin_skills = tmp_path / "builtin-skills"
    builtin_chains = tmp_path / "builtin-chains"
    (builtin_skills / "shared-sk").mkdir(parents=True)
    (builtin_skills / "shared-sk" / "SKILL.md").write_text(
        "---\nname: shared-sk\ndescription: builtin shared skill\n---\n\nBuiltin body.\n",
        encoding="utf-8",
    )
    builtin_chains.mkdir()
    (builtin_chains / "shared-ch.yaml").write_text(
        "description: builtin chain\nsteps:\n  - id: s1\n    prompt: 'Echo {{input}}'\n",
        encoding="utf-8",
    )
    cfg = app.state.runtime.config
    cfg.setdefault("skills", {})["dir"] = str(builtin_skills)
    cfg.setdefault("chains", {})["dir"] = str(builtin_chains)
    cfg.setdefault("tools", {}).setdefault("memory", {})["db_path"] = str(tmp_path / "memory.db")
    skills_cache_clear()

    users = app.state.users
    users.create("alice", "alicepass123", is_admin=False)
    users.create("bob", "bobpass1234", is_admin=False)
    return app, tmp_path


@asynccontextmanager
async def _login(app, username: str, password: str):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as c:
        r = await c.post("/api/login", json={"username": username, "password": password})
        assert r.status_code == 200, r.text
        yield c


@pytest.mark.asyncio
async def test_user_skills_and_chains_isolation_and_precedence(env_app):
    app, _ = env_app
    async with _login(app, "alice", "alicepass123") as alice, \
               _login(app, "bob", "bobpass1234") as bob:
        # Alice creates a personal skill using the zero-frontmatter structured API
        r = await alice.put("/api/user/skills/meeting-notes", json={
            "description": "Summarize meeting notes into action items",
            "body": "1. List decisions.\n2. List owners.",
        })
        assert r.status_code == 200, r.text

        # Alice overrides the shared builtin skill with her own copy
        r = await alice.put("/api/user/skills/shared-sk", json={
            "description": "Alice customized version",
            "body": "Alice custom instructions.",
        })
        assert r.status_code == 200, r.text

        # Alice creates a personal chain using visual step cards (no raw YAML)
        r = await alice.put("/api/user/chains/quick-brief", json={
            "description": "Two-step brief",
            "steps": [
                {"id": "draft", "kind": "prompt", "text": "Draft about {{input}}"},
                {"id": "polish", "kind": "prompt", "text": "Polish:\n{{steps.draft.output}}"},
            ],
        })
        assert r.status_code == 200, r.text

        # Alice sees her skills & chains marked editable; Bob does NOT see Alice's
        alib = (await alice.get("/api/user/library")).json()
        blib = (await bob.get("/api/user/library")).json()
        askills = {s["name"]: s for s in alib["skills"]}
        bskills = {s["name"]: s for s in blib["skills"]}
        assert askills["meeting-notes"]["origin"] == "user"
        assert askills["meeting-notes"]["editable"] is True
        assert askills["shared-sk"]["origin"] == "user"
        assert "meeting-notes" not in bskills
        assert bskills["shared-sk"]["origin"] == "builtin"
        assert bskills["shared-sk"]["editable"] is False

        achains = {c["name"]: c for c in alib["chains"]}
        bchains = {c["name"]: c for c in blib["chains"]}
        assert achains["quick-brief"]["steps"] == 2
        assert achains["quick-brief"]["editable"] is True
        assert "quick-brief" not in bchains

        # GET /api/user/chains/{name} returns normalized steps for the visual editor
        cdet = (await alice.get("/api/user/chains/quick-brief")).json()
        assert len(cdet["steps"]) == 2
        assert cdet["steps"][0]["id"] == "draft"
        assert cdet["steps"][0]["kind"] == "prompt"

        # /api/tools includes Alice's personal skills & chains for slash autocomplete
        atools = (await alice.get("/api/tools")).json()
        assert any(s["name"] == "meeting-notes" and s["origin"] == "user" for s in atools["skills"])
        assert any(c["name"] == "quick-brief" and c["origin"] == "user" for c in atools["chains"])

        # Tool layer (skill.load / skill.list / chain.list) respects owner scoping
        cfg = app.state.runtime.config
        ctx_a = ToolContext(request_id="r1", config=cfg, budget=None, owner="alice")
        ctx_b = ToolContext(request_id="r2", config=cfg, budget=None, owner="bob")
        res_a = await SkillLoad().execute({"name": "shared-sk"}, ctx_a)
        res_b = await SkillLoad().execute({"name": "shared-sk"}, ctx_b)
        assert res_a.status == "ok" and "Alice custom" in res_a.result["instructions"]
        assert res_b.status == "ok" and "Builtin body" in res_b.result["instructions"]
        assert (await SkillLoad().execute({"name": "meeting-notes"}, ctx_b)).status == "error"

        list_a = await SkillList().execute({}, ctx_a)
        list_b = await SkillList().execute({}, ctx_b)
        assert any(s["name"] == "meeting-notes" for s in list_a.result["skills"])
        assert not any(s["name"] == "meeting-notes" for s in list_b.result["skills"])

        ch_a = await ChainList().execute({}, ctx_a)
        ch_b = await ChainList().execute({}, ctx_b)
        assert any(c["name"] == "quick-brief" for c in ch_a.result["chains"])
        assert not any(c["name"] == "quick-brief" for c in ch_b.result["chains"])

        # Bob cannot delete a built-in skill or chain (403)
        assert (await bob.delete("/api/user/skills/shared-sk")).status_code == 403
        assert (await bob.delete("/api/user/chains/shared-ch")).status_code == 403

        # Deleting Alice's override restores the built-in for Alice
        assert (await alice.delete("/api/user/skills/shared-sk")).status_code == 200
        restored = (await alice.get("/api/user/skills/shared-sk")).json()
        assert restored["origin"] == "builtin"
        assert "Builtin body" in restored["body"]


@pytest.mark.asyncio
async def test_user_library_ai_draft(env_app, monkeypatch):
    app, _ = env_app

    async def fake_litellm(alias, prompt, *args, **kwargs):
        if "chain" in (args[1] if len(args) > 1 else ""):
            return ToolResult(status="ok", result=(
                "description: auto drafted chain\nsteps:\n"
                "  - id: s1\n    prompt: 'Handle {{input}}'\n"
            ))
        return ToolResult(status="ok", result=(
            "---\nname: drafted-sk\ndescription: use for demos\n---\n\nStep 1.\n"
        ))

    monkeypatch.setattr("web.routes_user._call_via_litellm", fake_litellm)
    async with _login(app, "alice", "alicepass123") as alice:
        rs = await alice.post("/api/user/library/draft", json={
            "kind": "skill", "description": "demo skill",
        })
        assert rs.status_code == 200, rs.text
        assert rs.json()["parsed"]["name"] == "drafted-sk"
        assert rs.json()["parsed"]["description"] == "use for demos"

        rc = await alice.post("/api/user/library/draft", json={
            "kind": "chain", "description": "demo pipeline",
        })
        assert rc.status_code == 200, rc.text
        assert rc.json()["parsed"]["steps"][0]["id"] == "s1"


@pytest.mark.asyncio
async def test_custom_instructions_personal_and_project(env_app):
    app, _ = env_app
    async with _login(app, "alice", "alicepass123") as alice, \
               _login(app, "bob", "bobpass1234") as bob:
        # Personal instructions
        r = await alice.post("/api/account/instructions", json={
            "about": "Senior embedded engineer in Zurich.",
            "style": "Be concise, metric units, code first.",
        })
        assert r.status_code == 200
        assert (await alice.get("/api/account/instructions")).json()["about"].startswith("Senior")
        assert (await bob.get("/api/account/instructions")).json() == {"about": "", "style": ""}

        # Per-project instructions
        proj = (await alice.post("/api/projects", json={"name": "Firmware"})).json()
        upd = await alice.patch(f"/api/projects/{proj['id']}", json={
            "instructions": "Always check ISR safety and static allocation.",
        })
        assert upd.status_code == 200
        assert "ISR safety" in upd.json()["instructions"]
        # Bob cannot edit Alice's project
        assert (await bob.patch(f"/api/projects/{proj['id']}",
                                json={"instructions": "hacked"})).status_code == 404

        # Prompt addition builder: 0 bytes when empty, includes user + project when set
        assert _user_prompt_additions(
            owner="bob", run_overrides={}, depth=0, chat_mode=False,
            can_skill=True, disabled_skills=set(),
        ) == ""
        added = _user_prompt_additions(
            owner="alice",
            run_overrides={
                "user_instructions": {"about": "Embedded dev", "style": "Concise"},
                "project_instructions": "Use C++20 only.",
            },
            depth=0, chat_mode=False, can_skill=True, disabled_skills=set(),
        )
        assert "## User custom instructions" in added
        assert "Embedded dev" in added
        assert "Concise" in added
        assert "## Project instructions" in added
        assert "Use C++20 only." in added


@pytest.mark.asyncio
async def test_user_memory_ui_crud_and_isolation(env_app):
    app, _ = env_app
    async with _login(app, "alice", "alicepass123") as alice, \
               _login(app, "bob", "bobpass1234") as bob:
        c1 = await alice.post("/api/user/memory", json={
            "content": "Prefer pytest over unittest", "kind": "fact", "tags": "python testing",
        })
        assert c1.status_code == 200, c1.text
        mid = c1.json()["item"]["id"]

        await alice.post("/api/user/memory", json={
            "content": "Ship v2 on Friday", "kind": "todo", "tags": "release",
        })
        await bob.post("/api/user/memory", json={
            "content": "Bob secret note", "kind": "note",
        })

        # Search + kind filter + strict owner isolation
        all_a = (await alice.get("/api/user/memory")).json()
        assert all_a["total"] == 2
        assert "Bob secret note" not in str(all_a)

        filtered = (await alice.get("/api/user/memory", params={"q": "pytest", "kind": "fact"})).json()
        assert filtered["total"] == 1
        assert filtered["items"][0]["id"] == mid

        # Bob cannot edit or delete Alice's memory
        assert (await bob.put(f"/api/user/memory/{mid}", json={"content": "nope"})).status_code == 404
        assert (await bob.delete(f"/api/user/memory/{mid}")).status_code == 404

        # Alice edits and deletes her memory
        ed = await alice.put(f"/api/user/memory/{mid}", json={
            "content": "Prefer pytest with -n 2", "kind": "decision", "tags": "python",
        })
        assert ed.status_code == 200
        assert ed.json()["item"]["kind"] == "decision"

        assert (await alice.delete(f"/api/user/memory/{mid}")).status_code == 200
        assert (await alice.get("/api/user/memory")).json()["total"] == 1

        # Clear all only clears Alice's rows, leaving Bob's untouched
        clr = await alice.delete("/api/user/memory")
        assert clr.status_code == 200 and clr.json()["deleted"] == 1
        assert (await alice.get("/api/user/memory")).json()["total"] == 0
        assert (await bob.get("/api/user/memory")).json()["total"] == 1


@pytest.mark.asyncio
async def test_slash_chain_renders_clean_markdown(env_app, monkeypatch):
    app, _ = env_app
    async with _login(app, "alice", "alicepass123") as alice:
        await alice.put("/api/user/chains/echo-chain", json={
            "description": "Echo back",
            "steps": [{"id": "say", "kind": "prompt", "text": "Hi {{input}}"}],
        })

    async def fake_litellm(alias, prompt, *args, **kwargs):
        return ToolResult(status="ok", result=f"Rendered: {prompt}",
                          tokens_used={"prompt": 5, "completion": 3, "cached": 0})

    monkeypatch.setattr("tools.chain.engine._call_via_litellm", fake_litellm)

    class _Reg:
        def __init__(self):
            self._t = {"chain.run": ChainRun()}
        def get(self, name):
            return self._t.get(name)
        def all(self):
            return list(self._t.values())

    ctx = ToolContext(request_id="r-sl", config=app.state.runtime.config,
                      budget=None, owner="alice")
    out = await run_slash("/chain echo-chain world", _Reg(), ctx)
    assert "Rendered: Hi world" in out
    assert "echo-chain" in out
    assert "```json" not in out


def test_user_library_concurrent_writes_and_corrupt_quarantine(tmp_path, monkeypatch):
    import threading

    from runtime import paths
    from runtime import user_library as ulib

    monkeypatch.setattr(paths, "USER_CUSTOM_DIR", tmp_path / "user-custom")

    errors = []

    def worker(i: int):
        try:
            ulib.save_prompt("alice", f"prompt-{i}", title=f"Prompt {i}", template=f"Body {i}")
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(ulib.list_prompts("alice")) == 10

    # Corrupt file is quarantined rather than silently wiped
    pfile = tmp_path / "user-custom" / "alice" / "prompts.json"
    pfile.write_text("{not valid json!!!", encoding="utf-8")
    assert ulib.list_prompts("alice") == []
    quarantined = list(pfile.parent.glob("prompts.json.corrupt.*"))
    assert len(quarantined) == 1
    assert "{not valid json!!!" in quarantined[0].read_text(encoding="utf-8")
