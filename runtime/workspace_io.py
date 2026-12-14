"""Regular workspace files, without following a final symlink."""
import os
import stat
import tempfile
from pathlib import Path
from typing import BinaryIO


def open_regular(path: Path) -> BinaryIO:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with_fd = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        with_fd.close()
        raise OSError("expected a regular workspace file")
    return with_fd


def replace_regular(path: Path, content: bytes) -> None:
    if path.is_symlink():
        raise PermissionError("refusing symlink output")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        try:
            out.write(content)
            out.close()
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)
