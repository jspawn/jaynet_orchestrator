---
name: infra
description: >
  Operate the local stack — check GPU VRAM, serve/swap models or RAG
  embedders, check service health, run allowlisted ops commands, jobs, evals,
  or model councils.
---
# Infrastructure & Operations

## Model & GPU serving
- **Check headroom first:** always run `gpu.status` before launching or swapping
  a model. Stop unused servers with `serve.stop(<name>)` to reclaim VRAM (also
  deregisters its LiteLLM alias).
- `model.list` — show preset catalog with GPU/port, live status, and free VRAM.
- `model.use` — ensure a preset is served and return its alias (`swap:true` to
  replace a conflicting slot). Loading costs tens of seconds — prefer live models.
- `serve.start` — launch a local model server (pins GPU, picks free port, waits
  for health, registers LiteLLM alias for `llm.call`/`agent.spawn`):
  `serve.start(name="fast-llm", preset="<preset>", kind="llm", est_vram_gib=12)`.
- `serve.stop` / `serve.list` / `serve.status` — manage servers YOU launched
  with `serve.start` (`serve.status` runs a live health probe). For systemd
  units (LiteLLM proxy, web service), use `ops.status`.
- **RAG embedder / reranker:** `serve.start(name="embedder", kind="embedding",
  wire_rag=true)` (or `kind="rerank"`) wires `rag.*` for the session.
- **ROCm gotcha:** use `HIP_VISIBLE_DEVICES` only (handled by `serve.start`) —
  never mix with `ROCR_VISIBLE_DEVICES` or device binding breaks. If `gpu.status`
  reports no GPU tool, check `/opt/rocm/bin` on `PATH` and `render`/`video` groups.

## Operations
- `ops.status` — one-call stack health (systemd services + endpoint pings).
  **Run this FIRST before debugging live services.**
- `ops.run` — single allowlisted host command (pytest, curl, systemctl,
  rocm-smi). Confirmation-gated.

## Jobs
- `job.start` — launch a long-running, detached, GPU-capable command; returns
  `job_id` immediately. Check `gpu.status` first.
- `job.status` / `job.logs` / `job.wait` (blocks with timeout — use instead of
  a manual poll loop) / `job.list` / `job.cancel`.

## Evaluation & deliberation
- `eval.compare` — run one prompt across several models to compare output/cost
  (spends real money deliberately).
- `council.debate` — multi-model deliberation for genuinely contested decisions
  (`panel` with `{model, persona}` for viewpoints). Reserve for open tradeoffs,
  not factual lookups.
