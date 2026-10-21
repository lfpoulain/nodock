"""Shared bookkeeping of the managed Python and Node runtimes (DB rows of installed versions)."""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nodock.models import NodeVersion, PythonVersion

Runtime = TypeVar("Runtime", PythonVersion, NodeVersion)


def version_key(version: str) -> tuple[int, int, int]:
    """Numeric sort key of `major.minor.patch`; missing or non-numeric parts sort first."""
    parts: list[int] = []
    for part in version.split(".")[:3]:
        try:
            parts.append(int(part))
        except ValueError:
            parts.append(-1)
    parts.extend([-1] * (3 - len(parts)))
    return parts[0], parts[1], parts[2]


def sort_versions(rows: Iterable[Runtime]) -> list[Runtime]:
    return sorted(rows, key=lambda row: version_key(row.version), reverse=True)


def version_output(binary: Path, timeout: float = 4) -> str:
    """Combined output of `<binary> --version`, or "" when it cannot run in time."""
    try:
        result = subprocess.run([str(binary), "--version"], capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return " ".join(part.decode("utf-8", errors="replace").strip() for part in (result.stdout, result.stderr) if part)


async def record_scan(
    db: AsyncSession, model: type[Runtime], discovered: dict[str, Path], *, source: str = "nodock",
) -> list[Runtime]:
    """Store the runtimes found on disk; rows whose files disappeared stay as not installed."""
    rows = {row.version: row for row in (await db.execute(select(model))).scalars()}
    for version, binary in discovered.items():
        row = rows.get(version)
        if row:
            row.binary_path, row.source, row.installed = str(binary), source, True
        else:
            db.add(model(version=version, binary_path=str(binary), source=source, installed=True, is_default=False))
    for version, row in rows.items():
        if version not in discovered:
            row.installed = False
    await db.commit()
    await ensure_default(db, model)
    return sort_versions((await db.execute(select(model))).scalars())


async def ensure_default(db: AsyncSession, model: type[Runtime], *, source: str | None = None) -> Runtime | None:
    """Keep exactly one installed default: the current one, else the highest installed version."""
    rows = sort_versions((await db.execute(select(model))).scalars())
    installed = [row for row in rows if row.installed and (source is None or row.source == source)]
    chosen = next((row for row in installed if row.is_default), installed[0] if installed else None)
    changed = False
    for row in rows:
        desired = chosen is not None and row.id == chosen.id
        if row.is_default != desired:
            row.is_default = desired
            changed = True
    if changed:
        await db.commit()
    return chosen


async def set_default(db: AsyncSession, model: type[Runtime], version_id: int, *, source: str | None, error: str) -> Runtime:
    target = await db.get(model, version_id)
    if target is None or not target.installed or (source is not None and target.source != source):
        raise RuntimeError(error)
    for row in (await db.execute(select(model))).scalars():
        row.is_default = row.id == target.id
    await db.commit()
    await db.refresh(target)
    return target


async def select_installed(
    db: AsyncSession, model: type[Runtime], version: str | None, *, source: str | None = None,
) -> Runtime | None:
    """Installed runtime for `version` (exact or prefix like 3.12 / 24), else the default, else the highest."""
    query = select(model).where(model.installed.is_(True))
    if source is not None:
        query = query.where(model.source == source)
    rows = list((await db.execute(query)).scalars())
    if version:
        rows = [row for row in rows if row.version == version or row.version.startswith(version + ".")]
    rows.sort(key=lambda row: (not version and bool(row.is_default), version_key(row.version)), reverse=True)
    return rows[0] if rows else None
