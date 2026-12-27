# Recommended models

*Operators — recommended license-clean models per role, and how to adopt running servers.*

Models JayNet's docs and scripts point at. Two rules for this list: the
license must permit redistribution and commercial use (so I *could* ship or
mirror weights alongside the project), and an official or well-maintained
GGUF must exist on HuggingFace. Verify the license in the model repo before
mirroring anything — licenses occasionally change between revisions.

When you create a preset from a HuggingFace download, the suggestion
pre-fills **strength tags from priors** (`tools/model/priors.py`) — family-
level hints distilled from public benchmark standings. Treat them as a
starting point: the measured truth is the strength matrix in
Admin → Eval → Benchmark (see `docs/admin.md`).

## The default model set (ships as the preset seed)

What a fresh full install is configured for out of the box — code fallbacks
and shipped presets point here (`quickstart.sh` grabs the smaller Qwen3-1.7B
instead: it is the CPU try-out). All Apache-2.0, all
with official GGUFs, downloadable via `scripts/pull-model`:

| Role | Model | Wired as | Port | Runs on |
|---|---|---|---|---|
| brain | **Qwen3-4B** (`Qwen/Qwen3-4B-GGUF`) | LiteLLM alias `local-orchestrator` | 8090 | CPU or any 8 GB GPU |
| brain-moe *(example)* | **Qwen3-30B-A3B-Instruct-2507** | same brain slot, swap-in | 8090 | one 24 GB GPU |
| specialist *(example)* | **Qwen2.5-Coder-32B-Instruct** (dense) | LiteLLM alias `local-specialist` | 8080 | one 24 GB GPU |
| embed | **Qwen3-Embedding-0.6B** | direct `embed_url` (`:8095/v1/embeddings`) | 8095 | CPU |
| rerank | **Qwen3-Reranker-0.6B** | direct `rerank_url` (`:8096/v1/rerank`) | 8096 | CPU |

The two *(example)* presets ship without model files — they are the
teaching pair for the classic two-GPU layout: a **MoE brain** (30B total but
only ~3B active per token → small-model speed, big-model knowledge, ideal
for the always-on orchestrator) and a **dense specialist** (every token uses
all 32B → slower but stronger per token, ideal for code delegation). Pull
the GGUFs, then swap them in with `model.use` or admin → Models → Presets →
boot model slots. Their `.conf` files in `presets/` explain every knob.

Preset lifecycle note: after a download — and again after editing a
preset's `CTX_SIZE`, GPU pinning or launch binary — run
`model.measure(preset="<name>")`
once. It records the preset's real per-card VRAM + RAM footprint into the
catalog, and the scheduler then packs models by measured fit instead of
the `vram_gib` hand estimate (an edited ctx, re-pin or binary switch
stales the record until you re-measure). This covers vllm and radiance
presets too: the RAM reading sums the server process *tree* (their
engine-core/worker children hold the bulk of host RAM), and a current
measured `ram_gib` gates co-tenancy for GPU-pinned presets, not only CPU
ones. The Presets table's VRAM column shows which number
the scheduler sees: `✓` measured, `~` stale, `?` estimate, `—` unknown.
Details:
[llama-ops.md → Measured scheduling](llama-ops.md#measured-scheduling-modelmeasure).

Harness profile (per-model overrides): a preset can carry a JSON `profile`
(Admin → Models → Presets → *harness profile*) for harness behavior that is
otherwise global or hardcoded — `think_strip` (`qwen3` | `gemma4` | `both` |
`none`: which chain-of-thought markup the harness strips/splits),
`reasoning_budget_tokens` (per-model thinking cap, `0` disables),
`compaction`, `anchor`, `sampling` (the preset's own sampler pins),
`role_temperature` (per-tag, for children delegated to this model),
`system_first` (strict leading-system template ordering), and
`tool_selection` (per-model tool selection overrides).
Precedence is always *run overrides > preset profile > global config >
built-in default* — an empty profile changes nothing, and edits hot-apply
without a restart.

A preset can also have a **versioned brain overlay** for accepted eval lessons:
prompt additions, per-skill additions, tool descriptions and whitelisted
behavioral config. Unlike the hand-edited profile, these snapshots are created
only through Admin → Eval → Proposals, retain proposal/experiment provenance,
and support copy-on-rollback. Resolution follows the active slot, so two presets
sharing `local-orchestrator` never inherit each other's lessons.

## Routing priority and fallback

[Quality comes first](architecture.md#quality-first-routing). Put your preferred
model above other holders of the same strength even when it needs every GPU.
For example, if the best coding preset is stopped and a lower-ranked coder is
already running, `specialist.delegate` tries the preferred coder first.
A successful swap leaves catalog order and boot assignments intact.

Admin → Models → Presets is one drag/drop priority list (top = 1) containing
both **local presets** (including adopted LAN servers) and **cloud models**
(tagged with strengths in Admin → Models → Cloud). A strength request tries
exact-tag holders in list order, then `allround` holders. Sequential
delegation falls back to the eligible assigned brain, or the first eligible
`local-orchestrator` preset when that assignment is unavailable. In **Local
only** chats (the default), cloud rows are skipped cleanly; in **All models**
chats, enabled cloud models with their API key set participate in exact priority
order (and if an auto-routed cloud specialist is declined or unavailable,
delegation falls through to the next local route). Untagged, disabled, or
missing-key cloud entries never enter automatic routing. Boot model slots are
independent: reordering changes routing, not which presets start.

Delegation retries failed loads and generation probes down the same chain.
Request failover uses only allowlisted, payload-compatible presets whose live
identity was verified, so a stopped alternative sharing a busy port can never
silently substitute for its occupant. When several presets share one public
alias, routing uses exact `local-preset-<name>` primary and fallback
deployments, including that preset's profile and capabilities.
Backend/thinking capability, think-strip
family and vision support must match; incompatible candidates fail closed.
Order is installation-local and is not exported
in `.jaypack` files. Cloud-provider fallback lists remain configured
separately under **Cloud models**.


## Quick start / CPU-small (brain, one-model installs)

| Model | Size (Q4) | License | Why |
|---|---|---|---|
| **Qwen3-1.7B** | ~1.3 GB | Apache-2.0 | **Quickstart default**: fast on CPU, same family/template as the 4B, tool calling intact (`Qwen/Qwen3-1.7B-GGUF`) |
| **Qwen3-4B** (Instruct-2507) | ~2.5 GB | Apache-2.0 | Stronger still-small brain; the preset-seed default for full installs, thinking toggle (`Qwen/Qwen3-4B-GGUF`) |
| Phi-4-mini-instruct | ~2.5 GB | MIT | Microsoft's small reasoner; MIT is the cleanest license in class |
| SmolLM3-3B | ~2 GB | Apache-2.0 | HuggingFace's own, fully open (weights + data + recipe) |
| DeepSeek-R1-Distill-Qwen-7B | ~4.5 GB | MIT | When you want visible reasoning on modest hardware |

Avoid as shipped defaults (restrictive licenses, fine for personal use):
Llama-* (Meta Community License), Gemma-* (Gemma Terms), Mistral Ministral
(MRL, non-commercial). Mistral-7B (Apache-2.0) is the exception in that
family.

## Full setup (GPU brain / specialist)

Any model you like — presets are per-host. License-clean defaults if you
mirror or redistribute:

- **Brain (MoE):** Qwen3-30B-A3B-Instruct-2507 — Apache-2.0 (the shipped
  `brain-moe` example preset)
- **Specialist (dense, coding):** Qwen2.5-Coder-32B-Instruct — Apache-2.0
  (the shipped `specialist` example preset)
- **Specialist (reasoning):** DeepSeek-R1-Distill-Qwen-32B — MIT

## Hybrid & full-cloud deployments

JayNet does not require a dual-GPU workstation. Because cloud models share the
same LiteLLM proxy, strength-tag registry, and drag/drop priority list as local
presets, you can scale smoothly across hardware budgets:

- **100% Local only:** default on every new/reopened chat (`Alt+M` = **Local
  only**). Zero cloud calls; adopted LAN servers count as local.
- **Hybrid (small local brain + cloud specialists):** run a light CPU or
  single-GPU brain locally, tag cloud models in **Admin → Models → Cloud**
  (e.g. `coding`, `research`), rank them in **Presets**, and flip a chat to
  **All models** when you want cloud muscle with zero local VRAM overhead.
- **Full cloud:** pick a configured cloud alias as the brain via `/imp <alias>`
  or the sidebar **Brain** selector under **All models**, keeping the full local
  harness, tools, sandboxes, memory, taint tracking, and approval gates.

## Embed + rerank (RAG tools)

| Role | Model | License |
|---|---|---|
| embed | Qwen3-Embedding-0.6B / -4B | Apache-2.0 |
| embed (alt) | bge-m3 | MIT |
| rerank | Qwen3-Reranker-0.6B | Apache-2.0 |
| rerank (alt) | bge-reranker-v2-m3 | MIT |

All four run fine on CPU as GGUF — matching JayNet's "embed/rerank stay off
the GPU" posture.

<a name="vision-stt-helpers"></a>
## Vision + speech-to-text helpers

Two more optional CPU slots (Admin → Models → Presets → boot model slots), both
shipping **empty** — nothing is downloaded, launched or shown until you
assign a preset:

- **vision** — a small multimodal model served by llama-server with
  `--mmproj` (the shipped dummy preset: Qwen2.5-VL-3B-Instruct Q8 on
  :8098). Assigning it renders the `local-vision` LiteLLM alias, and
  `llm.call images=[...]` routes there by default — image understanding
  without a cloud call. The `image` skill documents the triage route: start
  with general vision (`vision`), optionally crop/zoom dense regions, and
  delegate to specialist GPU vision strengths (`screenshot-vision`,
  `ocr-vision`, `photo-vision`) when configured, with tesseract OCR as
  fallback.
- **stt** — a whisper.cpp `whisper-server` (dummy preset: large-v3-turbo
  on :8099). The preset sets `WHISPER=on`, which makes the launcher skip
  every llama flag and start the whisper binary from the preset's binary
  registry entry instead. It backs the agent's `audio.transcribe` tool
  and the chat composer's **mic button** — the button only appears while
  the whisper server is actually reachable, records in the browser and
  drops the transcript into the prompt.

Both are meant for spare CPU cores, not the GPU: a 3B vision model and
whisper-turbo transcribe a voice note in seconds without touching VRAM.

<a name="adopt-existing-server"></a>
## Adopting a server that's already running (vLLM / Ollama / …)

JayNet launches llama.cpp itself, but any OpenAI-compatible server you already
have running can be adopted as a **remote preset** (admin → Models → Presets → edit →
"remote"): JayNet health-probes it, routes slots/aliases to it through the
proxy, and never launches or stops anything off-box.

- **Endpoint**: a bare host (`192.168.1.50`, port from the preset's port
  field) or a full URL (`http://vllm-box:8000`, `http://ollama-box:11434`,
  `https://models.example.com` — scheme default ports work too).
- **Backend**: `llama` (default), `vllm`, `ollama`, `openai`. Anything but
  llama loses the llama-only extras (jinja thinking switch, llamacpp
  metrics) unless you opt in under **capabilities**:
- **Capabilities**: `vision` / `thinking` overrides. Auto = llama defaults
  (thinking switch on, vision off). For a vision-capable vLLM server set
  vision on; for an Ollama model whose template honors `enable_thinking`
  set thinking on.
- **served_id** must match an id the server reports on `/v1/models`
  (multi-model servers like Ollama list several — the preset matches its own
  id among them; e.g. Ollama's `qwen3:4b`).

Ollama quick example: preset `remote_host: http://ollama-box:11434`,
`backend: ollama`, `served_id: qwen3:4b`, assign it to a slot — done.

vLLM is the same story with a built-in source build path:
`scripts/build_tools.sh vllm rocm` builds it for AMD RDNA4 (best suited for
overlap-heavy continuous batching rather than single-stream hot-swapping).

radiance (codeberg.org/StillDeadcode/radiance, C++/HIP for RDNA4) likewise:
`scripts/build_tools.sh radiance rocm` builds it, its `.rad` containers
(e.g. Qwen3.8-27B MXFP4 with a DFlash2 drafter) download from HF, and the
running server adopts as a remote preset — `--api-key` plus the preset's
**api key env** field covers keyed serving.

Vision on radiance needs no launch flag: a container that carries a vision
tower serves images out of the box (`--mm-max-patches` defaults to `auto`;
`0` would force text-only). What matters on the JayNet side is the preset's
**caps.vision** (Admin → Models → Presets → edit) — image blocks are gated
per run: the brain follows its own preset, and spawned children (delegate,
agent.spawn, chains) follow the caps of the preset serving their target
slot. Set `vision: true` only for containers that actually carry a tower —
a wrong `true` makes the server hard-error on the first image, and LiteLLM
would silently fall back to another model mid-run.

Strata (github.com/Niko1221/Strata) is a third, more experimental
ROCm-only build target: `scripts/build_tools.sh strata rocm` builds the
Strata HIP engine for Qwen3.8-Flash-Next (125B MoE — the GPU holds the
hot experts, RAM/SSD the rest). The engine speaks an internal token
protocol; the OpenAI-compatible layer and the ~60-70 GB model pack come
from upstream's own setup, so this target is a build convenience, not
(yet) something JayNet launches or adopts directly.

Security note: adopted endpoints are plain LAN HTTP unless you put TLS in
front — JayNet sends chat content there, so keep them on your network.

Keyed servers: if the endpoint requires an API key, set the preset's
**api key env** field (admin → Models → Presets → edit → remote) to the NAME of an
env var — e.g. `ATTIC_BOX_KEY` — and put the key itself in the env file
(`~/.config/jaynet.env`: `ATTIC_BOX_KEY=sk-…`). The key never enters the
preset DB or litellm.yaml (the proxy resolves `os.environ/…`); probes send
it as a Bearer header. A keyed endpoint without a configured env var is
reported as "authentication required" by `model.use`/`model.list`; a wrong
key shows as "API key rejected".

<a name="backend-typed-presets"></a>
## Backend-typed presets (llama / vLLM / radiance / Saber)

JayNet can also **launch** non-llama engines itself. Every binary in the
registry (Admin → Models → Servers → Binaries) has a **type** — `llama`
(default), `vllm`, `radiance` or `saber` — and a preset's binary picks its
launch backend: llama argv is assembled by `scripts/start-model.sh` as always;
the other types hand off to `runtime/launch_argv.py`.

The preset's `.conf` stays one canonical KEY=VALUE set for every backend, so
**switching a preset's binary to another type IS the translation**: shared
keys keep their values both ways, keys the new engine doesn't understand
stay in the conf, inert (the launcher warns about each at start), and the
editor shows an inert-keys note until you switch back.

| conf key | llama | vllm | radiance | Saber |
|---|---|---|---|---|
| `MODEL_PATH` | `--model` | `serve <model>` | `--model` | target pack directory (`OCCAMY_W4A8_PACK` for Occamy W4A8) |
| `MTP_MODEL` | separate draft GGUF | dropped | dropped | DFlash2 pack dir, Occamy BF16 `.safetensors`, or W4A8 MTP pack dir |
| `SPEC_DRAFT_N_MAX` | `--spec-draft-n-max` | dropped | dropped | `SPEC_DEPTH` (Occamy MTP) |
| `CTX_SIZE` | `--ctx-size` | `--max-model-len` | `--max-model-len` | `MAX_CTX` |
| device `0,1` | env + `--split-mode` | env + `--tensor-parallel-size N` | env + `--tp N` | `HIP_DEVICES` + TP=2 |
| device `0` | one card | one card | one card | `DEVICE` + TP=1 |
| `KV_CACHE_DTYPE` | — (uses `CACHE_TYPE_K/V`) | `--kv-cache-dtype` | `--kv-cache-dtype` | dropped |
| `GPU_MEM_UTIL` | — | `--gpu-memory-utilization` | dropped | dropped |
| `MAX_NUM_SEQS` | — | `--max-num-seqs` | `--max-num-seqs` | `MAX_SEQS` (27B/Inkling/DaisyRose) or `MAX_REQUESTS` (Occamy) |
| `TOOLS_TEMPLATE` | `--chat-template-file` | `--chat-template` | dropped | dropped (launcher/pack owns it) |
| `SABER_MODEL` / `SABER_REPO` / `SABER_BIN` | — | — | — | family dispatch, checkout path, binary override |
| `EXTRA_ARGS` | appended | appended | appended | appended |
| other llama-only keys | honored | dropped + warned | dropped + warned | dropped + warned |

All non-llama engines are GPU-only: a preset with an empty device refuses
with a clear error. In `--preset` file mode a conf can pin its backend with
`SERVER=vllm|radiance|saber`. The editor's structured form switches its field
set with the binary dropdown; nothing is rewritten or lost.

### Saber on R9700

The companion inference fork is [**Saber JayNet**](https://github.com/jspawn/saber-jaynet)
(unified local checkout `/srv/saber-jaynet-dev`, branch `jaynet-integration`).
Every Saber preset sets `SABER_REPO` there; model packs
and checkpoints stay under `/srv/models/saber-models` or their documented
legacy paths. `scripts/saber-serve.sh` raises `ulimit -Sn 65536` (needed by
multi-shard checkpoints such as Flash-Next's 131-shard pack), dispatches each
`SABER_MODEL` to that checkout's own native foreground launcher, and translates
JayNet's stop SIGTERM into a process-group SIGINT. All native servers bind
loopback by default.

| Family | `SABER_MODEL` | Unified launcher | Notes |
|---|---|---|---|
| Qwen3.8 27B / Dense 27B FITQ | unset/`27b` | `tools/serve_27b_native.sh` | TP1 and TP2 pack layouts are separate; set `SABER_DENSE_FITQ=1` (with empty `MTP_MODEL`) for native `gfx1201` target-only dense 27B FITQ checkpoints (e.g. Hemmingway 1.5) |
| Qwen4 35B-A3B | `qwen4` | `tools/serve_qwen4_native.sh` | Auto-detects upstream native FITQ v1.0.3 / EXL3 (`TP=2` or 1-GPU `TP=1`, 1M ctx, anchored D-Flash 2 `t6`, native vision) or legacy TP2 MACaQ/MXFP4 W4A8 + PLE + DFlash2 (`--moe-topk 16 --moe-eq4`) |
| NemoChonk-Nano-95B | `nemochonk` | `tools/serve_nemochonk_native.sh` | Native single-process dual-GPU FITQ EP=2/TP=2 (`nemochonk-serve`, 131K ctx, text-only, `MAX_NUM_SEQS=1`) |
| Flash-Next | `flashnext` | `tools/serve_flashnext_native.sh` | TP2, MACaQ int4 trunk8 pack (`Launch80/Qwen3.8-Flash-Next-MACaQ-SABER`), optional `--fn-loop-adapter` (`T=2` recurrent depth) |
| Inkling 2 Mini | `inkling` | `tools/serve_inkling_native.sh` | TP2, text-only with reasoning/tool parsers; 256K/one sequence |
| DaisyRose | `daisyrose` | `tools/serve_daisyrose_native.sh` | TP2 MACaQ W4A8 + DFlash2, 262K context |
| Ripple-65B | `ripple` | `tools/ripple_serve_native.sh` | TP2 with its FP8 DFlash2 pack |
| Kolibri-1 | `kolibri` | `tools/kolibri_serve_native.sh` | TP2, one request at a time |
| Occamy | `occamy` | `tools/serve_occamy_native.sh` | TP2 MXFP4 W4A8 + W4A8-MTP drafter (HIP Graph, 262K ctx); legacy FP8 path kept for compatibility |

The `scripts/saber-*-native.sh` files are compatibility wrappers to these
launchers. Register `scripts/saber-serve.sh` as binary type `saber` with an
empty device env. The container runtime remains only as an explicit
`SABER_RUNTIME=container` fallback.

Qwen3.8 27B uses `specialist-qwen3.8-27b-saber-tp1.conf` or
`specialist-qwen3.8-27b-saber-tp2.conf`. TP1 assets currently live under
`saber-models/saber-packs`; TP2 needs its own two-rank target and DFlash2
packs. Flash-Next uses `specialist-qwen3.8-flashnext-saber-tp2.conf` (migrated to the
MACaQ int4 trunk8 pack `qwen38-flashnext-macaq-tp2-trunk8`, ~2× lower KL vs
MXFP4); keep the checkpoint at the absolute path recorded in its pack manifest
and PLE index, and use `profile.system_first: true` for its strict template.

DaisyRose uses `brain-daisyrose-27b-saber-tp2.conf`, the compatibility
template `tools/templates/daisyrose_trailing_system.jinja`,
`profile.system_first: false`, and automatic tool selection with a fixed
toolset per run. The locally calibrated MACaQ W4A8 target-only variant is
registered as `brain-daisyrose-27b-saber-w4a8-tp2` without a slot assignment;
its repository reference is `brain-daisyrose-27b-saber-w4a8-tp2.conf`. It passed
basic/streaming, reasoning, automatic tool/history, cache-telemetry and shutdown
probes. The W4A8/DFlash configuration scored 1,286/1,319 on full GSM8K (8-shot
CoT, greedy `xhigh` reasoning) and passed all six exact-length 32K/120K needle
probes. Forced single-function tool choice still needs isolation. Ripple uses
`specialist-ripple-65b-saber-tp2.conf`, the same
trailing-system profile, 128K context, and deterministic reference sampling.
Kolibri uses the brain/specialist Kolibri presets, trailing-system profile,
`MAX_ROWS=256`, and the official sampling defaults. Inkling 2 Mini uses
`specialist-inkling-2-mini-saber-tp2.conf`, a self-contained pack, loopback,
256K context and one sequence. Allocation and a real 140,047-token request
passed at that setting; rank 0 used 25.54 GiB and rank 1 used 18.61 GiB with
the drafter. Inkling reasoning and tool-call parsing support tool-driven
delegation and separate `reasoning` output. The 256K preset enables one prefix
node and disables the drafter to fit it; this configuration uses 22.77 GiB per
rank. Non-streaming and streaming tools, tool-result follow-up, separated
reasoning and clean shutdown passed. Cached prompt tokens appear under
`usage` → `prompt_tokens_details` → `cached_tokens`; the cached probe reported 194
tokens with exact output parity. Its advertised 1M model context is not a
validated serving limit.

Occamy's primary preset is `brain-occamy-w4a8-saber-tp2.conf`: a self-contained
MXFP4 W4A8 TP2 pack (`OCCAMY_W4A8_PACK`, ~18 GiB across two consecutive GPUs)
paired with a directory-based W4A8 MTP drafter (`MTP_MODEL` +
`SPEC_DRAFT_N_MAX=2`), HIP-Graph capture for verify and draft passes, 262K
context, and a strict leading-system template (~252–260 tok/s greedy code,
~199 tok/s sampled chat, 3,396 tok/s prefill on dual R9700s). The older
`brain-occamy-fp8-saber-tp2.conf` (official FP8 routed experts + BF16
dense/shared packs) remains as a compatibility reference.

Qwen4-35B-A3B supports both the preferred upstream native FITQ v1.0.3 +
anchored D-Flash 2 `t6` presets (`brain-qwen4-35b-a3b-fitq-saber-tp2.conf` and
1-GPU `brain-qwen4-35b-a3b-fitq-saber-tp1.conf`) and the legacy JayNet TP2
W4A8 presets (`brain-qwen4-35b-a3b-macaq-saber-tp2.conf` and
`brain-qwen4-35b-a3b-w4a8-saber-tp2.conf` with `--moe-topk 16 --moe-eq4`).
NemoChonk-Nano-95B (`SABER_MODEL=nemochonk`, presets
`brain-nemochonk-nano-95b-fitq-saber-tp2.conf` and
`specialist-nemochonk-nano-95b-fitq-saber-tp2.conf`) runs native single-process
EP=2/TP=2 FITQ via `nemochonk-serve` (~26 GiB/card at 131K context). Target-only
dense 27B FITQ checkpoints (such as `brain-hemmingway-15-fitq-saber-tp2.conf`
and `specialist-hemmingway-15-fitq-saber-tp2.conf`) opt into the native
`gfx1201` FITQ GPU decoder via `SABER_DENSE_FITQ=1` with empty `MTP_MODEL`.
Looped Flash-Next (`specialist-qwen3.8-flashnext-loop-saber-tp2.conf`) passes
`--fn-loop-adapter` on top of the Flash-Next MACaQ trunk8 pack for `T=2`
recurrent-depth execution.

Prebuilt, self-contained Apache-2.0 Saber packs for dual-R9700 hosts (target +
bundled drafter) are published on Hugging Face under
[`jaynet-orch`](https://huggingface.co/jaynet-orch):
[`jaynet-orch/Qwen4-35B-A3B-MXFP4-W4A8-SABER`](https://huggingface.co/jaynet-orch/Qwen4-35B-A3B-MXFP4-W4A8-SABER)
and
[`jaynet-orch/Occamy-1.0-MXFP4-W4A8-SABER`](https://huggingface.co/jaynet-orch/Occamy-1.0-MXFP4-W4A8-SABER).

## External embed / rerank endpoints

The RAG tools talk to plain URLs (`tools.rag.embed_url` /
`tools.rag.rerank_url` in `config/runtime.yaml`) — and `memory.search` Layer 3a
reranking reads `tools.memory.rerank_url` first, falling back to
`tools.rag.rerank_url` — they don't have to be the
local llama-servers. Point them at any compatible service:

- **embed_url**: anything OpenAI-`/v1/embeddings`-compatible (vLLM, TEI,
  Infinity, Ollama). Set `embed_model` to the id that server expects.
- **rerank_url**: llama.cpp's `/v1/rerank` shape, but the parser also
  tolerates Cohere/Jina-style responses — TEI (`/rerank`), Infinity, or a
  hosted Cohere endpoint all work.

Handy for low-memory installs: run embed+rerank on a small box (or a hosted
endpoint) and keep the GPU box for the chat models.
