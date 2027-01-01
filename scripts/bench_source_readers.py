"""Local public-case comparison with one fixed search slate or normal live browsing."""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from pathlib import Path

from runtime import eval_integrity, eval_privacy, eval_runner, paths
from runtime.config_loader import resolve_paths
from runtime.discovery import Discovery
from runtime.eval_cases import parse_case
from runtime.tool_base import ToolResult
from scripts.bench_search_handoff import LOCAL, DiagnosticRuntime, OpeningTree, clean_rows, trial
from tools.web.research_sections import find_result


def slate(db, trace):
    """Top four unique hits from each of the first two successful manual queries."""
    queries = []
    rows = []
    for (payload,) in db.execute("SELECT payload_json FROM events WHERE run_id=? AND kind='tool_result' ORDER BY id",
                                 (trace,)):
        p = json.loads(payload)
        if (p["tool"] != "web.search" or p["status"] != "ok" or p.get("private")
                or p.get("routing", {}).get("trigger") != "manual"):
            continue
        hits = clean_rows(json.loads(p["result_preview"])["result"])
        queries.append(p["args"]["query"])
        added = 0
        for hit in hits:
            if hit["url"] not in {row["url"] for row in rows}:
                rows.append(hit)
                added += 1
                if added == 4:
                    break
        if len(queries) == 2:
            break
    if not rows:
        raise ValueError("No recorded manual search results")
    return queries[0], rows


class MeasuredRuntime(DiagnosticRuntime):
    async def run(self, *args, **kwargs):
        result = await super().run(*args, **kwargs)
        board = eval_privacy.current().board
        readers = board.readers
        self.stats = dict(claims=len(readers.rows) if readers else 0,
                          screened=dict(eval_integrity.ACTIVE.get().blocked))
        return result


class Frozen(OpeningTree):
    """Capture only the opening slate through guarded fetch. Freeze errors too."""

    def __init__(self, config, query, hits, pages, capture):
        super().__init__(config, query, hits)
        self.pages = pages
        self.capture = capture
        self.arm = "replay"

    async def execute(self, name, tool, args, ctx):
        policy = eval_privacy.current()
        if not policy or not policy.confined(ctx) or ctx.private_taint or ctx.run_depth:
            raise RuntimeError("Expected confined solo trial")
        if self.hits is None:
            if not self.sent or name != "web.search" or args.get("query") != self.query:
                raise RuntimeError("Unexpected opening")
            self.hits = self.saved
            return ToolResult("ok", self.hits)
        url = (args.get("url") or "").split("#")[0]
        if name != "web.fetch" or url not in {h["url"].split("#")[0] for h in self.hits}:
            return ToolResult("error", None, error="Frozen replay. Use web.fetch on supplied leads only.")
        if self.capture and url not in self.pages and set(args) == {"url"}:
            result = await super().execute(name, tool, args, ctx)
            if result.private:
                raise RuntimeError("Unexpected private source")
            self.pages[url] = result.result if result.status == "ok" else None
        page = self.pages.get(url)
        if not page:
            return ToolResult("error", None, error="Page unavailable in frozen replay.")
        if args.get("find"):
            return find_result(url, page.get("content", ""), "replay", args["find"], 4000)
        start = int(args.get("offset") or 0)
        return ToolResult("ok", {**page, "content": page.get("content", "")[start:start+int(args.get("max_chars", 20000))]})


async def compare(cases, previous: Path | None = None, stage="replay"):
    if not paths.DATA_FROM_ENV or paths.CUSTOM_DIR.exists() or not (paths.DATA / ".solo").is_file():
        raise ValueError("Use isolated JAYNET_DATA with .solo and no custom layer")
    if stage not in ("replay", "live"):
        raise ValueError("Unknown stage")
    root = paths.DATA / stage
    root.mkdir(exist_ok=True)
    modes = ("off", "passages", "facts")
    for i, case in enumerate(cases):
        order = modes[i % 3:] + modes[:i % 3]
        if stage == "replay":
            order = ("passages", "off", "facts")
        for mode in order:
            out = root / f"{mode}-{case.id}.json"
            if out.exists():
                continue
            rt = MeasuredRuntime(LOCAL, config_overrides={
                "trace.db_path": str(paths.TRACE_DB), "eval.max_cost_usd": 2.0,
                "eval.public_readers": mode, "tools.web.search_endpoint": "http://127.0.0.1:8888/search",
                "tools.code.subcalls.enabled": False})
            resolve_paths(rt.config)
            try:
                if not await eval_runner._brain_ready(rt, rt.variant):
                    raise RuntimeError("Local brain unavailable")
                tree: OpeningTree
                fixture = root / f"fixture-{case.id}.json"
                if stage == "replay":
                    if fixture.exists():
                        q, hits, pages = json.loads(fixture.read_text())
                    else:
                        if previous is None:
                            raise ValueError("Missing frozen fixture. Supply a previous state directory to capture it.")
                        trace = json.loads((previous / f"normal{case.id}.json").read_text())["trace"]
                        with sqlite3.connect((previous / "trace.db").as_uri() + "?mode=ro", uri=True) as db:
                            q, hits = slate(db, trace)
                        pages = {}
                    tree = Frozen(rt.config, q, hits, pages, not fixture.exists())
                else:
                    q = Discovery(case.turns[0], {"web.search"}, public=True).queries()[0]["query"]
                    tree = OpeningTree(rt.config, q, None)
                print("Starting", stage, mode, case.id, flush=True)
                result = await trial(rt, case, tree)
                if stage == "replay" and not fixture.exists():
                    fixture.write_text(json.dumps([q, hits, pages]))
                result.update(mode=mode, stage=stage, **rt.stats)
                out.write_text(json.dumps(result))
                print(stage, mode, case.id, result["status"], result["exact"], result["seconds"], flush=True)
            finally:
                await rt.aclose()
                rt.trace.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=["replay", "live"], required=True)
    parser.add_argument("--capture-from", type=Path, help="Use previous normal traces and fetch missing fixtures once")
    parser.add_argument("cases", type=Path, nargs="+")
    args = parser.parse_args()
    cases = [parse_case(p.stem, p.read_text(), "custom") for p in args.cases]
    asyncio.run(compare(eval_privacy.approve(cases), args.capture_from, args.stage))


if __name__ == "__main__":
    main()
