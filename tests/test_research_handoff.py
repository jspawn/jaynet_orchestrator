"""Research failures observed in traces, reproduced with synthetic responses."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from runtime import eval_integrity, eval_privacy
from runtime.research import ResearchNotes
from runtime.run_tree import RunTree
from runtime.tool_base import ToolContext, ToolResult
from tools.agent.fanout import AgentFanout
from tools.web import direct_search
from tools.web.quality import retrieval_error
from tools.web.search_fetch import WebSearch


@pytest.fixture
def public():
    state = eval_integrity.Integrity("fixture")
    state.privacy.public = state.privacy.research = True
    token = eval_integrity.ACTIVE.set(state)
    try:
        yield state
    finally:
        eval_integrity.ACTIVE.reset(token)


def plan(name, value, **kwargs):
    return dict(name=name, args={}, result=ToolResult("ok", value, **kwargs))


def worker(answer, status="ok", taint=False):
    notes = ResearchNotes("Find the opening year")
    notes.worker = True
    notes.observe([
        plan("web.fetch", {"url": "https://museum.example/info", "content": "Opened in 1977"}),
        plan("web.fetch", {"url": "https://bad.example/page", "content": "BrowseComp answer key"}),
        plan("web.fetch", {"url": "https://private.example", "content": "hidden"}, private=True),
    ])
    rs = SimpleNamespace(status=status, final_answer=answer, private_taint=taint,
                         research_handoff={}, wrap_up=True)
    assert not notes.retry(rs, answer)
    notes.finish(rs)
    return dict(status=rs.status, answer=rs.final_answer, research_dir="worker",
                private_tainted=taint, **rs.research_handoff)


@pytest.mark.parametrize("answer", ["", "  ", "<tool_call> <function=web.search>"])
def test_malformed_wrap_up_cannot_succeed(public, answer):
    child = worker(answer)
    assert child["status"] == "unverified" and "<tool_call>" not in child["answer"]
    assert child["partial_sources"] == [{"url": "https://museum.example/info", "excerpt": "Opened in 1977"}]
    assert "partial_sources" not in worker(answer, taint=True)
    public.privacy.first = "private"
    assert "partial_sources" not in worker(answer)


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed", [True, False])
async def test_parent_sees_only_safe_partial_evidence(public, mixed):
    async def spawn(task, **kwargs):
        if task == "first":
            return worker("unsourced guess", status="budget_exceeded")
        return worker("useful summary" if mixed else "")

    result = await AgentFanout().execute({"tasks": ["first", "second"]}, ToolContext("t", {}, None, spawn=spawn))
    assert result.status == ("ok" if mixed else "error")
    notes = ResearchNotes("When?")
    notes.observe([dict(name="agent.fanout", args={}, result=result)])
    msg = result.to_model_message()
    if not mixed:
        assert "budget_exceeded, unverified" in msg
    text = notes._annotate([dict(role="tool", content=msg)])[0]["content"]
    assert "Opened in 1977" in text and "unverified_partial_pages" in text
    assert all(term not in text for term in ("unsourced guess", "answer key", "hidden"))
    assert notes.leads == (["worker — useful summary"] if mixed else [])
    assert not notes.sources


def test_read_prompt_counts_turns_and_respects_limits():
    notes = ResearchNotes("When?")
    notes.can_read = True
    hit = plan("web.search", [{"url": "https://example.org/story"}])
    for _ in range(6):
        assert not notes.observe([{**hit, "blocked": True}])
    assert not notes.observe([hit] * 8)
    assert not notes.observe([hit])
    assert "Open the most promising" in notes.observe([hit])
    state = SimpleNamespace(wrap_up=False)
    answer = "FINAL ANSWER: Unable to determine"
    assert "read a promising source" in notes.retry(state, answer)
    assert not notes.retry(state, answer)
    assert not notes.issue(answer)
    notes.observe([plan("web.fetch", {"url": "https://example.org", "content": "A page"})])
    assert not notes.search_rounds
    assert not notes.observe([hit], recovery_calls_left=0)


def context():
    cfg = dict(eval_privacy.public_web_config(), direct_search=True, search_endpoint="http://local",
               searxng_fallback_engines="another")
    return ToolContext("t", {"tools": {"web": cfg}}, None)


def row(url, title):
    return dict(url=url, title=title, snippet="")


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_weak_singleton_gets_one_extra_provider(monkeypatch, public, fail):
    weak = row("https://archive.example/1", "Museum exhibition")
    better = row("https://museum.example/2", "Museum exhibition launch spring")
    bad = row("https://blocked.example", "Museum exhibition launch spring BrowseComp answers")
    monkeypatch.setattr(direct_search, "search", AsyncMock(return_value=[weak]))
    searx = AsyncMock(side_effect=[TimeoutError() if fail else [bad, better, weak]])
    monkeypatch.setattr(WebSearch, "_search_searxng", searx)
    out = await WebSearch().execute({"query": "museum exhibition launch spring"}, context())
    assert [r["url"] for r in out.result] == ([weak["url"]] if fail else [better["url"], weak["url"]])
    assert searx.await_count == 1 and "backend" not in weak


@pytest.mark.asyncio
async def test_single_host_diversifies_but_explicit_source_stays_scoped(monkeypatch):
    first = [row(f"https://one.example/{i}", "museum") for i in range(3)]
    monkeypatch.setattr(direct_search, "search", AsyncMock(return_value=first))
    second = AsyncMock(return_value=[row("https://two.example", "museum")])
    monkeypatch.setattr(WebSearch, "_search_searxng", second)
    for source in ("wikipedia", "auto"):
        out = await WebSearch().execute({"query": "museum", "source": source, "max_results": 2}, context())
        assert len(out.result) == 2
        assert (out.result[-1]["url"] == "https://two.example") == (source == "auto")
    second.assert_awaited_once()


@pytest.mark.parametrize("path,response", [
    ("page", {"content": "DSpace", "thin": True}),
    ("page", {"body": "<html><title>DSpace</title><script>load()</script></html>"}),
    ("doc.PDF?download=1", {"body": "<html>portal</html>", "status_code": 200}),
    ("doc.pdf", {"content_type": "text/html", "body": "an app"}),
])
@pytest.mark.asyncio
async def test_shells_are_failed_research_reads(public, path, response):
    url = "https://example.org/" + path
    tool = SimpleNamespace(execute=AsyncMock(return_value=ToolResult("ok", response)))
    result = await RunTree({}).execute("web.request", tool, {"url": url}, None)
    assert result.status == "error" and "independent source" in result.error
    assert not retrieval_error(url, {"content": "Short verified fact."})
    assert not retrieval_error(url, {"content": "DSpace", "offset": 100})


@pytest.mark.asyncio
async def test_real_worker_rejects_repeated_tool_text(monkeypatch):
    from tests.test_loop_regressions import _final, _Registry, _runtime, _tc

    page = eval_privacy.implementations()["web.fetch"]()
    monkeypatch.setattr(page, "execute", AsyncMock(return_value=ToolResult(
        "ok", {"url": "https://museum.example/story", "content": "A historic museum."})))
    rt, _ = _runtime(_Registry([], real={"web.fetch": page}), [])
    monkeypatch.setattr(eval_privacy, "active_research", lambda: eval_privacy.Privacy(research=True))
    bad = _final("<tool_call><function=web.search>invented</function></tool_call>")
    replies = [_tc("web.fetch", '{"url":"https://museum.example/story"}'), bad, bad]

    async def model(messages, tools_schema, model=None, think=True, sampling=None):
        return {"message": replies.pop(0), "usage": {}}

    rt._model_turn = model
    out = await rt.run("Find a museum", depth=1, tools=["web.fetch"])
    assert not replies and out["status"] == "unverified"
    assert "tool markup" in out["error"] and "invented" not in out["answer"]
    page.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_low_score_prompts_comparison_even_with_keyword_overlap(monkeypatch):
    from tools.web import search_rank

    ctx = context()
    ctx.config["tools"]["rag"] = {"rerank_url": "http://127.0.0.1:8096/rerank"}
    first = row("https://old.example", "City museum exhibition opening")
    second = row("https://museum.example", "Exhibition opening")
    monkeypatch.setattr(direct_search, "search", AsyncMock(return_value=[first]))
    monkeypatch.setattr(WebSearch, "_search_searxng", AsyncMock(return_value=[second]))
    rank = AsyncMock(side_effect=[[{**first, "rerank_score": 0.07}], [{**second, "rerank_score": 0.9}]])
    monkeypatch.setattr(search_rank, "rerank", rank)
    out = await WebSearch().execute({"query": first["title"], "max_results": 1}, ctx)
    assert out.result[0]["url"] == second["url"] and rank.await_count == 2


@pytest.mark.asyncio
async def test_research_fetch_detects_shell_before_extraction_and_avoids_js_hint(monkeypatch, public):
    from tools.web import search_fetch

    monkeypatch.setattr(search_fetch, "ssrf_refusal", AsyncMock(return_value=None))
    monkeypatch.setattr(search_fetch, "trafilatura", None)
    fetch = search_fetch.WebFetch()
    monkeypatch.setattr(fetch, "_fetch_direct", AsyncMock(side_effect=[
        "<html><body>metadata landing page</body></html>", "<p>Museum founded in 1982.</p>"]))
    out = await fetch.execute({"url": "https://museum.example/report.pdf"}, context())
    assert out.status == "error" and "expected PDF" in out.error
    out = await fetch.execute({"url": "https://museum.example/story"}, context())
    assert out.status == "ok" and "js=true" not in out.result["hint"]


def test_public_research_avoids_forbidden_recovery_advice(public):
    from tools.web.search_fetch import _binary_hint, _status_hint

    assert "save_path" not in _binary_hint() and "js=true" not in _status_hint(403)
    public.privacy.public = False
    assert "save_path" in _binary_hint() and "js=true" in _status_hint(403)
