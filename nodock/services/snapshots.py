"""Restore points: create, prune and restore snapshots of an app (archive format in snapshot_archive)."""

from __future__ import annotations

import asyncio
import re
import secrets
import shutil
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nodock import __version__
from nodock.config import Settings
from nodock.models import App, Snapshot
from nodock.services.app_config import (
    AppConfig, app_config_from_app, app_config_to_yaml, parse_app_config_text, read_app_config,
    sync_app_cache_from_config, write_app_config,
)
from nodock.services.app_env import read_local_env_values, write_local_env_values
from nodock.services.app_processes import set_app_status
from nodock.services.deployed_state import read_deployed_state, record_deployed_state, valid_commit
from nodock.services.detection import python_command_with_port
from nodock.services.file_io import atomic_write_text, run_file_operation
from nodock.services.git_updates import app_deployed_commit
from nodock.services.jobs import append_log, host_env, run_command, runner_enabled, share_tree_with_nodock
from nodock.services.lifecycle import (
    default_install_command, prepare_release_env, run_lifecycle_command, select_runtime, start_release_processes,
)
from nodock.services.node_runtimes import _read_node_version
from nodock.services.paths import app_root, ensure_inside, remove_inside, share_with_apps
from nodock.services.persistence import merge_persistent_paths, prepare_persistent_paths, repair_persistent_paths
from nodock.services.pm2 import pm2_process_name, read_process_status, start_or_reload_ecosystem, stop_app_processes
from nodock.services.ports import PortAllocator, PortError
from nodock.services.python_venv import (
    ensure_python_venv, python_venv_rebuild_reason, read_python_binary_version, read_venv_version, venv_python_path,
)
from nodock.services.restore_backup import create_restore_backup, rollback_restore, save_prepared_config
from nodock.services.runtime_usage import RuntimeCoordinator
from nodock.services.snapshot_archive import (
    FREEZE_MEMBER, SNAPSHOT_MANIFEST_VERSION, VENV_MEMBER, extract_snapshot_code, extract_snapshot_data,
    read_snapshot_manifest, restore_snapshot_venv, snapshot_env_rows, snapshot_env_values, snapshot_python_freeze,
    write_snapshot_archive,
)
from nodock.services.start_processes import parse_start_processes
from nodock.services.tool_config import parse_system_tools, parse_tool_packages

DEFAULT_PYTHON_INSTALL = "pip install -r requirements.txt"
LEGACY_TEXT_FIELDS = (
    "source_url", "source_branch", "display_name", "runtime_type", "runtime_version", "package_manager",
    "install_command", "build_command", "migrate_command", "start_command", "env_file",
)


@dataclass(frozen=True)
class SnapshotOptions:
    include_env: bool = True
    include_venv: bool = False


def snapshot_archive_path(root: Path, archive_path: str) -> Path:
    """Locate an archive by its file name under the app's snapshots/, even if NoDock's home was moved."""
    name = PurePosixPath(str(archive_path).replace("\\", "/")).name
    if name in {"", ".", ".."}:
        raise ValueError("Archive snapshot invalide.")
    archive = root / "snapshots" / name
    ensure_inside(archive, root / "snapshots")
    return archive


async def create_manual_snapshot(
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    app_id: int,
    name: str,
    description: str,
    options: SnapshotOptions | None = None,
    log_path: Path,
) -> int:
    async with session_factory() as db:
        app = await db.get(App, app_id)
        if app is None:
            raise RuntimeError("Application introuvable")
        root = app_root(settings, app.name)
        process_name = app.pm2_name
    was_running = await stop_app_processes(settings, process_name, log_path) if process_name else False
    try:
        return await _create_snapshot(
            settings=settings, session_factory=session_factory, app_id=app_id,
            name=name, description=description, options=options or SnapshotOptions(),
            trigger="manual", log_path=log_path,
        )
    finally:
        if was_running:
            await start_or_reload_ecosystem(settings, root / ".nodock" / "ecosystem.config.json", log_path)


async def create_pre_deploy_snapshot(
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    app_id: int,
    log_path: Path,
    force: bool = False,
) -> int | None:
    if settings.snapshot_predeploy_retention <= 0 and not force:
        append_log(log_path, "Snapshot pre-deploy automatique desactive par la retention 0.\n")
        return None

    async with session_factory() as db:
        app_row = await db.get(App, app_id)
        if app_row is None:
            raise RuntimeError("Application introuvable")
        config = read_app_config(app_root(settings, app_row.name), app_row)

    snapshot_id = await _create_snapshot(
        settings=settings,
        session_factory=session_factory,
        app_id=app_id,
        name="",
        description="Snapshot automatique avant redeploiement.",
        options=SnapshotOptions(include_venv=bool(config.snapshot_predeploy_include_venv)),
        trigger="pre-deploy",
        log_path=log_path,
    )
    await prune_snapshots(
        settings=settings,
        session_factory=session_factory,
        app_id=app_id,
        trigger="pre-deploy",
        keep=max(1, settings.snapshot_predeploy_retention),
        log_path=log_path,
    )
    return snapshot_id


async def prune_snapshots(
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    app_id: int,
    trigger: str,
    keep: int,
    log_path: Path,
) -> None:
    if keep < 0:
        return

    async with session_factory() as db:
        app_row = await db.get(App, app_id)
        if app_row is None:
            raise RuntimeError("Application introuvable")
        root = app_root(settings, app_row.name)
        result = await db.execute(
            select(Snapshot)
            .where(
                Snapshot.app_id == app_id,
                Snapshot.trigger == trigger,
                Snapshot.pinned.is_not(True),
            )
            .order_by(Snapshot.created_at.desc(), Snapshot.id.desc())
        )
        expired = list(result.scalars())[keep:]
        if not expired:
            return
        archives = [(item.name, item.archive_path) for item in expired]
        for item in expired:
            await db.delete(item)
        await db.commit()

    for snapshot_name, archive_path in archives:
        try:
            snapshot_archive_path(root, archive_path).unlink(missing_ok=True)
            append_log(log_path, f"Snapshot expire supprime: {snapshot_name}\n")
        except (OSError, ValueError) as exc:
            append_log(log_path, f"Suppression snapshot expire impossible ({snapshot_name}): {exc}\n")


async def restore_snapshot(
    *, settings: Settings, session_factory: async_sessionmaker[AsyncSession],
    app_id: int, snapshot_id: int, log_path: Path,
    runtime_coordinator: RuntimeCoordinator | None = None,
    port_allocator: PortAllocator | None = None,
) -> None:
    """Replace code, kept data, deployed config/env and prepared config/env with a snapshot.

    The prepared nodock.yml and env are first copied to .nodock/pre-restore/<timestamp>/. Any failure restores
    the complete previous state. The global port lock is only taken for the port reservation.
    """
    runtime_coordinator = runtime_coordinator or RuntimeCoordinator(settings)
    port_allocator = port_allocator or PortAllocator(settings, session_factory)
    async with session_factory() as db:
        app = await db.get(App, app_id)
        snapshot = await db.get(Snapshot, snapshot_id)
        if app is None or snapshot is None or snapshot.app_id != app_id:
            raise RuntimeError("Application ou snapshot introuvable")
        root = app_root(settings, app.name)
        archive = snapshot_archive_path(root, snapshot.archive_path)
        if not archive.is_file():
            raise RuntimeError("Archive snapshot introuvable sur disque")
        manifest = await run_file_operation(read_snapshot_manifest, archive)
        try:
            prepared = read_app_config(root, app)
        except ValueError as exc:
            # Restoring is also the way out of a broken prepared nodock.yml (still saved aside below).
            append_log(log_path, f"Configuration preparee invalide, remplacee par celle du snapshot: {exc}\n")
            prepared = app_config_from_app(root, app)
        restored, exact_version = snapshot_config(manifest, prepared)
        original_status, original_pm2_name, original_port = app.status, app.pm2_name, app.port
        process_name = app.pm2_name or pm2_process_name(app.name)
        snapshot_name = snapshot.name
        app.status = "deploying"
        await db.commit()

    backup: Path | None = None
    was_running = False
    try:
        # A failed first deployment can leave PM2 processes without a DB name.
        was_running = await stop_app_processes(settings, process_name, log_path)
        if (root / "current").exists():
            await _create_snapshot(
                settings=settings, session_factory=session_factory, app_id=app_id,
                name=f"pre-restore-{snapshot_name}", description="Avant restauration",
                options=SnapshotOptions(), trigger="pre-restore", log_path=log_path,
            )
        saved = await run_file_operation(save_prepared_config, root, prepared)
        append_log(log_path, f"Configuration preparee et variables mises de cote dans {saved.relative_to(root)}/\n")
        backup = await run_file_operation(create_restore_backup, root, prepared, restored.env_file)
        await _restore_snapshot_contents(
            settings=settings, session_factory=session_factory, app_id=app_id, root=root, archive=archive,
            manifest=manifest, restored=restored, exact_version=exact_version, log_path=log_path,
            runtime_coordinator=runtime_coordinator, port_allocator=port_allocator,
        )
    except (Exception, asyncio.CancelledError):
        try:
            if backup is not None:
                await stop_app_processes(settings, process_name, log_path)
                await run_file_operation(rollback_restore, root, backup)
                async with session_factory() as db:
                    app = await db.get(App, app_id)
                    sync_app_cache_from_config(app, prepared)
                    app.pm2_name, app.port = original_pm2_name, original_port
                    await db.commit()
                append_log(log_path, "Restauration echouee : fichiers, donnees et configuration precedents retablis.\n")
            if was_running:
                await start_or_reload_ecosystem(settings, root / ".nodock" / "ecosystem.config.json", log_path)
                state = "running"
            else:
                state = "stopped" if backup is not None else original_status
            await set_app_status(session_factory, app_id, state)
            if backup is not None:
                await run_file_operation(shutil.rmtree, backup)
                backup = None
        except Exception as recovery_error:
            await set_app_status(session_factory, app_id, "crashed")
            append_log(log_path, f"Reprise automatique impossible: {recovery_error}. Copie conservee: {backup}\n")
        raise
    else:
        try:
            await run_file_operation(shutil.rmtree, backup)
        except OSError as exc:
            append_log(log_path, f"Restauration terminee ; copie temporaire a nettoyer ({backup}): {exc}\n")


async def _restore_snapshot_contents(
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    app_id: int,
    root: Path,
    archive: Path,
    manifest: dict[str, object],
    restored: AppConfig,
    exact_version: str | None,
    log_path: Path,
    runtime_coordinator: RuntimeCoordinator,
    port_allocator: PortAllocator,
) -> None:
    current = root / "current"
    staging = root / f".restore-{secrets.token_hex(6)}"
    append_log(log_path, f"Extraction de {archive.name}\n")
    try:
        await run_file_operation(extract_snapshot_code, archive, staging, log_path)
        # The outer restore backup still holds the previous current/ for a rollback.
        await run_file_operation(remove_inside, current, root)
        staging.rename(current)
    except BaseException:
        await run_file_operation(remove_inside, staging, root)
        raise
    await run_file_operation(extract_snapshot_data, archive, root, manifest, log_path)
    # Extracted by NoDock: the app (apps user) must be able to write its code and data again.
    await run_file_operation(share_with_apps, settings, root)

    config, env_values = await _apply_snapshot_config(
        session_factory, port_allocator, app_id, root, manifest, restored, log_path
    )
    if not config.start_command:
        raise RuntimeError("Commande de demarrage introuvable. Restauration du code terminee, mais redemarrage impossible.")
    await run_file_operation(prepare_persistent_paths, root, current, config.persistent_paths, log_path)

    runtime_type = config.runtime_type
    selected = await select_runtime(
        runtime_coordinator, session_factory, root, config, log_path, exact_version=exact_version
    )
    venv_path: Path | None = None
    freeze = ""
    venv_reused = False
    if runtime_type == "python":
        assert selected.python_binary is not None
        venv_path, freeze, venv_reused = await _restore_python_venv(archive, manifest, root, selected.python_binary, log_path)
        await run_file_operation(share_with_apps, settings, venv_path)

    runtime_env = await prepare_release_env(
        settings, root, config, env_values, selected.version, venv_path, log_path
    )
    if freeze:
        await _install_python_freeze(root, venv_path, freeze, current, runtime_env, log_path)
        if config.install_command and config.install_command.strip() != DEFAULT_PYTHON_INSTALL:
            await run_lifecycle_command("install", config.install_command, current, runtime_env, log_path)
    elif not venv_reused:
        await run_lifecycle_command("install", default_install_command(config, current), current, runtime_env, log_path)
    await run_lifecycle_command("build", config.build_command, current, runtime_env, log_path)
    await run_lifecycle_command("migrate", config.migrate_command, current, runtime_env, log_path)

    if runtime_type == "python":
        config = replace(config, start_command=python_command_with_port(current, config.start_command))

    append_log(log_path, "Rechargement du process PM2 depuis le snapshot restaure.\n")
    process_name = await start_release_processes(
        settings, root, config, runtime_env, log_path, python_binary=selected.python_binary
    )
    status_value = await read_process_status(settings, process_name)
    if status_value is None:
        status_value = "stopped"
        append_log(log_path, f"Process PM2 absent apres restore: {process_name}.\n")
    async with session_factory() as db:
        app_row = await db.get(App, app_id)
        if app_row:
            app_row.pm2_name = process_name
            app_row.status = status_value
            await db.commit()
    if status_value not in {"running", "finished"}:  # "finished": a once/cron script that already exited with 0
        raise RuntimeError(f"Process non operationnel apres restauration: {status_value}")

    record_deployed_state(root, config, env_values, commit_hash=valid_commit(manifest.get("commit_hash")))
    await runtime_coordinator.release_other_runtime(root, runtime_type)
    append_log(log_path, f"Restore termine. Statut app: {status_value}\n")


async def _apply_snapshot_config(
    session_factory: async_sessionmaker[AsyncSession],
    port_allocator: PortAllocator,
    app_id: int,
    root: Path,
    manifest: dict[str, object],
    restored: AppConfig,
    log_path: Path,
) -> tuple[AppConfig, dict[str, str]]:
    """Write the snapshot config/env as the prepared ones; return the config to run (with its port)."""
    async with session_factory() as db:
        app_row = await db.get(App, app_id)
        if app_row is None:
            raise RuntimeError("Application introuvable")
        current_port = app_row.port
    requested = restored.port or current_port
    try:
        port = await port_allocator.reserve(app_id, requested)
    except PortError as exc:
        append_log(log_path, f"Port {requested} du snapshot indisponible ({exc}), conservation du port actuel.\n")
        port = await port_allocator.reserve(app_id, current_port)
    if port != current_port:
        append_log(log_path, f"Port utilise apres restauration: {port}\n")
    # An "auto" port stays auto in the prepared config; an unavailable explicit port is replaced.
    config = replace(restored, port=restored.port if restored.port in (None, port) else port)

    env_values = snapshot_env_values(manifest)
    async with session_factory() as db:
        app_row = await db.get(App, app_id)
        if env_values is not None:
            write_local_env_values(root, config, env_values)
            append_log(log_path, f"Variables restaurees dans {config.env_file}: {len(env_values)}\n")
        else:
            append_log(log_path, f"Snapshot sans {config.env_file} sauvegarde, variables actuelles conservees.\n")
        write_app_config(config)
        sync_app_cache_from_config(app_row, config)
        app_row.port = port
        await db.commit()
    return replace(config, port=port), read_local_env_values(root, config)


async def _restore_python_venv(
    archive: Path, manifest: dict[str, object], root: Path, python_binary: str, log_path: Path
) -> tuple[Path, str, bool]:
    """Return (venv, freeze to install, whether the carbon copy of the venv is used as is)."""
    venv_path = root / "venv"
    reused = await run_file_operation(restore_snapshot_venv, archive, manifest, root, log_path)
    if reused:
        reason = await python_venv_rebuild_reason(
            venv_path=venv_path, runtime_version=await read_python_binary_version(Path(python_binary))
        )
        if reason:
            append_log(log_path, f"Copie du venv inutilisable ({reason}).\n")
            reused = False
    freeze = "" if reused else await run_file_operation(snapshot_python_freeze, archive, manifest)
    if freeze:
        # Start from an empty venv so that it holds exactly the frozen packages.
        await run_file_operation(remove_inside, venv_path, root)
    await ensure_python_venv(root=root, python_binary=python_binary, log_path=log_path)
    return venv_path, freeze, reused


async def _install_python_freeze(
    root: Path, venv_path: Path, freeze: str, current: Path, env: dict[str, str], log_path: Path
) -> None:
    freeze_path = root / f".snapshot-freeze-{secrets.token_hex(4)}.txt"
    atomic_write_text(freeze_path, freeze)
    try:
        await run_command(
            args=[str(venv_python_path(venv_path)), "-m", "pip", "install", "-r", str(freeze_path)],
            cwd=current, env=env, log_path=log_path, as_app=True,
        )
    finally:
        freeze_path.unlink(missing_ok=True)


async def _create_snapshot(
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    app_id: int,
    name: str,
    description: str,
    options: SnapshotOptions,
    trigger: str,
    log_path: Path,
) -> int:
    async with session_factory() as db:
        app_row = await db.get(App, app_id)
        if app_row is None:
            raise RuntimeError("Application introuvable")
        app_name = app_row.name
        root = app_root(settings, app_name)
        # A snapshot describes what runs: the deployed config and env, not pending edits.
        deployed = read_deployed_state(root)
        if deployed:
            config, env_values = deployed
        else:
            config = read_app_config(root, app_row)
            env_values = read_local_env_values(root, config)
    current = root / "current"
    if not current.is_dir():
        raise RuntimeError("Aucun dossier current/ a snapshotter. Lance un deploy d'abord.")
    await run_file_operation(repair_persistent_paths, root, current, config.persistent_paths, log_path)
    if runner_enabled():
        # Files the app created private to itself (0600) would make the archive fail with Errno 13.
        for tree in (current, root / "data"):
            if tree.exists() and not await run_file_operation(share_tree_with_nodock, tree):
                append_log(log_path, f"Droits de lecture non retablis sur {tree.name}/ (fichiers d'un autre utilisateur ?)\n")
    detected_version = await _detect_runtime_version(root, config.runtime_type)
    freeze = await _freeze_python_requirements(root, config.runtime_type, log_path)
    include_venv = options.include_venv and (root / "venv").is_dir()

    now = datetime.now(tz=timezone.utc)
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    clean_name = _clean_snapshot_name(name) or f"{trigger}-{now:%Y%m%d-%H%M%S}"
    archive_path = snapshot_archive_path(root, f"{now:%Y%m%d-%H%M%S}-{clean_name}-{secrets.token_hex(4)}.zip")

    append_log(log_path, f"Creation snapshot {archive_path.name}\n")
    commit_hash = await app_deployed_commit(root, app_row, log_path=log_path)
    manifest = {
        "manifest_version": SNAPSHOT_MANIFEST_VERSION,
        # Informational only: they document a downloaded archive.
        "nodock_version": __version__,
        "app_name": app_name,
        "created_at": now.isoformat(),
        "trigger": trigger,
        "commit_hash": commit_hash,
        "app_config_yaml": app_config_to_yaml(config),
        "detected_runtime_version": detected_version,
        "env": {"file": config.env_file, "rows": snapshot_env_rows(env_values)} if options.include_env else None,
        "deps": {"python_freeze": FREEZE_MEMBER if freeze else None, "venv_dir": VENV_MEMBER if include_venv else None},
        "storage": {"complete": True},
    }
    if include_venv:
        append_log(log_path, "Archive du venv complet demandee.\n")
    file_count, storage_file_count = await run_file_operation(
        write_snapshot_archive, archive_path, root, manifest, freeze, include_venv,
        config.env_file, options.include_env, log_path,
    )

    size_bytes = archive_path.stat().st_size
    append_log(log_path, f"Snapshot cree: {file_count} fichier(s), {size_bytes} octets\n")
    append_log(log_path, f"Config app/env incluses: {len(env_values) if options.include_env else 0} variable(s)\n")
    if storage_file_count:
        append_log(log_path, f"Dossier persistant inclus: {storage_file_count} fichier(s)\n")
    if freeze:
        append_log(log_path, "Freeze Python inclus dans le snapshot.\n")
    if include_venv:
        append_log(log_path, "Venv complet inclus dans le snapshot.\n")

    async with session_factory() as db:
        snapshot = Snapshot(
            app_id=app_id,
            name=clean_name,
            description=description.strip() or None,
            archive_path=str(archive_path),
            size_bytes=size_bytes,
            runtime_type=config.runtime_type,
            runtime_version=detected_version or config.runtime_version,
            trigger=trigger,
            commit_hash=commit_hash,
            pinned=False,
        )
        db.add(snapshot)
        await db.commit()
        await db.refresh(snapshot)
        return snapshot.id


def snapshot_config(manifest: dict[str, object], prepared: AppConfig) -> tuple[AppConfig, str | None]:
    """Return the config a snapshot restores and the exact interpreter version it ran with.

    The config keeps the configured runtime choice (e.g. 3.12 or Auto); the exact version only selects the
    interpreter. The app subdomain is a link setting applied immediately, so the current one is kept.
    """
    text = manifest.get("app_config_yaml")
    if isinstance(text, str):
        try:
            parsed = parse_app_config_text(prepared.path, text)
        except ValueError as exc:
            raise RuntimeError(f"Config app snapshot invalide: {exc}") from exc
        detected = manifest.get("detected_runtime_version")
        return (
            replace(parsed, name=prepared.name, path=prepared.path, subdomain=prepared.subdomain),
            str(detected) if detected else None,
        )
    legacy = manifest.get("app_config")
    if legacy is None:
        return prepared, None
    if not isinstance(legacy, dict):
        raise RuntimeError("Config app snapshot invalide.")
    config = _legacy_snapshot_config(legacy, prepared)
    return config, config.runtime_version


def _legacy_snapshot_config(raw: dict[str, object], prepared: AppConfig) -> AppConfig:
    """Manifests up to version 3 stored a flat dict; a missing key keeps the prepared value."""
    updates: dict[str, object] = {
        key: None if raw[key] is None else str(raw[key]) for key in LEGACY_TEXT_FIELDS if key in raw
    }
    try:
        if "port" in raw:
            updates["port"] = None if raw["port"] in (None, "") else int(raw["port"])
        for key in ("settings_files", "storage_paths"):
            if key in raw:
                values = raw[key] or []
                if not isinstance(values, list):
                    raise ValueError(f"{key}: liste attendue.")
                updates[key] = merge_persistent_paths(tuple(str(item) for item in values))
        if "start_processes" in raw:
            updates["start_processes"] = parse_start_processes(raw["start_processes"])
        if "tools" in raw:
            updates["tool_packages"] = parse_tool_packages(raw["tools"])
        if "system_tools" in raw:
            updates["system_tools"] = parse_system_tools(raw["system_tools"])
        # The YAML round trip applies the same validation and defaults as nodock.yml.
        config = parse_app_config_text(prepared.path, app_config_to_yaml(replace(prepared, **updates)))
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"Config app snapshot invalide: {exc}") from exc
    return replace(config, name=prepared.name, path=prepared.path)


async def _detect_runtime_version(root: Path, runtime_type: str | None) -> str | None:
    """Version the app runs with. App files are never executed by NoDock: the venv version comes
    from pyvenv.cfg, and node only when its link leads to a shared runtime (written by NoDock only)."""
    if runtime_type == "python":
        return await run_file_operation(read_venv_version, root / "venv")
    if runtime_type == "node":
        node = root / "node" / "bin" / "node"
        try:
            ensure_inside(node, root.parent.parent / "runtimes")
        except ValueError:
            return None
        return await run_file_operation(_read_node_version, node)
    return None


async def _freeze_python_requirements(root: Path, runtime_type: str | None, log_path: Path) -> str:
    if runtime_type != "python":
        return ""
    python_path = venv_python_path(root / "venv")
    if not python_path.exists():
        append_log(log_path, "pip freeze ignore: venv absent.\n")
        return ""
    try:
        freeze = await run_command(
            args=[str(python_path), "-m", "pip", "freeze"], log_path=log_path, timeout=120, capture=True,
            env=host_env(), as_app=True,
        )
    except Exception as exc:
        append_log(log_path, f"pip freeze impossible, ignore: {exc}\n")
        return ""
    return freeze if freeze.strip() else ""


def _clean_snapshot_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")[:80]
