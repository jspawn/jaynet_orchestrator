# Testing

*Contributors — the test-suite layout: what every file covers.*

The pytest suite (~3,300 tests across 251 test files, no network, ~35 s with
`-n 2`). For the in-agent `test.run`
harness (the tool the model uses to run tests inside a project), see
[testing-harness.md](testing-harness.md) — this page is about JayNet's own
suite.

## Running it

```bash
cd <checkout>
.venv/bin/python -m pytest tests/ -q -n 2            # full suite (CI mode)
.venv/bin/python -m pytest tests/test_verify.py -q   # one file
.venv/bin/python -m pytest tests/ -k voice -x        # by keyword, stop on first failure
```

Any venv with `requirements.txt` + `requirements-web.txt` +
`requirements-test.txt` works — the checkout's own `.venv` is the usual one.

## Conventions

- **No network, ever** — HTTP is monkeypatched; models are stubbed
  (`runtime.run` is faked in the web fixtures).
- **No cross-test imports** — helpers are copied, not shared.
- Comments short and plain; one behavior per test.

Fixtures (`tests/conftest.py`):

| Fixture | Gives you |
|---|---|
| `project` / `config` / `ctx` | a tmp project tree, a minimal runtime config, a ToolContext factory (`ctx(work_root=…)`) for calling tools directly |
| `git_repo` | `project` as a committed git repo |
| `web_app(env=…)` | in-process FastAPI app on throwaway dirs (loads the real `config/runtime.yaml`, preset paths rewritten to this checkout) |
| `web_client(app)` | logged-in httpx client over ASGI (`async with … as c:`) |
| `record_run(app)` | captures the kwargs `runtime.run` is called with |

## What the files cover

The tables below highlight the anchor suites by subsystem (not every single
`test_*.py` file — run `ls tests/test_*.py` for the full 251-file inventory).

### Agent loop & budgets

| File | What it pins |
|---|---|
| `test_loop_regressions.py` (265) | the regression battery: rejected tool calls, cancel, budget stops, compaction edge cases |
| `test_budget.py` | token accounting — cached prompt tokens at reduced weight |
| `test_agent_budget.py` | sub-agent (agent.spawn) budget assembly + clamping |
| `test_model_concurrency.py` | per-backend model-call concurrency gate |
| `test_tool_timeout.py` | a blocking tool is cancelled, the run continues |
| `test_compact.py` · `test_salience_compaction.py` · `test_context_compaction.py` | /compact slicing; pinned results survive; stale-read dedupe, slice/write safety, evidence-preserving log pruning and savings telemetry |
| `test_anchor_placement.py` · `test_progress_and_signals.py` | working anchors, note.set scratchpad, no-progress breaker |
| `test_todos.py` | the harness todo list: TodoList state machine + caps, the `todos` tool, snapshot events (no-change → no re-emit), anchor re-injection placements, opt-in child sync, architect `_parse_units` |
| `test_ledger.py` | the acceptance ledger: check declaration syntax, checks at done-transition, the `verify` action, harness-set `verified`, proof invalidation after later writes, open_must gate semantics, ledger.json round-trip + criterion-gated hydration, opt-in commit-on-verify with red→green baseline |
| `test_model_profiles.py` | per-model harness profiles (§4b): profile validation + store migration + alias resolution, think-strip families, reasoning-budget override, parse_run_settings compaction/anchor/sampling layering, model-aware role_sampling |
| `test_brain_overlays.py` | versioned per-brain overlays (§4c): append-only snapshots, idempotent accept, stale-base refusal, rollback, active-slot isolation, config precedence, brain-scoped dedup and eval provenance |
| `test_turn_body.py` | model-turn body; thinking-switch gating — `chat_template_kwargs` only for llama backends or caps.thinking opt-in; trusted request fallback controls |
| `test_strength_route.py` | catalog-priority strength chains, same-strength load failover, verified-live request targets, preferred-brain-last routing and swap restoration |
| `test_optimizations.py` · `test_sampling.py` | context/latency optimizations, specialist.delegate; per-run sampler merge |
| `test_architect.py` | the architect pipeline: plan → review → arbitrate/refine → execute (incl. `todos_sync` executor handoff); EGM independent reviews and readiness fail-closed |
| `test_plan_gate.py` | deterministic auto/plan/direct routing, risky-work override, harness-side architect completion/failure, no parent-model fallback |
| `test_procedure_selector.py` | shape-procedure checkpoints plus attachment, document-size and repeated-failure skill gates, policy exclusions and resource paths |
| `test_coding_flow.py` | the coding flow: repo map / project instructions (`context_pack`), the verify baseline "not worse" acceptance, `specialist.delegate` isolated worktrees (create/report/auto-clean), per-unit architect verify, spawn `work_root_path` confinement |
| `test_recall.py` | explicit memory capture without duplicate writes, automatic substantive-query recall, privacy/allowlist caps and a real memory round-trip across isolated runs |
| `test_task_state.py` · `test_unverified_completion.py` | `OutputSpec` / `OutputValidationGuard` (JSON/words/decimals + `unverified` completions on sync/SSE OpenAI & native paths) and `TaskStateGuard` progress snapshots / stagnation advice |
| `test_ergonomics_upgrades.py` · `test_v1641_audit_fixes.py` · `test_v1651_review.py` | scoped confirmation policies (`confirm_policy`), resumable `child_id`/`resume_id` sub-agents + isolated worktree reuse, reactive job notifications, workspace/account isolation and security hardening |
| `test_empty_lookup_privacy.py` · `test_gpu_swap_hygiene.py` | empty read-only lookup privacy non-tainting; lazy GPU sidecar release before swaps and GPU-exclusive tool serialization |

### Web, API & chats

| File | What it pins |
|---|---|
| `test_api_contract.py` | the stable API shapes (docs/api.md) — breaking one is a release decision |
| `test_version.py` | version surfaces in /api/health + admin status |
| `test_voice_chat.py` | /api/voice chat mode (`voice:false`) branching + IDOR safety |
| `test_web_regressions.py` · `test_current_chat.py` | chat ownership rules; the unsaved chat follows the user across devices |
| `test_outputs_traversal.py` | path-traversal guards on client-controlled ids |
| `test_flags.py` · `test_watchdog.py` | flag-for-debugging flow; the run coroner's trigger + reports |
| `test_goal.py` | /goal store, grammar, supervisor loop |
| `test_imp.py` · `test_slash.py` · `test_wgs.py` · `test_wiki.py` · `test_charter.py` · `test_selftest_command.py` | /imp, slash-command parsing/execution, /wgs, /llmwiki, /charter, scoped /selftest |
| `test_project_fileops.py` | project/scratch file ops behind the file manager |
| `test_confirmation_gate.py` | unattended runs must deny, never hang on a TTY prompt |

### Tools — files & code

| File | What it pins |
|---|---|
| `test_workspace.py` | fs.* confinement to the run's work roots |
| `test_fs_find.py` · `test_fs_resolve_hint.py` · `test_fs_diff.py` | find/resolve hints; edit/write diffs (the chat's inline diff badges) |
| `test_code_tools.py` · `test_code_exec_coverage.py` | code.run/patch/symbols/tree/deps; merged code.run python mode (via the code.execute alias) sandbox + container command construction, the persistent per-run workspace, output spill, and the firejail `/tmp` `--whitelist` fix |
| `test_subcall.py` | the mediated `llm_query` seam: grants, budget billing, taint/model policy, stale-socket sweep |
| `test_context_stage.py` | context.stage: oversized text → content-hashed workspace file, path confinement |
| `test_git_ops.py` | git remote/working-tree ops and worktrees |
| `test_lint_and_trace.py` | lint.run, trace.query, trace content gating |
| `test_pdf_create.py` · `test_deliver_files.py` | dependency-free pdf.create; deliver.files confinement |

### Tools — web & research

| File | What it pins |
|---|---|
| `test_web_fetch_guards.py` · `test_web_request.py` | SSRF guards: loopback/link-local rejected, redirect hops re-checked |
| `test_web_search_priority.py` | backend order: SearXNG (local) → cloud fallbacks |
| `test_web_crawl.py` · `test_web_extract.py` · `test_browser.py` | bounded crawl, extraction sub-agent, shared browser session |
| `test_arxiv_coverage.py` · `test_research.py` · `test_docs_summarize.py` | arxiv parsing; research.* state spine; docs.summarize rollups |

### Knowledge, chains & integrations

| File | What it pins |
|---|---|
| `test_memory_coverage.py` · `test_kg_coverage.py` | memory.* FTS5 round-trips; kg entity/relation graph |
| `test_rag_confinement.py` | rag.index confined to work roots like fs.* |
| `test_chains.py` | chain.list / chain.run pipelines |
| `test_mcp.py` · `test_connector.py` | MCP bridge; declarative API connectors |

### Models, serving & verification

| File | What it pins |
|---|---|
| `test_preset_store.py` · `test_cloud_store.py` | preset catalog DB (+ JAYNET_HOME-relative seed paths, endpoint URLs, backend/caps); cloud catalog + keyless-proxy render |
| `test_model_alias.py` · `test_model_alias_sync.py` | alias resolution; cross-config consistency (litellm ↔ runtime ↔ costs) |
| `test_model_catalog.py` · `test_specialist_strengths.py` | model.list/model.use on local + adopted endpoints (multi-model matching, auth reporting); strengths in the system prompt |
| `test_llm_call_coverage.py` · `test_spawn_model_resolution.py` | llm.call shaping; agent.spawn model resolution |
| `test_serve_lifecycle.py` · `test_boot_posture.py` · `test_process_manager_stats.py` | serve.start/stop; boot posture; MTP stats parsing |
| `test_pid_reuse_guards.py` | job.cancel/serve.stop verify process identity |
| `test_start_model_sh.py` · `test_launch_argv.py` · `test_saber_serve.py` · `test_saber_occamy_native.py` | multi-backend launcher (`llama`, `vllm`, `radiance`, `saber`), Occamy W4A8/W4A8-MTP and native Saber dispatch |
| `test_verify.py` · `test_verify_gate.py` · `test_verify_env.py` | verify.* scoring; verifier-gated termination; check-command env |
| `test_council.py` · `test_eval_compare_coverage.py` | council.debate flow; eval.compare |
| `test_ops.py` | ops.run allowlist + metachar rejection |
| `test_scheduler.py` · `test_job_wait.py` | schedule.* parsing/store/scoping; conditional occurrence advancement; job.wait poll exemption |
| `test_work_store.py` · `test_scheduled_chat.py` · `test_scheduler_web.py` | durable work transitions, crash recovery, no-overlap dispatch, idempotent chat outbox, concurrent completion safety |
| `test_trigger_store.py` · observe tests in `test_scheduler_web.py` | baseline/would-accept dedupe, immutable decisions, source/actor gates, pause-during-fetch, and proof that observation creates no agent work |
| `test_trace_mine.py` | trace.mine sequence extraction + safety flags |

### Eval harness & gate prompt

| File | What it pins |
|---|---|
| `test_eval_harness.py` | the behavioural runner (`test_shipped_seeds_all_valid` verifies all 56 shipped `evals/*.yaml` cases load cleanly): expectation checks read the structural `tools_used` (hint-less + >14-call runs) and report rubric-required tools missing from the run's allowlist as a case/toolset problem; the eval toolset (sandbox-confined `fs.write`/`fs.edit` auto-approved, other gated tools out, `llm.call` in while the confirm gate can deny it); memory/RAG sandbox redirect, isolated turns with persistent stores, $-only budgets, judge state block + JSON-retry, judge fallback; the deterministic grading keys (`answer_exact_any` GAIA normalization, `checker` scripts) and the container-case lifecycle (preflight skip, start/exec/stop, tools_patch routing) |
| `test_eval_routes.py` | the eval admin API: case CRUD/validate, local-only draft + make-test, the single-suite lock, proposals accept/reject, brain-overlay accept/retry/history/rollback, harness-experiment routes |
| `test_harness_experiments.py` | Propose–Probe–Compose sequencing, two-cycle overlay carry-over, repetition/cancellation, singular/canonical overlay validation and isolation, evidence-classified lesson retrieval, regression rejection, editor retry with cumulative usage, unprobed-target refusal, atomic brain-overlay proposals |
| `test_eval_stats.py` | eval.db statistics — KPIs, per-case flakiness, A/B period compare |
| `test_gate_prompt.py` | the gate-prompt overlay — shipped vs overlay load, save, revert |

### Studio, registry & skills

| File | What it pins |
|---|---|
| `test_discovery.py` | every tool is discovered under its expected name |
| `test_registry_extra.py` · `test_studio_layers.py` | the custom layer (JAYNET_DATA/custom) loading + precedence |
| `test_studio_routes.py` | Studio admin API CRUD |
| `test_jaypack.py` | .jaypack export/import round-trips |
| `test_caveman.py` | Caveman scope switches and prompt boundaries; subcall/council/review integration; exact output is never post-processed |
| `test_skills_catalog.py` | every skill has a non-empty description |
| `test_privacy_source_of_truth.py` | privacy flags live on the tools, not config copies |
| `test_plugins.py` · `test_plugin_hotreload.py` | plugin loader: manifest, layer precedence, dep/version gates, hook isolation, live enable/disable |
| `test_plugin_hooks_web.py` | hook firing on project file/delete + prompt prefix hook text |
| `test_graphify_plugin.py` · `test_benchlab_plugin.py` · `test_plugin_h5i.py` · `test_imagegen_plugin.py` · `test_omnivoice_plugin.py` · `test_pageindex_plugin.py` · `test_jev_plugin.py` · `test_clm_plugin.py` | bundled plugin lifecycles, tools, hooks, routes and security bounds |
| `test_benchlab_podman_integration.py` | benchlab full mode on real rootless podman: container exec, state persistence, artifact out, cleanup |

### Protocol, security, rails & CI gates

| File | What it pins |
|---|---|
| `test_protocol_v1.py` | Protocol v1 envelope and all 49 event kinds |
| `test_tool_tiers.py` | `Tool.admin_only` intrinsic capability tier and process-spawning completeness sweep |
| `test_guard_ablation.py` · `test_bash_control_variant.py` · `test_cache_telemetry.py` | `guards_off` rail ablation, bash-only benchmark control arm, prefix-cache telemetry |
| `test_static_cache_buster.py` · `test_config_help.py` · `test_config_schema.py` | `?v=` cache busters on web static assets, config-help coverage, pydantic schema validation |

### Install & config

| File | What it pins |
|---|---|
| `test_config_check.py` | the runtime.yaml typo guard |
| `test_audit_config.py` | audit fixes: relative-path anchoring (JAYNET_HOME/JAYNET_DATA), keyless LiteLLM mode, and the `tools.code.container` strip that keeps container mode eval-runner-only |
| `test_pull_model.py` | pull-model filtering/selection/download layout |
