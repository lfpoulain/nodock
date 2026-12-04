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

    Private by default (0600). In a folder shared with the apps group (an app folder when the apps
    run as their own user: setgid, or owned by NODOCK_APPS_GROUP), the group may also read and write
    it: the app reads what NoDock prepares for it there (PM2 configuration, runtime variables).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    share_gid = _shared_folder_gid(path.parent)
    if share_gid is not None:
        mode |= stat.S_IRGRP | stat.S_IWGRP
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            if share_gid is not None and os.fstat(handle.fileno()).st_gid != share_gid:
                # Without setgid (a sandbox may refuse it) the file would get NoDock's own group.
                try:
                    os.fchown(handle.fileno(), -1, share_gid)
                except OSError:
                    mode &= ~(stat.S_IRGRP | stat.S_IWGRP)
            os.chmod(temporary, mode)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _shared_folder_gid(folder: Path) -> int | None:
    """Group a file written in `folder` is shared with, or None for a private folder."""
    if os.name == "nt":
        return None
    info = folder.stat()
    if info.st_mode & stat.S_ISGID:
        return info.st_gid
    apps_group = os.getenv("NODOCK_APPS_GROUP", "").strip()
    if not apps_group:
        return None
    import grp

    try:
        apps_gid = grp.getgrnam(apps_group).gr_gid
    except KeyError:
        return None
    return apps_gid if info.st_gid == apps_gid else None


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
