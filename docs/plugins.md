# Plugins

*Operators — the bundled plugins, what each adds, and how to write one.*

Plugins are **optional capability bundles** — installed by choice, toggleable,
and unable to break JayNet when disabled or broken. They extend JayNet through
a small explicit hook API, never through core internals.

The rule for what may be a plugin: if a run would be silently *wrong* without
it (budgets, taint/privacy, trace, confinement, todos, eval), it is **core**
and can never be a plugin. If a run is just less *capable* without it, it's a
plugin candidate.

## Using plugins

Admin → **Studio → Plugins** lists every discovered plugin with its state:

- **loaded** — active
- **disabled** — present but off (the default for repo-shipped builtins,
  which usually need extra pip packages)
- **unavailable** — enabled but unusable; the missing pip packages or the
  `requires_jaynet` mismatch is shown

Toggling persists (as a config override, same mechanism as admin → Harness → Runtime)
and applies **live** — tools, hooks, skills, routes and admin UIs appear or
disappear without a restart (new runs only; in-flight runs keep their frozen
toolset). A restart is only needed when a plugin gains **new pip
dependencies** — those install into the venv, which no hot path can do.

Two layers, same split as skills:

| Layer | Location | Default |
|---|---|---|
| builtin | `$JAYNET_HOME/plugins/` (ships with the repo) | disabled |
| installed | `$JAYNET_DATA/plugins/` (survives git pulls) | enabled |

An installed plugin with the same name overrides the builtin one.

**Installing** a plugin, two ways:

- **`.jayplugin` pack** — Admin → Studio → Plugins → **Install .jayplugin…**, then hit
  **load now** on its row (no restart).
  Packs are how plugins are shared (export button on every row); they carry
  the whole plugin directory with the same guards as `.jaypack` (5 MB cap,
  zip-slip rejection, no clobber without overwrite, inner `plugin.yaml`
  validated at upload).
- **Manual** — copy or clone the directory into `$JAYNET_DATA/plugins/<name>/`,
  install its declared pip dependencies into the runtime venv, restart once
  (for the deps), enable.

Either way: check the plugin's row afterwards — it shows declared pip
dependencies, a **needs bin:** note for executables some features use
(`requires_bins` — reported, never blocking), and its **readme** (what to
install, what it does). A plugin with an admin UI gets an **open** button
(served admin-gated at `/api/admin/plugins/<name>/ui/`).

**Trust model:** plugins are Python running in JayNet's process with full
trust — there is no sandbox. A `.jayplugin` is executable code, exactly like
cloning a repo and running it. Only install code you audited, and only as
admin.

## Shipped plugins

### graphify — per-project graphs

Wraps the [graphify](https://github.com/Graphify-Labs/graphify) CLI
(Apache-2.0). Maps a project's files into a queryable graph: code
via local tree-sitter AST (no LLM, nothing leaves the box), docs/PDFs via a
semantic pass against the configured LiteLLM alias.

Setup:

```bash
uv pip install --python .venv/bin/python graphifyy
# restart once so the running process picks up the new package,
# then admin → Studio → Plugins → enable graphify (applies live from then on)
```

Then, in any project: the files panel gets a **graph bar** (build / rebuild /
view / report), and the agent gains private `graph.*` tools —
`graph.build`, `graph.status`, `graph.query`, `graph.explain`, `graph.path` —
plus a hint in the project prompt prefix when a graph exists. The graph lives
at `<project>/graphify-out/` and is deleted with the project. File changes
mark it stale; with `auto_rebuild` on, a rebuild starts automatically after
a quiet window (default: off, rebuild via the files panel or `graph.build`).

Config (`plugins.graphify.*` in runtime.yaml / admin → Harness → Runtime):

- `model` — LiteLLM alias for the semantic pass (default `local-specialist`).
  Point it at a cloud alias only if the project's docs may leave the box.
- `token_budget` / `max_concurrency` — semantic-pass chunking, tuned small
  for local models.
- `max_output_tokens` — per-call output cap (default 8192). **The speed
  lever:** the extractor generates up to this cap, so on a dense 27B a full
  cap is ~8 min per doc chunk. Lower it, or point `model` at a faster alias
  (e.g. the MoE brain) for large doc piles.
- `label_communities` — let the LLM name graph communities in the report
  (off by default; costs tokens).
- `auto_rebuild` / `auto_rebuild_delay_s` — debounced auto-rebuild on file
  change (default off / 120 s). Only projects that already HAVE a graph are
  rebuilt (a first build is always a deliberate click — the semantic pass
  is the most expensive thing the plugin does). Errors are not retried
  until the next change.
- `wiki_nodes` — deterministic wiki extractor (default on, free — no LLM):
  the project wiki (`files/wiki/`) becomes one node per page plus
  `references` edges for `[text](page.md)` and `[[Page Name]]` links,
  appended before clustering so wiki pages get communities and appear in
  the report/viz. `graph.seed_kg` carries them into the kg as type `wiki`.

Knowledge-surface bridges (both project-scoped, both surfaces `private`):

- **`graph.seed_kg`** — feeds the project graph into the curated knowledge
  graph: nodes become kg entities named `'<project>/<node>'` (kind as type,
  file/community in attrs, `origin: graphify`), edges become relations with
  their confidence. Asks for confirmation (bulk write), merges on re-seed.
  That's the cross-project "where else do we do X" answer via `kg.query`.
- **`rag.search` excerpt** — a project-bound `rag.search` automatically gets
  a `graph_excerpt` attached: the 1-hop project-graph neighborhood around
  its hits (via the `rag_excerpt` hook; absent plugin → plain chunk hits).
- **Hardening:** extraction rejects symlinks inside the workspace/wiki, and
  CLI queries run with a scrubbed subprocess environment and `--` argument
  separation.

### benchlab — public benchmark tasks as eval cases

Imports tasks from public agent benchmarks and converts them into eval cases
(Admin → Eval → Cases), so you can compare brains — or harness changes — on
standardized tasks instead of only home-grown ones. No pip dependencies;
rootless podman is required for Terminal-Bench 4.1 containers.

Setup: admin → Studio → Plugins → enable benchlab (applies live — no restart; it has
no pip dependencies). Then either
press **open** on its row for the plugin's own admin page (fetch catalog,
import Terminal-Bench 4.1 / BrowseComp / BFCL v4, clean retired TB 1.0 / GAIA
cases, live job status), or drive it from chat:
`bench.fetch` (clones the Terminal-Bench 4.1 Harbor catalog into
`$JAYNET_DATA/benchlab/`), `bench.import` (supports `preview: true`,
`per_category`, and `category_limits` to inspect category counts before writing
`tb-*`/`bc-*`/`bfcl-*` cases into the custom evals layer), `bench.sources`
(what's imported, including any retired legacy cases). The plugin's admin pane
also provides **Clean up installed cases** (previewing unchanged imports before
archiving batches under `custom/evals/.benchlab-archive/` while keeping edited
files/symlinks protected, with hash-verified **Restore** across restarts). The cases show up
in Admin → Eval → Cases and work with suite runs and the Benchmark subtab like
any other case.

- **Terminal-Bench 4.1** ([harbor-framework/terminal-bench](https://github.com/harbor-framework/terminal-bench)
  `@v4.1.0`, Harbor format, Apache-2.0, public — no token, needs rootless podman): each task's
  `environment/Dockerfile` or prebuilt `docker_image` is built/pulled into a
  cached podman image (`tags: [bench, tb, tb-4.1]`), executed with
  `code.run`/`code.execute` running *inside* the container against the real task
  environment, and graded deterministically (`judge: false`) by the task's
  `tests/test.sh` verifier (`/logs/verifier/reward.txt`) — including Harbor's
  separate verifier containers (`tests/Dockerfile` + declared `artifacts`). Tasks requesting GPUs
  are skipped automatically. Multi-service Harbor compose tasks run via
  `podman-compose`. Builds execute upstream Dockerfiles' `RUN` lines at build
  time — rootless podman, user namespaces, but third-party build scripts are
  the trusted-content step, like `git clone && make` anywhere else.
- **BrowseComp** ([OpenAI simple-evals](https://openaipublic.blob.core.windows.net/simple-evals/browse_comp_test_set.csv),
  MIT, public — no token): hard multi-hop web research questions decrypted per
  row via their canary key and graded deterministically by
  `expect.answer_exact_any` (`tags: [bench, browsecomp]`, IDs `bc-0001..`).
  Default import is 25 rows. For isolated web-research runs with canonical CSV
  hash verification and recorded privacy decisions, use **Auto** or **Require verified
  BrowseComp** in Eval → Cases or Benchmark
  ([admin.md → Public research for BrowseComp](admin.md#public-research-for-browsecomp)).
- **BFCL v4** ([ShishirPatil/gorilla](https://github.com/ShishirPatil/gorilla),
  Apache-2.0, no token): the single-turn Python + live categories as
  **stub-tool cases** — the run sees only the row's function schemas as
  recording stubs, graded by deterministic BFCL-style argument matching
  (`expect.tool_calls` against the trace; `judge: off`). Irrelevance rows
  pass when no stub fires. Default import is 15 rows per category
  (8 categories ≈ 120 cases); `bench.import` with `source: bfcl` and a
  `limit`. Skipped: java/JS, multi_turn, web_search/memory,
  format_sensitivity (see the plugin README for why).

Honesty note: these are *JayNet-condition* runs — our sandbox, our tool
surface, our budgets. Terminal-Bench 4.1 runs the real Harbor task
environments and verifiers in containers, close to the official protocol; the
remaining divergences are our tool surface instead of a raw TTY shell and our
per-case wall-clock budgets. Numbers compare your brains and harness variants
against each other and over time; treat cross-leaderboard comparisons as
approximate. Compose and test staging skips symlinks and escaping paths, and
image references are validated.

### h5i — interactive browsing (JayNet Browser / legacy H5i)

With `JAYNET_BROWSER_BIN` set to
[**JayNet Browser**](https://github.com/jspawn/jaynet_browser), the plugin
exposes a browser-only `browser.browse` tool. Use `read` for automatic Rust
Markdown or Chromium extraction, `read` with `return_image=true` for visual
inspection, or `open`, `snapshot`, `navigate` and `close` for a session. Form
actions, scrolling, waits and screenshots use the same owner-scoped session.
The run-end hook closes the default session. See the
[plugin guide](../plugins/h5i/README.md).

#### Legacy H5i 0.5.7 with JAYNET_BROWSER_BIN unset

[h5i](https://github.com/h5i-dev/h5i) is a browser whose engine is also the
HTTP client: the page the agent drives and the traffic it produces are one
auditable session. h5i 0.5 drives Chromium through `agent-browser` and
captures every opened session by default. `browser.browse` covers
open/snapshot/click/type/submit/scroll/waitfor/extract/`structured`
(JSON-LD/OpenGraph/meta — portals publish listings there)/transcript/markdown/
screenshot/requests/audit with domain allowlists. It doubles as the
**authorized security-testing lane**: the optional recon/websec/test lanes
(install with the h5i installer's `--recon`/`--websec`/`--test` flags, or
`h5i plugin install --from <path>`) add three tools over those captured
sessions — all private (captures
carry Authorization headers and cookies in full), all under the session's
own policy (allowlist, rate, budget), and all scoped AUTHORIZED TARGETS
ONLY (a policy denial is a result, not an obstacle; only `confirmed`
endpoints may be reported as existing; no complete PoC — findings cite
message ids):

- **`browser.recon`** — the endpoint ledger: what the target exposes and
  HOW h5i knows (candidate vs confirmed). `extract` (mine already-fetched
  pages, spends no requests), `endpoints`, `known` (robots/sitemap/
  security.txt), `crawl`, `paths` (probe undisclosed paths from a wordlist
  you bring — inline or a workspace file; spends requests, bounded like
  crawl), `triage` (calibrate the not-found baseline — without it nothing
  reaches confirmed), `show`, `export`.
- **`browser.websec`** — the HTTP workbench over the captured traffic:
  `requests`/`show`/`replay` (mutations like `query.id=456`)/
  `diff`/`match`/`sitemap`, plus the request-spending verbs: `experiment`
  (one request many ways from a plan, answers folded into clusters),
  `matrix` (one request under several session identities — authz/IDOR),
  `sequence` (multi-step flow with bindings and expect verdicts),
  `socket` (WebSocket open + frames), `dom` (prototype-pollution/DOM-XSS
  probes; scan drives the proxied browser, node boxes a Node target),
  `grpc` (describe or call with JSON), `import-nuclei` (Nuclei template →
  a browser.test file), and `finding` (record a conclusion with its
  evidence ids).
- **`browser.test`** (h5i-test) — replays portable attack-flow files
  against a target and checks each step with the repository-owned oracles
  in those files (from `.h5i-tests/tests`, from recon/websec output, or a
  converted Nuclei template). The one h5i tool that attacks on its own, so
  it carries `requires_confirmation`.

Chromium (Playwright) stays for PDFs. No pip dependencies; the h5i binary is
the only requirement. Browser session IDs are validated and owner-scoped via
`plugins/h5i/session_id.py` (shared with `on_run_end` cleanup), and subprocess
environments are scrubbed.

### jev — decision-model routing (Open-Jev / jevify)

Wires a decision model into JayNet: typed questions (choice / yes-no /
score) answered with probabilities — one forward pass, no generated text.
No pip dependencies in JayNet; the model server is a sidecar you run
yourself (setup in the plugin's README, shown in admin → Studio → Plugins). Two
local sidecar options, both speaking the same Jev API:

- **[jevify](https://github.com/fidecastro/jevify) (recommended)** — no new
  weights at all: it makes a model you already serve answer typed questions
  from its next-token logprobs and serves the Jev API on its own port. Enable
  the plugin and open its admin UI: select an active (unarchived or slotted) **running local
  preset**, then **Generate/probe & restart**. JayNet verifies the served model
  ID, writes and probes a preset-specific recipe under `DATA/jevify`, and
  restarts only the jevify sidecar — never the model. **Test decision** checks
  the complete path. A manual recipe/`base_url` setup remains available for
  advanced deployments.
- **[Open-Jev](https://github.com/Zefan-Cai/Open-Jev)** — the trained
  checkpoint (LoRA + decision head on Qwen3.5-2B/9B).

- **`jev.decide`** — the brain can ask choice / yes-no / score questions and
  get probabilities instead of guessing JSON.
- **Delegation routing** — when enabled, each incoming request is classified
  into a strength tag from your `models.strengths` registry; a confident
  pick routes the run (same delegate/swap-in note as the keyword router),
  anything else falls back to keywords. Configure via `plugins.jev.*`
  (`route`, `route_threshold`, timeouts); see the plugin README. **Tested as
  a delegation classifier for the "models won't delegate" problem
  (2026-09-22): the idea works** — hosted TypeSafe Jev routed 20 real
  prompts nearly perfectly where keywords miss — **but the open 2B
  checkpoint doesn't** (OOD training data), and cloud-routing every request
  is the wrong privacy default, so it ships disabled. The jevify sidecar is
  managed through the plugin lifecycle (`startup_hooks`/`shutdown_hooks`),
  reading live config and honoring `plugins.jev.enabled`. Numbers and revisit
  conditions: docs/brain-bakeoff.md lesson 5.

### clm — contrastive decision model (CLM-8B)

The jev successor candidate, same System One wire contract:
[CLM](https://github.com/Contrastive-LM/CLM) is a purpose-built contrastive
decision model (state + candidates in, calibrated probabilities out — no
generation, ~30 ms warm on CPU). Stdlib-only client; the sidecar pair
(encoder preset `presets/embed-qwen3-8b-clm.conf` + `clm-serve` venv) is
documented in the plugin README.

- **`clm.decide`** — choice / yes-no / score questions with probabilities.
- **`clm.rank`** — best-of-N ordering (solutions, tool names, next moves).
- **Routing hook** — opt-in like jev's. The 2026-09-27 route bench
  (docs/clm-bakeoff.md) measured 18.9% top-1 on 243 real requests vs
  keyword 13.2% and hosted Jev 73.3% — not routing-trained enough, so the
  hook ships off; the tools stay useful on their own.

### imagegen — local text-to-image (stable-diffusion.cpp)

`image.generate` renders images on your own GPU — no cloud, nothing leaves
the box. One `sd-server` binary plus three model files (DiT GGUF, text
encoder, VAE — Qwen-Image-2.1 tested); setup in the plugin README. VRAM is
handled by design: a generation hibernates the configured slots
(`plugins.imagegen.swap_slots`, a list — the back-compat single `swap_slot`
merges in; default `["specialist"]`), serves the diffusion backend on
loopback, stages the PNG as a user download, and a keep-warm reaper
(default 600 s) restores the slots in reverse stop order (LIFO) so image
batches pay the swap once. A big generation may need the brain's VRAM too
— e.g. `swap_slots: [specialist, brain]`: a hibernated **brain** is then
restored *immediately after the generation POST* (the parent run's next
turn calls it), with a readiness poll (`restore_ready_timeout_s`, default
300 s) before the tool result returns; the other slots still ride the
keep-warm window. The restore is cancel-safe — it runs on `BaseException`,
never leaks a hibernated slot. The documented trade: in-flight work on a
hibernated slot is not waited out (single-user box, same trade as the
delegation hibernation). Every registered image backend is covered by the
JayNet shutdown path — no GPU-resident orphan if the service stops mid
keep-warm. `plugins.imagegen.backend` selects the engine (`sd` by default);
new backends implement the small transport contract in `server.py` and reuse
the same slot/output lifecycle without changing `image.generate`.
`image.generate` carries `gpu_exclusive = True` (serialized against sibling GPU
tools); GPU slot swaps (`swap_slots` non-empty) require admin access, non-admins
have `keep_warm_s` forced to `0`, and invalid/non-finite `keep_warm_s` values
are rejected before any slot hibernation runs.

### omnivoice — local text-to-speech (omnivoice.cpp)

`audio.speak` turns text into a WAV on your own GPU — 600+ languages,
voice design via `instructions` (comma-separated items from a fixed
vocabulary: "male, very low pitch", "female, young adult, whisper" —
free prose is rejected), zero-shot
voice cloning from a reference WAV (`audio.clone` registers it server-side
by name). One `tts-server` binary plus two small GGUFs (~1 GB, Q8_0 —
[OmniVoice](https://huggingface.co/k2-fsa/OmniVoice) via
[omnivoice.cpp](https://github.com/ServeurpersoCom/omnivoice.cpp)); setup
in the plugin README. The server is OpenAI-compatible on loopback, starts
on first call, and a keep-warm reaper (default 600 s) shuts it down when
idle — no slot hibernation needed at this footprint. Cloned voices live in
server RAM: re-register after a backend restart. Cloned voice names are
owner-scoped (each account only sees and uses its own cloned voices), non-admins
have `keep_warm_s` forced to `0`, and both `audio.speak` and `audio.clone`
carry `gpu_exclusive = True`. `TtsServer.release` registers with
`runtime.serving.register_gpu_releaser("omnivoice", ...)` so warm `tts-server`
automatically releases VRAM before `model.use(swap=True)` swaps, in addition to
the JayNet shutdown path like imagegen.

### pageindex — vectorless tree index for long PDFs

Wraps the [pageindex](https://pypi.org/project/pageindex/) pip SDK (MIT):
reasoning-based retrieval without embeddings. `doc.index` builds a
persistent hierarchical tree index of a long PDF with a local model
(section titles, summaries, page ranges — minutes on a long document, paid
ONCE per file), `doc.tree` shows the structure so the brain can find where
an answer lives, and `doc.pages` reads the exact page text. Indexing goes
through the JayNet LiteLLM proxy and the store lives in
`<data>/pageindex/` — nothing leaves the box AS LONG AS
`plugins.pageindex.model` names a LOCAL alias; point it at a cloud alias
and the document text goes there, so the build path carries the core cloud
gate (`confirmation.confirm_cloud_calls` approval, and an outright refusal
when the run holds private tool results and sharing is off). For reports, contracts and
manuals too long to read inline and for repeat questions over the same
document; `doc.extract` and the long-document skill stay right for short
docs. Needs `pip install pageindex` into the venv (one restart for the
dep); setup, scrubbed-env API key injection, and caveats (text-based PDFs only,
no OCR) in the plugin README.

## Writing a plugin

The guided version of this section lives in the `plugin-authoring` skill —
load it (`skill.load("plugin-authoring")`) and the agent will walk the whole
build: scaffold, manifest, tools, hooks, routes, UI, tests, packaging.

A plugin is a directory with a `plugin.yaml` manifest:

```
plugins/graphify/
  plugin.yaml     # name, version, description, requires_jaynet,
                  # dependencies[], requires_bins[]
  tools/          # optional: <ns>/<verb>.py Tool subclasses
  skills/         # optional: <name>/SKILL.md skill layer
  hooks.py        # optional: functions named after runtime.hooks.HOOK_NAMES
  routes.py       # optional: register(app, state) — web route contract
  ui/             # optional: static admin UI (index.html; standalone, no CDN)
  README.md       # optional: rendered in the Plugins subtab
```

```yaml
name: myplugin
version: 0.1.0
description: What it adds, one line.
requires_jaynet: ">=1.1.0"     # only ">=" is evaluated
dependencies: [somepackage]    # pip import names, checked before loading —
                               # missing → "unavailable" (hard gate)
requires_bins: [podman]        # executables features degrade without —
                               # reported in the Plugins subtab, never blocking
```

- **Tools** — loaded like `$JAYNET_DATA/custom` tools: concrete
  `runtime.tool_base.Tool` subclasses, skipped (logged) on error, name
  collisions with existing tools refused. Declare `private = True` whenever
  output derives from user/project data.
- **Skills** — merged into the skill catalog as `origin: "plugin:<name>"`
  (precedence: builtin < plugin < custom).
- **Hooks** — `hooks.py` may define any of `runtime.hooks.HOOK_NAMES`:
  - `augment_project_context(owner, pid, meta, files_root) -> str | None` —
    text appended to the `[Project: …]` prompt prefix (keep it to a line or two)
  - `project_tools(owner, pid, meta, files_root) -> list[str] | None` — tool
    names force-added to the run's frozen auto-selected toolset. The keyword
    selector only sees the message text, so tools the prefix hint advertises
    (see `augment_project_context`) must be declared here or the model sees
    the hint but can't call the tools. Unknown and admin-disabled names are
    dropped; not fired when the caller pinned an explicit tool list.
  - `on_project_delete(owner, pid)` — cleanup after a project was deleted
  - `on_project_file_changed(owner, pid, path, projects_dir)` — fired on web
    file write/delete/rename AND on the agent's own `fs.write`/`fs.edit`
    inside a project-bound run (cheap marking only, never heavy work);
    `projects_dir` is the resolved root, honoring a custom `web.projects_dir`
  - `on_run_end(payload)` — fired once per run at finish on every terminal
    path (ok/error/cancelled/budget), with `payload = {"request_id",
    "status", "owner", "tools": [used tool names], "config": <runtime.yaml dict>}`.
    For per-run cleanup that must not depend on the model remembering (the
    h5i plugin closes the run's browser session here, resolving the binary
    from `JAYNET_BROWSER_BIN` first). The fire runs through
    `asyncio.to_thread`, so a blocking subprocess is allowed — still keep it
    short and best-effort.
  - `rag_excerpt(owner, pid, matches, projects_dir) -> str | None` — fired at
    the end of `rag.search` on a project-bound run; lets a plugin holding
    project-local knowledge (such as `graphify`) attach a compact text excerpt
    under `graph_excerpt`.
  - `route_request(user_message, config) -> str | dict | None` — fired at run
    start via `asyncio.to_thread` (bounded blocking I/O allowed; keep under
    ~500 ms) so a decision-model plugin (`jev`, `clm`) can return a
    `models.strengths` tag or calibrated `{"tag", "confidence", "source"}`
    dict, falling through to keyword routing on `None`.
- **Routes** — `routes.py` with `register(app, s)`, same contract as
  `web/routes_*.py`; registered after core routes, so core always wins.
  Scope per-user data by `s._owner(request)` exactly like core routes do.
  Convention: **plugin admin APIs live under `/api/admin/plugins/<name>/api/`**
  — the auth middleware's `/api/admin` gate then applies automatically, no
  per-route checks. If `register()` appends to `s.startup_hooks` /
  `s.shutdown_hooks` (async callables, the core pattern), they run in the
  lifespan at boot/shutdown AND on hot toggles: startup fires on hot-enable,
  shutdown fires on hot-disable — before anything is unregistered, so
  cleanup can still use the plugin's own routes and tools.
- **Admin UI** — a `ui/` directory (index.html + assets, fully standalone,
  no CDN links) is served admin-gated at `/api/admin/plugins/<name>/ui/` and
  gets an **open** button in the Plugins subtab. The page calls the plugin's
  own admin API; benchlab's `ui/index.html` + `routes.py` are the template,
  including background-job polling for long operations.
- **Packaging** — Admin → Studio → Plugins → **export** produces a `.jayplugin`
  (a `.jaypack` of kind `plugin`: the whole directory under
  `payload/<name>/`, `__pycache__` excluded). Installs via
  Admin → Studio → Plugins → **Install .jayplugin…** or
  `runtime.jaypack.install_pack`; then **load now** on its row (no restart).

Plugin modules are imported **by file path**, not as a package — import
sibling files relative to `__file__` (see `plugins/graphify/tools/graph.py`
for the pattern). One warning that bit us in production: every
`spec_from_file_location` + `exec_module` creates a **fresh module with fresh
module-level state** — if tools/hooks/routes each exec a shared helper file,
you get three independent copies of its globals (the v1.1.0 graphify plugin
split its build-job registry exactly this way). Any shared file must be
loaded once and cached in `sys.modules` under one fixed name, as
`_load_runner()` does. Plugin config lives under `plugins.<name>.*` in
runtime.yaml and reaches tools via `ctx.config["plugins"]["<name>"]`.

Keep hooks fast (they fire on the request path), keep state under the
project dir or `$JAYNET_DATA`, and never import `web/*` from tools or hooks.

Reference implementations: `plugins/graphify/` (manifest, tools, hooks,
routes, skill), `plugins/benchlab/` (tools, routes, admin UI — the
cleaner starting point) and `plugins/h5i/` (a single policy-gated tool —
the minimal skeleton). Tests: `tests/test_plugins.py`,
`tests/test_plugin_hotreload.py`, `tests/test_graphify_plugin.py`.
