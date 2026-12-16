# Running the model servers (llama.cpp operations)

*Operators — llama.cpp server operations: presets, VRAM math, measured scheduling, swapping.*

JayNet treats `llama-server` as managed infrastructure: every model is a
**preset** (Admin → Models → Presets, catalog DB seeded from `config/runtime.yaml`),
launched by `scripts/start-model.sh` from a `.conf` file in `presets/`, and
supervised by the web service's process manager. This doc explains the knobs
inside those `.conf` files, the VRAM math behind them, and what to do when a
server misbehaves. Which models to pick lives in
[models.md](models.md); which card runs what in
[model-placement.md](model-placement.md).

See the resolved launch command for any preset without starting anything:

```bash
scripts/start-model.sh brain --dry-run        # catalog preset by name
scripts/start-model.sh --preset presets/brain.conf --dry-run
```

## The knobs that matter

Each key in a preset `.conf` maps to a llama-server flag and a real
trade-off:

| `.conf` key | Flag | What it controls |
|---|---|---|
| `MODEL_PATH` | `-m` | The GGUF on disk. Whatever is there is what loads — no downloads, no cache layer. |
| `CTX_SIZE` | `-c` | Context window in tokens. KV cache VRAM scales linearly with this; double context ≈ double cache. |
| `GPU_LAYERS` | `-ngl` | Layers offloaded to GPU. `99`/`999` = all. Lower only if the model doesn't fit and you accept CPU-slow inference. |
| `SPLIT_MODE` | `--split-mode` | Multi-GPU only (ignored on a single card). Default here is `tensor` (builds that support it): each layer is sharded across the cards so decode reads weights at the COMBINED memory bandwidth — on dual identical cards (2× R9700) this is worth ~50% generation speed over `layer` at batch 1. `layer` pipelines whole layers per card — keep for mismatched cards. `none` ignores extra GPUs. Older builds without `tensor` fall back to `layer` automatically. |
| `TENSOR_SPLIT` | `--tensor-split` | Proportions across cards (`1,1` equal, `3,1` = 75/25). |
| `MMAP` | `--load-mode none` / `--no-mmap` | `off` loads weights straight into RAM/VRAM instead of memory-mapping — the fix for slow or hanging model loads seen on ROCm (multi-minute loads, some models never loading). The launcher probes the binary's `--help` and picks the flag name the build knows. Default `on` (llama.cpp auto). |
| `VISIBLE_DEVICES` | `HIP_VISIBLE_DEVICES` | Which cards the process may see at all. The launcher exports this **alone** — see the AMD gotcha below. |
| `CACHE_TYPE_K/V` | `--cache-type-k/v` | KV cache quantization. `q8_0` is essentially free in quality and halves cache VRAM vs FP16; turn on for any context > 8k. |
| `FLASH_ATTN` | `--flash-attn` | Faster prefill, smaller footprint on long context. Keep `on` unless an old GPU crashes with it. |
| `BATCH_SIZE` / `UBATCH_SIZE` | `--batch-size` / `--ubatch-size` | Prefill batching. 2048/512 is a sane default; bigger = faster long-prompt prefill, more VRAM. On 32 GB cards (R9700 class) 2048/2048 measurably speeds up long agent prompts. |
| `JINJA` | `--jinja` | Use the chat template embedded in the GGUF. **Always on for chat/tool-call workloads** — without it the generic format won't match what the model was trained on. |
| `TOOLS_TEMPLATE` | `--chat-template-file` | Point at a `.jinja` chat-template file — overrides the template embedded in the GGUF. The HF downloader wires this automatically when a repo ships one; also the fix for tool-call rendering problems. Demo templates + the full how-to: [handoffs/chat-templates.md](../handoffs/chat-templates.md). |
| `TEMP`, `TOP_K`, `TOP_P`, … | sampling | Generation personality. Brains run cool (`TEMP` ~0.6–0.7). |
| `EXTRA_ARGS` | — | Escape hatch for anything else llama-server accepts. |
| `MMPROJ` / `MMPROJ_OFFLOAD` | `--mmproj` | Vision projector GGUF for multimodal models. `off` (default) keeps the projector on CPU (`--no-mmproj-offload`); a missing file warns and runs text-only. The HF downloader wires it when a repo ships an `mmproj*.gguf`. |
| `MTP` / `SPEC_DRAFT_N_MAX` | `--spec-type draft-mtp` | MTP self-speculative decoding for models with MTP heads; n-max = draft tokens per step (default 2). |
| `REASONING_FORMAT` | `--reasoning-format` | How `<think>` content is surfaced (`none`, `deepseek`, …); empty = llama-server default. |
| `REASONING_BUDGET` | `--reasoning-budget` | Cap on THINKING tokens — llama.cpp force-closes the think block at the budget, reserving the rest of the completion cap (`orchestrator.sampling.max_tokens`, default 8192) for the actual answer. Uncapped thinking can otherwise eat the whole cap and return an empty answer. ~half the completion cap is the sweet spot; empty = unlimited. **Needs a recent llama.cpp build** (b10380+ verified; older builds fail to start on the unknown flag — check `llama-server --help` or clear the key). **Only works when llama.cpp detects the template's think tags** — check `/props` on the running server: `reasoning_format: none` means the budget is a silent no-op (custom think tags, e.g. K2-Horizon's `<ifm|think>`); use `REASONING_EFFORT` instead. |
| `REASONING_EFFORT` | `--reasoning-effort` | Template-level think mode (`minimal`/`low`/`medium`/`high`/`xhigh`); requires a chat template with `supports_reasoning_effort` (check `/props` → `chat_template_caps`). The lever for models whose custom think tags make `REASONING_BUDGET` inert — e.g. K2-Horizon maps `medium` → `<ifm|think_fast>`. Empty = template default (usually `high`). |
| `EMBEDDINGS` / `RERANKING` / `POOLING` | `--embeddings` / `--reranking` / `--pooling` | Serving mode for the embed/rerank servers (`RERANKING=on` implies `--embeddings`). |
| `WHISPER` | — | Mode switch, not a llama flag: `on` turns the preset into a whisper.cpp `whisper-server` (the stt slot). The launcher skips every llama flag above and starts the whisper binary from the preset's binary-registry entry with its own argv. |
| `THREADS` | `--threads` | CPU threads; empty or `-1` lets llama-server pick. |

Not every key is a launch flag — three classes to tell apart before adding
one:

- **Slot keys** (`PORT`, `HOST`, `ALIAS`, `VISIBLE_DEVICES`, `LLAMA_BIN`,
  `DEVICE_ENV`) are captured by the launcher but applied **only** in
  `--preset FILE` mode (what `serve.*` uses); in catalog/name mode the
  catalog row owns the slot and these are ignored.
- **`BACKEND`** is display metadata for the Models page (`rocm`, `cuda`,
  `cpu`, …) — the launcher never reads it.
- **Unknown keys are silently dropped.** `SYSTEM_PROMPT` is the classic
  trap: llama-server has no such flag and the launcher intentionally
  ignores it. The parser in `scripts/start-model.sh` is the authority —
  any key it doesn't read does nothing.

## Creating and editing presets

A preset = one catalog row (name, role, alias, port, device, binary,
`served_id`, VRAM estimate, strength tags) + a `.conf` with the launch flags
above. The full lifecycle, without leaving the console:

1. **Get the weights** — `scripts/pull-model <org/repo>` downloads a GGUF
   into your models dir (verify the SHA-256 against the uploader's hash).
2. **Admin → Models → Presets → + new preset** — fill the row fields and the launch
   flags (or edit an existing row; conf edits apply on next launch). The
   flags are a **structured form** by default — one field per key
   `scripts/start-model.sh` understands, with its default as placeholder;
   empty fields are simply omitted from the `.conf`. `model file`, `mmproj`
   and `tools template` have a **browse…** button that picks from the models
   dir (files already referenced by another preset are marked ★). The raw
   `.conf` text is still there behind the **advanced (raw .conf)** toggle —
   both views edit the same conf and stay in sync when you switch. The
   **Browse model files…** button opens the models-dir inventory (GGUF and
   template files by default, **show all** reveals the rest; folders start
   collapsed and expand individually) with the
   same ★ annotations and a **Make preset from selected** shortcut that
   drafts a new preset (name, model path, VRAM estimate) for the picked
   GGUF, and the **binary help** button
   (next to `extra args`, or per binary in Admin → Models → Servers) shows the
   selected llama-server build's `--help` output for flag reference.
3. **Save** — the catalog DB stores the row and materializes the `.conf`.
   The catalog is seeded from `config/runtime.yaml` on first use; afterwards
   the DB wins (delete `presets.db` in the data dir to re-seed from yaml).
   Saving a preset, a slot assignment or a cloud model also re-renders and
   reloads the LiteLLM proxy config, so new aliases (e.g. `local-vision`
   when a vision preset is assigned) route immediately — no proxy restart.
4. **Boot model slots** (same subtab) — which preset each managed process boots
   by default; relaunch the process from Admin → Models → Servers to apply.

Three fields are contracts, not labels:

- **alias + port** define the entry the rendered proxy config points at —
  the proxy is stateless, so reachability comes from the render, not from
  runtime registration.
- **served_id** must equal the `--alias` the `.conf` launches with; it's how
  JayNet detects a wrong model on a slot.
- **strengths** are machine-readable tags surfaced to the brain, which uses
  them to pick a specialist mid-chat (`specialist.delegate` / `model.use`).
  Both local presets and cloud models can carry strength tags and share one
  drag/drop priority list in Admin → Models → Presets; the tag registry
  (meaning + child temperature) is managed in the Strengths card.

Device decides placement: one GPU, all GPUs (layer-split), or CPU — two
models may share a card if their combined VRAM fits (the math below).

**Admin → Models → Cloud** edits **cloud models** — used for explicit `llm.call`
escalation, strength-ranked specialist delegation in **All models** chats, and
manual `/imp` brain overrides. A row stores the key's env-var *name* (the pill
shows whether it's set in `~/.config/jaynet.env`; secrets never enter the
catalog), $/1M tokens in/out (drives cost accounting), a thinking default,
fallbacks, strength tags, and the role text shown to the brain. Saving
deployment changes re-renders and reloads the proxy config (the repo's
`litellm.yaml` stays the pristine seed), while strength-only edits apply live
without restarting the proxy; disabled rows stay in the DB but aren't served.

## VRAM math

```
total_vram ≈ weights + kv_cache + activations(~1–2 GB) + overhead(~0.5 GB)

weights  = params × bytes_per_param      (Q4 ≈ 0.6–0.7, IQ4_XS ≈ 0.55, Q8 ≈ 1.0)
kv_cache = f(ctx_size, layers, hidden)   quantize it (q8_0) to ~halve
```

Worked examples, dual 32 GB RDNA4:

| Model | Quant | Weights | + 32k q8_0 KV | Fits |
|---|---|---|---|---|---|
| Qwen3-4B | Q4_K_M | ~2.5 GB | ~1 GB | one card, trivially |
| 27B dense | IQ4_NL/Q6_K | 16–20 GB | ~6 GB | one 32 GB card |
| 35B-A3B MoE | Q4–Q6 | 20–26 GB | ~6 GB | one 32 GB card |
| 70B dense | Q4_K_M | ~40 GB | ~8 GB | layer-split `1,1` |

Monitor with `rocm-smi` or `radeontop` (`nvidia-smi` doesn't exist on AMD).
If a server OOMs mid-request: lower `CTX_SIZE` or quantize the KV cache
harder — or something else grabbed VRAM; `rocm-smi` shows what's resident.

## Measured scheduling (model.measure)

The math above estimates; `model.measure` *records*. Run it once per local
preset (after a download, and again after editing the preset's ctx or GPU
pinning):

```
model.measure(preset="<name>")
```

It hibernates **every** local GPU tenant (the brain included — that's why
the tool asks for confirmation), loads the preset, waits until it answers
(big dense models load for minutes; the ready-wait alone is 600 s and the
tool's own wrapper cap is `call_timeout_overrides.model.measure: 1800`),
probes it with one tiny chat completion against its litellm alias, reads
the per-GPU VRAM delta and the system-RAM delta, writes them onto the
preset as `measured`, and restores whatever was running before. Two
deliberate details: CPU-only tenants (embed/rerank) are **not** hibernated
— they ride through both readings and cancel out in the delta — and the
restore runs **even on cancellation** (the brain is the current run's
model, so the measurement server comes down first and the hibernated set
comes back before the cancel propagates). The record lives in the preset
DB's `measured` column and round-trips through `.jaypack` export/import.
From a shell, `scripts/slash-run.py "/model.measure preset=<name>"` fires
it at the live API and auto-approves the confirmation. The record looks
like:

```json
{"at": "2026-10-05T12:00:00+02:00", "backend": "llama-server",
 "server": "llama", "preset_binary": "",
 "ctx": 32768, "gpu": "0,1",
 "vram_gib": {"0": 12.4, "1": 9.8}, "total_vram_gib": 22.2,
 "ram_gib": 1.3, "probe": "ok"}
```

What the scheduler does with it (preset-measured scheduling, 2026-10-05):
`model.use` no longer treats *any* co-tenant on a pinned GPU as a conflict.
With per-card shares known — the CURRENT `measured` record first, the
`vram_gib` estimate split evenly across pinned cards otherwise — the
newcomer **fits alongside** when every pinned card has
`free ≥ share + tools.serve.min_free_vram_gib` (default 1 GiB), and the
co-tenant is left running. Only a genuine shortfall (or a port clash —
ports are never shared) makes an occupant a swap candidate. The same game
is played on RAM: with a current `measured.ram_gib`, CPU-pinned co-tenants
only conflict when `MemAvailable < ram_gib +
models.min_free_ram_gib` (default 2 GiB). The RAM check is **not**
CPU-only: vllm/radiance servers are GPU-pinned yet hold real host RAM in
their engine-core/worker children, so a measured `ram_gib` gates their
co-tenancy too — and the measurement itself sums the whole server process
*tree*'s Pss (the worker children carry no `--port` in their cmdline). A
record also stales on a binary switch (llama ↔ vllm ↔ radiance), not only
on a ctx or GPU edit.

**File-mode launches bind the catalog slot.** The materialized `.conf` for a
DB preset carries the catalog's `PORT` / `VISIBLE_DEVICES` appended as slot
keys (the dispatcher's `--preset` mode applies them; name-mode PM boots
capture and ignore them). Without that, a `serve.start` of a DB preset bound
the dispatcher default `:8080` while everything else — the health check, the
ready-wait, litellm — expected the DB port (first live `model.measure` found
exactly this, plus llama.cpp builds whose `/v1/models` answers in the legacy
`{"models": […]}` shape, which the readiness probe now also parses).

**Staleness:** a measurement is only used while it describes the present
preset — same `CTX_SIZE` in the conf and same `gpu` pinning as now. Edit
either and the scheduler silently falls back to the `vram_gib` estimate
until you re-measure. Remote presets are never launched, so never
measurable.

## The AMD GPU-pinning gotcha (RDNA4 / ROCm)

Set `HIP_VISIBLE_DEVICES` **alone** and leave `ROCR_VISIBLE_DEVICES` unset.
Setting both double-filters the device list and the model silently lands on
CPU (the card shows 0% in `rocm-smi` while the host swaps). The launcher
handles this for you; if you ever hand-roll a service file, this is the line
that bites.

## Swapping and stacking models

The swapper's reason to exist: a box that cannot hold every model at once
can still *use* many of them. One slot hosts the finetuned experts — a
coding finetune, a security finetune, a research finetune — and `model.use`
loads whichever the current task needs in place of the previous one.

- **Swap a slot:** `model.use('<preset>', swap: true)` (the brain does this
  itself mid-chat; Admin → Models → Servers shows what's live per GPU and free VRAM).
  A different model on the target slot is reported, not evicted, unless
  `swap: true` — and never a systemd-served one. When strength work is
  delegated (`specialist.delegate` with `strength=...`, forced by the strength
  gate on keyword match) the swap is automatic: a stopped LOCAL preset
  carrying the tag is swapped onto its slot — e.g. security work stops the
  coder on GPU 1 and loads the security model — instead of settling for
  the allround specialist. Boot-posture slots (the Models → Servers processes)
  are stopped THROUGH the process manager so auto-restart stays off; the
  Servers subtab shows the swapped-in model on the slot (`⇄ <model> (swapped in)`)
  with its live log — stop frees the slot, start/restart tear the swap
  down and boot the slot's assigned preset again (as does the next
  service restart).
  After the slot answers, the delegate requires one tiny generation directly
  from the new backend (`tools.code.delegate.generation_probe_wait_s`, default
  60s). Only then does the child start, after the serving preset's identity
  (not just its public alias) is confirmed. Shared public aliases resolve to
  exact-preset deployments for the child and its profile/capabilities. A failed
  load/probe restores evicted models and advances through the catalog's priority chain: exact strength
  holders (local presets, plus strength-tagged cloud models in **All models** chats — no GPU swap needed for cloud picks, falling through to local routes if declined or unavailable), `allround`, then the preferred brain. Request failover carries only
  verified-live, allowlisted, payload-compatible targets; evicted models are excluded, with
  `disable_fallbacks: true` as the fail-closed default when no safe target
  remains. Errors and restores stay visible in the result and log.
- **Two brains at once:** register two presets under the same
  `local-orchestrator` alias in **Admin → Models → Presets** (which re-renders
  `$JAYNET_DATA/litellm.yaml` — never hand-edit the generated proxy file) and
  set `routing_strategy: simple-shuffle` in `config/litellm.yaml` (seed) with
  `local_concurrency` raised so fan-out sub-agents genuinely overlap.
- The old "one systemd unit per model on its own port" pattern still works
  for anything outside the catalog; [llama-swap](https://github.com/mostlygeek/llama-swap)
  is the external option once you juggle many models JayNet doesn't own.

## Benchmarking

`llama-bench` ships with the build:

```bash
llama-bench -m <model.gguf> -ngl 99 -fa 1 -ctk q8_0 -ctv q8_0 -p 512,1024 -n 128
```

Ballpark on a 32 GB RDNA4 card (Vulkan/ROCm, 2026): a 30B-class MoE at 4-bit
decodes ~100+ tok/s; a 27B dense ~25–40; a 70B split over two cards ~12–20.
If you're far below: flash-attn off, KV cache unquantized, or layers left on
CPU are the usual culprits.

## When a server misbehaves

1. **Won't start** — Admin → Models → Servers shows the card red; open its log
   there or `journalctl --user -u jaynet-web -e`. Check the model path
   exists and `--dry-run` output looks right.
2. **`/v1/models` empty / wrong id** — corrupted GGUF (re-verify SHA-256) or
   a GGUF newer than the llama.cpp build ("unsupported GGUF version").
3. **Garbage output** — wrong chat template (drop `TOOLS_TEMPLATE`, keep
   `JINJA=yes`), or a quant too aggressive for the model size.
4. **Slow first request after (re)start** — normal: the system prompt
   prefills into the KV cache once; subsequent calls reuse it.
5. **Tool-call JSON malformed** — the model isn't tool-call trained, or the
   embedded template predates the format; override with a known-good
   `TOOLS_TEMPLATE`.
6. **Jinja 500 `System message must be at the beginning`** — the model's
   template rejects mid-conversation system messages, but the harness
   injects system notices mid-run (stall ladder, deliverable/budget
   warnings). Every such turn 500s and LiteLLM's fallback silently serves
   it from the brain instead of the specialist. Fix: copy the template,
   render non-first system messages as system blocks instead of raising —
   the one-line pattern and probes live in
   [handoffs/chat-templates.md](../handoffs/chat-templates.md), a patched
   example in `presets/chat_templates/`.
7. **Throughput decays over time** — restart the server; if it recurs, look
   for VRAM neighbors or host load (`htop`).

## Further reading

- llama.cpp `tools/server/README.md` — every flag and endpoint.
- llama.cpp `tools/quantize/README.md` — quantize your own from F16.
- HuggingFace GGUF viewer — see what's inside a file.
- [LEARNING_GUIDE.md](../LEARNING_GUIDE.md) §3.4 — the one-paragraph theory
  version of this doc.
