"""h5i plugin hooks — per-run browser session cleanup.

browser.browse opens per-run sessions (jaynet-<run-id8>); the model almost
never calls close, and h5i keeps a live browser process + registry record
per open session forever (live: ~80 stale jaynet-* sessions, all "still
live", blocking `h5i browser rm`). The default session name is
deterministic, so this hook recomputes it from the run id — no shared state
with the tool module (plugin files load standalone, not as a package).

Explicit `session=` overrides are deliberate multi-session flows and stay
user-managed (the hook only reaps the per-run default).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from plugins.h5i.backend import browser_env, jaynet_binary


def _user_local_bin() -> str:
    """~/.local/bin/h5i when executable — the no-sudo install location the
    service PATH may not carry (same fallback as tools/h5i/browse.py)."""
    local = Path.home() / ".local" / "bin" / "h5i"
    return str(local) if local.is_file() and os.access(local, os.X_OK) else ""


def on_run_end(payload: dict) -> None:
    """Close the run's default h5i browser session if the run used
    browser.browse. Best-effort: any failure (no binary, no such session,
    busy session) is swallowed — run finish must never break on cleanup."""
    if "browser.browse" not in ((payload or {}).get("tools") or []):
        return
    rid = str((payload or {}).get("request_id") or "")
    if not rid:
        return
    binary = ""
    cfg = ((payload or {}).get("config") or {})
    p = str(((cfg.get("plugins") or {}).get("h5i") or {}).get("binary") or "").strip()
    if jaynet_binary():
        binary = jaynet_binary()
    elif p:
        binary = p                     # configured path wins, same as the tools
    else:
        binary = shutil.which("h5i") or ""
    if not binary:
        binary = _user_local_bin()
    if not binary:
        return
    try:
        from plugins.h5i.session_id import session_id
        from runtime.tool_base import scrub_env
        subprocess.run(
            [binary, "browser", "close", "--session", session_id(payload.get("owner"), rid)],
            env=browser_env() if jaynet_binary() else scrub_env(dict(os.environ)),
            capture_output=True, timeout=10)
    except Exception:
        pass
