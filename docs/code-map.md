# Code map — where each piece of logic lives

*Contributors — file-by-file index of where each piece of logic lives.*

For developers who want to peek at a specific mechanism: the subsystem →
file(s) table below, with the entry points to start reading from. Subsystems
that have a deeper write-up link to it (`handoffs/` are the design docs).

## Agent loop & guards

| File | What lives here |
|---|---|
| `runtime/loop.py` | The agent loop (`AgentRuntime.run()`) — turn orchestration, budgets, guard invocation, confirmation routing. Setup is decomposed into `parse_run_settings` (config), `_assemble_messages`/`_apply_brain_nudges` (prompt build), `_arm_delegate_gates`, `_verify_baseline`, `_seed_requirements`, `_build_guards` (registries), `_setup_scratch`; the turn loop calls `_maybe_compact`, `_turn_anchor`, `_run_model_turn`, and `_finish_run` does terminal bookkeeping. Dispatch gates, escalation closures and spawn plumbing live in the three modules below. |
| `runtime/run_state.py` | `RunState` — per-run mutable state (extracted from `run()` locals; pure data, no logic). |
| `runtime/run_setup.py` | `RunSettings` + `parse_run_settings` — per-run config resolution (budgets/compaction/sampling/parallel_tools, all loop_guard and agent thresholds, history/expansion/context caps) merged from runtime.yaml + run_overrides. The rationale comments live on the fields. |
| `runtime/plan_gate.py` + `tools/agent/egm.py` | Deterministic auto/plan/direct architect routing, harness-side autostart/fail-closed completion; Goldfish comprehension, independent adversarial reviews and implementation-readiness. |
| `runtime/skill_gate.py` | Trusted attachment/size/diagnosis triggers, policy-checked skill loading and bundled-resource rendering. Repeated failures enter through `DiagnosticSkillGuard`. |
| `runtime/dispatch_guards.py` | `DISPATCH_GATES` — the pre-execution tool-call gate pipeline (refusals, parse, rewrites, privacy/confirmation) + `DispatchGateContext` (gate config snapshots and the escalation helpers: auto-delegate, stuck-directive, todos sync). Registry order is the historical inline order. |
| `runtime/confirm_policy.py` | Opt-in scoped auto-approval rules (`confirmation.auto_approve_workspace_edits` for in-workspace writes/patches, and `confirmation.allow_command_prefixes` strictly for single metacharacter-free sandboxed `code.run` commands inside the workspace). Never bypasses privacy or cloud gates. |
| `runtime/spawn_service.py` | `SpawnService` (ctx.spawn) — child allowlist narrowing, sub-budget carving + parallel cost/token reservation ledger, resumable per-parent child sessions (`child_id`/`resume_id`, `session_info`/`update_session_meta`, monotonic privacy taint propagation), nested confirm/ask, cloud spawn gate, parent reconciliation; plus `_child_budget` and the nested-provider/event-forward helpers (re-exported from `loop.py`). |
| `runtime/turn_guards.py` | Pre/post-turn guard pipeline: stall ladder, budget/context pressure, `task_state` progress snapshots / stagnation advice, failure streaks, verify-arm, delegate nudge, wrap-up. Policy lives here. |
| `runtime/final_guards.py` | Final-answer gate + `apply_final_guards`: requirements `[must]`, deliverables, verify-the-delegate bounce, truncation, just-reply, `output_validation`. Rejections feed `loop_guard.max_rejections`. |
| `runtime/task_state.py` | `OutputSpec` final-answer format validation (`agent.output_validation`, JSON/words/decimals with `unverified` fallback) and bounded `TaskState` evidence fingerprints / progress snapshots (`agent.task_state`). |
| `runtime/workspace_io.py` | Symlink-safe regular workspace file read and atomic replace helpers (`open_regular`, `replace_regular` with `O_NOFOLLOW`). |
| `runtime/budget.py` | `Budget` + `BudgetExceeded` — iteration/cost/token/wall ceilings, child carve-outs. |
| `runtime/compact.py` + `runtime/context_compaction.py` | Whole-chat `/compact` vs. in-run tool-result compaction: stale-read dedupe, evidence-preserving log pruning, recency/pin protection and savings telemetry. `loop.py` invokes the latter. |
| `runtime/verify.py` | `VerifyMixin` — verify bounce, authored checks, fresh-context delegation review; module-level check sandbox (`run_check`/`run_authored_check`) + the git baseline plumbing (tree snapshots, detached baseline worktrees) shared by the delegate and the acceptance ledger. |
| `runtime/selector.py` | Per-run tool-set selection, frozen for prompt-cache stability. |
| `runtime/recall.py` | Owner-scoped memory/RAG prefetch (`auto_memory`, `capture_explicit`), distinctiveness-ranked term extraction, `min_overlap` quorum and Layer 3a local reranker gating before depth-0 turns; bounded excerpts, normal privacy taint and trace accounting. |
| `runtime/prewarm.py` + `web/prewarm.py` | Turn-1 static prefix cache pre-warm (1-token local completion on New Chat / project switch, cancelled when a real turn arrives). |
| `runtime/gate_prompt.py` + `runtime/worker_prompt.py` | Shipped vs `$JAYNET_DATA/custom/` prompt overlay loading, staleness detection and consolidation. |
| `runtime/slash.py` + `runtime/quick_reply.py` | Slash-command routing (`/help`, `/imp`, `/goal`, `/loop`, `/wgs`, `/llmwiki`, `/charter`, `/selftest`, `/<tool>`) and canned zero-token fast-path replies. |
| `runtime/selftest.py` | `/selftest` grammar, exact tool/skill scope resolution, and scoped run-prompt construction. |
| `runtime/subcall.py` | RLM primitive: mediated sub-LLM calls over a per-run Unix socket from sandboxed `code.run`. |

Note: `loop_guard` is a **config section**, not a module — its behavior is
split across `loop.py`, `dispatch_guards.py`, `turn_guards.py`,
`final_guards.py`.

## Model lifecycle & swapping (the core idea)

| File | What lives here |
|---|---|
| `runtime/process_manager.py` | `ProcessManager` — autostart/stop/monitor/restart of local model servers (llama.cpp, Saber, vLLM, radiance, whisper) and plugin sidecars with secret-scrubbed env (`scrub_env`) and full process-group teardown (`os.killpg()`). |
| `runtime/model_usage.py` | Per-process RAM, per-GPU VRAM, and model-artifact disk usage behind the admin process usage view. |
| `runtime/serving.py` | Serve primitives: launch/stop/wait-healthy, VRAM probes, port picking, litellm register/deregister, lazy GPU sidecar releasers (`register_gpu_releaser` / `release_gpu_daemons`). |
| `runtime/preset_store.py` | `PresetStore` — presets.db (SQLite), slot assignment (`resolve_slot`/`set_slot`), seeds from `presets/*.conf`; per-model harness profiles (`profile` column, `profile_for` alias resolution — §4b). |
| `runtime/serve_preset.py` | Flat KEY=VALUE preset parser (model path, MMPROJ, ALIAS, llama-server flags). |
| `runtime/boot_posture.py` | Serves `models.boot:` presets at startup. |
| `tools/model/catalog.py` | The swap brain: `model.list`/`model.use`, strength registry, unified local+cloud `route_strength`/`strength_plans` (honoring `model_scope`), fit-aware eviction planning (`need_shares`/`plan_eviction`), live-slot probing. |
| `tools/model/measure.py` | `model.measure` — records a preset's real per-card VRAM + RAM footprint into the catalog (hibernate-all, load, probe, restore) for the fit-aware scheduler. |
| `tools/serve/lifecycle.py` | Agent-facing `serve.*` tools (start/stop/list/status/health). |
| `scripts/start-model.sh` | Multi-backend server launcher (preset-DB mode or `--preset` headless); hands vllm/radiance/saber binaries off to `runtime/launch_argv.py`. |
| `scripts/saber-serve.sh` | Native Saber dispatcher (raises `ulimit -Sn 65536`, dispatches `SABER_MODEL` to unified checkout launchers, translates SIGTERM → process-group SIGINT). |
| `runtime/launch_argv.py` | Per-backend argv renderer — translates a preset `.conf` into vllm, radiance or Saber (8 model families: `27b`, `qwen4`, `flashnext`, `inkling`, `daisyrose`, `ripple`, `kolibri`, `occamy`) argv + env (llama argv stays in `start-model.sh`). |
| `scripts/brain-swap.sh` | CLI slot swap via `PUT /api/admin/preset-slots`. |
| `runtime/cloud_store.py` | DB-backed cloud catalog (including specialist strength tags); keys stay env-var names only. |
| `runtime/cloud_gate.py` | Cloud & model-scope gate — `chat_scope`/`model_scope` (`local` vs `all`), `guard_model_request`, and privacy/confirmation enforcement on anything landing on a cloud alias. |
| `tools/llm/cloud_models.py` | `llm.call` — the approval-gated cloud escalation tool. |
| `plugins/jev/` + `plugins/clm/` | Decision-model sidecars (jevify / Contrastive-LM) for fast strength routing; `manage_sidecar` lets the process manager own them. |
| `config/litellm.yaml` | Proxy **seed** — the live catalog is in presets.db and re-rendered to `$JAYNET_DATA/litellm.yaml`. |

Key insight for readers: the loop only ever talks to **stable aliases**
(`local-orchestrator`, `local-specialist`) on the LiteLLM proxy. A swap
changes which model server process sits behind the alias — the agent, the
prompt cache and in-flight runs never notice.

## Tools

| File | What lives here |
|---|---|
| `runtime/tool_base.py` | The contract: `Tool`, `ToolResult`, `ToolContext`, path-root confinement, `role_sampling`, `Tool.gpu_exclusive`, `empty_lookup_is_private()`, and `scrub_env`. |
| `runtime/caveman.py` | Scoped Caveman Compression instructions for reasoning, handoffs and model-to-model calls. |
| `runtime/registry.py` | Auto-discovery of `tools/<ns>/<verb>.py`, custom layer, connector instances. |
| `runtime/confirm.py` | Confirmation providers (web future, TTY fallback). |
| `tools/` | ~40 namespaces, one dir each — `agent/`, `code/`, `fs/`, `git/`, `web/`, `memory/`, `rag/`, `kg/`, `chain/`, `skill/`, `model/`, `serve/`, `specialist/`, `council/`, `mcp/`, `browser/`, `llm/`, `eval/`, … |

Handoff: [../handoffs/tools.md](../handoffs/tools.md). Privacy/taint is
config-driven (`privacy:` in runtime.yaml) with enforcement in
`loop.py` + `cloud_gate.py`.

## Skills, chains, plugins

| File | What lives here |
|---|---|
| `runtime/skills.py` | Skill discovery (frontmatter), layered user + custom + plugin + built-in skills (`user > custom > plugin > builtin`). |
| `runtime/user_library.py` | Locked atomic JSON persistence (with `.corrupt.*` quarantine) for per-user prompt templates, personas, and personal HTTP MCP servers under `$JAYNET_DATA/user-custom/<owner>/`. |
| `tools/mcp/user_mcp.py` | Non-admin personal remote HTTP MCP tools (`user_mcp.list` / confirmation-gated `user_mcp.call`), strictly owner-scoped and SSRF-checked. |
| `skills/<name>/SKILL.md` | Shipped playbooks; `shape:`/`checkpoints:` turn one into an enforced procedure. |
| `runtime/hooks.py` | Hook registry plugins implement against. |
| `runtime/plugins.py` | Plugin lifecycle: scan/load, hot `enable_live`/`disable_live`, routes registration. Manifest: `plugin.yaml`. |
| `plugins/graphify/` | The reference plugin shape (hooks + routes + tools + skills). |
| `plugins/h5i/session_id.py` | Validated, owner-scoped h5i browser session IDs shared between tools and `on_run_end` cleanup. |
| `tools/chain/engine.py` | Chain engine — its module docstring is the semantic reference. |
| `runtime/connectors.py` + `tools/connector/` | Connector state + declarative YAML connector builder (`.jayconn`). |
| `runtime/jaypack.py` | `.jaypack` export/import bundles. |

Handoffs: `skills.md`, `chains.md`, `plugins.md`, `connectors.md` in `handoffs/`.

## Web layer

| File | What lives here |
|---|---|
| `web/server.py` | `create_app()` — wiring: runtime, preset overlay, auth middleware, route modules. Plugin routes register **last** (core wins). |
| `web/routes_run.py` | Chat send + SSE stream, slash commands, `/goal`, voice. |
| `web/routes_chats.py` | Saved chats, current chat, flags. |
| `web/scheduler_runtime.py` | Scheduled-prompt dispatcher: launch-time gate revalidation, startup recovery, no-overlap ticks, and outbox delivery. |
| `web/trigger_runtime.py` · `runtime/trigger_store.py` | Fail-closed arXiv observe polling; immutable trigger events and deterministic decisions, never agent work. |
| `web/routes_admin.py` | `/api/admin/*` — config, presets/slots, backup, HF downloader, services. |
| `web/routes_procs.py` · `web/routes_plugins.py` · `web/routes_connectors.py` · `web/routes_schedules.py` · `web/routes_projects.py` · `web/routes_uploads.py` · `web/routes_api_v1.py` · `web/routes_pages.py` | Feature route modules: process/server control & logs, live plugin toggles, connectors, schedules, projects, uploads, v1 API and page rendering. |
| `web/routes_studio.py` | Admin Studio authoring (skills/chains/tools/evals) + jaypack. |
| `web/routes_user.py` · `web/routes_user_extra.py` | Per-user Library (skills, chains, prompts, personas, personal HTTP MCP), custom instructions, Memory & RAG Knowledge UI, self-service schedules, chat feedback/search/meta/bulk, and the 1-click model switcher. |
| `web/routes_openai.py` | OpenAI-compatible `/v1/models` and `/v1/chat/completions` (sync + SSE) authenticated with per-user `jn_…` tokens. |
| `web/routes_eval.py` | `/api/admin/evals/*` + flag→make-test + procedure mining (`runtime/procedure_miner.py`). |
| `web/routes_brain_overlays.py` | Proposal accept plus per-brain overlay history/rollback routes. |
| `web/auth.py` | `UserStore` (users.db), TOTP, lookup-prefixed backup codes, sessions, API token revocation on password change / logout-all, throttling. |
| `web/store.py` | `ChatStore` (including atomic scheduled-chat append), `FlagStore`, `ReportStore`, `ScheduleRunStore` (chats.db). |
| `web/goals.py` | Goal supervisor (multi-run `/goal` loop with judge double-check). |
| `web/watchdog.py` | Run coroner — post-mortems for distressed runs. |
| `web/static/app.js` · `web/static/library.js` | No-build frontend: chat/SSE/artifact-preview/mobile-viewport logic (`app.js`) and shared visual Skill/Chain/Prompt/Persona/MCP builders (`library.js`). Cache-bust via `?v=N` in `index.html`. |

Handoff: [../handoffs/web-ui.md](../handoffs/web-ui.md).

## Evals

| File | What lives here |
|---|---|
| `runtime/eval_cases.py` | Case YAML schema + layered loading. |
| `runtime/eval_runner.py` | The harness: run_case/run_suite, judge, container sandboxing, expectation checkers, proposals. |
| `runtime/eval_store.py` | eval.db — results, proposals, harness experiments, strength matrix. |
| `runtime/eval_privacy.py` | Automated BrowseComp public-research isolation (`Auto` / `Standard only` / `Require verified BrowseComp`): canonical CSV hash check, confined scratch workspace, non-executable local tool guard, and privacy/interruption summaries. |
| `plugins/benchlab/` | Benchmark importer (`importer.py`, `tools/bench.py`, `routes.py`, `archive.py`): Terminal-Bench 4.1 (Harbor), BrowseComp, and BFCL v4 per-category import preview and hash-verified archive/restore. |
| `runtime/harness_experiments.py` | Admin-only Propose–Probe–Compose experiments; validated run-scoped overlays and evidence. |
| `runtime/brain_overlays.py` | Append-only per-preset snapshots, merge/config composition, idempotent accept and copy-on-rollback. |
| `runtime/eval_stats.py` | Wilson intervals, McNemar pairing. |
| `runtime/trace.py` | trace.db — per-step trajectory log (eval evidence source). |
| `evals/*.yaml` | 56 shipped cases + `judge-calibration.json`. |

Docs: [admin.md](admin.md#eval) · [testing.md](testing.md#eval-harness--gate-prompt).

## Config

| File | What lives here |
|---|---|
| `runtime/config_loader.py` | YAML load, path anchoring to JAYNET_HOME/DATA. |
| `runtime/config_schema.py` | Pydantic section validation. |
| `runtime/config_check.py` | Boot-time typo guard. |
| `runtime/config_help.py` + `config/config-help.yaml` | One-line help for the admin Config UI (both directions test-enforced). |
| `runtime/env.py`, `runtime/paths.py` | `JAYNET_*`/`ORCH_*` dual env read, canonical paths. |
| `~/.config/jaynet.env` | Secrets (template: `example_configs/jaynet.env.example`); DBs store env-var *names*, never keys. |

## Memory & state

| Store | Owner |
|---|---|
| trace.db | `runtime/trace.py` |
| eval.db | `runtime/eval_store.py` |
| presets.db (presets, slots, cloud models, brain overlay versions) | `runtime/preset_store.py`, `runtime/cloud_store.py`, `runtime/brain_overlays.py` |
| chats.db (chats, flags, reports, schedule history, durable work/attempts/outbox, trigger decisions) | `web/store.py`, `runtime/work_store.py`, `runtime/trigger_store.py` |
| users.db (users, sessions, goals) | `web/auth.py` |
| Persistent agent memory (SQLite `porter unicode61` FTS5, tiered `AND`→`OR` + tag boost, `min_overlap`, Layer 3a reranker gate) | `tools/memory/store.py` |
| Working notes | `tools/agent/note.py` |
| Todos (per-run) + acceptance ledger (`ledger.json`) | `runtime/todos.py` + `tools/agent/todos.py` (checks run in `runtime/dispatch_guards.py` via `runtime/verify.py`) |
| Projects | `web/projects.py` |
| Scheduler | `runtime/scheduler.py`, `runtime/work_store.py`, `runtime/trigger_store.py`, `web/scheduler_runtime.py`, `web/trigger_runtime.py` |
| KG / RAG / research | `tools/kg/graph.py`, `tools/rag/store.py`, `tools/research/loop.py` |

## Scripts

| File | What it is |
|---|---|
| `scripts/setup.sh` | Idempotent installer (venvs, jaynet.env, systemd units). Does NOT build llama.cpp or pull models. |
| `scripts/quickstart.sh` | Minimal try-out: prebuilt pinned llama.cpp + one GGUF. |
| `scripts/pull-model` | HF GGUF pulls over `runtime/hf_pull.py`. |
| `scripts/orch` | CLI driver (runs, traces, `--list-tools`). |
| `scripts/screenshot_pages.py` | Headless console screenshots → `screenshots/`. |
| `scripts/backup.sh` + `runtime/backup.py` | Data-dir backup (systemd timer). |
| `scripts/build_tools.sh` | Builds llama.cpp, vLLM, radiance, Saber and Strata into versioned prefixes. |
| CI / release / hygiene | `gen_catalog.py`, `gen_rails.py`, `check_doc_tools.py`, `check_complexity.py`, `check_mypy.sh`, `check_prompt_size.py`, `check_ruff_hygiene.sh`, `tag_release.py`, `prune-containers.sh` |
| Bench/diag | `bench_context.py`, `ctx-cost.py`, `route_bench.py`, `eval-peek.py`, `eval-delta.sh`, `run_timing.py`, `tool_value.py` |
| Live-ops | `slash-run.py` — fires a slash command at the live API, streams the run, auto-approves confirmations (built for long gated ops like `model.measure`) |

## Things that surprise people

- The agent loop is one big file **on purpose** — turn orchestration stayed in
  `loop.py` when state moved to `run_state.py`, config parsing moved to
  `run_setup.py`, and guard *policy* moved to `dispatch_guards.py`,
  `turn_guards.py`, and `final_guards.py`.
- Prompts are layered: shipped `prompts/*.md` stay git-pristine; live edits
  land as overlays in `$JAYNET_DATA/custom/` and win while present.
- Cloud-model truth lives in presets.db, not in `config/litellm.yaml`.
- There is no `model.switch` tool — swapping is `model.use`.
