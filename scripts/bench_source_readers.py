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
from tools.web import research_sections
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
        self._config = config or {}
        self.pages = pages
        self.capture = capture
        self.arm = "replay"

    def _freeze_page(self, url, result, ctx):
        if result.status != "ok" or not isinstance(result.result, dict):
            return None
        saved = dict(result.result)
        cached = None
        for (req_id, work_root, cached_url), val in self.sections.items():
            if (cached_url == url and req_id == getattr(ctx, "request_id", None)
                    and work_root == str(getattr(ctx, "work_root", ""))):
                cached = val
                break
        if cached is not None:
            full_text, via, clipped = cached
            saved["content"] = full_text[:research_sections._LIMIT]
            saved["via"] = via
            saved["captured_chars"] = len(saved["content"])
            saved["original_length"] = max(len(full_text), int(saved.get("original_length") or len(full_text)))
            saved["complete"] = (saved["captured_chars"] >= saved["original_length"] and not clipped)
            return saved
        text = saved.get("content", "")
        saved["captured_chars"] = len(text)
        saved["original_length"] = max(len(text), int(saved.get("original_length") or len(text)))
        saved["complete"] = (saved["captured_chars"] >= saved["original_length"] and not saved.get("truncated"))
        return saved

    @staticmethod
    def _replay_find(url, text, query, cap, captured_chars, original_length, incomplete):
        found = find_result(url, text, "replay", query, cap, clipped=incomplete)
        found.result["original_length"] = original_length
        found.result["captured_chars"] = captured_chars
        if incomplete:
            found.result["truncated"] = True
            if found.result["matches"] == 0:
                found.result["indeterminate"] = True
                found.result["content"] = (
                    f"No matches for {query!r} in captured prefix "
                    f"({captured_chars} of {original_length} chars); "
                    f"remainder outside replay coverage (indeterminate)."
                )
                found.result["hint"] = (
                    f"Frozen replay captured {captured_chars} of {original_length} chars; "
                    f"absence outside captured coverage is indeterminate."
                )
            else:
                found.result["hint"] = (
                    f"Frozen replay covers {captured_chars} of {original_length} chars; "
                    f"later matches may exist beyond captured coverage."
                )
        return found

    @staticmethod
    def _replay_slice(url, page, text, start, cap, captured_chars, original_length, incomplete):
        if start >= captured_chars:
            if incomplete and start < original_length:
                return ToolResult(
                    "error", None,
                    error=f"Indeterminate in frozen replay: offset {start} is beyond captured coverage "
                          f"({captured_chars} of {original_length} chars).",
                )
            return ToolResult("error", None, error="No text at this offset.")
        chunk = text[start:start + cap]
        end = start + len(chunk)
        more_captured = end < captured_chars
        more_original = end < original_length
        out = {k: v for k, v in page.items()
               if k not in ("content", "offset", "truncated", "hint", "sections")}
        out.update(url=url, via=page.get("via", "replay"), content=chunk,
                   truncated=more_original or incomplete,
                   original_length=original_length, captured_chars=captured_chars)
        if start:
            out["offset"] = start
        if more_captured:
            out["hint"] = f"Continue at offset={end}"
        elif incomplete:
            out["hint"] = (
                f"Reached end of frozen replay coverage ({captured_chars} of "
                f"{original_length} chars); remainder outside replay coverage."
            )
        return ToolResult("ok", out)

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
            self.pages[url] = self._freeze_page(url, result, ctx)
        page = self.pages.get(url)
        if not page:
            return ToolResult("error", None, error="Page unavailable in frozen replay.")
        text = page.get("content", "")
        captured_chars = int(page.get("captured_chars") or len(text))
        original_length = max(captured_chars, int(page.get("original_length") or captured_chars))
        incomplete = (page.get("complete") is False) or (captured_chars < original_length)
        web_cfg = (self._config.get("tools") or {}).get("web", {})
        cap = max(1, min(int(args.get("max_chars") or 20000), int(web_cfg.get("max_content_chars", 50000))))
        if args.get("find"):
            return self._replay_find(
                url, text, str(args["find"]).strip()[:200], cap, captured_chars, original_length, incomplete
            )
        start = max(0, int(args.get("offset") or 0))
        return self._replay_slice(url, page, text, start, cap, captured_chars, original_length, incomplete)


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
