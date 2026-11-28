#!/usr/bin/env bash
# brain-swap — point a model slot at a preset and restart the process.
#
#   brain-swap.sh <preset-name> [slot]     # slot defaults to brain
#
# Verifies the served model afterwards (polls the slot's port). Reads
# JAYNET_WEB_TOKEN from ~/.config/jaynet.env (override: JAYNET_ENV_FILE,
# JAYNET_ADMIN). Rollback is the same command with the old preset name —
# presets are never deleted by a swap.
set -euo pipefail
PRESET="${1:?usage: brain-swap.sh <preset-name> [slot]}"
SLOT="${2:-brain}"
ENV_FILE="${JAYNET_ENV_FILE:-$HOME/.config/jaynet.env}"
ADMIN="${JAYNET_ADMIN:-http://127.0.0.1:8071}"

# JSON construction and token handling stay in Python: preset/slot strings
# cannot inject shell/JSON, and the token never appears in process argv.
python3 - "$PRESET" "$SLOT" "$ADMIN" "$ENV_FILE" <<'PY'
import json, re, sys, time, urllib.request

preset, slot, admin, env_file = sys.argv[1:]
match = None
with open(env_file, encoding="utf-8") as f:
    for line in f:
        match = re.match(r"^(?:JAYNET|ORCH)_WEB_TOKEN=(.*)$", line.rstrip("\n"))
        if match:
            break
if not match:
    raise SystemExit("no JayNet web token in " + env_file)
token = match.group(1).strip().strip("\"'")


def call(path, payload=None, method=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(admin + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as response:
        raw = response.read()
    return json.loads(raw) if raw else {}


print(f">> slot {slot} -> {preset}")
result = call("/api/admin/preset-slots", {"updates": {slot: preset}}, "PUT")
print("   slots:", result["slots"])
print(">> restarting", slot)
call(f"/api/admin/processes/{slot}/restart", {}, "POST")
presets = call("/api/admin/presets")["presets"]
port = next(p["port"] for p in presets if p["name"] == preset)
print(f">> waiting for :{port} to serve")
for attempt in range(1, 21):
    time.sleep(10)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=5) as r:
            served = json.load(r)["data"][0]["id"]
        print(">> serving:", served)
        raise SystemExit(0)
    except Exception:
        print(f"   ... loading ({attempt * 10}s)")
raise SystemExit("!! not serving after 200s — check Admin → Models → Servers → logs")
PY
