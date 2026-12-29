"""Offline research controls, independent of the installed search service."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from runtime import eval_privacy
from runtime.research import ResearchNotes, worker_task
from runtime.run_tree import RunTree, SearchControl, needs_search
from runtime.tool_base import ToolContext, ToolResult
from tools.web.quality import retrieval_error
from tools.web.search_fetch import WebSearch


def _case(public=False, tags=(), **kwargs):
    return SimpleNamespace(public_digest="verified" if public else None, tags=tags, **kwargs)


def test_search_scope():
    assert needs_search(_case(public=True))
    assert needs_search(_case(tags=["browsecomp"]))
    assert needs_search(_case(expect={"must_use_tools": ["web.search"]}))
    assert needs_search(_case(requires_tools=["web.search"]))
    assert not needs_search(_case(tags=["research"], project={"files": ["evidence"]}))
    assert not needs_search(_case(expect={"must_not_use_tools": ["web.search"]}))


@pytest.mark.asyncio
async def test_controls_keep_public_and_ordinary_results_separate(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    seen = []

    async def probe(self, args, ctx):
        seen.append((args["query"], ctx.config["tools"]["web"]))
        return ToolResult("ok", [{"url": "https://docs.python.org/"}] if len(seen) == 1 else [])

    monkeypatch.setattr(WebSearch, "execute", probe)
    config = {"tools": {"web": {"browser_search": True}}}
    control = SearchControl(config, 5)
    assert not await control.skip(_case(tags=["research"]))
    assert await control.skip(_case(public=True))
    assert not await control.skip(_case(tags=["research"]))
    assert len(seen) == 3 and not seen[1][1]["tavily_enabled"] and not seen[1][1]["browser_search"]
    assert config["tools"]["web"] == {"browser_search": True}
    assert not await SearchControl(config, 0).skip(_case(public=True))


@pytest.mark.asyncio
async def test_search_fallback_only_after_miss(monkeypatch):
    hit = [{"title": "Documentation", "url": "https://docs.python.org/"}]
    searx = AsyncMock(side_effect=[[], hit, hit])
    monkeypatch.setattr(WebSearch, "_search_searxng", searx)
    cfg = {"search_endpoint": "http://local/search", "searxng_fallback_engines": "bing,yahoo"}
    ctx = ToolContext("test", {"tools": {"web": cfg}}, None)
    for _ in range(2):
        out = await WebSearch().execute({"query": "docs"}, ctx)
        assert out.result == hit
    assert [c.kwargs for c in searx.await_args_list] == [{}, {"engines": "bing,yahoo"}, {}]


@pytest.mark.parametrize("response", [
    {"status_code": 403}, {"body": "  "}, {"content": "No results found"},
    {"body": '<html><form id="challenge-form">'}, {"body": "<title>Access Denied</title>"},
    {"json": {"results": []}}, {"json": {"query": {"search": []}}},
])
@pytest.mark.asyncio
async def test_bad_research_reads_are_errors_and_trigger_cooldown(monkeypatch, response):
    monkeypatch.setattr(eval_privacy, "active_research", lambda: True)
    tree = RunTree({"loop_guard": {"research_failures": 1}})
    tool = SimpleNamespace(execute=AsyncMock(return_value=ToolResult("ok", response)))
    args = {"url": "https://example.org/search?q=x"}
    assert (await tree.execute("web.request", tool, args, None)).status == "error"
    assert "paused" in (await tree.execute("web.request", tool, args, None)).error
    assert tool.execute.await_count == 1


def test_real_article_is_not_a_challenge():
    assert not retrieval_error("https://example.org/article", {"content": "How CAPTCHA works"})
    assert not retrieval_error("https://example.org/article", {"content": "No results found in trials"})


def _read(host, text, private=False):
    data = {"url": f"https://{host}/story", "content": text}
    return dict(name="web.fetch", args={"url": data["url"]},
                result=ToolResult("ok", data, private=private))


def test_evidence_keeps_conflicts_and_repeat_count_outside_compaction():
    notes = ResearchNotes("When was the station manager employed?")
    a = _read("first.example", "Station manager employed from 1991 to 1994.")
    b = _read("other.example", "Station manager employed in 1986.")
    notes.observe([a, b, a, _read("hidden.example", "private data", True)])
    notes.observe([_read(f"{n}.example", "unrelated material") for n in range(20)])
    result = notes.snapshot()
    assert len(notes.sources) == 12 and len(result["sources"]) <= 6
    assert result["possible_date_conflicts"] == [[1, 2]]
    assert result["sources"][0]["reads"] == 2
    assert "hidden" not in str(result)
    messages = [{"role": "tool", "content": "compacted"}, {"role": "user", "content": "verify"}]
    rendered = notes._annotate(messages)
    assert "1991" in rendered[0]["content"] and "1986" in rendered[0]["content"]
    assert messages[0]["content"] == "compacted" and rendered[1] == messages[1]


def test_recovery_requires_fresh_evidence_and_is_bounded():
    state = SimpleNamespace(think_off_run=True, think_off_next=False, wrap_up=False)
    notes = ResearchNotes("date")
    sampling = {"max_tokens": 8192, "temperature": 0.2}
    assert not notes.prepare(state, [], True, sampling)[1]
    notes.observe([_read("source.example", "date 1996")])
    assert not notes.prepare(state, [], False, sampling)[1]
    notes.observe([_read("new.example", "date 1986")])
    _, recover, params = notes.prepare(state, [], True, sampling)
    assert recover and params == {"max_tokens": 2048, "temperature": 0.2}
    assert sampling["max_tokens"] == 8192
    notes.observe([_read("two.example", "date 1980")])
    assert not notes.prepare(state, [], True, sampling)[1]


def test_worker_strategies_are_case_local_and_leave_extractors_alone():
    p = eval_privacy.Privacy(research=True)
    assignment = "Find the record."
    for name, tools in [("extractor", ["web.fetch"]), ("solver", ["fs.read"])]:
        assert worker_task(assignment, p, name, tools) == assignment
    prompts = [worker_task(assignment, p, "research", ["web.search"]) for _ in range(3)]
    assert len(set(prompts)) == 3 and all(s.startswith(assignment) for s in prompts)
    assert worker_task(assignment, None, "research", ["web.search"]) == assignment


@pytest.mark.asyncio
async def test_suite_skips_only_web_work_when_probe_fails(tmp_path, monkeypatch):
    from runtime import eval_runner
    from runtime.eval_store import EvalStore
    from tests.test_eval_harness import _case as case
    from tests.test_eval_harness import _FakeRuntime

    runtime = _FakeRuntime(["offline"])
    runtime.config["eval"].pop("search_control_interval")
    monkeypatch.setattr(SearchControl, "probe", AsyncMock(return_value=False))
    store = EvalStore(tmp_path / "eval.db")
    try:
        summary = await eval_runner.run_suite(runtime, [
            case(id="network", judge=False), case(id="offline", judge=False, expect={})], store)
        assert summary["ran"] == 1 and summary["results"][0]["skipped"]
        assert [row["test_id"] for row in store.results()] == ["offline"]
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery_caps,exhaust", [(True, False), (False, False), (True, True)])
async def test_recovery_in_real_loop(monkeypatch, recovery_caps, exhaust):
    from runtime import eval_integrity
    from runtime.tool_base import Tool
    from tests.test_loop_regressions import _final, _Registry, _runtime, _tc

    fetched = []

    class Page(Tool):
        name = "web.fetch"
        description = "read"
        parameters = {"type": "object", "properties": {"url": {"type": "string"}}}

        async def execute(self, args, ctx):
            fetched.append(args["url"])
            return ToolResult("ok", {"url": args["url"], "content": "The record was issued in 1999."})

    rt, _ = _runtime(_Registry([], real={"web.fetch": Page()}), [])
    # These synthetic URLs differ only by a digit. Isolate the recovery cap.
    rt.config["loop_guard"] = {"near_dup_threshold": 0}
    p = eval_privacy.Privacy(research=True)
    monkeypatch.setattr(eval_privacy, "active_research", lambda: p)
    state = eval_integrity.Integrity("research")
    turns = []
    cap = {"message": _final(""), "finish_reason": "length", "usage": {"completion_tokens": 8192}}

    def fetch(n):
        return {"message": _tc("web.fetch", json.dumps({"url": f"https://example.org/{n}"})),
                "finish_reason": "tool_calls", "usage": {}}

    sequence = [cap, fetch(1), cap, fetch(2)]
    if recovery_caps:
        sequence.append({**cap, "usage": {"completion_tokens": 2048}})
    sequence.append(fetch(3))
    if exhaust:
        batch = fetch(4)
        batch["message"]["tool_calls"] = [
            dict(fetch(n)["message"]["tool_calls"][0], id=f"call{n}") for n in range(4, 10)]
        sequence.append(batch)
    sequence.append({"message": _final("done"), "usage": {}})

    async def model(messages, tools_schema, model=None, think=True, sampling=None):
        turns.append((think, sampling or {}, str(messages), bool(tools_schema)))
        return sequence.pop(0)

    rt._model_turn = model
    token = eval_integrity.ACTIVE.set(state)
    try:
        out = await rt.run("Research the date", think=True)
    finally:
        eval_integrity.ACTIVE.reset(token)
    assert out["answer"] == "done"
    assert [t[0] for t in turns] == [True, False, True, False, True, False] + [False] * (recovery_caps + exhaust)
    assert turns[5][3]
    if exhaust:
        assert sorted(fetched) == [f"https://example.org/{n}" for n in range(1, 8)]
        assert out["tools_used"].count("web.fetch (blocked)") == 2
        assert "4 direct tool calls left" in turns[6][2]
        assert not turns[-1][3] and "verification limit" in turns[-1][2]
        assert state.limits["tools_disabled_for_wrap_up"] == [8]
    else:
        assert out["tools_used"].count("web.fetch") == 3
        assert "tools_disabled_for_wrap_up" not in state.limits
    assert state.limits.get("direct_tool_recovery_started", []) == ([5] if recovery_caps else [])
    assert state.limits["bounded_thinking_recovery"] == [5]
    assert state.limits["completion_cutoff"] == ([1, 3, 5] if recovery_caps else [1, 3])
    assert turns[4][1]["max_tokens"] == 2048 and "Research notes" in turns[4][2]


def test_worker_reports_are_leads_never_primary_sources():
    notes = ResearchNotes("Who served?")
    payload = {"children": [{"answer": "verify this lead"},
                            {"answer": "sensitive", "private_tainted": True}]}
    notes.observe([dict(name="agent.fanout", args={}, result=ToolResult("ok", payload))])
    assert notes.snapshot()["unverified_worker_leads"] == ["verify this lead"]
    assert not notes.sources


def test_search_page_echoes_are_excluded_and_early_decade_is_flagged():
    notes = ResearchNotes("A historian was a school teacher. Which years did this historian teach?")
    a = _read("one.example", "Historian and school teacher. " + "Filler. " * 70
              + "The historian would teach in the early 90s.")
    b = _read("two.example", "The historian would teach from 1981 until 1983.")
    echo = _read("search.example", "Historian teach early 90s 1981 1983")
    echo["result"].result["url"] += "?q=historian"
    notes.observe([a, echo, b])
    assert len(notes.sources) == 2 and notes.snapshot()["possible_date_conflicts"] == [[1, 2]]


def test_public_search_engine_override_is_local_to_the_case(tmp_path):
    p = eval_privacy.Privacy(public=True)
    config = {"eval": {"public_search_fallback_engines": "test"},
              "tools": {"web": {"search_endpoint": "local"}}}
    sandbox = {"config_patch": {}, "tools_patch": {}}
    p.bind(tmp_path, sandbox, config)
    assert sandbox["tools_patch"]["web"]["searxng_fallback_engines"] == "test"
    assert "searxng_fallback_engines" not in config["tools"]["web"]
    assert not eval_privacy.public_web_config({})["searxng_fallback_engines"]


@pytest.mark.parametrize(("answer", "expected", "matches"), [
    ("1988 to 1996", "1988-96", True),
    ("1988–1996", "1988-96", True),
    ("from 1988 to 1996.", "1988—96", True),
    ("1988-96", "1988 to 1996", True),
    ("1999-02", "1999 to 2002", False),
    ("2001-09", "2001 to 2009", False),
    ("1988-87", "1988 to 1987", False),
    ("1988 to 1995", "1988-96", False),
    ("1988 to 1996 or 1997", "1988-96", False),
    ("1988 to 1996", "1988-96 months", False),
])
def test_browsecomp_year_spans_are_complete_and_unambiguous(answer, expected, matches):
    from runtime.eval_cases import EvalCase
    from runtime.eval_runner import check_expectations
    case = EvalCase("public", "span", tags=["browsecomp"], expect={"answer_exact_any": [expected]})
    turns = [{"answer": f"Evidence.\nFINAL ANSWER: {answer}", "status": "ok", "tools": []}]
    assert (not check_expectations(case, turns)) == matches
    case.tags = ["gaia"]
    assert check_expectations(case, turns)


def test_review_counts_only_joint_terms_across_rounds():
    from runtime.research import CandidateReview
    review = CandidateReview({"already", "given"})

    def query(q):
        return {"name": "web.search", "args": {"query": q}, "result": ToolResult("ok", [])}

    for _ in range(6):
        assert not review.observe([query("alpha already"), query("beta given")], False)
    candidate = [query("alpha beta")]
    excluded = [
        {**candidate[0], "blocked": True},
        {**candidate[0], "result": ToolResult("error", None)},
        {**candidate[0], "result": ToolResult("ok", [], private=True)},
        {**candidate[0], "args": "invalid"},
    ]
    for _ in range(6):
        assert not review.observe(excluded, False)
    for _ in range(4):
        assert not review.observe(candidate, False)
    assert not review.observe([], True)
    for _ in range(2):
        assert not review.observe(candidate * 8, True)
    for _ in range(2):
        assert not review.observe(candidate * 8, False)
        note = review.observe(candidate, False)
        assert "second candidate" in note and "alpha" not in note
    assert not any(review.observe(candidate, False) for _ in range(10))


@pytest.mark.asyncio
async def test_judge_receives_actual_parent_limits_per_turn(tmp_path, monkeypatch):
    from runtime import eval_integrity, eval_runner
    from runtime.eval_store import EvalStore
    from tests.test_eval_harness import _case as case
    from tests.test_eval_harness import _FakeRuntime, _judge_ok

    class Limited(_FakeRuntime):
        async def run(self, message, **kwargs):
            state = eval_integrity.ACTIVE.get()
            if not self.calls:
                state.observe(0, "model_turn_capped", 7, {"think_off_run": True})
                state.observe(1, "model_turn_capped", 99, {})
                state.limit("tools_disabled_for_wrap_up", 8)
            return await super().run(message, **kwargs)

    prompts = []

    async def judge(cfg, alias, messages, **kwargs):
        prompts.append(messages[1]["content"])
        return await _judge_ok(cfg, alias, messages, **kwargs)

    monkeypatch.setattr(eval_runner, "_model_text", judge)
    store = EvalStore(tmp_path / "eval.db")
    try:
        await eval_runner.run_case(Limited(["a", "b"]), case(turns=["one", "two"]), store)
    finally:
        store.close()
    assert prompts[0].count("HARNESS LIMITS") == 1
    assert '"tools_disabled_for_wrap_up": [8]' in prompts[0]
    assert '"completion_cutoff": [7]' in prompts[0]
    assert prompts[0].index("HARNESS LIMITS") < prompts[0].index("--- turn 2")


@pytest.mark.asyncio
async def test_recovery_blocks_workers_and_charges_refused_attempts():
    from runtime.dispatch_guards import ResearchRecoveryGate

    rs = SimpleNamespace(recovery_calls_left=5, wrap_up=False)
    gate = ResearchRecoveryGate(None)
    schemas = [{"function": {"name": name}} for name in ["web.fetch", *gate.workers]]
    assert gate.schemas(schemas, rs) == schemas[:1]
    for name in ("agent.spawn", "agent.fanout", "specialist.delegate", "code.delegate"):
        plan = {"name": name}
        assert await gate.check(plan, rs)
        assert "direct verification" in plan["result"].error
    assert rs.recovery_calls_left == 1 and not rs.wrap_up
    assert not await gate.check({"name": "web.fetch"}, rs)
    assert rs.wrap_up and rs.recovery_calls_left == 0
    assert await gate.check({"name": "web.fetch"}, rs)
    rs.recovery_calls_left = None
    assert gate.schemas(schemas, rs) == schemas
    assert not await gate.check({"name": "agent.spawn"}, rs)


def test_original_question_and_independent_verification():
    policy = eval_privacy.Privacy(research=True, public=True, question="Which person wrote the introduction?")
    prompt = worker_task("Verify Alice wrote the report", policy, "verifier", ["web.fetch"])
    assert policy.question in prompt and "Verify independently" in prompt
    assert "unverified" in prompt and "competing match" in prompt
    assert policy.question not in worker_task("extract", policy, "extractor", ["web.fetch"])


def test_competing_worker_claims_survive_compaction_as_untrusted_data():
    notes = ResearchNotes("Find the designer")
    children = [
        {"answer": "Alice | employer | contradicted | https://example.org/a HTTP 999", "research_dir": "worker-a"},
        {"answer": "Bob | report | confirmed | https://example.org/report cover", "research_dir": "worker-b"},
        {"answer": "Secret | report | confirmed | https://example.org", "private_tainted": True},
    ]
    plan = dict(name="agent.fanout", args={}, result=ToolResult("ok", {"children": children}))
    assert "Compare the candidates" in notes.observe([plan])
    assert not notes.observe([plan])
    for i in range(10):
        children[:] = [{"answer": f"Bob | clue {i} | unverified | unavailable"}]
        notes.observe([plan])
    assert not notes.sources
    comparison = notes.snapshot()["unverified_worker_claims"]
    assert "report" in comparison[0]["unchecked"]
    assert "employer" in comparison[1]["unchecked"]
    rows = [item["claims"] for item in comparison]
    assert len(rows) == 2 and rows[0][0]["reported"] == "unverified"
    messages = [{"role": "tool", "content": "more recent result"}]
    annotated, _, _ = notes.prepare(SimpleNamespace(think_off_run=False), messages, False, {})
    assert "worker-a" in annotated[0]["content"] and "Secret" not in str(annotated)
    assert messages[0]["content"] == "more recent result"
    assert len(rows[1]) <= 4 and rows[1][0]["reported"] == "confirmed"


@pytest.mark.asyncio
async def test_irrelevant_success_retries_allowed_engines_and_labels_hits(monkeypatch):
    cfg = {**eval_privacy.public_web_config({"eval": {"public_search_fallback_engines": "bing"}}),
           "search_endpoint": "http://local/search"}
    junk = {"title": "Crypto blockchain", "url": "https://bad.example"}
    lead = {"title": "Wembley football club", "snippet": "1972 final", "url": "https://lead.example"}
    searx = AsyncMock(side_effect=[[junk], [junk, lead]])
    monkeypatch.setattr(WebSearch, "_search_searxng", searx)
    ctx = ToolContext("test", {"tools": {"web": cfg}}, None)
    out = await WebSearch().execute({"query": "football club Wembley final 1972"}, ctx)
    assert out.result == [{**lead, "backend": "searxng fallback", "matched_terms": 5}]
    assert searx.await_args.kwargs == {"engines": "bing"}
    assert "backend" not in lead


@pytest.mark.asyncio
async def test_public_irrelevant_search_exhaustion_stays_isolated(monkeypatch):
    cfg = {**eval_privacy.public_web_config(), "search_endpoint": "http://local/search"}
    for method in ("_search_searxng", "_search_ddg"):
        monkeypatch.setattr(WebSearch, method, AsyncMock(return_value=[{"title": "poker"}]))
    browser, paid = AsyncMock(), AsyncMock()
    monkeypatch.setattr(WebSearch, "_search_browser", browser)
    monkeypatch.setattr(WebSearch, "_search_tavily", paid)
    ctx = ToolContext("test", {"tools": {"web": cfg}}, None)
    out = await WebSearch().execute({"query": "historic museum"}, ctx)
    assert out.status == "error" and "no relevant results" in out.error
    browser.assert_not_called()
    paid.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", [False, True])
async def test_research_worker_needs_a_read_and_thinks_only_after_evidence(monkeypatch, lookup):
    from tests.test_loop_regressions import _final, _Registry, _runtime, _tc

    page = eval_privacy.implementations()["web.fetch"]()
    monkeypatch.setattr(page, "execute", AsyncMock(return_value=ToolResult(
        "ok", {"url": "https://example.org/story", "content": "Museum founded in 2005."})))
    rt, _ = _runtime(_Registry([], real={"web.fetch": page}), [])
    monkeypatch.setattr(eval_privacy, "active_research", lambda: eval_privacy.Privacy(research=True))
    turns = []
    answers = [_final("Searches completed from memory")]
    if lookup:
        answers.append(_tc("web.fetch", '{"url":"https://example.org/story"}'))
    answers.append(_final("Museum founded in 2005."))

    async def model(messages, tools_schema, model=None, think=True, sampling=None):
        turns.append((think, sampling or {}))
        return {"message": answers.pop(0), "usage": {}}

    rt._model_turn = model
    out = await rt.run("Find the museum", depth=1, tools=["web.fetch"], think=True)
    assert [t[0] for t in turns] == ([False, False, True] if lookup else [False, False])
    if lookup:
        assert out["status"] == "ok" and turns[-1][1]["max_tokens"] == 2048
    else:
        assert out["status"] == "unverified" and "2005" not in out["answer"]


def test_disputed_claims_survive_gaps_and_cannot_silently_win():
    notes = ResearchNotes("Who founded the museum?")
    notes.evidence.add("| **Alice Smith** | birth | contradicted | https://example.org/bio born 1979 |", "a")
    for i in range(10):
        notes.evidence.add(f"Alice Smith | clue {i} | unverified | unknown", "b")
    rows = notes.snapshot()["unverified_worker_claims"][0]
    assert rows["conflicts"] == ["birth"] and rows["unverified"]
    rs = SimpleNamespace(status="ok", final_answer="FINAL ANSWER: Alice Smith", wrap_up=False)
    assert notes.retry(rs, rs.final_answer)
    assert not notes.retry(rs, rs.final_answer)
    assert not notes.issue("FINAL ANSWER: Bob Smith")
    notes.finish(rs)
    assert rs.status == "unverified" and "Alice Smith" not in rs.final_answer


def test_explicit_self_contradiction_survives_a_bare_retry():
    notes = ResearchNotes("Find the player")
    rs = SimpleNamespace(wrap_up=False)
    assert notes.retry(rs, "A Player's birth year doesn't match the clue.\nFINAL ANSWER: A Player")
    assert notes.issue("FINAL ANSWER: A Player")
    assert not notes.issue("A Player contradicts the clue.\nFINAL ANSWER: B Player")
    notes.observe([_read("record.example", "A Player was born in 1982.")])
    assert not notes.issue("Birth year corrected to 1982 per https://record.example/story\nFINAL ANSWER: A Player")


def test_generated_search_pages_cannot_outrank_articles_or_supply_contradictions():
    from tools.web.search_fetch import _research_results
    rows = [{"title": "football club Wembley final", "url": url} for url in (
        "https://example.org/crossword-solver/football-club",
        "https://uk.linkedin.com/jobs/football-club-jobs", "https://example.org/search?q=football")]
    page = {"title": "Wembley final", "url": "https://example.org/news"}
    assert [hit["url"] for hit in _research_results(
        "football club Wembley final", [*rows, page], "test")] == [page["url"]]
    notes = ResearchNotes("Which club?")
    notes.evidence.add("Club | final | contradicted | https://example.org/search?q=football", "")
    assert not notes.issue("FINAL ANSWER: Club")


@pytest.mark.asyncio
async def test_relevance_miss_does_not_trip_shared_search_breaker(monkeypatch):
    tree = RunTree({"loop_guard": {"research_failures": 1}})
    ctx = ToolContext("test", {"tools": {"web": eval_privacy.public_web_config()}}, None)
    ddg = AsyncMock(side_effect=[[{"title": "wrong"}], [{"title": "museum"}]])
    monkeypatch.setattr(WebSearch, "_search_ddg", ddg)
    assert (await tree.execute("web.search", WebSearch(), {"query": "school"}, ctx)).status == "error"
    assert (await tree.execute("web.search", WebSearch(), {"query": "museum"}, ctx)).status == "ok"


def test_compact_worker_table_preserves_continuation_clues_and_partial_conflicts():
    notes = ResearchNotes("Which show?")
    notes.evidence.add("""| **A Show** (CBS, 1995) | short run | confirmed | https://example.org/show |
| | cast | contradicted for one actor | https://example.org/actor |
| | date | contradicted | https://example.org/date |
| **Another Show** | channel | confirmed | https://example.org/news |""", "worker")
    first, other = notes.snapshot()["unverified_worker_claims"]
    assert first["unverified"] == ["cast"] and first["conflicts"] == ["date"]
    assert not other["conflicts"]
    assert notes.issue("FINAL ANSWER: A Show (CBS, 1995)")
    assert not notes.issue("FINAL ANSWER: Another Show")


def test_research_progress_requires_new_clue_evidence_even_in_mixed_turns():
    notes = ResearchNotes("When was the station manager employed?")
    rs = SimpleNamespace(private_taint=set(), stall_turns=5, stall_rung=2, stall_hard_stop=False)
    page = _read("one.example", "Station manager employed in 1986.")
    failure = dict(name="web.search", args={}, result=ToolResult("error", None))
    notes.observe([failure, page])
    assert notes.progress.reset_stall(rs)
    assert (rs.stall_turns, rs.stall_rung) == (0, 0)
    rs.stall_turns = 2
    notes.observe([page, _read("two.example", "Station manager employed in 1986."),
                   _read("three.example", "Copyright 2020"),
                   _read("four.example", "Station manager employed in 1999.", True),
                   {**_read("five.example", "Station manager employed elsewhere."), "repeat_ok": True}])
    assert not notes.progress.reset_stall(rs) and rs.stall_turns == 2
    note = notes.observe([_read("six.example", "Station manager employed in 1988.")])
    assert "same event" in note
    rs.private_taint.add(1)
    assert not notes.progress.reset_stall(rs)


def test_research_pivot_is_one_turn_and_preserves_restricted_tools():
    notes = ResearchNotes("Who managed the station?")
    notes.can_read = True
    hit = dict(name="web.search", args={"query": "station"},
               result=ToolResult("ok", [{"url": "https://example.org/news", "title": "Station"}]))
    tools = [{"function": {"name": name}} for name in ("web.fetch", "web.search")]
    for _ in range(2):
        assert not notes.observe([hit] * 3)
    assert "Open" in notes.observe([hit])
    assert notes.turn_tools(tools) == tools[:1]
    assert notes.turn_tools(tools) == tools
    notes.read_next = True
    assert notes.turn_tools(tools[1:]) == tools[1:]
    notes.read_next = True
    assert not notes.turn_tools([])


def test_failed_search_pivot_and_research_stall_messages():
    from runtime.turn_guards import _STALL_RUNGS, _research_stall
    notes = ResearchNotes("Which singer?")
    notes.can_read = True
    failure = dict(name="web.search", args={}, result=ToolResult("error", None))
    for _ in range(2):
        assert not notes.observe([failure])
    assert "Change direction" in notes.observe([failure])
    rs = SimpleNamespace(stall_rung=0, tools_schema=[{"function": {"name": "web.search"}}])
    assert "Search" in _research_stall(rs, True)
    rs.stall_rung = len(_STALL_RUNGS) - 1
    assert "Stop lookups" in _research_stall(rs, True)


def test_conflicts_reviewed_per_candidate_and_mention_alone_is_insufficient():
    notes = ResearchNotes("Which player won the championship?")
    rs = SimpleNamespace(wrap_up=False)
    for name in ("Alice Smith", "Bob Smith"):
        assert notes.retry(rs, f"{name} contradicts the clue.\nFINAL ANSWER: {name}")
    notes.observe([_read("mention.example", "Alice Smith likes cycling.")])
    assert notes.issue("See https://mention.example/story\nFINAL ANSWER: Alice Smith")


def test_reset_budget_requires_distinct_clues_and_caps_at_two():
    notes = ResearchNotes("Station manager employed, Caribbean immigrant, championship winner.\n"
                          "Research carefully using primary sources.")
    rs = SimpleNamespace(private_taint=set(), stall_turns=3, stall_rung=1, stall_hard_stop=False)
    for i, (text, allowed) in enumerate([
        ("Station and Caribbean championship in 1995.", False),
        ("Research carefully using primary sources 1989.", False),
        ("Station manager employed since 1996.", True),
        ("Another station manager employed since 2012.", False),
        ("Caribbean immigrant born in Cuba.", True),
        ("Championship winner from Texas.", False),
    ]):
        rs.stall_turns = 3
        notes.observe([_read(f"source{i}.example", text)])
        assert notes.progress.reset_stall(rs) is allowed
        assert rs.stall_turns == (0 if allowed else 3)
    assert notes.progress.resets == 2 and len(notes.progress.covered) == 3


def test_prior_candidate_data_survives_eviction_at_tool_trust_only():
    notes = ResearchNotes("Station manager, Caribbean immigrant?")
    notes.can_read = True
    notes.observe([_read("record.example", "Station manager Alice Smith")])
    hit = dict(name="web.search", args={"query": "test"},
               result=ToolResult("ok", [{"url": "https://other.example/",
                                         "title": "Caribbean immigrant Bob Jones"}]))
    for _ in range(3):
        hint = notes.observe([hit])
        assert "Bob Jones" not in hint and "Alice Smith" not in hint
    for i in range(14):
        notes.observe([_read(f"new{i}.example", "Caribbean immigrant born in 1999")])
    notes.unread.add([{"url": f"https://hit{i}.example/", "rerank_score": 1,
                       "title": "Caribbean immigrant station manager"} for i in range(5)])
    assert "https://other.example/" not in notes.unread.pending
    data = notes.snapshot()
    assert "Alice Smith" in str(data["prior_candidate_sources"])
    assert "Bob Jones" in str(data["prior_unverified_leads"])
    notes.unread.remove("https://other.example/")
    assert not notes.snapshot()["prior_unverified_leads"]
