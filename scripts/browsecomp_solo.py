"""Run verified public BrowseComp cases in a dedicated, isolated data directory."""
import argparse
import asyncio
import json
import os
from pathlib import Path

from runtime import eval_privacy, eval_runner, paths
from runtime.config_loader import resolve_paths
from runtime.eval_cases import parse_case
from runtime.eval_solo import LOCAL, REMOTE, SoloRuntime
from runtime.eval_store import EvalStore


async def run(cases, disabled):
    store = EvalStore(paths.EVAL_DB)
    try:
        for brain in (REMOTE, LOCAL):
            runtime = SoloRuntime(brain, config_overrides={
                "trace.db_path": str(paths.TRACE_DB),
                "eval.max_cost_usd": 2.0,
                "eval.judge_model": "deepseek-v4.1-flash",
                "tools.web.search_endpoint": "http://127.0.0.1:8888/search",
                "tools.code.subcalls.enabled": False,
            })
            resolve_paths(runtime.config)
            runtime.cost_table["deepseek-v4.1-flash"] = {"input": .3, "output": 1.2}
            try:
                for case in cases:
                    if any(r["brain"] == runtime.variant["label"] + "-public"
                           for r in store.results(test_id=case.id) if r["status"] == "ok" and not r["fallback"]):
                        continue
                    print("Starting", brain, case.id, flush=True)
                    result = await eval_runner.run_case(runtime, case, store, variant=runtime.variant,
                                                        disabled_tools=disabled)
                    print(json.dumps({k: result.get(k) for k in ("id", "test_id", "brain", "status",
                          "passed", "elapsed_s", "cost_usd", "tokens", "fallback", "note")}), flush=True)
                    if result.get("status") != "ok" or result.get("fallback"):
                        raise RuntimeError("Stopped on non-comparable result")
            finally:
                await runtime.aclose()
                runtime.trace.close()
    finally:
        store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path, nargs=4)
    parser.add_argument("--disabled", type=Path, required=True)
    args = parser.parse_args()
    if not os.environ.get("OPENROUTER_API_KEY"):
        raise SystemExit("OpenRouter credentials unavailable")
    if not paths.DATA_FROM_ENV or paths.CUSTOM_DIR.exists() or not (paths.DATA / ".solo").is_file():
        raise SystemExit("Use a dedicated JAYNET_DATA directory with a .solo marker and no custom layer")
    cases = [parse_case(p.stem, p.read_text(), "custom") for p in args.cases]
    if len({c.id for c in cases}) != len(cases):
        raise SystemExit("Duplicate case")
    approved = eval_privacy.approve(cases)
    print("Verified", [c.id for c in approved], flush=True)
    asyncio.run(run(approved, set(json.loads(args.disabled.read_text()))))


if __name__ == "__main__":
    main()
