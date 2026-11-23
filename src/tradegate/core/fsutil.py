"""Small atomic filesystem helpers shared across packages."""

from __future__ import annotations

import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

REPLACE_DELAYS_S = (0.05, 0.05, 0.1, 0.1, 0.2, 0.2, 0.3, 0.3, 0.5)


def replace_with_retry(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    delays: tuple[float, ...] = REPLACE_DELAYS_S,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """``Path.replace`` with bounded retries on ``PermissionError``.

    On Windows a concurrent reader without ``FILE_SHARE_DELETE`` (antivirus,
    indexer, log tailer) briefly holding the target causes ``os.replace`` to
    fail with WinError 5/32. Retrying across ~2 s resolves transient holds.
    """
    for delay in delays:
        try:
            Path(src).replace(dst)
            return
        except PermissionError:
            sleep(delay)
    Path(src).replace(dst)


def atomic_write_bytes(path: Path, data: bytes, *, retry: bool = False) -> None:
    """Write ``data`` to ``path`` via temp file + fsync + atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if retry:
            replace_with_retry(tmp, path)
        else:
            Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
