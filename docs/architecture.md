# Architecture & layout

*Contributors — how the pieces fit: loop, tools, web, models, data.*

## Architecture

```
browser / voice client
        │  HTTP + SSE
  web/server.py ──────────────┐
        │                     │ admin page, flags, watchdog reports
  runtime/loop.py (agent loop: model ↔ tools, budgets, compaction, trace)
        │
  tools/ (auto-discovered)  skills/ (prompt playbooks, loaded on demand)
        │
  LiteLLM proxy (:4000) ── local model servers (brain :8090, specialist :8080,
        │                  embed :8095, rerank :8096 — llama.cpp, Saber, vLLM
        │                  or radiance, launched from the preset catalog)
        └─ cloud: OpenRouter, Kimi, Qwen, Gemini, GLM (llm.call, strength-ranked
                  delegation, or /imp brain — All models + privacy/approval gated)
```

A run: `POST /api/chat` (or `POST /api/v1/runs`, defaulting to
`model_scope="local"` for full-harness local + adopted LAN execution, or
`model_scope="all"` to enable cloud brains and strength-ranked cloud
specialists) → slash commands routed (`/help`, `/goal`, `/loop`,
`/compact`, `/imp`, `/impstop`, `/wgs`, `/selftest`, `/llmwiki`, `/charter`,
`/skill`, `/chain`, `/prompt`, `/persona`; full list in [catalog.md](catalog.md))
or the agent loop starts. Tool selection ships 13 core tools and adds
namespaces by keyword (`tool_selection` in runtime.yaml); the set is frozen
per run. State-changing and cloud calls pause for human approval. Every step
is traced to `trace.db` and streamed to the UI over SSE.

## Quality-first routing

**Select the best eligible model for the task first. Then decide how to run it.**
JayNet treats model swapping as a normal part of inference. A user can devote
all available hardware to one model at a time.

1. **Selection.** The user chooses the brain through the boot slot, selector or
   `/imp`. For automatic specialist selection, strength tags describe suitability
   and catalog order expresses the operator's quality preference within each
   tier. Local-only scope, privacy, permissions, preset restrictions and
   payload compatibility still apply. JayNet does not infer quality from model
   size, current residency, idle VRAM or measured speed.
2. **Placement.** Reuse the selected model if its identity is verified. Load
   it alongside existing models when it fits. For sequential work,
   `specialist.delegate` can temporarily stop conflicting models, including
   the brain, verify the specialist can generate, run the child and restore
   displaced models before the parent continues. A failed load or probe
   triggers restoration and fallback handling. Restoration failures must
   remain visible.
3. **Parallel work.** `agent.spawn` uses available models. `agent.fanout`
   may also start workers when they fit alongside the parent. It tries
   candidates in quality order and spreads a swarm batch across replicas
   of the first feasible preset. A swarm-tagged local brain can serve
   separate worker contexts on the same verified endpoint, including
   when a TP2 brain occupies both GPUs. The server shares model weights
   and schedules requests within its available capacity. Parallel work
   never evicts the brain. See [shared research](testing.md#sharing-the-brain-and-research-findings)
   for worker limits and case-scoped evidence sharing.
   Choose sequential delegation when the preferred specialist needs the
   same resources as the parent.

[Execution strategies](testing.md#execution-strategies) follow the requested
strength across model swaps and worker resumes. The parent infers a task
family from the request when no specific strength is supplied. Related
vision strengths share a family. Generic requests can stay direct.
Strategies observe existing tool batches, budget pressure and worker
completion counts. They cannot grant tools, choose a different preset or
increase the run budget. A run tree shares numeric worker outcomes.
The separate public research board has its own evidence and privacy rules.

For multi-clue research, the parent tracks coverage and progresses through
discovery, expansion, verification and synthesis within the existing budget.
[Research discovery](testing.md#research-discovery) describes the phase
thresholds, evidence map and privacy boundaries.

On one GPU, a TP1 brain and a TP1 specialist can take turns using that card.
On two GPUs, a TP2 Qwen4 brain can yield both cards to a TP2 FlashNext
specialist and resume afterward. Neither installation requires a smaller
brain to keep a specialist resident. On CPU-only hosts, RAM determines
whether the models can coexist.

The ranking policy lives in `tools/model/catalog.py` (`strength_plans`).
The coding gate and routing hints consult the same swap-capable plan.
Use [routing priority and fallback](models.md#routing-priority-and-fallback)
to configure it. Evaluate quality on matched cases and report load,
generation and restoration time separately when diagnosing performance.

## Layout

Mechanism → file(s), with entry points: [code-map.md](code-map.md).

| Path | What |
|---|---|
| `web/` | FastAPI server, auth, chats/users/goals/projects stores, watchdog, static UI |
| `runtime/` | agent loop, guard pipeline (`run_state.py`, `turn_guards.py`, `final_guards.py`, `dispatch_guards.py`, `task_state.py`), scoped confirmation (`confirm_policy.py`), safe workspace I/O (`workspace_io.py`), tool registry/selector, scoped recall, budgets, evidence-aware compaction, scheduler, preset store, subprocess/background-task helpers (`proc.py`) |
| `tools/` | tool implementations, one namespace per dir (fs, code, git, web, rag, llm, …) |
| `skills/` | SKILL.md playbooks the model loads via `skill.load` |
| `chains/` | named multi-step pipelines the model runs via `chain.run` |
| `prompts/` | `orchestrator-gate.md` — the shipped system prompt (~1.4k tok); live edits write an overlay in `$JAYNET_DATA/custom/` that wins while present. `orchestrator-dispatch.md` — the leaner variant used instead when `tools.code.brain_mode: dispatch` (same overlay layering). `worker[-<tag>].md` — the lean specialist-child prompts used when `agent.worker_prompt` is on (same overlay layering) |
| `config/` | `runtime.yaml` (main config), `litellm.yaml` (proxy config SEED — rendered to `$JAYNET_DATA/litellm.yaml`), `quick-replies.yaml`, chat templates |
| `presets/` | factory model presets (seed the DB catalog; llama.cpp, Saber, vLLM or radiance via the selected binary; edit via admin UI afterwards) |
| `scripts/` | `orch` CLI, `start-model.sh` (preset launcher), `saber-serve.sh` (Saber dispatcher), installers, dev benchmarks |
| `systemd/` | user units (installed verbatim via `cp`) |
| `example_configs/` | adapt-and-install templates: `jaynet.env.example` (secrets/paths/ports), `nginx.conf.example` (reverse proxy) |
| `docs/` | everything you're reading |
| `tests/` | pytest suite (~3,200 tests, no network) |

## Notable subsystems

- **Guard pipeline** (`runtime/run_state.py`, `runtime/turn_guards.py`,
  `runtime/final_guards.py`, `runtime/dispatch_guards.py`,
  `runtime/task_state.py`, `runtime/confirm_policy.py`) — every
  [rail](glossary.md#agent-runtime) in the loop is a registered guard class
  over per-run mutable state
  (`RunState`), in four registries: `DISPATCH_GATES` (pre-execution
  tool-call gates — refusal, parse, rewrite, privacy, and confirmation with
  scoped auto-approval rules via `confirm_policy.py`; registry order is the
  historical inline order and only `ablatable` gates can be switched off),
  `PRE_TURN_GUARDS` (turn start, including `TaskStateGuard` bounded progress
  snapshots and repeated-evidence advice), `POST_TOOL_GUARDS` (after each tool
  result), `FINAL_ANSWER_GUARDS` (before an answer is accepted, applied by
  `apply_final_guards`, including `OutputValidationGuard` for independent
  JSON/words/decimals verification; firing order is load-bearing, bounces
  capped by `agent.max_bounces_per_answer`, 0 = off, cap emits `bounce_cap`).
  At turn start, `_deliver_finished_jobs` also injects non-blocking completion
  notices + bounded log tails for finished `job.start(notify=True)` background
  jobs (mirrored in `/api/jobs/finished` with `log_tail`). The
  dispatch gates share a per-run `DispatchGateContext` that also owns the
  escalation helpers (auto-delegate, stuck-directive, todos sync); sub-agent
  spawning is the sibling `SpawnService` in `runtime/spawn_service.py`
  (ctx.spawn), which keeps bounded per-parent resumable sessions (`child_id`
  / `resume_id`) with monotonic privacy taint propagation. Every guard
  application also emits a uniform `guard_fired` event (`{"name", "phase",
  "turn"}`), so each rail has a measurable fire rate — benchmark variants can
  switch individual guards off (`guards_off`, see docs/admin.md) to ablate
  them. Subprocesses and background tasks go through `runtime/proc.py`: one
  `run()` helper that kills the whole process group on timeout (no orphaned
  grandchildren), and `spawn_background`/`shutdown_background` for tracked,
  shutdown-cancelled asyncio tasks (same-loop only); workspace reads/writes use
  symlink-safe regular-file helpers in `runtime/workspace_io.py`.

- **Goal mode** (`/goal`) — user-bound objective pursued one turn per run by
  the supervisor in `web/goals.py`, with ceilings, a completion judge and a
  quiet no-progress pause after repeated identical answer/activity/state.
- **Evidence & exploration** — KG writes can attach source/quote/trace receipts
  (`tools/kg/evidence.py`); `trace.query(view="exploration")` projects raw trace
  events into a read-only goal/intent/attempt/fact/finding ledger
  (`tools/trace/exploration.py`) without storing a second transcript.
- **Watchdog** (`web/watchdog.py`) — postmortem on stuck/failed runs; writes a
  capped, deduped report visible in the admin Flagged Chats page.
- **Process manager & GPU hygiene** (`runtime/process_manager.py`,
  `runtime/launch_argv.py`, `runtime/serving.py`) —
  launches/stops local model servers (llama.cpp, Saber, vLLM, radiance,
  whisper) from the preset catalog inside the web unit's cgroup with a
  secret-scrubbed environment and process-group teardown; replaces
  systemd units for models. Lazy GPU sidecars (such as OmniVoice `tts-server`)
  register releasers via `register_gpu_releaser` so `model.use(swap=True)`
  reclaims VRAM before tight full-card swaps, and turns containing
  `Tool.gpu_exclusive` tools serialize automatically.
- **Brain overlays** (`runtime/brain_overlays.py`) — versioned per-preset
  eval-lesson snapshots stored in `presets.db` (`preset_overlay_versions`),
  resolved by active slot with append-only history and copy-on-rollback.
- **Scoped recall & memory** (`runtime/recall.py`, `tools/memory/store.py`) —
  distinctiveness-ranked term extraction, Porter-stemmed tiered `AND`→`OR`
  FTS5 with tag boost, a multi-term `min_overlap` quorum on unsolicited
  `auto_memory`, and an optional Layer 3a local reranker gate (`rerank_url`).
- **RAG** (`tools/rag/`) — embed (:8095) + optional rerank (:8096), direct
  HTTP, not via LiteLLM.
- **Scheduler** (`runtime/scheduler.py`, `runtime/work_store.py`,
  `runtime/trigger_store.py`, `web/scheduler_runtime.py`,
  `web/trigger_runtime.py`) — `schedule.*` tools, durable recurring/one-shot
  runs, and observe-only arXiv watches. SQLite occurrence dedupe and atomic
  claims survive restarts; launched work becomes `interrupted` rather than
  replaying automatically. A transactional outbox appends results to the
  scheduled chat idempotently. Watch decisions are immutable audit records
  and cannot enqueue agent work.
- **Chains** (`tools/chain/`, `chains/*.yaml`) — named, reusable multi-step
  pipelines: sequential sub-agent + local prompt steps wired with
  `{{input}}` / `{{steps.<id>.output}}` placeholders, run via `chain.run`.
  Prompt steps are local-only so a chain can never bypass the cloud
  privacy/approval gate.
- **MCP bridge** (`tools/mcp/`) — `mcp.list`/`mcp.call` connect to Model
  Context Protocol servers (stdio subprocesses or HTTP endpoints). Servers are
  managed in **Admin → Harness → MCP** (persisted as the
  `tools.mcp.servers` config override, active immediately; raw YAML works too).
  Confirmation-gated per call by default,
  results private, stdio env scrubbed of secrets. Needs the optional `mcp`
  package (requirements-tools.txt).
- **Studio** (admin tab, `web/routes_studio.py`) — the admin creates custom
  skills, chains, API connectors and python tools in the browser, with
  AI-assisted drafting (local model guided by the writing-great-skills skill).
  Custom artifacts live in `$JAYNET_DATA/custom/{skills,chains,connectors,tools}`
  and are layered over the built-ins (custom wins on name clash; survives
  git-pull deploys). Connectors are declarative YAML HTTP tools — no code,
  credentials only as env-var references. Python tools run with orchestrator
  privileges (admin-trusted) and take effect on restart. Everything is
  exportable/importable as `.jaypack` zips (`runtime/jaypack.py`) for sharing
  between JayNet installs.
- **Harness todo list** (`runtime/todos.py`, `tools/agent/todos.py`) — the
  agent's structured plan for multi-step work, rendered live in the web UI's
  collapsible ToDos side panel. One `todos` tool manages the per-run list
  (set/update/add/remove/clear; statuses pending/working/done/failed/skipped,
  at most one working). Every change emits a full-snapshot `todos` SSE event;
  after compaction the loop appends a persisted current-list note
  (`agent.anchor.todos_reinject: compaction` by default), preserving the list
  without ephemeral per-turn suffixes that break prefix caches. Turn-0 exactness
  requirements, explicit format constraints (`agent.output_spec_gate` with two
  synthetic `OK / NOT` examples), and hydrated goal ledgers are also persisted
  immediately so the first model turn sees them. The architect's
  UNITS become the list
  automatically; only a `todos_sync` child (the architect's executor) drives
  the parent's panel and state — a plain sub-agent's list stays its own.
- **Turn-1 cache pre-warm** (`runtime/prewarm.py`, `web/prewarm.py`,
  `web/routes_run.py`) — New
  Chat, an empty page load, or a project switch can warm the static system/tool
  prefix with a one-token local completion. The endpoint never sends history,
  workspace/user text or cloud calls, creates no chat/trace/budget state, skips
  busy or offline models, deduplicates by exact request fingerprint and model
  activity, and is cancelled immediately when a real chat is sent.
- **Coding flow** (`runtime/context_pack.py`, `tools/specialist/delegate.py`,
  `tools/agent/architect.py`) — coding sub-agents start oriented: a
  char-budgeted repo map (one line per source file, cached on a tree
  fingerprint) plus the workspace's `JAYNET.md`/`AGENTS.md`/`CLAUDE.md` are
  prepended to delegate/architect spawns (`tools.code.repomap`). The verify
  gate runs its check ONCE before the agent starts — a final failure
  identical to that pre-existing baseline counts as "not worse", so
  pre-existing red is never chased or blamed on the change.
  `specialist.delegate isolated:true` runs the coder in a throwaway git worktree
  (`.jaynet-worktrees/`, own branch, spawn `work_root_path` confined to the
  parent's roots), and passing `resume_id=<child_id>` continues the same
  specialist session while reusing its retained isolated worktree; the live
  tree stays untouched and the diff is reviewed /
  merged / discarded afterwards with the confirmation-gated git tools. The
  architect's UNITS carry `| check: <command>`; when every unit has one
  (`architect.per_unit_verify`), each unit executes as its own spawn gated
  mechanically on that check, stopping at the first failure, instead of one
  executor asked politely to self-check.
- **Model-internal compression** (`runtime/caveman.py`) — scoped Caveman
  instructions compact hidden reasoning, delegated task/report text, llm.call
  and subcall replies, council panel turns and review calls at generation time. This is
  not post-hoc stopword stripping: negations and inference steps must survive.
  User-facing synthesis, code, JSON, commands and verbatim evidence remain
  uncompressed; `caveman.*` config switches control each scope.
