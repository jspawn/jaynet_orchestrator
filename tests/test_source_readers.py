"""The public reader modes share evidence, never prompts, private state or tools."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from runtime import eval_integrity
from runtime.discovery import Discovery
from runtime.research_facts import Claim, candidates, claims, digest, rank, reader_request
from runtime.research_readers import Readers, install, limits
from runtime.tool_base import ToolResult
from scripts.bench_source_readers import Frozen
from tests.test_loop_regressions import _final, _Registry, _runtime, _tc
from tools.web.search_fetch import WebFetch, WebSearch

QUESTION = "Which artist founded the museum in 1920?"
URL = "https://museum.example/history"
QUOTE = "Ada founded the museum in 1920."
ROW = dict(subject="Ada", relation="founded", value="1920", quote=QUOTE)


@pytest.fixture
def public(tmp_path):
    state = eval_integrity.Integrity("test-public")
    policy = state.privacy
    policy.public = policy.research = True
    policy.allowed = frozenset({"web.search", "web.fetch"})
    policy.bind(tmp_path, {"config_patch": {}, "tools_patch": {}})
    token = eval_integrity.ACTIVE.set(state)
    try:
        yield policy
    finally:
        eval_integrity.ACTIVE.reset(token)


def test_reader_output_is_untrusted():
    discovery = Discovery(QUESTION, {"web.fetch"})
    rows = [{**ROW, "subject": "Una"}, {**ROW, "value": "1930"}, {**ROW, "quote": "Invented passage"},
            ROW, ROW]
    output = "bad line\n" + json.dumps(rows) + "\n" + json.dumps({**ROW, "relation": "opened"})
    selected = claims(output, QUOTE, URL, discovery, 1)
    assert len(selected) == 1 and selected[0].quote == QUOTE
    assert claims("[]", QUOTE, URL, discovery, 1) == []


def test_independence_and_disagreements():
    first = Claim("Ada", "founded", "1920", QUOTE, URL, (0,))
    copy = replace(first, url="https://other.example/mirror")
    same = replace(first, url="https://shop.museum.example/about", quote="The opening was in 1920.")
    second = replace(first, url="https://records.edu/people", quote="The archives show Ada started it in 1920.")
    dispute = replace(first, value="1921", quote="Ada founded it in 1921.", url="https://library.example/1")
    ranked = rank([first, same, copy, second, dispute], {0})
    assert len(ranked) == 2 and ranked[0][2] == 2
    assert all(t[3] for t in ranked)
    assert candidates(ranked)[0]["possible_conflicts"] == 1
    note = json.loads(digest([first, dispute], Discovery(QUESTION, {"web.fetch"}), 4, 1800))
    assert {f["value"] for f in note["evidence"]} == {"1920", "1921"}


def test_leading_sources_share_the_budget():
    discovery = Discovery(QUESTION, {"web.fetch"})
    rows = [Claim(label, "passage", QUOTE, QUOTE * 20, f"https://{label}.example/article", (0,))
            for label in ("Ada", "Betty", "Carol")]
    text = digest(rows, discovery, 5, 1800)
    assert len(text.encode()) <= 1800
    assert len(json.loads(text)["evidence"]) == 3
    settings = limits({"reader_input": -1, "reader_parallel": "bad", "reader_total": 100000})
    assert (settings["input"], settings["parallel"], settings["total"]) == (1024, 3, 64)
    page, messages = reader_request(QUESTION, "中文" * 5000, settings)
    assert page and sum(len(m["content"].encode()) for m in messages) < 1024


def test_reservations_shared_per_case(public):
    pool = Readers("facts", QUESTION, limits({"reader_per_search": 1, "reader_total": 2}))
    def search(*urls):
        return {"name": "web.search", "result": ToolResult("ok", [{"url": u} for u in urls])}
    plan = search("file:///secret", URL + "?q=echo", "https://user:secret@example.com",
                  URL + "#section", URL + "2", URL + "3")
    assert not pool.reserve([{**plan, "blocked": True}])
    assert pool.reserve([plan]) == [URL]
    assert pool.reserve([plan]) == [URL + "2"]
    assert not pool.reserve([plan])
    assert not Readers("facts", QUESTION, limits({})).seen


def test_private_or_cloud_runs_cannot_enable_pool(public, monkeypatch):
    notes = SimpleNamespace(readers=None)
    ctx = SimpleNamespace(config={"eval": {"public_readers": "facts"}})
    rs = SimpleNamespace(tools_schema=[{"function": {"name": "web.fetch"}}])
    monkeypatch.setattr(type(public), "confined", lambda self, ctx: True)
    install(notes, rs, ctx, "remote", QUESTION)
    assert notes.readers is None
    public.first = "private"
    install(notes, rs, ctx, "local-orchestrator", QUESTION)
    assert notes.readers is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "passages", "facts"])
async def test_real_dispatch_and_context(monkeypatch, public, mode):
    search, fetch = WebSearch(), WebFetch()
    hits = [{"url": URL, "title": "Museum founders", "snippet": "Artist Ada founded this museum."}]
    monkeypatch.setattr(search, "execute", AsyncMock(return_value=ToolResult("ok", hits)))
    monkeypatch.setattr(fetch, "execute", AsyncMock(return_value=ToolResult(
        "ok", {"url": URL, "content": QUOTE + "\n" + ("long introduction " * 500) + "RAW_PAGE_END"})))
    rt, _ = _runtime(_Registry([], real={"web.fetch": fetch, "web.search": search}), [])
    rt.config["eval"] = {"public_readers": mode}
    brain, readers, events = [], [], []
    async def model(messages, tools_schema, model=None, think=True, sampling=None):
        if messages[0]["content"].startswith("Extract relevant facts"):
            assert not tools_schema and not think and sampling["disable_fallbacks"]
            assert sampling["max_tokens"] == 384 and len(messages) == 2
            readers.append(messages)
            return {"message": _final(json.dumps(ROW)), "served_model": model,
                    "usage": {"prompt_tokens": 500, "completion_tokens": 70}}
        brain.append(messages)
        msg = _tc("web.search", '{"query":"museum founded 1920 artist"}') if len(brain) == 1 else _final("Ada")
        return {"message": msg, "usage": {}}
    rt._model_turn = model
    async def event(envelope):
        if envelope["type"] == "source_reader":
            events.append(envelope["data"])
    out = await rt.run(QUESTION, owner="_eval", work_root=str(public.root), on_event=event)
    assert out["status"] == "ok", out
    assert len(readers) == int(mode == "facts")
    if mode != "off":
        assert fetch.execute.await_count == 1
        assert events and events[0]["automated"] and events[0]["facts"]
        assert "RAW_PAGE_END" not in str(brain)
        assert any(QUOTE in m["content"] for m in brain[1] if m["role"] == "tool")
        assert out["tools_used"].count("web.fetch") == 1
    if mode == "facts":
        assert out["budget"]["tokens"]["completion"] == 70


@pytest.mark.asyncio
async def test_frozen_replay_cannot_fetch_missing_urls(public, monkeypatch):
    monkeypatch.setattr(type(public), "confined", lambda self, ctx: True)
    tree = Frozen({}, "museum", [{"url": URL}], {}, False)
    tree.sent = True
    tool = SimpleNamespace(execute=AsyncMock())
    ctx = SimpleNamespace(private_taint=False, run_depth=0)
    await tree.execute("web.search", tool, {"query": "museum"}, ctx)
    for u in [URL, URL + "2"]:
        assert (await tree.execute("web.fetch", tool, {"url": u}, ctx)).status == "error"
    tool.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_pool_limits_calls_and_latches_privacy(public, monkeypatch):
    from runtime.budget import Budget

    pool = public.board.readers = Readers("facts", QUESTION, limits({"reader_parallel": 2}))
    monkeypatch.setattr(type(public), "confined", lambda self, ctx: True)
    rs = SimpleNamespace(private_taint=set(), budget=Budget(0, 0, 0, 0))
    ctx = SimpleNamespace(private_taint=False)
    current = peak = 0
    async def turn(messages, tools, **kwargs):
        nonlocal current, peak
        current += 1
        peak = max(peak, current)
        await asyncio.sleep(0)
        current -= 1
        return {"message": _final(json.dumps(ROW)), "served_model": "local-orchestrator",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
    rt = SimpleNamespace(_model_turn=turn, cost_table={})
    def plan(i):
        return {"name": "web.fetch", "args": {"url": URL + str(i)},
                "result": ToolResult("ok", {"url": URL + str(i), "content": QUOTE})}
    async def read(i):
        return await pool.collect(rt, rs, ctx, "local-orchestrator", [plan(i)], AsyncMock(), AsyncMock())
    await asyncio.gather(*(read(i) for i in range(6)))
    assert peak == 2 and len(pool.rows) == 6
    assert rs.budget.tokens_completion == 30
    public.first = "private"
    await read(6)
    assert len(pool.rows) == 6 and rs.budget.tokens_completion == 30
    assert pool.annotate([{"role": "tool", "content": "ok"}], rs)[0]["content"] == "ok"


def test_scoring_counts_read_urls_and_all_inference():
    import sqlite3

    from scripts.score_source_readers import measure

    row = dict(stage="live", case="example", mode="facts", status="ok", exact=True, seconds=1,
               claims=3, trace="test", answer="Ada")
    inference = dict(model="local-orchestrator", served_model="local-orchestrator",
                     usage={"prompt_tokens": 500, "completion_tokens": 5})
    page = {"tool": "web.fetch", "status": "ok", "args": {"url": URL}}
    search = {"tool": "web.search", "status": "ok",
              "result_preview": json.dumps({"result": [{"url": URL, "title": "Artist Ada"}]})}
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, ts REAL DEFAULT 0, run_id TEXT, kind TEXT, payload_json TEXT)")
        for kind, data in [("model_turn", inference), ("source_reader", inference),
                           ("tool_result", search), ("tool_result", page), ("tool_result", page)]:
            db.execute("INSERT INTO events(run_id,kind,payload_json) VALUES('test',?,?)",
                       (kind, json.dumps(data)))
        stats = measure(db, row, {"ada"})
        assert stats["labelled_urls"] == stats["labelled_read"] == stats["unique_reads"] == 1
        assert stats["total_tokens"] == 1010 and stats["brain_peak"] == 500
    finally:
        db.close()


def test_timing_includes_reader_wait_without_double_counting():
    from scripts.score_source_readers import timing

    web = {"tool": "web.fetch"}
    events = [(0, "model_start", {}), (2, "model_turn", {}), (2, "cost", {}),
              (6, "tool_result", web), (6, "tool_result", web),
              (11, "cost", {}), (11, "source_reader", {}), (11, "source_reader", {})]
    assert timing(events) == {"web_s": 4, "inspect_s": 5, "brain_s": 2}


def test_primary_title_needs_page_confirmation_and_document_type():
    from runtime.research_facts import document_title

    question = "Find the title of a report on electric railway safety."
    planner = Discovery(question, {"web.search"})
    title = "Protecting the Railways"
    text = f"[Page 1] Annual safety REPORT {title} National Rail Board 1954"
    item = document_title(title + " - National Rail Board", text, URL, planner)
    assert item and item.subject == title and item.quote in text
    assert not document_title("A Different Document", text, URL, planner)
    assert not document_title(title, text.replace("REPORT", "article"), URL, planner)
    assert not document_title(title, text, URL, Discovery("Find a landmark.", {"web.fetch"}))
    noisy = [Claim(name, "passage", name, f"{name} on electric railway safety", f"https://{name}.edu",
                   (0, 1, 2)) for name in ("Allen", "Barnes", "Cornish", "Dover")]
    note = json.loads(digest(noisy + [item], planner, 12, 1894))
    assert note["evidence"][0]["value"] == title


def test_reader_does_not_inherit_parent_answer_format():
    from plugins.benchlab.importer import BROWSECOMP_SUFFIX

    page, messages = reader_request(QUESTION + "\n\n" + BROWSECOMP_SUFFIX, QUOTE, limits({}))
    assert page == QUOTE
    assert "FINAL ANSWER" not in messages[1]["content"]
    assert "Return JSON lines" in messages[1]["content"].split(QUOTE)[-1]
    output = "```json\n" + json.dumps([ROW], indent=2) + "\n```"
    assert len(claims(output, QUOTE, URL, Discovery(QUESTION, {"web.fetch"}), 3)) == 1


def test_candidates_preserve_independent_sources_clues_and_order_invariance():
    c1 = Claim("Ada", "founded", "1920", "Ada founded the museum in 1920.", "https://alpha.example/a", (0,))
    c2 = Claim("Ada", "founded", "1920", "Local archives confirm the 1920 opening by Ada.", "https://beta.edu/b", (1,))
    for pair in ([c1, c2], [c2, c1]):
        ranked = rank(pair, {0, 1})
        assert len(ranked) == 1 and ranked[0][2] == 2
        cand = candidates(ranked)[0]
        assert cand["sources"] == 2
        assert cand["mentions"] == [1, 2]


def test_opposite_signed_claims_conflict_in_both_orders():
    neg = Claim("Probe", "temperature", "-10", "Recorded temperature was -10 degrees.", "https://alpha.example/1", (0,))
    pos = Claim("Probe", "temperature", "10", "Another log lists temperature as 10 degrees.", "https://beta.example/2", (0,))
    discovery = Discovery("What was the probe temperature?", {"web.fetch"})
    for pair in ([neg, pos], [pos, neg]):
        ranked = rank(pair, {0})
        assert len(ranked) == 2
        assert all(entry[3] for entry in ranked)
        cand = candidates(ranked)[0]
        assert cand["possible_conflicts"] == 1
        note = json.loads(digest(pair, discovery, 4, 1800))
        vals = {e["value"] for e in note["evidence"]}
        assert vals == {"-10", "10"}
        assert all(e.get("possible_conflict") for e in note["evidence"])


def test_reader_summary_preserves_explicit_no_match_after_earlier_inspection():
    from runtime.loop import _model_tool_text

    ok_plan = {
        "name": "web.fetch", "summarize": True,
        "result": ToolResult("ok", {"url": URL, "content": QUOTE, "original_length": 500}),
    }
    ok_msg = json.loads(_model_tool_text(ok_plan))
    assert ok_msg["inspection"] == "see evidence"

    miss_plan = {
        "name": "web.fetch", "summarize": True,
        "result": ToolResult("ok", {
            "url": URL, "find": "nonexistent", "matches": 0,
            "content": "No matches for 'nonexistent' in page (500 chars).",
            "original_length": 500, "sections": [{"offset": 0, "heading": "History"}],
        }),
    }
    miss_msg = json.loads(_model_tool_text(miss_plan))
    assert miss_msg["inspection"] == "no matches"
    assert miss_msg["find"] == "nonexistent" and miss_msg["matches"] == 0
    assert miss_msg["sections"] == [{"offset": 0, "heading": "History"}]

    thin_plan = {
        "name": "web.fetch", "summarize": True,
        "result": ToolResult("ok", {"url": URL, "content": "tiny", "thin": True, "hint": "Thin page."}),
    }
    thin_msg = json.loads(_model_tool_text(thin_plan))
    assert thin_msg["inspection"] == "thin page skipped" and thin_msg["thin"] is True


@pytest.mark.asyncio
async def test_frozen_replay_marks_out_of_coverage_queries_indeterminate(public, monkeypatch):
    monkeypatch.setattr(type(public), "confined", lambda self, ctx: True)
    # Page had 30,000 chars originally, but fixture only captured first 5,000 chars.
    pages = {
        URL: {
            "url": URL, "via": "html",
            "content": "Opening text " + ("filler " * 700),
            "original_length": 30000, "captured_chars": 4913, "complete": False,
            "truncated": True, "hint": "stale hint from original capture",
        }
    }
    tree = Frozen({}, "museum", [{"url": URL}], pages, False)
    tree.sent = True
    tool = SimpleNamespace(execute=AsyncMock())
    ctx = SimpleNamespace(private_taint=False, run_depth=0)
    await tree.execute("web.search", tool, {"query": "museum"}, ctx)

    # Term absent from prefix is indeterminate, not clean negative evidence
    miss = await tree.execute("web.fetch", tool, {"url": URL, "find": "late_term", "max_chars": 600}, ctx)
    assert miss.status == "ok"
    assert miss.result["matches"] == 0
    assert miss.result["indeterminate"] is True
    assert miss.result["truncated"] is True
    assert "indeterminate" in miss.result["content"].lower()

    # Slice beyond captured coverage returns error (not ok with empty body)
    beyond = await tree.execute("web.fetch", tool, {"url": URL, "offset": 10000, "max_chars": 1000}, ctx)
    assert beyond.status == "error" and "Indeterminate" in beyond.error

    # Slice inside captured prefix honors max_chars and recomputes offset/hint
    mid = await tree.execute("web.fetch", tool, {"url": URL, "offset": 100, "max_chars": 500}, ctx)
    assert mid.status == "ok" and len(mid.result["content"]) == 500
    assert mid.result["offset"] == 100
    assert mid.result["hint"] == "Continue at offset=600"


def test_scoring_parity_recomputes_from_full_answer_and_versions_metric():
    import sqlite3

    from runtime.eval_cases import EvalCase
    from runtime.eval_matching import MATCHER_VERSION
    from scripts.score_source_readers import measure

    long_preamble = "Reasoning details " * 20
    full_range = long_preamble + "\nFINAL ANSWER: 1988-1996\nSupporting note."
    row = dict(stage="live", case="bc-0001", mode="facts", status="ok", exact=False,
               seconds=1.2, claims=2, trace="t1", answer=full_range[:200], full_answer=full_range)
    case = EvalCase(id="bc-0001", name="bc-0001", turns=["q"], tags=["browsecomp"],
                    expect={"answer_exact_any": ["1988-96"]}, judge_rubric="r")
    inference = dict(model="local-orchestrator", served_model="local-orchestrator",
                     usage={"prompt_tokens": 100, "completion_tokens": 20})
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, ts REAL DEFAULT 0, run_id TEXT, kind TEXT, payload_json TEXT)")
        db.execute("INSERT INTO events(run_id,kind,payload_json) VALUES('t1','model_turn',?)",
                   (json.dumps(inference),))
        scored = measure(db, row, {"1988 96"}, case=case)
        assert scored["exact"] is True
        assert scored["literal_exact"] is False
        assert scored["exact_matcher_version"] == MATCHER_VERSION

        # Leading article case
        art_case = EvalCase(id="bc-art", name="bc-art", turns=["q"], tags=["browsecomp"],
                            expect={"answer_exact_any": ["The Glass Monument"]}, judge_rubric="r")
        art_row = dict(row, case="bc-art", answer="Glass Monument", full_answer="FINAL ANSWER: Glass Monument")
        art_scored = measure(db, art_row, {"the glass monument"}, case=art_case)
        assert art_scored["exact"] is True
        assert art_scored["literal_exact"] is False
    finally:
        db.close()
