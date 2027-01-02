# Testing

*Contributors — the test-suite layout: what every file covers.*

The pytest suite (~3,200 tests across 191 test files, no network, ~30 s with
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
`test_*.py` file — run `ls tests/test_*.py` for the full 191-file inventory).

### Agent loop & budgets

| File | What it pins |
|---|---|
| `test_loop_regressions.py` (263) | the regression battery: rejected tool calls, cancel, budget stops, compaction edge cases, GPU-exclusive tool serialization |
| `test_budget.py` | token accounting — cached prompt tokens at reduced weight; wall-clock liveness extensions |
| `test_agent_budget.py` | sub-agent (agent.spawn) budget assembly + clamping |
| `test_model_client.py` | model-turn retries/streaming/served-model tracking; per-backend model-call concurrency gate; keyless LiteLLM auth headers |
| `test_tool_timeout.py` | a blocking tool is cancelled, the run continues |
| `test_compact.py` · `test_context_compaction.py` | /compact slicing; pinned results survive; stale-read dedupe, slice/write safety, evidence-preserving log pruning, savings telemetry, and `context.stage` |
| `test_anchor_budget.py` · `test_progress_and_signals.py` | working anchor placement & budget injection, note.set scratchpad, no-progress breaker |
| `test_todos.py` | the harness todo list: TodoList state machine + caps, the `todos` tool, snapshot events (no-change → no re-emit), anchor re-injection placements, opt-in child sync, architect `_parse_units` |
| `test_ledger.py` | the acceptance ledger: check declaration syntax, checks at done-transition, the `verify` action, harness-set `verified`, proof invalidation after later writes, open_must gate semantics, ledger.json round-trip + criterion-gated hydration, opt-in commit-on-verify with red→green baseline |
| `test_model_profiles.py` | per-model harness profiles (§4b): profile validation + store migration + alias resolution, think-strip families, reasoning-budget override, parse_run_settings compaction/anchor/sampling layering, model-aware role_sampling |
| `test_brain_overlays.py` | versioned per-brain overlays (§4c): append-only snapshots, idempotent accept, stale-base refusal, rollback, active-slot isolation, config precedence, brain-scoped dedup and eval provenance |
| `test_turn_body.py` | model-turn body; per-run sampler whitelist; thinking-switch gating — `chat_template_kwargs` only for llama backends or caps.thinking opt-in; trusted request fallback controls |
| `test_strength_route.py` | catalog-priority strength chains, same-strength load failover, verified-live request targets, preferred-brain-last routing and swap restoration |
| `test_optimizations.py` | context/latency optimizations, specialist.delegate |
| `test_architect.py` | the architect pipeline: plan → review → arbitrate/refine → execute (incl. `todos_sync` executor handoff); EGM independent reviews and readiness fail-closed |
| `test_plan_gate.py` | deterministic auto/plan/direct routing, risky-work override, harness-side architect completion/failure, no parent-model fallback |
| `test_procedure_selector.py` | shape-procedure checkpoints plus attachment, document-size and repeated-failure skill gates, policy exclusions and resource paths |
| `test_coding_flow.py` | the coding flow: repo map / project instructions (`context_pack`), the verify baseline "not worse" acceptance, `specialist.delegate` isolated worktrees (create/report/auto-clean), per-unit architect verify, spawn `work_root_path` confinement |
| `test_recall.py` | explicit memory capture without duplicate writes, automatic substantive-query recall, privacy/allowlist caps and a real memory round-trip across isolated runs |
| `test_task_state.py` | `OutputSpec` / `OutputValidationGuard` (JSON/words/decimals) and `TaskStateGuard` progress snapshots / stagnation advice |
| `test_ergonomics_upgrades.py` | scoped confirmation policies (`confirm_policy`), resumable `child_id`/`resume_id` sub-agents + isolated worktree reuse |

### Web, API & chats

| File | What it pins |
|---|---|
| `test_api_contract.py` | the stable API shapes (docs/api.md) and OpenAI SSE/sync `unverified` framing — breaking one is a release decision |
| `test_admin_ops.py` | admin status/version, nested config updates, budget defaults (`0` = unlimited), usage aggregation, service restarts, and backup/restore |
| `test_voice_chat.py` | /api/voice chat mode (`voice:false`) branching + IDOR safety |
| `test_web_regressions.py` · `test_current_chat.py` | chat ownership rules; the unsaved chat follows the user across devices |
| `test_outputs_traversal.py` | path-traversal guards on client-controlled ids |
| `test_flags.py` · `test_watchdog.py` | flag-for-debugging flow; the run coroner's trigger + reports |
| `test_goal.py` | /goal store, grammar, supervisor loop |
| `test_imp.py` · `test_slash.py` · `test_slash_rewrites.py` · `test_selftest_command.py` | /imp, slash-command parsing/execution, /wgs, /llmwiki, /charter, scoped /selftest |
| `test_project_fileops.py` | project/scratch file ops behind the file manager |
| `test_confirmation_gate.py` | unattended runs must deny, never hang on a TTY prompt |

### Tools — files & code

| File | What it pins |
|---|---|
| `test_workspace.py` | fs.* confinement to the run's work roots |
| `test_fs_resolve_hint.py` · `test_fs_diff.py` | resolve hints; fs.find; edit/write diffs, read slicing, and project-file-change hooks |
| `test_code_tools.py` · `test_code_exec_coverage.py` · `test_sandbox.py` | code.run/patch/symbols/tree/deps; merged code.run python mode sandbox + container command construction; firejail flags for linters, code.run, and test.run |
| `test_subcall.py` | the mediated `llm_query` seam: grants, budget billing, taint/model policy, stale-socket sweep |
| `test_git_ops.py` | git remote/working-tree ops and worktrees |
| `test_lint_and_trace.py` | lint.run, trace.query, trace content gating |
| `test_pdf_create.py` · `test_deliver_files.py` | dependency-free pdf.create; deliver.files confinement |

### Tools — web & research

| File | What it pins |
|---|---|
| `test_web_fetch_guards.py` · `test_web_request.py` | SSRF guards: loopback/link-local rejected, redirect hops re-checked |
| `test_web_search.py` | legacy backend order and empty/error fall-through |
| `test_search_services.py` | direct APIs, task sharing, concurrent credit limits and isolated browser dispatch |
| `test_web_extract.py` · `test_browser.py` | extraction & bounded crawl sub-agent, video-host tarpit guard, shared browser session |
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
| `test_model_alias.py` | alias resolution and cross-config consistency (litellm ↔ runtime ↔ costs) |
| `test_model_catalog.py` · `test_specialist_strengths.py` · `test_cloud_strengths.py` | model.list/model.use on local + adopted endpoints (multi-model matching, auth reporting); strengths & priors in the system prompt; unified local+cloud specialist priority, `Local only`/`All models` scope enforcement, and cloud-to-local fallback |
| `test_llm_call_coverage.py` · `test_spawn.py` | llm.call shaping; SpawnService & agent.spawn model/strength resolution |
| `test_serve_lifecycle.py` · `test_process_manager.py` | serve.start/stop, path confinement, GPU releasers, boot posture; process manager lifecycle & MTP stats parsing |
| `test_pid_reuse_guards.py` | job.cancel/serve.stop verify process identity and kill surviving process-group grandchildren |
| `test_start_model_sh.py` · `test_launch_argv.py` · `test_saber_serve.py` | multi-backend launcher (`llama`, `vllm`, `radiance`, `saber`), Occamy W4A8/W4A8-MTP and native Saber dispatch & compatibility wrappers |
| `test_verify.py` · `test_verify_gate.py` | verify.* scoring; verifier-gated termination, check-command env scrubbing, and `verify.unprotect` |
| `test_council.py` · `test_eval_compare_coverage.py` | council.debate flow; eval.compare |
| `test_ops.py` | ops.run allowlist + metachar rejection |
| `test_scheduler.py` · `test_jobs.py` | schedule.* parsing/store/scoping; conditional occurrence advancement; detached job wait, poll-safety, and `/api/jobs/finished` feed |
| `test_work_store.py` · `test_scheduler_web.py` | durable work transitions, crash recovery, no-overlap dispatch, schedule firing history, idempotent chat outbox, concurrent completion safety |
| `test_trigger_store.py` · observe tests in `test_scheduler_web.py` | baseline/would-accept dedupe, immutable decisions, source/actor gates, pause-during-fetch, and proof that observation creates no agent work |
| `test_trace_mine.py` | trace.mine sequence extraction + safety flags |

### Eval harness & gate prompt

| File | What it pins |
|---|---|
| `test_eval_harness.py` | the behavioural runner (`test_shipped_seeds_all_valid` verifies all 56 shipped `evals/*.yaml` cases load cleanly): expectation checks read the structural `tools_used` (hint-less + >14-call runs) and report rubric-required tools missing from the run's allowlist as a case/toolset problem; the eval toolset (sandbox-confined `fs.write`/`fs.edit` auto-approved, other gated tools out, `llm.call` in while the confirm gate can deny it); memory/RAG sandbox redirect, isolated turns with persistent stores, $-only budgets, judge state block + JSON-retry, judge fallback; the deterministic grading keys (`answer_exact_any` GAIA/BrowseComp normalization, `checker` scripts), scoped preflight/retry fallback health checks, and the container-case lifecycle (preflight skip, start/exec/stop, tools_patch routing) |
| `test_eval_routes.py` | the eval admin API: case CRUD/validate, local-only draft + make-test, the single-suite lock, proposals accept/reject, brain-overlay accept/retry/history/rollback, harness-experiment routes |
| `test_harness_experiments.py` | Propose–Probe–Compose sequencing, two-cycle overlay carry-over, repetition/cancellation, singular/canonical overlay validation and isolation, evidence-classified lesson retrieval, regression rejection, editor retry with cumulative usage, unprobed-target refusal, atomic brain-overlay proposals |
| `test_eval_stats.py` · `test_eval_admin.py` | eval.db statistics, matched outcomes, interrupted-run/unknown-telemetry breakdown, resolution time and benchmark ranking |
| `test_eval_delegation.py` | Specialist attribution, retained routing evidence and matched brain-only controls |
| `test_eval_privacy.py` | Automatic/explicit BrowseComp verification, scratch isolation, unattended `ask.user` suppression, and parent/worker privacy propagation |
| `test_eval_integrity.py` | Eval isolation and invalid results after exposure to benchmark answers |
| `test_gate_prompt.py` | the gate-prompt overlay — shipped vs overlay load, save, revert |

### Studio, registry & skills

| File | What it pins |
|---|---|
| `test_discovery.py` | every tool is discovered under its expected name |
| `test_registry_extra.py` · `test_studio_layers.py` | the custom layer (JAYNET_DATA/custom) loading + precedence |
| `test_studio_routes.py` | Studio admin API CRUD |
| `test_jaypack.py` | .jaypack export/import round-trips |
| `test_caveman.py` | Caveman scope switches and prompt boundaries; subcall/council/review integration; exact output is never post-processed |
| `test_skills.py` | skill catalog completeness and named-skill force-load nudging |
| `test_tool_privacy.py` | privacy flags live on the tools (not config copies) and empty read-only lookups stay untainted |
| `test_plugins.py` · `test_plugin_hotreload.py` | plugin loader: manifest, layer precedence, dep/version gates, hook isolation, live enable/disable |
| `test_plugin_hooks_web.py` | hook firing on project file/delete + prompt prefix hook text |
| `test_graphify_plugin.py` · `test_benchlab_plugin.py` · `test_plugin_h5i.py` · `test_imagegen_plugin.py` · `test_omnivoice_plugin.py` · `test_pageindex_plugin.py` · `test_jev_plugin.py` · `test_clm_plugin.py` | bundled plugin lifecycles, tools, hooks, routes and security bounds |
| `test_benchlab_podman_integration.py` | benchlab full mode on real rootless podman: container exec, state persistence, artifact out, cleanup |

### Protocol, security, rails & CI gates

| File | What it pins |
|---|---|
| `test_protocol_v1.py` | Protocol v1 envelope and all 49 event kinds |
| `test_tool_tiers.py` | `Tool.admin_only` intrinsic capability tier and process-spawning completeness sweep |
| `test_guard_ablation.py` · `test_bash_control_variant.py` · `test_cache_telemetry.py` | `guards_off` rail ablation + `guard_fired` telemetry, bash-only benchmark control arm, prefix-cache telemetry |
| `test_static_cache_buster.py` · `test_config_help.py` · `test_config_schema.py` | `?v=` cache busters on web static assets, config-help coverage, pydantic schema validation, runtime.yaml typo guard, and relative-path anchoring |
| `test_cloud_gate.py` · `test_auth_policy.py` · `test_owner_scope.py` | cloud-sharing privacy gate, role/permission boundaries, file permissions, and owner scoping |

### Install & release

| File | What it pins |
|---|---|
| `test_release.py` | release version markers, systemd unit hygiene, `build_tools.sh` prune safety, doc screenshot references, and conftest root guard |
| `test_hf_pull.py` | Hugging Face downloader, preset suggestion, and `scripts/pull-model` CLI contract |

### Research and worker controls in v1.71

The Admin status page counts completed search calls with results among the last
50 calls in this web process within 15 minutes. This measures retrieval yield.
It cannot establish the relevance of results or the health of individual engines.
The counter stores timestamps and success flags only.

### Model availability during evaluations

Before a suite or standalone case starts, JayNet polls the assigned local
brain endpoint for the expected model ID for up to 150 seconds. A cold
start that exceeds this limit skips the run without scoring it. The check
does not generate tokens, start a server or change slots.

During an evaluation, a retryable connection failure or engine abort
waits for the local brain to return before the next transport retry.
The runtime never replays a stream after delivering output. If a parent
or worker ends with a recognized transport failure, the attempt keeps
its trace and cost, receives no judge score and is marked invalid.
When the backend recovers, the suite retries eligible invalid cases once
within its remaining cost cap. Both attempts remain in the ledger.
If the backend stays down, the remaining cases are skipped.

### Search readiness and research evidence

The suite checks search before the first search-dependent case and every
five such cases. Set `eval.search_control_interval` to 0 to disable checks.
Public research and ordinary cases have separate counters. The probe uses
fixed queries for Python documentation and Yellowstone, stopping at the
first matching official host. Two misses skip the current group without
adding failed measurements. Offline file fixtures can still run.

For verified public research, `eval.public_search_fallback_engines` allows
a second request to the configured SearXNG endpoint when its normal engines
fail, return no usable hits or provide weak or concentrated leads.
The shipped setting requests Bing and Yahoo
through SearXNG. Set it to an empty string to disable. Ordinary chats retain
their configured search providers. Public probes and workers keep browser
search and Tavily disabled.

With direct search enabled, the probe uses the same direct indexes as workers.
A direct source may return encyclopedia pages while missing the official host.
Those hits still fail the readiness check. All readiness probes and eval cases
exclude Tavily. JS rendering in evals stays on Playwright for per-request
integrity checks. See [search settings](playbook.md#search-providers).

SearXNG entity summaries and official links appear alongside ordinary
results. JayNet removes duplicate URLs and keeps the summary on its
source link. With `tools.web.local_rerank` enabled, JayNet sends up to
25 titles and snippets to `tools.rag.rerank_url` before applying the
requested result count. Only numeric loopback endpoints qualify. The
request uses no redirects, credentials or environment proxy. Missing or
invalid rankings and timeouts fall back to the original ranking.

Public searches discard generated query pages such as crossword solvers
and job search lists. Without a local ranking they sort by distinct
query terms matched, keeping the original order for ties. At least one
term must match when available, or two for queries with five or more
significant terms. With local ranking, scores in the 0–1 range below 0.05
drop out and scores of 0.5 or more can recover paraphrases. Within each
one-percentage-point band the original engine order breaks ties. These
thresholds are heuristics for the local Qwen reranker. Raw scores outside
the unit interval only change ordering. Search tries the next allowed
backend if nothing qualifies. Each hit reports the backend, term count and originating engine
when supplied. This lexical check can miss synonyms.

For automatic public searches, a lone hit below 0.5 or a list from one host
can trigger one extra request to the next configured SearXNG backend.
Without a bounded score, a singleton matching fewer than three terms in
a query of four or more words qualifies. Explicit sources and site filters
stay scoped. JayNet merges screened results by URL, preferring a second
host on a tie at the result limit. If the comparison fails, the initial
hits remain available.

Research evals reject anonymous reads that return HTTP errors, recognizable
challenge pages, empty search results, recognizable empty application
shells or HTML in place of a requested PDF. Short factual pages remain
readable. Each run retains up to twelve public sources outside transcript
compaction and presents up to six as untrusted tool data. For each page,
the selector ranks overlapping windows from the first 20,000 characters
of the returned text. It favors unresolved clues, new terms, dates, table
rows and relevant roles such as designer or author. It keeps up to three
passages of at most 500 characters each and can add a fourth for a missing
action. Headings and line breaks help distinguish subjects and credits.
The discovery map checks candidate mentions within each passage separately.
Repeated URLs count as one source. Overlapping
subjects with different dates prompt review. These checks are heuristic.
Worker assignments rotate between an alternative candidate, an attempt to
disprove the leading candidate and a search starting from the requested fact.

Verified public research workers each receive their own directory inside
the case sandbox. The parent can read a child's notes using the returned
`research_dir`. Workers cannot overwrite a sibling's files. The directories
expire when the case sandbox is removed.

For two or more independent public web tasks, unpinned `agent.fanout`
calls use verified live local swarm replicas in preset priority order.
Workers share the parent budget and receive a subset of its web and file
tools. An explicit model, strength or narrower tool list is respected.
With `eval.public_auto_swarm` enabled, the verified case may start one
batch of local swarm replicas on spare capacity. Only the top-level
fanout can trigger placement. Replicas stay available for subsequent
batches. Placement never evicts an existing model, so no restoration is
needed. Workers stay non-admin. Only verified live identities receive
requests. If none qualify, fanout uses the default route. Disable the
setting to use only already running replicas.

### Automatic source readers

`eval.public_readers` controls an experiment for verified public research
evals with a local model and permission to run `web.fetch`. It leaves
ordinary conversations and cloud brains alone.

| Setting | How the brain receives evidence |
|---|---|
| `off` (default) | The normal web tools, discovery map and research notes |
| `passages` | Bounded automatic fetches and ranked extracts selected without model calls |
| `facts` | The same fetches plus isolated, tool-free calls to the current local model |

After a successful search, the harness reserves up to `reader_per_search`
new URLs (8) against the case's `reader_total` (32). It skips duplicates,
query echoes and excluded sources. A failed attempt consumes its reservation.
Explicit page requests remain possible within the normal tool budget.
The pool uses batches of up to `reader_parallel` (3). Model concurrency
limits still apply. Each request has a fresh context and uses the existing
model with fallback disabled. The harness charges usage to the run.
It does not start a separate model server.

The case board stores up to `reader_total × reader_facts` entries.
The default is six per inspection. Each claim needs a subject found on
the page and a verbatim quote containing its value after whitespace
normalization. A reader may return an empty list. Malformed output with
no usable claims falls back to selected passages. Matching text alone
cannot establish the relation, resolve ambiguity or verify a date.

Ranking rewards clue overlap (up to 30 points), a domain heuristic (20),
distinct publishers with different wording (20), a subject named in the
quote (15), a missing clue (10) and a rare clue (5). Several values for
one subject and property trigger a possible conflict. The digest reserves
space for up to three leading subjects. When the question asks for a
document type and a matching search title appears alongside that type in
the document header, one slot goes to the page-confirmed title. Folded
bullet lists are split before individual clue length limits apply. It travels as untrusted tool data.
The case board expires with the case. Ordinary tool traces still retain
previews under the configured trace policy.

`reader_input` (4096) and `reader_context` (2000) use conservative UTF-8
byte ceilings on reader message text and the additional evidence digest.
The tokenizer, chat template, normal discovery map, question and conversation
history affect actual prompt usage. `reader_output` (384) caps generated tokens.
Trace event `source_reader` records the page, extraction count, fallback and
usage. The `reader_context` field on `model_start` reports the URLs included in the digest.

#### Paired comparison

Use an isolated `JAYNET_DATA` directory containing a `.solo` marker and no
custom layer. Use a local brain with the normal proxy credentials. Pass
unmodified public case YAML paths. The previous directory for capture
contains `normalbc-XXXX.json` and the associated `trace.db` from a solo run.

1. Run `python -m scripts.bench_source_readers --stage replay --capture-from PREVIOUS CASE...`
   to collect up to four unique hits from each of the first two successful
   manual searches. Passage mode captures accessible pages through ordinary
   tool checks. Failures are frozen too. Exclude this capture run from timing.
2. Copy only `replay/fixture-*.json` into the same subdirectory in a fresh
   isolated data directory. Run `python -m scripts.bench_source_readers --stage replay CASE...`
   to compare all modes on the same material. New searches and pages
   outside the recorded slate are unavailable. Public case verification and
   local inference still need their usual services.
3. Run `python -m scripts.bench_source_readers --stage live CASE...` for
   fresh web results in rotating mode order. Existing result files are
   skipped so interrupted runs can resume.
4. Run `python -m scripts.score_source_readers "$JAYNET_DATA" CASE...`
   to produce `reader_trials.csv`. Scoring reads answer labels only after
   inference. Labelled URL counts are a proxy for source inspection based
   on exact answer terms in a result title or URL. Count clue coverage as
   lexical overlap and inspect the underlying traces for actual support.
   Total tokens include cached prompt tokens and reader completions.
   Timing columns estimate web waits, local model turns and inspection
   from adjacent trace events. Parallel tool calls share one wait interval.

### Execution strategies

Use **Admin → Config → Execution strategies** to choose a default level
and override individual families. Inherit follows the default. Auto uses
lightweight for simple edits, standard for recognized tasks, and deep for
security, debugging, long or explicitly complex requests. Unclassified
tasks stay direct. Off disables strategy guidance and discovery. Lightweight
records direct execution without adding phase prompts. Existing worker
prompts, research evidence checks, privacy rules and verification guards
remain in force at every level.

Standard adds brief task guidance and can react to later tool results.
Deep allows additional reminders when progress stalls or workers finish.
No level forces extra model calls. A single-turn writing task may therefore
show only the audience phase. Phase names describe the guidance in effect
for a turn and do not certify that the model performed an internal review.

| Task | What to look for |
|---|---|
| Coding, bugtrace, security | Inspect the problem, use failure signals to refine the diagnosis and verify edits. A successful check must come in a later batch than the last observed edit. |
| Reasoning | Check assumptions, constraints and counterexamples. |
| Writing, creative | Preserve audience, voice and form. Review the output against the brief. |
| Vision, OCR, speech, DOM | Validate uncertain observations, names, numbers and page state. |
| OSINT, research | Corroborate evidence and separate leads from confirmed claims. See the discovery planner below. |
| Multi-step, orchestration, swarm | Check dependencies, reconcile results and identify missing work. |

**Benchmark comparison.** Create two variants in one batch with identical
settings except labels and strategy level. Use Off for one and Auto or an
explicit level for the other. Configured keeps the installed defaults.
The override applies to the brain and its workers for that variant only.
Select both labels in Eval details and open Strategy effectiveness.

Final pass averages repetitions within a case, then weights cases equally.
Gain compares matched cases against the explicit Off variant in percentage
points. Matching requires the same batch, case, brain identity, task family,
judge, tool settings, provenance and remaining variant options. A dash
means no comparison is available. Worker rows describe final outcomes when
those workers participated. Multiple workers in one group count once per
run for pass rate. The call and phase counts include each invocation.
Checks measure observed successful `code.check` results after edits and
cannot establish test coverage. Invalid runs and fallbacks are excluded.
Older results without strategy telemetry are counted separately.

### Research discovery

With `loop_guard.research_discovery` enabled (default), the parent plans
research evaluations and explicit research requests in chat when web
tools are available. Ordinary chat detection uses request wording, so
phrases such as “research offline” or “investigate this repo” are excluded.
Private results stop the planner. The separate private deep-research
workflow retains its own frontier, permissions and storage.

The planner splits the request into up to eight clues. It ranks clues by
page coverage, assignments and leads. The most consumed of the time, cost,
iteration and token budgets sets the latest point for each phase.
A run can answer early. No phase grants additional budget.

| Phase | Target share | What changes |
|---|---:|---|
| Discovery | 35% | Suggest independent searches and distinct assignments where fanout is available. |
| Expansion | 25% | Follow promising unread links, prioritizing gaps and pages connecting clues. |
| Verification | 25% | Test the weakest link and a rival explanation against original records. Verified public cases close delegation, including extraction workers. |
| Synthesis | 15% | Reconcile contradictions, state uncertainty and respect the requested answer format. |

Three distinct leads over two turns, a read page or a completed delegation can advance
the run to expansion. Two pages covering all clues can advance it to
verification. Two dry turns or repeated failed lookups trigger a change of
approach. When automatic direct search keeps returning stale results, the
configured metasearch endpoint can go first on the next search. Explicit
source choices and backend permissions still apply. Four dry turns advance
to verification and six to synthesis. Dry turns are research turns adding
no new lead, page or structured worker claim.

For verified public questions with multiple clues, the first request can
suggest up to two short searches from distinct clues. The model chooses
which to run. Suggestions exist only in the request-local user message.
The trace records the first clue number in `opening_clue`. Saved handoff
fixtures must match the current opening query to be comparable.

The research map can pair a name from a relevant result or passage with
another unresolved clue. Static HTML reads can suggest up to five same-site
HTTPS links using nearby relationships or dated table rows and their page
heading. The best unread link can appear in `next_sources`. These are
unverified leads. No automatic requests or extra calls are granted. The
discovery trace counts `entities` and `related_links` without their text.

In verified public parent runs the harness admits at most two searches
per turn, falling to one during verification or immediately after a
clue-bearing page. A search on that next turn should connect a discovered
name to a missing clue or use two terms from an unresolved clue. Readers
can still open a source directly. The search guard remembers six recent
queries, distinguishes providers and clears its history on a relevant
read. Private turns, workers and recovery keep their existing controls.

With candidate names or related links available, direct follow-up begins
at 45% budget pressure or after the first stall warning. This reserves
more of the existing iterations for checking relationships. The normal
synthesis threshold and hard stop still apply. Inspect `chain_phase`,
`follow_page` and cumulative `search_refusals` in discovery telemetry.

With the stall hard stop enabled, the penultimate warning reserves
verification when a public run has a lead, page or candidate report.
The map highlights the leading candidate and gaps. Direct web tools stay
available under the usual limits. Automatic reads yield to the model
and the final stop remains in place. See `verification_reserved`.

The model still chooses whether to delegate. The runtime assigns starting
clues to verified public web workers and rotates roles in chat without
forwarding the private question. Verification and synthesis are advisory
in regular chats. Verified public cases close tools for synthesis after
research has begun, subject to existing verifier and recovery controls.

The per-turn research map is attached as untrusted tool data. It connects
candidate labels to clues and source URLs through word overlap in read
passages. Title-derived names need a matching read passage. Worker claims
remain labeled as reports. A mention, conflict or unlinked clue requires
interpretation by the model. No similarity score establishes truth.
The candidate matrix includes a `relationships` entry for each clue with
a recognized action or role. A candidate can be missing, mentioned elsewhere
in a passage, or appear in the same sentence as the action and a contextual
term. Negation cues prompt review. During reserved verification the planner
prioritizes missing links, loose mentions and possible negations. Check the
direction of a relationship, the subject and the date against the source.
All these cues are lexical and can miss paraphrases or confuse namesakes.
The map is ephemeral and never written to the durable research collection.

Inspect `model_start` → `discovery` for phase, action, clue coverage,
leads, page count, linked candidates and dry turns. These counters omit
the actual question, candidates and source text.

### Sharing the brain and research findings

To share a concurrent local server, give the assigned brain preset the
`swarm` strength and place it in the desired catalog order. This applies
to explicit swarm fanout and automatic public research. For an evaluation
comparison only, `eval.public_prefer_brain_swarm: true` gives the assigned
local brain first priority for verified public web fanout without a tag.
It defaults to false. An explicit model still takes precedence. The brain
must be allowed, active in the catalog and serving its configured identity.
If verification fails, JayNet tries other eligible swarm presets. The
shared route never starts a second brain or changes the selected brain.

A shared batch limits concurrent workers to the preset profile's
`concurrency` setting, then `orchestrator.local_concurrency.local-orchestrator`
(default four). Each worker has a separate context and directory.
Concurrent requests share the loaded weights and compete for KV cache.
Set the limit to match the server's capacity.

The verified public case owns a temporary in-memory research board. The
brain and swarm workers share screened page excerpts as they read them,
failed URLs with short reason codes, and unverified worker reports.
The board keeps up to 64 distinct pages, 128 failed URLs and 12 reports.
The next request can attach four peer pages, four failures and three
reports to a tool message. The parent already gets the worker reports
directly. No peer content is inserted into instructions, credited as a
personal read or carried over to another case. Privacy stops disable sharing.
A failed URL loses priority in search results until successfully read.
Other pages on that host remain eligible.

Workers rotate between rival candidates, disproof and working backwards.
Overlap in distinctive assignment terms or combinations of original clues
prompts a different starting point. The parent gets up to three reminders
to reconcile findings and directly verify a decisive source. The
`research_context` trace includes cumulative `worker_reports`, `merge_prompts`,
`repeated_assignments`, `search_hits` and `failed_reads`. Reader 0 is the
parent. `peer_pages` counts peer excerpts attached to the current turn.
`peer_reads` counts distinct previously shared pages this reader also
retrieved. These counters measure follow-up, not answer correctness.

Verified public web workers automatically routed to swarm replicas get
`eval.public_swarm_iterations` turns each (default 32). Explicit child
budgets take priority. Ordinary subagents and fallback routes keep their
existing budgets. Parent token, cost and time limits still apply.

By default, workers can research for up to 30 turns. Six search turns
without a new result URL or fresh article also trigger early reporting.
Parallel searches count as one turn. The worker gets a tool-free report
turn and one retry for an empty reply, tool call or tool markup. A usable
first report ends the run immediately. Check `research_context` in the
trace for `iteration_limit`, `dry_searches` and the first `report_turn`.

The public research brain starts with thinking disabled when it has a
page reader. Discovery stays thinking-off. One review is available during
expansion or verification when a fresh read brings the evidence count
to at least two distinct pages. Each must match two question terms and
add some new information. Pages may share a host. Search snippets, thin
pages, repeat reads and mirrored passages do not qualify. The review uses
at most 2,048 tokens or the lower configured limit. If the review hits the
first completion cutoff, the parent resumes normal research with thinking
off and the existing budget, privacy and stall controls. The prompt retains up
to four unread links with matching terms and dates as untrusted tool data.
An early abstention can prompt a single source check within the existing
review budget. Sources disappear from the shortlist after an attempted read.

For a verified public question requesting the standard trailing
`FINAL ANSWER:` line, JayNet checks that the last line contains the marker
and a nonempty value. Correct formatting can close only its generated
format requirement. The grader still decides correctness. Tool-free
wrap-up does not request ledger calls. After an empty retry the runtime
can reuse a well-formed draft if no intervening tools, active verifier,
unrelated requirements or failed content checks prevent it.

Web workers start with thinking disabled. One fresh article permits a
single reasoning turn of at most 2,048 tokens within the configured cap.
A worker claiming findings without a successful web lookup gets one
retry and otherwise finishes as unverified. Its answer is withheld.
Empty reports and leaked tool markup also fail validation, including
during wrap-up. When all fanout workers fail, the tool reports their
statuses in task order. In isolated public research, a stalled, unverified
or budget-limited worker can return up to two screened page excerpts.
The parent retains up to four such pages as unverified tool data,
separate from its own sources. Private workers cannot contribute excerpts.

Web workers receive instructions to test the original clues independently.
They report each candidate, clue, status and source or gap on one line
with pipe separators. The parent retains up to four claims per candidate
for six candidates outside transcript compaction. Unsourced claims and
blocked lookups are marked unverified. Worker claims remain untrusted
and separate from primary sources. The parent compares the candidates
against the original clues before giving the requested answer.
A matching contradictory claim or an explicit rejection of the selected
name in the answer prompts one review. A disputed choice that persists
without a supporting citation is marked unverified. Name and citation
matching are heuristics and cannot establish factual correctness.

The `research_context` field on `model_start` reports cumulative substantive
reads, mixed-backend result sets and read reminders. It also reports
whether this turn uses bounded thinking, unread and partial page counts,
and references in the form `child-run-id/page-number` (one-based within
the screened handoff). Counts reflect notes attached to the request copy.
They cannot establish which excerpts the model relied on.

### Public PDF and extraction checks

Verified public `web.fetch` reads PDF text layers on Linux with bubblewrap
(`bwrap`, user namespaces and `--disable-userns` support) and the optional
`pypdf` package (7.4.2 or later). Install the tools lock with `scripts/setup.sh --with-tools`
and install bubblewrap separately on the host. The reader runs without
network or workspace access under an 8 MiB input limit, 512 MiB address
space limit, five CPU seconds and eight seconds of wall time. It returns
at most 80 pages and 160,000 characters through ordinary fetch pagination.
Encrypted or image-only documents, missing isolation and parser failures
produce errors. There is no unsandboxed fallback. Ordinary fetches keep
their binary download policy.

Public `web.extract` checks the requested URL against the child's fetches
and reads the saved JSON from the registered worker directory (1 MiB
maximum). Include a flat JSON example or a comma-separated field list
to require a usable value for at least one requested field. Without a
recognizable schema the check looks for any populated value. This check
cannot verify the factual accuracy of a value.

For research outside the verified public parent path, after two
reasoning cutoffs fresh evidence can trigger one additional
reasoning turn capped at 2,048 completion tokens or the lower configured cap.
If that turn also reaches its cap, reasoning stays off. The agent may
answer immediately or make up to five direct tool attempts to verify the
strongest candidate. Failed and refused calls count. Parallel batches share
the allowance across turns. Excess calls get refusals, and the next turn
requests a final answer with tools disabled. The agent cannot launch new
workers during this phase. Existing budget, stall and privacy limits can
end recovery earlier.

When a verified public research parent returns an empty answer at the
completion limit, the next attempt uses at most 1,024 completion tokens.
The harness requests thinking off where the backend supports it. A second
empty response ends the run as unverified before format correction can
trigger another full generation. An intervening tool call ends this
sequence.

In verified public evaluations, two search rounds with new relevant leads
and no intervening substantive read trigger a source check. After one
productive round, an empty follow-up search or a failed read can also
trigger a check if a relevant unread URL remains. Parallel searches count as
one round. The parent can automatically request `web.fetch` twice per run
when the current tool list and privacy policy allow it. Each request uses
one normal iteration, runs through dispatch guards and emits
`research_auto_read` with the trigger reason. The last iteration stays
available for an answer.
When automatic fetching is unavailable, the model can still be prompted
to read a page and search can be withheld for one turn. During that turn,
dispatch also refuses any attempted `web.search` call, including calls
within a parallel batch. The restriction clears on the next turn.
Check `search_paused` under `research_context` in the trace.

After two search rounds without new clue coverage, a public parent can
suggest one short query based on a less explored relationship. The first
reformulation may pair the clue with a page subject mentioned in a read
passage. Later attempts drop the subject to test a different lead.
Suggestions remain untrusted tool data. The trace records
`next_action` under `discovery` as `change_clue`, `read` or `finish` when applicable.
After two stalled search rounds, the isolated public parent can spend
one ordinary iteration on a fresh lookup. The planner combines two or
three clue words with an explicit subject from the original question.
It can also use a specific name from the question. It skips the automatic
attempt if neither is available. Subjects inferred from a page remain
suggestions for the model. The public search gate rejects generic fragments
before booking a search slot. Quoted names, scoped lookups and acronyms
remain available. An automatic read takes priority. The retry is available once
per run during discovery or expansion. It uses normal dispatch and leaves
the final iteration for the answer. A blocked attempt consumes the retry.
Verification, recovery, search pauses and bounded reviews suppress it.
The normal stall and budget limits still determine when research ends.

Join `research_queries` to `tool_result` by run and iteration. The former
lists the suggestions and number of search requests, including zero if
the model reads or answers instead. Each search result records the actual
query in its arguments. In routing, `matched_suggestions` lists one-based
indices after case folding and whitespace normalization. An empty list
means no match. Check `dispatched` to exclude blocked calls. Use `trigger`
to separate manual, automatic and diagnostic opening searches. The
`research_auto_search` event records the scheduled attempt.

The shortlist favors pages that mention clues still missing from the
research map. For aligned public parent results, an explicit subject type
in the title or opening description and the reranker score help distinguish
a subject from a work mentioning it. Extra clue matches have limited weight. With a page reader available, the second and later searches
without new clue evidence count toward the stall limit, even if a provider
returns results. Anonymous GET and HEAD requests in verified public
research follow the same progress rule and do not count as writes.
Search-only workers keep their separate reporting budget.

A parent about to give up without reading a source can receive a reminder.
A proposed final answer missing from retained page text gets one review
when budget allows. Derived answers and spelling variants can trigger this
check. A mention alone does not establish correctness. During wrap-up or
after a hard stop, this review uses only the available evidence and keeps
tools closed. It cannot reopen an exhausted recovery allowance.

Repeated search terms can trigger up to two reminders per research run to
test another candidate against the weakest clue. The check tracks word
pairs outside the question across six successful search rounds. It fires
after five rounds with the same pair or eight occurrences across at least
two rounds. Fresh article evidence resets the window.

BrowseComp exact matching accepts equivalent complete year ranges such as
`1988-96` and `1988 to 1996`. A two-digit end year must exceed 12 and
fall later in the same century. The judge receives the deterministic
result and a per-turn record of parent cutoffs, recovery, stall controls,
policy refusals and forced wrap-up so it can distinguish tool availability
at the start from later restrictions.

Within a turn, duplicate pending reads and recently failed reads share a
60-second cooldown. Three consecutive failed requests to one host and path,
or three searches without usable results, pause that source across workers.
A success resets the source counter. Changing offsets distinguishes individual
reads. Writes, custom headers and downloads bypass this read guard. Set either
`loop_guard.research_failures` or `loop_guard.research_cooldown_s` to 0 to disable it.

The default turn allows 24 worker launches including resumes, with 20 active at
once. A child needs 20 seconds after a 15-second parent reserve. Each window
is capped at 20% of the parent's total wall budget. A zero time budget remains
unlimited. The reserve reduces the child allowance and cannot guarantee that
a slow tool or model will finish on time.

Compaction retains up to eight older excerpts of 850 characters each in their
original tool messages. Matching words from the request help select passages.
These excerpts are partial, untrusted evidence and expire as newer results
arrive. No reference answers are used. Keep case IDs, judge, brain, tool set,
sampling and budgets fixed when comparing outcomes. Function-call diagnostics
separate first-turn matches from later calls. The existing verdict rules apply.

### Function argument review

With `loop_guard.function_guidance` enabled, tool descriptions highlight API
scope documented in a URL field and city/region pairs in free-form locations.
The model still receives the original function names and parameter definitions.

The `function_arguments` post-tool guard reviews only simulated argument echoes.
It checks for a host outside the documented service or a changed city/region
pair. These are heuristic warnings. Documentation and service hosts can differ,
and region names can have alternate spellings. A second turn with the same
conflict triggers wrap-up when that function is the only one available.
Parallel calls in one turn count as one opportunity to correct the issue.
Real operations and explicit fixture responses receive no retry instructions.

For a controlled comparison, set `guards_off: [function_arguments]` to remove
post-call review while keeping the descriptions identical. Compare first-turn
matches, later calls and final verdicts separately. All original attempts stay
in the trace, including unsupported calls that cause abstention cases to fail.

### Measuring retrieval without an LLM

Run `.venv/bin/python -m scripts.bench_retrieval --rerank --mwmbl` from the
dev checkout. This sends the eight public queries in
`scripts/retrieval_queries.json` to the direct indexes. The switches add
the local reranker on port 8096 and Mwmbl. Omit both for a lexical reference
run. No brain or judge is loaded. Use identical switches and fixtures for
comparisons and check each query's `reranked` flag for lexical fallback.

Each fixture entry has a unique `id`, a public `query`, and `urls` listing
acceptable target pages. Use `--fixture PATH` for a different JSON array.
Supply an optional public `question` to test how the original question
affects ranking. The planner gives a small advantage to titles and snippets
matching additional question terms or the subject. It preserves source
warnings and failed-page ordering. Ranking runs locally and uses no answer
labels. Only the query goes to search. Hit@5 measures the fraction of queries with
a listed URL in the first five results. MRR@5 averages the reciprocal of
the first matching rank, counting misses and empty results as zero. A
relevant article missing from the labels still scores zero. Unavailable
queries are excluded, listed in the output and cause a nonzero exit.
Compare individual ranks and URLs since public indexes change over time.

The research map suggests up to two independent queries from unresolved
clues when it has no matching unread source or the search stalls. After a
miss it favors untouched clues, then underused three- or two-term phrases
from the original question. It skips previously attempted keyword sets. In automatic research search, an empty
plain reference lookup can retry once with a three-term phrase from the
original query. In public research, long misses favor a name and role.
An existing relaxed retry for a quoted or Boolean query can also use a
three-term clue. Explicit source selections, site filters and exclusions
do not use this extra shortening. The retry shares the original deadline
and source screening.
In eligible public runs a new unread lead covering a gap, matching at
least three terms and scoring at least 0.7 can trigger an immediate read
within the existing two-read allowance. The map pairs candidate mentions
for the same clue on different hosts, excluding identical normalized
passages. The model still needs to check identity and source independence.

The retrieval benchmark includes a `providers` summary. Each provider's
`useful_rate` is the fraction of attempted lookups that contributed at
least one URL to the displayed list. Errors and empty responses count
in the denominator. Cached responses, shared waiters and skipped calls
do not. A provider with no attempts has a null rate and latency.
The `direct` row measures the combined lookup. Its component indexes
can run concurrently and share URLs, so their times and counts cannot
be added. Use hit@5 and reciprocal rank to measure labeled target quality.

For harness runs, inspect `search_providers` in the routing data of each
`tool_result` event for the provider, outcome, elapsed milliseconds and raw and displayed counts
per attempt. The counters contain no query text, URLs or excerpts.
Interrupted attempts can occur when the search deadline expires.

In isolated public evaluations, `search_origins` in the same routing
object links each displayed rank to the backend, provider and query variant.
Use the tool arguments for original queries. Shortened and relaxed variants
include the actual retry query. A duplicate URL retains the provenance of
the selected row. Cached origins describe the lookup that supplied the hit.
Keep these traces local because they can include public question text.

Add `--stages` to compare the same results before and after ranking.
Each query reports one-based target positions in the original provider
pool, any shortened or relaxed lookup, the screened pool, the local
reranker output when available, and the final filtered list before the
top-five cutoff. The original pool combines provider results after adapter
parsing and URL deduplication. Its order reflects provider order. An empty
target list means none of the labeled URLs matched at that stage.
The diagnostic also lists terms and anchors removed by a retry. Only
counts and target positions are retained for rejected results. The
observer makes no additional requests. With `--stages`, `target_outcomes`
counts each query once by the furthest stage reached by a labeled URL.
`outside_top_5` means a target survived filtering but missed the displayed
list. `absent_from_pool` means no observed raw lookup returned a target.
Unavailable queries and runs without pool observations are separate.
A missing label can also reflect incomplete fixture coverage.

For automatic reads, the shortlist marks how closely the hit matches
the query. Partial matches remain available for manual investigation.
Month archives, conflicting title dates, weak subject matches and
query-like titles on unrelated long URL paths are left for manual
inspection. Generated listing pages are excluded from research results.

After two search rounds without progress, an eligible unread result can
trigger an automatic fetch even when the second search repeats a URL.
The existing limit of two automatic reads and privacy checks still apply.
In public parent runs with reading tools, a definite final answer without
a substantive page read by the parent or its shared research team becomes
an unverified abstention. A read alone does not establish correctness.

In public exact-answer runs, an invalid format prompts a direct answer
or a description of the unresolved point. An empty non-length completion
gets its existing one-time retry with tools closed and thinking requested
off. The `finish_reason` field in `model_turn` records the provider stop reason.
`empty_response` distinguishes content removed at final cleanup
(`stripped`), a separate reasoning signal without visible text
(`reasoning_only`), and no observed content (`no_content`). These
signals describe what reached the loop. A provider may remove reasoning
before the harness sees it. The trace fields contain no reasoning text.

### Measuring link discovery and local search

Run `.venv/bin/python -m scripts.bench_discovery cases.json pages.json`
to evaluate previously captured public pages offline. Both inputs are
JSON arrays. Keep evaluation fixtures outside the checkout.

```json
[{
  "id": "museum",
  "queries": ["river museum", "gallery opening"],
  "seeds": ["https://museum.example/archive"],
  "urls": ["https://museum.example/gallery"]
}]
```

```json
[{
  "url": "https://museum.example/archive",
  "title": "Museum archive",
  "content": "Annual reports of the museum.",
  "links": [{
    "url": "https://museum.example/gallery",
    "anchor": "River gallery",
    "context": "Gallery opening and visitor guide"
  }]
}]
```

Supply absolute public links with their visible anchor and optional
surrounding text. The script performs no downloads. It uses two separate
in-memory SQLite FTS5 indexes. Local search ranks passages from the first
20,000 characters of every article. Link search ranks outgoing links
from the case's seed pages, excluding the seeds themselves. Both use
BM25 with extra weight on the title or anchor. Each query gives each of
its first 50 distinct URLs one vote weighted by `1 / (10 + rank)`.
Labels enter only when scoring. The `linked` count includes matching
URLs that received no votes. Ranks start at one.

Compare identical query budgets. Run once on discovered pages alone
and separately with known sources added as a positive control. A high
control score shows what the index can retrieve when those pages are
available. Check which sources contain the requested fact, since a
supporting link can match a label without answering the question.

### Comparing opening search results

For an unscored local diagnostic, use a fresh data directory and the
same local proxy environment as the solo benchmark. Each saved
`<case-id>.json` must contain a `query` matching the first planner
suggestion and a `rows` array of up to ten public Tavily results.
Only `url`, `title` and `snippet` are imported. Use approved, unmodified
public cases and keep snapshots and traces outside the checkout.

```bash
export JAYNET_HOME="$PWD" JAYNET_DATA="$(mktemp -d)"
touch "$JAYNET_DATA/.solo"
.venv/bin/python -m scripts.bench_search_handoff --saved "$SNAPSHOTS" "$CASES"/*.yaml
```

The diagnostic alternates arm order across cases. Each trial spends
one iteration on a scheduled `web.search` using fresh direct indexes or
saved results. Both paths apply screening and local ranking. Subsequent
searches use the ordinary public research tools with live Tavily disabled.
Inspect `initial_search` and `retained` in the routing data of the first
`tool_result`, then compare the next `model_start` discovery leads and
unread shortlist with actual fetches. The timer includes the opening
lookup, so a replay omits Tavily network latency. Completed JSON files
are skipped on resume. Use a new directory for a different comparison.

### Solo reasoning and evidence replay

The isolated BrowseComp runner exposes `web.search`, `web.fetch` and
`web.request`. Use direct reads for page data. It excludes `web.extract`
because that tool spawns a streaming child and writes a file. Ordinary
research runs retain extraction. Record the tool list when comparing
earlier solo trials that offered extraction.

The isolated BrowseComp runner pins the model and logs the solo phase,
requested effort and completion ceiling in the research context of each
model call. OpenRouter receives an explicit reasoning effort. Local Saber
reviews send both `enable_thinking=true` and `reasoning_effort=low` in
`chat_template_kwargs`. Other phases and source readers use the disabled
thinking switch. Record the active local preset with the results since
`local-orchestrator` is a slot alias. Smaller configured limits always win.

| Solo phase | Requested effort | Maximum completion tokens |
|---|---|---:|
| First discovery call | none | 1,024 |
| Ordinary tool turns | none | 1,536 |
| Evidence review | low | 2,048 |
| Tool-free answer or empty cutoff recovery | none | 1,024 |

These limits include any reasoning tokens. A model may also answer during a
tool turn. The caps do not increase iteration counts or change live chat.
An effort request describes the intended behavior. Inspect completion usage
and empty-response events to verify provider behavior.

For a local evidence replay, prepare a JSON array. Give each entry an
`id`, `question`, `answers` (accepted names) and `pages` (objects with
`url` and plain-text `content`). Use approved public article captures
and record any truncation. Keep the fixture outside the repository.
Before a live BrowseComp batch, run the offline coverage regression from
dev. The focused tests include synthetic examples. The second command
checks a saved fixture without contacting a model or search provider.

```sh
.venv/bin/python -m pytest -q tests/test_bench_evidence.py tests/test_public_research_flow.py
.venv/bin/python -m scripts.bench_evidence fixture.json --check-coverage
```

Use fixtures where the accepted names appear in the source material.
The coverage check exits nonzero and lists case and mode pairs where
an accepted name is missing. It checks evidence values individually,
excluding the question clues and source URL metadata. Names used to
score the replay never enter the selector or model prompt.

Run the following from dev with an idle Saber server, using its exact served ID.

```sh
.venv/bin/python -m scripts.bench_evidence fixture.json --model SERVED_ID
.venv/bin/python -m scripts.bench_evidence fixture.json --model SERVED_ID --compare
```

To isolate thinking, run both commands below on the same saved fixture.
Keep the instruction and completion ceiling identical. The replay default
is thinking off with a 1,024-token cap. Neither flag changes live settings.

```sh
.venv/bin/python -m scripts.bench_evidence fixture.json --model SERVED_ID --max-tokens 2048
.venv/bin/python -m scripts.bench_evidence fixture.json --model SERVED_ID --max-tokens 2048 --think
```

The script checks model identity and idle counters on loopback before
each request. It sends no tools, labels or original URL metadata. It tests
ranked excerpts with the candidate map, the same excerpts with page
subjects and dated alternatives, and up to 20,000 characters per saved page.
The optional comparison asks the model to weigh two candidates before
answering. The score is a normalized exact name match. Presence measures
whether the name occurs in the supplied evidence, not whether the facts
verify it. Check missing evidence, abstentions and incomplete turns
separately. Use `--require-exact` to fail on any incorrect model output
when testing a fixture with a perfect baseline. For other fixtures compare
the JSON rows by case, mode and instruction against a saved run. Keep
the same source snapshots across versions. A hand-selected source set
tests evidence use and cannot measure live search quality. These replays
are diagnostic and never enter the eval store.

Automatic page reads normally require an aligned hit. For longer queries the title
and snippet must cover at least 60 percent of terms, include any required
quoted words and match at least one requested year or decade when present.
After three search rounds without new page coverage, a public parent
with no usable aligned hit can spend one of its two automatic reads on
a partial lead. This requires a reranker score of at least 0.70, a match
to an unresolved clue, at least 40 percent query coverage and two subject
words. Two-word matches require title support. Quoted terms and name
checks still apply. A date can be absent, but conflicting dates remain
ineligible. Look for `partial_lead` in read telemetry.

Public research reuses up to 16 successful, non-thin static web.fetch
results within a run. URL fragments and timeout changes reuse the same
page. Identical reads earn no new page credit.

For truncated HTML and PDF reads in a confined public research request,
the run can also retain up to eight extracted texts of at most 160,000
characters each. A response can list up to eight later section headings
and their offsets. Pass the same URL and a positive `offset` to `web.fetch`
to read a different slice. A cache hit records `cached_section` in routing.
New slices can supply additional evidence from the same source. Different
requests, work roots, query strings and JavaScript reads do not share
these texts. Private or blocked contexts cannot use this cache. If an
article is too large or evicted, ordinary fetching still applies.
