from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

from nodock.services.jobs import append_log, host_env, run_command
from nodock.services.paths import ensure_inside, remove_inside
from nodock.services.runtime_pool import version_output

PYTHON_VERSION_RE = re.compile(r"Python\s+(\d+\.\d+\.\d+)")

VersionReader = Callable[[Path], Awaitable[str | None]]
CommandRunner = Callable[..., Awaitable[None]]


async def ensure_python_venv(
    *,
    root: Path,
    python_binary: str,
    log_path: Path,
    version_reader: VersionReader | None = None,
    command_runner: CommandRunner | None = None,
) -> Path:
    venv_path = root / "venv"
    ensure_inside(venv_path, root)

    runtime_python = Path(python_binary)
    read_version = version_reader or read_python_binary_version
    run = command_runner or run_command

    runtime_version = await read_version(runtime_python)
    if runtime_version:
        append_log(log_path, f"Runtime Python cible: {runtime_version}\n")
    else:
        append_log(log_path, f"Runtime Python cible non detecte: {runtime_python}\n")

    rebuild_reason = await python_venv_rebuild_reason(
        venv_path=venv_path,
        runtime_version=runtime_version,
        version_reader=read_version,
    )
    if rebuild_reason:
        append_log(log_path, f"{rebuild_reason}, reconstruction du venv.\n")
        remove_inside(venv_path, root)

    if not venv_path.exists():
        if runtime_version:
            append_log(log_path, f"Creation du venv avec Python {runtime_version}.\n")
        else:
            append_log(log_path, "Creation du venv avec le runtime Python configure.\n")
        await run(args=[str(runtime_python), "-m", "venv", str(venv_path)], log_path=log_path, env=host_env())

    return venv_path


async def python_venv_rebuild_reason(
    *,
    venv_path: Path,
    runtime_version: str | None,
    version_reader: VersionReader | None = None,
) -> str | None:
    if not venv_path.exists():
        return None

    python_path = venv_python_path(venv_path)
    if not python_path.exists():
        return "venv existant invalide: binaire Python introuvable"

    read_version = version_reader or read_python_binary_version
    venv_version = await read_version(python_path)
    if not venv_version:
        return "venv existant invalide: version Python illisible"

    if runtime_version and venv_version != runtime_version:
        return f"version Python du venv differente ({venv_version} -> {runtime_version})"
    return None


def venv_python_path(venv_path: Path) -> Path:
    return venv_path / "bin" / "python"


async def read_python_binary_version(binary: Path) -> str | None:
    try:
        return await asyncio.wait_for(asyncio.to_thread(read_python_version_sync, binary), timeout=6)
    except asyncio.TimeoutError:
        return None


def read_python_version_sync(binary: Path) -> str | None:
    """`major.minor.patch` reported by `<binary> --version`, or None when it does not answer."""
    match = PYTHON_VERSION_RE.search(version_output(binary))
    return match.group(1) if match else None

