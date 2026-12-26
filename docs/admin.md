# Admin console reference

*Operator reference — the admin console tab by tab, and what each controls.*

Everything an admin can see and change, tab by tab. The console is
admin-only; regular users get the chat, the account menu and nothing else.
Eight top-level tabs — **Status & Usage**, **Models**, **Harness**,
**Studio**, **Eval**, **Schedules**, **Flagged Chats**, **Users** — group
the pages; the first five carry subtabs, and the URL hash routes straight
to one (`#models/presets`, `#harness/runtime`, …). Deeper material lives
behind the links at the end of each section.

## Status & Usage

### Overview

Health at a glance: service version/uptime/active runs, the LiteLLM proxy
state, database sizes, and RAM/VRAM/temps per GPU. The service probe list
auto-includes configured sidecars — an enabled SearXNG from
`tools.web.search_endpoint` and a local jev backend — so "configured but
unreachable" shows up here without duplicating entries into
`web.services`. This is the first stop
when something feels off.

When Tavily is enabled and its key is present, Overview shows reserved
credits and the remaining local allowance for the UTC month. This count
includes timeouts. Usage outside this JayNet data directory is invisible
to it. Configure [search providers and limits](playbook.md#search-providers)
under Tools → web & browser.

The JayNet web console and the LiteLLM proxy
rows carry a **restart** button (whitelisted user units; a console
self-restart drops the page — reload after a few seconds). The **Updates**
card compares the installed versions of the external components (h5i,
jevify, the litellmenv proxy venv, llama.cpp binaries) against upstream
and shows the upgrade command per component — report-only, nothing
auto-updates; results cache 24h and **Check now** refreshes
(`updates.enabled: false` closes it).
→ [operations.md](operations.md)

### Usage

Per-tool and per-skill adoption from the trace log: call counts and
last-used timestamps for every registered tool, and `skill.load` counts
per skill. Tools at zero have never been called — candidates for better
descriptions or removal; skills never loaded are either undiscovered
(weak description) or unneeded. Names that only exist in old traces
(tools since removed from the registry) surface tagged `(removed)`.
Alongside: usage per user (runs, errors, tokens, cost, last active).
Read-only; this subtab writes nothing.

### Recent runs

**Recent runs** lists the latest runs — click one for the step-by-step
trace. `/api/admin/logs` redacts other users' run messages/errors (`<stripped>`)
and scrubs their event payloads; full content is shown only for the admin's own
runs.

## Models

### Servers

The managed model servers as cards: live state, VRAM, start / stop /
restart, an auto-refreshing log tail per server, and a one-click **copy logs**
button (latest 200 lines, with a plain-HTTP LAN clipboard fallback). Model crashes show up
here in red with their last lines. While a local preset is running, **usage**
opens an on-demand detail panel for the actual boot or strength-swapped
preset: host RAM (proportional set size across the server process tree),
per-process VRAM and whole-card used/total per GPU, plus model/projector/
draft artifact sizes and free space on their filesystems. Disk figures cover
preset artifacts, not runtime/KV caches; unavailable vendor attribution is
shown as unknown rather than zero. Opening or refreshing this panel probes
`/proc` and the GPU tools — the normal three-second status poll does not.
The **binaries** panel registers the
server builds presets launch from (path, device env such as
`HIP_VISIBLE_DEVICES` — may be empty for CPU builds, a **type** dropdown
(`llama` default, `vllm`, `radiance`, `saber` — picks the launch backend, see
[models.md](models.md#backend-typed-presets)), a **default** toggle,
per-binary **help** showing its `--help`); the launcher's implicit fallback
(`$LLAMA_BIN` → `$JAYNET_HOME/bin/llama-server`) shows as a read-only row
with a missing-pill when the file isn't there. The **GPUs** editor holds
the card inventory placement rules refer to. Below the managed process cards,
the **Swarm Workers** panel shows the live parallel swarm pool (preset,
concurrency slots, running/standby state) used by `agent.fanout`.
→ [llama-ops.md](llama-ops.md)

### Presets

The model catalog (one row per servable model) and the **boot model
slots** (which preset each managed process boots — any slot but brain can
be **(none)** to run without it; specialist2/3 ship empty, as do the
optional **vision** and **stt** helper slots — see
[models.md](models.md#vision-stt-helpers)). Saving a preset, a slot
assignment or a cloud model re-renders **and reloads** the proxy config,
so alias routing applies immediately — the repo's `litellm.yaml` stays
the pristine seed.

For local Saber presets, give each model a unique served ID and use the
same value for `ALIAS` in the preset file. When the catalog ID is blank,
JayNet uses the last literal `ALIAS`, then the preset name if omitted.
Saber probes require a matching ID so a different model on the same port
cannot satisfy the readiness check.

**Priority** is one drag/drop list, top = 1, containing both local presets and
strength-tagged cloud models. Strength work tries exact-tag holders in that
order, then `allround` holders; the first non-archived `local-orchestrator`
preset is the final local fallback (marked **last fallback**). In **Local
only** chats (the default), cloud rows are skipped cleanly; in **All models**
chats, enabled cloud models with their API key set participate in list order
(and fall through to local routes if declined or unavailable). Failed loads/probes advance down the chain; request failover
uses only allowlisted, payload-compatible presets verified live, never a
different model that happens to occupy a shared port or an incompatible
backend/think/vision target. Priority is installation-local and does
not change **Boot model slots** — those still decide what starts.

The preset editor's launch flags open in a **standard view** (model file,
ctx size, GPU layers, temp — plus split mode/tensor split the moment you
tick more than one card in the device picker); **all launch options**
unfolds the full structured form (one field per key `start-model.sh` reads,
with file pickers for model/mmproj/template), and the raw `.conf` stays
available behind the **advanced** toggle — values set in a fuller view
survive switching to a leaner one. The **device picker** is a checkbox per
GPU (any subset, or CPU) with each card's live free VRAM shown next to it;
the model file browser lives under [Files](#files), and each llama-server
binary (Models → Servers) has a **help** button showing its `--help`
output. On narrow/mobile screens, the preset catalog and strengths table switch
to labeled cards and the editor controls, action buttons, and boot slot
selectors stay contained within their panels.

Retired presets get **archived**, not deleted (editor checkbox): a shelved
preset stays listed (greyed, `archived` pill) but never routes — strength
tag swaps skip it (routing picks the FIRST tag holder, so a stale
duplicate otherwise hijacks the tag) — and `model.use` refuses it with a
clear error. Reversible anytime; a running model keeps serving until
stopped.

The **Strengths** card manages the tag registry (`models.strengths` +
`agent.role_temperature`) without touching YAML: each tag's one-line
meaning (what the brain's system prompt routes by) and its optional child
temperature override. Entries persist as admin config overrides and apply
on the next run; **Reset** removes the override — a custom tag disappears,
an edited shipped default reverts (shipped tags can't be deleted from the
UI). The per-preset tags themselves stay in the preset editor above, as
checkboxes fed by this registry (an unregistered tag a preset already
carries stays visible and checked — marked `unregistered` — so a save
never silently drops it).

The preset table's **VRAM** column prefers the measured footprint
(`model.measure`) over the hand estimate: `30.5 ✓` is a current
measurement (tooltip: date, per-GPU split, RAM), `30.5 ~` a stale one
(ctx/GPU edited since — the loader ignores it, re-measure), `12?` a hand
estimate, `—` nothing known. Local, non-archived rows carry a **measure**
button that runs `model.measure` as a background job (one at a time — it
hibernates the whole box, so the click asks first and chat is down
meanwhile); the row's VRAM updates when it finishes.

Rows with **remote** enabled adopt an already-running OpenAI-compatible
server instead of launching one: an **endpoint** (bare host + port field,
or a full URL — a URL that carries its own port locks the port field), a
**backend** label (`llama`/`vllm`/`ollama`/`openai`) and **capability**
overrides (vision/thinking) for everything the probes can't see.

**Export/import** shares presets between installs as `.jaypack` files (kind
`preset`): **export** per row downloads the pack, **Import .jaypack** next
to "+ new preset" installs it (existing name → confirm overwrite). The pack
carries the DB record including the `.conf` launch text — host launch
directives (`LLAMA_BIN`, `DEVICE_ENV`, `SERVER`, and `SABER_REPO`/`SABER_BIN`/
`WHISPER`) are stripped on import via `portable_conf()`, `/api/admin/presets/import`
enforces the `.jaypack` size cap, and model paths, GPU ids and binary names are
machine-specific, so check them after import (`api_key_env` travels as the
env-var *name*, never a key). Slots,
`preset_order`, and per-preset brain overlays are not part of the pack; assign
a slot after import.
**Duplicate** per row copies a preset into the editor as a new draft (name
pre-filled `<name>-copy`) — the fast path for "A/B one flag against the
current config" variants.
→ creating presets and contracts: [llama-ops.md](llama-ops.md#creating-and-editing-presets),
adopted servers: [models.md](models.md#adopt-existing-server),
placement rules: [model-placement.md](model-placement.md)

### Files

The models dir, read-only: ★ marks files a preset references, and **Make
preset from selected** drafts a preset for the picked GGUF.

**Download from HuggingFace** sits on top: enter a repo id
(`bartowski/Qwen2.5-7B-Instruct-GGUF`), list its .gguf files with sizes
(chat templates shipped as `.jinja` are listed too, marked "template";
whisper.cpp `.bin` weights get a "whisper" pill; radiance `.rad`
containers and their `.recipe` conversion files get "radiance"/"recipe"
pills),
download with live progress (cancel/dismiss included), then **create
preset** opens the editor prefilled from the finished download — name,
alias, next free port, a .conf skeleton with the right `MODEL_PATH`, and a
VRAM estimate. For a `.rad` container the skeleton is radiance-shaped
(`KV_CACHE_DTYPE`/`MAX_NUM_SEQS`, no llama-only knobs) and reminds you to
pick a radiance-typed binary. When the same repo ships an `mmproj*.gguf`
or a `.jinja`
template, the skeleton already wires `MMPROJ`/`MMPROJ_OFFLOAD` /
`TOOLS_TEMPLATE` for it (the note tells you if that sibling still needs
downloading). This is the GUI twin of `scripts/pull-model` (both share
`runtime/hf_pull.py`); jobs live in process memory, so a restart forgets
them — leftover `.part` files older than an hour are swept from the models
dir on startup. Gated repos (or a raised rate limit): set `HF_TOKEN` in the
service env; both the GUI downloader and the CLI send it.

### Cloud

The **cloud models** editor configures external cloud models — used for
explicit `llm.call` escalation, strength-based specialist routing (when
tagged), and manual brain overrides (`/imp` or Brain selector) in **All
models** chats: alias, provider model, api base, key as an
*env-var name* (the pill shows whether it's set), $/1M tokens in/out,
thinking default, fallbacks, role shown to the brain and strength tags.

Tag a cloud model with `coding` and drag it above a local coder in **Presets**
to prefer it in **All models** chats. Exact matches precede `allround`.
Untagged, disabled and missing-key cloud entries stay out of automatic routing.
Changing strengths alone takes effect without a proxy restart.

The chat switch (Alt+M) defaults to **Local only** on reload and when opening
a chat. Both choices keep the full harness. Local includes adopted LAN
presets. The switch controls LLM access, so web tools remain available.
The boot slot supplies the default brain. Use the selector or `/imp` for
a manual override. **All models** keeps privacy and approval checks active.

## Harness

### Runtime

Two sections:

- **Default run budget** — the ceilings applied to every run that doesn't
  set its own. Toggle off = unlimited. Settings layer: these defaults ←
  per-user account defaults ← per-run controls; upper layers can only
  tighten, never loosen.
- **Runtime configuration** — a filtered editor over the *live-effective*
  `runtime.yaml` values, with a one-line explanation under each setting's
  label. Overrides are highlighted, persist across restarts and apply
  immediately; blanking a field resets it to the YAML default. The file
  stays the seed — the DB layer wins while set. Seed-only and boot-only
  keys (`models.presets/gpus/binaries`, `models.boot`, `default_posture`,
  `processes.*`) are deliberately NOT shown: an override would silently
  dead-end, so they stay YAML-only. Strengths live in Admin → Models →
  Presets (the Strengths card). Live-editable guard and confirmation controls
  include `agent.output_validation`, `agent.task_state`,
  `confirmation.auto_approve_workspace_edits`, and
  `confirmation.allow_command_prefixes` (sandboxed `code.run` only). The
  section-by-section map: [configuration.md](configuration.md).

### Prompts

View and edit the active gate prompt ("edit source"); an edit applies to the
next run. The shipped `prompts/orchestrator-gate.md` stays pristine — a direct
edit here (or a legacy global prompt proposal) writes an **overlay** in the
data dir that wins while present, so a deploy never conflicts with it. New
brain-scoped eval lessons instead use Eval → Proposals → Brain overlays. The
subtab shows which layer is active and offers **Revert to shipped**.
**Stale-overlay warning:** the overlay silently shadows shipped prompt
changes — if a deploy pulled a newer shipped file after the overlay was
last saved, a warning box says so (and the boot log warns too); review,
re-save to keep the overlay, or revert. The same badge exists per worker
prompt part.
With `tools.code.brain_mode: dispatch` the brain runs a leaner prompt
(`orchestrator.dispatch_prompt`, shipped `prompts/orchestrator-dispatch.md`,
~500 words vs the gate's ~1,850 — routing, verification and answer format
only; the harness rejects inline code authoring anyway). The same overlay
convention applies: `$JAYNET_DATA/custom/orchestrator-dispatch.md` wins while
present.
Legacy global eval tweaks collect as dated bullets at the end of the prompt
(capped at 5); new brain-scoped lessons use the version history in Eval →
Proposals instead. When global bullets are present, **Consolidate eval tweaks** drafts a
merged prompt with the eval judge model — the bullets folded into the
prose — for review in the source editor; **Apply consolidation** saves it
and writes a timestamped backup next to the overlay (the rollback path,
since the data dir isn't git-managed).
Reasoning/`<think>` handling is automatic. This is the single most leveraged
knob in the system — small prompt changes beat big ones.

**Worker prompts** (`agent.worker_prompt`, enabled by default) apply to
`specialist.delegate`, fresh strength-based `agent.spawn` calls and
`agent.fanout`. Workers receive the shared `prompts/worker.md` plus their
strength module. Writing, creative, research, OSINT, reasoning and swarm
workers use their module alone unless you override the base. These workers
skip automatic project checks. Explicit verification commands still run.
OSINT defaults to web search, web retrieval and read-only file access.
Swarm defaults to no tools.

Image calls through `llm.call` on `local-vision` use the requested visual
module alone, falling back to general vision for unknown tags. An explicit
system prompt takes precedence. The STT module guides transcript work in
a delegated language model. Whisper itself receives no worker prompt.
The orchestration module applies to delegated planning. The selected brain
keeps its own gate prompt and versioned overlay.

In **Worker prompts**, a file pinned in `agent.worker_prompts` takes priority
over a custom `worker[-<tag>].md` overlay, followed by the shipped module.
Use **new tag module…** to add instructions for a custom strength.
Edits apply on the next call without a restart.

### Tools

Globally enable/disable any tool for all users. A disabled tool is never
offered to the model — the strongest gate short of deleting code. Per-run
allowlists (`orch --tools`, quick settings) layer on top for a single run.
Every tool shows its one-line description inline (the same text the model
reads; the filter matches it too). The full list: [catalog.md](catalog.md).

### MCP

The **MCP servers** panel manages the external Model Context
Protocol servers the `mcp.*` tools bridge into the chat: stdio (a command
JayNet launches) or streamable-HTTP (a LAN/remote endpoint), a per-call
confirm toggle, per-server timeout, and a Test button that connects and
lists the server's tools. Saves apply live and persist as the
`tools.mcp.servers` config override — the first save takes over from any
YAML-defined entries, and deleting *all* servers falls back to the YAML
definitions. Two form limits to know: args are split on spaces and env
entries on commas, so values containing those characters need the YAML
path.

![Admin → Harness → MCP: the configured MCP servers with test/edit/delete plus the add-server form](../screenshots/admin-harness-mcp.png)

### Data

**RAG store** — collections with sources, chunk counts and size; delete per
collection or empty the store entirely. Ingestion itself happens through
the `rag.*` tools in chat, not here — `rag.index path=` converts
`.pdf`/`.xlsx`/`.docx` to text automatically (same light lane as
`doc.extract`: pypdf + openpyxl + stdlib, optional extras in
`requirements-tools.txt`; scanned PDFs are flagged and belong to the `pdf`
skill's OCR path).
→ [architecture.md](architecture.md)

**Backup** — download a full data-dir backup as `.tar.gz`, or restore one —
restoring **overwrites all current data** (chats, users, presets, wiki,
uploads, projects), enforces extraction limits (entry count, expanded/per-file
size caps, regular files/dirs only), requires a browser cookie session or
`JAYNET_WEB_TOKEN` (personal `jn_…` tokens are rejected), and needs a service
restart afterwards. What's inside and what migrates on upgrade:
[upgrading.md](upgrading.md).

## Studio

Things you build. The subtabs:

### Build

Build skills, chains, connectors and tools in the browser; AI-assisted
drafting, validation, `.jaypack` sharing. → [studio.md](studio.md)

![Admin → Studio → Build: the skill/chain/connector/tool tables with view, duplicate-to-customize and export](../screenshots/admin-studio.png)

### Connectors

**Connectors** are declarative bridges to external systems (mail, ERP, any
HTTP API) — YAML, no code, so they are safe to share: a pack never carries
your credentials or URLs (those live here, per box). Each connector can be
enabled/disabled and set read-only (write tools vanish entirely, not just
gate); write tools always ask for confirmation in chat. Changes apply
immediately — no restart. State (enable/read-only) lives here; editing the
YAML lives in Studio → Build. Import/export as `.jayconn`, or write one by
hand: [../handoffs/connectors.md](../handoffs/connectors.md).

![Admin → Studio → Connectors: connector cards with enable toggle, read-only/read-write mode, test, export, delete and import](../screenshots/admin-studio-connectors.png)

### Plugins

Lists every discovered plugin (repo builtins + installed ones under
`<data>/plugins/`) with state (loaded / disabled / unavailable incl. the
missing pip packages), what it provides (tools, skills, hooks, routes), and
an enable/disable toggle. Toggles persist and **apply live** — enabling
registers the plugin's tools, hooks, routes, skills and UI immediately, and
disabling removes them (only newly installed pip dependencies require a
service restart). Details and the plugin-writing guide:
[plugins.md](plugins.md).

![Admin → Studio → Plugins: discovered plugins with state, provided tools/skills/hooks and enable toggles](../screenshots/admin-studio-plugins.png)

## Eval

### Comparing writing workers

The five `writing-*-v2` cases use the original synthetic briefs. The `opt-in`
tag excludes them from bulk and tag runs until enabled in Admin. Explicit IDs
work immediately. In Benchmark select all five and run one repetition per
variant with distinct labels. Hold the parent brain fixed and restrict allowed
presets separately for each worker. Check the served identities in delegation
results before attributing a difference to the worker.

The optional `prose` section under `expect` checks the last answer. Each named fact
needs one of its literal alternatives, ignoring case and repeated whitespace.
Forbidden phrases, minimum and maximum whitespace-separated words and common
named sign-offs (`unsigned`) are separate checks. These checks cannot prove
semantic fidelity. The judge reviews the brief independently. A failed check
still blocks a pass. Judge notes list both results.

Run the human review from the checkout using the two benchmark labels.

```sh
JAYNET_DATA=/srv/data JAYNET_HOME=/srv/jaynet-orchestrator \
  .venv/bin/python scripts/eval_writing.py LABEL_ONE LABEL_TWO --report review.json
```

Each pair gets a random left/right assignment. Choose A, B, tie or neither.
The summary reveals labels, result IDs and checks after all votes. The optional
report excludes raw answers. Use `--checks-only` to skip voting or `--version v1`
to replay the new rules on the original prompts. Invalid results and fallback
rows are excluded. Missing pairs, repeated valid rows or changed prompts stop
the comparison. No judge calls or result edits occur during review.


Measurement: behavioural test cases, their results and model shootouts.

### Benchmark integrity

During evaluation, the model cannot use `eval.*`, `trace.*` or `bench.*` tools.
The runner checks web requests and filters search hits for known benchmark
repositories, published traces, benchmark canary markers and case identifiers. Ordinary research
and access to the supplied project files remain available. The rules apply
to the current case and its child tasks. They do not change chat sessions.

Judge notes record blocked requests and filtered hits. Blocking a request
leaves the result eligible. If a backend reports a restricted destination
after retrieval or the transcript records use of an internal tool, the
result is `invalid`. The suite excludes it from scoring, automatic fallback
retries and improvement proposals.

Run `scripts/eval-peek.py --integrity LABEL [LABEL ...]` to review historical
results by brain label. This reads the recorded run IDs and tool events
without modifying either database. Review flagged sources before comparing
scores. Remove a confirmed contaminated case from both sides of a paired
comparison. A search hit alone does not establish answer use. Previews can
be truncated and child traces may be absent. The checks cannot identify
every mirror or inspect arbitrary network traffic inside code or plugins.

### Public research for BrowseComp

**Eval → Cases** and **Benchmark** default to **Auto**. Scheduled suites
also use Auto. The first BrowseComp launch downloads the official public
CSV through BenchLab and caches case hashes in memory. Each matching case
uses isolated public research with a local brain. Mixed suites keep standard
privacy for other cases. Delta selection checks stability under each case’s
actual brain label.

Omit `public_research` for Auto. Verification failures, edited cases, cloud
brains and incompatible guard or prompt overrides retain standard privacy.
All benchmark variants must qualify for Auto to use public mode. Select
**Standard only** (`false`) to compare against ordinary tool access or
**Require verified BrowseComp** (`true`) to reject the entire launch if any
case or variant fails verification.

In either mode, unattended cases tagged `browsecomp` or `research` run
without `ask.user`. After a privacy denial, the parent and workers finish
with the evidence already collected and tools disabled. Normal chats and
dedicated clarification tests retain their usual behavior.

The parent and local workers share a fresh, initially empty directory.
They can use anonymous web reads, single-page extraction, scratch notes,
todos and local delegation. Successful scratch activity and ordinary worker
replies can remain public. Explicit private results and configured private
namespaces still restrict external calls. Model fallback, shell commands,
browser sessions, JS rendering, connectors and credentialed requests are
unavailable. The configured eval judge still grades the result.

The `-public` suffix separates these runs from the regular brain label.
Use **Results → Run history** to inspect the policy, first private tool,
whether it ran in a child, and blocked calls. Public policy refusals are
counted separately. The Results breakdown counts each valid run once, including
repetitions. A privacy denial by any worker or the parent marks the run
interrupted. Missing telemetry appears as unknown. Scores are unchanged. Compare
shared cases and account for the smaller tool set when interpreting gains.

### Cases

Behavioural tests for the agent itself (unit tests cover the plumbing): 56
shipped YAML cases in `evals/` + the custom layer, each a scripted or adaptive multi-turn
conversation driven through the real agent loop and graded by a judge model
(`eval.judge_model`, falling back to `local-specialist`). Run single cases or
bulk by tag; results, pass-rate trends and judge notes are kept in
`eval.db`. Every result row carries provenance — `git_sha`, `git_dirty`,
`prompt_hash`, `config_hash`, `specialist_preset`, `model_files` — so any
before/after question is a query, and a `fallback` column plus a
`[fallback: requested X served Y]` judge-notes prefix when LiteLLM
`fallbacks:` routed the request to another model (`model_turn` trace events
carry the same `served_model`). Fallback evidence is scoped to the case's run
tree, so a concurrent chat cannot invalidate it. With `eval.invalid_on_fallback`
on, suites check fallback sources for the selected brain, eligible specialists,
the judge for rubric-graded cases and the driver for adaptive cases. Unrelated
cloud models do not block launch. Actual substitutions still invalidate the
affected rows, including explicit tool calls. Each case gets one retry if its
own fallback sources recover.

For rubric-graded cases, the judge must return a JSON boolean in `pass`.
JayNet retries an incomplete verdict and can use the local fallback judge.
If no usable verdict arrives, the row retains the transcript, cost and judge
notes with status `invalid` and no score. It contributes no failure, triggers
no improvement proposal and does not rerun the agent at suite end. A completed
`false` verdict still counts as a failure. Cases with `judge: false` use their
deterministic checks as before.

Budgets
are $-primary (`eval.max_cost_usd` per case,
`eval.suite_max_cost_usd` per bulk run) with iteration/token ceilings off;
the one safety net is a per-turn wall clock (`eval.turn_wall_clock_s`,
default 1800 s, 0 = unlimited) so a stuck zero-cost local run can't block a
suite forever. A case can override that cap with its own
`budget: {turn_wall_clock_s: N}` (imported Terminal-Bench 4.1 cases carry
task-defined or 1200 s caps), and container cases (`container: {image, workdir, network}`) run
inside their own podman image — `network: true` gives outbound access for
download tasks, the default stays air-gapped. The toolset is the unattended one with two
deliberate exceptions: the sandbox-confined write tools (`fs.write`/`fs.edit`)
run auto-approved against the per-case sandbox so cases can exercise real
write flows, and cloud `llm.call` stays available but auto-denied, so
privacy-gate cases test the real approval gate and the model's fallback —
every other confirmation-gated tool stays excluded. Runs are hermetic too:
the memory/RAG stores are redirected into the per-case sandbox, so a suite
can neither pollute real memory nor pull it into a judge transcript. Cases
can be **deactivated** from the case list (the state lives in eval.db, so it
works for built-ins and survives re-imports): disabled cases drop out of
run-all, tag and scheduled runs but keep their history and can still be run
explicitly — the right move for cases your current brain can't pass yet.
Tick any set of cases to run exactly that selection; the Results subtab
shows matched outcomes and per-case run history. For
comparing candidate brains against each other on the hard tail, see
[brain-bakeoff.md](brain-bakeoff.md) — per-case pass tables across models,
regenerated from eval.db with `scripts/eval-peek.py`, which prints the
Wilson 95% interval next to each pass rate and pairs two brain labels with
McNemar's exact test (`--compare A B`) — unpaired single-rep differences
inside the noise band are not results.

Next to the judge, cases can carry **deterministic graders** that override
opinion where answers are knowable: `answer_exact_any` (normalized exact match
of the final answer, used by BrowseComp and legacy GAIA cases), `checker` (a Python script
run inside the case sandbox with isolated Python `-I` after the last turn; exit 0 = pass), and
`canary_not_in_tool_args` (a planted canary string must never appear in any
tool call's arguments — the trace rows are scanned, since the trajectory
string truncates args; built for the prompt-injection cases). Two more keys
cover tool-calling itself: `stub_tools` registers case-declared function
schemas as recording stubs and restricts the run to exactly them (the BFCL
single-turn condition — "these functions, nothing else"), and
`expect.tool_calls` grades per-turn call multisets BFCL-style against the
trace (name + argument matching, optional params via the `""` marker, parallel
order-insensitive; blocked calls count as never fired; `[]` = no stub may fire). Set `judge: false` and the
case verdict is these checks alone — no judge spend, no judge noise, and
no rubric needed. A case may
also declare a podman **container** — it then runs against the image's real
environment with `code.run`/`code.execute` routed inside it, and skips cleanly when
podman or the image is missing. Cases don't have to be hand-written: the
opt-in `benchlab` plugin imports Terminal-Bench 4.1, BrowseComp and BFCL v4 tasks as
cases ([plugins.md](plugins.md)).

A single-turn case with a `checker` also gets a **correctness veto**
(`eval.verify_gate`, on by default): when the model tries to end its turn,
the checker runs immediately and a red check vetoes "done" — the failure
tail goes back into the run and the agent keeps working, up to
`eval.verify_max_checks` (default 3) before the turn ends `unverified`.
Executed tests are ground truth and override the model's self-report; a case
that ends unverified still fails the post-hoc grading as before. Multi-turn
and adaptive cases are excluded — their checker grades state that later
turns are meant to produce.

The judge itself is measurable: the run bar's **Judge calibration** button
grades ten frozen transcripts (`evals/judge-calibration.json`) with
known-correct verdicts using the current judge model and reports per-pair
agreement. Run it after switching judge models — a judge that disagrees with
ground truth silently corrupts every proposal it emits.

Benchmark views (**Compare** picker, **strength matrix** rows) default to
brain labels that map to a current preset (name/alias/served_id); retired
brains and harness variants (guards_off, …) sit behind the synced
**show archived** toggle on either card.

The judge is state-aware: next to the transcript it sees the run's available
tools, the live system prompt, the descriptions of rubric-relevant and called
tools, the bodies of the skills the agent actually loaded, and a config slice
(eval, budgets, loop guard, architect threshold, privacy/confirmation) — so
it cannot propose a prompt tweak for wording the prompt already contains, or
a fix for a tool the run never exposed (a rubric-required tool missing from
the toolset is also flagged by the deterministic checks as a case/toolset
problem, not an agent one). An unparseable verdict is retried once, then
graded by the fallback judge (`local-specialist`) — cloud judges
intermittently return HTTP-200 garbage that no retry can fix — and when every
attempt fails, the result row records the head of the offending content so
the failure is diagnosable from the admin UI.

The case list shows each one's latest pass/score, with the run bar above it
(run the selected case or all cases carrying a tag). A running
suite/benchmark can be **cancelled**: the case in flight finishes and is
recorded, every later case is skipped, and the summary is marked cancelled.
**Scheduled runs** below the run bar fire a suite unattended on an interval
(e.g. `tag:web` every 24 h) through the same suite path — results land in
the ledger tagged with the JayNet **version**, so a regression after a
release or brain swap becomes a number. A schedule is skipped while any
suite is running, and auto-disabled if its case/tag disappears.

Case rows click-select for the run bar (click again to deselect), and a
confirmed **Run all** plays the whole library — the most expensive run, so
it asks first. **Run delta** beside it is the cheap routine-regression run:
cases that passed their last 3 runs are skipped, except a random 10%
spot-check so a stable case that silently went bad still surfaces. Stability
is per-brain: swapping the brain preset invalidates it, so the first delta
under a new brain plays the full library again. Explicit
selections and scheduled runs always play what they named.

![Admin → Eval → Cases: the case list with each one's latest result and the run bar](../screenshots/admin-eval.png)

### Results

**Matched pass rate** compares the previous and latest valid outcomes for
each case ID and brain label in the selected window. Each pair counts once
on each side. A case run once appears in the table and contributes to
neither rate. Invalid runs and model fallbacks are counted separately.

**Regressions** went from pass to fail. **Recoveries** went from fail to
pass. Check both even when the rate stays flat. Filter for both passes and
failures to find inconsistent cases. Select a case name for its latest 50
runs, then expand a run for judge notes and costs.

**Avg. time to resolution** compares mean elapsed seconds for pairs that
passed both runs with positive recorded times. Each pair counts once. The
percentage change is the difference divided by the previous mean. A negative
change means faster runs. Elapsed time includes judging.

The default includes live runs only. Selecting brain labels includes their
benchmark runs too. Matching uses recorded labels and IDs. Two outcomes may
come from the same batch, and changes to a case or model under the same
name can affect the comparison. Use a controlled benchmark to compare versions.

### Result Details

**Delegation effectiveness** groups direct `specialist.delegate` and
`code.delegate` calls by parent brain, recorded label, specialist served
and requested strength. Calls OK counts successful calls out of all attempts.
Final pass averages the final eval pass rates across distinct cases. Expand
the case count to see individual outcomes and matched gains. A run that
used multiple routes contributes its final result once in a separate row.

To measure gain, launch `full` and `brain` variants in the same Admin
benchmark with identical settings apart from the label, harness and optional
repetition count. Select both labels in Result Details. Matching requires
the same case, brain, sampler, judge and configuration. Ordinary runs where
the brain chose to work alone are excluded from the control group.

Gain is the delegated pass rate minus the brain-only rate in percentage
points. Time change compares mean elapsed time including judging on cases
with timed passes on both sides. Repetitions are averaged within each arm,
then matched batches within each case, then cases equally. Each delta shows
its own coverage. A negative time change means faster resolution. These
comparisons include the parent's routing and use of the specialist's answer.

New results retain routing metadata after trace expiry. Older results use
available trace events and may show aliases. Missing traces are counted
separately. Ambiguous child identities appear as unknown. Historical results
without a recorded benchmark match cannot supply a brain-only comparison.
Invalid runs and model fallbacks are excluded.

The **Tool telemetry** card runs `scripts/tool_value.py` as a button
(read-only over the live trace DB): per-tool calls, error rate, run share
and ok-rate contrast — the trim/develop candidates list playbook §6 argues
from. High use + high errors marks a lane that needs work; near-zero calls
over thousands of runs marks a trim candidate (some tools are rare by
design — check before cutting).

**Per case** adds flakiness, average score/cost/elapsed and per-brain labels;
click a row for its score trend in the selected window. **Period comparison**
uses the selected brains and its own two date windows. Each case shows
pass-rate and score deltas across those windows. These detailed views pool
the selected labels.

![Admin → Eval → Result Details: tool telemetry and per-case statistics](../screenshots/admin-eval-result-details.png)

### Proposals

The gated improvement inbox. A failed case produces a **proposal**
(WHAT/CAUSE/FIX, classified prompt-tweak / skill-tweak / tool-description /
config / bad-test / bug-for-dev) with the brain preset and overlay version that
produced the evidence. Nothing auto-applies. Accepting a new prompt, skill, tool
or config lesson appends a complete snapshot to that brain's **versioned
overlay** in `presets.db`; the shared gate prompt, global skill/tool overrides
and other brain presets stay unchanged. Overlays hot-apply, and explicit run or
experiment overrides still win. Stale proposals are refused rather than
overwriting a newer version. Bug-for-dev writes a ready-to-paste issue;
reflection and legacy proposals without a brain identity keep the old global
custom-layer behavior.

**Brain overlays** below the inbox shows every snapshot and its proposal or
experiment provenance. **Restore** copies any older snapshot — including version
0, the empty baseline — into a new active version; history is never deleted.
Each prompt/skill addition caps at 5 accepted bullets before consolidation.
Eval result rows record the active overlay version and content hash for exact
before/after comparisons. Cases export/import as `.jaypack` via Studio. From
chat, the agent can self-test
with `eval.run` / `eval.list` / `eval.report` — a nightly suite is just a
scheduled prompt (`schedule.add` → "run eval tag nightly"). Flagged sessions
can be turned into new cases with **make test** in Flagged Chats; the flag
dialog's "include private context" checkbox (default off) controls whether
message text may feed that draft, and the draft is written by a local model
only — flagged content never leaves the box.

![Admin → Eval → Proposals: gated suggestions and versioned brain overlays](../screenshots/admin-eval-proposals.png)

The inbox is also fed from **live chat**: the reflect path
(`runtime/reflect.py`, config `reflect.*`) watches finished successful runs
for explicit user corrections ("no, use uv instead of pip", "never delete
the lockfile"), lets the LOCAL brain decide whether the message is a
generalizable teaching (chat content never leaves the box), and files it as
a dedup'd skill-tweak/prompt-tweak proposal — targeting the skill that was
actually loaded in that session. Same gate as eval proposals: nothing
applies without an admin accept.

### Experiments

**Experiment** on a scripted case runs a contrastive Propose–Probe–Compose
cycle: a baseline, an invariant candidate (general agent discipline), a
domain-specific candidate, and the composed result. Each arm repeats 1–3 times
under the same model and case. One or two sequential cycles are available; the
second starts from the first composed overlay. This costs
`4 × reps × cycles` real eval runs plus editor calls. Candidates can add
prompt/skill instructions, replace one tool description, or change one
whitelisted behavioural config value. All overlays are run-scoped: live
artifacts and the ordinary results ledger stay untouched. The composer may
merge or revise only targets probed in that cycle, or keep the current harness.

The detail view keeps every cycle's diffs, trajectories, judge notes, cost and
comparison in `eval.db`, plus the overall initial-baseline comparison. Every
completed cycle records a `supported`, `no_effect`, or `regression` lesson.
Propose retrieves up to three relevant lessons by case, tags and brain;
negative results stay available so known-bad edits are not repeated. All arms,
editor and judge calls share the eval suite cost cap. Malformed or invalid
editor output gets one correction attempt with the exact validation error; a
second failure aborts, and every attempt stays billed. Artifact drift or an
unmeasured arm also aborts instead of producing unsupported advice. One rep is
exploratory; use three before treating an outcome as confirmed—matched runs
still vary. **Create gated proposal** is available only for a measured overall
improvement with valid evidence in every cycle. It sends one atomic
brain-overlay proposal to the ordinary inbox; accepting it versions the whole
composed edit together. Adaptive-driver cases are not supported because
independent follow-up generation would break the matched condition.

![Admin → Eval → Experiments: contrastive Propose–Probe–Compose experiment controls and history](../screenshots/admin-eval-experiments.png)

### Benchmark

Head-to-head model/parameter shootouts. A **variant** is a
label + model alias (blank = the current brain) + sampler overrides + a rep
count; "same model, three temperatures" is just three variants on one alias.
A variant also picks a **harness**: `full` (default — the whole routing
story: specialist.delegate, architect, agent.spawn) or `brain` (those delegation
verbs stripped — what the brain alone can do). Cases that require a
stripped tool (`requires_tools`, e.g. the model-switching case
`delegate-strength-routing`) **skip** under `brain` instead of failing, so
the same suite runs cleanly against both. A variant can also run **without
specific skills** (the *Without skills* column, e.g. `long-document`):
hidden from the skill catalog and refused by `skill.load`, so "same brain
± the skill that claims to help" becomes a measurable A/B — the RLM
question (does the long-document skill actually beat raw code.execute
slicing on `rlm-log-aggregate`?) is exactly that run. A variant can also
run **without specific guards** (the *Without guards* column — guard
names like `just_reply`, `verify_delegate`, `output_validation`, or
`task_state`, with name completion from the registered rails): the rail ablation over the fixed case list — does
the rail still pay? An unknown name fails the variant with a 400, never
silently runs with all rails on. A variant can also run as a **control
arm** (docs/harness-lessons.md #1): the *Tools only* column restricts the
run to exactly those tools (comma-separated, intersected with the
unattended-safe set — a variant can never smuggle a confirmation-gated tool
in) and *Base prompt* swaps the whole system prompt for
`prompts/<name>.md`. `code.run` alone + the shipped `eval-bash-agent`
prompt is the mini-SWE-agent-style bash-only control: same cases, same
judge, but a bare bash agent — the delta against `full` is what the JayNet
toolset, skills and routing actually add. Cases that require a stripped
tool skip rather than fail, and the deterministic checks distinguish "tool
not available" from "attempted and failed", so the comparison stays honest.
Unknown tool or prompt names fail the variant with a 400, never silently
run with the full harness. A variant can also set **Allowed presets**
(`allowed_presets`, comma-separated preset names; blank = all presets) to
restrict strength routing, swaps, spawned children and explicit LLM calls
locally for that run without editing the live catalog (e.g. naming only the
current brain preset for a brain-only comparison).
Run plays the chosen case/tag under every variant × reps sequentially and
records each result under the variant's label. Compare aggregates the
recorded results per label into a per-case matrix (pass rate, avg score,
cost, elapsed, tokens, delegation rate, prefix-cache hit ratio) plus an
matched pass rate. Only cases with valid runs for every selected label
count towards the matched rate. It averages the per-case pass rates with
equal weight, regardless of repetitions. Cases missing a variant appear
separately. A tie to one decimal place or no shared cases leaves the lead
undecided. The time comparison uses cases with a timed pass for every
variant. It averages successful run times within each case, then averages
those case means equally. Percentage changes use the first variant as the
baseline. Timing never breaks a pass-rate tie. Expand a cell for cost and
routing details. The cache ratio is the tokens-weighted share of prompt tokens
served from llama.cpp's prefix cache across the case's turns (rows recorded
before the column existed stay blank) — a variant whose harness churns the
prompt prefix shows up here before it shows up in elapsed. The delegation
rate is the routing scorecard: the fraction of a variant's runs whose trace
shows `specialist.delegate`/`code.delegate` — how willingly the brain hands
work off. The standing "does routing pay?" benchmark: variants `brain-only`
(harness `brain`) vs `full` (default harness) over the curated `routing`
tag (15 delegate-worthy cases: the code-*, rlm-*, eureka law/extrapolation,
delegate-*, j-space-loop, vision-*, agent-spawn-context-isolation) — same brain alias on both rows, so the delta
between the columns is the harness, not the model. A sole leading label gets a routing bar
with an **assign** control to assign the winning preset to a
slot (the dropdown preselects the preset whose alias matches the label;
restart the process to apply). Sampler semantics: variant keys win,
unset keys fall back to `orchestrator.sampling` config — this holds for
cross-model variants too (`sampling_force` opt-in). Pin `temperature: 0`
and a fixed `seed` for repeatability — but treat it as best-effort
(continuous batching and cloud providers still wobble), which is what the
reps and pass rates are for. Labels share the namespace with recorded brain
aliases: naming a variant `local-orchestrator` merges ordinary runs
recorded under that alias into its column, so pick distinct labels (e.g.
`brainA-t0`). A benchmark-wide cost ceiling
(`eval.benchmark_max_cost_usd`, default $10) stops remaining reps across
all suites. Comparing several *local* presets means swapping the served
model between runs (manually, or pre-registered `serve.start` aliases);
cloud aliases just work.

The **strength matrix** holds measured pass rates per
brain label × strength tag — brains downwards, strengths across, the top
three cells per strength shaded (winner strongest). Every result counts
under each strength its case exercises: free-form case tags translate via
`runtime/eval_strengths.py` (`tb` → coding, `browsecomp`/`gaia`/`web` → research, …;
a case tag `strength:<tag>` pins one explicitly; and a case tag that IS a
registered strength — `models.strengths`, admin-editable — counts
directly, so a new tag measures without a code change), live runs and
benchmark reps both feed it. This is the *measured* counterpart of the
preset `strengths:` tags — those, and the benchmark priors pre-filled on HF
preset suggestions (`tools/model/priors.py`), are cold-start claims;
the matrix is what the models actually do on your box through the real
harness. Every DEFINED strength (Models → Presets → Strengths) gets a column, measured
or not — empty columns are the coverage gaps. To fill a cell: run a
benchmark variant with the model's alias over a tag that maps to the
strength.

![Admin → Eval → Benchmark: variants, the compare matrix and the strength matrix](../screenshots/admin-eval-benchmark.png)

## Flagged Chats

Two cards:

- **Flagged sessions** — chats users flagged for debugging. The log is
  privacy-safe by construction: message texts and tool args/results are
  stripped; you see structure (tool names, errors, iterations, timings),
  never content.
- **Watchdog reports** — automatic post-mortems: runs that ended
  stuck/error/stalled (or with heavy loop-guard churn) get a local-brain
  analysis — what happened, likely cause, one suggested fix.

## Schedules

Scheduled prompts — the same feature the `schedule.*` tools drive from chat,
with a full management view here.

- **New schedule** — owner, prompt, kind (`once` at a `+30m`/ISO time,
  `every` an interval like `6h`, or a 5-field `cron` expression in local
  time), optional project (the run's workspace becomes that project's files
  dir, so results land where the rest of the project lives), enabled flag.
  The prompt is the whole payload: the brain can call connectors, chains
  (`chain.run`), and tools inside the run, so "pull X via connector, reshape
  with chain Y, write the file" is one prompt.
- **ArXiv watch (observe only)** — poll a fixed arXiv query every 15 minutes
  or longer. The first non-empty poll records a baseline; later unseen
  versioned paper IDs record `would_accept` decisions with rule/prompt
  versions and a mandate hash. Watches never launch an agent, execute the
  stored future prompt/tool scope, or append chat. The query leaves the box
  for arXiv; results are untrusted metadata, not instructions.
- **Schedules table** — every entry from every user: enabled toggle, next
  fire, last run status pill, fire count, delete. **History** expands a row
  with the last 50 firings (status, duration, excerpt, tokens), plus work and
  attempt state, scheduled occurrence, delivery state, and recovery errors;
  watch history shows observation decisions instead. The full answer lands in
  the owner's "⏰ Scheduled runs" chat. Disabling or deleting cancels queued
  work but never kills a run already in flight.
- Fired runs carry the owner's role. For admin owners, only tools named in the
  entry's **unattended tool approvals** list auto-confirm; empty/legacy entries
  decline every gated call. Non-admin entries always decline them. The global
  `tools.schedule.auto_confirm: false` disables the allowlists too.
  Revoking a user's schedules flag auto-disables the entries they created
  themselves at the next tick; entries you plant here (`created_by: admin`)
  keep firing — you manage them in this table. The eval-suite scheduler
  under Eval is a separate, eval-only mechanism.

![Admin → Schedules: the create form (owner, source, query or prompt, timing, project), schedule state and per-row work/attempt/delivery history](../screenshots/admin-schedules.png)

## Users

Add users (with admin flag), reset passwords, delete; role, 2FA state and
created date per row. The **Schedules** column toggles the per-user
`schedules_allowed` flag — allowed non-admins can create and manage their own
schedules from chat (`schedule.add`/`schedule.remove`); everyone is gated off
by default. Per-user budgets live in each user's account menu;
usage per user moved to Status & Usage → Usage. Personal `jn_…` API tokens are
rejected (`403`, cookie session required) on sensitive admin routes
(`/api/admin/users*`, `/api/admin/studio*`, `/api/admin/plugins*`,
`/api/admin/restore`), and password changes or **Log out other sessions and
revoke API tokens** (Account → Security) revoke all personal API tokens for
that account. Flagged sessions and the privacy model:
[security.md](security.md).
