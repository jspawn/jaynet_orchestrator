"""Bound tasks per default Firejail invocation on systemd unified hosts."""
import os
from pathlib import Path

_RUN = "/usr/bin/systemd-run"
_NPROC = "--rlimit-nproc=256"


def _user_scopes() -> bool:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return bool(runtime and Path(runtime, "bus").is_socket()
                and Path("/sys/fs/cgroup/cgroup.controllers").is_file()
                and os.access(_RUN, os.X_OK))


# Some managers accept TasksMax without a delegated pids controller. Verify
# the effective limit inside the scope before replacing the UID-wide guard.
_CHECK = """IFS= read -r group < /proc/self/cgroup &&
[ "${group#0::}" != "$group" ] &&
IFS= read -r limit < "/sys/fs/cgroup${group#0::}/pids.max" &&
[ "$limit" = 256 ] || { echo 'sandbox task limit unavailable' >&2; exit 126; }
exec "$@"
"""


def limit_tasks(prefix: list[str]) -> list[str]:
    """Call only after checking the default sandbox binary is available."""
    if not _user_scopes():
        return prefix
    # RLIMIT_NPROC counts unrelated threads of the same real UID, including
    # the model server. A transient scope counts only this job's process tree.
    return [_RUN, "--user", "--quiet", "--scope", "--expand-environment=no",
            "--property=TasksMax=256", "--description=JayNet sandbox",
            "--", "/bin/sh", "-c", _CHECK, "sandbox",
            *(arg for arg in prefix if arg != _NPROC)]
