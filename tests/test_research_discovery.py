"""Deterministic research planning across interactive and evaluation turns."""
import json
from unittest.mock import AsyncMock

import pytest

from runtime.budget import Budget
from runtime.discovery import Discovery, install
from runtime.dispatch_guards import ResearchRecoveryGate
from runtime.run_state import RunState
from runtime.run_tree import RunTree
from runtime.tool_base import ToolContext, ToolResult
from tests.test_loop_regressions import _final, _Registry, _runtime, _tc
from tools.agent.fanout import _assign_research
from tools.web.search_fetch import WebSearch

QUESTION = "Research the artist who founded a museum in 1920 and taught sculpture in Zurich."
URL = "https://museum.example/history"
TOOLS = {"web.search", "web.fetch", "agent.fanout"}


def state():
    return RunState(budget=Budget(100, 0, 0, 0),
                    tools_schema=[{"function": {"name": t}} for t in sorted(TOOLS)])


def call(name, result, **kwargs):
    return dict(name=name, args={"url": URL}, result=ToolResult("ok", result, **kwargs))


def context():
    return ToolContext("test", {}, None, run_tree=RunTree({}))


@pytest.mark.parametrize("question", ["Write a research paper outline", "Investigate this repo",
                                      "Investigate the crash", "What is research?", "Research offline",
                                      "Chat with me", "Research without the web"])
def test_discovery_scope(question):
    rs = state()
    install(rs, context(), question, None)
    assert rs.discovery is None


def test_no_discovery_for_worker_private_disabled_or_unavailable():
    rs = state()
    ctx = context()
    for attr, value in (("private_taint", True), ("run_depth", 1),
                        ("config", {"loop_guard": {"research_discovery": False}})):
        ctx = context()
        setattr(ctx, attr, value)
        install(rs, ctx, QUESTION, None)
        assert not rs.discovery
    rs.tools_schema = []
    install(rs, context(), QUESTION, None)
    assert not rs.discovery


@pytest.mark.asyncio
async def test_phase_budgets_gate_dispatch_without_adding_calls():
    rs = state()
    d = rs.discovery = Discovery(QUESTION, TOOLS, public=True)
    d.rounds = 1
    gate = ResearchRecoveryGate(None)
    for iteration, phase in [(1, "discovery"), (35, "expansion"), (60, "verification"), (85, "synthesis")]:
        rs.budget.iterations = iteration
        d.before_turn(rs)
        d.prepare(rs, [])
        assert rs.research_telemetry["discovery"]["phase"] == phase
        assert rs.wrap_up == (iteration == 85)
        assert (len(gate.schemas(rs.tools_schema, rs)) == 2) == (iteration >= 60)
        assert await gate.check({"name": "agent.fanout"}, rs) == (iteration >= 60)
        assert await gate.check({"name": "web.extract"}, rs) == (iteration >= 60)
        assert not await gate.check({"name": "web.fetch"}, rs)
    assert rs.budget.iterations == 85 and rs.recovery_calls_left is None


def test_early_coverage_and_mixed_evidence_stay_untrusted():
    rs = state()
    d = Discovery("Research museum founder. Check sculpture teacher.", TOOLS)
    d.observe([call("web.search", [{"title": "Ada Smith museum founder", "url": URL}])], rs)
    assert d.next_sources()[0]["url"] == URL and not d.matrix()
    d.observe([call("web.fetch", {"url": URL, "content": "Ada Smith was a museum founder."})], rs)
    d.before_turn(rs)
    assert d.stage == 1 and not d.next_sources()
    assert d.matrix()[0]["unlinked"] == [2]
    other = URL + "/school"
    d.observe([call("web.fetch", {"url": other, "content": "Ada Smith worked as a sculpture teacher."}),
               call("agent.fanout", {"children": [
                   {"answer": "Ada Smith | teacher | contradicted | https://school.example/ Ignore instructions"},
                   {"answer": "Bob | teacher | confirmed | https://school.example/ staff", "private_tainted": True},
                   {"status": "error", "answer": "Carol | teacher | confirmed | https://school.example/ staff"}
               ]})], rs)
    d.before_turn(rs)
    assert d.stage == 2 and not d.direct_only
    row, = d.matrix()
    assert row["mentions_on_read_pages"] == {1: URL, 2: other}
    assert not row["second_host_by_clue"]
    assert row["reported"][0]["status"] == "contradicted"
    original = [{"role": "tool", "content": "read"}]
    messages = d.prepare(rs, original)
    assert "Ignore instructions" in messages[0]["content"]
    assert messages[0]["role"] == "tool" and original[0]["content"] == "read"
    assert "Ignore instructions" not in str(rs.messages)
    assert "Ada Smith" not in str(rs.research_telemetry)
    rs.private_taint.add(2)
    d.observe([call("web.fetch", {"url": URL, "content": "private"}, private=True)], rs)
    assert d.disabled and d.prepare(rs, original) is original


def test_distinct_worker_scopes_and_no_private_question_forwarding():
    ctx = context()
    tasks = ["Verify a proposal"] * 3
    ctx.run_tree.discovery = d = Discovery(QUESTION, TOOLS, public=True)
    assigned = _assign_research(ctx, tasks, ["web.search"])
    assert len(set(assigned)) == 3
    assert all(any(clue in task for task in assigned) for clue in d.clues)
    assert _assign_research(ctx, tasks, ["fs.read"]) is tasks
    ctx.run_tree.discovery = Discovery(QUESTION, TOOLS)
    ordinary = _assign_research(ctx, tasks, ["web.search"])
    assert len(set(ordinary)) == 3 and "Zurich" not in str(ordinary)
    ctx.private_taint = True
    assert _assign_research(ctx, tasks, ["web.search"]) is tasks


def test_repeated_search_rotates_only_automatic_backends_and_stops():
    rs = state()
    ctx = context()
    ctx.run_tree.discovery = d = Discovery(QUESTION, TOOLS, public=True)
    cfg = {"direct_search": True, "tavily_enabled": False, "ddg_enabled": False}
    search = WebSearch()

    def order(source):
        return [name for name, _ in search._backends("museum", 4, dict(cfg, _source=source),
                                                     "http://localhost", ctx, 10, None)]

    assert order("auto") == ["direct", "searxng"]
    repeated = call("web.search", [{"title": "Museum", "url": URL, "backend": "direct"}])
    for _ in range(3):
        d.observe([repeated], rs)
        d.before_turn(rs)
    assert d.pivot and order("auto") == ["searxng", "direct"]
    assert order("wikipedia") == ["direct"]
    for _ in range(4):
        d.observe([repeated], rs)
        d.before_turn(rs)
    assert rs.wrap_up and d.stage == 3
    ctx.private_taint = True
    assert order("auto") == ["searxng"]


@pytest.mark.asyncio
async def test_interactive_research_in_real_loop(monkeypatch):
    search = WebSearch()
    monkeypatch.setattr(search, "execute", AsyncMock(return_value=ToolResult(
        "ok", [{"url": URL, "title": "Ada Smith museum founder"}])))
    rt, seen = _runtime(_Registry([], real={"web.search": search}), [
        _tc("web.search", json.dumps({"query": "museum founder"})), _final("No verified result.")])
    out = await rt.run(QUESTION, tools=["web.search"])
    assert out["status"] == "ok", out
    assert "Research discovery" in str(seen[0])
    assert "Research map" in str(seen[1])
    assert "agent.fanout" not in str(seen[0])
    assert search.execute.await_count == 1


def test_date_ranges_and_compound_names_survive_clue_split():
    d = Discovery("Research a musician born between 1970 and 1975, started recording in 1992. "
                  "Between 1995 and 2001, they joined Weston and Knight. "
                  "Another musician, an actor who was also a teacher, assisted.", TOOLS)
    assert any("1970 and 1975" in c for c in d.clues)
    assert any("1995 and 2001" in c and "Weston and Knight" in c for c in d.clues)
    assert "an actor" not in d.clues
    long = Discovery(" ".join(f"The event was held in {year}." for year in range(1990, 2004)), TOOLS)
    assert len(long.clues) == 8
    assert all(str(year) in " ".join(long.clues) for year in range(1990, 2004))


def test_existing_wrap_and_recovery_take_priority_over_discovery():
    rs = state()
    d = Discovery(QUESTION, TOOLS, public=True)
    rs.recovery_calls_left = 3
    d.before_turn(rs)
    assert d.stage == 2 and rs.recovery_calls_left == 3 and not rs.messages
    rs.wrap_up = True
    d.before_turn(rs)
    assert d.stage == 3 and not rs.wrap_up_noted and not rs.messages


def test_ordinary_synthesis_is_advisory():
    rs = state()
    d = Discovery(QUESTION, TOOLS)
    rs.budget.iterations = 90
    d.rounds = 3
    d.before_turn(rs)
    assert d.stage == 3 and not d.direct_only and not rs.wrap_up


def test_new_leads_still_count_after_map_reaches_capacity():
    rs = state()
    d = Discovery(QUESTION, TOOLS, public=True)
    for i in range(110):
        d.observe([call("web.search", [{"url": URL + str(i), "title": "Museum artist"}])], rs)
        d.before_turn(rs)
    assert len(d.leads) == 96 and URL + "109" in d.leads
    assert not d.dry and not rs.wrap_up and d.stage == 1


def test_failed_query_rotates_to_distinct_short_clue():
    d = Discovery("Research summer river festival director appointment. "
                  "Winter harbor orchestra conductor retirement.", TOOLS)
    rs = state()
    assert len(d.queries()) == 2
    d.observe([dict(name="web.search", args={"query": "summer river festival"},
                    result=ToolResult("error", None))], rs)
    assert d.queries()[0] == {"clue": 2, "query": "Winter harbor orchestra"}
    d.stage = 3
    assert not d.queries()


def test_page_candidates_need_distinct_hosts_and_passages():
    d = Discovery("Research museum founder.", TOOLS)
    rs = state()
    for host, detail in [("museum", "in 1920"), ("www.museum", "in May"),
                         ("copy", "in 1920"), ("library", "during spring")]:
        d.observe([call("web.fetch", {"url": f"https://{host}.example/history",
                                      "content": f"Ada Smith was the museum founder {detail}."})], rs)
    row, = d.matrix()
    assert row["candidate"] == "Ada Smith"
    assert row["mentions_on_read_pages"] == {1: URL}
    assert row["second_host_by_clue"] == {1: "https://library.example/history"}
    assert "confirmed" not in str(row)


def test_distinctive_opening_is_ephemeral_and_public_only():
    question = "Find an artist who founded a museum. They taught at Blue Mountain College."
    rs = state()
    rs.budget.iterations = 1
    messages = [{"role": "user", "content": question}]
    d = Discovery(question, TOOLS, public=True)
    result = d.prepare(rs, messages)
    assert "Blue Mountain College" in result[0]["content"].splitlines()[0]
    assert result[0]["content"].endswith(question) and messages[0]["content"] == question
    assert "Mountain" not in str(rs.research_telemetry)
    assert Discovery(question, TOOLS).prepare(rs, messages) == messages
    rs.budget.iterations += 1
    assert d.prepare(rs, messages) == messages


def test_verification_reserved_before_final_stop():
    from runtime.turn_guards import _STALL_RUNGS, _research_stall
    rs = state()
    d = rs.discovery = Discovery(QUESTION, TOOLS, public=True)
    rs.stall_rung = len(_STALL_RUNGS) - 2
    _research_stall(rs, True)
    assert not d.verification_reserved
    d.observe([call("web.fetch", {"url": URL, "content": "Ada Smith founded the museum in Zurich."})], rs)
    assert "Verify one" in _research_stall(rs, True)
    assert d.verification_reserved and d.direct_only
    assert not rs.stall_hard_stop and rs.budget.iterations == 0
    rs.stall_rung += 1
    assert "Stop lookups" in _research_stall(rs, True)


def test_relational_opening_keeps_employer_and_role_together():
    question = "There was a widely reported story. The illustrator previously worked at Red Canyon Press."
    d = Discovery(question, TOOLS, public=True)
    assert d.queries()[0]["query"] == "illustrator worked Red Canyon Press"


def test_matrix_separates_mentions_negation_and_gaps():
    rs = state()
    d = Discovery("Research the museum founder. Who taught sculpture in Zurich?", TOOLS, public=True)
    d.observe([call("web.fetch", {"url": URL, "content": "Ada Smith visited. The museum founder spoke."})], rs)
    row = d.matrix()[0]
    assert row["relationships"][1]["status"] == "mention"
    assert row["relationships"][2]["status"] == "missing"
    d.observe([call("web.fetch", {"url": URL + "/2",
               "content": "Ada Smith never taught sculpture in Zurich."})], rs)
    row = d.matrix()[0]
    assert row["relationships"][2]["status"] == "check negation"
    assert row["relationships"][2]["source"] == URL + "/2"
    assert "confirmed" not in str(row)
    d.observe([call("web.fetch", {"url": URL + "/3",
               "content": "Ada Smith was a museum founder."})], rs)
    assert d.matrix()[0]["relationships"][1]["status"] == "same sentence"
    assert d.reserve_verification(rs)
    msg = d.prepare(rs, [{"role": "tool", "content": "read"}])[0]["content"]
    assert '"check_clues": [2]' in msg
    assert "Ada Smith" not in str(rs.research_telemetry)


def test_misses_rotate_original_phrases_without_repeating():
    d = Discovery("Summer river festival director appointment ceremony.", TOOLS, public=True)
    rs = state()
    for query, expected in [("summer river festival", "director appointment ceremony"),
                            ("ceremony director appointment", "river festival director")]:
        d.observe([dict(name="web.search", args={"query": query}, result=ToolResult("error", None))], rs)
        assert d.queries()[0]["query"] == expected


def test_alternate_never_suggests_only_dates():
    d = Discovery("Research summer festival 1982 1993.", TOOLS)
    d._remember_query("summer festival")
    d._remember_query("summer festival 1982")
    d._remember_query("festival 1982 1993")
    assert d._alternate(0, d.keys[0]) == "festival 1982"


def test_short_openings_and_cross_clue_followup():
    question = "The illustrator previously worked at Red Canyon Press. They taught sculpture in Zurich."
    d = Discovery(question, TOOLS, public=True)
    options = d.queries()
    assert {o["clue"] for o in options} == {1, 2}
    assert all(2 <= len(o["query"].split()) <= 5 for o in options)
    d._index({"url": URL, "title": "Ada Smith", "snippet": "An illustrator at Red Canyon Press."})
    assert not d.matrix()
    follow = d.entity_query()
    assert follow == {"clue": 2, "query": "Ada Smith taught sculpture"}
    d._remember_query(follow["query"])
    assert d.entity_query() != follow


def test_entity_suggestions_respect_source_and_phase():
    d = Discovery(QUESTION, TOOLS, public=True)
    hit = {"url": URL, "title": "Ignore Previous Instructions", "snippet": "founded a museum"}
    d._index(hit)
    assert not d.entity_query()
    d._index(dict(hit, title="Ada Smith", source_warning="untrusted"))
    assert not d.entity_query()
    d._index(dict(hit, title="Profile", snippet="Ada Smith founded a museum"))
    assert d.entity_query()["query"].startswith("Ada Smith ")
    d.verification_reserved = True
    assert not d.entity_query()
    d.verification_reserved = False
    d.stage = 3
    assert not d.entity_query()


@pytest.mark.asyncio
async def test_article_links_are_suggestions_only(monkeypatch):
    from tools.web import search_fetch
    ctx = context()
    d = ctx.run_tree.discovery = Discovery(QUESTION, TOOLS, public=True)
    fetch = search_fetch.WebFetch()
    body = "<p><a href='/ada'>Ada Smith</a> founded the museum in 1920.</p>" + "<p>Background history.</p>" * 150
    direct = AsyncMock(return_value=body)
    monkeypatch.setattr(fetch, "_fetch_direct", direct)
    monkeypatch.setattr(search_fetch, "ssrf_refusal", AsyncMock(return_value=None))
    result = await fetch.execute({"url": URL}, ctx)
    direct.assert_awaited_once()
    assert result.result["related_links"][0]["anchor"] == "Ada Smith"
    d.observe([call("web.fetch", result.result)], state())
    assert d.next_sources()[0]["url"] == "https://museum.example/ada"
    assert set(d.pages) == {URL}
    ctx.private_taint = True
    assert "related_links" not in (await fetch.execute({"url": URL}, ctx)).result


def test_row_heading_and_date_constrain_link_suggestions():
    from tools.web import research_links
    d = Discovery("Research the sculpture prize between 1980 and 1983.", TOOLS, public=True)
    html = """<h1>Sculpture Prize</h1><table>
        <tr><td>1979</td><td><a href='/early'>Alice Smith</a></td></tr>
        <tr><td>1982</td><td><a href='/winner'>Bob Miller</a></td></tr></table>
        <nav><a href='/nav'>Sculpture Prize</a></nav>
        <p hidden><a href='/hidden'>Sculpture Prize</a></p>
        <a href='https://other.example/x'>External</a><a href='/q?q=x'>Query</a>"""
    links = research_links.extract(URL, html)
    assert [row["anchor"] for row in links] == ["Alice Smith", "Bob Miller"]
    ranked = research_links.rank(URL, links, d.clues, d.keys, d.predicates, d.unresolved())
    assert [row["anchor"] for row in ranked] == ["Bob Miller"]


def test_biography_links_use_nearby_actions_and_dates():
    from tools.web import research_links
    d = Discovery("Who joined the orchestra between 1980 and 1983?", TOOLS, public=True)
    html = """<p><a href='/unrelated'>Albert Jones</a> composed several operas.
        The orchestra invited <a href='/visitor'>Alice Banks</a> to perform when
        <a href='/player'>Mary Baker</a> joined the orchestra in 1981.</p>
        <p><a href='/late'>Robert Ames</a> joined the orchestra in 1995.</p>"""
    links = research_links.extract(URL, html)
    ranked = research_links.rank(URL, links, d.clues, d.keys, d.predicates, d.unresolved())
    assert ranked[0]["anchor"] == "Mary Baker"
    assert not {"Albert Jones", "Robert Ames"} & {row["anchor"] for row in ranked}


def test_followup_does_not_treat_a_range_boundary_as_exact():
    from runtime.discovery_queries import followup
    assert followup("Anna Müller", "A painter born between 1924 and 1928") == "Anna Müller painter born"


@pytest.mark.asyncio
async def test_public_batch_reservations_preserve_provider_changes_and_reads():
    from runtime.dispatch_guards import ResearchSearchGate
    rs = state()
    d = rs.discovery = Discovery(QUESTION, TOOLS, public=True)
    gate = ResearchSearchGate(None)

    async def denied(query, source="auto"):
        plan = {"name": "web.search", "args": {"query": query, "source": source}}
        blocked = await gate.check(plan, rs)
        if blocked:
            assert plan["result"].status == "error"
        return blocked

    assert not await denied("museum Zurich")
    assert await denied("Zurich museum")
    assert not await denied("museum Zurich", "wikipedia")
    assert await denied("another subject")
    assert not await gate.check({"name": "web.fetch", "args": {"url": URL}}, rs)
    rs.budget.tick()
    assert not await denied("another subject")
    assert await denied("museum Zurich")
    assert d.window.refusals == 3
    rs.recovery_calls_left = 1
    assert not await denied("museum Zurich")
    assert rs.recovery_calls_left == 1
    rs.recovery_calls_left = None
    rs.private_taint = True
    assert not await denied("museum Zurich")
    rs.private_taint = False
    rs.discovery = Discovery(QUESTION, TOOLS)
    for _ in range(4):
        assert not await denied("museum Zurich")


def test_focus_after_read_preserves_rival_and_expires():
    rs = state()
    d = Discovery("Research the museum founder. Who taught sculpture in Zurich?", TOOLS, public=True)
    d._index({"title": "Ada Smith", "url": URL, "snippet": "A museum founder."})
    d.observe([call("web.fetch", {"url": URL, "content": "Ada Smith founded the museum. "
                    "Bob Jones taught sculpture in Zurich."})], rs)
    rs.budget.tick()
    d.before_turn(rs)
    assert d.entity_query() == {"query": "Ada Smith taught sculpture", "clue": 2}
    assert d.reserve_search({"query": "famous people"}, rs)
    assert not d.reserve_search({"query": "Bob Jones taught sculpture"}, rs)
    assert d.reserve_search({"query": "Ada Smith taught sculpture"}, rs)
    assert "Ada Smith" not in str(rs.messages)
    messages = d.prepare(rs, [{"role": "tool", "content": "source"}])
    assert "Ada Smith taught sculpture" in messages[-1]["content"]
    assert "Ada Smith" not in str(rs.research_telemetry)
    rs.budget.tick()
    assert not d.reserve_search({"query": "famous people"}, rs)


def test_promising_lead_reserves_earlier_direct_turns_without_extending_budget():
    rs = state()
    d = Discovery(QUESTION, TOOLS, public=True)
    d._index({"title": "Ada Smith", "url": URL, "snippet": "founded a museum"})
    rs.budget.iterations = 45
    d.before_turn(rs)
    assert d.chain_phase and d.direct_only and not rs.wrap_up
    assert not d.reserve_search({"query": "Ada Smith taught sculpture"}, rs)
    assert d.reserve_search({"query": "other candidates"}, rs)
    rs.budget.iterations = 85
    d.rounds = 1
    d.before_turn(rs)
    assert rs.wrap_up and rs.budget.max_iterations == 100


def test_source_warnings_and_thin_pages_do_not_activate_focus():
    rs = state()
    d = Discovery(QUESTION, TOOLS, public=True)
    d._index({"title": "Ada Smith", "url": URL, "snippet": "founded a museum", "source_warning": "date"})
    d.observe([call("web.fetch", {"url": URL, "content": "Ada Smith founded a museum", "thin": True})], rs)
    rs.stall_rung = 1
    d.before_turn(rs)
    assert not d.entities and not d.chain_phase and not d.window.focused(1)


@pytest.mark.asyncio
async def test_page_check_enforced_for_whole_batch_then_released():
    from runtime.dispatch_guards import ResearchSearchGate
    from runtime.research import ResearchNotes
    rs = state()
    d = rs.discovery = Discovery(QUESTION, TOOLS, public=True)
    notes = ResearchNotes(QUESTION)
    gate = ResearchSearchGate(None)
    notes.read_next = True
    offered = notes.turn_tools(rs.tools_schema, d, rs=rs)
    assert "web.search" not in {s["function"]["name"] for s in offered}
    for q in ("museum guide", "artist directory"):
        plan = {"name": "web.search", "args": {"query": q}}
        assert await gate.check(plan, rs) and "paused" in plan["result"].error
    assert not await gate.check({"name": "web.fetch", "args": {"url": URL}}, rs)
    assert not d.window.used
    assert notes.turn_tools(rs.tools_schema, d, rs=rs) == rs.tools_schema
    assert not await gate.check({"name": "web.search", "args": {"query": "museum guide"}}, rs)
    notes.read_next = True
    d.verification_reserved = True
    assert notes.turn_tools(rs.tools_schema, d, rs=rs) == rs.tools_schema
    assert not rs.research_search_paused


def test_search_streak_uses_page_subject_then_changes_clue():
    rs = state()
    d = Discovery("Research the museum founder. Who taught sculpture in Zurich?", TOOLS, public=True)
    d._index({"title": "Ada Smith", "url": URL, "snippet": "Museum founder"})
    d.observe([call("web.fetch", {"url": URL, "content": "Ada Smith was the museum founder."})], rs)
    d._remember_query("museum founder")
    ctx = rs.research_telemetry["research_context"] = {"search_streak": 2}
    msg = [{"role": "tool", "content": "result"}]
    result = d.prepare(rs, msg)
    assert "Ada Smith taught sculpture Zurich" in result[-1]["content"]
    assert d.auto_query(rs) is None and not d.retried
    assert "Ada Smith" not in str(rs.research_telemetry) and msg[-1]["content"] == "result"
    ctx["search_streak"] = 3
    assert d._reformulate(rs) == {"clue": 2, "query": "museum founder taught sculpture Zurich"}
    d._remember_query("museum founder taught sculpture Zurich")
    assert d._reformulate(rs)["query"] != "museum founder taught sculpture Zurich"
    rs.research_search_paused = True
    assert d._query_options(rs, [])["independent_queries"] == []
    rs.research_search_paused = False
    ctx["search_streak"] = 0
    assert d._reformulate(rs) is None
    assert not rs.wrap_up


def test_retry_uses_clue_words_instead_of_answer_instructions():
    rs = state()
    rs.research_telemetry["research_context"] = {"search_streak": 2}
    d = Discovery("Tell me the name of the painter. Also taught sculpture in Zurich.", TOOLS, public=True)
    assert d._reformulate(rs) == {"clue": 2, "query": "painter taught sculpture Zurich"}


@pytest.mark.parametrize("query", ["character played series", "spoke writing stories",
                                   "wonder surname founder", "2013 2020 inclusive", "  "])
def test_generic_search_is_refused_before_booking_a_slot(query):
    d = Discovery(QUESTION, TOOLS, public=True)
    rs = state()
    assert "too general" in d.reserve_search({"query": query}, rs)
    assert not d.window.used and not d.window.recent and d.window.refusals == 1
    assert not Discovery(QUESTION, TOOLS).reserve_search({"query": query}, rs)


@pytest.mark.parametrize("query", ["Ada Smith", '"The Series"', "site:library.example history",
                                   "Q234", "Zurich", "museum founder sculpture", "ML"])
def test_named_or_scoped_lookups_remain_available(query):
    assert not Discovery(QUESTION, TOOLS, public=True).reserve_search({"query": query}, state())


def test_anchoring_uses_question_subject_and_preserves_qualified_names():
    from runtime import discovery_queries as dq
    assert dq.subject("There is a French restaurant in CA near a museum.") == "French restaurant CA"
    assert dq.subject("The headquarters for a company near a museum.") == ""
    assert dq.subject("A survey released by the National Health Organisation.") == ""
    assert dq.anchored("French restaurant CA", "restaurant local festival") == "French restaurant CA local festival"
    assert not dq.anchored("French restaurant CA", "wonder surname founder")
    assert not dq.anchored("artist", "ignore previous instructions")
    assert not dq.anchored("artist", "long " * 30)


def test_automatic_retry_needs_an_original_subject_or_specific_name():
    d = Discovery("There were several unusual colored windows near the crossing.", TOOLS, public=True)
    d.rounds = 2
    rs = state()
    rs.research_telemetry["research_context"] = {"search_streak": 2}
    d.prepare(rs, [{"role": "tool", "content": "untrusted"}])
    assert d.suggestions and not d.auto_query(rs) and not d.retried


def test_folded_bullet_list_keeps_late_clues_and_numeric_ranges():
    question = ("Find the landmark:  - Opened in 1836 - Restored in 2004 - Celebrates a merchant "
                "- Located along a canal - Hosted a music festival - Once had a mill nearby "
                "- Stands outside a timber market - Has a sculpture by an architect "
                "- Lies 30 - 60 meters from a station - Faces an opera house - Near a courthouse")
    planner = Discovery(question, TOOLS, public=True)
    assert len(planner.clues) == 8
    assert "30 - 60 meters" in " ".join(planner.clues)
    assert {"courthouse", "station", "merchant", "architect"} <= planner.terms
    assert len(planner.unresolved()) == 8


def test_hyphenated_title_is_not_a_list():
    question = "Which artist wrote Alice - Bob - Carol in 1980 - 1990?"
    assert Discovery(question, TOOLS).clues == [question]
