"""DB-backed cloud model catalog (the llm.call escalation path).

config/litellm.yaml + the runtime.yaml costs table + the llm.call alias map
are the factory SEED: on first use the cloud models are imported into a
`cloud_models` table in the preset DB; from then on the DB is the live source
of truth, edited in admin → Models → Presets → Cloud models. API keys never land in
the DB — a row stores only the NAME of the env var (`key_env`); the keys
themselves stay in jaynet.env.

On every admin change (and at litellm-proxy ExecStartPre) the proxy config is
re-rendered to <data>/litellm.yaml — next to presets.db, OUTSIDE the repo, so
the live git checkout stays pristine. The repo's config/litellm.yaml remains
as the pristine seed and as the boot fallback.

Layered into runtime.config as:
  models.cloud  = {friendly: {litellm_alias, provider_model, api_base,
                              key_env, thinking, role}}   (enabled rows only)
  costs[alias]  = {input, output}                          (per litellm alias)

Stdlib-only except a lazy yaml import on the seed/render paths (those run in
the web service or the litellm venv, both of which have pyyaml).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import sys
import time
from pathlib import Path

try:
    from runtime.preset_store import db_path_for, remote_base
    from runtime.preset_store import load_into_config as _ps_load
except ImportError:  # run as a plain script (litellm-proxy ExecStartPre)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from runtime.preset_store import db_path_for, remote_base
    from runtime.preset_store import load_into_config as _ps_load
from runtime.env import env

_LOCAL = ("local-orchestrator", "local-specialist",
          "local-specialist2", "local-specialist3", "local-vision",
          "local-chat", "local-swarm")
_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_THINKING = ("on", "off")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cloud_models(
  name TEXT PRIMARY KEY,
  litellm_alias TEXT, provider_model TEXT, api_base TEXT, key_env TEXT,
  input_cost REAL, output_cost REAL, thinking TEXT, fallbacks TEXT,
  enabled INTEGER, role TEXT, updated_at REAL, strengths TEXT DEFAULT '[]');
"""
_COLS = ("name", "litellm_alias", "provider_model", "api_base", "key_env",
         "input_cost", "output_cost", "thinking", "fallbacks", "enabled",
         "role", "updated_at", "strengths")

# Seed-only metadata the litellm.yaml can't supply: friendly alias, the short
# role shown in the llm.call enum, and the default thinking behavior.
_META = {
    "kimi-k3":    ("kimi",   "preferred frontier (Moonshot K3, 1M ctx, always-on reasoning)", "on"),
    "glm-5.2":    ("glm",    "coding + 1M context", "on"),
    "gemini-pro": ("gemini", "reasoning / second opinion", "on"),
    "qwen-plus":  ("qwen",   "cheap/fast bulk checks", "off"),
}


def _litellm_seed_path() -> str:
    return env(
        "ORCH_LITELLM_CONFIG",
        os.path.join(env("ORCH_HOME", "/srv/orchestrator"),
                     "config", "litellm.yaml"))


def out_path_for(config: dict | None) -> str:
    """Where the rendered proxy config lives: next to the preset DB."""
    return str(Path(db_path_for(config)).parent / "litellm.yaml")


def _parse_seed(litellm_cfg: dict, costs: dict) -> list[dict]:
    """litellm.yaml model_list + router fallbacks + costs → table rows."""
    fb = {}
    for entry in ((litellm_cfg.get("router_settings") or {}).get("fallbacks") or []):
        for alias, targets in (entry or {}).items():
            fb[alias] = list(targets or [])
    rows = []
    for m in (litellm_cfg.get("model_list") or []):
        alias = (m or {}).get("model_name")
        if not alias or alias in _LOCAL:
            continue
        p = m.get("litellm_params") or {}
        key = str(p.get("api_key") or "")
        key_env = key.split("/", 1)[1] if key.startswith("os.environ/") else ""
        friendly, role, thinking = _META.get(alias, (alias, "", "on"))
        cost = costs.get(alias) or {}
        rows.append({
            "name": friendly, "litellm_alias": alias,
            "provider_model": p.get("model") or "",
            "api_base": p.get("api_base") or "", "key_env": key_env,
            "input_cost": float(cost.get("input") or 0),
            "output_cost": float(cost.get("output") or 0),
            "thinking": thinking, "fallbacks": fb.get(alias, []),
            "enabled": 1, "role": role,
        })
    return rows


class CloudStore:
    def __init__(self, db_path: str):
        self.db_path = str(db_path)

    def _conn(self) -> sqlite3.Connection:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(self.db_path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def ensure(self, seed: dict | None = None) -> None:
        with self._conn() as c:
            # WAL + NORMAL like the other stores (readiness audit DB-1).
            c.executescript("PRAGMA journal_mode=WAL;\n"
                            "PRAGMA synchronous=NORMAL;\n"
                            "PRAGMA busy_timeout=10000;")
            c.executescript(_SCHEMA)
            if "strengths" not in {r[1] for r in c.execute("PRAGMA table_info(cloud_models)")}:
                c.execute("BEGIN IMMEDIATE")
                if "strengths" not in {r[1] for r in c.execute("PRAGMA table_info(cloud_models)")}:
                    c.execute("ALTER TABLE cloud_models ADD COLUMN strengths TEXT DEFAULT '[]'")
            n = c.execute("SELECT COUNT(*) FROM cloud_models").fetchone()[0]
            if n == 0 and seed:
                for r in _parse_seed(seed.get("litellm") or {},
                                     seed.get("costs") or {}):
                    self._insert(c, r)

    @staticmethod
    def _insert(c: sqlite3.Connection, r: dict) -> None:
        c.execute(
            f"INSERT OR REPLACE INTO cloud_models ({', '.join(_COLS)}) "
            f"VALUES ({', '.join('?' * len(_COLS))})",
            (r["name"], r["litellm_alias"], r["provider_model"], r["api_base"],
             r["key_env"], r["input_cost"], r["output_cost"], r["thinking"],
             json.dumps(list(r.get("fallbacks") or [])), int(r.get("enabled", 1)),
             r.get("role") or "", time.time(), json.dumps(r.get("strengths") or [])))

    # ---- read ---------------------------------------------------------------
    @staticmethod
    def _row(r: sqlite3.Row) -> dict:
        return {"name": r["name"], "litellm_alias": r["litellm_alias"],
                "provider_model": r["provider_model"], "api_base": r["api_base"],
                "key_env": r["key_env"], "input_cost": r["input_cost"],
                "output_cost": r["output_cost"], "thinking": r["thinking"],
                "fallbacks": json.loads(r["fallbacks"] or "[]"),
                "strengths": json.loads(r["strengths"] or "[]"),
                "enabled": bool(r["enabled"]), "role": r["role"] or ""}

    def list(self) -> list[dict]:
        self.ensure()
        with self._conn() as c:
            return [self._row(r) for r in c.execute(
                "SELECT * FROM cloud_models ORDER BY rowid")]

    # ---- write --------------------------------------------------------------
    @staticmethod
    def _clean(r: dict) -> dict:
        name = str(r.get("name") or "").strip().lower()
        alias = str(r.get("litellm_alias") or "").strip().lower()
        for label, v in (("name", name), ("litellm_alias", alias)):
            if not _ALIAS_RE.match(v):
                raise ValueError(f"invalid {label} {v!r}")
        if alias.startswith("local-"):
            raise ValueError(f"{alias!r} is reserved for local preset aliases")
        provider = str(r.get("provider_model") or "").strip()
        if not provider:
            raise ValueError(f"{name}: provider_model may not be empty")
        api_base = str(r.get("api_base") or "").strip()
        if "openrouter.ai" in api_base and not provider.startswith("openrouter/"):
            raise ValueError(
                f"{name}: provider_model needs the openrouter/ provider prefix "
                f"when routing via OpenRouter — use openrouter/{provider}. "
                "Without it LiteLLM drops the deployment ('LLM Provider NOT "
                "provided') and the alias silently vanishes from /v1/models.")
        key_env = str(r.get("key_env") or "").strip()
        if key_env and not _ENV_RE.match(key_env):
            raise ValueError(f"{name}: invalid key_env {key_env!r}")
        thinking = str(r.get("thinking") or "on").strip().lower()
        if thinking not in _THINKING:
            raise ValueError(f"{name}: thinking must be one of {_THINKING}")
        tags = r.get("strengths", [])
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise ValueError(f"{name}: strengths must be a list of tags")
        return {
            "strengths": list(dict.fromkeys(t.strip().lower() for t in tags if t.strip())),
            "name": name, "litellm_alias": alias, "provider_model": provider,
            "api_base": str(r.get("api_base") or "").strip(),
            "key_env": key_env,
            "input_cost": max(0.0, float(r.get("input_cost") or 0)),
            "output_cost": max(0.0, float(r.get("output_cost") or 0)),
            "thinking": thinking,
            "fallbacks": [str(f).strip() for f in (r.get("fallbacks") or [])
                          if str(f).strip()],
            "enabled": 1 if r.get("enabled", True) else 0,
            "role": str(r.get("role") or "").strip(),
        }

    def replace_all(self, rows: list[dict]) -> None:
        clean, names, aliases = [], set(), set()
        for r in rows:
            cr = self._clean(r)
            if cr["name"] in names or cr["litellm_alias"] in aliases:
                raise ValueError(f"duplicate name/alias: {cr['name']}")
            names.add(cr["name"]); aliases.add(cr["litellm_alias"])
            clean.append(cr)
        self.ensure()
        with self._conn() as c:
            c.execute("DELETE FROM cloud_models")
            for r in clean:
                self._insert(c, r)


def _read_yaml(path: str) -> dict:
    try:
        import yaml
        return yaml.safe_load(open(path)) or {}
    except Exception:
        return {}


def load_into_config(config: dict) -> bool:
    """Layer DB cloud models over config (models.cloud + costs); seed on first
    use. Fail-safe: any error leaves the YAML/module defaults in place."""
    try:
        store = CloudStore(db_path_for(config))
        store.ensure(seed={"litellm": _read_yaml(_litellm_seed_path()),
                           "costs": config.get("costs") or {}})
        rows = store.list()
        cloud = {}
        for r in rows:
            if not r["enabled"]:
                continue
            cloud[r["name"]] = {k: r[k] for k in
                                ("litellm_alias", "provider_model", "api_base",
                                 "key_env", "thinking", "role", "strengths")}
            config.setdefault("costs", {})[r["litellm_alias"]] = {
                "input": r["input_cost"], "output": r["output_cost"]}
        from runtime.preset_store import PresetStore
        models = config.setdefault("models", {})
        models["cloud"] = cloud
        models["routing_order"] = PresetStore(store.db_path).model_order()
        # refresh llm.call's alias map + enum so edits apply without a restart
        try:
            from tools.llm import cloud_models
            cloud_models.set_active(cloud)
        except Exception:
            pass
        return True
    except Exception as e:
        print(f"[cloud_store] DB layer skipped: {e}", file=sys.stderr)
        return False


def _seed_timeouts() -> tuple[int, int]:
    """(router timeout, request_timeout) from the seed config/litellm.yaml,
    600/600 when unreadable. The rendered file is what the proxy actually
    runs — hardcoding shorter values here silently overrides the seed (a
    120s render killed long local thinking turns with LiteLLM 408s live)."""
    try:
        seed = _read_yaml(_litellm_seed_path())
        router = int(((seed.get("router_settings") or {}).get("timeout")) or 600)
        req = int(((seed.get("litellm_settings") or {})
                   .get("request_timeout")) or 600)
        return router, req
    except Exception:
        return 600, 600


def _seed_extra_params() -> dict[str, dict]:
    """Alias → extra litellm_params from the seed config/litellm.yaml that
    the DB has no columns for (extra_body, thinking, …). The DB columns
    always win — the seed only supplements. Without this, seed-only keys
    (like the glm-5.2 OpenRouter provider-order pin) were dead config on
    every install that renders (audit #11 D1)."""
    try:
        seed = _read_yaml(_litellm_seed_path())
    except Exception:
        return {}
    out = {}
    _DB_KEYS = {"model", "api_key", "api_base"}
    for m in (seed.get("model_list") or []):
        params = dict(m.get("litellm_params") or {})
        extra = {k: v for k, v in params.items() if k not in _DB_KEYS}
        if extra and m.get("model_name"):
            out[str(m["model_name"])] = extra
    return out


def render(config: dict) -> str:
    """The full litellm.yaml for the proxy: local entries from the preset
    catalog, cloud entries from the DB (enabled rows only)."""
    import yaml
    models = config.get("models") or {}
    presets = models.get("presets") or {}
    slots = models.get("slots") or {}

    model_list = []
    brain = presets.get(slots.get("brain", "brain")) or {}
    for slot, alias in (("brain", "local-orchestrator"),
                        ("specialist", "local-specialist")):
        p = presets.get(slots.get(slot, slot)) or {}
        if slot == "specialist" and not p and brain \
                and "specialist" in slots and not slots["specialist"]:
            # specialist disabled: keep the alias alive by pointing it at the
            # brain target (explicit empty-slot degradation only)
            p = brain
        # remote presets are served off-box (llama-server, vLLM, Ollama, …) —
        # point the alias at that endpoint instead of the local launcher
        host = (p.get("remote_host") or "").strip()
        api_base = (remote_base(p) if host
                    else f"http://127.0.0.1:{p.get('port') or 8080}") + "/v1"
        # keyed adopted server → env indirection; the key never lands in yaml
        key_env = (p.get("api_key_env") or "").strip() if host else ""
        model_list.append({
            "model_name": alias,
            "litellm_params": {
                "model": f"openai/{p.get('served_id') or alias}",
                "api_base": api_base,
                "api_key": f"os.environ/{key_env}" if key_env else "not-needed",
                "max_tokens": 8192,
                # Response cache off for local aliases (audit 2026-09-23 #2):
                # llama.cpp's prompt cache covers the useful part, and cached
                # replays fake unanimity in council.vote / judge re-grades.
                "cache": {"no-cache": True, "no-store": True},
            }})
    # optional helper slots (extra specialists, vision): rendered only while
    # their slot is assigned
    for slot, alias in (("specialist2", "local-specialist2"),
                        ("specialist3", "local-specialist3"),
                        ("vision", "local-vision")):
        if not slots.get(slot):
            continue
        p = presets.get(slots[slot]) or {}
        if not p:
            continue
        host = (p.get("remote_host") or "").strip()
        api_base = (remote_base(p) if host
                    else f"http://127.0.0.1:{p.get('port') or 8080}") + "/v1"
        key_env = (p.get("api_key_env") or "").strip() if host else ""
        model_list.append({
            "model_name": alias,
            "litellm_params": {
                "model": f"openai/{p.get('served_id') or alias}",
                "api_base": api_base,
                "api_key": f"os.environ/{key_env}" if key_env else "not-needed",
                "max_tokens": 8192,
                "cache": {"no-cache": True, "no-store": True},  # see above
            }})

    # Public non-slot role aliases (`local-chat`, `local-swarm`): each resolves
    # top-first among active (non-archived) presets carrying that alias in
    # catalog priority order. Multi-replica swarm fan-out uses each replica's
    # exact `local-preset-<name>` deployment below for parallel load balancing.
    for role_alias in ("local-chat", "local-swarm"):
        role_p = next(
            (p for p in presets.values()
             if isinstance(p, dict) and not p.get("archived")
             and p.get("alias") == role_alias),
            None,
        )
        if role_p:
            host = (role_p.get("remote_host") or "").strip()
            if host or role_p.get("port"):
                api_base = (remote_base(role_p) if host
                            else f"http://127.0.0.1:{role_p.get('port')}") + "/v1"
                key_env = (role_p.get("api_key_env") or "").strip() if host else ""
                model_list.append({
                    "model_name": role_alias,
                    "litellm_params": {
                        "model": f"openai/{role_p.get('served_id') or role_alias}",
                        "api_base": api_base,
                        "api_key": f"os.environ/{key_env}" if key_env else "not-needed",
                        "max_tokens": 8192,
                        "cache": {"no-cache": True, "no-store": True},
                    }})

    # Exact-preset deployments used by request-scoped strength fallback chains
    # and multi-replica swarm scaling (local-preset-<name> + -r1..-rN).
    from runtime.preset_store import (
        internal_preset_alias,
        swarm_replica_alias,
        swarm_replica_ports,
    )
    for name, p in presets.items():
        if p.get("archived") or not p.get("alias"):
            continue
        host = (p.get("remote_host") or "").strip()
        if not host and not p.get("port"):
            continue
        api_base = (remote_base(p) if host
                    else f"http://127.0.0.1:{p.get('port')}") + "/v1"
        key_env = (p.get("api_key_env") or "").strip() if host else ""
        model_list.append({
            "model_name": internal_preset_alias(name),
            "litellm_params": {
                "model": f"openai/{p.get('served_id') or p.get('alias')}",
                "api_base": api_base,
                "api_key": f"os.environ/{key_env}" if key_env else "not-needed",
                "max_tokens": 8192,
                "cache": {"no-cache": True, "no-store": True},
            }})
        for idx, rport in enumerate(swarm_replica_ports(presets, name)[1:], start=1):
            model_list.append({
                "model_name": swarm_replica_alias(name, idx),
                "litellm_params": {
                    "model": f"openai/{p.get('served_id') or p.get('alias')}",
                    "api_base": f"http://127.0.0.1:{rport}/v1",
                    "api_key": "not-needed",
                    "max_tokens": 8192,
                    "cache": {"no-cache": True, "no-store": True},
                }})

    rows = CloudStore(db_path_for(config)).list()
    enabled = [r for r in rows if r["enabled"]]
    valid = {r["litellm_alias"] for r in enabled} | set(_LOCAL)
    seed_extra = _seed_extra_params()
    for r in enabled:
        params = {"model": r["provider_model"]}
        if r["key_env"]:
            params["api_key"] = f"os.environ/{r['key_env']}"
        if r["api_base"]:
            params["api_base"] = r["api_base"]
        # Seed-only extras (extra_body provider pins, …) ride along; the
        # DB columns above win on any overlap.
        for k, v in (seed_extra.get(r["litellm_alias"]) or {}).items():
            params.setdefault(k, v)
        model_list.append({"model_name": r["litellm_alias"],
                           "litellm_params": params})

    names = [str(m.get("model_name") or "") for m in model_list]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ValueError("duplicate LiteLLM model group(s): " + ", ".join(duplicates))

    # Local strength fallbacks are request-scoped and come from the ordered
    # preset catalog. Only cloud aliases keep statically configured chains.
    fallbacks = []
    for r in enabled:
        fb = [f for f in r["fallbacks"] if f in valid
              and f != r["litellm_alias"]]
        if fb:
            fallbacks.append({r["litellm_alias"]: fb})

    router_timeout, request_timeout = _seed_timeouts()
    doc = {
        "model_list": model_list,
        "router_settings": {
            "routing_strategy": "simple-shuffle", "num_retries": 2,
            "timeout": router_timeout, "fallbacks": fallbacks},
        "litellm_settings": {
            # Response cache for the CLOUD aliases; the local entries above
            # opt out per-model (cache no-cache/no-store).
            "cache": True,
            "cache_params": {"type": "local", "ttl": 600},
            "set_verbose": False, "drop_params": True,
            "request_timeout": request_timeout},
        "general_settings": {
            # Optional: only keyed installs need proxy auth. The proxy binds
            # 127.0.0.1, so a keyless proxy (no master_key) enforces no auth.
            **({"master_key": "os.environ/LITELLM_MASTER_KEY"}
               if os.environ.get("LITELLM_MASTER_KEY") else {}),
            "ui_access_mode": "admin_only"},
    }
    header = (
        "# GENERATED by the orchestrator (admin → Models → Presets → Cloud models) —\n"
        "# do not edit; changes are overwritten. Seed: config/litellm.yaml.\n")
    return header + yaml.safe_dump(doc, sort_keys=False, width=120)


def write_rendered(config: dict, out: str | None = None) -> str:
    """Render + atomically write the proxy config. Returns the path."""
    out = out or out_path_for(config)
    text = render(config)
    p = Path(out)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    # Owner-only like the rest of the data dir (readiness audit DB-7: the
    # rendered proxy config was the one 0644 file in a 0600 world).
    os.chmod(tmp, 0o600)
    tmp.replace(p)
    return str(p)


def _cli_render() -> int:
    """ExecStartPre hook: regenerate the proxy config from the DB. Never
    blocks the proxy — on any failure the seed file is copied instead."""
    cfg = _read_yaml(env(
        "ORCH_CONFIG",
        os.path.join(env("ORCH_HOME", "/srv/orchestrator"),
                     "config", "runtime.yaml")))
    try:
        _ps_load(cfg)        # layers DB presets + slots AND cloud models
        out = write_rendered(cfg)
        print(f"[cloud_store] rendered {out}")
    except Exception as e:
        out = out_path_for(cfg)
        try:
            shutil.copyfile(_litellm_seed_path(), out)
            print(f"[cloud_store] render failed ({e}); copied seed to {out}",
                  file=sys.stderr)
        except Exception as e2:
            print(f"[cloud_store] fallback copy failed: {e2}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "render":
        sys.exit(_cli_render())
    print(__doc__)
    sys.exit(2)
