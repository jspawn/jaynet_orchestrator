---
name: swarm
description: Fan out independent batch, extraction, triage, summarization, or best-of-N subtasks in parallel across fast small-model swarm workers via `agent.fanout(strength="swarm")`. Load when a request splits into 3+ independent items (files, URLs, sections, candidates) that benefit from parallel map-reduce while you verify and merge the results.
---
# Parallel map-reduce with swarm workers

Swarm workers are small, fast, multi-slot local models (`alias: local-swarm`,
`strength: swarm`) that run concurrently across available GPUs without evicting
the brain. Use **yourself (the brain)** for decomposition, verification, and
final synthesis, and use the swarm for the parallel **map** phase.

## When to use `agent.fanout(strength="swarm")`

- **Batch reading / extraction / summarization:** N independent files, modules,
  logs, pages, or URLs where each item needs a short structured extract.
- **Triage / classification / filtering:** scanning many items to find which
  few actually need deep inspection.
- **Best-of-N with deterministic verification:** generating N independent
  candidate solutions or checks, then verifying with `code.check` or judging.

## When NOT to use swarm workers

- **Complex coding, multi-file refactors, or deep debugging:** small 1–3B
  workers lose coherence on long trajectories. Use `specialist.delegate`.
- **Single-step or 1–2 item tasks:** do it directly — spawning overhead isn't
  worth it.
- **Tasks requiring broad world knowledge or 15+ sequential tool turns.**

## How to call it cleanly

1. **Make every slice atomic and standalone:** children see none of your
   conversation. Include the exact file path / URL / text and exact output
   format in each element of `tasks` (up to 32 per call).
2. **Restrict `tools` to the bare minimum (0–3 tools):** omitting `tools` with
   `strength="swarm"` defaults to `[]` (tool-free reasoning/map workers — skips
   the 120+ tool schemas so small workers stay fast and within per-slot
   context). Pass only the specific tools needed (e.g. `["fs.read"]` or
   `["web.fetch"]`) when workers actually need to call tools.
3. **Set a tight per-child `budget`:** e.g. `{"max_iterations": 4}` for simple
   read-and-extract slices.
4. **Verify and reduce:** treat swarm outputs as draft extracts — spot-check
   critical claims or run a deterministic check before producing the final
   answer.

Example:

    agent.fanout(
      name="extract",
      strength="swarm",
      tools=["fs.read"],
      budget={"max_iterations": 4},
      tasks=[
        "Read src/a.py and return JSON {file, exports, risks} (max 5 bullets).",
        "Read src/b.py and return JSON {file, exports, risks} (max 5 bullets).",
        ...
      ],
    )
