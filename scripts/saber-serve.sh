#!/usr/bin/env bash
# Run Saber natively, or attach to its detached container as a fallback.
# Env comes from runtime/launch_argv.py; extra argv goes to upstream's server.
set -uo pipefail

SABER_REPO="${SABER_REPO:-/srv/saber-jaynet-dev}"
SABER_MODEL="${SABER_MODEL:-27b}"
NATIVE_LAUNCHER="$SABER_REPO/tools/serve_27b_native.sh"
if [[ "$SABER_MODEL" == flashnext ]]; then
    NATIVE_LAUNCHER="${SABER_FLASHNEXT_LAUNCHER:-$SABER_REPO/tools/serve_flashnext_native.sh}"
elif [[ "$SABER_MODEL" == inkling ]]; then
    NATIVE_LAUNCHER="${SABER_INKLING_LAUNCHER:-$SABER_REPO/tools/serve_inkling_native.sh}"
elif [[ "$SABER_MODEL" == occamy ]]; then
    NATIVE_LAUNCHER="${SABER_OCCAMY_LAUNCHER:-$SABER_REPO/tools/serve_occamy_native.sh}"
elif [[ "$SABER_MODEL" == ripple ]]; then
    NATIVE_LAUNCHER="${SABER_RIPPLE_LAUNCHER:-$SABER_REPO/tools/ripple_serve_native.sh}"
elif [[ "$SABER_MODEL" == kolibri ]]; then
    NATIVE_LAUNCHER="${SABER_KOLIBRI_LAUNCHER:-$SABER_REPO/tools/kolibri_serve_native.sh}"
elif [[ "$SABER_MODEL" == daisyrose ]]; then
    NATIVE_LAUNCHER="${SABER_DAISYROSE_LAUNCHER:-$SABER_REPO/tools/serve_daisyrose_native.sh}"
elif [[ "$SABER_MODEL" == qwen4 ]]; then
    NATIVE_LAUNCHER="${SABER_QWEN4_LAUNCHER:-$SABER_REPO/tools/serve_qwen4_native.sh}"
elif [[ "$SABER_MODEL" == nemochonk ]]; then
    NATIVE_LAUNCHER="${SABER_NEMOCHONK_LAUNCHER:-$SABER_REPO/tools/serve_nemochonk_native.sh}"
fi
RUNTIME="${SABER_RUNTIME:-auto}"
if [[ "$RUNTIME" != auto && "$RUNTIME" != native && "$RUNTIME" != container ]]; then
    echo "saber: SABER_RUNTIME must be auto, native or container" >&2
    exit 1
fi

TP_ARGS=()
if [[ "$SABER_MODEL" == flashnext || "$SABER_MODEL" == inkling || "$SABER_MODEL" == occamy || "$SABER_MODEL" == ripple || "$SABER_MODEL" == kolibri || "$SABER_MODEL" == daisyrose || "$SABER_MODEL" == nemochonk ]]; then
    [[ "${HIP_DEVICES:-}" =~ ^[0-9]+,[0-9]+$ ]] \
        || { echo "saber: $SABER_MODEL needs HIP_DEVICES=<card,card> (TP=2)" >&2; exit 1; }
elif [[ "$SABER_MODEL" == qwen4 ]]; then
    if [[ "${HIP_DEVICES:-}" =~ ^[0-9]+,[0-9]+$ ]]; then
        :
    elif [[ "${DEVICE:-}" =~ ^[0-9]+$ ]]; then
        TP_ARGS=(--tp 1)
    else
        echo "saber: qwen4 needs HIP_DEVICES=<card,card> (TP=2) or DEVICE=<card> (TP=1)" >&2
        exit 1
    fi
elif [[ -n "${DEVICE:-}" ]]; then
    TP_ARGS=(--tp 1)
elif [[ -n "${HIP_DEVICES:-}" ]]; then
    TP_ARGS=(--tp 2)
else
    echo "saber: set DEVICE=<card> for TP=1 or HIP_DEVICES=<card,card> for TP=2" >&2
    exit 1
fi

if [[ "$RUNTIME" != container && -x "$NATIVE_LAUNCHER" ]]; then
    if ! grep -qF -- 'HOST=${HOST:-127.0.0.1}' "$NATIVE_LAUNCHER"; then
        echo "saber: native launcher lacks the loopback default: $NATIVE_LAUNCHER" >&2
        exit 1
    fi
    command -v setsid >/dev/null 2>&1 || { echo "saber: setsid not found" >&2; exit 1; }
    command -v python3 >/dev/null 2>&1 || { echo "saber: python3 not found" >&2; exit 1; }
    NATIVE_PID=""
    cleanup_native() {
        trap - EXIT TERM INT
        if [[ -n "$NATIVE_PID" ]]; then
            # JayNet stops with SIGTERM; Saber's graceful shutdown is SIGINT.
            kill -INT -- "-$NATIVE_PID" >/dev/null 2>&1 || true
            # Stay below ProcessManager's 5s grace; never leave TP ranks behind.
            for _ in {1..35}; do
                kill -0 -- "-$NATIVE_PID" >/dev/null 2>&1 || break
                sleep 0.1
            done
            # The launcher may exit before its TP ranks; check the whole group.
            kill -KILL -- "-$NATIVE_PID" >/dev/null 2>&1 || true
            wait "$NATIVE_PID" >/dev/null 2>&1 || true
        fi
    }
    trap cleanup_native EXIT
    trap 'exit 143' TERM
    trap 'exit 130' INT
    # Raise the soft NOFILE limit (systemd defaults to 1024 soft / 524288 hard;
    # multi-shard Saber models like Flash-Next's 131-shard checkpoint exceed 1024).
    ulimit -Sn 65536 2>/dev/null || true
    # A separate process group lets us interrupt both TP ranks without also
    # signaling this lifecycle wrapper or an unrelated server. Async shells
    # inherit SIGINT as ignored, so Python restores the default before exec.
    setsid --wait python3 -c \
        'import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_DFL); os.execvp(sys.argv[1], sys.argv[1:])' \
        "$NATIVE_LAUNCHER" "${TP_ARGS[@]}" --no-build "$@" &
    NATIVE_PID=$!
    wait "$NATIVE_PID"
    rc=$?
    exit "$rc"
fi
if [[ "$RUNTIME" == native || "$SABER_MODEL" == flashnext || "$SABER_MODEL" == inkling || "$SABER_MODEL" == occamy || "$SABER_MODEL" == ripple || "$SABER_MODEL" == kolibri || "$SABER_MODEL" == daisyrose || "$SABER_MODEL" == qwen4 || "$SABER_MODEL" == nemochonk ]]; then
    echo "saber: native launcher not executable: $NATIVE_LAUNCHER" >&2
    exit 1
fi

LAUNCHER="$SABER_REPO/tools/serve_27b.sh"
if [[ -z "$SABER_REPO" || ! -x "$LAUNCHER" ]]; then
    echo "saber: upstream launcher not executable: $LAUNCHER" >&2
    exit 1
fi
if ! grep -qF -- '--host ${HOST:-127.0.0.1} --port $PORT' "$LAUNCHER"; then
    echo "saber: upstream lacks the loopback-host patch; run build_tools.sh saber rocm" >&2
    exit 1
fi

CNAME="${CNAME:-saber-jaynet-${PORT:-8080}}"
CTR="${SABER_CONTAINER:-}"
if [[ -z "$CTR" ]]; then
    if command -v podman >/dev/null 2>&1; then
        CTR=podman
    elif command -v docker >/dev/null 2>&1; then
        CTR=docker
    else
        echo "saber: neither podman nor docker is installed" >&2
        exit 1
    fi
fi

LOG_PID=""
WAIT_PID=""
CLEANED=0
cleanup() {
    [[ "$CLEANED" == "1" ]] && return
    CLEANED=1
    trap - EXIT TERM INT
    "$LAUNCHER" "${TP_ARGS[@]}" stop >/dev/null 2>&1 || true
    [[ -z "$WAIT_PID" ]] || kill "$WAIT_PID" >/dev/null 2>&1 || true
    [[ -z "$LOG_PID" ]] || kill "$LOG_PID" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

# build_tools.sh's saber-loopback-host patch makes upstream honor HOST;
# clap rejects passing a duplicate --host here.
"$LAUNCHER" "${TP_ARGS[@]}" --no-build "$@"
rc=$?
[[ "$rc" == "0" ]] || exit "$rc"

"$CTR" logs -f "$CNAME" &
LOG_PID=$!
"$CTR" wait "$CNAME" &
WAIT_PID=$!
wait "$WAIT_PID"
rc=$?
engine_rc="$("$CTR" inspect -f '{{.State.ExitCode}}' "$CNAME" 2>/dev/null)"
if [[ ! "$engine_rc" =~ ^[0-9]+$ ]]; then
    engine_rc="$rc"
fi
exit "$engine_rc"
