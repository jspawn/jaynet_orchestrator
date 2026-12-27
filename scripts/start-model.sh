#!/usr/bin/env bash
# Universal llama-server launcher — one script for every serving path.
#
# Two modes:
#   start-model.sh <name>        Catalog preset, resolved via the preset DB
#                                (runtime/preset_store.py; seeded from
#                                runtime.yaml models.presets). The catalog owns
#                                port/GPU/alias/binary; the .conf supplies model +
#                                sampling. (process_manager, systemd units)
#   start-model.sh --preset FILE Headless .conf mode (serve.* tools; replaces
#                                llama-serve.sh --preset): the .conf owns
#                                port/GPU/alias via its PORT, VISIBLE_DEVICES,
#                                ALIAS, HOST keys.
#   ... --dry-run                Print the resolved command + env, don't launch.
#
# This replaces the older start-brain1.sh / llama-serve.sh style scripts.

set -euo pipefail

# -- Arg parsing ---------------------------------------------------------------
# JAYNET_* wins; ORCH_* is the legacy fallback. ORCH_MODELS is re-exported
# below either way because preset .conf files expand $ORCH_MODELS textually.
_ORCH_HOME="${JAYNET_HOME:-${ORCH_HOME:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}}"
_RUNTIME_YAML="${JAYNET_CONFIG:-${ORCH_CONFIG:-${_ORCH_HOME}/config/runtime.yaml}}"
: "${ORCH_MODELS:=${JAYNET_MODELS:-}}"; export ORCH_MODELS
MODE="name"
PRESET_NAME=""
_PRESET_FILE=""
DRY_RUN=0
_CLI_PORT=""
_CLI_GPU=""
_CLI_PARALLEL=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --preset)      MODE="file"; _PRESET_FILE="${2:?--preset needs a FILE}"; shift 2 ;;
        --preset=*)    MODE="file"; _PRESET_FILE="${1#*=}"; shift ;;
        --port)        _CLI_PORT="${2:?--port needs a NUMBER}"; shift 2 ;;
        --port=*)      _CLI_PORT="${1#*=}"; shift ;;
        --gpu)         _CLI_GPU="${2:?--gpu needs a VALUE}"; shift 2 ;;
        --gpu=*)       _CLI_GPU="${1#*=}"; shift ;;
        --parallel)    _CLI_PARALLEL="${2:?--parallel needs a NUMBER}"; shift 2 ;;
        --parallel=*)  _CLI_PARALLEL="${1#*=}"; shift ;;
        --dry-run|-d)  DRY_RUN=1; shift ;;
        -h|--help)     sed -n '2,15p' "$0"; exit 0 ;;
        *)             PRESET_NAME="$1"; shift ;;
    esac
done
[[ "$MODE" == "name" && -z "$PRESET_NAME" ]] && PRESET_NAME="brain"

# -- Slot ownership: name mode resolves the preset catalog (DB; seeded from --
# -- runtime.yaml on first use) ----------------------------------------------
_PORT=""; _GPU=""; _ALIAS=""; _VRAM=""
_BIN=""; _BIN_DEVICE_ENV=""
if [[ "$MODE" == "name" ]]; then
    if [[ ! -f "$_RUNTIME_YAML" ]]; then
        echo "Error: runtime.yaml not found at $_RUNTIME_YAML" >&2
        exit 1
    fi
    export JAYNET_CONFIG="$_RUNTIME_YAML"  # preset_store.py dual-reads JAYNET_/ORCH_
    # preset_store.py needs PyYAML — prefer the install venv's interpreter;
    # a bare system python3 may not have it (CI runner, minimal distros).
    _PY="$_ORCH_HOME/.venv/bin/python3"
    [[ -x "$_PY" ]] || _PY="python3"
    eval "$("$_PY" "$_ORCH_HOME/runtime/preset_store.py" resolve "$PRESET_NAME")"
fi

# -- Built-in defaults (overridden by preset, then env) ------------------------
HOST="127.0.0.1"                 # loopback only — the proxy reaches it here
PORT="${_PORT:-8080}"
CTX_SIZE="131072"
GPU_LAYERS="99"
TEMP="0.6"
TOP_K="20"
TOP_P="0.95"
MIN_P="0"
PRESENCE_PENALTY="0"
REPEAT_PENALTY="1.0"
BATCH_SIZE="2048"
UBATCH_SIZE="512"
CACHE_TYPE_K="q8_0"
CACHE_TYPE_V="q8_0"
FLASH_ATTN="on"
SPLIT_MODE="none"
TENSOR_SPLIT=""
MMAP="on"
MMPROJ=""
MMPROJ_OFFLOAD="off"
MTP="off"
MTP_MODEL=""
SPEC_DRAFT_N_MAX="2"
TOOLS_TEMPLATE=""
MODEL_PATH=""
THREADS=""
PARALLEL=""
JINJA="yes"
EMBEDDINGS=""
RERANKING=""
POOLING=""
EXTRA_ARGS=""
REASONING_FORMAT=""
REASONING_BUDGET=""
REASONING_EFFORT=""
WHISPER=""
MEDIA_MARKER=""

# -- Load preset (.conf KEY=value lines) ---------------------------------------
_F_PORT=""; _F_HOST=""; _F_ALIAS=""; _F_VISIBLE_DEVICES=""
_F_LLAMA_BIN=""; _F_DEVICE_ENV=""
if [[ -f "$_PRESET_FILE" ]]; then
    echo "[*] Loading preset: $_PRESET_FILE"
    while IFS='=' read -r key val; do
        [[ -z "$key" || "$key" == \#* ]] && continue
        val="${val%%#*}"     # strip inline comments
        val="${val#"${val%%[![:space:]]*}"}"
        val="${val%"${val##*[![:space:]]}"}"
        if [[ $val == \"*\" || $val == \'*\' ]]; then val="${val:1:-1}"; fi
        # Textual $ORCH_MODELS expansion (the .conf is parsed, not sourced).
        # Unset var → empty → the model-not-found error below names the path.
        # $JAYNET_MODELS is accepted too (ORCH_MODELS above already resolved
        # it) so hand-written confs can't diverge from the ★ annotations.
        val="${val//\$\{ORCH_MODELS\}/${ORCH_MODELS-}}"
        val="${val//\$ORCH_MODELS/${ORCH_MODELS-}}"
        val="${val//\$\{JAYNET_MODELS\}/${ORCH_MODELS-}}"
        val="${val//\$JAYNET_MODELS/${ORCH_MODELS-}}"
        case "$key" in
            MODEL_PATH|CTX_SIZE|GPU_LAYERS|TEMP|TOP_K|TOP_P|MIN_P|PRESENCE_PENALTY|\
            REPEAT_PENALTY|BATCH_SIZE|UBATCH_SIZE|FLASH_ATTN|SPLIT_MODE|TENSOR_SPLIT|\
            MMAP|\
            CACHE_TYPE_K|CACHE_TYPE_V|MMPROJ|MMPROJ_OFFLOAD|MTP|MTP_MODEL|SPEC_DRAFT_N_MAX|\
            TOOLS_TEMPLATE|THREADS|PARALLEL|JINJA|EMBEDDINGS|RERANKING|POOLING|EXTRA_ARGS|\
            REASONING_FORMAT|REASONING_BUDGET|REASONING_EFFORT|WHISPER|MEDIA_MARKER)
                printf -v "$key" "%s" "$val" ;;
            # SYSTEM_PROMPT in .conf files is intentionally ignored: llama-server
            # has no system-prompt flag (the chat template owns that).
            # Slot keys are captured, not applied — name mode ignores them
            # (runtime.yaml owns the slot); --preset mode applies them below.
            # SERVER picks the launch backend in FILE mode (llama default;
            # vllm/radiance/saber hand off to runtime/launch_argv.py). Name mode
            # takes the backend from the binary registry instead.
            PORT|HOST|ALIAS|VISIBLE_DEVICES|LLAMA_BIN|DEVICE_ENV|SERVER)
                printf -v "_F_$key" "%s" "$val" ;;
            *) : ;;
        esac
    done < "$_PRESET_FILE"
else
    echo "Error: preset file not found: $_PRESET_FILE" >&2
    exit 1
fi

read -r -a extra_args <<< "$EXTRA_ARGS"

# -- File mode: the .conf owns the slot (explicit CLI flags win for dynamic replicas) -
if [[ "$MODE" == "file" ]]; then
    PORT="${_CLI_PORT:-${_F_PORT:-$PORT}}"
    HOST="${_F_HOST:-$HOST}"
    _GPU="${_CLI_GPU:-$_F_VISIBLE_DEVICES}"
    _ALIAS="${_F_ALIAS:-$(basename "${MODEL_PATH:-model}" .gguf)}"
    PRESET_NAME="$(basename "$_PRESET_FILE" .conf)"
    # Saber name-mode and proxy fallback both use the preset name, even
    # when several checkpoint directories share a basename like model.fitq.
    if [[ "${_F_SERVER:-}" == saber && -z "$_F_ALIAS" ]]; then
        _ALIAS="$PRESET_NAME"
    fi
else
    [[ -n "$_CLI_PORT" ]] && PORT="$_CLI_PORT"
    [[ -n "$_CLI_GPU" ]] && _GPU="$_CLI_GPU"
fi
[[ -n "$_CLI_PARALLEL" ]] && PARALLEL="$_CLI_PARALLEL"

# -- Locate the llama-server binary --------------------------------------------
# Precedence: LLAMA_BIN env > .conf LLAMA_BIN (FILE MODE ONLY) > preset's binary
# (name mode) > built-in default. _DEVICE_ENV is the card-pinning variable the
# chosen binary understands (HIP/CUDA_VISIBLE_DEVICES, GGML_VK_VISIBLE_DEVICES).
# In name mode the catalog (resolver) owns the binary; the materialized .conf's
# LLAMA_BIN/DEVICE_ENV are captured but deliberately not applied.
_CONF_BIN=""; _CONF_ENV=""
if [[ "$MODE" == "file" ]]; then
    _CONF_BIN="$_F_LLAMA_BIN"; _CONF_ENV="$_F_DEVICE_ENV"
fi
LLAMA_BIN="${LLAMA_BIN:-${_CONF_BIN:-${_BIN:-${_ORCH_HOME}/bin/llama-server}}}"
_DEVICE_ENV="${_CONF_ENV:-${_BIN_DEVICE_ENV:-HIP_VISIBLE_DEVICES}}"
if [[ ! -x "$LLAMA_BIN" ]]; then
    echo "Error: server binary not found or not executable: $LLAMA_BIN" >&2
    echo "  Fix: register the build in Admin → Models → Servers → Binaries and pick it on this" >&2
    echo "  preset (Admin → Models → Presets), or place a server binary at the default" >&2
    echo "  path \$_ORCH_HOME/bin/llama-server (or set \$LLAMA_BIN)." >&2
    exit 1
fi
# Self-contained installs (cmake --install prefix layout) keep their shared
# libs in <bin>/../lib — prepend it so the binary runs without ldconfig or
# a build tree left behind. (|| true: no sibling lib/ is the common case;
# a bare assignment failing under set -e would kill the script silently.)
_BIN_LIB="$(cd "$(dirname "$LLAMA_BIN")/../lib" 2>/dev/null && pwd || true)"
if [[ -n "$_BIN_LIB" ]]; then
    export LD_LIBRARY_PATH="${_BIN_LIB}${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi

# -- Backend hand-off (vllm/radiance/saber) ------------------------------------
# The binary registry type (name mode) or the conf's SERVER= key (file mode)
# picks the launch backend. llama (default) continues below; other backends'
# argv is built by runtime/launch_argv.py from the same conf — shared keys
# map, llama-only keys drop with a warning. exec: the python process replaces
# this script, so signals reach the server/lifecycle wrapper directly.
_LAUNCH_TYPE="${_BIN_TYPE:-llama}"
[[ "$MODE" == "file" ]] && _LAUNCH_TYPE="${_F_SERVER:-llama}"
if [[ "$_LAUNCH_TYPE" == "vllm" || "$_LAUNCH_TYPE" == "radiance" || "$_LAUNCH_TYPE" == "saber" ]]; then
    _PY="${_PY:-}"
    if [[ -z "$_PY" ]]; then
        _PY="$_ORCH_HOME/.venv/bin/python3"
        [[ -x "$_PY" ]] || _PY="python3"
    fi
    _DRY=()
    [[ "$DRY_RUN" == "1" ]] && _DRY=(--dry-run)
    exec "$_PY" "$_ORCH_HOME/runtime/launch_argv.py" \
        --conf "$_PRESET_FILE" --type "$_LAUNCH_TYPE" \
        --binary "$LLAMA_BIN" --device-env "$_DEVICE_ENV" \
        --host "$HOST" --port "$PORT" --gpu "$_GPU" --alias "$_ALIAS" \
        --parallel "$_CLI_PARALLEL" "${_DRY[@]}"
fi

# -- Validate model --------------------------------------------------------------
if [[ -z "$MODEL_PATH" || ! -f "$MODEL_PATH" ]]; then
    echo "Error: model not found: ${MODEL_PATH:-<empty>}" >&2
    echo "Check MODEL_PATH in the preset file: $_PRESET_FILE" >&2
    exit 1
fi

# -- Assemble the command -------------------------------------------------------
# WHISPER=on: the preset is a whisper.cpp whisper-server (registered as the
# preset's binary), serving its own multipart /inference HTTP API. NONE of the
# llama-server flags apply — no jinja, embeddings/pooling, mmproj, GPU forcing
# or cache types.
if [[ "$WHISPER" == "on" || "$WHISPER" == "yes" ]]; then
    # shellcheck disable=SC2206 # EXTRA_ARGS is a conf string, word-split on purpose
    CMD=("$LLAMA_BIN"
        -m "$MODEL_PATH"
        --host "$HOST"
        --port "$PORT"
        -t "${THREADS:-8}"
        "${extra_args[@]}")

    echo "-------------------------------------------------------"
    echo "  MODEL: $(basename "$MODEL_PATH")"
    echo "  preset: $PRESET_NAME ($MODE mode)  port: $HOST:$PORT"
    echo "  bin: $(basename "$LLAMA_BIN")  mode: whisper (stt)"
    echo "  threads: ${THREADS:-8}"
    echo "-------------------------------------------------------"
else

# -- Chat/tool template ----------------------------------------------------------
TEMPLATE_FLAGS=()
if [[ "$JINJA" == "yes" ]]; then
    TEMPLATE_FLAGS=(--jinja)
fi
if [[ -n "$TOOLS_TEMPLATE" && "$TOOLS_TEMPLATE" != "none" ]]; then
    # Resolve relative paths against ORCH_HOME
    [[ "$TOOLS_TEMPLATE" != /* ]] && TOOLS_TEMPLATE="${_ORCH_HOME}/${TOOLS_TEMPLATE}"
    if [[ -f "$TOOLS_TEMPLATE" ]]; then
        TEMPLATE_FLAGS+=(--chat-template-file "$TOOLS_TEMPLATE")
    else
        echo "Warning: template not found: $TOOLS_TEMPLATE — using model's own." >&2
    fi
fi

# -- Vision projector (optional) -------------------------------------------------
VISION_FLAGS=()
if [[ -n "$MMPROJ" && "$MMPROJ" != "none" ]]; then
    if [[ -f "$MMPROJ" ]]; then
        VISION_FLAGS=(--mmproj "$MMPROJ")
        [[ "$MMPROJ_OFFLOAD" == "off" ]] && VISION_FLAGS+=(--no-mmproj-offload)
        # GPU vision needs larger batches; CPU projection keeps the preset's VRAM bound.
        [[ "$MMPROJ_OFFLOAD" != "off" && "${UBATCH_SIZE:-0}" -lt 512 ]] 2>/dev/null && UBATCH_SIZE="512"
    else
        echo "Warning: MMPROJ not found: $MMPROJ — running text-only." >&2
    fi
fi

# -- MTP self-speculative decoding (optional) -------------------------------------
# KV type stays as the preset says — q8_0 KV + MTP measures fine on this box
# (acceptance 0.4–0.7), unlike llama-serve.sh's blanket f16 forcing.
# MTP_MODEL points at a SEPARATE MTP draft .gguf (e.g. occamy's mtp-Q8_0) for
# checkpoints without an embedded MTP head; empty = embedded head.
SPEC_FLAGS=()
if [[ "$MTP" == "on" ]]; then
    SPEC_FLAGS=(--spec-type draft-mtp --spec-draft-n-max "$SPEC_DRAFT_N_MAX")
    if [[ -n "$MTP_MODEL" ]]; then
        if [[ ! -f "$MTP_MODEL" ]]; then
            echo "Error: MTP draft model not found: $MTP_MODEL" >&2
            echo "Check MTP_MODEL in the preset file: $_PRESET_FILE" >&2
            exit 1
        fi
        SPEC_FLAGS+=(--model-draft "$MTP_MODEL")
    fi
fi

# -- Reasoning format + thinking budget (optional) ---------------------------------
# The budget caps THINKING tokens only (llama.cpp force-closes the think block),
# reserving the rest of the completion cap for the actual answer — an uncapped
# thinker can otherwise burn the whole max_tokens on reasoning and return an
# empty answer (found live: 8192 completion tokens, zero content).
# Caveat: --reasoning-budget only works when llama.cpp detects the template's
# think tags (check /props: reasoning_format must not be "none"). Templates with
# custom tags (e.g. K2-Horizon's <ifm|think>) make it a silent no-op — use
# REASONING_EFFORT there instead (the template picks a shorter think mode).
REASONING_FLAGS=()
[[ -n "$REASONING_FORMAT" ]] && REASONING_FLAGS+=(--reasoning-format "$REASONING_FORMAT")
[[ -n "$REASONING_BUDGET" ]] && REASONING_FLAGS+=(--reasoning-budget "$REASONING_BUDGET")
[[ -n "$REASONING_EFFORT" ]] && REASONING_FLAGS+=(--reasoning-effort "$REASONING_EFFORT")

# -- Embedding/reranking flags (for RAG servers) ----------------------------------
EMBED_FLAGS=()
[[ "$EMBEDDINGS" == "on" || "$EMBEDDINGS" == "yes" ]] && EMBED_FLAGS+=(--embeddings)
[[ "$RERANKING" == "on" || "$RERANKING" == "yes" ]] && EMBED_FLAGS+=(--reranking --embeddings)
[[ -n "$POOLING" ]] && EMBED_FLAGS+=(--pooling "$POOLING")

# -- GPU visibility ----------------------------------------------------------------
# Device comes from the preset catalog (name mode) or the .conf (file mode):
#   "0" / "1"  pin to that card
#   "0,1"      tensor-split across both cards (TENSOR_SPLIT from the conf if set)
#   ""         name mode: CPU-only (GPU_LAYERS forced to 0)
#              file mode: legacy — all visible cards, split by tensor
# SPLIT_MODE default "none" means "don't pass the flag" (single card); on a
# multi-card launch "none" must pick a real mode — and that mode is tensor
# where the build supports it, not layer: layer split pipelines layers per
# card, which leaves decode bandwidth unpooled at batch 1 (dual-R9700
# writeup: 19→29 tok/s from tensor split + targeted build). Older builds
# without tensor support fall back to layer. SPLIT_MODE=layer stays
# available explicitly for mismatched cards. The --help probe runs only when
# a multi-card launch actually needs the mode.
_SPLIT_MULTI=""
if [[ "$GPU_LAYERS" != "0" ]] && { [[ -n "$_GPU" && "$_GPU" == *,* ]] || { [[ -z "$_GPU" ]] && [[ "$MODE" != "name" ]]; }; }; then
    _SPLIT_MULTI="$SPLIT_MODE"
    if [[ "$_SPLIT_MULTI" == "none" ]]; then
        _LLAMA_HELP="$("$LLAMA_BIN" --help 2>&1 || true)"
        if grep -q "split-mode.*tensor" <<< "$_LLAMA_HELP"; then
            _SPLIT_MULTI="tensor"
        else
            _SPLIT_MULTI="layer"
        fi
    fi
fi
MULTI_GPU_FLAGS=()
if [[ -z "$_GPU" ]]; then
    if [[ "$MODE" == "name" || "$GPU_LAYERS" == "0" ]]; then
        GPU_LAYERS="0"
        [[ -n "$_DEVICE_ENV" ]] && export "${_DEVICE_ENV}="
    else
        MULTI_GPU_FLAGS=(--split-mode "$_SPLIT_MULTI")
        [[ -n "$TENSOR_SPLIT" ]] && MULTI_GPU_FLAGS+=(--tensor-split "$TENSOR_SPLIT")
    fi
elif [[ "$_GPU" == *,* ]]; then
    [[ -n "$_DEVICE_ENV" ]] && export "${_DEVICE_ENV}=${_GPU}"
    if [[ "$GPU_LAYERS" != "0" ]]; then
        MULTI_GPU_FLAGS=(--split-mode "$_SPLIT_MULTI")
        [[ -n "$TENSOR_SPLIT" ]] && MULTI_GPU_FLAGS+=(--tensor-split "$TENSOR_SPLIT")
    fi
else
    [[ -n "$_DEVICE_ENV" ]] && export "${_DEVICE_ENV}=${_GPU}"
fi
export GPU_MAX_HW_QUEUES="${GPU_MAX_HW_QUEUES:-1}"
# Pin the vision media marker so external consumers (e.g. a probed jevify
# recipe) survive a process restart — llama.cpp draws a random one otherwise.
[[ -n "$MEDIA_MARKER" ]] && export LLAMA_MEDIA_MARKER="$MEDIA_MARKER"

# -- Thread count --------------------------------------------------------------------
THREAD_FLAGS=()
[[ -n "$THREADS" && "$THREADS" != "-1" ]] && THREAD_FLAGS=(--threads "$THREADS")

# -- Parallel slots (optional, e.g. swarm workers) -----------------------------------
PARALLEL_FLAGS=()
[[ -n "$PARALLEL" ]] && PARALLEL_FLAGS=(--parallel "$PARALLEL")

# -- Alias ---------------------------------------------------------------------------
ALIAS_FLAGS=(--alias "$_ALIAS")

# -- Model loading mode ----------------------------------------------------------------
# MMAP=off loads weights straight into RAM/VRAM instead of memory-mapping —
# mmap has been the slow/hanging load path on ROCm (the dual-R9700 writeup's
# multi-minute loads and model-load hangs). The flag was renamed across
# llama.cpp versions: --load-mode none (current) vs --no-mmap (older builds)
# — probe the binary's help once at launch.
MMAP_FLAGS=()
if [[ "$MMAP" == "off" ]]; then
    _LLAMA_HELP="${_LLAMA_HELP:-$("$LLAMA_BIN" --help 2>&1 || true)}"
    if grep -q -- "--load-mode" <<< "$_LLAMA_HELP"; then
        MMAP_FLAGS=(--load-mode none)
    else
        MMAP_FLAGS=(--no-mmap)
    fi
fi

# -- Assemble the command -------------------------------------------------------------
# shellcheck disable=SC2206 # EXTRA_ARGS is a conf string, word-split on purpose
CMD=("$LLAMA_BIN"
    --model "$MODEL_PATH"
    --host "$HOST"
    --port "$PORT"
    --ctx-size "$CTX_SIZE"
    --n-gpu-layers "$GPU_LAYERS"
    "${MULTI_GPU_FLAGS[@]}"
    "${MMAP_FLAGS[@]}"
    --temp "$TEMP" --top-k "$TOP_K" --top-p "$TOP_P" --min-p "$MIN_P"
    --presence-penalty "$PRESENCE_PENALTY" --repeat-penalty "$REPEAT_PENALTY"
    --batch-size "$BATCH_SIZE" --ubatch-size "$UBATCH_SIZE"
    --cache-type-k "$CACHE_TYPE_K" --cache-type-v "$CACHE_TYPE_V"
    --flash-attn "$FLASH_ATTN"
    "${VISION_FLAGS[@]}"
    "${SPEC_FLAGS[@]}"
    "${REASONING_FLAGS[@]}"
    "${TEMPLATE_FLAGS[@]}"
    "${EMBED_FLAGS[@]}"
    "${THREAD_FLAGS[@]}"
    "${PARALLEL_FLAGS[@]}"
    "${ALIAS_FLAGS[@]}"
    --metrics
    "${extra_args[@]}")

echo "-------------------------------------------------------"
echo "  MODEL: $(basename "$MODEL_PATH")"
echo "  preset: $PRESET_NAME ($MODE mode)  port: $HOST:$PORT  gpu: ${_GPU:-$([[ "$MODE" == "name" ]] && echo cpu || echo all)}"
echo "  bin: $(basename "$LLAMA_BIN")  pin: $_DEVICE_ENV"
echo "  ctx: $CTX_SIZE  layers: $GPU_LAYERS  kv: $CACHE_TYPE_K/$CACHE_TYPE_V"
echo "  alias: $_ALIAS"
[[ ${#VISION_FLAGS[@]} -gt 0 ]] && echo "  vision: $(basename "$MMPROJ")"
[[ "$MTP" == "on" ]] && echo "  mtp: draft-mtp, n-max=$SPEC_DRAFT_N_MAX${MTP_MODEL:+  draft: $(basename "$MTP_MODEL")}"
[[ ${#EMBED_FLAGS[@]} -gt 0 ]] && echo "  mode: ${EMBED_FLAGS[*]}"
echo "-------------------------------------------------------"

fi

if [[ "$DRY_RUN" == "1" ]]; then
    [[ "$WHISPER" != "on" && "$WHISPER" != "yes" && -n "${_GPU}" ]] && echo "${_DEVICE_ENV}=${_GPU}"
    printf '%q ' "${CMD[@]}"; echo
    exit 0
fi

# -- Graceful shutdown ------------------------------------------------------------------
LLAMA_PID=""
cleanup() {
    echo -e "\n[!] Shutting down server ($PRESET_NAME)..."
    if [[ -n "$LLAMA_PID" ]]; then
        # Grace first: SIGTERM lets llama.cpp release VRAM cleanly; SIGKILL only
        # via a 5s background watchdog, cancelled if the server exits in time.
        kill -TERM "$LLAMA_PID" 2>/dev/null || true
        ( for ((i=0; i<50; i++)); do
              kill -0 "$LLAMA_PID" 2>/dev/null || exit 0
              sleep 0.1
          done
          kill -KILL "$LLAMA_PID" 2>/dev/null || true ) &
        local _wd=$!
        wait "$LLAMA_PID" 2>/dev/null || true
        kill "$_wd" 2>/dev/null || true; wait "$_wd" 2>/dev/null || true
    fi
    echo "[*] Stopped."
    exit 0
}
trap cleanup SIGINT SIGTERM

"${CMD[@]}" &
LLAMA_PID=$!
wait "$LLAMA_PID"
