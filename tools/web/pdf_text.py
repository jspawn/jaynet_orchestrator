"""Read a capped public PDF in a disposable, networkless Linux namespace."""
from __future__ import annotations

import importlib.util
import io
import json
import shutil
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

MAX_TEXT = 160_000
MAX_PAGES = 80


def _worker():
    import resource

    for key, limit in ((resource.RLIMIT_CPU, 5), (resource.RLIMIT_AS, 512 << 20),
                       (resource.RLIMIT_CORE, 0), (resource.RLIMIT_FSIZE, 0),
                       (resource.RLIMIT_NPROC, 0), (resource.RLIMIT_NOFILE, 32)):
        resource.setrlimit(key, (limit, limit))
    sys.path.insert(0, "/packages")
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(sys.stdin.buffer.read(8 << 20)))
    if reader.is_encrypted:
        raise ValueError("encrypted")
    pages = []
    left = MAX_TEXT
    total = len(reader.pages)
    clipped = total > MAX_PAGES
    for i in range(min(total, MAX_PAGES)):
        text = (reader.pages[i].extract_text() or "").strip()
        if not text:
            continue
        block = f"[Page {i + 1}]\n{text}\n"
        pages.append(block[:left])
        left -= len(block)
        if left <= 0:
            clipped = True
            break
    print(json.dumps({"text": "".join(pages), "clipped": clipped}, ensure_ascii=False))


def extract(body: bytes) -> tuple[str, bool]:
    """Fail closed if the host lacks namespace isolation or the optional reader."""
    spec = importlib.util.find_spec("pypdf")
    sandbox = shutil.which("bwrap")
    if not sandbox or not spec or not spec.origin:
        raise ValueError("Isolated PDF reader unavailable (requires bubblewrap and pypdf).")
    from packaging.version import Version
    if Version(version("pypdf")) < Version("7.4.2"):
        raise ValueError("Isolated PDF reader requires pypdf 7.4.2 or later.")
    python = str(Path(sys.executable).resolve())
    argv = [sandbox, "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
            "--new-session", "--cap-drop", "ALL", "--clearenv", "--chdir", "/",
            "--ro-bind", "/usr/lib", "/usr/lib", "--ro-bind-try", "/usr/lib64", "/usr/lib64",
            "--ro-bind", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
            "--ro-bind", python, python, "--ro-bind", str(Path(spec.origin).parent), "/packages/pypdf",
            "--ro-bind", str(Path(__file__).resolve()), "/reader.py",
            "--remount-ro", "/", python, "-ISB", "/reader.py"]
    try:
        result = subprocess.run(argv, input=body, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env={}, timeout=8, check=True)
        data = json.loads(result.stdout)
        text = data["text"]
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
            raise ValueError
        return text, bool(data["clipped"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        raise ValueError("Isolated PDF read failed or document has no readable text layer.") from None


if __name__ == "__main__":
    _worker()
