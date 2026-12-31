# JayNet

**JayNet is a private, self-hosted multi-model AI assistant that flexes cleanly from 100% local-only to hybrid and full cloud integration — in one Python service and web console.**

**Quality first.** Choose the best model your hardware can run for each job.
JayNet can give the brain and a specialist the same GPU or group of GPUs in
turn. Your [strength tags and priority order](docs/models.md#routing-priority-and-fallback)
decide which specialist to try first. [Placement and swapping](docs/architecture.md#quality-first-routing)
make that choice work on the available hardware.

Most self-hosted AI stacks split chat UI, GPU model swapping, agent orchestration, privacy controls, and evals across five separate tools. JayNet unifies them around one guard-enforced agent loop:
- **Local-only by default:** every chat starts in **Local only** (zero cloud calls; adopted LAN servers count as local), where the selected "brain" delegates work while JayNet swaps local specialist models (coding, security, research, vision, imagegen, TTS) in and out of your GPUs by measured VRAM fit.
- **Seamless hybrid or full cloud:** flip the header switch to **All models** (`Alt+M`) to rank strength-tagged cloud models in the same drag/drop priority list alongside local presets, call them via `llm.call`, or switch the brain itself to a cloud model via `/imp` or the sidebar selector — keeping the exact same tools, sandboxes, and memory.
- **Enforced privacy & self-improvement:** taint tracking and per-call approval gates protect private data across turns, sub-agents, plugins, and API runs, while a built-in eval harness (including Terminal-Bench 4.1, BrowseComp, and BFCL v4) measures regressions and versions reversible brain overlays.

*Built as a daily-driven personal project (developed with LLM assistance and
regularly bug/security-audited). Author's dual-GPU box:
[docs/my-setup.md](docs/my-setup.md) · Full gallery: [screenshots/](screenshots/).*

Status: **v1.86.12** (semver, [changelog](CHANGELOG.md)) · License: MIT
([THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).

![The chat console running a parallel swarm — the brain fans out 4 workers on the local swarm model and merges their reports into a comparison table, with full timing, token counts and action controls](screenshots/chat-hero.png)

*Parallel local swarm in action (**Local only**, `$0.0000`) — the brain dispatches 4 concurrent workers via `agent.fanout` and merges the results into a comparison table in one timeline (19.4 s total).*

![Admin → Models → Presets — unified drag/drop priority order across local presets and strength-tagged cloud models, measured VRAM footprints, the strength registry and the boot model slots](screenshots/admin-presets.png)

*The swapper's cockpit — local presets (with real measured VRAM footprints) and cloud models ranked in one priority list, with the strength registry and boot slots below.*

## How it works

One Python service, one proxy, and models that swap in and out of your GPUs
as the task demands — the loop only ever talks to **stable aliases**, so a
swap is invisible to the conversation:

```mermaid
flowchart TB
    U["Browser / voice / OpenAI /v1"] -->|"HTTP + SSE"| WEB["FastAPI console (web/)"]
    subgraph JN["JayNet — one Python service"]
        WEB --> LOOP["Agent loop + guard pipeline<br/>runtime/loop.py"]
        LOOP --> TOOLS["146 tools · skills · chains<br/>loaded on demand"]
        PLUG["plugins: imagegen · omnivoice · pageindex · h5i · graphify …"] --> LOOP
        JEV["jevify / CLM sidecar<br/>delegation classifier"] -.-> LOOP
        LOOP -->|"strength gate"| DEL["specialist.delegate · model.use"]
        DEL --> SLOTS["preset slots · presets.db"]
        SLOTS --> PM["process manager"]
    end
    LOOP -->|"stable aliases:<br/>local-orchestrator · local-specialist"| LL["LiteLLM proxy :4000"]
    subgraph GPUs["your GPUs — VRAM is the budget"]
        BRAIN["model server :8090 — BRAIN<br/>small, fast, routing-tuned<br/>resident, hibernates + restores"]
        SPEC["model server :8080 — SPECIALIST<br/>llama.cpp / Saber / vLLM / radiance<br/>swapped in for the task, back after"]
        AUX[":8095 embed · :8096 rerank · :8099 whisper"]
    end
    PM ==>|"swap in / out"| GPUs
    LL --> BRAIN
    LL --> SPEC
    LL --> AUX
    LL -->|"All models only<br/>taint + approval gated"| CLOUD["cloud models<br/>OpenRouter · Kimi · GLM<br/>(ranked specialists · /imp brain · llm.call)"]
```

The brain stays loaded and runs every conversation. When a task needs more
muscle, the strength gate routes it to `specialist.delegate`, which walks one
unified priority order across local presets and (in **All models** chats)
strength-tagged cloud models. For local candidates, the preset store decides
which model occupies the slot and the process manager swaps
the llama.cpp, Saber, vLLM or radiance server underneath the alias — then swaps back
when the work is done. Swaps are scheduled by **measured fit, not guesses**: `model.measure`
records each preset's real per-GPU VRAM + RAM footprint (hibernate the box,
load, probe, write it into the preset), and the loader then lets models
**share a card when the numbers fit** — a specialist at 50% of a GPU no
longer blocks a second model that fits the rest. Eviction only happens on
a genuine shortfall or a port conflict, and the brain itself can hibernate
for a swap or a big image generation — it's always restored, with a
readiness wait, before its next turn. Where each piece lives in code:
[docs/code-map.md](docs/code-map.md).

## Features that make JayNet special for me

Things to play with when you try it:

- **Models are swappable infrastructure, not fixed endpoints.** The brain can
  load a specialist model mid-chat onto any GPU/CPU configured — coding,
  research, security — and hand back when it's done. On small hardware this is
  what makes the setup usable at all: e.g. one GPU slot can serve many
  finetuned experts, because only the one the current task needs is loaded.
  Skills can trigger the model swap and swap back when finished. And the
  scheduler knows what fits: each preset carries its measured per-GPU
  footprint (`model.measure` writes it), so models co-load on a card whenever
  the real numbers allow — eviction is the fallback, not the default. For me
  it's [Saber JayNet](https://github.com/jspawn/saber-jaynet) TP2/TP1 brains
  and specialists (`Qwen4-35B-A3B` native FITQ + D-Flash 2 and legacy
  W4A8+PLE with native vision, `NemoChonk-Nano-95B` native FITQ EP=2/TP=2,
  dense 27B FITQ with `SABER_DENSE_FITQ=1`, `Occamy 1.0` W4A8+MTP,
  `Looped Qwen3.8 Flash-Next` and `Kolibri-1 78B-A3.5B` — with prebuilt Qwen4
  and Occamy packs published under
  [`jaynet-orch`](https://huggingface.co/jaynet-orch) on Hugging Face),
  a dedicated local swarm pool (`Voltron 1.1 Mini`), single-GPU llama.cpp
  specialists for security, OSINT, bugtrace and creative writing, plus
  dedicated vision specialists routed by image type (`vision`,
  `screenshot-vision`, `ocr-vision`, `photo-vision`).
- **Local-only to full cloud — one switch, same harness.** Every new or reopened
  chat defaults to **Local only** (zero cloud calls; adopted LAN servers count as
  local), so day-to-day work stays strictly on your own hardware. Flip the header
  toggle to **All models** (`Alt+M`) to unlock cloud integration without changing
  your workflow: tag cloud models with strengths in **Admin → Models → Cloud** and
  rank them in one drag/drop priority list alongside local presets under
  **Presets** (exact matches precede `allround`; if a top-ranked cloud specialist
  is declined or unavailable, delegation falls through to the next local route),
  or pick any live local preset or configured cloud model as the brain from the
  **Brain** selector in the left sidebar or `/imp <model>` (`/impstop` returns to
  the default brain). Cloud switches require confirmation, and sending a message
  with a cloud brain selected while in **Local only** is refused (HTTP 409) until
  you switch to **All models** or run `/impstop`.
- **The brain is chosen by measurement, not vibes.** Fifteen-odd brain
  candidates — 35B MoEs down to a 1.7B, dense, MoE, ternary — ran the same
  hard-tail eval suite through the *real* agent loop, and the table picked
  the brain: [docs/brain-bakeoff.md](docs/brain-bakeoff.md). What the search
  taught: a small routing-tuned brain + a strong specialist beats a big
  brain that hogs the wheel; delegation count is a better brain-health
  metric than pass rate; speed is a feature only while the pass column
  holds (the 80 t/s candidate lost to a 32 t/s one, 26 vs 32 points); and
  harness rails move behavior that weights don't — when small brains
  ignored every "please delegate" gate, the loop guard learned to **run
  the delegation itself** (auto-delegate), and a finished delegation now
  gets **reviewed fresh-context by the strongest available model**, never
  by the brain that ordered it. My current driver came out of that table:
  occamy 1.0, a Qwen3.6-35B-A3B co-work SFT with an MTP draft head (exact model
  and box in [docs/my-setup.md](docs/my-setup.md)) — 20/30 on the 10-case
  flip set that actually distinguishes brains, where the reigning 35B MoE
  held ~18/30, and it solves `graph-orientation` *without* delegating, a
  case the MoE never passed. Two builds tied within noise; the abliterated
  MiniPlus quant is the reference GGUF preset, the official-weights Q4_K_M the
  alternate, and both Occamy 1.0 and Qwen4-35B-A3B now run natively on Saber
  TP2 (prebuilt MXFP4 W4A8 and MACaQ packs on Hugging Face under
  [`jaynet-orch`](https://huggingface.co/jaynet-orch), with test-time MoE
  `k=16` + Eq. 4 token-alpha router normalization on Qwen4).
- **You can watch it think.** Multi-step runs plan from a visible todo list,
  tool calls render inline while it works, a delegated specialist narrates
  its progress live under the `◇ coder` row (route, model swap, tool steps),
  and Admin → Status & Usage → Recent runs replays every run step by step. Finished responses carry
  ✎ edit / ↻ retry buttons, typing while a run is live queues the message as
  a chip instead of interrupting, and background jobs (`job.start` with
  `notify=True`) inject non-blocking completion notices with bounded log tails
  into active runs and announce finished jobs in chat with a log tail and
  one-click **"Inspect & continue"** action. Generated media shows up as media, not as
  download chips: images preview inline where they were delivered, and
  audio/video deliverables get an inline player. Nothing the agent does is hidden.
- **Hard tasks earn working discipline.** The shipped `j-space` skill makes
  the loop classify a task first (fast / full / loop), load only the
  doctrine that task earns, plan before editing, and keep a ledger of what
  is settled on long work — and the active mode shows as a live badge on
  the run, so you see the moment it decides a task deserves the long path.
- **Huge documents never enter the context window.** The RLM pattern is
  native: a 450 KB log stays a workspace file, the agent slices it
  programmatically, maps mediated sub-LLM calls over the slices
  (`llm_query` from inside a `code.run` python snippet — budgeted, taint-gated to local
  models, traced), and reduces the results itself. Exact answers from
  bulk, without compaction loss or a second unmediated agent loop.
- **Real toolchains in throwaway containers.** The firejail sandbox only has
  what the host has, so "compile this Rust" or "build this .NET solution"
  used to fail there. Opt in once (`scripts/devbox-build.sh`, then
  `tools.code.devbox.enabled`) and `code.run` executes inside a per-run
  rootless podman container with Rust, Go, Node, C/C++, Java and .NET 8 + 10
  preinstalled — dependency caches persist on per-owner, per-network-mode
  volumes, network access requires explicit opt-in, and any private data forces
  offline execution. Without it, the firejail sandbox remains the default.
- **It improves itself under supervision.** When a run gets stuck or fails,
  the watchdog writes a postmortem and surfaces it for review; a user can
  also flag a chat for debugging, and the Flagged Chats admin lane reviews
  the privacy-safe trace (structure only — tool names, errors, timings,
  never message texts) and turns it into a regression-test draft or a
  distilled procedure draft. The built-in eval harness
  runs those tests through the real agent loop, a judge turns failures into
  concrete proposals (prompt, skill, tool description or config), and one
  admin click versions the fix into the source brain's overlay — the next
  suite measures the effect. Real failure → test → diagnose → fix → re-measure, without
  leaving the box.
- **Privacy is taint tracking + per-chat model scope, not a disclaimer.** Every
  new or reopened chat starts in **Local only** (`Alt+M`), blocking cloud LLM
  calls across the entire turn, slash commands and child agents (adopted LAN
  presets stay local, and web tools keep working). Even in **All models**, output
  of a private tool *taints* the conversation; while tainted, nothing leaves for
  the cloud unless you explicitly share it — and cloud calls remain
  approval-gated to begin with.
- **Personal Library & zero-YAML builders — plain text underneath.** Every
  account gets its own **Library** tab in the chat sidebar (and **Account →
  Library**) to create personal **skills** (markdown playbooks), multi-step
  **chains** (visual step cards with `{{input}}` / `{{steps.<id>.output}}`
  chips, or raw YAML), **prompt templates** (`{{variables}}`, `/prompt`),
  **personas** (`/persona`), and SSRF-checked personal remote HTTP **MCP**
  servers (`user_mcp.*`) — layered over shared built-ins with zero containers.
  Global **procedures** (`procedure.save` / `procedure.run`) and admin stdio
  **MCP** bridges live alongside them.
- **Everyday chat UX & OpenAI-compatible API.** Regenerate any turn with
  version history (`◀ 1/N ▶`), fork/branch chats, full-text search across
  messages, pin/folder/archive/bulk-manage chats, toggle **Temporary chat**
  or per-chat tool groups (`web.*`, `code.*`, `memory.*`), preview HTML/SVG/
  Mermaid artifacts live in a sandboxed side pane, export to Markdown/JSON,
  and connect external clients via `GET /v1/models` and
  `POST /v1/chat/completions` (sync & SSE, authenticated with `jn_…` tokens).
- **Internal context stays compact and recoverable.** Evidence-aware transcript
  compaction removes superseded file reads, preserves log commands, exit codes
  and error tails, and keeps full output available in the trace. Caveman
  Compression separately shrinks hidden reasoning, delegated tasks and reports,
  direct/subcall LLM replies and model-panel turns at generation time.
  User-facing answers, code, JSON, commands and verbatim evidence stay exact.
- **Customisations are exchangeable.** If you have created a cool new skill or
  chain, export it as a .jaypack zip and share it with others.
- **Capabilities are opt-in plugins.** Anything beyond the core — like the
  shipped graphify plugin, which maps each project into a queryable graph the
  agent queries instead of grepping files, benchlab, which imports public
  agent benchmarks (Terminal-Bench 4.1, BrowseComp, BFCL v4) as eval cases with
  per-category import preview and reversible archive cleanup, imagegen (backend-
  extensible local text-to-image — Qwen-Image on stable-diffusion.cpp by default; hibernates the
  configured slots for the VRAM while it draws, brain included when a big
  image needs both GPUs, and restores them with a readiness wait), omnivoice (local
  text-to-speech with voice design, emotion tags and cloning — OmniVoice on
  omnivoice.cpp; pair it with the `read-aloud` chain for expressive,
  mood-tagged readings), pageindex (vectorless tree index for long PDFs — the
  agent navigates structure and page ranges instead of similarity chunks),
  h5i (interactive browsing powered by the standalone
  [JayNet Browser](https://github.com/jspawn/jaynet_browser) CLI via
  `JAYNET_BROWSER_BIN` — routing one-shot reads between a patched Rust Markdown
  renderer and isolated Chromium sessions with visual inspection and domain
  allowlists — with legacy H5i 0.5.7 fallback for recon/websec/test), jev (a
  decision-model routing experiment — calibrated probabilities in one forward
  pass, served locally via a jevify-style backend), or clm (a contrastive
  decision model for judging and ranking — the sidecar that supersedes the
  jev experiment) — ships as a
  disabled-by-default plugin you enable in Admin → Studio → Plugins. Toggling applies
  live: enable registers the plugin's tools, hooks, routes and skills into
  the running service, disable removes exactly those (only new pip
  dependencies need a restart). Broken or unwanted plugins still can't take
  JayNet down: disabled means never imported.
- **Terminal soul, your call.** I love the CLI look, so the web chat wears it —
  one click in the user menu switches to chat bubbles, and the
  [web-UI handoff](handoffs/web-ui.md) lets you build your own look and feel.
  If there's demand, I might add a template feature.

I made it public for users who want to try things and want a private
multi-model agent that owns its whole stack.

## Quick start

Minimal install — one CPU, one small model (~home is a suggestion, use wherever you like).
For a **permanent installation** use `scripts/setup.sh` ([guided install
guide](docs/setup_installation.md)) or the [manual
process](docs/manual_installation.md) instead.

This is the **throwaway try-out**: it lives entirely in the clone plus two
folders, installs no services and touches nothing else on your system.

Prerequisites: `git`, `curl`, `python3` (≥ 3.11), `unzip` and
[`uv`](https://docs.astral.sh/uv/):

```bash
# Arch Linux
sudo pacman -S git curl python unzip uv gcc-libs

# Ubuntu / Debian
sudo apt install git curl python3 unzip libgomp1
curl -LsSf https://astral.sh/uv/install.sh | sh   # uv
```

On **Windows** you need [WSL2](https://learn.microsoft.com/windows/wsl/install)
first (`wsl --install` from an admin PowerShell), then run the Ubuntu lines
inside the WSL terminal. Then:

```bash
git clone https://github.com/jspawn/jaynet_orchestrator.git ~/jaynet-orchestrator && cd ~/jaynet-orchestrator
scripts/quickstart.sh
```

The script asks for two ports (defaults `4000` for the model and `8071` for
the web app — if one is taken it asks for another and rewires the config) and
a data and a models dir (defaults `~/jaynet-data` /
`~/jaynet-models`, any path accepted), downloads one small model and writes a
`start.sh`. Run `./start.sh` — it starts the model and the app in one
terminal (Ctrl+C stops both) — then open `http://127.0.0.1:8071`.

Done trying it out? Remove the three folders and everything is gone:

```bash
rm -rf ~/jaynet-orchestrator ~/jaynet-data ~/jaynet-models
```

Want a stronger brain? Re-run with a bigger model — it reuses everything and
just swaps the model: `scripts/quickstart.sh Qwen/Qwen3-4B-GGUF`

For the fixed install, run `scripts/setup.sh` instead — and validate either
with `scripts/orch --doctor`. Building llama.cpp for your GPU is one command
in the same clone: `scripts/build_tools.sh llama` (Vulkan default;
`rocm`/`cuda` args; trees live in `~/jaynet-build`, binaries install to
`~/jaynet-bin` as versioned prefixes). Transparency: the script clones and
builds upstream source trees, downloads pinned+checksummed patches where
forks need them, and — only for the opt-in `vllm rocm` target without a
system Rust — pipes rustup (`curl … | sh -s -- -y`) into `$HOME`; every
step echoes what it runs. JayNet can also launch [Saber JayNet](https://github.com/jspawn/saber-jaynet), vLLM and radiance presets
directly (backend-typed presets — [docs/models.md](docs/models.md)), and
`build_tools.sh` has opt-in `saber rocm`, `vllm rocm`, `radiance rocm` and
`strata rocm` targets for those ROCm engines. For standalone local browsing
without legacy H5i, build [JayNet Browser](https://github.com/jspawn/jaynet_browser)
and point `JAYNET_BROWSER_BIN` at it ([docs/plugins.md](docs/plugins.md)).

Prefer to let an AI assistant drive the whole thing? Hand
**[docs/ai_assisted_setup.md](docs/ai_assisted_setup.md)** to your coding
assistant (Kimi Code, Claude Code, …) — a paste-ready playbook that walks
packages, llama.cpp, model downloads, services and the optional plugins,
asking before anything that costs disk or sudo.

> **IMPORTANT — keep data out of the clone.** The **data dir must never live
> inside the orchestrator checkout** (or any git-managed directory) — live
> databases in a git tree will break your git workflow sooner or later. The
> `~/jaynet-data` / `~/jaynet-models` defaults keep everything separate; the
> repo only ever contains code and config.

| Tier | What you need | What you get |
|---|---|---|
| **Minimal (local CPU)** | x86_64 Linux, 8 GB RAM, 10 GB disk, no GPU | Full agent chat with the default brain (Qwen3-1.7B), 100% local CPU inference |
| **Hybrid / Cloud-backed** | Any Linux/WSL2 host (no GPU needed) + cloud API keys in `~/.config/jaynet.env` | Small local brain (or cloud brain via `/imp` / Brain selector) + strength-ranked cloud specialists under **All models**, with the full local harness, tools, memory and taint gates |
| **Full local GPU setup** | 16 GB RAM, 100 GB disk, GPU sized to your brain (8 GB VRAM for 4–8B … 24–32 GB for 30B-class MoE) | GPU brain, RAG, model switcher, optional cloud escalation |
| **My Homelab setup** | 64 GB RAM, 2× 32 GB GPU | Qwen4-35B-A3B / Occamy 1.0 Saber TP2 brain + on-demand Saber/llama.cpp specialists ([example](docs/my-setup.md)) |

Permanent install with the guided installer:
**[docs/setup_installation.md](docs/setup_installation.md)** — everything by
hand, multi-GPU builds, reverse proxy, uninstall:
**[docs/manual_installation.md](docs/manual_installation.md)**. Models to
download: **[docs/models.md](docs/models.md)** (license-clean defaults, all
Apache-2.0/MIT).

### Supported platforms

- **Linux — full support.** Any distro with `systemd --user` (developed on
  Arch; the installer prints apt/dnf/pacman equivalents). The Linux-only
  pieces are the systemd units, the firejail code sandbox (optional, or the
  podman devbox), and ROCm/CUDA GPU tooling.
- **Windows — via WSL2.** Follow the Linux path inside a WSL2 Ubuntu distro
  (enable systemd in `/etc/wsl.conf`; GPU works via CUDA passthrough).
  Native Windows is not supported.
- **macOS — experimental, untested.** On Apple Silicon `quickstart.sh` works
  (prebuilt Metal llama.cpp build); on Intel Macs it tries the legacy x64
  asset. No firejail sandbox and no services — expect rough edges; reports
  welcome.

## First steps in the console

1. **Log in.** There are no preset credentials: on first boot the app creates
   the user **`admin`** with a random password, printed **once** as a
   `WARNING:` line in the terminal where `start.sh` runs (set
   `JAYNET_ADMIN_USER` / `JAYNET_ADMIN_PASSWORD` before first boot to choose
   your own). Create your own user in Admin → Users afterwards.

   ![Login page with the JayNet Orchestrator logo](screenshots/login.png)

2. **Chat — Local only by default, All models on demand.** Ask anything — the
   brain shows its tool calls inline while it works, streams the answer, and
   remembers the conversation. Multi-step work plans visibly: watch the todo
   list advance in the collapsible **ToDos panel** on the right. The header
   **Local only / All models** switch (`Alt+M`) defaults to **Local only** on
   every reload or new chat; both settings run the full harness, while **All
   models** unlocks cloud specialists and cloud brains (still under taint and
   approval gates). The ⚙ popover above the composer holds per-run settings
   (sharing, thinking, budgets), Basic and Advanced.

   ![A finished run: the prompt, the thinking line, the rendered answer table, and the run's token/cost footer](screenshots/chat-run.png)

3. **Mix local and cloud models freely.** The brain delegates specialist work —
   coding, research, security — down one drag/drop priority list in **Admin →
   Models → Presets** that ranks both local presets (swapped on demand onto your
   GPU slots) and strength-tagged cloud models (configured in **Admin → Models →
   Cloud**, active in **All models** chats). That works at both ends of the
   spectrum: on small hardware, one swappable local slot serves many finetuned
   experts, or cloud specialists fill in with zero VRAM. You can also take the
   wheel yourself: **`/imp <model>`** (or the sidebar **Brain** selector) routes
   your chats to another brain — any local preset or cloud alias — until
   `/impstop`. Cloud aliases ask for confirmation first, require **All models**
   when sending turns, and accept a `budget=<usd>` ceiling. `/imp list` shows
   what's available.

   ![Admin → Models → Presets: the preset catalog with measured VRAM footprints and per-row measure buttons, the strengths tag registry, and the boot model slots](screenshots/admin-presets.png)

4. **Peek under the hood.** Admin → Status & Usage shows service health and
   hardware (Overview) and every recent run, step by step (Recent runs).
   Nothing the agent does is hidden.
   The full per-tab reference: [docs/admin.md](docs/admin.md).

   ![Admin → Status & Usage → Overview: service status and hardware](screenshots/admin-status.png)

5. **Make it yours.** Use the sidebar **Library** tab (and **Account →
   Instructions / Library / Memory / Knowledge / Schedules / Settings /
   Security**) to set personal & per-project custom instructions, build skills,
   chains, prompts and personas, manage your persistent memories and RAG
   document collections, schedule recurring prompts, set per-user run budgets,
   and mint `jn_…` tokens for the [HTTP & OpenAI-compatible API](docs/api.md).

   ![Chat sidebar Library tab and Brain selector](screenshots/chat-library.png)

## What's inside

For the technically curious, the whole surface at a glance:

- **Agent loop** — bounded (iterations, wall clock, cost, tokens), hard
  per-tool timeouts, loop guard, traced to SQLite; every run replayable.
  And it *enforces* its doctrine instead of asking: a routing nudge steers
  coding/security work to `specialist.delegate` (a live strength gate rejects
  inline edits until it happens, and with a coding specialist present the
  brain's own coding tools are swapped for a verify-only `code.check`),
  explicit output requirements (`[must]` items, `/goal`'s done-criterion, an
  accuracy demand like "be exact", or explicit format constraints seeded at
  Turn 0 by `agent.output_spec_gate` with concrete scale-accurate `OK / NOT`
  examples) bounce premature final answers until verified; independently of
  todos, `agent.output_validation` (`OutputValidationGuard`) checks final
  answers for JSON syntax, numbers-in-words, and decimal precision (retrying
  once or keeping the answer with terminal status `unverified`) while
  `agent.task_state` (`TaskStateGuard`) injects bounded progress snapshots and
  repeated-evidence nudges on long runs. A stall ladder escalates on frozen
  turns, a brain that ignores even the hard rejections gets the task
  **delegated for it** (`loop_guard.auto_delegate_after` — enforcement
  beats entreaty, measured), `agent.spawn` and `specialist.delegate` support
  **resumable sub-agents** (`child_id` / `resume_id`, reusing retained isolated
  git worktrees), finished delegations are **reviewed
  fresh-context by the strongest available model** (never the brain),
  a deliverable check bounces final answers that never wrote the
  named file, and **procedures** — shape-tagged skills distilled from
  frontier-model process — auto-load on a confident match with their
  `checkpoints:` nudged against before the answer is accepted.
- **Visible planning** — multi-step runs work from a structured todo list
  (`todos` tool) rendered live in the chat's ToDos side panel — statuses,
  per-item notes; the architect's plan feeds it automatically, and a persisted
  current-list note restores it after compaction. A one-line budget readout
  (`budget: iteration N/M`) is appended before each model turn, keeping later
  prompts append-only for prefix caches while making the limit visible.
- **Goals & loops** — `/goal` pursues an objective across runs until its
  done-criterion holds (auto-pausing via `goal.quiet_after` when consecutive
  turns stop advancing); `/loop` is the fresh-context sibling (the "Ralph"
  pattern): every iteration starts with an *empty* context window, STATE.md
  in the workspace carries the memory, and an optional `| check:` command
  gates completion deterministically instead of a model judge. New here?
  The compass-button **guided start** asks two questions and routes you to
  chat, `/loop`, `/goal`, or a new project.
- **Connectors** — declarative, shareable bridges to external systems
  (Gmail-style APIs, a LAN mail server, an ERP): YAML, no code, so
  importing one can't execute anything. Admin → Studio → Connectors toggles them
  hot, sets read-only/read-write per connector (write tools vanish in RO),
  and holds per-box settings — a `.jayconn` pack never carries secrets
  ([authoring guide](handoffs/connectors.md)).
- **Models as infrastructure** — preset catalog, mid-chat `model.use`,
  parallel brains, CPU embed + rerank for RAG, plus optional CPU helper
  slots for **vision** (a llama-server with `--mmproj`, used by
  `llm.call images=[...]`) and **speech-to-text** (a whisper.cpp server —
  `audio.transcribe` for the agent, a mic button in the composer for you;
  both slots ship empty and the UI stays hidden until assigned). The other
  direction — **text-to-speech** with voice design (a fixed vocabulary of
  gender/age/pitch/whisper/accent items) and
  voice cloning — is the omnivoice plugin (`audio.speak`/`audio.clone`,
  OmniVoice on omnivoice.cpp; pair it with the `read-aloud` chain for
  expressive, voice-tagged readings). LiteLLM proxy unifies local and cloud
  behind one drag/drop specialist priority order (local presets +
  strength-tagged cloud models, gated per chat by **Local only** vs **All
  models**). JayNet launches and places llama.cpp, Saber, vLLM and radiance servers
  through backend-typed presets; an existing vLLM, Ollama or llama.cpp server
  on the LAN can instead be adopted as a *remote preset* and used like a local
  model — including inside **Local only** chats ([placement](docs/model-placement.md),
  [backend presets](docs/models.md#backend-typed-presets), [adopted servers](docs/models.md#adopt-existing-server)).
- **124 tools (+22 plugin tools) + skills + chains** — plugin-discovered tools, on-demand
  skill documents, YAML pipelines ([catalogue](docs/catalog.md), narrative
  [playbook](docs/playbook.md)); the
  **Studio** ([guide](docs/studio.md)) builds new skills/connectors/tools
  in the browser — `/wgs` does it as a guided chat session — and shares them
  as `.jaypack`.
- **Memory & knowledge** — recall prefetches bounded, owner-scoped memory
  using distinctiveness-ranked terms, Porter-stemmed tiered `AND`→`OR` FTS5
  with tag boost, a multi-term overlap quorum on unsolicited `auto_memory`,
  and an optional Layer 3a local reranker gate (plus optional collection-scoped
  RAG evidence); KG aliases keep entity names canonical and `kg.upsert_entity` /
  `kg.add_relation` verify claims against cited run/user evidence so
  `kg.neighbors` / `kg.query` surface `evidence_status`. Salience-weighted compaction,
  `trace.query` exploration ledgers (`view="exploration"`), RAG collections,
  an LLM-maintained wiki (`/llmwiki`), and a `/charter` interview that seeds
  a new project's wiki cover the longer-lived surfaces. Graphify turns wiki
  pages into project-graph nodes, `graph.seed_kg` seeds a project graph into
  the curated knowledge graph, and project-bound `rag.search` answers carry
  the graph neighborhood of their hits.
- **Privacy guardrails & scoped approvals** — private tool results taint the
  conversation (empty read-only lookups stay untainted; taint propagates
  monotonically back from nested sub-agents and local workspace image
  analysis); cloud and outbound calls are refused while tainted unless
  explicitly shared; cloud escalation is approval-gated; opt-in confirmation
  policies (`confirmation.auto_approve_workspace_edits`, and
  `confirmation.allow_command_prefixes` scoped strictly to metacharacter-free
  sandboxed `code.run` inside the workspace) speed up safe local work without
  bypassing privacy or cloud gates ([security posture](docs/security.md)).
- **Verification** — decisions wired to real checkers (`test.run`,
  `code.run`); `verify.score` / `verify.rank` for deliverables without one.
- **Behavioural evals — a closed improvement loop** — the agent tests
  *itself*: scripted/adaptive scenarios through the real loop, judged with
  full knowledge of what the run had, benchmarked over time. Failures become
  proposals — prompt, skill, tool description or config — and accepting one
  appends a reversible version to the source brain's overlay (builtins stay
  pristine); the next suite measures the effect. Admin → Eval → Proposals
  includes snapshot history and copy-on-rollback (Admin → Eval → Cases, or
  `eval.run` in chat; case rows click-select for the run bar, and a confirmed
  Run all plays the whole library).
  Results leads with KPIs, the overall trend and the ledger; Result Details
  groups tool telemetry, per-case statistics and period comparison. The
  Benchmark sub-tab
  runs the same suite under N model/sampler variants and compares pass
  rates per brain — the model shootout before you swap a brain — and a
  variant can also run *without* a named skill, so "does this skill
  actually help?" is measurable. The judge itself is calibrated against
  ten frozen transcripts with known verdicts (one button in the run bar),
  and ships local by default. The Experiments sub-tab contrasts a baseline with
  invariant/domain harness candidates, then probes the composed overlay in
  isolation; only an explicit action sends its edits to the gated proposal
  inbox. Cases don't
  have to be home-grown: cases can carry deterministic graders (exact-match
  keys, a Python checker script, a canary that must never reach a tool
  call — the prompt-injection cases) and even a podman container to run
  in, and
  the benchlab plugin imports Terminal-Bench 4.1 (Harbor), BrowseComp (with
  per-category import preview, reversible archive cleanup, automatic verified
  **Public research** on local brains, unattended `ask.user`-free execution, and
  recorded privacy/interruption telemetry) and BFCL v4 tasks graded by their own
  tests — with suite preflight and retry health checks scoped to only the
  fallback sources relevant to each run.
- **Multi-user** — accounts, roles, per-user budgets, 2FA, API tokens,
  flagged-session review.

And three engineering choices worth naming:

- **The capability tier is declared in code, not config.** Each lifecycle
  tool carries `admin_only = True` on its class, enforced at selection,
  dispatch and slash even when no config pattern names it; a CI sweep fails
  any process-spawning tool that ships without the tier or a written
  exception ([security.md](docs/security.md)).
- **Config is typed, but soft-failing.** Twelve `runtime.yaml` sections are
  pydantic models: values coerce once at load (`"40"` → 40), unknown keys
  warn with a did-you-mean hint, nothing is rejected
  ([configuration.md](docs/configuration.md)).
- **Dispatch mode gets its own lean prompt.** `brain_mode: dispatch` runs a
  501-word variant instead of the 1,834-word gate prompt — the harness
  rejects inline code authoring anyway, so that doctrine was pure cost
  ([admin.md](docs/admin.md), [release notes](docs/releases/v1.24.0.md)).

## Configuration at a glance

JayNet is configured in layers, each simple on its own:

- **Behavior** — `config/runtime.yaml`: system prompt, budgets, tool
  selection, privacy gates, voice channel, per-tool settings. Commented
  inline; unknown keys get a "did you mean" warning at boot.
- **Secrets, paths, ports** — `~/.config/jaynet.env` (template in
  `example_configs/`). Never committed.
- **Models** — the preset catalog (Admin → Models → Presets): which models exist,
  their weights, ports, strengths, and where they run — any GPU count,
  mixed vendors, CPU fallback.
- **Admin console** — status, managed processes, the prompt, run defaults,
  tool toggles, connectors, users, flags, RAG, Studio, Eval.
- **User menu** — per-user settings, budgets, 2FA, API tokens.

Day-to-day operation — logs, traces, spend, backups, troubleshooting:
[docs/operations.md](docs/operations.md).

## Example setup

What the author runs at home (hardware, exact brain/specialist, swap
alternates) lives in **[docs/my-setup.md](docs/my-setup.md)** — one
workstation doing everything, clearly marked example-only. Yours will
differ — that's the point of the preset catalog.

## Learn how it works

New to agents (I was when this started), or want to know *why* JayNet is
shaped this way? **[LEARNING_GUIDE.md](LEARNING_GUIDE.md)** explains the
theory in one sitting — stateless models, tool calls as structured output,
budgets and privacy gates, token economics — with pointers to where each
idea is visible in the running product.

## Companion repositories

JayNet pairs with two dedicated companion projects maintained alongside the orchestrator:

| Repository | Role | Integration point |
|---|---|---|
| [**Saber JayNet**](https://github.com/jspawn/saber-jaynet) | JayNet-oriented Rust/HIP inference fork of [GGZ14/saber-engine](https://github.com/GGZ14/saber-engine) for AMD RDNA4 (`gfx1201`) — native FITQ (`Qwen4-35B-A3B`, `NemoChonk-Nano-95B`, dense 27B), EXL3 v2, MACaQ/MXFP4 W4A8, Occamy 1.0 W4A8+MTP, Looped Flash-Next, DaisyRose-27B, Inkling 2 Mini, and Kolibri-1 | Backend type `saber` via `scripts/saber-serve.sh` and `runtime/launch_argv.py` ([docs/models.md](docs/models.md#backend-typed-presets)) |
| [**JayNet Browser**](https://github.com/jspawn/jaynet_browser) | Standalone local Rust browser CLI with origin allowlists, public-only loopback defaults, automatic routing between a patched Rust Markdown reader and isolated Chromium (`agent-browser`) sessions, and visual screenshot inspection | `JAYNET_BROWSER_BIN` (optional `JAYNET_RENDERER_BIN`) for `browser.browse` in the `h5i` plugin and one-shot web reads ([docs/plugins.md](docs/plugins.md)) |

## Documentation

| | |
|---|---|
| [docs/README.md](docs/README.md) | full documentation index routed by reader |
| [glossary.md](docs/glossary.md) | the canonical naming — harness, brain, preset, slot, taint, eval, … |
| [setup_installation.md](docs/setup_installation.md) | the guided installer (`setup.sh`): what it does, what's left manual, first run |
| [manual_installation.md](docs/manual_installation.md) | by-hand install, multi-GPU builds, reverse proxy, uninstall |
| [models.md](docs/models.md) | recommended models, quants, license-clean defaults |
| [model-placement.md](docs/model-placement.md) | GPU/CPU slotting, swap rules, empty slots, remote (LAN) presets |
| [llama-ops.md](docs/llama-ops.md) | creating presets, llama-server knobs, VRAM math, failure modes |
| [operations.md](docs/operations.md) | logs, traces, spend, backups, troubleshooting |
| [configuration.md](docs/configuration.md) | the config layers and a section-by-section map of every setting |
| [admin.md](docs/admin.md) | the admin console, tab by tab |
| [catalog.md](docs/catalog.md) | every tool, skill, chain and slash command, one line each (generated) |
| [playbook.md](docs/playbook.md) | the landscape in prose: what every piece does, how they harmonize and compete, verdict |
| [studio.md](docs/studio.md) | building skills/chains/connectors/tools in the browser, `.jaypack` sharing |
| [plugins.md](docs/plugins.md) | optional capability bundles: using, installing and writing plugins (graphify, benchlab, h5i, imagegen, omnivoice, pageindex, jev and clm ship as ones) |
| [architecture.md](docs/architecture.md) | subsystems and code layout |
| [code-map.md](docs/code-map.md) | developer map — which mechanism lives in which file, with entry points |
| [turn.md](docs/turn.md) / [rails.md](docs/rails.md) | exact loop-turn execution order and generated guard/gate registry |
| [work-items.md](docs/work-items.md) | durable scheduled work, crash recovery and idempotent delivery |
| [api.md](docs/api.md) | HTTP API and bearer tokens |
| [security.md](docs/security.md) | threat model and guardrails |
| [upgrading.md](docs/upgrading.md) | upgrade procedure and migrations |
| [development.md](docs/development.md) | contributing, testing policy, versioning |
| [testing.md](docs/testing.md) / [testing-harness.md](docs/testing-harness.md) | what the suite covers, how the harness works |
| [handoffs/](handoffs) | briefings for AI-assisted modification sessions: web UI, skills, chains, tools |
| [studio-packs.md](docs/studio-packs.md) | Jay's Studio packs: ready-to-import `.jaypack` skill collections |

## References & incorporated ideas

Where some of the ideas came from:

| Source | What I took from it |
| --- | --- |
| [arxiv.org/abs/2601.22037](https://arxiv.org/abs/2601.22037) — "Optimizing Agentic Workflows using Meta-tools" (AWO) | Profile-guided tool-call sequence mining → `trace.mine`, the recurring-sequence miner over `trace.db`. |
| [arxiv.org/abs/2601.01885](https://arxiv.org/abs/2601.01885) | Salience memory: salience-weighted compaction, pinned tool results surviving it. |
| [arxiv.org/abs/2607.05391](https://arxiv.org/abs/2607.05391) — "LLM-as-a-Verifier" | `verify.score` / `verify.rank`: logit-expectation over single-token grades — continuous, tie-free scores. |
| [github.com/masamasa59/ai-agent-papers](https://github.com/masamasa59/ai-agent-papers) | Harness engineering as a discipline, versioned skill libraries (→ `skills/`), episodic memory (→ `memory.*` + `kg.*`), trajectory logging (→ `trace.db`). |
| [looprails.dev](https://looprails.dev) — "Agentic Loops in the Wild" | The verifier is the central variable: wire loop decisions to external, ungameable checkers. |
| [github.com/Sahir619/fable-method](https://github.com/Sahir619/fable-method) | The Fable methodology adapted into the `fable-method`, `fable-loop`, `fable-judge` skills. |
| [J-Space Cognition Suite V3.6](https://github.com/Tiger3807861189/J-Space-Cognition-Suite-V3.6) | Deliberate-workspace doctrine (gate, ledger, registers) adapted into the `j-space` skill — Apache-2.0, see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). |
| [arxiv.org/abs/2512.24601](https://arxiv.org/abs/2512.24601) — "Recursive Language Models" (RLM) | Context-as-variable: long documents stay in files, slices are mapped through mediated `llm_query` subcalls from `code.run` (language=python), the brain reduces (→ `runtime/subcall.py`, `context.stage`, the `long-document` skill). |
| [Graphify-Labs/graphify](https://github.com/Graphify-Labs/graphify) | Per-project code mapping — the engine (Apache-2.0 pip package `graphifyy`) behind the shipped graphify plugin's `graph.*` tools; the plugin wrapper is our own ([plugins.md](docs/plugins.md)). |
| [Karpathy's LLM-wiki gist](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) | `/llmwiki`: an LLM-maintained persistent wiki complementing RAG's raw sources. |
| "Get things done the engineering way" skill collections | `grill-me` (→ `grilling`), `writing-great-skills` (→ `/wgs`), diff-based two-axis code review (→ `skills/diff-review`). |
| [tjboudreaux/cc-thinking-skills](https://github.com/tjboudreaux/cc-thinking-skills) | 28 structured-reasoning skills (router, pre-mortem, scientific method, …) — shipped unchanged as importable packs in [Jay's Studio packs](docs/studio-packs.md) (MIT). |
| [plugin87/ux-ui-agent-skills](https://github.com/plugin87/ux-ui-agent-skills) | UX/UI design discipline (a11y-audit, design-review, design-tokens, ux-writing, design-component) — adapted as importable packs in [Jay's Studio packs](docs/studio-packs.md); node render gates replaced by bundled python checkers + browser rendering (MIT). |
| [evoiz/Agentic-Design-Patterns](https://github.com/evoiz/Agentic-Design-Patterns) | Self-consistency majority voting (→ `council.vote`) and map/merge parallel fan-out over sub-agents (→ `agent.fanout`). |
| [CosmicUndercurrent/Principia-Structurae-Realitatis](https://github.com/CosmicUndercurrent/Principia-Structurae-Realitatis) | Whole-system coordination (constraint propagation, relationship-level verification, local-valid ≠ globally-feasible) — distilled from a two-turn prompt ritual into the loop-enforced `coupled-systems` procedure. |
| [Zefan-Cai/Open-Jev](https://github.com/Zefan-Cai/Open-Jev) + [open-jev](https://zefan-cai.github.io/open-jev/) | Decision models: typed questions → calibrated probabilities, one forward pass (→ the `jev` plugin's `jev.decide` + routing hook). |
| [fidecastro/jevify](https://github.com/fidecastro/jevify) | The local answer to "no good open decision checkpoint": serve the Jev API from a model you already run, answers read off next-token logprobs (→ jev plugin's recommended local backend, recipe in `plugins/jev/`). |
| [Contrastive-LM/CLM](https://github.com/Contrastive-LM/CLM) | Contrastive System One model: on par with Jev zero-shot at up to 9× lower latency, SOTA verifier on Terminal-Bench 2.1 (→ the `clm` plugin: `clm.decide`/`clm.rank` + routing hook; supersedes the jev/jevify experiment). |
| [k2-fsa/OmniVoice](https://huggingface.co/k2-fsa/OmniVoice) + [ServeurpersoCom/omnivoice.cpp](https://github.com/ServeurpersoCom/omnivoice.cpp) | Local TTS with voice design, emotion directions and voice cloning, GGUF on llama.cpp-style infra (→ the `omnivoice` plugin's `audio.speak`/`audio.clone`; weights CC-BY-NC, code Apache-2.0). |
| [VectifyAI/PageIndex](https://github.com/VectifyAI/PageIndex) | Vectorless, reasoning-based RAG: a hierarchical tree index the agent navigates instead of similarity chunks (→ the `pageindex` plugin's `doc.index`/`doc.tree`/`doc.pages`, MIT SDK). |
| OpenRouter / Z.ai docs | Provider comparison, GLM-5.2 specs, endpoints, pricing → cloud-model consolidation. |

## Contact

Questions, ideas, bugs: [GitHub issues](https://github.com/jspawn/jaynet_orchestrator/issues)
are the preferred channel · [jaynet.ch](https://jaynet.ch).
