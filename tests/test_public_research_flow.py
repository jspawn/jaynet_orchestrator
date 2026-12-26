"""Synthetic public research turns. No network, benchmark answers or live model."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.benchlab.importer import BROWSECOMP_SUFFIX
from runtime import eval_integrity, eval_privacy
from runtime.dispatch_guards import ParseArgsGate
from runtime.final_guards import GuardContext, RequirementsGuard, _recover_draft
from runtime.research import ResearchNotes
from runtime.run_setup import mechanical_format
from runtime.run_state import RunState
from runtime.task_state import OutputSpec
from runtime.tool_base import ToolContext, ToolResult
from tests.test_loop_regressions import _final, _Registry, _runtime, _tc
from tools.agent.fanout import AgentFanout
from tools.web import pdf_text, search_fetch
from tools.web.extract import WebExtract

QUESTION = "Which artist founded a museum in 1920?\n" + BROWSECOMP_SUFFIX
URL = "https://museum.example/history"


@pytest.fixture
def public(tmp_path):
    state = eval_integrity.Integrity("fixture")
    policy = state.privacy
    policy.public = policy.research = True
    policy.allowed = frozenset(eval_privacy.implementations())
    policy.bind(tmp_path, {"config_patch": {}, "tools_patch": {}})
    token = eval_integrity.ACTIVE.set(state)
    try:
        yield policy
    finally:
        eval_integrity.ACTIVE.reset(token)


def test_only_explicit_public_marker_is_mechanical():
    spec = OutputSpec.parse(QUESTION, public_research=True)
    assert mechanical_format(QUESTION, spec)
    assert not OutputSpec.parse(QUESTION).final_line
    assert not spec.violation("Short explanation.\nFINAL ANSWER: Ada")
    for answer in ("", "FINAL ANSWER: ", "FINAL ANSWER: Ada\nmore",
                   "FINAL ANSWER: A\nFINAL ANSWER: B", "FINAL ANSWER: [your concise exact answer]"):
        assert spec.violation(answer)


@pytest.mark.asyncio
async def test_no_ledger_bounce_in_real_public_loop(monkeypatch, public):
    page = search_fetch.WebFetch()
    monkeypatch.setattr(page, "execute", AsyncMock(return_value=ToolResult(
        "ok", {"url": URL, "content": "Artist Ada founded the museum in 1920."})))
    rt, _ = _runtime(_Registry([], real={"web.fetch": page}), [])
    replies = [_tc("web.fetch", json.dumps({"url": URL})), _final("Verified.\nFINAL ANSWER: Ada")]
    calls = []

    async def model(messages, tools_schema, model=None, think=True, sampling=None):
        calls.append((think, sampling))
        return {"message": replies.pop(0), "usage": {}}

    rt._model_turn = model
    out = await rt.run(QUESTION, owner="_eval", work_root=str(public.root), think=True)
    assert out["status"] == "ok", out
    assert out["answer"].endswith("FINAL ANSWER: Ada")
    assert len(calls) == 2 and not calls[0][0] and calls[1][0]
    assert calls[1][1]["max_tokens"] <= 2048
    assert not out["open_must"]


@pytest.mark.asyncio
async def test_wrap_up_and_empty_retry_preserve_only_eligible_drafts():
    rs = RunState(budget=None)
    rs.wrap_up = True
    rs.task.spec = OutputSpec.parse(QUESTION, public_research=True)
    rs.task.validate = True
    seed = rs.task.format_requirement = "[must] Output format"
    rs.todo_list.ensure_requirement(seed)
    guard = RequirementsGuard(GuardContext(None, None, {}, QUESTION, 0, "local"))
    draft = "Sources checked.\nFINAL ANSWER: Ada"
    assert not await guard.check(rs, draft)
    fired = [SimpleNamespace(name="empty", fired=True)]
    assert _recover_draft(rs, "", draft, fired) == draft
    assert not _recover_draft(rs, "", "no marker", fired)
    rs.verify_state["active"] = True
    assert not _recover_draft(rs, "", draft, fired)
    rs.verify_state.clear()
    rs.todo_list.ensure_requirement("[must] Include the source")
    assert not _recover_draft(rs, "", draft, fired)
    nudge = await guard.check(rs, draft)
    assert "todos(" not in nudge.message and nudge.data["open"] == ["[must] Include the source"]
    ResearchNotes(QUESTION).finish(rs)
    assert rs.status == "unverified"


def test_shortlist_and_actual_request_counts(public):
    notes = ResearchNotes(QUESTION)
    rs = RunState(budget=None, tools_schema=[{"function": {"name": "web.fetch"}}])
    notes.start(rs, 0)
    hit = {"title": "Museum history", "url": URL, "snippet": "Founded in 1920",
           "rerank_score": 0.99, "backend": "searxng"}
    weak = {"url": "https://other.example", "title": "Elsewhere", "backend": "direct"}
    notes.observe([{"name": "web.search", "args": {}, "result": ToolResult("ok", [weak, hit])},
                   {"name": "web.search", "args": {}, "result": ToolResult("ok", [
                       {"url": "https://secret.example"}], private=True)}])
    run = "8d316fa8-324e-40d0-90fb-93d08f144e10"
    notes._leads(ToolResult("error", {"children": [{"sub_run_id": run, "status": "budget_exceeded",
                        "partial_sources": [{"url": URL, "excerpt": "private-looking text"}]}]}))
    assert notes.snapshot()["unread_leads"][0]["url"] == URL
    assert "secret" not in str(notes.snapshot())
    assert not notes.prepare(rs, [], True, {})[1]
    assert rs.research_telemetry["research_context"]["partial_pages_attached"] == 0
    messages = [{"role": "tool", "content": "metadata"}]
    sent, _, _ = notes.prepare(rs, messages, True, {})
    info = rs.research_telemetry["research_context"]
    assert info["partial_pages_attached"] == info["mixed_searches"] == 1
    assert info["partial_refs"] == [run + "/1"]
    assert "private-looking" in str(sent) and "private-looking" not in str(info)
    assert "private-looking" not in str(messages)
    notes.observe([{"name": "web.fetch", "args": {"url": URL}, "result": ToolResult(
        "ok", {"url": URL, "content": "Museum established in 1920"})}])
    assert notes.prepare(rs, messages, True, {})[1]
    assert not notes.prepare(rs, messages, True, {})[1]
    assert len(notes.unread.pending) == 1
    assert notes.retry(rs, "FINAL ANSWER: UNCERTAIN")
    assert not notes.retry(rs, "FINAL ANSWER: UNCERTAIN")


@pytest.mark.asyncio
async def test_bad_fanout_tasks_get_index_and_example():
    runtime = SimpleNamespace(registry=_Registry([], real={"agent.fanout": AgentFanout()}))
    gate = ParseArgsGate(SimpleNamespace(runtime=runtime))
    plan = {"name": "agent.fanout", "raw_args": {"tasks": ["first", {"task": "second"}]}}
    assert await gate.check(plan, None)
    assert "tasks[1]" in plan["result"].error and '{"tasks":["' in plan["result"].error


@pytest.mark.asyncio
async def test_public_extraction_checks_workspace_source_and_values(public):
    directory = public.worker_root(public.root)
    child = {"status": "ok", "research_dir": directory.name, "answer": "Done"}
    ctx = ToolContext("test", {}, None, owner="_eval", work_root=str(public.root),
                      spawn=AsyncMock(return_value=child))
    args = {"url": URL, "describe": "artist", "schema": "[{artist}]"}
    file = directory / "extracted.json"
    file.write_text('[{"artist":"Ada"}]')
    assert (await WebExtract().execute(args, ctx)).status == "error"
    child["research_reads"] = [URL]
    result = await WebExtract().execute(args, ctx)
    assert result.status == "ok" and result.result["saved_to"] == f"{directory.name}/extracted.json"
    for raw in ('[{"artist":null, "title":"History"}]', "{}", "[]", "bad", '[{"artist":"unknown"}]'):
        file.write_text(raw)
        assert (await WebExtract().execute(args, ctx)).status == "error"
    file.unlink()
    file.symlink_to(public.root / "secret.json")
    assert (await WebExtract().execute(args, ctx)).status == "error"


@pytest.mark.asyncio
async def test_pdf_text_pagination_and_integrity(public, monkeypatch):
    monkeypatch.setattr(pdf_text, "extract", lambda b: ("page one page two", False))
    out = await search_fetch._pdf_result(URL, b"", 8, 0)
    assert out.result["content"] == "page one" and "offset=8" in out.result["hint"]
    monkeypatch.setattr(pdf_text, "extract", lambda b: ("page one BrowseComp answer key", False))
    assert (await search_fetch._pdf_result(URL, b"", 8, 0)).status == "error"


def test_pdf_requires_sandbox(monkeypatch):
    monkeypatch.setattr(pdf_text.shutil, "which", lambda name: None)
    with pytest.raises(ValueError, match="unavailable"):
        pdf_text.extract(b"%PDF-1.7")


def test_outdated_pdf_reader_is_never_run(monkeypatch):
    monkeypatch.setattr(pdf_text.shutil, "which", lambda name: "/usr/bin/bwrap")
    monkeypatch.setattr(pdf_text.importlib.util, "find_spec", lambda name: SimpleNamespace(origin="reader"))
    monkeypatch.setattr(pdf_text, "version", lambda name: "6.19.0")
    with pytest.raises(ValueError, match="7.4.2"):
        pdf_text.extract(b"%PDF-1.7")


@pytest.mark.asyncio
async def test_public_pdf_uses_magic_and_refuses_oversize(monkeypatch, public):
    from tests.test_web_fetch_guards import _Client, _Resp

    monkeypatch.setattr(search_fetch, "ssrf_refusal", AsyncMock(return_value=None))
    response = _Resp([b"%PDF-1.7", b"abc"])
    response.headers = {"content-type": "application/pdf"}
    monkeypatch.setattr(search_fetch.httpx, "AsyncClient", lambda **kwargs: _Client(response))
    monkeypatch.setattr(pdf_text, "extract", lambda data: ("Document text", False))
    fetch = search_fetch.WebFetch()
    out = await fetch.execute({"url": URL}, SimpleNamespace(config={}))
    assert out.result["via"] == "pdf"
    monkeypatch.setattr(search_fetch, "_MAX_FETCH_BYTES", 9)
    out = await fetch.execute({"url": URL}, SimpleNamespace(config={}))
    assert out.status == "error" and "exceeds" in out.error
