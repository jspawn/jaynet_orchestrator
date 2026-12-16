# Glossary

*All readers — the house terms (brain, specialist, dispatch, j-space, …) in one place.*

Agent tooling has no settled vocabulary — every project names the same things
differently. This file is JayNet's canonical naming. One line per term, with
a pointer to where it lives. Every term is **core** (always present) unless
tagged *(plugin)* — those ship with an optional plugin, disabled by default,
and only exist when it's enabled ([plugins.md](plugins.md)).

## The big picture

- **Harness** — everything around the model that makes it an agent: the loop,
  tools, prompts, memory, budgets, compaction, gates. Models are swappable;
  the harness is what stays. JayNet *is* a harness (plus model ops and a web
  console).
- **Orchestrator** — JayNet's own name for itself; survives in the
  `local-orchestrator` alias and the `scripts/orch` CLI.
- **Brain** — the model driving the reasoning loop (default alias
  `local-orchestrator`). Swap it via presets or `/imp`.
- **Specialist** — a model the brain delegates a task class to (coding,
  research, security): a local preset (up to three boot slots, or swapped on
  demand), an adopted LAN preset, or — in **All models** chats — a
  strength-tagged cloud model ranked in the same priority list.
- **Alias** — the LiteLLM model name everything references
  (`local-orchestrator`, `local-specialist`, `glm-5.2`, …), never a file path.

## Models & serving

- **Preset** — the admin-managed description of one model: alias, port, GPU,
  and either a `.conf` (the canonical per-backend preset conf — model path
  plus engine flags, translated at launch when the binary is non-llama) or
  a remote endpoint (adopted servers ship no `.conf`).
  Managed in Admin → Models → Presets ([models.md](models.md)).
- **Boot slot** — which preset runs permanently: brain, specialist1–3, embed,
  rerank, plus the optional vision and stt helpers. All but brain may be
  empty ([model-placement.md](model-placement.md)).
- **Vision slot** — an optional CPU llama-server with `--mmproj` (e.g.
  Qwen2.5-VL-3B); renders the `local-vision` proxy alias and backs
  `llm.call images=[...]` ([models.md](models.md#vision-stt-helpers)).
- **stt slot** — an optional CPU whisper.cpp `whisper-server`; backs the
  `audio.transcribe` tool and the chat composer's mic button
  ([models.md](models.md#vision-stt-helpers)).
- **Remote preset** — an already-running OpenAI-compatible server (llama.cpp,
  vLLM, Ollama, radiance) on another LAN box, treated like a local preset
  (including inside **Local only** chats) but never launched/stopped by JayNet
  — probe only.
- **Backend-typed preset** — a local preset whose registered binary has type
  `vllm`, `radiance` or `saber` (default `llama`); JayNet launches it itself,
  with `runtime/launch_argv.py` translating the shared conf keys. GPU-only
  ([models.md](models.md#backend-typed-presets)).
- **llama-server** — the inference binary (llama.cpp) serving one GGUF per
  process; JayNet launches and swaps these.
- **LiteLLM proxy** — the OpenAI-compatible front door (default `:4000`)
  unifying local and cloud models behind aliases; enforces the master key.
- **served_id** — the name a running llama-server reports (its `--alias`);
  matched against what the preset claims to serve.
- **Quant** — the GGUF compression level (`Q4_K_M`, `IQ4_XS`, …): smaller =
  faster + dumber.
- **Cloud model** — an external provider alias configured in Admin → Models →
  Cloud; can carry strength tags for automatic delegation in **All models**
  chats (ranked alongside local presets under Presets), answer explicit
  `llm.call` escalation, or serve as the brain via `/imp` / Brain selector.
  Always gated by model scope, approval, and taint (below).

## Agent runtime

- **Run** — one message in → agent loop → answer out. Replayable step by step
  in Admin → Status & Usage → Recent runs.
- **RunState** — the per-run mutable state object (`runtime/run_state.py`)
  the loop's guards read and write, kept out of `AgentRuntime` itself.
- **Guard / rail** — a registered check the loop applies at a fixed phase
  (pre-turn, dispatch, post-tool, final-answer) — `runtime/turn_guards.py`,
  `runtime/dispatch_guards.py`, `runtime/final_guards.py`. Mechanism, not prompt
  wording.
- **guard_fired** — the uniform event every guard application emits
  (`{"name", "phase", "turn"}`); gives each rail a measurable fire rate.
- **Bounce cap** — `agent.max_bounces_per_answer` (default 3, 0 = off): a
  final answer bounces at most N times, then is accepted with a
  `bounce_cap` event naming the suppressed guard.
- **Iteration** — one model turn inside a run (model call + its tool calls).
- **Tool** — a namespaced action the model may call (`fs.read`, `web.search`,
  …). 124 advertised core tools (+6 hidden legacy aliases, +22 bundled plugin
  tools = 152 total; 146 advertised), discovered from `tools/` and `plugins/`
  ([catalog.md](catalog.md)).
- **Slash command** — `/<something>` typed by the user. Most bypass the model
  entirely (`/help`, `/goal`, `/imp`, `/<tool>` runs one tool directly);
  `/compact` and scoped `/selftest` runs are exceptions.
- **Fast-path** — canned replies with zero model use: greetings, and the
  smoke test.
- **Smoke test** — a bare `test` as the very first message: answered by a
  model-endpoint liveness probe, not an agent run.
- **`/imp` (impersonate)** — user-bound temporary brain override (any local
  preset or configured cloud model); `/impstop` switches back. Sending turns
  with a cloud brain requires **All models** (`model_scope="all"`), otherwise
  the request returns HTTP `409`.
- **Goal (`/goal`)** — a user-bound objective pursued one turn per run until
  its done-criterion holds.
- **Loop (`/loop`)** — the fresh-context sibling of `/goal` (the "Ralph"
  pattern): every iteration starts with an empty context window; the
  workspace files are the loop's only memory and STATE.md is the state
  spine the harness carries between iterations. An optional `| check:`
  command gates completion deterministically (exit 0 = done).
- **Guided start** — the compass button next to *new chat*: two or three
  questions ("what would you like to achieve?") route to the right tool —
  plain chat, `/loop`, `/goal`, or a new project — and prefill the
  composer, never auto-send.
- **Todos** — the visible plan a multi-step run works through, shown in the
  chat's side tab. Items and requirements can carry a machine check
  (`| check: <cmd>`); the harness runs it sandboxed when the item is marked
  done, and a checked `[must]` must be verified, not just done, before the
  finish is accepted (the acceptance ledger, persisted as `ledger.json` in
  the workspace).
- **Compaction** — summarizing a conversation that outgrows the context
  window; salience-weighted, older turns collapse first.
- **Sub-agent** — a child run via `agent.spawn`, own budget, reports back.
- **Dispatch mode** — `tools.code.brain_mode: dispatch`: the brain plans,
  routes and verifies while implementation goes through
  `specialist.delegate` — enforced, not asked (the dispatch gate rejects the
  brain's own source-file writes from the first call), and the brain runs
  the lean dispatch prompt (`orchestrator.dispatch_prompt`) instead of the
  gate prompt.
- **Council** — `council.debate`: several models argue, one synthesizes.
- **Budget** — per-run caps: iterations, wall clock, tokens, cost. Admin sets
  the house default; users can narrow it.
- **Watchdog / coroner report** — postmortem written when a run gets stuck or
  fails; surfaces in the admin Flagged Chats page.
- **Trace (`trace.db`)** — every run's steps, logged; the source for Recent
  runs replay and `trace.mine` pattern mining.
- **Trajectory** — the compact tool-call sequence of a run
  (`web.search → web.fetch → …`).

## Extending JayNet

- **Skill** — a markdown playbook the agent loads on demand (`skill.load`).
  Naming one in your message ("use the X skill") pins the load mechanically:
  the web layer injects a force-load directive into the run, so the brain
  can't skip it.
- **j-space** — the shipped deliberate-workspace skill: classifies a task
  (fast / full / loop), routes to one focused module, and keeps a ledger of
  what is settled/open/next for long work. A prompt-doctrine suite (adapted
  from the Apache-2.0 J-Space Cognition Suite), NOT the interpretability
  "J-lens" research it borrows its vocabulary from — nothing here reads
  model internals. Its active pass shows as a run badge in chat.
- **j-space badge gate** — the `loop_guard.jspace_badge_gate` rail (default
  on): once j-space is loaded, edits outside the `.jspace/` ledger and
  delegate/spawn calls are refused at dispatch until the run has its badge
  opener and a todos plan (`BLOCKED (j-space badge gate)`). Off = the
  one-shot nudge is the only reminder.
- **Run badge (`run.badge`)** — a short live label on a run's footer and in
  the debug view (Ctrl+D), set by skills to show which mode is active.
- **Caveman Compression** — a controlled, compact language for model-internal
  reasoning and handoffs. JayNet applies it at generation time by scope; it
  never post-processes away words from user prose, code, JSON or evidence.
- **Subcall (`llm_query`)** — a mediated sub-LLM completion from inside a
  `code.run` python snippet (helpers `llm_query` / `llm_query_batched`, injected
  when the run grants them): billed to the run's budget, taint-gated to local
  models, capped per execution, traced as `subcall` events. The RLM primitive.
- **RLM (Recursive Language Models)** — the "context-as-variable" pattern:
  keep the long document in files, slice it programmatically, map subcalls
  over the slices, reduce yourself — instead of hauling bulk into the context
  window or compacting it away. Native in JayNet (no plugin): workspace files
  + `code.run` (language=python) + `context.stage` + subcalls; the `long-document` skill
  teaches the doctrine ([arxiv.org/abs/2512.24601](https://arxiv.org/abs/2512.24601)).
- **Context staging (`context.stage`)** — moving oversized text out of the
  conversation into a workspace file (content-hashed, idempotent), leaving a
  path to address programmatically.
- **Chain** — a small YAML pipeline of steps/tool calls.
- **Connector** — a declarative YAML package connecting JayNet to an
  external system (mail, ERP, any HTTP API); enable/RO-RW/settings per box
  in Admin → Studio → Connectors, shareable as `.jayconn` (no code, no secrets).
- **MCP bridge** — `mcp.list` / `mcp.call` to Model Context Protocol servers.
- **Custom layer** — user-built skills/chains/tools/connectors/evals under
  `<data>/custom/`; survives git pulls, wins name clashes with built-ins.
- **Studio** — the admin UI for building custom-layer items, with AI
  drafting ([studio.md](studio.md)).
- **.jaypack** — the zip export/import format for sharing custom-layer items.
- **Plugin** — an optional, toggleable capability bundle (tools + skills +
  hooks + routes in one package). Ships disabled by default; enabled in
  Admin → Studio → Plugins. Disabled or broken plugins are never imported, so they
  can't take JayNet down ([plugins.md](plugins.md)).
- **Project graph (`graph.*`, graphify plugin)** *(plugin)* — an auto-built
  map of one project's code and docs as traversable nodes/edges; the agent
  queries it (`graph.query`/`graph.explain`/`graph.path`) instead of reading
  whole files. Lives at `<project>/graphify-out/`, deleted with the project.
  Not the kg knowledge graph below — this one is derived, not curated.
- **Wiki (`/llmwiki`)** — curated memory pages the agent maintains; global or
  per-project (deleted with the project).
- **Charter (`/charter`)** — a project wiki's first pages (overview, goals,
  constraints, glossary, decisions), compiled from a short interview when a
  project is created; offered by the new-project dialog.

## Data & memory

- **Memory (`memory.*`)** — persistent notes across chats.
- **Knowledge graph (`kg.*`)** — the curated store of facts and relations
  you or the agent teach it, across chats. Not the graphify project graph
  above — this one is curated, not derived.
- **RAG** — retrieval over your own documents: embed (`:8095`) + optional
  rerank (`:8096`) models, both CPU.
- **Collection** — one RAG document set.
- **Project** — a workspace with its own files, chats and wiki; deleted as a
  unit.
- **Chat scratch** — per-chat temporary file area, auto-swept.
- **Outputs / deliverables** — files a run produces; they expire unless you
  save them.
- **Saved chat** — chats are unsaved by default (per-browser); the save
  button or the user-menu toggle keeps them.

## Privacy & safety

- **Model scope (`Local only` / `All models`)** — per-chat header toggle
  (`Alt+M`, API `model_scope="local"|"all"`). Both run the full harness; every
  new or reopened chat defaults to **Local only** (zero cloud LLM calls;
  adopted LAN presets count as local; web tools stay available), while **All
  models** enables cloud brains and strength-ranked cloud specialists under
  the existing taint and approval gates.
- **Taint** — non-empty output of a private tool marks the conversation (empty
  read-only lookups stay untainted; taint propagates monotonically back from
  nested sub-agents and local workspace image analysis); while tainted, nothing
  leaves for the cloud or outbound tools unless you explicitly share it.
- **Cloud gate** — cloud calls need approval up front; local models are the
  default for everything.
- **Confirmation** — destructive and outbound tools ask before acting; opt-in
  scoped rules (`confirmation.auto_approve_workspace_edits` and sandboxed
  `code.run`-only `confirmation.allow_command_prefixes`) can speed up safe
  local work without bypassing privacy or cloud gates.
- **Sandbox** — `code.run` / `test.run` execute under firejail (Linux), or in
  a per-run podman **devbox** container when `tools.code.devbox` is enabled —
  a toolchain image (Rust, Go, Node, C/C++, Java, .NET) so builds don't
  depend on the host.

## Evals & quality

- **Eval case** — a YAML test for the harness: prompt + expectations, stored
  like chains (`evals/` built-in, custom layer for your own). Beyond the
  judge rubric, a case can carry deterministic graders (`answer_exact_any`
  exact match, a `checker` script) and an optional podman `container` to run
  inside.
- **Eval run / suite** — cases executed through the real agent loop, scored
  per case.
- **Judge** — the model that scores eval answers (config:
  `eval.judge_model`).
- **Driver** — the model that turns failures into concrete fix proposals.
- **Proposal** — a suggested fix (prompt, skill, tool description, config);
  accepting one with one admin click appends a reversible version to the
  source brain's per-preset overlay in `presets.db` (`preset_overlay_versions`;
  legacy proposals without a brain identity fall back to the global custom
  layer), and the next suite measures the effect.
- **Harness experiment** — an admin-run baseline → two scoped candidates →
  composed comparison over one scripted case. Overlays stay run-scoped; only an
  explicit action turns the result into ordinary gated proposals.
- **Benchmark** — fixed-seed comparison runs across models (same harness, no
  proposals) — answers "which brain is better *here*?".
- **Guard ablation** — a benchmark variant with `guards_off: [names]` runs
  the suite with one rail disabled, so each guard's payoff is measured
  instead of assumed.
- **benchlab** *(plugin)* — the opt-in plugin that imports *public agent
  benchmarks* (Terminal-Bench 4.1, BrowseComp, BFCL v4) as eval cases. Distinct from the
  Benchmark sub-tab above: benchlab supplies standardized cases; the
  Benchmark sub-tab compares brains over any suite.
- **Flag** — a user marks a bad session (optionally including private
  context); lands in the admin Flagged Chats page and can become a new eval case.
