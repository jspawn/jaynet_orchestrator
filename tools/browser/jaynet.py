"""Isolated, one-fetch Chromium sessions via the JayNet Browser executable."""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from contextlib import suppress
from pathlib import Path

from runtime import eval_integrity
from tools.browser import session

_MAX_BYTES = 4 * 1024 * 1024


def browser_path() -> str:
    """Find user-installed agent-browser even when the child gets a temporary HOME."""
    paths = [entry for entry in os.environ.get("PATH", os.defpath).split(os.pathsep) if entry]
    local = str(Path.home() / ".local" / "bin")
    if local not in paths:
        paths.append(local)
    return os.pathsep.join(paths)


def resolve(cfg, bcfg, args):
    mode = cfg.get("backend", "playwright")
    if mode not in ("auto", "jaynet", "playwright"):
        raise RuntimeError("Unknown web render backend")
    # Evaluations require Playwright's per-request integrity interception.
    if mode == "playwright" or eval_integrity.ACTIVE.get() is not None:
        return None
    if args.get("wait_until") or "width" in args or "height" in args:
        return None  # explicit Playwright navigation and viewport controls
    if mode == "auto" and session.ws_endpoint(bcfg):
        return None
    binary = shutil.which(os.environ.get("JAYNET_BROWSER_BIN") or "jaynet-browser")
    if mode == "jaynet" and not binary:
        raise RuntimeError("Set JAYNET_BROWSER_BIN or put jaynet-browser on PATH.")
    return binary


async def _command(binary, env, verb, *args):
    proc = await asyncio.create_subprocess_exec(
        binary, "browser", verb, "--session", "page", *args,
        env=env, cwd=env["HOME"], start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        data = bytearray()
        while chunk := await proc.stdout.read(65536):
            data.extend(chunk)
            if len(data) > _MAX_BYTES:
                raise RuntimeError("JayNet Browser output exceeded 4 MiB")
        if await proc.wait():
            raise RuntimeError(f"JayNet Browser {verb} failed")
        return data.decode("utf-8", errors="replace")
    finally:
        if proc.returncode is None or not proc.stdout.at_eof():
            import signal
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            with suppress(TimeoutError):
                await asyncio.wait_for(proc.communicate(), 5)


async def snapshot(binary, bcfg, url, timeout_ms, selector, wait_ms, *, screenshot=False, full=False):
    with tempfile.TemporaryDirectory(prefix="jaynet-render-") as home:
        env = {"PATH": browser_path(), "HOME": home,
               "LANG": "C.UTF-8", "XDG_RUNTIME_DIR": home}
        chromium = session.system_chromium(bcfg)
        if chromium:
            env["AGENT_BROWSER_EXECUTABLE_PATH"] = chromium
        try:
            async with asyncio.timeout(timeout_ms / 1000):
                await _command(binary, env, "open", "--no-loopback", "--expires-in", "90", "--", url)
                if selector:
                    await _command(binary, env, "wait-for", "--selector=" + selector)
                if wait_ms:
                    await asyncio.sleep(min(15, wait_ms / 1000))
                if screenshot:
                    path = Path(home) / "page.png"
                    await _command(binary, env, "screenshot", "--out", str(path),
                                   *(["--full"] if full else []))
                    if path.stat().st_size > 32 * 1024 * 1024:
                        raise RuntimeError("JayNet Browser screenshot exceeded 32 MiB")
                    return await asyncio.to_thread(path.read_bytes)
                return await _command(binary, env, "snapshot")
        finally:
            with suppress(OSError, RuntimeError, TimeoutError):
                async with asyncio.timeout(8):
                    await _command(binary, env, "close")
