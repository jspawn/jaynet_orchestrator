# Configuration

*Operators — the orientation map of runtime.yaml; the inline help and YAML comments carry the detail.*

JayNet has three config layers, in rising priority:

1. **`config/runtime.yaml`** — the shipped default, heavily commented. It is
   git-managed: deploys update it, and its diff is the review trail.
2. **DB overrides** — everything you change in **admin → Harness → Runtime** is stored in
   the users DB, applies immediately, and survives restarts. The YAML stays
   pristine; blanking a field (or the ↺ button) resets to the YAML default.
3. **Per-user / per-run** — account settings (budget defaults, architect
   threshold, sampling) and the quick-settings bar tighten a single run.
   Upper layers can only tighten, never loosen.

Every key in the admin editor has a **one-line explanation under its label**
(served from `config/config-help.yaml`). This page is the orientation map —
the inline help and the YAML comments carry the detail.

Env-file settings (ports, paths, API keys, `JAYNET_*` vars) live in
`~/.config/jaynet.env` — see [manual_installation.md](manual_installation.md).

## The sections

- **Orchestrator** — the brain alias, LiteLLM endpoint, turn timeout,
  context-size guard, chat-history cap, `local_concurrency`,
  `adaptive_thinking`, `reasoning_budget_tokens`, `vision` toggle,
  timezone/location injected into the
  prompt, the default `sampling.*` sent per request (UI can override;
  `null` = the model server's own preset default), and the prompt pair:
  `system_prompt` (the gate prompt) plus `dispatch_prompt`, the leaner
  variant used instead when `tools.code.brain_mode: dispatch`.
- **Caveman** — generation-time Caveman Compression for model-internal text:
  `reasoning` covers hidden brain/worker reasoning, `handoffs` covers
  delegated task text and child reports, and `model_to_model` covers llm.call,
  subcall, council-panel and delegation-review replies. `enabled: false` disables all
  three. User-facing prose, code, JSON, commands and verbatim evidence stay
  exact; a missing section keeps legacy configs off.
- **Budgets** — per-run ceilings: iterations, tokens, cost, wall clock
  (`0` = off; `stall_s` catches hung streams instead), plus
  `warn_fraction`, the point where the model is told to checkpoint.
- **Agent & Verify** — `agent.spawn` nesting depth, sub-agent budgets, the
  working anchor (`anchor.mode`), persisted Turn-0 exactness/goal seeds and todo
  recovery after compaction (`anchor.todos_reinject: compaction` by default) and the per-turn budget
  readout (`anchor.budget` — persisted `budget: iteration N/M` notes keep
  later prompts append-only for prefix caches, default on), the bounce cap
  (`agent.max_bounces_per_answer` — a final answer bounces at most N times,
  then it's accepted with a `bounce_cap` event; 0 = off), the self-managed
  state file (`agent.state_file.*` — the agent maintains `state.md` in its
  workspace and the loop re-injects it at the prompt tail every turn, so it
  survives compaction; default OFF — the live A/B (docs/clm-bakeoff.md)
  showed no pass-rate benefit for +30% tokens; flip
  `agent.state_file.enabled: true` to turn it on), the stall guard
  (`agent.stall_check.*` — stall ladder and duplicate-call tripwire), the
  loop guard
  (`loop_guard.hard_block_repeat_errors`: after N identical (tool, args, error) failures
  the next attempt is refused at dispatch without executing, default 3,
  0 = off; `loop_guard.auto_delegate_after`: after N delegate-pointing
  refusals the harness runs the delegation itself, default 2 — inside a
  badged-but-planless j-space run it first closes the badge-gate ceremony
  harness-side (badge + 3-item salvage plan, attributed to the loop guard,
  never the brain); `loop_guard.research_delegate_after`: after N research
  calls, a one-shot checkpoint delegates synthesis with the gathered evidence,
  default 24, never an automatic from-scratch retry;
  `loop_guard.jspace_badge_gate`: in a j-space run, file edits outside the
  `.jspace/` ledger and delegate/spawn calls are REFUSED at dispatch until
  the `run.badge` opener and a todos plan are in place — the refusal reads
  `BLOCKED (j-space badge gate)`; default on, `false` = only a one-shot
  nudge reminds the order), the
  deliverable check
  (`deliverable_check.enabled` — named-but-missing files bounce the final
  answer back once), the verify-the-delegate bounce
  (`agent.verify_delegate_check` — a final answer that delivers a
  specialist's implementation without a check tool run after the delegation
  bounces once), the delegation review
  (`agent.verify_delegate_review` — a fresh-context judgment of the
  specialist's report by the strongest available model, never the brain;
  advisory), the exactness gate (`agent.exactness_gate` — accuracy demands like
  "be exact" / "don't guess" force verification/voting), the output-spec gate
  (`agent.output_spec_gate`, default on — explicit format constraints like
  "without abbreviations", "how many thousand", "comma-separated" seed a
  Turn-0 `[must]` requirement with concrete scale-accurate `OK / NOT` examples),
  final-answer format validation (`agent.output_validation`, default on —
  independently validates JSON syntax, numbers in words, and decimal places
  after todos clear, retrying once or retaining the answer as `unverified`; see
  [turn.md](turn.md#output-rules)), task progress snapshots (`agent.task_state`,
  default on — bounded evidence fingerprints, progress summaries, and
  repeated-result advice on long top-level runs; see
  [turn.md](turn.md#progress-snapshots)), worker prompts (`agent.worker_prompt` — specialist children run on the lean
  `prompts/worker[-<tag>].md` instead of the full gate prompt), strength
  routing & role temperatures (`agent.strength_gate`, `agent.role_temperature`,
  `agent.just_reply_check`, `agent.fresh_retry`, `agent.procedure_selector`,
  `agent.skill_autoload`, `agent.ledger_checks`/`ledger_commits`,
  `agent.verify_delegate_authored_check`), and the
  verify gate (checks, protected test files) for spawned coders.
- **Eval** — the regression harness: `eval.judge_timeout_s` bounds one judge
  call before the fallback judge takes over; `eval.invalid_on_fallback`
  (default on) records a case whose turns hit a LiteLLM fallback as invalid
  and excludes it from the tally; the rest lives in Admin → Eval.
- **Architect** — the plan-first flow for complex requests: complexity
  threshold, reviewer/arbiter models, per-unit verification.
- **Tool Selection** — which tools the model sees: `auto` = core set +
  keyword-triggered namespaces, with `tools.load` as the mid-run escape
  hatch. The `keyword_namespaces.*` entries are the trigger word lists.
  `recall.*` searches owner-scoped memory before substantive requests
  (`auto_memory`) using distinctiveness-ranked terms, Porter-stemmed tiered
  `AND`→`OR` FTS5, a multi-term `min_overlap` quorum on unsolicited hits, and
  an optional Layer 3a local reranker gate (`recall.rerank`, default `true`;
  `recall.min_rerank_score`, default `0.25`, using `tools.memory.rerank_url`
  or `tools.rag.rerank_url`), and persists explicit “remember/store …”
  requests once (`capture_explicit`). RAG joins in when a collection is
  configured or named in the request. Retrieval is local, depth-0 only and
  capped by `max_chars`; private hits taint the run as usual. Automatic RAG
  is off while `collection` is null.
- **Compaction** — superseded file-read deduplication and old-result stubs;
  execution logs keep their command, exit code, head and error tail, and only
  the newest image stays inline. Controls: read dedupe, size threshold,
  recent/pinned-result protection, pass frequency. Full evidence remains in
  the trace; events report exact saved characters and estimated saved tokens.
- **Parallel Tools** — `parallel_tools.enabled` (default `true`) runs
  independent approved tool calls of one turn concurrently; any batch
  containing a `Tool.gpu_exclusive` tool (`specialist.delegate`, `model.use`,
  `model.measure`, `serve.*`, `image.generate`, `audio.speak`/`clone`)
  automatically runs sequentially.
- **Privacy & Confirmation** — per-chat model scope (`Local only` default vs
  `All models`, API `model_scope="local"|"all"`, enforced across turns, slash
  commands, sub-agents and plugins), the taint model (non-empty private results never
  reach cloud/outbound tools without approval; empty read-only lookups stay
  untainted; taint propagates through nested agents and local workspace image
  analysis), the human-approval gate for state-changing/cloud calls, opt-in
  scoped confirmation rules (`confirmation.auto_approve_workspace_edits`,
  default `false`, for `fs.write`/`fs.edit`/`code.patch` strictly inside the
  workspace; `confirmation.allow_command_prefixes`, default `[]`, strictly for
  single metacharacter-free `bash`/`sh` commands on sandboxed `code.run` inside
  the workspace — never `test.run`, `ops.run`, unsandboxed fallbacks, `env`/
  `network` overrides, or privacy/cloud gates), and the role policy
  (`security.admin_only_tools` — admin-grade tools hidden from selection and
  refused at dispatch for non-admin accounts; extends a code-side floor in
  `runtime/loop.py` that can't be disabled; `auto_confirm` forced off for
  non-admin sessions). Details: [security.md](security.md).
- **Voice** — the `/api/voice` endpoint for native clients: persona overlay,
  model, tighter per-turn budget.
- **Trace** — the run/event database: content logging toggle, retention.
- **Web / UI** — DB paths, upload/output limits, scratch-workspace TTL, and
  `cookie_secure` (only with HTTPS — breaks login on plain HTTP).
- **Costs** — USD-per-1M-token table used for budget accounting. Local
  models are 0; every cloud alias in `litellm.yaml` needs a row or it
  silently bills $0. Seed only — afterwards edit in admin → Models → Cloud.
- **Verify / Council** — the LLM-as-a-verifier knobs (grade scale, GBNF
  constraint, repeats) and the default debate panel.
- **Model Swapping** — only the live-effective scheduler flags
  (`swap_back`, `min_free_ram_gib` — the RAM floor for the fit-aware
  scheduler's CPU-preset check; see [llama-ops.md](llama-ops.md)). The rest
  of the `models:` block is seed/boot-only and NOT shown in the editor:
  presets/GPUs/binaries/cloud models/routing priority are DB-seeded → admin → Models; `boot` and
  `default_posture` are startup-only → edit the YAML. Same for
  `processes.*` (supervisor defs, boot-only). See [models.md](models.md).
- **Tools: …** — per-tool-family knobs: `ops` (allowlisted host commands),
  `fs` (`compile_check` for `.py` edits),
  `code`/`lint` (sandbox, interpreters, `devbox.*` rootless podman container
  options — `enabled`, `image`, `network`, `idle_ttl_s`, `env` — with opt-in
  network requiring `devbox.network` + `code.run.allow_network` + `network: true`
  on the call and per-owner/per-mode cache volumes, delegate model, and
  `subcalls.*`: the mediated `llm_query` seam for snippets — caps, timeout,
  kill switch),
  `web`/`browser` (search backends, headless rendering),
  `llm` (`vision_timeout_s`), `audio` (`stt_url`),
  `memory` (optional `rerank_url` override; falls back to `tools.rag.rerank_url`),
  `serve` (managed model servers: ports, GPUs, health checks),
  `rag`/`research` (embedding/rerank endpoints, dedup),
  `mcp` (external MCP servers — managed in admin → Harness → MCP),
  `test` (the pytest harness; quick runs are wrapped in a firejail
  `sandbox_prefix` by default — `[]` disables it, and unlike `code.run` the
  default keeps network on), `schedule` (the tick and its budget).
  `call_timeout_s` is the hard per-call backstop;
  `call_timeout_overrides.*` relaxes it for legitimately slow tools
  (`0` = unwrapped, for self-bounding orchestrators like `agent.spawn`) —
  e.g. `model.measure: 1800` because measuring a preset hibernates the box
  and cold-loads a big model.
- **Plugins** (`plugins.*`) — enable toggles and per-plugin configuration for
  bundled and installed plugins (`graphify`, `benchlab`, `h5i`, `imagegen`,
  `omnivoice`, `pageindex`, `jev`, `clm`). Managed live in Admin → Studio →
  Plugins; details in [plugins.md](plugins.md).

The LiteLLM proxy (`config/litellm.yaml` seed, re-rendered from the preset
DB) keeps its 10-minute response cache for cloud aliases only; local
aliases opt out per-model — llama.cpp's prompt cache already covers the
useful part, and cached replays made repeat `council.vote` calls and judge
re-grades return earlier answers. Council ballots and eval judge grades
carry per-request nonces for the same reason.

Twelve sections — `agent`, `budgets`, `caveman`, `tool_selection`, `eval`,
plus the rail sections `security`, `loop_guard`, `privacy`, `confirmation`
and the ops sections `web`, `models`, `processes` — are validated
by typed pydantic models (`runtime/config_schema.py`) at load: values coerce
once in place (`"40"` → 40), unknown nested keys log a did-you-mean warning
(`agent.stall_check.aftr` no longer dies silently), uncoercible values warn
and pass through. Free-form maps whose keys are user data (models.presets,
the per-tool `tools.*` namespaces, per-slot process dicts) are typed as
dicts, not closed models. Saves via the admin config editor return the same
warnings; nothing is ever rejected (backcompat).

## For contributors

Adding a key to `runtime.yaml` without a matching entry in
`config/config-help.yaml` (exact dotpath or a `pattern`) **fails the test
suite** (`tests/test_config_help.py`). One short line: what it does, plus
the one caveat that bites (units, what `0`/`null` means).
