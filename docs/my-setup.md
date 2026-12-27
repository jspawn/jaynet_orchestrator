# My setup (wolf) — the author's box, example only

*Operators looking for a worked example — this is the author's personal
daily driver, NOT a recommendation or a default. The shipped factory seed
is the generic brain/specialist teaching pair; your hardware and models
will differ — that's the point of the preset catalog
([model-placement.md](model-placement.md), [models.md](models.md)).*

One workstation doing everything:

- **Hardware:** AMD Ryzen 9 7950X (16C/32T), 64 GB RAM,
  2× AMD Radeon AI PRO R9700 32 GB (RDNA4, ROCm), 2× 1 TB NVMe
  (models and data on separate disks)
- **Stack:** native [**Saber JayNet**](https://github.com/jspawn/saber-jaynet)
  (Rust/HIP RDNA4 engine with native FITQ, EXL3 v2, and MXFP4/MACaQ W4A8 +
  MTP/DFlash2 speculative decoding, TP2/TP1 on R9700s), **llama.cpp**
  self-built (ROCm + CPU, HEAD + local shutdown patches), **whisper.cpp**
  (CPU), and [**JayNet Browser**](https://github.com/jspawn/jaynet_browser)
  (Rust Markdown + isolated Chromium browsing via `JAYNET_BROWSER_BIN`),
  installed into versioned prefixes under `/srv/jaynet-bin`; LiteLLM
  proxy + web console as systemd user services; the process manager supervises
  the model servers
- **Around it:** nginx + Let's Encrypt on a separate host, a SearXNG
  container for web search, cloud models (kimi, deepseek, gemini, qwen) as
  approval-gated escalation & eval judge only

## Boot slots (what runs all day)

| slot | preset | engine | where | ctx | notes |
|---|---|---|---|---|---|
| brain | `brain-qwen4-35b-a3b-macaq-saber-tp2` *(or `brain-qwen4-35b-a3b-w4a8-saber-tp2` / `brain-occamy-w4a8-saber-tp2`)* | Saber native | GPUs 0+1 (TP2), :8090 | 262k | Qwen4-35B-A3B MACaQ W4A8-iu8 (~214–254 tok/s decode) or MXFP4 W4A8 (`jaynet-orch/Qwen4-35B-A3B-MXFP4-W4A8-SABER`), both with PLE, native BF16 vision, DFlash2, and `--moe-topk 16 --moe-eq4`; Occamy 1.0 MXFP4 W4A8 + W4A8-MTP (`jaynet-orch/Occamy-1.0-MXFP4-W4A8-SABER`) is the ultra-fast alternate (~252–260 tok/s) |
| specialist | *(empty at boot — on-demand swap-in)* | — | — | — | `specialist.delegate` evicts the TP2 brain when a TP2 specialist is needed, probes readiness, runs the child, and restores the brain afterwards |
| swarm | `swarm-voltron-1-1-mini` *(standby pool)* | llama.cpp ROCm | GPUs 0+1, :8083 | 32k | Dynamic parallel fan-out worker pool (`agent.fanout(strength="swarm")`, 5 slots × up to 4 replicas when VRAM allows) |
| embed | `embed` (Qwen3-Embedding-8B Q8_0) | llama.cpp CPU | :8095 | — | RAG embeddings |
| rerank | `rerank` (Qwen3-Reranker-0.6B Q8_0) | llama.cpp CPU | :8096 | — | RAG + `memory.search` Layer 3a reranker gate |
| stt | `whisper` (Whisper large-v3-turbo) | whisper.cpp CPU | :8099 | — | speech-to-text |
| vision | *(empty at boot — Qwen4 native BF16 vision + on-demand vision presets)* | — | — | — | Qwen4 carries a native BF16 vision tower on GPU; specialized vision strengths swap in `vision-ui-venus-1-5-30b-a3b`, `vision-pixtral-12b-captioner`, or CPU `vision-granite-5-0-4b` on demand |

Qwen4 carries a native BF16 vision tower directly on GPU for general image
questions without evicting the brain, while specialist vision strengths
(`screenshot-vision`, `ocr-vision`, `photo-vision`) route to `vision-granite-5-0-4b`
(CPU OCR/tables) or swap in a dedicated GPU vision model on demand.
`specialist`, `specialist2`, `specialist3`, and `vision` boot slots are
left unassigned so the TP2 brain owns both cards at idle and on-demand swaps
bring in whichever specialist a task needs.

## Swap-in presets (on demand)

**Saber TP2 (GPUs 0+1):**

- **`brain-qwen4-35b-a3b-fitq-saber-tp2`** *(and 1-GPU `tp1`)* /
  **`brain-qwen4-35b-a3b-macaq-saber-tp2`** / **`brain-qwen4-35b-a3b-w4a8-saber-tp2`** —
  Qwen4-35B-A3B native FITQ v1.0.3 + anchored D-Flash 2 `t6` (preferred, up to
  1M ctx, ~419+ tok/s `b=1`), plus legacy MACaQ W4A8-iu8 and MXFP4 W4A8
  ([`jaynet-orch/Qwen4-35B-A3B-MXFP4-W4A8-SABER`](https://huggingface.co/jaynet-orch/Qwen4-35B-A3B-MXFP4-W4A8-SABER))
  with PLE, native BF16 vision, and DFlash2 (:8090)
- **`brain-nemochonk-nano-95b-fitq-saber-tp2`** & **`specialist-nemochonk-nano-95b-fitq-saber-tp2`** —
  NemoChonk-Nano-95B-A7B-Preview (Mistral 5) native FITQ EP=2/TP=2 via
  `nemochonk-serve` (131k ctx, ~26 GiB/card)
- **`brain-hemmingway-15-fitq-saber-tp2`** & **`specialist-hemmingway-15-fitq-saber-tp2`** —
  Hemmingway 1.5 dense 27B FITQ with native `gfx1201` GPU decoder (`SABER_DENSE_FITQ=1`)
- **`brain-occamy-w4a8-saber-tp2`** — Occamy 1.0 (Qwen3.6-35B-A3B) MXFP4 W4A8 +
  W4A8-MTP drafter (HIP Graph, 262k ctx, :8090; published on Hugging Face as
  [`jaynet-orch/Occamy-1.0-MXFP4-W4A8-SABER`](https://huggingface.co/jaynet-orch/Occamy-1.0-MXFP4-W4A8-SABER))
- **`brain-daisyrose-27b-saber-w4a8-tp2`** — DaisyRose 27B dense brain
  alternate (MACaQ W4A8 + DFlash2, 262k ctx, :8090). Strengths: `reasoning`,
  `orchestration`
- **`specialist-qwen38-flashnext-saber-tp2`** & **`specialist-qwen38-flashnext-loop-saber-tp2`** —
  Qwen3.8 Flash-Next coding allrounder on the MACaQ trunk8 pack
  (`qwen38-flashnext-macaq-tp2-trunk8`; standard and `T=2` recurrent-depth
  `--fn-loop-adapter` variant; TP2, :8080). Strengths:
  `allround`, `coding`, `multi-step`, `research`, `uncensored`
- **`specialist-kolibri-1-saber-tp2`** — Kolibri-1 78B-A3.5B MoE MXFP4
  specialist (TP2, 262k ctx, :8080). Strengths: `allround`, `coding`,
  `multi-step`, `research`

**llama.cpp ROCm (GPU 1, :8080 unless noted):**

- **`vision-ui-venus-1-5-30b-a3b`** — UI / screenshot / web layout specialist
  (30B-A3B + mmproj). Strengths: `screenshot-vision`, `visual-web`
- **`vision-pixtral-12b-captioner`** — natural-photo description and visual
  scene captioning specialist. Strength: `photo-vision`
- **`vision-granite-5-0-4b`** — dense document OCR and table/form reading
  specialist. Strengths: `ocr-vision`, `ocr`
- **`bugtrace-26b`** — Gemma-4 26B-A4B MoE bug hunter (+ F16 mmproj).
  Strength: `bugtrace`
- **`redcell-26b-osint`** — Gemma-4 26B-A4B MoE OSINT/CTI (+ BF16 mmproj).
  Strength: `osint`
- **`helcyon-solara-2-14b`** — companion chat/roleplay (Q8_0).
  Manual `local-chat` slot, no specialist tags.
- **`orca-27b`** — security/pentest (OrcaSAQ-2-Cyber-27B).
  Strengths: `security`, `uncensored`
- **`hemmingway-1-q6k`** — Hemmingway 1.5 for everyday writing (CC BY-NC).
  Strength: `writing`
- **`gemma-4-31b-vision`** — GPU vision alternative for the vision slot
  (:8098, 32k ctx) when the CPU helper is too weak

## Strengths registry

Registered tags (shown in the brain's system prompt, routed on by
`specialist.delegate` / `agent.spawn`): **coding** (synthesis, debugging,
refactors, test fixing), **research**, **reasoning**, **security**,
**vision** (general-purpose image understanding and triage),
**screenshot-vision** (UI screenshots, app windows, diagrams),
**ocr-vision** / **ocr** (dense document/table/receipt OCR),
**photo-vision** (photographs and real-world scenes), **swarm** (parallel
fan-out subtasks via `agent.fanout`), **multi-step**, **writing** (finished prose and rewrites),
**creative** (brainstorming and ideas), **osint**
(source grading, attribution, geolocation, passive recon), **bugtrace**
(stack traces, log forensics, crash triage), **visual-web** (UI/layout
inspection), and **dom-analysis** (HTML/DOM structure inspection). `allround`
is the built-in catch-all.

## Numbers worth knowing

- Occamy 1.0 MXFP4 W4A8 + W4A8-MTP on Saber TP2 vs the earlier llama.cpp GGUF
  brain: **~252–260 tok/s greedy code** / **~199 tok/s sampled chat** and
  **3,396 tok/s prefill** (~0.36s tool calls) at 262k context
- Because both the Saber brain and the flagship Saber specialists run TP2
  across GPUs 0+1, leaving the `specialist` boot slot empty keeps both cards
  dedicated to the resident brain until a delegation arrives — `specialist.delegate`
  evicts the brain, awaits the specialist's generation probe, runs the child,
  and restores the brain afterwards
- All llama.cpp footprints are measured (`Admin → Models → Presets →
  measure`), not model-card arithmetic

Why it matters when reading other docs: the hardware notes in
[llama-ops.md](llama-ops.md) (dual 32 GB RDNA4 worked examples, the ROCm
pinning gotcha) and the Saber sections in [models.md](models.md) were measured
on this box. The shipped `config/` prompt also names example models/cloud
aliases — edit it or point `orchestrator.system_prompt` at your own (see
[manual_installation.md](manual_installation.md)).
