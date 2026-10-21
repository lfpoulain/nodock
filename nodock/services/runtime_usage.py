"""Coordinate runtime selection and deletion using the actual deployed interpreters."""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nodock.config import Settings
from nodock.models import App, NodeVersion, PythonVersion
from nodock.services.app_config import AppConfig, read_app_config
from nodock.services.deployed_state import read_deployed_state
from nodock.services.file_io import atomic_write_text, run_file_operation
from nodock.services.paths import app_root, ensure_inside
from nodock.services.runtimes import ensure_default_python_version, get_python_binary
from nodock.services.node_runtimes import ensure_default_node_version, get_node_binary
from nodock.services.node_environment import ensure_node_environment


PYTHON_MARKER = "python-runtime.json"
NODE_MARKER = "node-runtime.json"
RuntimeUse = Callable[[AsyncSession, App, Path, Path], Awaitable[bool]]


class RuntimeCoordinator:
    """Serialize runtime selection and deletion. Downloads never hold this lock."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.lock = asyncio.Lock()

    async def select(self, db: AsyncSession, root: Path, version: str | None) -> str:
        async with self.lock:
            binary = await get_python_binary(db, version)
            _write_marker(root, PYTHON_MARKER, binary)
            return binary

    async def select_node(self, db: AsyncSession, root: Path, version: str | None) -> str:
        async with self.lock:
            binary = await get_node_binary(db, version)
            ensure_inside(Path(binary), self.settings.runtimes_dir / "node")
            await run_file_operation(ensure_node_environment, root, binary)
            _write_marker(root, NODE_MARKER, binary)
            return binary

    async def release_other_runtime(self, root: Path, runtime_type: str | None) -> None:
        """After a successful activation, forget the interpreter the app no longer uses.

        A Node app drops its Python selection file; Python and static apps drop their Node one.
        """
        marker = PYTHON_MARKER if runtime_type == "node" else NODE_MARKER
        async with self.lock:
            (root / ".nodock" / marker).unlink(missing_ok=True)

    async def delete(self, db: AsyncSession, version_id: int) -> None:
        await self._delete(
            db, PythonVersion, version_id, kind="python", uses=_uses_python_runtime,
            not_found="Version introuvable", in_use="Cette version est utilisee par l'app {app}. Change son runtime et redeploie-la d'abord.",
        )
        await ensure_default_python_version(db)

    async def delete_node(self, db: AsyncSession, version_id: int) -> None:
        await self._delete(
            db, NodeVersion, version_id, kind="node", uses=_uses_node_runtime,
            not_found="Version Node introuvable", in_use="Cette version Node est utilisee par l'app {app}. Change son runtime et redeploie-la d'abord.",
        )
        await ensure_default_node_version(db)

    async def _delete(
        self, db: AsyncSession, model: type[PythonVersion] | type[NodeVersion], version_id: int, *,
        kind: str, uses: RuntimeUse, not_found: str, in_use: str,
    ) -> None:
        async with self.lock:
            runtime = await db.get(model, version_id)
            if runtime is None:
                raise LookupError(not_found)
            runtime_root = self.settings.runtimes_dir / kind
            runtime_path = Path(runtime.binary_path).parent.parent
            ensure_inside(runtime_path, runtime_root)
            if runtime_path.resolve() == runtime_root.resolve():
                raise ValueError("Refus de supprimer le dossier des runtimes.")
            for app in (await db.execute(select(App))).scalars():
                if await uses(db, app, app_root(self.settings, app.name), runtime_path):
                    raise ValueError(in_use.format(app=app.name))
            if runtime_path.exists():
                await run_file_operation(shutil.rmtree, runtime_path)
            await db.delete(runtime)
            await db.commit()



def _write_marker(root: Path, name: str, binary: str) -> None:
    atomic_write_text(root / ".nodock" / name, json.dumps({"binary": binary}))


def _app_configs(root: Path, app: App) -> list[AppConfig]:
    """Prepared and deployed configurations: a runtime needed by either must stay."""
    configs = [read_app_config(root, app)]
    deployed = read_deployed_state(root)
    if deployed:
        configs.append(deployed[0])
    return configs


async def _uses_python_runtime(db: AsyncSession, app: App, root: Path, runtime_path: Path) -> bool:
    deployed = read_deployed_state(root)
    if _app_uses_runtime(root, runtime_path, include_venv=deployed is None or deployed[0].runtime_type == "python"):
        return True
    for config in _app_configs(root, app):
        if config.runtime_type not in {"python", "static", "auto"}:
            continue
        try:
            if _inside(Path(await get_python_binary(db, config.runtime_version)), runtime_path):
                return True
        except RuntimeError:
            continue
    return False


async def _uses_node_runtime(db: AsyncSession, app: App, root: Path, runtime_path: Path) -> bool:
    marker = root / ".nodock" / NODE_MARKER
    if marker.exists() and _inside(Path(json.loads(marker.read_text())["binary"]), runtime_path):
        return True
    for config in _app_configs(root, app):
        if config.runtime_type != "node":
            continue
        try:
            if _inside(Path(await get_node_binary(db, config.runtime_version)), runtime_path):
                return True
        except RuntimeError:
            continue
    return False


def _inside(path: Path, parent: Path) -> bool:
    return path.resolve().is_relative_to(parent.resolve())


def _app_uses_runtime(root: Path, runtime_path: Path, *, include_venv: bool = True) -> bool:
    selected = root / ".nodock" / PYTHON_MARKER
    if selected.exists() and _inside(Path(json.loads(selected.read_text())["binary"]), runtime_path):
        return True
    ecosystem = root / ".nodock" / "ecosystem.config.json"
    if ecosystem.exists():
        for process in json.loads(ecosystem.read_text()).get("apps", []):
            script = process.get("script", "")
            if script and Path(script).is_absolute() and _inside(Path(script), runtime_path):
                return True
            if script and Path(script).is_absolute() and _inside(Path(script), root / "venv"):
                include_venv = True
    if include_venv:
        python = root / "venv" / "bin" / "python"
        if python.is_symlink() and _inside(python, runtime_path):
            return True
        config = root / "venv" / "pyvenv.cfg"
        if config.exists():
            for line in config.read_text().splitlines():
                key, separator, value = line.partition("=")
                if separator and key.strip() in {"home", "executable"} and _inside(Path(value.strip()), runtime_path):
                    return True
    return False
