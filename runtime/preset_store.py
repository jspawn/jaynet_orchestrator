"""DB-backed model preset catalog.

runtime.yaml's `models.presets` is the factory SEED: on first use the catalog
is imported into a SQLite DB — metadata (port/gpu/alias/served_id/vram/
strengths/role) plus the .conf launch values as text — and from then on the DB
is the live source of truth, edited via the admin UI. The DB content is layered
over `runtime.config["models"]` at startup and after every admin edit, so all
consumers (model.*, live_slot, the loop's prompt line) keep seeing the same
config shape. Conf bodies are materialized to real files under a cache dir on
every load, so start-model.sh and serve.* keep working on plain .conf paths.

`slots` maps a process/slot name (brain/specialist/embed/rerank/vision/stt) to
the preset that serves it by default — that is what `start-model.sh <name>` and the
process manager launch. Live swaps via model.use are ephemeral and not
recorded here.

Device placement is per preset (`gpu` field): a single id ("0"), a comma list
("0,1" = layer-split across those cards, e.g. a big model using all VRAM), or
"" = CPU-only. The set of AVAILABLE GPUs (any count, mixed vendors/VRAM) is
topology, stored in the `meta` table — seeded from models.gpus / gpu_info,
edited in admin → Models → Presets. normalize_gpu() canonicalizes stored values;
membership against the topology is checked by the admin route.

Binaries work the same way: the `meta` table holds a named registry of
llama-server builds ({name: {path, device_env}}, seeded from
models.binaries), and each preset's `binary` field picks one ("" = the
launcher default / LLAMA_BIN env). One process = one backend, so a preset
pinned to another vendor's card — or splitting ONE model across mixed-vendor
cards — needs a matching binary (Vulkan covers all vendors).

A preset with `remote_host` set is a REMOTE preset: an OpenAI-compatible
server already running somewhere else — llama-server, vLLM, Ollama, anything
speaking /v1/chat/completions. JayNet never launches/stops it — model.use and
boot only health-probe the endpoint, and the litellm render points slot
aliases at it instead of 127.0.0.1. It stays a *local* model for the cloud
gate (it never enters models.cloud); "local" then means "your LAN" (keep
remote servers LAN-only or behind TLS). Keyed servers are supported via the
preset's `api_key_env` field: the NAME of an env var in the env file — the
key itself never enters the DB or litellm.yaml (`os.environ/…` indirection).
`backend` labels the server type
(llama/vllm/ollama/openai) and `caps` carries explicit capability overrides
(vision/thinking) for servers the heuristics can't read.

Stdlib-only: start-model.sh runs this file with the system python3.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

try:
    from runtime import brain_overlays, paths
    from runtime.env import env as _env
    DEFAULT_DB = str(paths.DATA / "presets.db")
    HOME = paths.HOME
    DATA = paths.DATA
except ImportError:
    # start-model.sh executes this file as a standalone script (no package
    # context — but the script's own dir is sys.path[0], so the sibling
    # env.py imports); the env file is sourced there, so JAYNET_DATA is set.
    import brain_overlays  # type: ignore[no-redef]
    from env import env as _env  # type: ignore[no-redef]
    HOME = Path(_env("ORCH_HOME", "/srv/orchestrator"))
    DATA = Path(_env("ORCH_DATA", str(HOME / "data")))
    DEFAULT_DB = str(DATA / "presets.db")
SLOTS = ("brain", "specialist", "specialist2", "specialist3",
         "embed", "rerank", "vision", "stt")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_META_FIELDS = ("role", "alias", "port", "gpu", "served_id", "vram_gib",
                "strengths", "binary", "remote_host", "backend", "caps",
                "api_key_env", "archived", "measured", "profile")
DEFAULT_DEVICE_ENV = "HIP_VISIBLE_DEVICES"
# remote_host: endpoint of a server JayNet adopts but never launches
# ("" = local, JayNet launches/stops it). Accepts a bare hostname/IPv4
# ("192.168.1.5", "llamabox.lan" — port comes from the preset's port field)
# or an http(s) URL, optionally with port ("http://192.168.1.50:8080",
# "http://ollama-box:11434"). No path — /v1 is appended by consumers.
_HOST_RE = re.compile(r"^[a-z0-9_]([a-z0-9._-]{0,251}[a-z0-9_])?$")
# Known server types for adopted remote endpoints. "" / "llama" = llama-server
# (full feature set: jinja thinking switch, llamacpp metrics). The others are
# chat-compatible but need explicit caps for anything the probes can't see.
BACKENDS = ("llama", "vllm", "ollama", "openai")
BACKEND_LABELS = {"": "llama-server", "llama": "llama-server", "vllm": "vLLM",
                  "ollama": "Ollama", "openai": "OpenAI-compatible server"}
# Capability override keys a preset's `caps` dict may carry.
CAP_KEYS = ("vision", "thinking")
# Harness-profile keys a preset's `profile` dict may carry (harness lessons
# §4b): per-model overrides for behavior that is otherwise global config or
# hardcoded. Everything falls back to the global when unset, so an
# unconfigured preset behaves exactly as before profiles existed.
PROFILE_KEYS = ("think_strip", "reasoning_budget_tokens", "compaction",
                "anchor", "sampling", "role_temperature", "system_first",
                "tool_selection", "concurrency", "max_replicas")
# think_strip values: which chain-of-thought markup family the harness
# strips/splits for this model — qwen3 <think>…</think>, gemma4 channel
# frames, both (the historical default), none (pass through untouched).
THINK_STRIP_VALUES = ("qwen3", "gemma4", "both", "none")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS presets(
  name TEXT PRIMARY KEY,
  role TEXT, alias TEXT, port INTEGER, gpu TEXT, served_id TEXT,
  vram_gib REAL, strengths TEXT, binary TEXT, remote_host TEXT,
  backend TEXT, caps TEXT, api_key_env TEXT,
  conf TEXT, source_path TEXT,
  updated_at REAL, profile TEXT);
CREATE TABLE IF NOT EXISTS slots(
  slot TEXT PRIMARY KEY, preset TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY, value TEXT);
"""

# INSERT column order (explicit so schema migrations stay readable)
_COLS = ("name", "role", "alias", "port", "gpu", "served_id", "vram_gib",
         "strengths", "binary", "remote_host", "backend", "caps",
         "api_key_env", "archived", "conf", "source_path", "updated_at",
         "measured", "profile")


def db_path_for(config: dict | None) -> str:
    """Env override → runtime.yaml models.presets_db → default. A relative
    value anchors to JAYNET_DATA (the shipped config uses a bare filename)."""
    raw = (_env("ORCH_PRESETS_DB")
           or ((config or {}).get("models") or {}).get("presets_db")
           or DEFAULT_DB)
    p = Path(raw)
    return str(p if p.is_absolute() else DATA / p)


_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]*$")


def _nat_key(s: str):
    """Numeric-aware sort: 2 before 10, strings after numbers."""
    return (0, int(s)) if s.isdigit() else (1, s)


def normalize_gpu(v) -> str:
    """Canonical device value: "" (CPU) or a comma-joined list of GPU ids
    (deduped, naturally sorted). Format-only — whether the ids EXIST is a
    topology question for the admin route."""
    s = str(v or "").strip().lower().replace(" ", "")
    if s in ("", "cpu", "none", "off"):
        return ""
    parts = s.split(",")
    if not all(p and _ID_RE.match(p) for p in parts):
        raise ValueError(f"invalid gpu device {v!r} — use a GPU id, a comma "
                         f"list like 0,1, or cpu")
    return ",".join(sorted(set(parts), key=_nat_key))


def gpu_list(p: dict) -> list[str]:
    """The cards a preset occupies ([] for CPU presets)."""
    return [g for g in str((p or {}).get("gpu") or "").split(",") if g]


def _clean_host(v) -> str:
    """Canonical remote endpoint: "" (local), a bare lowercase hostname/IPv4,
    or an http(s)://host[:port] URL (no path/query — /v1 is implied)."""
    from urllib.parse import urlsplit
    s = str(v or "").strip().lower()
    if s in ("", "local", "localhost", "127.0.0.1"):
        return ""
    if "://" in s:
        try:
            u = urlsplit(s)
            port = u.port                      # ValueError on a bad port
        except ValueError:
            raise ValueError(f"invalid remote endpoint {v!r} — bad port")
        if u.scheme not in ("http", "https") or not u.hostname \
                or not _HOST_RE.match(u.hostname):
            raise ValueError(f"invalid remote endpoint {v!r} — use an http(s) "
                             f"URL like http://192.168.1.50:8080")
        if u.username or u.password:
            raise ValueError(f"invalid remote endpoint {v!r} — no credentials "
                             f"in the URL; use the preset's api_key_env field "
                             f"(env var name) for keyed servers")
        if u.path not in ("", "/") or u.query or u.fragment:
            raise ValueError(f"invalid remote endpoint {v!r} — no path/query; "
                             f"the /v1 API root is added automatically")
        return f"{u.scheme}://{u.hostname}" + (f":{port}" if port else "")
    if not _HOST_RE.match(s) or ":" in s:
        raise ValueError(f"invalid remote endpoint {v!r} — use a hostname, an "
                         f"IPv4, or an http(s) URL like http://host:11434")
    return s


def _url_port(host: str) -> int | None:
    """Explicit port of a URL-form remote endpoint (None for bare hosts)."""
    if "://" not in (host or ""):
        return None
    from urllib.parse import urlsplit
    try:
        return urlsplit(host).port
    except ValueError:
        return None


def remote_base(p: dict) -> str:
    """Base URL (no /v1 suffix) of a remote preset's server. Bare hosts use
    http and the preset's port; URLs keep their scheme and may carry the port
    (falling back to the preset port, then the scheme default)."""
    h = ((p or {}).get("remote_host") or "").strip()
    port = (p or {}).get("port") or 0
    if "://" in h:
        from urllib.parse import urlsplit
        u = urlsplit(h)
        eff = u.port or port or (443 if u.scheme == "https" else 80)
        return f"{u.scheme}://{u.hostname}:{eff}"
    return f"http://{h}:{port or 8080}"


def cap(p: dict, key: str, default=None):
    """A preset's explicit capability override (admin-set `caps`), or
    `default` when the preset doesn't pin that capability."""
    v = (((p or {}).get("caps") or {}).get(key))
    return default if v is None else bool(v)


def _clean_profile(v) -> dict:
    """Validate a preset harness profile (harness lessons §4b). Unknown
    top-level keys are rejected (typo guard, like caps); values are lightly
    shaped — the runtime consumers validate with fallbacks anyway."""
    if v in (None, ""):
        return {}
    if not isinstance(v, dict):
        raise ValueError("profile must be an object, e.g. "
                         '{"think_strip": "qwen3"}')
    out = {}
    for pk, pv in v.items():
        pk = str(pk).strip()
        if pk not in PROFILE_KEYS:
            raise ValueError(f"unknown profile key {pk!r} — one of: "
                             f"{', '.join(PROFILE_KEYS)}")
        if pk == "think_strip":
            pv = str(pv or "").strip().lower()
            if pv not in THINK_STRIP_VALUES:
                raise ValueError(f"profile.think_strip {pv!r} — one of: "
                                 f"{', '.join(THINK_STRIP_VALUES)}")
        elif pk == "reasoning_budget_tokens":
            try:
                pv = int(pv)
            except (TypeError, ValueError):
                raise ValueError("profile.reasoning_budget_tokens must be an "
                                 "integer (0 = no cap)") from None
            if pv < 0:
                raise ValueError("profile.reasoning_budget_tokens must be >= 0")
        elif pk == "role_temperature":
            if not isinstance(pv, dict):
                raise ValueError("profile.role_temperature must be an object "
                                 'like {"coding": 0.2}')
            pv = {str(t): float(x) for t, x in pv.items()}
        elif pk == "system_first":
            if not isinstance(pv, bool):
                raise ValueError("profile.system_first must be true or false")
        elif pk == "tool_selection":
            pv = str(pv or "").strip().lower()
            if pv not in ("all", "static", "auto"):
                raise ValueError("profile.tool_selection must be all, static or auto")
        elif pk in ("concurrency", "max_replicas"):
            try:
                pv = int(pv)
            except (TypeError, ValueError):
                raise ValueError(f"profile.{pk} must be a positive integer") from None
            if pv < 1:
                raise ValueError(f"profile.{pk} must be >= 1")
        elif not isinstance(pv, dict):
            raise ValueError(f"profile.{pk} must be an object")
        out[pk] = pv
    return out


def profile_for(config: dict, alias: str | None) -> dict:
    """The harness profile of the preset serving model `alias` ({} when no
    preset carries one). Resolution rides the config layer — presets are
    re-layered into config['models'] on every admin edit
    (PresetStore.load_into_config), so profile changes hot-apply without a
    restart, same as the other per-turn knobs."""
    if not alias:
        return {}
    models = ((config or {}).get("models") or {})
    presets = models.get("presets") or {}
    if str(alias).startswith(INTERNAL_ALIAS_PREFIX):
        pname, _ = parse_internal_preset_alias(str(alias), presets)
        p = presets.get(pname) or {}
        prof = p.get("profile")
        return prof if isinstance(prof, dict) else {}
    slot = {a: s for s, a in SLOT_ALIASES}.get(str(alias))
    slots = models.get("slots") or {}
    if slot and slot in slots:
        p = resolve_slot(config, slot)
        if not p and slot == "specialist" and not slots.get(slot):
            # cloud_store points an explicitly empty specialist at the brain.
            p = resolve_slot(config, "brain")
        prof = p.get("profile")
        return prof if isinstance(prof, dict) else {}
    fallback: dict | None = None
    for p in presets.values():
        if isinstance(p, dict) and p.get("alias") == alias:
            prof = p.get("profile")
            clean = prof if isinstance(prof, dict) else {}
            if not p.get("archived"):
                return clean
            if fallback is None:
                fallback = clean
    return fallback or {}


def _clean_api_key_env(v, strict: bool = True) -> str | None:
    """Name of the env var holding an adopted endpoint's API key (the KEY
    itself never enters the DB — it lives in the env file). "" → None."""
    s = str(v or "").strip()
    if not s:
        return None
    if not _ENV_RE.match(s):
        if strict:
            raise ValueError(f"invalid api_key_env {v!r} — an env var NAME "
                             f"like ATTIC_BOX_KEY (the key itself goes in the "
                             f"env file, never here)")
        return None
    return s


def remote_key(p: dict) -> str | None:
    """Resolved API key for a remote preset (None when keyless or the env var
    is unset/empty). The plain var name wins; JAYNET_/ORCH_-prefixed forms
    fall back via runtime.env's dual lookup."""
    name = ((p or {}).get("api_key_env") or "").strip()
    if not name:
        return None
    v = os.environ.get(name)
    if v is None:
        v = _env(name)
    return v or None


def resolve_slot(config: dict, name: str) -> dict:
    """The preset serving slot `name` (falls back to a preset called `name`)."""
    models = config.get("models") or {}
    presets = models.get("presets") or {}
    slots = models.get("slots") or {}
    return presets.get(slots.get(name, name)) or {}


def catalog_preset(config: dict, identifier):
    """Normalize older serve records containing a materialized config path."""
    presets = (config.get("models") or {}).get("presets") or {}
    if not identifier or identifier in presets:
        return identifier
    return next((name for name, row in presets.items() if isinstance(row, dict)
                 and row.get("preset") == identifier), identifier)


def slot_preset_name(config: dict, name: str) -> str:
    """Name of the preset currently serving slot `name` ("" when unset).
    Unlike resolve_slot this is the identity of what's loaded — eval rows
    key their brain label on it so a brain swap invalidates stability."""
    slots = ((config or {}).get("models") or {}).get("slots") or {}
    return str(slots.get(name) or "")


# slot name → the local LiteLLM alias its model is served under
SLOT_ALIASES = (("brain", "local-orchestrator"),
                ("specialist", "local-specialist"),
                ("specialist2", "local-specialist2"),
                ("specialist3", "local-specialist3"),
                ("vision", "local-vision"))
INTERNAL_ALIAS_PREFIX = "local-preset-"
DEFAULT_SWARM_MAX_REPLICAS = 4
_REPLICA_SUFFIX_RE = re.compile(r"^(.*)-r([1-9][0-9]*)$")


def internal_preset_alias(name: str) -> str:
    """Exact-preset proxy model group, safe for primary and fallback targets."""
    return INTERNAL_ALIAS_PREFIX + name


def swarm_replica_alias(name: str, idx: int) -> str:
    """Exact proxy alias for replica `idx` of a swarm preset (`idx=0` is base)."""
    base = internal_preset_alias(name)
    return base if idx <= 0 else f"{base}-r{idx}"


def parse_internal_preset_alias(alias: str, presets: dict) -> tuple[str, int]:
    """Resolve `local-preset-<name>` or `local-preset-<name>-r<k>` to `(name, k)`."""
    if not str(alias).startswith(INTERNAL_ALIAS_PREFIX):
        return "", 0
    raw = str(alias)[len(INTERNAL_ALIAS_PREFIX):]
    if raw in presets:
        return raw, 0
    m = _REPLICA_SUFFIX_RE.match(raw)
    if m and m.group(1) in presets:
        return m.group(1), int(m.group(2))
    return "", 0


def swarm_replica_ports(presets: dict, name: str) -> list[int]:
    """Static port pool `[p0, p1, ...]` for dynamic replicas of a `local-swarm`
    preset. Replica 0 uses the preset's configured port; replicas `1..N-1`
    allocate consecutive ports skipping any port claimed by another preset."""
    p = presets.get(name)
    if not isinstance(p, dict) or p.get("archived") or p.get("alias") != "local-swarm":
        return []
    if (p.get("remote_host") or "").strip():
        return []
    base_port = int(p.get("port") or 0)
    if base_port <= 0:
        return []
    raw_prof = p.get("profile")
    prof: dict = raw_prof if isinstance(raw_prof, dict) else {}
    try:
        max_rep = int(prof.get("max_replicas") or DEFAULT_SWARM_MAX_REPLICAS)
    except (TypeError, ValueError):
        max_rep = DEFAULT_SWARM_MAX_REPLICAS
    max_rep = max(1, min(16, max_rep))
    claimed = {
        int(q["port"]) for other, q in presets.items()
        if other != name and isinstance(q, dict) and q.get("port")
    }
    ports = [base_port]
    cand = base_port + 1
    while len(ports) < max_rep and cand < 65535:
        if cand not in claimed and cand not in ports:
            ports.append(cand)
        cand += 1
    return ports


def route_target(presets: dict, name: str) -> str:
    """Public alias when unambiguous; exact-preset group when it is shared."""
    p = presets.get(name) or {}
    alias = str(p.get("alias") or "")
    if alias and sum(q.get("alias") == alias for q in presets.values()) == 1:
        return alias
    return internal_preset_alias(name)


def preset_name_for_alias(config: dict, alias: str | None) -> str:
    """Display identity of the preset serving `alias` ("" when unknown).

    Slot aliases resolve through the active slot, never an older preset that
    happens to share the alias. Custom aliases resolve only when unambiguous.
    """
    if not alias:
        return ""
    presets = ((config or {}).get("models") or {}).get("presets") or {}
    if str(alias).startswith(INTERNAL_ALIAS_PREFIX):
        name, _ = parse_internal_preset_alias(str(alias), presets)
        return name
    slot = {a: s for s, a in SLOT_ALIASES}.get(str(alias))
    if slot:
        return slot_preset_name(config, slot)
    if str(alias) in ("local-chat", "local-swarm"):
        for name, preset in presets.items():
            if (isinstance(preset, dict) and not preset.get("archived")
                    and preset.get("alias") == str(alias)):
                return name
        return ""
    matches = [name for name, preset in presets.items()
               if isinstance(preset, dict) and preset.get("alias") == alias]
    return matches[0] if len(matches) == 1 else ""


def allowed_presets(config: dict) -> frozenset[str] | None:
    """Run-local model allowlist; None/empty means no restriction."""
    raw = ((config or {}).get("models") or {}).get("allowed_presets")
    if not raw:
        return None
    return frozenset(str(name) for name in raw)


def preset_allowed(config: dict, name: str) -> bool:
    allowed = allowed_presets(config)
    return allowed is None or name in allowed


def alias_allowed(config: dict, alias: str | None) -> bool:
    """Whether an explicit model alias is legal under the run allowlist.

    None means the run's default brain and stays legal. With a restriction
    active, aliases that do not resolve to an allowed preset (including cloud
    aliases) are denied rather than becoming a routing side channel.
    """
    from runtime.cloud_gate import is_local_alias, local_only
    if alias and local_only(config) and not is_local_alias(alias, config):
        return False
    allowed = allowed_presets(config)
    if allowed is None or not alias:
        return True
    return preset_name_for_alias(config, alias) in allowed


def brain_overlay_for(config: dict, alias: str | None) -> dict:
    """Active overlay metadata for the preset serving `alias`.

    Slot aliases resolve through the active slot, so retired presets sharing
    `local-orchestrator` cannot donate their overlay to the current brain.
    """
    empty = {"preset": "", "version": 0, "content_hash": "",
             "overlay": brain_overlays.empty_overlay()}
    if not alias:
        return empty
    presets = ((config or {}).get("models") or {}).get("presets") or {}
    slot = {a: s for s, a in SLOT_ALIASES}.get(str(alias))
    if str(alias).startswith(INTERNAL_ALIAS_PREFIX):
        name, _ = parse_internal_preset_alias(str(alias), presets)
        preset = presets.get(name) or {}
    elif slot:
        name = slot_preset_name(config, slot)
        preset = presets.get(name) or {}
    elif str(alias) in ("local-chat", "local-swarm"):
        name, preset = next(
            ((n, p) for n, p in presets.items()
             if isinstance(p, dict) and not p.get("archived")
             and p.get("alias") == str(alias)),
            ("", {}),
        )
    else:
        matches = [(n, p) for n, p in presets.items()
                   if isinstance(p, dict) and p.get("alias") == alias]
        name, preset = matches[0] if len(matches) == 1 else ("", {})
    if not name:
        return empty
    return {"preset": name,
            "version": int(preset.get("overlay_version") or 0),
            "content_hash": str(preset.get("overlay_hash") or ""),
            "overlay": brain_overlays.clean_overlay(preset.get("overlay") or {})}


def context_for_alias(config: dict, alias: str | None) -> int:
    """CTX_SIZE of the preset serving `alias`, or 0 when unknown.

    Slot aliases resolve through the ACTIVE slot, never the first preset that
    happens to share the alias (old brains keep their eval/preset history).
    Custom aliases are safe only when exactly one preset carries them."""
    if not alias:
        return 0
    presets = ((config or {}).get("models") or {}).get("presets") or {}
    slot = {a: s for s, a in SLOT_ALIASES}.get(str(alias))
    if str(alias).startswith(INTERNAL_ALIAS_PREFIX):
        preset = presets.get(parse_internal_preset_alias(str(alias), presets)[0]) or {}
    elif slot:
        preset = resolve_slot(config, slot)
    else:
        matches = [p for p in presets.values()
                   if isinstance(p, dict) and p.get("alias") == alias]
        preset = matches[0] if len(matches) == 1 else {}
    path = preset.get("preset") or ""
    if not path:
        return 0
    from runtime.serve_preset import preset_info
    try:
        return int(preset_info(path).get("ctx_size") or 0)
    except (OSError, TypeError, ValueError):
        return 0


def vision_for_alias(config: dict, alias: str | None) -> bool:
    """Whether the model served under a local LiteLLM alias can see images.
    Reverse of SLOT_ALIASES: alias → slot → serving preset → caps.vision.
    Default False — never claim vision we can't verify: a wrong True sends
    image_url blocks to a text-only server, which hard-errors and (through
    LiteLLM fallbacks) silently swaps models mid-run (live: gaia image
    delegations to the radiance specialist, 2026-10-22). Cloud aliases and
    unknowns are False here; the brain's own flag lives in loop.py."""
    if not alias:
        return False
    if str(alias).startswith(INTERNAL_ALIAS_PREFIX):
        presets = ((config or {}).get("models") or {}).get("presets") or {}
        p = presets.get(parse_internal_preset_alias(str(alias), presets)[0]) or {}
        return bool((p.get("caps") or {}).get("vision"))
    slot = {a: s for s, a in SLOT_ALIASES}.get(str(alias))
    if slot is None:
        return False
    return bool((resolve_slot(config, slot).get("caps") or {}).get("vision"))


def think_switch_aliases(config: dict, base_aliases) -> frozenset:
    """Which local model aliases understand chat_template_kwargs (the jinja
    thinking switch). Starts from every local alias (serve.start'd custom
    aliases have no slot preset and are llama.cpp by construction), then per
    slot: a llama backend keeps the switch; an adopted vLLM/Ollama/other
    OpenAI-compatible endpoint only gets it when the admin opts in via the
    preset's caps.thinking — otherwise the kwarg would be forwarded to a
    server that may reject or misread it."""
    ok = set(base_aliases)
    brain_p = resolve_slot(config, "brain")
    for slot, alias in SLOT_ALIASES:
        p = resolve_slot(config, slot) or brain_p
        think_cap = (p.get("caps") or {}).get("thinking")
        if think_cap is True or (think_cap is None
                                 and (p.get("backend") or "llama") == "llama"):
            ok.add(alias)
        else:
            ok.discard(alias)
    presets = ((config or {}).get("models") or {}).get("presets") or {}
    for name, p in presets.items():
        think_cap = (p.get("caps") or {}).get("thinking")
        allow_think = think_cap is True or (
            think_cap is None and (p.get("backend") or "llama") == "llama")
        replica_ports = swarm_replica_ports(presets, name)
        aliases = [internal_preset_alias(name)] + [
            swarm_replica_alias(name, i) for i in range(1, len(replica_ports))
        ]
        for alias in aliases:
            if allow_think:
                ok.add(alias)
            else:
                ok.discard(alias)
    return frozenset(ok)


def _read_yaml_config() -> dict:
    """JAYNET_CONFIG / default runtime.yaml as a dict; {} when unreadable.
    yaml import is lazy — the CLI works without pyyaml once the DB exists."""
    path = _env("ORCH_CONFIG") or str(HOME / "config" / "runtime.yaml")
    try:
        import yaml
        return yaml.safe_load(open(path)) or {}
    except Exception:
        return {}


def portable_conf(conf: str, *, local_backend: bool = False) -> str:
    """Only locally configured backends may supply native launch directives."""
    forbidden = {"LLAMA_BIN", "DEVICE_ENV", "SERVER"}
    if not local_backend:
        forbidden.update({"SABER_REPO", "SABER_BIN", "WHISPER"})
    return "".join(line for line in conf.splitlines(keepends=True)
                   if line.partition("=")[0].strip().removeprefix("export ").strip().upper()
                   not in forbidden)


def _saber_served_id(row: sqlite3.Row, conf: str) -> str:
    """Match file-mode's last literal ALIAS when a local Saber ID was omitted."""
    explicit = (row["served_id"] or "").strip()
    if explicit:
        return explicit
    alias = ""
    for line in conf.splitlines():
        if line.startswith("ALIAS="):
            alias = line[6:].partition("#")[0].strip()
            if len(alias) >= 2 and alias[0] in ("'", '"') and alias[-1] == alias[0]:
                alias = alias[1:-1]
    return alias if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", alias) else row["name"]


class PresetStore:
    def __init__(self, db_path: str, cache_dir: str | None = None):
        self.db_path = str(db_path)
        self.cache_dir = (Path(cache_dir) if cache_dir
                          else Path(self.db_path).parent / "presets")

    def _conn(self) -> sqlite3.Connection:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(self.db_path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    # ---- schema + seed ----------------------------------------------------
    def ensure(self, seed_models: dict | None = None) -> None:
        with self._conn() as c:
            # WAL + NORMAL like the other stores (readiness audit DB-1:
            # presets.db was still on a rollback journal, so readers and the
            # writer mutually excluded).
            c.executescript("PRAGMA journal_mode=WAL;\n"
                            "PRAGMA synchronous=NORMAL;\n"
                            "PRAGMA busy_timeout=10000;")
            c.executescript(_SCHEMA)
            c.executescript(brain_overlays.SCHEMA)
            # migration: DBs from before the binary field
            cols = {r[1] for r in c.execute("PRAGMA table_info(presets)")}
            if "binary" not in cols:
                c.execute("ALTER TABLE presets ADD COLUMN binary TEXT")
            # migration: DBs from before remote (LAN) presets
            if "remote_host" not in cols:
                c.execute("ALTER TABLE presets ADD COLUMN remote_host TEXT")
            # migration: DBs from before adopted-server types + capabilities
            if "backend" not in cols:
                c.execute("ALTER TABLE presets ADD COLUMN backend TEXT")
            if "caps" not in cols:
                c.execute("ALTER TABLE presets ADD COLUMN caps TEXT")
            # migration: DBs from before keyed adopted endpoints
            if "api_key_env" not in cols:
                c.execute("ALTER TABLE presets ADD COLUMN api_key_env TEXT")
            # migration: DBs from before preset archiving
            if "archived" not in cols:
                c.execute("ALTER TABLE presets ADD COLUMN archived "
                          "INTEGER NOT NULL DEFAULT 0")
            # migration: DBs from before measured memory footprints
            # (preset-measured scheduling, 2026-10-05 — model.measure writes
            # the JSON blob the fit-aware scheduler prefers over vram_gib)
            if "measured" not in cols:
                c.execute("ALTER TABLE presets ADD COLUMN measured TEXT")
            # migration: DBs from before per-model harness profiles
            # (harness lessons §4b — the preset's per-model overrides for
            # otherwise-global harness knobs)
            if "profile" not in cols:
                c.execute("ALTER TABLE presets ADD COLUMN profile TEXT")
            n = c.execute("SELECT COUNT(*) FROM presets").fetchone()[0]
            if n == 0 and seed_models:
                self._seed(c, seed_models)
            # topology + binary registry seed independently — an existing
            # preset DB from before the meta table still picks them up on
            # first ensure()
            have_meta = c.execute("SELECT 1 FROM meta WHERE key='gpus'").fetchone()
            if not have_meta and seed_models:
                gpus = [str(g) for g in (seed_models.get("gpus") or [])]
                if gpus:
                    c.execute("INSERT OR REPLACE INTO meta VALUES ('gpus',?)",
                              (json.dumps(gpus),))
                info = seed_models.get("gpu_info")
                if isinstance(info, dict) and info:
                    c.execute("INSERT OR REPLACE INTO meta VALUES ('gpu_info',?)",
                              (json.dumps(info),))
            have_bins = c.execute(
                "SELECT 1 FROM meta WHERE key='binaries'").fetchone()
            if not have_bins and seed_models:
                bins = seed_models.get("binaries")
                if isinstance(bins, dict) and bins:
                    c.execute("INSERT OR REPLACE INTO meta VALUES ('binaries',?)",
                              (json.dumps(bins),))
            # optional helper slots default to EMPTY — INSERT OR
            # IGNORE so upgraded DBs pick them up without clobbering choices
            for s in ("specialist2", "specialist3", "vision", "stt"):
                c.execute("INSERT OR IGNORE INTO slots VALUES (?,?)", (s, ""))

    def _seed(self, c: sqlite3.Connection, models: dict) -> None:
        presets = models.get("presets") or {}
        for name, p in presets.items():
            p = p or {}
            src = p.get("preset") or ""
            conf = ""
            try:
                sp = Path(src) if src else None
                if sp is not None and not sp.is_absolute():
                    sp = HOME / sp           # relative seed path → install root
                if sp is not None and sp.is_file():
                    conf = sp.read_text(encoding="utf-8", errors="replace")
            except Exception:
                conf = ""
            try:
                gpu = normalize_gpu(p.get("gpu"))
            except ValueError:
                gpu = ""                     # bad seed value → CPU, not a broken DB
            try:
                remote = _clean_host(p.get("remote_host"))
            except ValueError:
                remote = ""                  # bad seed value → local, not a broken DB
            try:
                backend = str(p.get("backend") or "").strip().lower()
                if backend and backend not in BACKENDS:
                    backend = ""
            except Exception:
                backend = ""
            caps = p.get("caps")
            caps = caps if isinstance(caps, dict) else {}
            c.execute(
                f"INSERT OR REPLACE INTO presets ({', '.join(_COLS)}) "
                f"VALUES ({', '.join('?' * len(_COLS))})",
                (name, p.get("role"), p.get("alias"), p.get("port"),
                 gpu, p.get("served_id"), p.get("vram_gib"),
                 json.dumps(list(p.get("strengths") or [])),
                 (p.get("binary") or "").strip() or None, remote, backend,
                 json.dumps({k: bool(v) for k, v in caps.items()
                             if k in CAP_KEYS and v is not None}),
                 _clean_api_key_env(p.get("api_key_env"), strict=False),
                 1 if p.get("archived") else 0,
                 conf, src, time.time(), None,
                 json.dumps(p["profile"])
                 if isinstance(p.get("profile"), dict) and p["profile"]
                 else None))
        slots = dict(models.get("slots") or {})
        for s in SLOTS:
            if s not in slots and s in presets:
                slots[s] = s
        for slot, preset in slots.items():
            c.execute("INSERT OR REPLACE INTO slots VALUES (?,?)", (slot, preset))

    # ---- read -------------------------------------------------------------
    def _materialize(self, name: str, conf: str) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        p = self.cache_dir / f"{name}.conf"
        if not p.exists() or p.read_text(encoding="utf-8", errors="replace") != conf:
            fd, tmp_name = tempfile.mkstemp(dir=self.cache_dir, prefix=f".{name}.",
                                            suffix=".tmp")
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(conf)
                os.replace(tmp, p)
            finally:
                tmp.unlink(missing_ok=True)
        return p

    def _with_slot_keys(self, r: sqlite3.Row, conf: str,
                        binaries: dict | None = None) -> str:
        """Append the catalog-owned slot keys (PORT / VISIBLE_DEVICES, and
        SERVER for non-llama binaries) to the materialized conf. serve.start
        launches via the dispatcher's --preset FILE mode, where the .conf
        owns the slot and start-model.sh applies these keys (name mode
        captures + ignores them, so PM boots are unaffected). Without them a
        file-mode launch binds the dispatcher default :8080 while the catalog
        (and serve.start's health check) expect the DB port — live find
        2026-10-05: model.measure hibernated the box, cybertiel came up on
        :8080, the ready-wait polled :8090 for 600s. And without SERVER a
        file-mode launch of a non-llama preset builds LLAMA argv for the
        vllm/radiance/saber binary — it prints --help and exits (live find
        2026-10-21: measuring qwen38-radiance).
        Appended LAST so they win over any hand-written slot keys in the conf
        (the dispatcher's KEY= parser is last-wins). ALIAS is deliberately NOT
        appended: file mode falls back to the gguf basename, which is fine,
        and served_id is free text that must never enter the conf parser (a
        hostile value breaks its xargs trim — see
        tests/test_start_model_sh.py::test_name_mode_hostile_served_id_cannot_inject)."""
        lines = ["", "# Slot keys from the preset catalog (DB-owned; do not "
                      "edit here — Admin → Models → Presets)."]
        if r["port"]:
            lines.append(f"PORT={r['port']}")
        if r["gpu"] is not None:
            lines.append(f"VISIBLE_DEVICES={r['gpu']}")
        btype = ""
        try:
            b = (r["binary"] or "").strip()
            if b:
                build = (binaries if binaries is not None else self.get_binaries()).get(b) or {}
                btype = str(build.get("type") or "")
                device = build.get("device_env")
                if device and device != DEFAULT_DEVICE_ENV:
                    lines.append(f"DEVICE_ENV={device}")
        except Exception:
            btype = ""
        if btype and btype != "llama":
            lines.append(f"SERVER={btype}")
        conf = portable_conf(conf, local_backend=btype in {"saber", "whispercpu"})
        return conf.rstrip("\n") + "\n" + "\n".join(lines) + "\n"

    def _row_to_cfg(self, r: sqlite3.Row, binaries: dict | None = None) -> dict:
        conf = r["conf"] or ""
        if binaries is None:
            binaries = self.get_binaries()
        binary = binaries.get((r["binary"] or "").strip()) or {}
        saber = binary.get("type") == "saber" and not r["remote_host"]
        if conf.strip():
            conf = self._with_slot_keys(r, conf, binaries=binaries)
        return {
            "preset": (str(self._materialize(r["name"], conf)) if conf.strip()
                       else (r["source_path"] or "")),
            "role": r["role"], "alias": r["alias"], "port": r["port"],
            "gpu": r["gpu"],
            "served_id": _saber_served_id(r, conf) if saber else r["served_id"],
            **({"exact_served_id": True} if saber else {}),
            "vram_gib": r["vram_gib"],
            "strengths": json.loads(r["strengths"] or "[]"),
            "binary": r["binary"] or "",
            "remote_host": r["remote_host"] or "",
            "backend": r["backend"] or "",
            "caps": json.loads(r["caps"] or "{}"),
            "api_key_env": r["api_key_env"] or "",
            "archived": bool(r["archived"]),
            "measured": json.loads(r["measured"] or "{}"),
            "profile": json.loads(r["profile"] or "{}"),
        }

    @staticmethod
    def _apply_order(rows: list[sqlite3.Row], raw: str | None) -> list[sqlite3.Row]:
        try:
            order = json.loads(raw or "[]")
        except (TypeError, ValueError):
            order = []
        if not isinstance(order, list):
            order = []
        by_name = {r["name"]: r for r in rows}
        ordered, seen = [], set()
        for name in order:
            if isinstance(name, str) and name in by_name and name not in seen:
                ordered.append(by_name[name])
                seen.add(name)
        ordered.extend(r for r in rows if r["name"] not in seen)
        return ordered

    def _rows_in_order(self, c: sqlite3.Connection) -> list[sqlite3.Row]:
        rows = c.execute("SELECT * FROM presets ORDER BY rowid").fetchall()
        r = c.execute("SELECT value FROM meta WHERE key='preset_order'").fetchone()
        return self._apply_order(rows, r["value"] if r else None)

    def load(self) -> tuple[dict, dict]:
        """(presets in runtime.yaml shape, slots). Materializes conf files."""
        self.ensure()
        with self._conn() as c:
            rows = self._rows_in_order(c)
            slots = {r["slot"]: r["preset"]
                     for r in c.execute("SELECT * FROM slots ORDER BY rowid")}
            overlay_rows = c.execute(
                "SELECT preset,version,payload,content_hash "
                "FROM preset_overlay_versions WHERE active=1").fetchall()
        overlays = {r["preset"]: r for r in overlay_rows}
        binaries = self.get_binaries()
        out = {}
        for row in rows:
            cfg = self._row_to_cfg(row, binaries=binaries)
            overlay = overlays.get(row["name"])
            if overlay:
                cfg.update({
                    "overlay": brain_overlays.clean_overlay(
                        json.loads(overlay["payload"])),
                    "overlay_version": overlay["version"],
                    "overlay_hash": overlay["content_hash"],
                })
            out[row["name"]] = cfg
        return out, slots

    def get(self, name: str) -> dict | None:
        """Full row incl. conf text (admin editor view)."""
        self.ensure()
        with self._conn() as c:
            r = c.execute("SELECT * FROM presets WHERE name=?", (name,)).fetchone()
        if not r:
            return None
        d = self._row_to_cfg(r)
        d.update({"name": r["name"], "conf": r["conf"] or "",
                  "source_path": r["source_path"] or ""})
        return d

    def list_full(self) -> tuple[list[dict], dict]:
        self.ensure()
        with self._conn() as c:
            rows = self._rows_in_order(c)
            slots = {r["slot"]: r["preset"]
                     for r in c.execute("SELECT * FROM slots ORDER BY rowid")}
        out = []
        binaries = self.get_binaries()
        for r in rows:
            d = self._row_to_cfg(r, binaries=binaries)
            d.update({"name": r["name"], "conf": r["conf"] or "",
                      "source_path": r["source_path"] or ""})
            out.append(d)
        return out, slots

    # ---- write ------------------------------------------------------------
    def _model_order(self, c: sqlite3.Connection) -> list[str]:
        rows = list(c.execute("SELECT name FROM presets ORDER BY rowid"))
        if c.execute("SELECT 1 FROM sqlite_master WHERE name='cloud_models'").fetchone():
            rows.extend(c.execute("SELECT 'cloud:' || name AS name FROM cloud_models ORDER BY rowid"))
        raw = c.execute("SELECT value FROM meta WHERE key='preset_order'").fetchone()
        return [r["name"] for r in self._apply_order(rows, raw[0] if raw else None)]

    def model_order(self) -> list[str]:
        self.ensure()
        with self._conn() as c:
            return self._model_order(c)

    def set_order(self, names: list) -> None:
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ValueError("preset order must be a list of preset names")
        self.ensure()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            current = self._model_order(c)
            if not any(n.startswith("cloud:") for n in names):
                # Legacy clients reorder local positions only.
                local = iter(names)
                names = [n if n.startswith("cloud:") else next(local, "")
                         for n in current] + list(local)
                names = [n for n in names if n]
            current_set = set(current)
            name_set = set(names)
            duplicates = sorted({n for n in names if names.count(n) > 1})
            unknown = [n for n in names if n not in current_set]
            omitted = [n for n in current if n not in name_set]
            if duplicates or unknown or omitted:
                details = []
                if duplicates:
                    details.append("duplicates: " + ", ".join(duplicates))
                if unknown:
                    details.append("unknown: " + ", ".join(unknown))
                if omitted:
                    details.append("omitted: " + ", ".join(omitted))
                raise ValueError("preset order must contain every current preset "
                                 "exactly once (" + "; ".join(details) + ")")
            c.execute("INSERT OR REPLACE INTO meta VALUES ('preset_order',?)",
                      (json.dumps(names),))

    @staticmethod
    def _clean(fields: dict) -> dict:
        out = {}
        for k in _META_FIELDS:
            if k not in fields:
                continue
            v = fields[k]
            if k == "port":
                v = int(v) if v not in (None, "") else None
            elif k == "vram_gib":
                v = float(v) if v not in (None, "") else None
            elif k == "gpu":
                v = normalize_gpu(v)
            elif k == "binary":
                v = str(v or "").strip() or None
            elif k == "remote_host":
                v = _clean_host(v)
            elif k == "backend":
                v = str(v or "").strip().lower()
                if v and v not in BACKENDS:
                    raise ValueError(f"invalid backend {v!r} — one of: "
                                     f"{', '.join(BACKENDS)}")
            elif k == "caps":
                caps = {}
                for ck, cv in (v or {}).items():
                    ck = str(ck).strip()
                    if ck not in CAP_KEYS:
                        raise ValueError(f"unknown capability {ck!r} — "
                                         f"one of: {', '.join(CAP_KEYS)}")
                    if cv is not None:      # None = "auto" (no override)
                        caps[ck] = bool(cv)
                v = caps
            elif k == "api_key_env":
                v = _clean_api_key_env(v)
            elif k == "archived":
                v = 1 if v in (True, 1, "1", "true", "on", "yes") else 0
            elif k == "measured":
                # model.measure's footprint record (JSON blob); not admin-
                # edited, but it rides the same upsert path on import.
                v = v if isinstance(v, dict) else {}
            elif k == "profile":
                v = _clean_profile(v)
            elif k == "strengths":
                v = [str(t).strip() for t in (v or []) if str(t).strip()]
            out[k] = v
        return out

    def upsert(self, name: str, fields: dict, conf: str | None = None,
               create: bool = False) -> None:
        if not _NAME_RE.match(name or ""):
            raise ValueError(f"invalid preset name {name!r}")
        self.ensure()
        f = self._clean(fields or {})
        with self._conn() as c:
            cur = c.execute("SELECT name FROM presets WHERE name=?", (name,)).fetchone()
            if create and cur:
                raise ValueError(f"preset {name!r} already exists")
            if not cur and not create:
                raise KeyError(name)
            # A remote preset is only reachable via a fixed host:port — refuse
            # a config that would leave it unaddressable (merged view, so an
            # update setting only one of the two still validates).
            # A remote preset is only reachable via a fixed endpoint — refuse
            # a config that would leave it unaddressable (merged view, so an
            # update setting only one of the two still validates). A URL-form
            # endpoint may carry the port; it backfills the preset's port.
            if cur:
                row = c.execute("SELECT port, remote_host, backend FROM presets "
                                "WHERE name=?", (name,)).fetchone()
                eff_host = f["remote_host"] if "remote_host" in f \
                    else (row["remote_host"] or "")
                eff_port = f["port"] if "port" in f else row["port"]
                eff_backend = f["backend"] if "backend" in f \
                    else (row["backend"] or "")
            else:
                eff_host = f.get("remote_host") or ""
                eff_port = f.get("port")
                eff_backend = f.get("backend") or ""
            if eff_host and "://" in eff_host:
                # URL endpoints own the port: an explicit URL port always wins
                # (a conflicting port field would be silently ignored at
                # runtime otherwise), and a portless URL gets its scheme
                # default written back so the stored preset stays complete.
                url_port = _url_port(eff_host)
                f["port"] = eff_port = url_port or \
                    (443 if eff_host.startswith("https:") else 80)
            if eff_host and not eff_port:
                raise ValueError(
                    f"{name!r}: remote presets need a port — the one the "
                    f"server listens on at {eff_host} (or put it in the URL)")
            if eff_backend not in ("", "llama") and not eff_host:
                raise ValueError(
                    f"{name!r}: backend {eff_backend!r} is only meaningful for "
                    f"remote presets — local presets are launched by JayNet's "
                    f"llama.cpp launcher")
            if f.get("api_key_env") and not eff_host:
                raise ValueError(
                    f"{name!r}: api_key_env is only meaningful for remote "
                    f"presets — local presets are launched keyless by JayNet")
            if eff_host and f.get("gpu"):
                f["gpu"] = ""     # a remote preset occupies no local GPU
            if cur:
                sets, vals = [], []
                for k, v in f.items():
                    sets.append(f"{k}=?")
                    vals.append(json.dumps(v)
                                if k in ("strengths", "caps", "measured",
                                         "profile")
                                else v)
                if conf is not None:
                    sets.append("conf=?")
                    vals.append(conf)
                sets.append("updated_at=?")
                vals.append(time.time())
                if sets:
                    vals.append(name)
                    c.execute(f"UPDATE presets SET {', '.join(sets)} WHERE name=?",
                              vals)
            else:
                c.execute(
                    f"INSERT INTO presets ({', '.join(_COLS)}) "
                    f"VALUES ({', '.join('?' * len(_COLS))})",
                    (name, f.get("role"), f.get("alias"), f.get("port"),
                     f.get("gpu", ""), f.get("served_id"), f.get("vram_gib"),
                     json.dumps(f.get("strengths") or []), f.get("binary"),
                     f.get("remote_host", ""), f.get("backend") or "",
                     json.dumps(f.get("caps") or {}),
                     f.get("api_key_env"), 1 if f.get("archived") else 0,
                     conf or "", "",
                     time.time(),
                     json.dumps(f["measured"]) if f.get("measured") else None,
                     json.dumps(f["profile"]) if f.get("profile") else None))

    def delete(self, name: str) -> None:
        self.ensure()
        with self._conn() as c:
            used = [r["slot"] for r in
                    c.execute("SELECT slot FROM slots WHERE preset=?", (name,))]
            if used:
                raise ValueError(
                    f"{name!r} serves slot(s) {', '.join(used)} — reassign first")
            cur = c.execute("DELETE FROM presets WHERE name=?", (name,))
            if cur.rowcount == 0:
                raise KeyError(name)
        try:
            (self.cache_dir / f"{name}.conf").unlink(missing_ok=True)
        except Exception:
            pass

    def set_slot(self, slot: str, preset: str) -> None:
        if not _NAME_RE.match(slot or ""):
            raise ValueError(f"invalid slot name {slot!r}")
        preset = (preset or "").strip()
        if not preset:
            # "" = slot explicitly DISABLED (stored, so the preset-named-like-
            # the-slot fallback in resolve_slot does not resurrect it). The
            # brain may not be disabled — the orchestrator needs it.
            if slot == "brain":
                raise ValueError("the brain slot may not be empty — the "
                                 "orchestrator itself runs on it")
            self.ensure()
            with self._conn() as c:
                c.execute("INSERT OR REPLACE INTO slots VALUES (?,?)",
                          (slot, ""))
            return
        self.ensure()
        with self._conn() as c:
            if not c.execute("SELECT 1 FROM presets WHERE name=?",
                             (preset,)).fetchone():
                raise KeyError(preset)
            c.execute("INSERT OR REPLACE INTO slots VALUES (?,?)", (slot, preset))

    # ---- GPU topology -----------------------------------------------------
    def get_gpus(self) -> tuple[list[str], dict]:
        """(ids, info) — the available cards. info: {id: {label, vram_gib}}."""
        self.ensure()
        with self._conn() as c:
            rows = {r["key"]: r["value"] for r in c.execute("SELECT * FROM meta")}
        ids = json.loads(rows.get("gpus") or "[]")
        info = json.loads(rows.get("gpu_info") or "{}")
        return ids, (info if isinstance(info, dict) else {})

    def set_gpus(self, ids: list, info: dict | None = None) -> None:
        """Replace the topology. Refuses to drop a card a preset still uses."""
        clean = []
        for g in ids:
            g = str(g).strip().lower()
            if not _ID_RE.match(g):
                raise ValueError(f"invalid GPU id {g!r}")
            if g not in clean:
                clean.append(g)
        if not clean:
            raise ValueError("at least one GPU is required")
        clean.sort(key=_nat_key)
        self.ensure()
        with self._conn() as c:
            used = set()
            for r in c.execute("SELECT name, gpu FROM presets"):
                for g in gpu_list({"gpu": r["gpu"]}):
                    if g not in clean:
                        used.add(f"{r['name']} (GPU {g})")
            if used:
                raise ValueError("GPU still in use by: " + ", ".join(sorted(used)))
            c.execute("INSERT OR REPLACE INTO meta VALUES ('gpus',?)",
                      (json.dumps(clean),))
            if info is not None:
                c.execute("INSERT OR REPLACE INTO meta VALUES ('gpu_info',?)",
                          (json.dumps(info),))

    # ---- binary registry ----------------------------------------------------
    # Each build: {path, device_env, type}. `type` is the LAUNCH BACKEND —
    # llama (default; argv assembled by start-model.sh), vllm/radiance/saber
    # (argv by runtime/launch_argv.py). Legacy entries without a type are
    # llama builds, so existing registries seed unchanged.
    BINARY_TYPES = ("llama", "vllm", "radiance", "saber")
    DEFAULT_BINARY_TYPE = "llama"

    def get_binaries(self) -> dict:
        """{name: {path, device_env, type?}} — the available server builds."""
        self.ensure()
        with self._conn() as c:
            r = c.execute(
                "SELECT value FROM meta WHERE key='binaries'").fetchone()
        try:
            d = json.loads(r["value"]) if r else {}
        except Exception:
            d = {}
        return d if isinstance(d, dict) else {}

    def set_binaries(self, bins: dict) -> None:
        """Replace the registry. Refuses to drop a build a preset still uses."""
        clean = {}
        for name, e in (bins or {}).items():
            name = str(name or "").strip()
            if not _NAME_RE.match(name):
                raise ValueError(f"invalid binary name {name!r}")
            e = e or {}
            path = str(e.get("path") or "").strip()
            if not path:
                raise ValueError(f"binary {name!r}: path may not be empty")
            env = str(e.get("device_env") or "").strip()
            if not env:
                # empty = no GPU pinning (CPU builds) — the launcher only
                # consults device_env when a preset actually pins cards,
                # where its own DEFAULT_DEVICE_ENV fallback still applies
                env = ""
            elif not _ENV_RE.match(env):
                raise ValueError(f"binary {name!r}: invalid device_env {env!r}")
            btype = str(e.get("type") or "").strip() or self.DEFAULT_BINARY_TYPE
            if btype not in self.BINARY_TYPES:
                raise ValueError(
                    f"binary {name!r}: invalid type {btype!r} — "
                    f"one of {', '.join(self.BINARY_TYPES)}")
            clean[name] = {"path": path, "device_env": env, "type": btype}
        self.ensure()
        with self._conn() as c:
            used = [r["name"] for r in c.execute(
                "SELECT name, binary FROM presets")
                if r["binary"] and r["binary"] not in clean]
            if used:
                raise ValueError("binary still in use by preset(s): "
                                 + ", ".join(sorted(used)))
            c.execute("INSERT OR REPLACE INTO meta VALUES ('binaries',?)",
                      (json.dumps(clean),))

    def binary_for(self, p: dict) -> tuple[str, str]:
        """(path, device_env) for a preset — ("", "") when it uses the
        launcher default. Raises ValueError for a dangling binary name."""
        b = (p or {}).get("binary") or ""
        if not b:
            return "", ""
        e = self.get_binaries().get(b)
        if not e:
            raise ValueError(f"binary {b!r} not in the registry")
        return e["path"], e.get("device_env") or DEFAULT_DEVICE_ENV

    def binary_type(self, p: dict) -> str:
        """Launch backend for a preset's binary — DEFAULT_BINARY_TYPE when
        unset, for legacy entries without a type, or for a dangling name
        (binary_for reports that error where it matters)."""
        b = (p or {}).get("binary") or ""
        e = self.get_binaries().get(b) if b else None
        return str((e or {}).get("type") or self.DEFAULT_BINARY_TYPE)

    def resolve(self, name: str) -> dict | None:
        """Slot-or-preset name → config-shaped preset (for the launcher)."""
        self.ensure()
        with self._conn() as c:
            r = c.execute("SELECT preset FROM slots WHERE slot=?", (name,)).fetchone()
            pname = r["preset"] if r else name
            row = c.execute("SELECT * FROM presets WHERE name=?", (pname,)).fetchone()
        return self._row_to_cfg(row) if row else None


def load_into_config(config: dict) -> bool:
    """Layer DB presets + slots + GPU topology over config['models']; seed from
    YAML on first use. Fail-safe: any error leaves the YAML values in place."""
    try:
        models = config.setdefault("models", {})
        store = PresetStore(db_path_for(config))
        store.ensure(seed_models=models)
        presets, slots = store.load()
        if presets:
            models["presets"] = presets
            if slots:
                models["slots"] = slots
        gpus, gpu_info = store.get_gpus()
        if gpus:
            models["gpus"] = gpus
        if gpu_info:
            models["gpu_info"] = gpu_info
        bins = store.get_binaries()
        if bins:
            models["binaries"] = bins
        try:
            from runtime import cloud_store  # lazy: avoids the import cycle
            cloud_store.load_into_config(config)
        except Exception:
            pass
        return True
    except Exception as e:
        print(f"[preset_store] DB layer skipped: {e}", file=sys.stderr)
        return False


def _cli_resolve(name: str) -> int:
    """Print the shell assignments start-model.sh evals in name mode.

    Every value is shlex.quote()d (error text included): catalog fields like
    served_id and binary paths are admin-editable and pass through raw, so an
    unquoted value would be a shell-injection sink at the eval site."""
    def _q(v) -> str:
        return shlex.quote(str(v))

    try:
        cfg = _read_yaml_config()
        store = PresetStore(db_path_for(cfg))
        store.ensure(seed_models=(cfg.get("models") or {}))
        p = store.resolve(name)
    except Exception as e:
        print(f'echo {_q("Error: preset catalog unreadable: " + str(e))} >&2; exit 1')
        return 0
    if not p:
        # distinguish "slot disabled" from "unknown name" for a clearer error
        try:
            store.ensure()
            with store._conn() as c:
                r = c.execute("SELECT preset FROM slots WHERE slot=?",
                              (name,)).fetchone()
            empty = r is not None and not r["preset"]
        except Exception:
            empty = False
        msg = (f'Error: slot "{name}" is empty — assign a preset in '
               f'admin → Models → Presets (Boot model slots) to enable it'
               if empty else
               f'Error: preset "{name}" not found in preset catalog')
        print(f'echo {_q(msg)} >&2; exit 1')
        return 0
    if (p.get("remote_host") or "").strip():
        label = BACKEND_LABELS.get(p.get("backend") or "", "llama-server")
        msg = (f'Error: preset "{name}" is REMOTE — served by '
               f'{remote_base(p)}, not launched on this box. Start {label} '
               f'there instead.')
        print(f'echo {_q(msg)} >&2; exit 1')
        return 0
    try:
        bin_path, bin_env = store.binary_for(p)
    except ValueError as e:
        print(f'echo {_q("Error: " + str(e))} >&2; exit 1')
        return 0
    print(f'_PRESET_FILE={_q(p.get("preset", ""))}')
    print(f'_PORT={_q(p.get("port") or 8080)}')
    print(f'_GPU={_q(p.get("gpu", "0"))}')
    print(f'_ALIAS={_q(p.get("served_id") or name)}')
    print(f'_VRAM={_q(p.get("vram_gib") or "")}')
    print(f'_BIN={_q(bin_path)}')
    print(f'_BIN_DEVICE_ENV={_q(bin_env)}')
    print(f'_BIN_TYPE={_q(store.binary_type(p))}')
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "resolve":
        sys.exit(_cli_resolve(sys.argv[2]))
    print(__doc__)
    sys.exit(2)
