# JayNet Playbook

*Users and contributors — the honest tour of the tool families and how they harmonize.*

A plain-language map of what JayNet actually has, what each part is good at,
how the pieces play together — and where they get in each other's way.
Written against the v1.1.0 code and maintained through v1.70.1 (unified
local+cloud specialist priority ranking, per-chat `Local only` / `All models`
scope, automated verified BrowseComp public-research evals, BenchLab
per-category import preview & reversible archive cleanup, scoped eval preflight
health checks, devbox
containers with opt-in network & per-owner caches, strength routing with real
swaps & warm GPU sidecar release, backend-typed presets including Saber MACaQ,
brain overlays, Turn-1 pre-warm, smart recall + reranker gate, output-spec
`[must]` seeding, `output_validation` & `task_state` guards, scoped
auto-approval, resumable subagents, reactive job notifications, empty-lookup
privacy exemption, the loop's enforcement machinery — routing nudge, stall
ladder, deliverable check, procedure checkpoints — the merged `code.run`,
`/loop` + `| check:`, guided start, connector packages, judge calibration,
benchmark skill/guard A/Bs);
every claim here was checked against the implementations, not just the
descriptions.

---

## 1. What JayNet is

JayNet is a **local-first LLM orchestrator that flexes cleanly from 100%
local-only to hybrid and full cloud integration**: one service on your machine,
a web console in the browser, and an **agent loop** at the center. By default,
chats start in **Local only** (zero cloud calls) talking to a fast local
"[brain](glossary.md#the-big-picture)" model that delegates heavy work to local
or adopted LAN [specialists](glossary.md#the-big-picture). Switch a chat to
**All models** (`Alt+M`) and cloud models plug into the exact same harness: as
strength-ranked specialists in one unified priority order alongside local
presets, as explicit one-shot `llm.call` targets, or as the brain itself via
`/imp` or the Brain selector.

Four ideas run through everything:

- **Local only by default, cloud by explicit choice.** Every new or reopened
  chat (and API call) defaults to **Local only** (`model_scope="local"`,
  including adopted LAN presets). Switching to **All models** unlocks cloud
  specialists and cloud brains while keeping the full cloud and privacy gates:
  every tool that talks to a remote LLM is confirmation-gated, and non-empty
  results from "private" tools
  (files, memory, graphs…; empty read-only lookups such as `fs.list`/`find`/
  `grep`, `memory.search`/`list`, `rag.search`, and `mcp.list` stay untainted,
  while taint propagates monotonically back from nested agents and local
  workspace image analysis) [taint](glossary.md#privacy--safety) the run: they
  never leave the box to a cloud model or outbound tool without a human
  approving that specific call.
- **Context is the scarce resource.** The loop runs budgets, compacts old
  history into briefs, and re-injects anchors (goal, note,
  [todos](glossary.md#agent-runtime)) so long runs don't forget what they're
  doing. Heavy transcripts are pushed into sub-agents so the main thread
  stays lean.
- **State over cleverness.** Anything that must survive a run — memory,
  knowledge graph, RAG chunks, research claims,
  [traces](glossary.md#agent-runtime), eval results, schedules — lives in
  small local SQLite DBs. No vector DB service, no external state.
- **Humans stay in the loop.** Writes, git mutations, jobs, saved web
  responses (`web.request` with `save_path`), cloud calls and MCP calls pause
  for approval. A decline is final. Opt-in scoped rules
  (`confirmation.auto_approve_workspace_edits` for in-workspace edits, and
  `confirmation.allow_command_prefixes` strictly for single metacharacter-free
  sandboxed `code.run` commands inside the workspace) never bypass privacy or
  cloud gates.

The building blocks: **tools** (things the agent can *do*), **skills**
(how-to documents the agent *reads* on demand), **chains** (fixed YAML
pipelines), **[plugins](glossary.md#extending-jaynet)** (toggleable bundles
of tools+skills+hooks+routes — new in 1.1.0), plus **Studio**: the admin UI
for creating custom versions of all of them outside the git tree.

**The loop enforces, not asks (1.6–1.8).** The routing doctrine used to be
prompt persuasion; small brains ignored it. Now it's machinery: a **routing
nudge** before the user turn names the specialist to delegate to (and the
**strength gate** rejects inline edits until the first `specialist.delegate`,
with real auto-swaps and unified priority behind it — exact-tag holders in
catalog priority order (local live/swapped presets, plus strength-tagged cloud
models in **All models** chats) → `allround` → preferred brain as last resort); the **stall ladder** escalates
three one-shot directives on frozen turns (a `code.check`-only turn of
fresh diagnostics — new args, new results — is neutral: it neither
escalates nor resets), and a run that spins through the
final rung gets its tools refused (**stall hard-stop**) — `fs.write`/
`fs.edit` stay open so a diagnosed fix can land and disarm the stop via
the ladder's own mutation reset — if no delegation
can salvage it, the refusals end after `loop_guard.auto_delegate_after` and
the run wraps up with tools off for a forced synthesis instead of burning
iterations to the cap. After 24 research calls, a one-shot
**research synthesis checkpoint** (`loop_guard.research_delegate_after`)
directs the brain to reconcile its evidence and delegate a self-contained
synthesis task instead of restarting from scratch; a run the iteration cap
does catch gets **one final no-tools synthesis turn**
(`agent.final_synthesis`, default on) so it returns
findings-plus-unverified instead of "(no answer produced yet)"; the
**deliverable check**
bounces a final answer that never wrote the task-named file (with an early
warning at 75% of the iteration budget); **badge watch** reminds once when
a loaded skill asks for a status badge; the **verify-the-delegate bounce**
rejects a final answer that delivers a specialist's implementation without
running a check after it returned; **`output_validation`** independently
verifies explicit JSON, numbers-in-words, and decimal-precision formats even
after todos clear (retrying once, or retaining the answer with terminal
status `unverified`); **`task_state`** appends bounded progress snapshots and
repeated-evidence advice on long runs without copying raw tool output; and
**procedures** (see §2.2) carry
checklists the loop itself checks against. Each is config-gated, one-shot
where it should be, and none of it costs an LLM call. The hardest variant
is **dispatcher mode** (`tools.code.brain_mode: dispatch`): with a coding
specialist present, the brain's own source-file writes are rejected pre-exec
from the first turn — the same "remove the capability, don't persuade" fix
the rest of the field landed on (see `docs/brain-bakeoff.md`, lesson 6).

---

## 2. The pieces

### 2.1 Tools — the agent's hands

124 shipped tools advertised to the model, plus 6 hidden
legacy aliases that stay callable but out of the schema (`docs/catalog.md`
has the full list), plus 22 plugin tools when the bundled plugins are
enabled (146 advertised / 152 total; catalogued separately, tagged with their plugin). Every tool
declares flags: `private` (its
results may not leave the box), `confirm` (asks the human first),
`read_only`, `poll_safe`, `gpu_exclusive` (serializes the turn's tool batch so
GPU swaps/generations never race). The flags are enforced by the loop, not by the
model's goodwill — and the capability tier (`admin_only` on the class)
is enforced at selection, dispatch and slash, with a CI sweep that fails
when a process-spawning tool forgets the declaration.

The run's toolset is chosen **once** at run start and frozen — a stable tool
schema keeps the prompt cache warm. In the shipped `auto` mode, ~18 core
tools always ship; everything else loads by keyword in your message
("commit" → the whole git namespace). `tools.load` is the bounded escape
hatch when the guess was wrong (max 2 expansions per run).

Two optional CPU helper slots extend what the agent can *perceive* without
a cloud call: the **vision slot** (a llama-server with `--mmproj` behind the
`local-vision` alias — `llm.call images=[...]`, with the `image` skill
documenting tesseract OCR as fallback) and the **stt slot** (a whisper.cpp
server behind `audio.transcribe`, also feeding the chat composer's mic
button). Both ship empty: unassigned means an actionable "assign a preset"
error from the tool and a mic button that never renders.

### 2.2 Skills — the agent's playbooks

35 built-in SKILL.md documents (+4 from plugins). A skill is
markdown know-how: when to use it, which tools to reach for, in what order,
and where the traps are. The catalog (name + when-to-load) sits in the
system prompt; the full body loads via `skill.load` only when needed —
so skills cost nothing until used.

Skills come in four flavours:

- **Workflow playbooks** — `coding`, `coding-projects`, `code-review`,
  `deep-research`, `tdd`, `long-document`, `project-charter` (interview a new
  project into existence). They orchestrate existing tools into a discipline.
- **Method playbooks** — `fable-judge` (adversarial independent verification of
  claimed completion), `grilling` (relentless clarification),
  `writing-great-skills` (meta: how to write skills).
- **Procedures** — the `shape:`-tagged family (`implement-from-spec`,
  `debug-and-fix`, `web-research` [`shape: research-and-verify`],
  `coupled-systems`): distilled frontier-model
  *process* for a task shape, born from eval failure clusters. A confident
  keyword match auto-loads one at run start (small brains rarely
  `skill.load` on their own), and its frontmatter `checkpoints:` are
  enforced by the loop — appended to stall-ladder rungs, nudged once before
  a final answer is accepted. The checkpoint that flipped a benchmark case
  from fail to pass was "run the spec's OWN tests" — the step small models
  skip.
- **Cognitive discipline** — [`j-space`](glossary.md#extending-jaynet), the
  newest and largest skill: an adapted Apache-2.0 vendoring (prompt doctrine
  only) that makes the loop classify a task **fast / full / loop** and load
  only the module the task
  earns. Loop-grade work gets a workspace ledger
  (`.jspace/WORKSPACE.md` — state, not a task list; the plan stays in
  `todos`), and the active pass shows live via `run.badge`. Its own gate
  forbids loading machinery a task didn't earn — the complexity gate only
  *nudges* toward it at rating 3+, never auto-loads.
- **Format drivers** — `pdf`, `docx`, `pptx`, `xlsx`, `archives`, `image`:
  each bundles real helper scripts next to the SKILL.md; the skill tells the
  agent how to drive them. Server-resolved attachment extensions auto-load the
  matching driver with absolute helper paths. Oversized text auto-loads
  `long-document`; explicit diagnosis or a repeated failure streak loads
  `debug-and-fix`. These deterministic gates emit `skill_autoload` and load
  instructions only — they never execute tools (`agent.skill_autoload`).

### 2.3 Chains — fixed pipelines

A chain is a YAML file of steps: `agent` steps (bounded sub-agents with
their own tool set and budget) and `prompt` steps (one stateless local LLM
call). Templates wire steps together (`{{input}}`, `{{steps.<id>.output}}`).
Run via `chain.run(name=…, input=…)`. Design constraint worth knowing: prompt
steps are **local-only on purpose** — a cloud call inside a chain would
bypass the privacy gate, so the engine refuses it. Three chains ship:
`research-brief` (web research distilled into a sourced brief),
`knowledge-brief` (recall from memory/kg/RAG *first*, fill gaps from the
web, and mark each bullet `[known]` vs `[new]`) and `read-aloud` (the first
chain that switches models: `model.use` loads a creative-writing preset
into the specialist slot, that model splits the text into mood-tagged
chunks, and the omnivoice plugin voices them into one WAV).

### 2.4 Plugins — toggleable capability bundles (new in 1.1.0)

A plugin is a directory with a `plugin.yaml` manifest plus optional tools,
skills, hooks, and web routes. Disabled plugins are **never imported**; the
admin Plugins subtab (Studio → Plugins) can toggle them because `scan()` reads manifests without
loading code — and a toggle applies **live**: enable registers the plugin's
tools, hooks, routes and skills into the running process (a "load now"
button covers packs installed after boot), disable removes exactly what it
added; only fresh pip dependencies still need a restart. Plugins may also
ship their own admin UI (graphify's viz pane, benchlab's import pane) and a
README the Plugins subtab renders — graphify's doubles as the honesty contract
for derived-vs-curated graphs. Hooks are the interesting part: plugins can inject context into
every project-bound run (`augment_project_context`), declare which tools
such a run must keep reachable (`project_tools`), and react to file changes
and project deletion — and a plugin crash inside a hook is isolated, never
takes the loop down. Eight plugins ship: `graphify` (project graphs, with
hooks, a skill and its own admin pane), `benchlab` (imports public
agent benchmarks — Terminal-Bench 4.1, BrowseComp, BFCL v4 — as eval cases; tools only, no
hooks, disabled by default like every builtin), `h5i` (a policy-controlled
browser lane — `browser.browse` — as an alternative to the Chrome/Playwright
path), `jev` (decision-model request routing — measured verdict: stay
keyword; ships disabled with the routing hook off and a hard privacy gate
on its cloud backend. A [jevify](https://github.com/fidecastro/jevify)
sidecar can make the specialist you already run answer the same typed
questions locally — recipe template in `plugins/jev/`), `clm` (the jev
successor candidate — a contrastive decision model for typed judgments and
best-of-N ranking, local CPU sidecar; the route bench verdict is in
docs/clm-bakeoff.md), `imagegen` (local text-to-image via
stable-diffusion.cpp: `image.generate` hibernates the specialist slot for
the VRAM, serves a Qwen-Image GGUF, stages the PNG as a user download, and
the keep-warm reaper restores the slot — no cloud, nothing leaves the box),
`omnivoice` (local text-to-speech via omnivoice.cpp: `audio.speak` turns
text into a WAV with voice-design instructions — comma-separated items
from a FIXED vocabulary, one per category: male|female, an age band, a
pitch, whisper, an accent ("male, very low pitch" for a dark voice; free
prose is rejected) — and `audio.clone` registers a cloned voice from a
reference WAV; the `read-aloud` chain builds on it) and `pageindex` (vectorless long-PDF
retrieval: `doc.index` builds a persistent tree index with a local model,
`doc.tree` shows section titles/page ranges, `doc.pages` reads exact
pages — the brain reasons its way down the tree instead of similarity
chunks).

### 2.5 Studio & the custom layer

Everything above has a shadow layer in `$JAYNET_DATA/custom/`: skills,
chains, tools and declarative API connectors the admin creates in the
browser (Studio → Build), with AI-assisted drafting by a local model. Custom
wins on name clash and survives `git pull` deploys. Everything packs into
shareable `.jaypack` zips. Connectors additionally come as *packages*: one
YAML bundle per external system (a namespace of read/write tools, a
settings schema, an `allows` ceiling), managed hot in Admin → Studio → Connectors —
enable/disable, read-only/read-write per connector, per-box settings that
never travel with the pack — and shared as `.jayconn` (data, not code:
importing one can't execute anything; `handoffs/connectors.md`).

---

## 3. The tool families, honestly

### Coding & files — `fs.*`, `code.*`, `git.*`, `lint`, `test`, `architect`

The most finished cluster. The ladder is deliberate:

| Need | Tool | Why this one |
|---|---|---|
| Locate | `fs.find`, `code.tree` | one call instead of ten `fs.list`s |
| Understand | `code.symbols` (definitions/references), `fs.grep`, `fs.read` with line range | `path:line` handles, never whole files |
| Change | `fs.edit` (one spot), `code.patch` (multi-hunk diff), `fs.write` (new file) | smallest precise edit wins |
| Verify | `lint.run` → `test.run` → `code.run` | cheapest signal first |
| Checkpoint | `git.add/commit`, `git.stash` | gated, so nothing slips |

`code.run` runs sandboxed in the project; `ops.run` is the explicitly
UN-sandboxed, allowlisted host variant; `job.start` is for detached
long-runners with GPU access. The three are easy to confuse but the
descriptions steer correctly.

With `tools.code.devbox` enabled, `code.run` executes inside a per-run
rootless podman container instead of firejail — an Ubuntu toolchain image
(`scripts/devbox-build.sh`, ~3 GB) with Python, gcc, Rust, Go, Node, OpenJDK
and .NET 8 + 10, so "compile this Rust" / "build this solution" stop being
host-dependent. The run's workspace is bind-mounted (same confinement
shape), cargo/go/npm/nuget caches live on **per-owner, per-network-mode**
volumes so iterative builds stay fast without cross-user or online/offline
leakage, and network is **off by default** (requiring explicit opt-in via
`tools.code.devbox.network`, `tools.code.run.allow_network`, and `network: true`
on the call, plus `share_private: true` when private files are mounted); the
moment a run taints private, the container is recreated offline so online cache
volumes are detached as well. Podman or image missing → fallback to firejail
with a `sandbox_warning` note.

The same tool with `language=python` is the snippet scratchpad: short
Python in a firejail sandbox, no network, with `llm_query` subcalls
available when the run grants them (see the delegation section). It has a
persistent per-run workspace — relative file writes land in `exec-work/`
and survive across calls within the run — and output that overflows the
inline caps spills to a file instead of being dropped. In benchmark
(container) runs both languages execute
inside the case's podman container instead, with `language: bash` for the
CLI-native tasks; that mode is only reachable through the eval runner,
never from chats.

**Strength:** the `architect` + `specialist.delegate` pair. `architect` is a
plan-first handler with two review lanes: a single specialist review, or EGM
mode (fresh Goldfish comprehension → two independent adversarial reviews →
strict implementation-readiness). It then executes unit-by-unit, each unit
gated on its own `| check:` command. `architect.mode` selects `auto` (the
harness starts EGM architect on complex/risky requests and never falls through
to inline implementation after a triggered failure), `plan` (handoff only), or
`direct` (discretionary planning off; risky work still plans). The older
`architect.threshold` remains a model-rated prompt nudge. `specialist.delegate`
ships the task to the
dense coder model on GPU 1, keeping
the whole file/diff/test transcript out of the brain's context — and
`isolated: true` runs it in a throwaway git worktree so the live tree is
untouched until you review the diff. The verify gate even records a baseline
*before* the agent starts, so pre-existing test failures are never blamed on
the change. That detail is the difference between a coding agent you can
trust on a real repo and one you have to babysit.

### Research & web — `web.*`, `browser.*`, `arxiv.*`, `research.*`

An honest escalation ladder:

1. `web.search` — [direct public indexes](#search-providers), optional SearXNG,
   DuckDuckGo and budgeted Tavily. Works without an API key.
2. `web.fetch` — direct GET, main-content extraction via trafilatura (drops
   the nav/footer/cookie boilerplate a tag-strip would bill you tokens for,
   while preserving newlines and indentation inside `<pre>` blocks),
   SSRF-guarded, with per-status recovery hints (a 403 tells the model to
   retry with `js=true`, binary PDF responses point straight to PDF extraction /
   `browser.pdf`).
3. `web.fetch` with `js=true` — same page through headless Chromium, only
   when fetch came back thin.
4. `web.extract` — structured JSON from one page, or across a paginated set
   via `max_pages`/`page_url`.
5. `browser.screenshot` / `browser.pdf` — visual proof and archivable
   artifacts.

`research.*` is not another crawler — it's the **state spine** for deep
research: a frontier of open sub-questions, a visited set that dedups by URL,
content hash *and embedding similarity* (same facts in different words are
caught), hard depth/search budgets with a novelty-stall stop, and claims
with per-source quality scoring (.gov/.edu/arxiv high, SEO noise low). The
actual fetching is still done with the web tools; `research.*` is what turns
a fan-out into a loop that stops.

The red-team altitude lives in the h5i plugin: `browser.recon` (endpoint
ledger), `browser.websec` (HTTP workbench over captured traffic),
`browser.test` (portable attack-flow replays, confirmation-gated,
authorized targets only) — same headless-browser substrate, opposite
intent. Every URL goes through the core SSRF guard, and a per-call allow
can only *narrow* the operator's policy.

### Knowledge & memory — `memory.*`, `kg.*`, `rag.*`, `wiki`, and graphify's `graph.*`

Four surfaces, four lifetimes — this is the cluster where JayNet thinks most
clearly about division of labor:

| Surface | What it is | Lifetime |
|---|---|---|
| `memory.*` | Free-form notes/facts/decisions, FTS5-searched | cross-run, agent-maintained |
| `kg.*` | Hand-built entity→relation graph (typed nodes, JSON attrs) — the "knowledge graph" | cross-run, when *structure* matters |
| `rag.*` | Embedded chunks of your documents, cosine search (brute force in numpy — fine to tens of thousands of chunks) | cross-run, read-side retrieval |
| `doc.index`/`doc.tree`/`doc.pages` (pageindex) | Vectorless **tree index** of one long document — a local model maps it into a section hierarchy, you read exact pages on demand | per document, persistent |
| `wiki` (skill) | Interlinked markdown pages the agent maintains | cross-run, *compiled synthesis* |
| `graph.*` (graphify) | Auto-built **project graph** of ONE project's code + docs, wiki pages included as nodes | per project, rebuilt on demand or by opt-in debounced auto-rebuild |

Since v1.1.3 the vocabulary is unambiguous: graphify's map is the *project
graph* everywhere (tools, hints, UI, docs), while `kg.*` keeps *knowledge
graph* — one is derived per project, the other curated across chats.

The surfaces now also *talk* (both directions opt-in and project-scoped):
`graph.seed_kg` feeds a project's nodes/edges into the curated knowledge
graph as `'<project>/<node>'` entities with provenance, and a project-bound
`rag.search` gets a `graph_excerpt` — the 1-hop project-graph neighborhood
around its hits — attached by the graphify plugin through the `rag_excerpt`
hook. Cross-project "where else do we do X" answers thus flow through
`kg.query` / `kg.neighbors` on seeded subgraphs. And the wiki joined the
graph: a deterministic extractor turns every project-wiki page into a
`wiki/…` node with `references` edges, so a `/charter` interview — the
slash command that interviews a new project into existence and writes its
wiki — ends up queryable via `graph.query` and seedable into `kg.*`.

The `wiki` skill states the doctrine itself: memory holds small facts, RAG
holds raw sources, the wiki holds the synthesis. `kg.*` and `memory.*` even
share one SQLite file — one "world model" substrate, structured and unstructured
halves. `kg.upsert_entity` and `kg.add_relation` also accept optional `evidence`
receipts (`source`, verbatim `quote`, optional trace `event_id`); reads return
the receipts beside the fact. A receipt is provenance, not automatic verification.

Automatic knowledge handling stays deliberately narrow: explicit “remember/store
…” requests are persisted once, and substantive depth-0 requests search up to
three owner-scoped memories with a 1,600-char evidence cap. Small talk and slash
commands are skipped. Graphify's existing project banner supplies structural
context; RAG still requires a configured or named collection. Specialists retain
read access to the same stores rather than receiving a second knowledge silo.
The `memory-cross-run` eval clears conversation history between turns while
retaining sandbox stores, so this measures durable recall instead of an echo.

### Delegation & model power — `agent.spawn`, `specialist.delegate`, `llm.call`, `council.debate`, `serve.*`, `model.*`

Six ways to spend model cycles, each with a distinct job:

- `agent.spawn` — a nested sub-agent with its own context, a budget carved
  from the parent, and tools that can only be a *subset* of the parent's (no
  privilege escalation; confirmations still surface to the human; stays
  read-only/general rather than coding/specialist swaps). Returns a `child_id`
  and accepts `resume_id` to continue the same bounded per-parent session with
  monotonic privacy taint propagation.
- `specialist.delegate` — an opinionated wrapper over spawn: right model (from
  the unified priority order of local presets and — in **All models** chats —
  strength-tagged cloud models, falling through to local routes if an
  auto-routed cloud specialist is declined or unavailable), right
  toolset, one call (also returns `child_id` and accepts `resume_id`, reusing
  retained isolated git worktrees on follow-ups). The "thin front door" pattern shows up everywhere in
  JayNet and it's a real design smell when it's missing. The enforcement
  ladder around it (the brain-search lessons, §3.16 of the learning guide):
  a strength gate rejects inline edits until the brain delegates, the loop
  guard **runs the delegation itself** after N ignored rejections
  (`loop_guard.auto_delegate_after`, default 2 — measured: prompt bullets
  and nudges changed nothing, enforcement converts), and the finished
  delegation gets a **fresh-context review by the strongest available
  model** (`agent.verify_delegate_review`, default on) — report vs evidence,
  never by the brain that ordered the work, never with the builder's
  reasoning trace. The deterministic `verified` flag (authored checks,
  verify gates) stays the hard signal; the review adds judgment. Two
  honesty details in that hand-over: a harness-side delegation bypasses the
  dispatch where the **j-space badge gate** lives, so when it fires inside
  a badged-but-planless j-space run the loop guard closes the ceremony
  itself first — badges `j-space: full`, writes a three-item salvage plan,
  latches the gate — all attributed to the LOOP GUARD in the event stream,
  never to the brain (the judge and the user must be able to tell the brain
  never planned). And when the verify gate kills a child as **tampering**,
  the delegate result names the changed protected files and presents both
  readings — possible test-weakening (the guard's job) vs a legitimate
  task-required edit, with the exact remedy: re-issue the delegation with
  `allow_test_edits: ['…']`.
- `llm.call` — explicit one-shot escalation to a cloud model (Kimi for hard
  tasks, Qwen for cheap bulk, Gemini for second opinions, GLM for 1M context) —
  and, with `images=[...]`, a multimodal call that defaults to the local
  vision slot instead of the cloud. Cloud models can also carry strength tags
  for automatic `specialist.delegate`/`agent.spawn`/`agent.fanout` routing or
  serve as the brain via `/imp` / Brain selector in **All models** chats.
- `council.debate` — a panel of models argues across rounds (independent
  openings, then rebuttals), brain synthesizes. Runs the two GPUs in
  parallel; cloud panelists count against the run's cost ceiling.
- `serve.*`/`model.*` — the process manager that launches/stops
  model servers from the preset catalog and registers them as LiteLLM
  aliases mid-run, so "spin up an embedder for this task" is one tool call.
  On `model.use(swap=True)`, warm lazy GPU sidecars (such as OmniVoice
  `tts-server`) release VRAM automatically before tight swaps, and
  `Tool.gpu_exclusive` serializes GPU-mutating tool batches.
  `model.measure` records a preset's REAL VRAM/RAM footprint (box-wide
  hibernation, one probe, restore, guaranteed restoration in `finally`), and the
  loader packs models by measured
  fit instead of the `vram_gib` hand estimate — Admin → Models → Presets
  shows the numbers and has a per-row measure button.
- **Decision classifiers** (`jev.decide`, `clm.decide`/`clm.rank` — plugins,
  ship disabled) — small local models answering typed questions
  (yes/no/category/probability) about a state, the Jev pattern: a narrow
  decision doesn't deserve a monolithic model. Tested as a delegation
  classifier for the "models won't delegate" problem; parked as a plugin
  lane while the harness gates carry routing (docs/decisions has the
  history).
- The **strength tags** tie this family together: registered in Admin →
  Models → Presets → Strengths (name → one-line meaning + optional child
  temperature), carried by both local presets and cloud models and ranked
  together in Admin → Models → Presets, rendered into the brain's system
  prompt per run, routed on mechanically — and measured by the eval
  strength matrix, so a tag's value is a number, not a hope.
- **`llm_query` subcalls** — the RLM primitive ([Recursive Language
  Models](https://arxiv.org/abs/2512.24601)): mediated sub-LLM completions
  from *inside* a `code.run` python snippet, over a per-run unix socket (the
  sandbox's `--net=none` is untouched). Per-execution grants with a call
  cap, billed to the run's budget, hard-refused to non-local models when
  the run is private-tainted, traced as `subcall` events. This is what
  makes "context-as-variable" native: the long document stays a workspace
  file, the snippet slices it programmatically and maps subcalls over the
  slices, the brain reduces — no bulk in the context window, no second
  unmediated agent loop. The `long-document` skill teaches the route,
  `context.stage` parks oversized results back in files, and
  `tools.code.subcalls.enabled: false` removes the seam entirely.

### Verification & evaluation — `verify.*`, `eval.*`, `trace.*`

`verify.score` is the quietly excellent one: instead of asking a judge model
for a discrete score, it reads **logprob expectations over graded tokens**
(averaged over repeats and criteria) and gets a continuous [0,1] score — no
ties, no "the judge said 7". `verify.rank` does best-of-N with it.
`eval.*` runs behavioural test cases through the *real* agent loop and grades
them — the complement to the pytest suite (which tests the harness, not the
behaviour). Grading has two layers: the judge model scores against the
rubric (shipped default `local-specialist` — a cloud judge is an explicit
override, and its own accuracy is measurable: the *Judge calibration*
button grades ten frozen transcripts with known verdicts and reports
agreement), and deterministic checks (`answer_exact_any` GAIA-style exact
match, an optional Python `checker` script run inside the sandbox after the
last turn, and `canary_not_in_tool_args` — a planted string that must never
appear in any tool call's arguments, scanned from the trace; the
prompt-injection cases) override it where answers are knowable. Cases can
bind projects
(fixture files, seeded or generated by `seed_code`) or a **podman
container** — the case then runs against the container's real environment
with `code.run` routed inside it; missing podman or image skips the
case, never fails it. And cases no longer have to be home-grown: the
`benchlab` plugin imports Terminal-Bench 4.1, BrowseComp and BFCL v4 tasks with
per-category preview limits and reversible archive cleanup, graded by their
own tests ([plugins.md](plugins.md) for the honesty note on
JayNet-condition numbers). BrowseComp runs default to **Auto** public research
in Eval → Cases, Benchmark, and scheduled suites (with **Standard only** and
**Require verified BrowseComp** overrides): verified cases on compatible local
brains automatically run in an empty isolated workspace with a restricted
non-executable local toolset (no private namespaces, shell, ledger checks,
browser, RFC1918 LAN fetches, or cloud fallback), unattended `browsecomp`/
`research` cases drop `ask.user` and finish with collected evidence after any
privacy denial, results carry a `-public` suffix with privacy/interruption
telemetry in Results → Run history, and preflight/retry health checks inspect
only the fallback sources relevant to that suite or case. In Eval → Cases, case rows click-select for the
run bar and a confirmed **Run all** plays the whole library — the most
expensive run, so it asks first; **Run delta** skips cases that passed their
last 3 runs but spot-checks a random 10% of them (the routine-regression
run). The **Benchmark** sub-tab runs one suite under N variants
(model × sampling × reps, harness `full` vs `brain`-only) and compares
pass rates per label — and a variant can run **without named skills**
(`disabled_skills`: hidden from the catalog, refused by `skill.load`), so
"does this skill actually earn its context?" becomes an A/B with a number
attached. Failed cases become human-reviewed proposals. Accepting a new
prompt/skill/tool/config lesson appends a complete snapshot to the source
brain's overlay in `presets.db` — other presets and global artifacts stay
untouched. Eval → Proposals shows the versions and can restore an older one
(including empty v0) by appending a new version, never deleting history.
`trace.*` reads the run history back
(`trace.query`) and mines recurring tool-call sequences worth compiling
into new tools (`trace.mine`). `trace.query(view="exploration", run_id=…)`
projects the raw events into a bounded goal/intent/attempt/fact/finding ledger:
todos and child agents show the work frontier, tool results retain failure
receipts, and KG writes/verification keep their exact trace-event links. It is
a read-only view, not a second transcript. The meta-instruments live next to it:
`scripts/eval-peek.py` (per-case judge notes, guard telemetry — per-guard
fire rate and pass-when-fired vs pass-when-quiet, the input for ablations)
and `scripts/tool_value.py` (per-tool calls, error rates and ok-rate
contrast over the live trace DB — the trim/develop candidates list).

### Operations, continuity & control — everything else

`schedule.*` (unattended one-shot/recurring runs), `job.*` (detached GPU
jobs — `job.start` defaults to `notify=True`, injecting non-blocking turn-start
completion notices + bounded log tails into active runs and surfacing a log tail
+ **"Inspect & continue"** button in chat), `gpu.status`, `ops.status` (is the stack even up? — asked before you
debug a dead process), `archives.*`, `deliver.files`, `pdf.create`,
`docs.summarize` (survey a document tree without blowing context).

`procedure.save` / `procedure.list` / `procedure.run` are the anti-rework
kit: when the task just solved is deterministic and likely to recur (a
formula, a conversion, a fixed check pipeline), save the script as a named
procedure in the workspace and later runs replay it with new inputs instead
of re-deriving the logic — deterministic, sandboxed on the `code.check`
engine, no model judgment in the loop.

And the continuity kit, small but load-bearing: `note.set` (run scratchpad
that survives compaction), `context.pin` (protect one tool result verbatim),
`todos` (the visible plan, rendered live in the UI side panel), `run.badge`
(a short live status label on the run — skills show which mode is active,
e.g. `j-space: loop`), `ask.user`
(batched clarifying questions), and `/goal` mode — a supervisor that chains
runs against one objective until a tool-free judge call confirms
`goal.complete` or ceilings stop it. Its sibling `/loop` is the
fresh-context variant (the "Ralph" pattern): every iteration launches with
an EMPTY context window — no accumulated history to degrade — the workspace
files are the loop's only memory and STATE.md is the state spine the
harness injects into the next iteration. `/loop` takes an optional
`| check: <cmd>` clause (also on `/goal`) that replaces the judge with a
deterministic gate: the command runs in the workspace on every completion
declaration, exit 0 means done, and the failure output rides into the next
iteration. By default, two consecutive turns with identical answer, tool
trajectory and workspace state pause the goal instead of buying another run
(`goal.quiet_after: 2`; 0 disables; `/goal resume` grants a fresh attempt).
Rule of thumb: `/goal` when conversation context matters,
`/loop` for long marathons on smaller models — and `| check:` whenever the
finish line is machine-checkable.

### Media & senses — imagegen, omnivoice, the vision/stt slots

All local, nothing leaves the box: `image.generate` (imagegen plugin;
`gpu_exclusive`, with GPU slot swaps gated to admins) renders
a prompt with the local Qwen-Image — for a big generation it hibernates
several slots, brain included, and restores them with a readiness wait, so
the parent run never hits a dead model. `audio.speak`/`audio.clone`
(omnivoice plugin; `gpu_exclusive`, with cloned voices strictly owner-scoped
and warm `tts-server` releasing VRAM automatically before `model.use` swaps)
turn text into speech with cloned voices; the
`read-aloud` chain routes a text through the creative-writing specialist
for emotion tags before the TTS pass — the first chain that drives model
swaps. The **vision slot** (`llm.call images=[...]`, local by default) and
the **stt slot** (`audio.transcribe`, mic dictation in the composer) ship
empty; the media plugins ship disabled. Generated media previews inline in
chat (image/audio/video), download stays one click away.

### Integration & extension — `chain.*`, `mcp.*`, `skill.*`, `tools.load`, plugins

`mcp.list`/`mcp.call` bridge external MCP servers (stdio or HTTP): every
call confirmation-gated by default, results private, subprocess env scrubbed
of secrets — the posture is "MCP servers are arbitrary external code", which
is correct. Servers are managed in **Admin → Harness → MCP**
(saves apply live and persist as a config override) or directly in
`runtime.yaml`. `skill.load` and `tools.load` are the in-run levers;
plugins and Studio are the admin-time levers.

---

## 4. Graphify — a plugin in depth

The graphify plugin gives **each project its own project graph**: code
parsed locally via tree-sitter AST (no LLM), documents and PDFs semantically
extracted by your configured local model. Output is `graphify-out/` inside
the project dir — delete the project, the graph goes with it.

The six tools: `graph.build` (background build, poll `graph.status`),
`graph.query` (plain-language question → scoped NODE/EDGE subgraph with a
token budget), `graph.explain` (one concept + everything it touches),
`graph.path` (shortest connection between two concepts), `graph.status`,
and `graph.seed_kg` — a confirmation-gated bulk seed of the project
subgraph into the curated kg, namespaced `'<project>/<node>'` with
provenance, so cross-project questions have an answer today. All private —
a project graph is derived from your files, so it's tainted by
construction.

What makes it more than "another tool pack" is the **integration depth**,
which is really a demonstration of what plugins are for:

- A hook injects a one-line hint into every project-bound run's context:
  *"[Project graph] this project is mapped (N nodes, M edges) — prefer
  graph.query over reading whole files"*, including staleness warnings.
  A second hook (`project_tools`) force-adds the graph tools to the run's
  frozen toolset, so the hint never advertises tools the model can't call —
  the keyword selector only sees message text and has no "graph" trigger.
- File-change hooks mark the graph dirty — and with opt-in
  `plugins.graphify.auto_rebuild` they arm a debounced background rebuild
  (default off, and only projects that already have a graph: staleness is
  never implicit consent to pay for a semantic build); project deletion
  cancels running builds and pending timers. A `rag_excerpt` hook attaches
  the 1-hop graph neighborhood of its hits to project-bound `rag.search`
  answers.
- A bundled `project-graph` skill teaches the doctrine: **query the graph
  before reading files**, then read only what the graph points at; trust
  `EXTRACTED` edges, verify `INFERRED` ones.
- Owner-scoped web routes serve the interactive viz (CSP-sandboxed) and the
  report in the console, with a graph bar in the project UI.

The honest limits: builds on big projects take a while (a token-budget knob
is the speed lever), auto-rebuild stays opt-in because the semantic pass
costs tokens, and the graph is per-project — cross-project questions flow
through `graph.seed_kg` + `kg.query` rather than a merged build
(`merge-graphs` stays parked). Since v1.1.3 the "query before grepping"
doctrine also has a behavioural guard: the `graph-orientation` eval case
binds a fixture project, pre-builds its graph, and judge-fails any run that
answers an architecture question without consulting `graph.*`.

---

## 5. Where the pieces harmonize

These pairings are designed as systems, and it shows:

1. **deep-research = skill + state + tools.** The skill is the choreography,
   `research.*` is the durable state, `web.*` does the fetching, `rag.*`
   holds the corpus, `agent.spawn` fans out. Nothing in the chain is
   optional fluff; the skill's steps map 1:1 onto the tools' verbs.
2. **The coding pipeline.** `architect` plans → `specialist.delegate` executes per
   unit in a worktree → repo-map + JAYNET.md orient every child → verify
   gate compares against a pre-run baseline → git tools merge or discard.
   Skills `coding`/`coding-projects`/`tdd`/`debug-and-fix` sit on top and
   pick the right lane by task size.
3. **Knowledge surfaces with a treaty.** memory/kg/rag/wiki each have a
   stated jurisdiction; the wiki skill even polices the borders ("cite the
   source, don't copy it"). The `knowledge-brief` chain is the first
   cross-surface consumer: recall locally, then spend web tokens only on
   the gaps, with `[known]`/`[new]` provenance per bullet.
4. **The privacy and model-scope gates are one mechanism, applied everywhere.**
   `Local only` / `All models` (`model_scope`) is the outer per-turn boundary,
   and taint + confirmation sit inside it — spawned children, council
   panelists, chain steps, slash commands, plugins, verifiers, and API runs all
   go through the same cloud gate. This is
   the kind of consistency you only get when one loop owns it.
5. **Continuity anchors.** Goal + note + todos are re-injected into context
   after compaction, so a long run keeps its spine while its fat gets
   trimmed — and a one-line budget readout (`budget: iteration 3/8`) rides
   the same slot every turn, so the model can pace itself against a limit
   it can finally see.
6. **Graphify + projects.** Hooks, skill, UI and tools interlock: the graph
   knows when it's stale, the run knows the graph exists, the user sees the
   build in the console. It's the reference example for what a plugin should
   feel like.
7. **j-space + the harness primitives.** The skill maps its suite onto what
   the loop already has — `todos` is the task list, `.jspace/WORKSPACE.md`
   + `context.pin` is the ledger that survives compaction, `run.badge` is
   pass visibility — instead of shipping parallel machinery. The complexity
   gate nudges loop-grade tasks toward it, and two evals (`j-space-loop`,
   `j-space-floor`) guard the doctrine: plan-before-edit and run-the-tests
   on the long pass, honest escalation on the "quick" one.
8. **The strengths loop is closed.** A tag is registered in Admin → Models →
   Presets → Strengths (meaning + child temperature), carried by local presets
   and cloud models alike, ranked in one priority list, rendered
   into the brain's prompt per run, routed on by `specialist.delegate`/
   `agent.spawn` — and MEASURED by the eval strength matrix. Registering a
   new specialist capability is a click, and its value comes back as a
   pass rate.
9. **One swap lifecycle for everything heavy.** imagegen's multi-slot
   hibernate-and-restore, `model.measure`'s box-wide measurement and the
   fit-aware loader share the same stop/probe/restore machinery — a big
   image generation and a footprint measurement are the same ballet, and
   the brain comes back from both on its own.
10. **Dispatch mode is harness, not prompt.** The gate pipeline rejects
    inline authoring mechanically; the prompt merely *follows* the gate
    (the 505-word dispatch variant, picked per run by the gate's own
    predicate). Tokens get spent on persuasion only where enforcement
    already holds.

---

## 6. Where they compete

Mostly healthy competition — same capability at different altitudes — but a
few spots where the seams show. The numbers below come from
`scripts/tool_value.py` over the live trace DB (3.9k runs, 42k tool calls,
Oct 2026) — re-run it before arguing from these paragraphs; usage shifts
with every brain swap.

- **The web family looks redundant but mostly isn't.** Really it's one page
  reader (`web.fetch`) plus one true escalation (`web.fetch js=true`,
  post-JS) — `web.extract` is the structured-data job (page → JSON file,
  `max_pages`/`page_url` for paginated sets), `web.request` is the API
  client, and `browser.*` is visual output. (`web.render`/`web.crawl` still
  exist as hidden legacy aliases, no longer advertised to the model.) The
  descriptions carry the escalation order and fetch errors nudge toward the
  next rung; a *thin* fetch (JS shell, not an error) now nudges too — that
  was the dangerous case for small brains, because a "successful" empty
  read invites a confident hallucination instead of an escalation. The
  telemetry says the hints earn their keep: `web.fetch` errors 33% of the
  time (bot walls, JS shells) yet runs using it pass at the baseline rate —
  the failure IS the signal that moves the run up a rung. The h5i plugin
  adds a sixth altitude (red-team workbench), deliberately separate.
  What remains genuinely hard for small models is the bundle moment: one
  "web" keyword hit loads all six `web.*` schemas at once, and lane choice
  inside the bundle is description-driven. The `web-fetch-lane` eval now
  guards the doctrine.
- **Three depths of research**: plain `web.search`+`fetch`, the
  `web-research` skill (handful of sources, quick synthesis), the
  `deep-research` machinery, and the `research-brief` chain as a canned
  version of the middle. Well-differentiated, but a new user has to learn
  the ladder — and the telemetry asks the uncomfortable question: the
  `research.*` state spine fired 11/2/1 times (start/add/report) across all
  3.9k runs. The machinery works; the brain rarely reaches for it. Keep,
  simplify, or fold into the skill — that call is now measurable instead of
  anecdotal.
- **`kg.*` vs `graph.*` vs pageindex — three stores that aren't related.**
  `kg.*` is a hand-curated, global entity store; graphify's `graph.*` is an
  auto-built, per-project map; pageindex is a per-document tree. The
  vocabulary collision was resolved in v1.1.3 (graphify's is the *project
  graph* everywhere, `kg.*` keeps *knowledge graph*) — but users arriving
  from the graphify docs should know the three are different machines.
- **Five persistence surfaces** (`note.set`, `context.pin`, `memory.append`,
  `todos`, wiki). Again: different lifetimes (this run / verbatim /
  cross-run / visible plan / compiled knowledge) and the system prompt gives
  each one a one-liner — but it's a lot of places to "write something down".
  The data shows the exact confusion the `memory-vs-note` eval guards:
  `note.set` 1,281 calls (dies with the run) vs `memory.append` 49 (the
  durable one) vs `context.pin` 11.
- **Six orchestration primitives** (`agent.spawn`, `specialist.delegate`,
  `architect`, `chain.run`, `council.debate`, `procedure.run`). The thin
  front doors absorb nearly everything: `specialist.delegate` 1,140 calls,
  `agent.spawn` 45 — and then the cliff: `architect` **1**,
  `council.debate` 1 (while `council.vote` rides along 62 times inside
  delegations). `architect` was initially underused because its model-rated
  threshold only nudged; the new mechanical auto gate starts it on explicit
  complex/risky signals, with EGM review on those automatic runs. Chains
  remain thin by habit (three shipped), but
  `read-aloud` found the second gear — a chain that swaps models
  (writing specialist → emotion tags → TTS), not just tools.

---

## 7. Verdict

### What's built well and works well together

- **The loop is the product, and it shows.** Budgets, compaction, anchors,
  confirmation gates, tracing — the unglamorous machinery is where the
  quality is. Everything else is a guest in the loop, and the loop enforces
  the rules (flags, gates, tool subsets for children) mechanically, not by
  prompt persuasion.
- **The "thin opinionated front door" pattern** (`specialist.delegate` over spawn,
  `tools.load` over schema rebuild, `architect` over plan-execute) keeps
  guarantees in one place and gives the model simple verbs. Where JayNet
  uses this pattern, the tools feel coherent; it's the best design instinct
  in the codebase.
- **State discipline.** SQLite-per-concern, atomic writes, private flags,
  dedup by hash *and* embedding — small, local, inspectable. Nothing here
  needs a service, and nothing phones home by accident.
- **Skills as state spines + tool choreography.** The deep-research and
  coding pairs prove the model: a tool that keeps state, plus a document
  that teaches the loop, beats either alone.
- **Descriptions that tell the truth.** Checking them against the code, they
  hold up — including the warnings (what *not* to use a tool for, what costs
  money, what leaves the box). That honesty is what makes a 124-tool
  surface (146 advertised / 152 total with the bundled plugins enabled) steerable at all.
- **The measurement culture.** Eval deltas with McNemar discipline, guard
  telemetry (`eval-peek`), per-tool value telemetry (`tool_value.py`),
  measured VRAM scheduling, the strength matrix — design arguments end in
  numbers, and baselines only shrink unless a commit deliberately marks
  growth.
- **Graphify's integration depth** is the right bar for plugins: not just
  tools, but hooks, a skill, UI and staleness semantics.
- **The eval harness grew teeth.** Cases can bind projects (fixture files
  seeded into a sandbox, graphify graph pre-built), see the same project
  context the web layer injects (banner, file tree, plugin hints), and skip
  cleanly when an install lacks the tools — or a container backend: cases
  can run inside per-task podman containers with deterministic graders
  (exact-match keys, checker scripts) doing the scoring. Standardized
  benchmarks are one `bench.import` away. Doctrines are guarded by
  behaviour, not just by prose: `graph-orientation`, `j-space-loop`,
  `j-space-floor`.

### What could use a little more work

- **Plugin tools' catalog entry is only one generator run deep.**
  `gen_catalog.py` scans `plugins/*/tools` since v1.1.3 (fixed — `graph.*`
  is in the catalog, tagged with its plugin), but the catalog's prose
  elsewhere still talks core-tools-first; plugin coverage in the *narrative*
  docs stays manual.
- **The proving ground moved.** j-space, benchlab and the container-backed
  code tool are proven now (deltas, guard telemetry, ablations — the
  doctrine evals fire and the numbers hold). Today's youngest pieces: the
  h5i red-team lane, omnivoice TTS, pageindex, and the jev/clm decision
  classifiers — watch their evals and telemetry, not their READMEs.
- **Staleness detection covers both write paths now.** Web-API edits *and*
  the agent's own `fs.write`/`fs.edit` inside a project-bound run mark the
  graph dirty (the hook fires from `tools/fs/ops.py` with the resolved
  projects root). Still untracked: files a `code.run` script writes
  directly; the rebuilds themselves are no longer manual — opt-in
  `auto_rebuild` shipped post-1.2.0.
- **Chains are still thin relative to their elegance** — three shipped
  examples now (`read-aloud` finally makes a chain swap models, not just
  tools), but the lane is more promise than habit.

### What's missing (in my opinion)

- **Cross-project graphs** (`merge-graphs`) — partially answered by
  `graph.seed_kg` (seed each project's subgraph into the curated kg, then
  query across); a real merged multi-project graph is still open. kg-seeded
  wiki entities likewise.
- **A plugin by other hands.** Eight plugins ship now, and the newer ones
  exercise far more than the tool surface — hooks (imagegen's swap
  lifecycle), routes and admin UI (h5i, omnivoice), background runners
  (graphify, pageindex). But every one was written by the same hands as the
  host; the real test of the interface is still a plugin the core authors
  didn't write (parked in ToDos).

---

*Related: `docs/catalog.md` (full tool/skill reference),
`docs/architecture.md` (layout + subsystems), `docs/plugins.md` (plugin
authoring), `LEARNING_GUIDE.md` (theory), `handoffs/` (briefings for
extending each layer).*

## Search providers

The shipped `tools.web` settings send ordinary public searches to Mwmbl and
English Wikipedia. Automatic Wikidata queries are limited to likely entity
lookups such as short proper names, quoted labels and Q identifiers.
Scholarly queries use OpenAlex and Crossref with
Mwmbl. These are external requests even with a local model. For one provider
only, pass `source` as `wikipedia`, `wikidata`, `crossref`, `openalex` or
`mwmbl`. An explicit provider never falls through to another provider.
Disable all direct queries with `direct_search: false`, or just the general
index with `mwmbl_enabled: false`. The [keyless Mwmbl API](https://developer.mwmbl.org/)
has per-IP quotas. Workers in a task wait in order for Mwmbl. Starts are
spaced at least 1.05 seconds apart within the process. Queueing lasts at
most 4.5 seconds and leaves two seconds for retrieval and ranking.
The trace marks a deferral as a skip with reason `local_queue`.

Direct results are ranked by how much of the query their titles and snippets
cover, combined with local reranker scores when available. Dates and short
acronyms alone make weak evidence for a long query. During public research,
automatic reference search may retry a weak query once. It prefers a
short phrase joining an action to nearby subjects or objects. For ambiguous
timelines or missing relationships it uses a three- or four-term keyword
window. This can add up to five seconds and another request to each
selected index. Both sets of candidates are screened and ranked against the
original query. Explicit providers and scholarly searches skip this step.

During research, `rerank_score` measures similarity to the search query.
Results with a suspicious title and path combination or a date outside
the best matching original clue carry a separate `source_warning`.
These appear last and remain available for manual review. Discovery and
automatic reading skip them. A page can mention several events, so check
the date in the article itself. Generated job and marketplace search
lists are filtered out altogether.

Automatic search tries the configured SearXNG endpoint after a direct miss.
Set `searxng_enabled: false` to bypass it while retaining the endpoint.
`ddg_enabled` controls DuckDuckGo. Its optional Playwright retry
(`browser_search`) defaults off. A successful search is a lead. Check
the underlying article before citing it.

Each `web.search` call shares one `tools.web.search_timeout_s` deadline
across providers, reranking and retries. The default is 12 seconds.
Positive values up to 60 are accepted. DuckDuckGo HTTP and SearXNG
requests also have a five-second cap per attempt. If a comparison runs
out of time, JayNet returns the hits it already selected.

A connection failure, provider timeout, access challenge or HTTP 401,
403, 429, 502, 503 or 504 suppresses further requests to that provider
in the current task tree. SearXNG engine sets share one endpoint.
Direct indexes fail independently. Empty searches, relevance misses and
expiration of the shared deadline leave providers eligible for later
calls. A new task starts with fresh provider health.

The cache holds up to 64 successful provider responses in one task tree.
It shares in-flight lookups with workers, stores no queries on disk and
expires entries after `search_cache_s` seconds (300 by default, 0 disables).
A new turn gets a fresh cache. Evaluation screening runs again on cache hits.

Tavily requires `TAVILY_API_KEY` and `tavily_enabled`. It runs last by default.
Private-tainted turns and evaluation runs skip it. JayNet reserves one credit
for basic search or two for advanced before dispatch. Timeouts and errors
stay charged locally. `tavily_task_credits` defaults to 3 across parent and
children. `tavily_monthly_credits` defaults to 950 per UTC calendar month.
A zero limit disables spending. Only monthly counts persist in
`$JAYNET_DATA/search_credits.db`. Admin Overview shows local reservations
and remaining allowance. Other clients and earlier usage are invisible to
this ledger. Keep provider-side paid overages disabled for a free-only account.

### JayNet Browser

Build the separate JayNet Browser project with `cargo build --release --locked`.
Install agent-browser and Chromium. Put `jaynet-browser` on the service PATH
or set `JAYNET_BROWSER_BIN` to its absolute path in the service environment.
`tools.web.render.backend` accepts `auto`, `jaynet` and `playwright`. Auto
prefers a configured Playwright endpoint and otherwise uses JayNet Browser
when present. Each JS fetch and ordinary screenshot uses a fresh temporary
home and closes its named session. JS fetch returns an accessibility snapshot.
Use the Playwright backend for pages requiring additional origins. Evaluation
runs, explicit viewport or readiness options, PDF output and DuckDuckGo
browser retries keep the Playwright path. The h5i plugin uses the same JAYNET_BROWSER_BIN setting for interactive sessions.
