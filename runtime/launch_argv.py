"""launch_argv — translate a preset .conf into non-llama argv + env.

The preset conf stays the canonical store (one KEY=VALUE set for every
backend); this module is the per-backend renderer the launcher hands off to
when the preset's binary has registry type vllm/radiance/saber (llama argv
stays in scripts/start-model.sh). Switching a preset's binary to another
backend type is therefore the translation: shared keys land in each backend's
own flags, honored-nowhere keys stay in the conf, inert, and every dropped key
is named in a warning so the admin sees exactly what the switch suspends.

Stdlib-only: start-model.sh runs this with the system python3.

CLI (name mode via start-model.sh; --dry-run prints instead of exec):

    launch_argv.py --conf FILE --type {vllm,radiance,saber} --binary PATH
                   --device-env VAR --host H --port P --gpu LIST
                   --alias NAME [--dry-run]
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import sys

# Keys this renderer consumes (both backends unless noted). Everything else a
# conf may carry is llama-only and dropped with a warning when set.
_KNOWN_LLAMA_ONLY = (
    "GPU_LAYERS", "TEMP", "TOP_K", "TOP_P", "MIN_P", "PRESENCE_PENALTY",
    "REPEAT_PENALTY", "BATCH_SIZE", "UBATCH_SIZE", "FLASH_ATTN", "SPLIT_MODE",
    "TENSOR_SPLIT", "MMAP", "CACHE_TYPE_K", "CACHE_TYPE_V", "MMPROJ",
    "MMPROJ_OFFLOAD", "MTP", "MTP_MODEL", "SPEC_DRAFT_N_MAX", "THREADS",
    "JINJA", "EMBEDDINGS", "RERANKING", "POOLING", "REASONING_FORMAT",
    "REASONING_BUDGET", "REASONING_EFFORT", "WHISPER", "MEDIA_MARKER",
)
# Slot keys the conf may carry (owned by the catalog/caller, never flags).
_SLOT_KEYS = ("PORT", "HOST", "ALIAS", "VISIBLE_DEVICES", "LLAMA_BIN",
              "DEVICE_ENV", "SERVER")

_REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")


def parse_conf(path: str) -> dict[str, str]:
    """KEY=VALUE lines; inline comments stripped, $ORCH_MODELS/$JAYNET_MODELS
    expanded textually — mirrors scripts/start-model.sh's parser."""
    models = os.environ.get("ORCH_MODELS") or os.environ.get("JAYNET_MODELS") or ""
    out: dict[str, str] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            key, sep, val = line.partition("=")
            if not sep or not key.strip() or key.strip().startswith("#"):
                continue
            val = val.split("#", 1)[0].strip()
            if len(val) >= 2 and val[0] in ("'", '"') and val[-1] == val[0]:
                val = val[1:-1]
            for var in ("${ORCH_MODELS}", "$ORCH_MODELS",
                        "${JAYNET_MODELS}", "$JAYNET_MODELS"):
                val = val.replace(var, models)
            out[key.strip()] = val
    return out


def _saber_occamy_paths(conf: dict[str, str]) -> dict[str, str]:
    """Validate Occamy pack layout (self-contained W4A8 or legacy 4-dir FP8)."""
    w4a8 = (conf.get("OCCAMY_W4A8_PACK") or "").strip()
    layers = (conf.get("OCCAMY_LAYERS") or "").strip()
    globals_dir = (conf.get("OCCAMY_GLOBALS") or "").strip()
    if w4a8 or (not layers and not globals_dir):
        pack = w4a8 or (conf.get("MODEL_PATH") or "").strip()
        checkpoint = (conf.get("OCCAMY_CHECKPOINT") or "").strip() or pack
        if not pack or not os.path.isdir(pack):
            raise ValueError(
                f"saber Occamy W4A8 pack directory not found: {pack or '<unset>'}")
        for relative in ("manifest.json", "rank0/dense.pack",
                         "rank1/dense.pack", "shared/dense.pack"):
            if not os.path.isfile(os.path.join(pack, relative)):
                raise ValueError(
                    f"saber Occamy W4A8 pack file not found: {pack}/{relative}")
        if not os.path.isdir(checkpoint):
            raise ValueError(f"saber Occamy checkpoint not found: {checkpoint}")
        for relative in ("config.json", "tokenizer.json", "chat_template.jinja"):
            if not os.path.isfile(os.path.join(checkpoint, relative)):
                raise ValueError(
                    f"saber Occamy checkpoint file not found: {checkpoint}/{relative}")
        return {"OCCAMY_W4A8_PACK": pack, "OCCAMY_CHECKPOINT": checkpoint}

    paths = {
        "OCCAMY_FP8": (conf.get("MODEL_PATH") or "").strip(),
        "OCCAMY_LAYERS": layers,
        "OCCAMY_GLOBALS": globals_dir,
        "OCCAMY_CHECKPOINT": (conf.get("OCCAMY_CHECKPOINT") or "").strip(),
    }
    for key, path in paths.items():
        if not path or not os.path.isdir(path):
            raise ValueError(f"saber Occamy directory not found: {key}={path or '<unset>'}")
    if not os.path.isfile(os.path.join(paths["OCCAMY_CHECKPOINT"], "config.json")):
        raise ValueError("saber Occamy checkpoint has no config.json")
    return paths


def _validate_occamy_mtp(mtp: str) -> None:
    """Accept either a standalone BF16 .safetensors file or a W4A8 MTP pack dir."""
    if not mtp:
        return
    if os.path.isdir(mtp):
        for relative in ("manifest.json", "rank0/dense.pack",
                         "rank1/dense.pack", "shared/dense.pack"):
            if not os.path.isfile(os.path.join(mtp, relative)):
                raise ValueError(
                    f"saber Occamy MTP pack file not found: {mtp}/{relative}")
        return
    if not os.path.isfile(mtp):
        raise ValueError(f"saber Occamy MTP file not found: {mtp}")


def _saber_occamy_env(conf: dict[str, str], cards: list[str], *, host: str,
                      port: str, alias: str) -> dict[str, str]:
    """Validate Occamy's packs and render its native launcher env."""
    if len(cards) != 2:
        raise ValueError("saber Occamy needs two consecutive GPUs (TP=2)")
    try:
        first, second = (int(c) for c in cards)
    except ValueError:
        raise ValueError("saber Occamy needs two consecutive GPUs (TP=2)") from None
    if second != first + 1:
        raise ValueError("saber Occamy needs two consecutive GPUs (TP=2)")
    paths = _saber_occamy_paths(conf)
    mtp = (conf.get("MTP_MODEL") or "").strip()
    _validate_occamy_mtp(mtp)
    max_requests = conf.get("MAX_NUM_SEQS") or "1"
    if mtp and max_requests != "1":
        raise ValueError("saber Occamy MTP needs MAX_NUM_SEQS=1")
    repo = (conf.get("SABER_REPO") or "").strip()
    binary = (conf.get("SABER_BIN") or "").strip()
    if repo and not os.path.isdir(repo):
        raise ValueError(f"saber Occamy repository not found: {repo}")
    if binary and not os.path.isfile(binary):
        raise ValueError(f"saber Occamy binary not found: {binary}")
    env = {
        "PORT": str(port), "HOST": host, "SABER_MODEL": "occamy",
        **paths, "OCCAMY_MTP": mtp,
        "MODEL": alias or "occamy-1.0", "CNAME": f"saber-jaynet-{port}",
        "HIP_DEVICES": ",".join(cards), "DEVICE": str(first),
        "MAX_REQUESTS": max_requests,
        "SPEC_DEPTH": conf.get("SPEC_DRAFT_N_MAX") or "1",
    }
    if repo:
        env["SABER_REPO"] = repo
    if binary:
        env["SABER_BIN"] = binary
    if conf.get("CTX_SIZE"):
        env["MAX_CTX"] = conf["CTX_SIZE"]
    return env


def _saber_ripple_env(conf: dict[str, str], cards: list[str], *, host: str,
                      port: str, alias: str) -> dict[str, str]:
    """Validate the Ripple fork's TP2 packs and render its launcher env."""
    if len(cards) != 2:
        raise ValueError("saber Ripple needs two GPUs (TP=2)")
    model = (conf.get("MODEL_PATH") or "").strip()
    draft = (conf.get("MTP_MODEL") or "").strip()
    checkpoint = (conf.get("RIPPLE_CHECKPOINT") or "").strip()
    repo = (conf.get("SABER_REPO") or "").strip()
    if not draft or not checkpoint:
        raise ValueError("saber Ripple needs MTP_MODEL and RIPPLE_CHECKPOINT")
    if repo and not os.path.isdir(repo):
        raise ValueError(f"saber Ripple repository not found: {repo}")
    for pack in (model, draft):
        if not os.path.isdir(pack):
            raise ValueError(f"saber Ripple pack directory not found: {pack}")
        for relative in ("manifest.json", "rank0.pack", "rank1.pack"):
            if not os.path.isfile(os.path.join(pack, relative)):
                raise ValueError(f"saber Ripple pack file not found: {pack}/{relative}")
    if not os.path.isdir(checkpoint):
        raise ValueError(f"saber Ripple checkpoint not found: {checkpoint}")
    for relative in ("config.json", "tokenizer.json", "chat_template.jinja"):
        if not os.path.isfile(os.path.join(checkpoint, relative)):
            raise ValueError(f"saber Ripple checkpoint file not found: {checkpoint}/{relative}")
    if (conf.get("MAX_NUM_SEQS") or "1") != "1":
        raise ValueError("saber Ripple currently serves one request at a time")
    env = {
        "PORT": str(port), "HOST": host, "SABER_MODEL": "ripple",
        "RIPPLE_PACK": model, "RIPPLE_DRAFT": draft,
        "RIPPLE_CHECKPOINT": checkpoint, "SERVED_NAME": alias or "Ripple-65B-Preview",
        "CNAME": f"saber-jaynet-{port}", "HIP_DEVICES": ",".join(cards),
    }
    if repo:
        env["SABER_REPO"] = repo
    if conf.get("CTX_SIZE"):
        env["MAX_CTX"] = conf["CTX_SIZE"]
    return env


def _saber_inkling_env(conf: dict[str, str], cards: list[str], *, host: str,
                       port: str, alias: str) -> dict[str, str]:
    """Validate the self-contained Inkling 2 Mini TP2 pack and launcher env."""
    if len(cards) != 2:
        raise ValueError("saber Inkling needs two GPUs (TP=2)")
    model = (conf.get("MODEL_PATH") or "").strip()
    repo = (conf.get("SABER_REPO") or "").strip()
    binary = (conf.get("SABER_BIN") or "").strip()
    if repo and not os.path.isdir(repo):
        raise ValueError(f"saber Inkling repository not found: {repo}")
    if binary and not os.path.isfile(binary):
        raise ValueError(f"saber Inkling binary not found: {binary}")
    if not os.path.isdir(model):
        raise ValueError(f"saber Inkling pack directory not found: {model}")
    for relative in ("manifest.json", "base/model.safetensors.index.json",
                     "base/config.json", "base/generation_config.json",
                     "base/tokenizer.json", "base/chat_template.jinja",
                     "rank0/dense.json", "rank1/dense.json", "shared/dense.json",
                     "draft/manifest.json", "trunk8/manifest.json"):
        if not os.path.isfile(os.path.join(model, relative)):
            raise ValueError(f"saber Inkling pack file not found: {model}/{relative}")
    env = {
        "PORT": str(port), "HOST": host, "SABER_MODEL": "inkling",
        "INK_PACK": model, "MODEL": alias or "Inkling-2-Mini",
        "CNAME": f"saber-jaynet-{port}", "HIP_DEVICES": ",".join(cards),
        "MAX_SEQS": conf.get("MAX_NUM_SEQS") or "1",
    }
    if repo:
        env["SABER_REPO"] = repo
    if binary:
        env["SABER_BIN"] = binary
    if conf.get("CTX_SIZE"):
        env["MAX_CTX"] = conf["CTX_SIZE"]
    return env


def _saber_kolibri_env(conf: dict[str, str], cards: list[str], *, host: str,
                       port: str, alias: str) -> dict[str, str]:
    """Validate the Kolibri fork's TP2 pack and render its launcher env."""
    if len(cards) != 2:
        raise ValueError("saber Kolibri needs two GPUs (TP=2)")
    model = (conf.get("MODEL_PATH") or "").strip()
    checkpoint = (conf.get("KOLIBRI_CHECKPOINT") or "").strip() or model
    repo = (conf.get("SABER_REPO") or "").strip()
    if repo and not os.path.isdir(repo):
        raise ValueError(f"saber Kolibri repository not found: {repo}")
    if not os.path.isdir(model):
        raise ValueError(f"saber Kolibri pack directory not found: {model}")
    for relative in ("manifest.json", "rank0.pack", "rank1.pack"):
        if not os.path.isfile(os.path.join(model, relative)):
            raise ValueError(f"saber Kolibri pack file not found: {model}/{relative}")
    if not os.path.isdir(checkpoint):
        raise ValueError(f"saber Kolibri checkpoint not found: {checkpoint}")
    for relative in ("config.json", "tokenizer.json", "chat_template.jinja"):
        if not os.path.isfile(os.path.join(checkpoint, relative)):
            raise ValueError(f"saber Kolibri checkpoint file not found: {checkpoint}/{relative}")
    if (conf.get("MAX_NUM_SEQS") or "1") != "1":
        raise ValueError("saber Kolibri currently serves one request at a time")
    env = {
        "PORT": str(port), "HOST": host, "SABER_MODEL": "kolibri",
        "KOLIBRI_PACK": model, "KOLIBRI_CHECKPOINT": checkpoint,
        "SERVED_NAME": alias or "Kolibri-1", "CNAME": f"saber-jaynet-{port}",
        "HIP_DEVICES": ",".join(cards), "MAX_ROWS": conf.get("MAX_ROWS") or "256",
    }
    if repo:
        env["SABER_REPO"] = repo
    if conf.get("CTX_SIZE"):
        env["MAX_CTX"] = conf["CTX_SIZE"]
    return env


def _saber_daisyrose_env(conf: dict[str, str], cards: list[str], *, host: str,
                         port: str, alias: str) -> dict[str, str]:
    """Validate the DaisyRose fork's TP2 pack and render its launcher env."""
    if len(cards) != 2:
        raise ValueError("saber DaisyRose needs two GPUs (TP=2)")
    model = (conf.get("MODEL_PATH") or "").strip()
    checkpoint = (conf.get("DAISY_CHECKPOINT") or "").strip() or model
    repo = (conf.get("SABER_REPO") or "").strip()
    binary = (conf.get("SABER_BIN") or "").strip()
    if repo and not os.path.isdir(repo):
        raise ValueError(f"saber DaisyRose repository not found: {repo}")
    if binary and not os.path.isfile(binary):
        raise ValueError(f"saber DaisyRose binary not found: {binary}")
    if not os.path.isdir(model):
        raise ValueError(f"saber DaisyRose pack directory not found: {model}")
    for relative in ("manifest.json", "rank0.pack", "rank1.pack"):
        if not os.path.isfile(os.path.join(model, relative)):
            raise ValueError(f"saber DaisyRose pack file not found: {model}/{relative}")
    if not os.path.isdir(checkpoint):
        raise ValueError(f"saber DaisyRose checkpoint not found: {checkpoint}")
    for relative in ("config.json", "tokenizer.json", "chat_template.jinja"):
        if not os.path.isfile(os.path.join(checkpoint, relative)):
            raise ValueError(
                f"saber DaisyRose checkpoint file not found: {checkpoint}/{relative}")
    if (conf.get("MAX_NUM_SEQS") or "1") != "1":
        raise ValueError("saber DaisyRose currently serves one request at a time")
    env = {
        "PORT": str(port), "HOST": host, "SABER_MODEL": "daisyrose",
        "DAISY_PACK": model, "DAISY_CHECKPOINT": checkpoint,
        "SERVED_NAME": alias or "DaisyRose-27B", "CNAME": f"saber-jaynet-{port}",
        "HIP_DEVICES": ",".join(cards), "MAX_SEQS": "1",
    }
    if repo:
        env["SABER_REPO"] = repo
    if binary:
        env["SABER_BIN"] = binary
    if conf.get("CTX_SIZE"):
        env["MAX_CTX"] = conf["CTX_SIZE"]
    return env


def _saber_flashnext_env(conf: dict[str, str], cards: list[str], *, host: str,
                         port: str, alias: str) -> dict[str, str]:
    """Validate the Flash-Next TP2 pack and render its launcher env."""
    model = (conf.get("MODEL_PATH") or "").strip()
    if len(cards) != 2:
        raise ValueError("saber Flash-Next needs two GPUs (TP=2)")
    if not os.path.isdir(model):
        raise ValueError(f"saber Flash-Next pack directory not found: {model}")
    for relative in ("manifest.json", "rank0/trunk8.pack", "rank1/trunk8.pack"):
        if not os.path.isfile(os.path.join(model, relative)):
            raise ValueError(f"saber Flash-Next pack file not found: {model}/{relative}")
    repo = (conf.get("SABER_REPO") or "").strip()
    binary = (conf.get("SABER_BIN") or "").strip()
    if repo and not os.path.isdir(repo):
        raise ValueError(f"saber Flash-Next repository not found: {repo}")
    if binary and not os.path.isfile(binary):
        raise ValueError(f"saber Flash-Next binary not found: {binary}")
    env = {
        "PORT": str(port), "HOST": host, "SABER_MODEL": "flashnext",
        "PACK": model, "SABER_NVME": os.path.dirname(os.path.dirname(
            os.path.abspath(model))),
        "MODEL": alias or "Qwen3.8-Flash-Next",
        "CNAME": f"saber-jaynet-{port}", "HIP_DEVICES": ",".join(cards),
    }
    if repo:
        env["SABER_REPO"] = repo
    if binary:
        env["SABER_BIN"] = binary
    if conf.get("CTX_SIZE"):
        env["MAX_CTX"] = conf["CTX_SIZE"]
    return env


def _is_fitq_src(path: str) -> bool:
    """True when path is a .fitq file or a directory holding *.fitq without manifest.json."""
    if not path:
        return False
    if os.path.isfile(path) and path.endswith(".fitq"):
        return True
    if os.path.isdir(path) and not os.path.isfile(os.path.join(path, "manifest.json")):
        return any(name.endswith(".fitq") for name in os.listdir(path))
    return False


def dense_saber_fitq(path: str) -> bool:
    """Dense 27B Saber materializes and requantizes FITQ records at boot."""
    try:
        conf = parse_conf(path)
        return (conf.get("SERVER") == "saber"
                and (conf.get("SABER_MODEL") or "27b") == "27b"
                and _is_fitq_src(conf.get("MODEL_PATH", "")))
    except (OSError, ValueError):
        return False


def _is_exl3_src(path: str) -> bool:
    """True when path is a native EXL3 checkpoint directory (config.json with quant_method=exl3)."""
    cfg = os.path.join(path, "config.json")
    if not (path and os.path.isdir(path) and os.path.isfile(cfg)
            and not os.path.isfile(os.path.join(path, "manifest.json"))):
        return False
    try:
        with open(cfg, encoding="utf-8") as f:
            return '"exl3"' in f.read(65536)
    except OSError:
        return False


def _saber_nvme_root(model: str, conf: dict[str, str]) -> str:
    """Resolve SABER_NVME root from conf or by stripping /models/... or /saber-packs/..."""
    explicit = (conf.get("SABER_NVME") or "").strip()
    if explicit:
        return explicit
    abs_path = os.path.abspath(model)
    for marker in (f"{os.sep}models{os.sep}", f"{os.sep}saber-packs{os.sep}"):
        idx = abs_path.rfind(marker)
        if idx > 0:
            return abs_path[:idx]
    return os.path.dirname(os.path.dirname(abs_path))


def _saber_qwen4_fitq_env(conf: dict[str, str], cards: list[str], *, host: str,
                          port: str, alias: str) -> dict[str, str]:
    """Validate Qwen4-35B-A3B native FITQ / EXL3 (+ optional DFlash2) env for TP=1 or TP=2."""
    if len(cards) not in (1, 2):
        raise ValueError("saber Qwen4 FITQ needs one GPU (TP=1) or two GPUs (TP=2)")
    model = (conf.get("MODEL_PATH") or "").strip()
    draft = (conf.get("MTP_MODEL") or "").strip()
    repo = (conf.get("SABER_REPO") or "").strip()
    binary = (conf.get("SABER_BIN") or "").strip()
    if repo and not os.path.isdir(repo):
        raise ValueError(f"saber Qwen4 repository not found: {repo}")
    if binary and not os.path.isfile(binary):
        raise ValueError(f"saber Qwen4 binary not found: {binary}")
    if os.path.isdir(model) and not os.path.isfile(os.path.join(model, "config.json")):
        raise ValueError(f"saber Qwen4 FITQ config.json not found: {model}/config.json")
    if draft and not (_is_fitq_src(draft)
                      or (os.path.isdir(draft)
                          and os.path.isfile(os.path.join(draft, "manifest.json")))):
        raise ValueError(f"saber Qwen4 DFlash2 drafter not found or invalid: {draft}")
    env = {
        "PORT": str(port), "HOST": host, "SABER_MODEL": "qwen4",
        "QWEN4_PACK": model, "PACK": model,
        "FN_DRAFT_PACK": draft, "USE_DFLASH2": "1" if draft else "0",
        "SABER_NVME": _saber_nvme_root(model, conf),
        "SERVED_NAME": alias or "qwen4-35b-a3b-fitq",
        "CNAME": f"saber-jaynet-{port}",
        "TP": str(len(cards)),
    }
    if len(cards) == 1:
        env["DEVICE"] = cards[0]
    else:
        env["HIP_DEVICES"] = ",".join(cards)
        env["SABER_ONE_PROC"] = (conf.get("SABER_ONE_PROC") or "1").strip()
    if repo:
        env["SABER_REPO"] = repo
    if binary:
        env["SABER_BIN"] = binary
    if conf.get("CTX_SIZE"):
        env["MAX_CTX"] = conf["CTX_SIZE"]
    return env


def _saber_qwen4_env(conf: dict[str, str], cards: list[str], *, host: str,
                     port: str, alias: str) -> dict[str, str]:
    """Validate the Qwen4-35B-A3B FITQ/EXL3 or legacy W4A8 + PLE packs and env."""
    model = (conf.get("MODEL_PATH") or "").strip()
    if _is_fitq_src(model) or _is_exl3_src(model):
        return _saber_qwen4_fitq_env(conf, cards, host=host, port=port, alias=alias)
    if len(cards) != 2:
        raise ValueError("saber Qwen4 needs two GPUs (TP=2)")
    draft = (conf.get("MTP_MODEL") or "").strip()
    repo = (conf.get("SABER_REPO") or "").strip()
    binary = (conf.get("SABER_BIN") or "").strip()
    if repo and not os.path.isdir(repo):
        raise ValueError(f"saber Qwen4 repository not found: {repo}")
    if binary and not os.path.isfile(binary):
        raise ValueError(f"saber Qwen4 binary not found: {binary}")
    if not os.path.isdir(model):
        raise ValueError(f"saber Qwen4 pack directory not found: {model or '<unset>'}")
    for relative in ("manifest.json", "rank0/dense.pack", "rank1/dense.pack",
                     "shared/dense.pack", "ple/ple_table.bin",
                     "ple/ple_index.json", "config.json", "tokenizer.json",
                     "chat_template.jinja"):
        if not os.path.isfile(os.path.join(model, relative)):
            raise ValueError(f"saber Qwen4 pack file not found: {model}/{relative}")
    if draft:
        if not os.path.isdir(draft):
            raise ValueError(f"saber Qwen4 DFlash2 pack directory not found: {draft}")
        for relative in ("manifest.json", "dflash2.pack", "config.json"):
            if not os.path.isfile(os.path.join(draft, relative)):
                raise ValueError(
                    f"saber Qwen4 DFlash2 pack file not found: {draft}/{relative}")
    env = {
        "PORT": str(port), "HOST": host, "SABER_MODEL": "qwen4",
        "QWEN4_PACK": model, "QWEN4_DFLASH2_PACK": draft,
        "USE_DFLASH2": "1" if draft else "0",
        "SERVED_NAME": alias or "qwen4-35b-a3b",
        "CNAME": f"saber-jaynet-{port}", "HIP_DEVICES": ",".join(cards),
        "MAX_REQUESTS": conf.get("MAX_NUM_SEQS") or "1",
    }
    if repo:
        env["SABER_REPO"] = repo
    if binary:
        env["SABER_BIN"] = binary
    if conf.get("CTX_SIZE"):
        env["MAX_CTX"] = conf["CTX_SIZE"]
    if conf.get("PREFIX_CACHE_MIB"):
        env["PREFIX_CACHE_MIB"] = conf["PREFIX_CACHE_MIB"]
    if conf.get("PLE_CACHE_MIB"):
        env["PLE_CACHE_MIB"] = conf["PLE_CACHE_MIB"]
    return env


def _saber_nemochonk_env(conf: dict[str, str], cards: list[str], *, host: str,
                         port: str, alias: str) -> dict[str, str]:
    """Validate a native FITQ 1.0/2.0 NemoChonk (Mistral 5) TP=2/EP=2 directory and render its env."""
    if len(cards) != 2:
        raise ValueError("saber NemoChonk needs two GPUs (TP=2)")
    model = (conf.get("MODEL_PATH") or "").strip()
    draft = (conf.get("MTP_MODEL") or "").strip()
    repo = (conf.get("SABER_REPO") or "").strip()
    binary = (conf.get("SABER_BIN") or "").strip()
    if repo and not os.path.isdir(repo):
        raise ValueError(f"saber NemoChonk repository not found: {repo}")
    if binary and not os.path.isfile(binary):
        raise ValueError(f"saber NemoChonk binary not found: {binary}")
    if not os.path.isdir(model):
        raise ValueError(f"saber NemoChonk model directory not found: {model}")
    if not (os.path.isfile(os.path.join(model, "model.fitq"))
            or os.path.isfile(os.path.join(model, "fitq_manifest.json"))):
        raise ValueError(
            f"saber NemoChonk model missing model.fitq/fitq_manifest.json: {model}")
    if not os.path.isfile(os.path.join(model, "tekken.json")):
        raise ValueError(f"saber NemoChonk model file not found: {model}/tekken.json")
    if not (os.path.isfile(os.path.join(model, "params.json"))
            or os.path.isfile(os.path.join(model, "config.json"))):
        raise ValueError(f"saber NemoChonk model missing params.json/config.json: {model}")
    if draft:
        if not os.path.isdir(draft):
            raise ValueError(f"saber NemoChonk DFlash2 directory not found: {draft}")
        if not (os.path.isfile(os.path.join(draft, "config.json"))
                or os.path.isfile(os.path.join(draft, "fitq_manifest.json"))):
            raise ValueError(
                f"saber NemoChonk DFlash2 missing config.json/fitq_manifest.json: {draft}")
    if (conf.get("MAX_NUM_SEQS") or "1") != "1":
        raise ValueError("saber NemoChonk currently serves one request at a time")
    env = {
        "PORT": str(port), "HOST": host, "SABER_MODEL": "nemochonk",
        "NEMOCHONK_MODEL": model, "MODEL": alias or "NemoChonk-Nano-95B-A7B-Preview",
        "CNAME": f"saber-jaynet-{port}", "HIP_DEVICES": ",".join(cards),
    }
    if draft:
        env["NEMOCHONK_DFLASH2"] = draft
    if repo:
        env["SABER_REPO"] = repo
    if binary:
        env["NEMOCHONK_BIN"] = binary
    if conf.get("CTX_SIZE"):
        env["MAX_CTX"] = conf["CTX_SIZE"]
    if conf.get("MAX_CHUNK"):
        env["MAX_CHUNK"] = conf["MAX_CHUNK"]
    return env


def _saber_27b_fitq_env(conf: dict[str, str], cards: list[str], *, host: str,
                        port: str, alias: str) -> dict[str, str]:
    """Validate a native 27B dense .fitq target (+ optional DFlash2 drafter) for TP=1/TP=2."""
    model = (conf.get("MODEL_PATH") or "").strip()
    draft = (conf.get("MTP_MODEL") or "").strip()
    repo = (conf.get("SABER_REPO") or "").strip()
    binary = (conf.get("SABER_BIN") or "").strip()
    if repo and not os.path.isdir(repo):
        raise ValueError(f"saber repository not found: {repo}")
    if binary and not os.path.isfile(binary):
        raise ValueError(f"saber binary not found: {binary}")
    if os.path.isdir(model):
        for relative in ("tokenizer.json", "chat_template.jinja"):
            if not os.path.isfile(os.path.join(model, relative)):
                raise ValueError(
                    f"saber 27B FITQ file not found: {model}/{relative}")
    if draft and not (_is_fitq_src(draft)
                      or (os.path.isdir(draft)
                          and os.path.isfile(os.path.join(draft, "rank0.pack")))):
        raise ValueError(f"saber 27B DFlash2 drafter not found or invalid: {draft}")
    native = conf.get("SABER_DENSE_FITQ", "0")
    if native not in ("0", "1"):
        raise ValueError("SABER_DENSE_FITQ must be 0 or 1")
    if native == "1" and draft:
        raise ValueError("SABER_DENSE_FITQ=1 requires a target-only 27B preset")
    env = {
        "PORT": str(port), "HOST": host,
        "PACK": model, "DRAFT": draft,
        "SABER_DENSE_FITQ": native,
        "MODEL": alias or "Qwen3.8", "CNAME": f"saber-jaynet-{port}",
    }
    if repo:
        env["SABER_REPO"] = repo
    if binary:
        env["SABER_BIN"] = binary
    if conf.get("CTX_SIZE"):
        env["MAX_CTX"] = conf["CTX_SIZE"]
    if conf.get("MAX_NUM_SEQS"):
        env["MAX_SEQS"] = conf["MAX_NUM_SEQS"]
    if len(cards) == 1:
        env["DEVICE"] = cards[0]
    else:
        env["HIP_DEVICES"] = ",".join(cards)
    return env


def _saber_env(conf: dict[str, str], cards: list[str], *, host: str,
               port: str, alias: str) -> dict[str, str]:
    """Validate a managed Saber pack and render its native launcher's env."""
    model = (conf.get("MODEL_PATH") or "").strip()
    if conf.get("SABER_MODEL") == "nemochonk":
        return _saber_nemochonk_env(conf, cards, host=host, port=port, alias=alias)
    if conf.get("SABER_MODEL") == "occamy":
        return _saber_occamy_env(conf, cards, host=host, port=port, alias=alias)
    if conf.get("SABER_MODEL") == "qwen4":
        return _saber_qwen4_env(conf, cards, host=host, port=port, alias=alias)
    if conf.get("SABER_MODEL") == "inkling":
        return _saber_inkling_env(conf, cards, host=host, port=port, alias=alias)
    if conf.get("SABER_MODEL") == "kolibri":
        return _saber_kolibri_env(conf, cards, host=host, port=port, alias=alias)
    if conf.get("SABER_MODEL") == "daisyrose":
        return _saber_daisyrose_env(conf, cards, host=host, port=port, alias=alias)
    if conf.get("SABER_MODEL") == "flashnext":
        return _saber_flashnext_env(conf, cards, host=host, port=port, alias=alias)
    if conf.get("SABER_MODEL") == "ripple":
        return _saber_ripple_env(conf, cards, host=host, port=port, alias=alias)

    if len(cards) not in (1, 2):
        raise ValueError("saber 27B needs one GPU (TP=1) or two GPUs (TP=2)")
    if _is_fitq_src(model):
        return _saber_27b_fitq_env(conf, cards, host=host, port=port, alias=alias)
    draft = (conf.get("MTP_MODEL") or "").strip()
    if not model or not draft:
        raise ValueError("saber needs MODEL_PATH (target pack directory) and "
                         "MTP_MODEL (DFlash2 pack directory)")
    if not os.path.isdir(model) or not os.path.isdir(draft):
        raise ValueError(f"saber pack directory not found: {model} or {draft}")
    if os.path.dirname(os.path.abspath(model)) != os.path.dirname(os.path.abspath(draft)):
        raise ValueError("saber target and DFlash2 packs must share one parent directory")
    tp1 = len(cards) == 1
    for pack in (model, draft):
        if ("-tp1-" in os.path.basename(pack)) != tp1:
            raise ValueError("saber TP=1 needs -tp1- packs; TP=2 needs the two-rank packs")
        ranks = ("rank0.pack",) if tp1 else ("rank0.pack", "rank1.pack")
        for rank in ranks:
            if not os.path.isfile(os.path.join(pack, rank)):
                raise ValueError(f"saber pack file not found: {pack}/{rank}")
    repo = (conf.get("SABER_REPO") or "").strip()
    binary = (conf.get("SABER_BIN") or "").strip()
    if repo and not os.path.isdir(repo):
        raise ValueError(f"saber repository not found: {repo}")
    if binary and not os.path.isfile(binary):
        raise ValueError(f"saber binary not found: {binary}")
    env = {
        "PORT": str(port), "HOST": host,
        "SABER_PACKS": os.path.dirname(os.path.abspath(model)),
        "TIER": os.path.basename(model), "DRAFT": os.path.basename(draft),
        "MODEL": alias or "Qwen3.8", "CNAME": f"saber-jaynet-{port}",
    }
    if repo:
        env["SABER_REPO"] = repo
    if binary:
        env["SABER_BIN"] = binary
    if conf.get("CTX_SIZE"):
        env["MAX_CTX"] = conf["CTX_SIZE"]
    if conf.get("MAX_NUM_SEQS"):
        env["MAX_SEQS"] = conf["MAX_NUM_SEQS"]
    if tp1:
        env["DEVICE"] = cards[0]
    else:
        env["HIP_DEVICES"] = ",".join(cards)
    return env


def build_argv(backend: str, conf: dict[str, str], *, binary: str,
               device_env: str, host: str, port: str, gpu: str,
               alias: str) -> tuple[list[str], dict[str, str], list[str]]:
    """(argv, env, warnings) for backend ∈ {vllm, radiance, saber}.

    gpu is the catalog placement: "" = CPU (refused — all are GPU engines),
    "0" = pin one card, "0,1" = spread over two cards. env carries the
    backend's device pinning; warnings name every dropped key.
    """
    if backend not in ("vllm", "radiance", "saber"):
        raise ValueError(f"unknown backend {backend!r}")
    gpu = (gpu or "").strip()
    if not gpu:
        raise ValueError(f"{backend} is a GPU engine — the preset's device "
                         "may not be empty (CPU); pick a llama binary instead")
    model = (conf.get("MODEL_PATH") or "").strip()
    if not model:
        raise ValueError("MODEL_PATH may not be empty")
    if backend != "saber" and not os.path.exists(model) and not _REPO_RE.match(model):
        raise ValueError(f"model not found: {model} (not a filesystem path, not an "
                         "owner/name HF repo id)")

    warns: list[str] = []
    for key in _KNOWN_LLAMA_ONLY:
        saber_key = backend == "saber" and (
            key == "MTP_MODEL"
            or (conf.get("SABER_MODEL") == "occamy" and key == "SPEC_DRAFT_N_MAX"))
        if conf.get(key) and not saber_key:
            warns.append(f"{key} dropped: llama-only, no {backend} equivalent")
    extra = shlex.split(conf.get("EXTRA_ARGS") or "")
    cards = [c.strip() for c in gpu.split(",") if c.strip()]

    argv = [binary]
    env: dict[str, str] = {}
    if device_env and backend != "saber":
        env[device_env] = ",".join(cards)

    if backend == "vllm":
        argv += ["serve", model, "--host", host, "--port", str(port),
                 "--tensor-parallel-size", str(len(cards))]
        if conf.get("CTX_SIZE"):
            argv += ["--max-model-len", conf["CTX_SIZE"]]
        if conf.get("KV_CACHE_DTYPE"):
            argv += ["--kv-cache-dtype", conf["KV_CACHE_DTYPE"]]
        if conf.get("GPU_MEM_UTIL"):
            argv += ["--gpu-memory-utilization", conf["GPU_MEM_UTIL"]]
        if conf.get("MAX_NUM_SEQS"):
            argv += ["--max-num-seqs", conf["MAX_NUM_SEQS"]]
        if conf.get("TOOLS_TEMPLATE"):
            argv += ["--chat-template", conf["TOOLS_TEMPLATE"]]
        if alias:
            argv += ["--served-model-name", alias]
    elif backend == "radiance":
        argv += ["--model", model, "--host", host, "--port", str(port),
                 "--tp", str(len(cards))]
        if conf.get("CTX_SIZE"):
            argv += ["--max-model-len", conf["CTX_SIZE"]]
        if conf.get("KV_CACHE_DTYPE"):
            argv += ["--kv-cache-dtype", conf["KV_CACHE_DTYPE"]]
        if conf.get("MAX_NUM_SEQS"):
            argv += ["--max-num-seqs", conf["MAX_NUM_SEQS"]]
        if conf.get("GPU_MEM_UTIL"):
            warns.append("GPU_MEM_UTIL dropped: vllm-only, radiance budgets "
                         "memory itself (--gpu-headroom-mib via EXTRA_ARGS)")
        if conf.get("TOOLS_TEMPLATE"):
            warns.append("TOOLS_TEMPLATE dropped: a .rad container carries "
                         "its own chat template")
        if alias:
            warns.append(f"ALIAS {alias!r} not settable: radiance reports "
                         "its own model id (match served_id to it)")
    else:
        env = _saber_env(conf, cards, host=host, port=port, alias=alias)
        for key in ("KV_CACHE_DTYPE", "GPU_MEM_UTIL", "TOOLS_TEMPLATE"):
            if conf.get(key):
                warns.append(f"{key} dropped: no saber 27B equivalent")
    return argv + extra, env, warns


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--conf", required=True)
    ap.add_argument("--type", required=True, choices=("vllm", "radiance", "saber"),
                    dest="backend")
    ap.add_argument("--binary", required=True)
    ap.add_argument("--device-env", default="")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", default="8080")
    ap.add_argument("--parallel", default="")
    ap.add_argument("--gpu", default="")
    ap.add_argument("--alias", default="")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    try:
        conf = parse_conf(args.conf)
        if args.parallel:
            if not args.parallel.isdecimal() or int(args.parallel) < 1:
                raise ValueError("--parallel requires a positive integer")
            conf["MAX_NUM_SEQS"] = args.parallel
        cmd, env, warns = build_argv(
            args.backend, conf, binary=args.binary,
            device_env=args.device_env, host=args.host, port=args.port,
            gpu=args.gpu, alias=args.alias)
    except (ValueError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    print("-------------------------------------------------------")
    print(f"  MODEL: {os.path.basename(conf.get('MODEL_PATH', '?'))}")
    print(f"  backend: {args.backend}  port: {args.host}:{args.port}  "
          f"gpu: {args.gpu}")
    print(f"  bin: {os.path.basename(args.binary)}")
    for w in warns:
        print(f"  ! {w}")
    print("-------------------------------------------------------")
    if args.dry_run:
        for k, v in env.items():
            print(f"{k}={shlex.quote(v)}")
        print(shlex.join(cmd))
        return 0
    if not os.access(args.binary, os.X_OK):
        print(f"Error: server binary not executable: {args.binary}",
              file=sys.stderr)
        return 1
    os.execvpe(args.binary, cmd, {**os.environ, **env})
    return 0  # unreachable


if __name__ == "__main__":
    sys.exit(main())
