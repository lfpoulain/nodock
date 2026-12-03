from __future__ import annotations

import asyncio
import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")


def atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    """Replace a file only after its complete contents have reached the disk.

    Private by default (0600). In a folder shared with the apps group (setgid: an app folder when the
    apps run as their own user), the group may also read and write it: the app reads what NoDock
    prepares for it there (PM2 configuration, runtime variables).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt" and path.parent.stat().st_mode & stat.S_ISGID:
        mode |= stat.S_IRGRP | stat.S_IWGRP
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            os.chmod(temporary, mode)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


async def run_file_operation(operation: Callable[..., T], *args, **kwargs) -> T:
    """Keep the application lock until a filesystem worker has actually stopped."""
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        finally:
            raise
