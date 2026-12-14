#!/usr/bin/env bash
# eval-delta — start an eval run against the live JayNet admin API.
#
#   eval-delta.sh                 # delta: all cases, stable (3x-pass) skipped,
#                                 #   10% randomly re-included as sentinels
#   eval-delta.sh ID [ID...]      # explicit case ids (skip_stable is bulk-only)
#
# Reads JAYNET_WEB_TOKEN from ~/.config/jaynet.env (override: JAYNET_ENV_FILE,
# JAYNET_ADMIN). Prints the API reply and the run status after a short wait.
set -euo pipefail
ENV_FILE="${JAYNET_ENV_FILE:-$HOME/.config/jaynet.env}"
ADMIN="${JAYNET_ADMIN:-http://127.0.0.1:8071}"
TOKEN="$(grep -m1 -E '^(JAYNET|ORCH)_WEB_TOKEN=' "$ENV_FILE" | cut -d= -f2- | tr -d "\"'")"

if [[ $# -gt 0 ]]; then
    BODY=$(python3 -c 'import json,sys; print(json.dumps({"ids":sys.argv[1:]}))' "$@")
else
    BODY='{"all": true, "skip_stable": true}'
fi

printf 'Authorization: Bearer %s\n' "$TOKEN" | curl -sf -X POST -H @- -H 'Content-Type: application/json' \
    -d "$BODY" "$ADMIN/api/admin/evals/run"
echo
sleep 15
printf 'Authorization: Bearer %s\n' "$TOKEN" | curl -sf -H @- "$ADMIN/api/admin/evals/run-status"
echo
