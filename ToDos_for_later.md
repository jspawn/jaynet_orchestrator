# To-dos for later

Swept 2026-08-16, 2026-09-30, and 2026-12-01 (shipped items removed: Occamy
W4A8 + W4A8-MTP Saber pack & launcher, `run()` gate extraction, `Tool.admin_only`
tier & completeness sweep, dispatch-mode prompt, h5i hardening, searXNG health
alert, Multi-GPU swap-back, imagegen & omnivoice plugins, BFCL v4, guard
ablation UI, radiance Phase 1). See `docs/releases/`, `docs/admin.md`, and
`CHANGELOG.md` for what landed.

## Open

### Saber upstream sync — deferred 2026-11-28

Review [upstream `1da2766...1df5955`](https://github.com/GGZ14/saber-engine/compare/1da2766...1df5955)
(nine commits) for `/srv/saber-jaynet-dev` when the current model work has a
safe checkpoint. Main value: Inkling TP1 views, its optional 1.3 GB DFlash2
drafter (+12.9% single-stream, +66–79% at 32K context), split-key long-context
attention and faster prefill; also the shared speculative stop-string fix for
correct returned IDs/usage/logprobs and per-request `timings` telemetry. NARI3
is only a Qwen3.8 27B pack option, not a DaisyRose improvement.

Expect nine overlapping files, notably Inkling serving and shared OpenAI
protocol/server code; preserve the local parser, cache telemetry, native
launchers and documented compatibility adjustments. Do not fetch/rebase over
uncommitted work. Rebuild changed kernels through `saber-kbuild --host`, then
run host tests and real GPU acceptance before any preset reassignment.

### Gemini audit 2026-10-14 — deferred items

From `/srv/orch-dev-audits/gemini4_quality_audit_14102026.md` (false positives
already verified and dropped):

- **SSRF DNS-rebinding TOCTOU [M]** — `ssrf_refusal`
  (`tools/web/search_fetch.py`) resolves and validates, then httpx
  re-resolves at connect time; a TTL=0 attacker domain can flip to a
  private IP in between. Real fix: pin the validated IP via a custom
  httpx transport (SNI through httpcore's `sni_hostname` extension) or
  dial the IP with Host/SNI set.
- **`subprocess.run(..., timeout=)` orphan sweep [L]** — a timed-out
  `subprocess.run` kills only the immediate child; grandchildren can hold
  pipes open. Real call sites (`runtime/serving.py`, `runtime/podman.py`,
  `plugins/h5i/hooks.py`, `plugins/benchlab/importer.py`) are short-lived
  one-shot commands — standardize on `runtime.proc.run_tree_safe` when next
  touching them.
- **Big refactors (not bugs, deferred):** thread-local SQLite connection
  caching, `asyncio.to_thread` for blocking admin-route calls, and
  screenshots to Git LFS.

### Persistent semantic repo map (idea, from J-Space SV1)

A per-project `repo-map.json` (summary/areas/facts-with-evidence/dependencies/
tests/unknowns) that is **freshness-checked** via content hashes so drift
against the tree is detected before delivery. Our REPO MAP orientation spawn
is one-shot; nothing persists or detects drift. Candidate shape: project-level
artifact + a drift check (pre-turn or final guard nudge when stale).

### Incremental code & quality backlog

From the 2026-09-23 and 2026-10-05 audits (remaining open items):

- **Decision log (`docs/decisions/`) [M, incremental]** — continue moving
  inline `"live:"` / `"audit #…"` rationale comments into short decision
  records with `# why: D-NNNN` links when touching a file.
- **Config single source of truth [M]** — generate `config-help.yaml` from
  pydantic `Field` descriptions; extend `runtime/config_schema.py` past its
  12 validated sections into `tools/*` and delete hand coercions as sections
  get typed.
- **Hotspot splits [M]** — `SpecialistDelegate.execute` →
  route/prepare/run/verify/review/envelope; `eval_runner.run_case`;
  `eval_cases.validate_case_dict` → pydantic model; `BrowserWebsec._argv` →
  table-driven.
- **Web layer [L, opportunistic]** — convert `routes_*.py` `register()`
  closures to `APIRouter` + `Depends`; typed `AppState` dataclass instead of
  the `SimpleNamespace`.
- **Frontend split [M–L]** — split `web/static/admin.js` (~4,200 lines) into
  one ES module per admin tab and `app.js` (~3,000 lines) into
  stream/rendering/composer/panels.
- **Release-note hygiene [S]** — fold older per-patch `docs/releases/` files
  into per-minor rollups when convenient.
- **Ruff & mypy debt [incremental]** — shrink `tests/mypy-baseline.txt` and
  `tests/ruff-hygiene-baseline.txt` (`B904` raises without `from`, `S110`
  try/except/pass, `ASYNC240` blocking `Path` calls in async).
- **`verify_arm` guard tuning** — trace-dig the 4 interfering runs from the
  2026-10-08 guard ablation (`docs/brain-bakeoff.md`) and re-run monthly
  `guards_off` ablations.

### Prompt optimization — Batch 3 situational injections

Batches 1–2 and the Batch 3 diet half shipped. Still open: splitting
situational directives (pinned-sources, high-stakes vote, …) into just-in-time
injections that fire only when relevant — needs the injection path verified
per brain chat template (strict leading-system templates raise on mid-history
system notes).

### Compaction keep/drop via decision model

`plugins/jev/` and `plugins/clm/` shipped (keyword routing + loop-guard
auto-delegate remain default). Remaining open idea: use a local decision model
to score keep/drop per segment during `runtime/compact.py` compaction (needs
a compaction hook point and real-segment validation first).

### Sleep-aware slot lifecycle (llama.cpp / vLLM)

Decision (2026-10-13): stay with JayNet's process manager (not llama.cpp's
built-in router mode), since the process manager owns per-GPU pinning,
measured-VRAM eviction, swap-back, and non-llama backends. Worth evaluating
later: **sleep mode** (`--sleep-idle-seconds` on llama.cpp, sleep/wake on
vLLM) so a slept model releases VRAM without full teardown. Open questions:
ROCm power behavior while slept, CPU RAM headroom for parked weights, and
modeling a `"loaded but slept = VRAM-free"` state in the fit-aware scheduler.

### Procedure library — domain mining

Core procedure format, autoload, checkpoints, distillation miner
(`runtime/procedure_miner.py`), and `.jaypack` shape annotations all shipped.
Remaining value: mine per-domain procedures from real eval clusters with
pass+fail history.

### Plugin follow-ups

Core plugin system, hot-reload, `.jayplugin` packs, `ui/` panes, auto-rebuild,
wiki nodes, `graph.seed_kg`, and `rag_excerpt` all shipped. Still open:

- Shared catalog/registry of community `.jayplugin` packs.
- Cross-project questions via `graphify merge-graphs`.
- Include project graph in `.jaypack` export/import.
- Saved-chat decisions as graph nodes (JayNet-specific graphify extractor).

### Docling plugin (layout-heavy documents)

The light lane (`doc.extract`: pypdf + openpyxl + stdlib docx, `rag.index`
auto-convert) covers text PDFs without pulling torch into core. Revisit as an
optional **plugin** (`doc.convert` in its own venv or devbox container,
hooking `rag.index`) when scanned or table-heavy PDFs outgrow the `pdf`
skill's OCR path.

### RLM follow-ups

Native mediated `llm_query` / `llm_query_batched` (`runtime/subcall.py`) and
`context.stage` shipped. Remaining ideas:

- Benchmark-tab A/B: same brain ± `long-document` skill on
  `rlm-log-aggregate`.
- Test a post-trained RLM model preset against stock brains on decomposition
  cases.

### Finetuning the brain for JayNet (LoRA, eval-harness-measured)

`trace.db` + `eval.db` provide graded trajectories and pass/fail DPO pair
seeds. Caveats: teacher-revised failures are needed for behaviors the brain
can't yet produce; exclude eval-case content to prevent contamination; render
in the exact serving chat template; exclude private-tainted runs. Pipeline:

1. `scripts/finetune_export.py`: `trace.db` + `eval.db` → chat-template JSONL
   (SFT gold, DPO pass/fail pairs, teacher-revised failures).
2. Train LoRA and serve via `--lora`.
3. A/B `brain-base` vs `brain-lora-v1` in the Benchmark tab; promote only if
   persistent failure classes move.

### GitHub Releases

Release notes live in `docs/releases/v<version>.md` per tag; creating the
GitHub Release entries on the web UI (or via `gh release create`) remains a
manual step.

### Benchmark adoption — follow-ups (`benchlab` plugin)

Terminal-Bench (lite + full podman), GAIA Level-1, and BFCL v4 shipped. What
a v2 could add:

- **SWE-bench Verified subset** (per-repo podman environments).
- **τ-bench** (user-simulator protocol).
- **TB/GAIA cross-brain summary table** (modern Saber/v1.57+ counterpart to
  the historical `docs/brain-bakeoff.md`).

### Project execution profiles (opt-in per-project containers)

Extend eval's battle-tested container routing (`tools_patch` + `work_root`
bind-mount + air-gapped `--network none` on taint) to opt-in per-project
containers (`execution: {image | packages, network, compose}`) that stay warm
across runs for dependency-conflicting or compose-backed projects (never
default; host model servers stay outside containers).

### Managed vLLM / non-llama Layer 2 remainders

Backend-typed presets (`llama`, `vllm`, `radiance`, `saber`) shipped via
`runtime/launch_argv.py`. Remaining polish for vLLM/CUDA hosts:

- Pluggable Prometheus metrics (`vllm:*` → internal stats shape in
  `web/server.py`).
- `nvidia-smi` headroom path in `tools/gpu/status.py` (currently rocm-smi).
- HF safetensors download support in `runtime/hf_pull.py` (currently GGUF +
  radiance `.rad`/`.recipe`).
- Backend-aware `local_concurrency` defaults (vLLM batches continuously).

### Android app (chat client with voice input)

Native Kotlin/Compose scaffold lives in `/srv/android-dev/` (server side done:
`/api/voice` `voice:false` chat mode, `/api/stt`, `jn_…` tokens, `/api/v1`
SSE streaming). Remaining: first Android Studio compile/device run, barge-in,
conversation history browser, attachments, media playback.

### JayNet as a pip package (`pip install jaynet-orchestrator`)

Add `pyproject.toml` with `jaynet setup` / `jaynet serve` entry points, ship
`web/static/`, `config/`, `skills/`, `prompts/`, `presets/` via
`importlib.resources` (audit remaining repo-relative reads), and discover
pip-installed plugins via entry points. Systemd units, nginx examples, and
inference binaries stay outside pip.

### LiteLLM split: locals direct, cloud via Bifrost

If the LiteLLM proxy hop or cache/fallback footguns cost another debugging
session: route local brain/specialist/embed/rerank directly to their ports
and evaluate **Bifrost** (Go, Apache-2.0, single binary) as a cloud-only
gateway replacing LiteLLM's Python venv.

## Parked (revisit only if …)

### ADRs + design-discipline skills

`docs/adr/NNNN-*.md` decision records and `codebase-design` /
`domain-modeling` / `grill-with-docs` skills — adopt only if `CONTEXT.md`
drifts.

### Browser auto-speak `/api/tts` toggle

STT is in core (`whisper.cpp` helper slot + composer mic button) and agent TTS
is shipped as the `omnivoice` plugin (`audio.speak` / `audio.clone`). A
dedicated browser `/api/tts` auto-speak toggle on every assistant reply
remains parked (earlier piper/Orpheus experiments live in pre-squash git
history if ever revisited).

### Windows bundle (PyInstaller .exe)

WSL2 already runs the full Linux stack with CUDA passthrough. A standalone
"Windows lite" bundle (PyInstaller + prebuilt `llama-server.exe`,
confirmation-only code execution without firejail/podman) is feasible if user
demand appears; full Linux parity is not worth it.

### Small-brain context/thinking tuning (brain-dependent)

Current defaults (`262k` context, uncapped reasoning budget) are sized for
30B+ MoE/27B brains. Revisit 4B-class tuning (~32k ctx, tighter thinking cap)
only when running a small brain.

### REA reverse-engineering toolkit

[morluto/rea](https://github.com/morluto/rea) (Ghidra/radare/jadx/binwalk
MCP server): register as an external MCP server in Admin → Harness → MCP plus
a short trigger skill if a binary-reversing workflow actually comes up; do not
bundle into core.
