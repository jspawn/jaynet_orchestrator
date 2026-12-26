"""Shared selection and subprocess environment for interactive JayNet Browser."""
from __future__ import annotations

import os
from pathlib import Path

from tools.browser.session import system_chromium


def jaynet_binary() -> str:
    # The service selects the backend once at startup, including tool discovery.
    return os.environ.get("JAYNET_BROWSER_BIN", "").strip()


def browser_env() -> dict[str, str]:
    # Keep the same registry and agent-browser socket location across calls.
    # Never pass service credentials or inherited browser launch overrides.
    env = {k: os.environ[k] for k in ("HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "LANG")
           if os.environ.get(k)}
    env["PATH"] = os.pathsep.join((os.environ.get("PATH", os.defpath),
                                  str(Path.home() / ".local" / "bin")))
    if chromium := system_chromium({}):
        env["AGENT_BROWSER_EXECUTABLE_PATH"] = chromium
    return env
