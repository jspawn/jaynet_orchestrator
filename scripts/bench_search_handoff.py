"""Unscored local BrowseComp comparison using saved Tavily rows and fresh free-index results."""
from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import time
import uuid
from contextvars import ContextVar
from pathlib import Path

from runtime import eval_integrity, eval_privacy, eval_runner, paths
from runtime.config_loader import resolve_paths
from runtime.discovery import Discovery
from runtime.eval_cases import parse_case
from runtime.eval_matching import MATCHER_VERSION, literal_exact, matches_exact_answer
from runtime.eval_solo import LOCAL, SoloRuntime
from runtime.run_tree import RunTree
from runtime.tool_base import ToolResult
from tools.web import direct_search, search_rank
from tools.web.search_fetch import _WIKIMEDIA_UA, _select_hits, _usable_search_url, search_origins

_OPENING: ContextVar[OpeningTree | None] = ContextVar("diagnostic_opening", default=None)


def clean_rows(rows):
    """Never accept ranking, routing or trust metadata from a fixture."""
    if not isinstance(rows, list) or len(rows) > 10:
        raise ValueError("Expected at most ten saved search results")
    clean = []
    for row in rows:
        if not isinstance(row, dict) or not _usable_search_url(row.get("url")) or len(row["url"]) > 512:
            continue
        clean.append(dict(url=row["url"], title=str(row.get("title") or "")[:200],
                          snippet=str(row.get("snippet") or "")[:300]))
    return clean


class OpeningTree(RunTree):
    """Handle only the scheduled opening call, after dispatch and privacy guards."""

    def __init__(self, config, query, saved):
        super().__init__(config)
        self.query = query
        self.saved = saved
        self.arm = "direct" if saved is None else "tavily"
        self.sent = False
        self.hits = None

    async def execute(self, name, tool, args, ctx):
        if self.hits is not None:
            return await super().execute(name, tool, args, ctx)
        policy = eval_privacy.current()
        if (self is not _OPENING.get() or not self.sent or name != "web.search"
                or args.get("query") != self.query or not policy or not policy.confined(ctx)
                or ctx.private_taint or ctx.run_depth):
            raise RuntimeError("Unexpected diagnostic opening")
        web = ctx.config["tools"]["web"]
        if not web.get("research_relevance") or web.get("tavily_enabled"):
            raise RuntimeError("Expected isolated public web settings")
        rows = self.saved
        if rows is None:
            providers = direct_search.sources(self.query, "auto", web.get("mwmbl_enabled"))
            rows = await direct_search.search(providers, self.query, 10, _WIKIMEDIA_UA)
        hits = await _select_hits(rows, self.query, self.arm, ctx, search_rank.local_endpoint(ctx.config))
        self.hits = hits[:5]
        routing = {"initial_search": self.arm, "retained": len(self.hits),
                   "search_origins": search_origins(self.hits)}
        if not self.hits:
            return ToolResult("error", None, error="No relevant results for this query.", routing=routing)
        return ToolResult("ok", self.hits, routing=routing)


class DiagnosticRuntime(SoloRuntime):
    async def _run_model_turn(self, rs, call_messages, turn_tools, *args, **kwargs):
        opening = _OPENING.get()
        if opening is None or opening.hits is not None:
            return await super()._run_model_turn(rs, call_messages, turn_tools, *args, **kwargs)
        if (rs.budget.iterations != 1 or rs.private_taint or opening.sent or self.model != LOCAL
                or not any(s["function"]["name"] == "web.search" for s in turn_tools)):
            raise RuntimeError("Opening search unavailable")
        # No fake model usage. The regular loop budgets and records the tool call,
        # then updates research notes and discovery before choosing the next turn.
        call = {"id": "call_" + uuid.uuid4().hex, "type": "function",
                "function": {"name": "web.search", "arguments": json.dumps({"query": opening.query})}}
        message = {"role": "assistant", "content": None, "tool_calls": [call]}
        opening.sent = True
        rs.messages.append(message)
        return {}, message, [call]


async def trial(rt, case, tree):
    setup, early = await eval_runner._setup_case_run(rt, case, set(), rt.variant)
    if early or not setup or setup.stub_names or not setup.integrity.privacy.public:
        raise RuntimeError("Expected a verified public solo question")
    active = eval_integrity.ACTIVE.set(setup.integrity)
    opening = _OPENING.set(tree)
    try:
        with tempfile.TemporaryDirectory(dir=paths.DATA) as tmp:
            overrides, project, root, early = await eval_runner._sandbox_overrides(
                rt, case, setup.tools, tmp, setup.integrity.privacy)
            if early:
                raise RuntimeError("Sandbox unavailable")
            start = time.monotonic()
            result = await rt.run(
                case.turns[0], share_private=False, budget_overrides=setup.budget,
                tools=setup.tools, disabled_tools=setup.disabled_tools,
                confirm_provider=eval_runner._EvalConfirm(), ask_provider=None,
                owner=eval_runner._EVAL_OWNER, is_admin=False, work_root=root,
                project_id=project, run_overrides=overrides, model=LOCAL,
                extra_system=eval_runner._case_instruction(case, None),
                think=True, stream=False, _run_tree=tree)
        if (tree.hits is None or result["status"] == "error" or setup.integrity.privacy.first
                or setup.integrity.exposed or setup.integrity.backend_interrupted):
            raise RuntimeError("Incomplete or contaminated trial")
        full_answer = (result.get("answer") or "").strip()
        lines = full_answer.splitlines()
        answer = lines[-1].split("FINAL ANSWER:")[-1].strip() if lines else ""
        exact_vals = case.expect["answer_exact_any"]
        return dict(case=case.id, arm=tree.arm, leads=len(tree.hits), status=result["status"],
                    exact=matches_exact_answer(full_answer, exact_vals, tags=case.tags),
                    literal_exact=literal_exact(full_answer, exact_vals),
                    exact_matcher_version=MATCHER_VERSION,
                    answer=answer[:200], full_answer=full_answer,
                    seconds=round(time.monotonic() - start, 2),
                    trace=result["run_id"], urls=[h["url"] for h in tree.hits])
    finally:
        _OPENING.reset(opening)
        eval_integrity.ACTIVE.reset(active)


async def compare(cases, saved_dir):
    rt = DiagnosticRuntime(LOCAL, config_overrides={
        "trace.db_path": str(paths.TRACE_DB), "eval.max_cost_usd": 2.0,
        "tools.web.search_endpoint": "http://127.0.0.1:8888/search", "tools.code.subcalls.enabled": False})
    resolve_paths(rt.config)
    try:
        if not await eval_runner._brain_ready(rt, rt.variant):
            raise RuntimeError("Local brain unavailable")
        for i, case in enumerate(cases):
            fixture = json.loads((saved_dir / (case.id + ".json")).read_text())
            options = Discovery(case.turns[0], {"web.search"}, public=True).queries()
            if not options:
                raise ValueError(f"No specific opening query for {case.id}")
            query = options[0]["query"]
            if query != fixture["query"]:
                raise ValueError("Saved query differs from the planner's first suggestion")
            saved = clean_rows(fixture["rows"])
            for rows in ((saved, None) if i % 2 else (None, saved)):
                tree = OpeningTree(rt.config, query, rows)
                out = paths.DATA / (tree.arm + case.id + ".json")
                if out.exists():
                    continue
                print("Starting", case.id, tree.arm, flush=True)
                result = await trial(rt, case, tree)
                with out.open("x") as stream:
                    json.dump(result, stream)
                print(result["status"], result["leads"], result["exact"], result["seconds"], flush=True)
    finally:
        await rt.aclose()
        rt.trace.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--saved", type=Path, required=True)
    parser.add_argument("cases", type=Path, nargs="+")
    args = parser.parse_args()
    if not paths.DATA_FROM_ENV or paths.CUSTOM_DIR.exists() or not (paths.DATA / ".solo").is_file():
        raise SystemExit("Use isolated JAYNET_DATA with .solo and no custom layer")
    cases = [parse_case(p.stem, p.read_text(), "custom") for p in args.cases]
    asyncio.run(compare(eval_privacy.approve(cases), args.saved))


if __name__ == "__main__":
    main()
