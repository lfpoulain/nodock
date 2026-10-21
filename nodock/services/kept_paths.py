"""Conserver / Retirer a kept path.

Unlike other edits these act immediately, because their goal is to protect files written by the running code
before the next deploy: the app is stopped, files move between current/ and data/ in a worker thread, the path is
recorded in BOTH the prepared config and the deployed state, then the app is restarted if it was running.
Jobs run under the per-app lock of the JobRunner.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import yaml
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nodock.config import Settings
from nodock.models import App
from nodock.services.app_config import AppConfig, parse_app_config_text, read_app_config, write_app_config
from nodock.services.app_processes import set_app_status
from nodock.services.deployed_state import read_deployed_state
from nodock.services.file_io import atomic_write_text, run_file_operation
from nodock.services.jobs import append_log
from nodock.services.paths import app_root, ensure_inside
from nodock.services.persistence import (
    activate_persistent_path,
    kept_path_containing,
    merge_persistent_paths,
    normalize_persistent_path,
    prepare_persistent_paths,
    restore_persistent_path_to_current,
)
from nodock.services.pm2 import read_process_status, start_or_reload_ecosystem, stop_app_processes


def app_kept_paths(root: Path, prepared: AppConfig) -> tuple[str, ...]:
    """Kept paths of the running code (deployed state) plus those waiting for the next deploy."""
    deployed = read_deployed_state(root)
    return merge_persistent_paths(deployed[0].persistent_paths if deployed else (), prepared.persistent_paths)


def normalize_kind(value: str | None) -> str | None:
    """"file" or "dir" for a path that may not exist yet; None when the caller gave no choice."""
    clean = (value or "").strip().lower()
    if clean in {"", "auto"}:
        return None
    if clean not in {"file", "dir"}:
        raise ValueError("Type de chemin invalide : choisis fichier ou dossier.")
    return clean


def check_keep_path(current: Path, rel_path: str, kept_paths: tuple[str, ...], kind: str | None = None) -> str:
    rel_path = normalize_persistent_path(rel_path)
    owner = kept_path_containing(rel_path, kept_paths)
    if owner == rel_path:
        raise ValueError("Ce chemin fait deja partie des fichiers conserves.")
    if owner:
        raise ValueError(f"Ce chemin est deja conserve avec le dossier {owner}.")
    target = current / rel_path
    probe = current
    for part in rel_path.split("/"):
        probe = probe / part
        if probe.is_symlink():
            raise ValueError(
                "Un lien symbolique ne peut pas etre conserve."
                if probe == target
                else "Ce chemin est situe sous un lien symbolique."
            )
    if not target.exists() and kind is None:
        raise ValueError("Chemin introuvable dans current/.")
    ensure_inside(target, current)
    return rel_path


def check_release_path(rel_path: str, kept_paths: tuple[str, ...]) -> str:
    rel_path = normalize_persistent_path(rel_path)
    if rel_path not in kept_paths:
        raise ValueError("Ce chemin ne fait pas partie des fichiers conserves.")
    return rel_path


async def keep_app_path(
    *, settings: Settings, session_factory: async_sessionmaker[AsyncSession], app_id: int, rel_path: str,
    log_path: Path, kind: str | None = None,
) -> None:
    await _change_kept_path(settings, session_factory, app_id, rel_path, log_path, keep=True, kind=kind)


async def release_app_path(
    *, settings: Settings, session_factory: async_sessionmaker[AsyncSession], app_id: int, rel_path: str,
    log_path: Path,
) -> None:
    await _change_kept_path(settings, session_factory, app_id, rel_path, log_path, keep=False)


async def _change_kept_path(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    app_id: int,
    rel_path: str,
    log_path: Path,
    *,
    keep: bool,
    kind: str | None = None,
) -> None:
    async with session_factory() as db:
        app_row = await db.get(App, app_id)
        if app_row is None:
            raise RuntimeError("Application introuvable")
        root = app_root(settings, app_row.name)
        prepared = read_app_config(root, app_row)
        pm2_name = app_row.pm2_name
    current = root / "current"
    kept = app_kept_paths(root, prepared)
    rel_path = check_keep_path(current, rel_path, kept, kind) if keep else check_release_path(rel_path, kept)

    was_running = await stop_app_processes(settings, pm2_name, log_path) if pm2_name else False
    if was_running:
        append_log(log_path, "App arretee le temps de deplacer les fichiers.\n")
    try:
        if keep:
            append_log(log_path, f"Conservation de {rel_path} : deplacement vers data/{rel_path}\n")
            await run_file_operation(
                activate_persistent_path, root, current, rel_path, log_path=log_path,
                overwrite_data_from_current=True, kind=kind,
            )
            updated = replace(prepared, storage_paths=merge_persistent_paths(prepared.storage_paths, (rel_path,)))
        else:
            append_log(log_path, f"Retrait de {rel_path} : copie de data/{rel_path} dans current/ (data/ garde sa copie)\n")
            await run_file_operation(restore_persistent_path_to_current, root, current, rel_path)
            updated = replace(
                prepared,
                storage_paths=tuple(path for path in prepared.storage_paths if path != rel_path),
                settings_files=tuple(path for path in prepared.settings_files if path != rel_path),
            )
        write_app_config(updated)
        await run_file_operation(update_deployed_kept_path, root, rel_path, keep=keep)
        append_log(log_path, "Fichiers conserves enregistres dans la configuration preparee et deployee.\n")
        if not keep:
            # Kept files declared inside the released folder stay kept.
            children = tuple(path for path in app_kept_paths(root, updated) if path.startswith(f"{rel_path}/"))
            await run_file_operation(prepare_persistent_paths, root, current, children, log_path)
    except BaseException:
        if was_running:
            await _restart(settings, session_factory, app_id, root, pm2_name, log_path, raise_errors=False)
        raise
    if was_running:
        await _restart(settings, session_factory, app_id, root, pm2_name, log_path, raise_errors=True)


def update_deployed_kept_path(root: Path, rel_path: str, *, keep: bool) -> None:
    """Add or remove one kept path in deployed-state.json, leaving every other field untouched.

    Both the resolved `config` and the approved `source_config` change: a kept path is applied
    immediately, so it must not show up as a pending change of the next deploy.
    """
    path = root / ".nodock" / "deployed-state.json"
    if not path.exists():
        return
    state = json.loads(path.read_text(encoding="utf-8"))
    for key in ("config", "source_config"):
        if key == "config" or isinstance(state.get(key), str):
            state[key] = _with_kept_path(root, state.get(key) or "", rel_path, keep=keep)
    atomic_write_text(path, json.dumps(state))


def _with_kept_path(root: Path, config_text: str, rel_path: str, *, keep: bool) -> str:
    config = yaml.safe_load(config_text) or {}
    if not isinstance(config, dict):
        raise ValueError("deployed-state.json: configuration deployee invalide.")
    storage = config.get("storage") if isinstance(config.get("storage"), dict) else {}
    storage_paths = _path_list(storage.get("paths", config.pop("persistent_paths", None)))
    settings_files = _path_list(config.get("settings_files"))
    if keep:
        storage_paths = list(merge_persistent_paths(tuple(storage_paths), (rel_path,)))
    else:
        storage_paths = [item for item in storage_paths if item != rel_path]
        settings_files = [item for item in settings_files if item != rel_path]
    if settings_files:
        config["settings_files"] = settings_files
    else:
        config.pop("settings_files", None)
    if storage_paths:
        config["storage"] = {**storage, "paths": storage_paths}
    elif "storage" in config:
        storage.pop("paths", None)
        if storage:
            config["storage"] = storage
        else:
            config.pop("storage")
    text = yaml.safe_dump(config, sort_keys=False, allow_unicode=False)
    parse_app_config_text(root / "nodock.yml", text)
    return text


def _path_list(value: object) -> list[str]:
    if value is None:
        return []
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list):
        raise ValueError("deployed-state.json: liste de chemins conserves invalide.")
    return [normalize_persistent_path(str(item)) for item in values]


async def _restart(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    app_id: int,
    root: Path,
    pm2_name: str,
    log_path: Path,
    *,
    raise_errors: bool,
) -> None:
    append_log(log_path, "Redemarrage de l'app.\n")
    try:
        await start_or_reload_ecosystem(settings, root / ".nodock" / "ecosystem.config.json", log_path)
        status_value = await read_process_status(settings, pm2_name) or "crashed"
    except Exception as exc:
        append_log(log_path, f"Redemarrage impossible: {exc}\n")
        await set_app_status(session_factory, app_id, "crashed")
        if raise_errors:
            raise
        return
    await set_app_status(session_factory, app_id, status_value)

