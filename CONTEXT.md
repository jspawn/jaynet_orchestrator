# CONTEXT.md — code-facing glossary for AI-assisted dev sessions

Read this before making changes. It maps the domain terms to where they live
in the code, so edits land in the right layer. User-facing vocabulary (what
the admin console calls things) lives in `docs/glossary.md` — keep both in
sync when a term changes meaning; do not duplicate prose.

## Layers (respect them — this is the architecture's main rule)

- `runtime/` — the harness core. No web imports, no FastAPI. Everything
  web-facing is injected (`on_event`, `confirm_provider`, hooks like
  `eval_runner.set_disabled_hook`).
- `web/` — FastAPI + SSE. `web/server.py:create_app` builds the shared state
  namespace (`s`) and registers `web/routes_*.py` in a fixed order.
- `tools/` — plugin-discovered tool implementations (`<ns>/<name>.py` →
  `ns.name`). Tools only see a `ToolContext`, never the runtime.
- `skills/` — markdown instruction packs the model loads mid-run via
  `skill.load`. Not code.
- `evals/` — behavioural test cases (YAML) played through the real loop.

## Runs & the loop

- **Run** — one `AgentRuntime.run(...)` call (`runtime/loop.py`). Identified
  by `run_id`; events stream through `EventBus` to SSE. Per-run settings
  parse into `RunSettings` (`runtime/run_setup.py`); loop-carried mutable
  state lives in `RunState` (`runtime/run_state.py`). Rails: the pre-exec
  tool-call gate pipeline `DISPATCH_GATES` in `runtime/dispatch_guards.py`,
  plus the registered guard classes — `PRE_TURN_GUARDS` / `POST_TOOL_GUARDS`
  in `runtime/turn_guards.py`, `FINAL_ANSWER_GUARDS` in
  `runtime/final_guards.py` (firing order is load-bearing, capped by
  `agent.max_bounces_per_answer`). Each guard application also emits a
  uniform `guard_fired` event.
- **Iteration** — one model turn inside a run. Budgets (`runtime/budget.py`)
  cap iterations / wall clock / cost / tokens; **0 = unlimited** everywhere.
- **Brain** — the model driving the loop (`runtime.model`, default alias
  `local-orchestrator`). `/imp` sets a per-user override.
- **Specialist** — secondary model the brain calls via `llm.call` /
  `agent.spawn` (alias `local-specialist`).
- **Alias** — LiteLLM model name; resolved via
  `tools/llm/cloud_models.py:resolve_model_alias`. Code never passes file
  paths to models.

## Models & serving

- **Preset** — a model description in the DB catalog
  (`runtime/preset_store.py`): alias, port, GPU, `.conf` (backend-typed:
  llama.cpp, Saber, vLLM, or radiance via `runtime/launch_argv.py`) or a
  **remote_host** (an adopted LAN server — probe only, never launched).
- **Boot slot** — `config.models.slots`: `brain`, `specialist`,
  `specialist2`, `specialist3`, `embed`, `rerank`; empty string = slot
  disabled. Process names mirror slot names.
- **Boot posture** — `runtime/boot_posture.py`: at startup, make the served
  models match the configured slots (via `model.use`), never fatal.
- **Eviction planner / swap-back** — `tools/model/catalog.py`
  `plan_eviction`/`evict_records`/`restore_evicted`: `model.use(swap:true)`
  frees the target port AND every pinned GPU (multi-card presets included);
  `specialist.delegate` may evict the brain (`include_brain`) and restores the
  evicted set after the child run (`models.swap_back`, default on).
- **Managed processes** — `runtime/process_manager.py`, wired in
  `web/routes_procs.py`. Startup/shutdown hooks are appended to
  `s.startup_hooks`/`s.shutdown_hooks` and run by the lifespan in
  `create_app` (no `app.on_event` — deprecated).

## Confinement & privacy (do not loosen without an explicit ask)

- **work_root** — the only directory `fs.*`/`code.*` tools may touch. A
  project's files dir when a project is active, else the per-chat scratch
  (`_scratch_root` in `web/server.py`), else a per-run sandbox.
- **Taint** — `share_private=False` + private tool output marks a
  conversation tainted; cloud models are blocked while tainted
  (`runtime/cloud_gate.py`, `config.privacy.remote_llm_tools`).
- **Confirmation gate** — tools with `requires_confirmation` need the
  provider's approval (`runtime/confirm.py`); web runs use the Web provider,
  unattended/eval runs auto-deny (except sandbox-confined `fs.write/fs.edit`).
- **Capability tier** — `Tool.admin_only` (`runtime/tool_base.py`, audit
  Tier 1): an intrinsic floor for lifecycle/host-control tools. Non-admin
  runs never see the tool (selection), can't call it (dispatch gate,
  `runtime/loop.py`), and can't reach it via slash (`runtime/slash.py`) —
  independent of the `security.admin_only_tools` config list, which stays as
  the operator's way to restrict MORE tools. `tests/test_tool_tiers.py`
  requires the flag (or a justified exception) on any tool that spawns host
  processes.

## Persistence (all under `$JAYNET_DATA`, never git-managed)

- `trace.db` — every run's events (operational, retention-pruned).
- `eval.db` — eval results + improvement proposals, long-term
  (`runtime/eval_store.py`). `brain` labels a run's model/variant;
  `benchmark=1` marks benchmark reps (excluded from default statistics).
- `presets.db` — preset catalog/slots plus `preset_overlay_versions`: complete
  per-brain snapshots of accepted eval lessons (`runtime/brain_overlays.py`).
  Active-slot resolution, append-only history and copy-on-rollback; never use
  the first preset sharing a slot alias.
- `chats.db` (`web/store.py`) — chats, flags, coroner reports, schedule run
  history (`schedule_runs`).
- `schedules.json` (`runtime/scheduler.py`) — prompt schedules (one-shot /
  interval / 5-field cron, owner-scoped, optional project workspace). The
  web server ticks and fires them (`web/routes_procs.py`); non-admin owners
  need the `schedules_allowed` flag (Admin → Users) to create any.
- `users.db` (`web/auth.py`) — users, API tokens, config overrides
  (admin-persisted `runtime.yaml` overrides layered at boot).

## Customization layers (user data shadows shipped defaults)

- **Custom layer** — `$JAYNET_DATA/custom/`: skills, chains, connectors,
  tools, evals, tool description overrides. Custom wins on id clash;
  builtins stay pristine.
- **Gate prompt** — the system prompt. Shipped at
  `prompts/orchestrator-gate.md`; a live overlay shadows it at
  `$JAYNET_DATA/custom/<same-name>` (`runtime/gate_prompt.py`). Legacy global
  proposals append dated bullets under `<!-- eval-proposals -->`; new
  brain-scoped proposals use `preset_overlay_versions` instead.
- **Dispatch prompt** — the lean variant (`orchestrator.dispatch_prompt`,
  shipped `prompts/orchestrator-dispatch.md`) used INSTEAD of the gate
  prompt when `tools.code.brain_mode: dispatch` (the dispatch gate rejects
  the brain's inline source edits, so the do-it-yourself doctrine is dead
  weight). Both prompts load at init; the pick happens per run in
  `_system_prompt` with the same predicate as the dispatch gate, so slot
  moves and config edits apply without a restart. Same overlay convention.
- **jaypack** — `runtime/jaypack.py`: export/import bundle for
  skills/chains/connectors/tools/evals (Studio tab), plugins and presets
  (Models → Presets).

## Plugins (optional capability bundles)

- **Plugin** — a directory with `plugin.yaml` under `plugins/` (repo
  builtins, default disabled) or `$JAYNET_DATA/plugins/` (installed, default
  enabled; same name shadows builtin). Loaded at startup by
  `runtime/plugins.py`; disabled or missing-dep plugins are never imported.
  Toggle via Admin → Studio → Plugins (persisted as a config override and
  applied live via `enable_live`/`disable_live`; only new pip dependencies
  need a restart).
- **Hook** — `runtime/hooks.py`: the ONLY core↔plugin seam. Plugins provide
  functions named after `HOOK_NAMES` (`augment_project_context`,
  `project_tools`, `on_project_delete`, `on_project_file_changed`,
  `on_run_end`, `rag_excerpt`, `route_request`); core fires them wrapped in
  try/except. A plugin never imports `web/*`.
- **Graph (per project)** — the graphify plugin (`plugins/graphify/`):
  wraps the graphify CLI over a project's `files/`, output at
  `<project>/graphify-out/` (dies with the project). `graph.*` tools are
  `private=True`; the semantic pass goes through `plugins.graphify.model`
  (local alias by default).

## Eval harness

- **Case / suite / benchmark** — `runtime/eval_cases.py` (YAML schema),
  `eval_runner.run_suite` (sequential, cost-capped, `should_stop` = admin
  cancel), benchmark = same suite × N variants (model + sampling) recorded
  under each variant's label.
- **Judge / driver** — one-shot cloud calls in `eval_runner` (fallback
  `local-specialist`); judge grades + classifies failures into proposals.
  Nothing auto-applies — proposals wait for an admin accept in
  `web/routes_eval.py`.

## Conventions

- Subprocesses and fire-and-forget asyncio tasks go through
  `runtime/proc.py`: `run()` (process-group kill on timeout, no leaked
  children) and `spawn_background` / `shutdown_background` (tracked tasks,
  cancelled on shutdown, same-loop only). Never hand-write
  `wait_for(communicate())` or bare `asyncio.create_task`.

- Tests: `tests/`, run `.venv/bin/python -m pytest tests/ -q`. Hermetic —
  they monkeypatch `runtime.paths` to tmp dirs; never touch real `$JAYNET_DATA`.
- Comments carry audit references (`audit B5`, `S2`, …) — keep them; they
  record why a guard exists.
- Env vars: `JAYNET_*` (`ORCH_*` still read as a deprecated fallback —
  one warning per process per name, `runtime/env.py:env`),
  loaded from `~/.config/jaynet.env` (`runtime/env.py:load_env_file`,
  `setdefault` — real env always wins). CLI entry points (`scripts/orch`)
  self-bootstrap: re-exec into the checkout's `.venv` and load that env file
  before importing runtime modules.
