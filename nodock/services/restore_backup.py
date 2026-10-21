from __future__ import annotations

import json
import secrets
import shutil
from datetime import datetime
from pathlib import Path

from nodock.services.app_config import AppConfig
from nodock.services.file_io import atomic_write_text
from nodock.services.paths import ensure_inside, remove_inside

PRE_RESTORE_KEEP = 10
# Prepared deploy checkouts: large, rebuilt by the next recap, never part of what a restore can lose.
UNSAVED_NODOCK_DIRS = ("deploy-plans",)


def save_prepared_config(root: Path, config: AppConfig) -> Path:
    """Copy the prepared nodock.yml and env file to .nodock/pre-restore/<timestamp>/ before a restore."""
    base = root / ".nodock" / "pre-restore"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = base / f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    target.mkdir(mode=0o700)
    for name in dict.fromkeys(("nodock.yml", config.env_file)):
        source = root / name
        ensure_inside(source, root)
        if source.is_file():
            destination = target / name
            ensure_inside(destination, target)
            destination.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(destination, source.read_text(encoding="utf-8"))
    for expired in sorted(base.iterdir())[:-PRE_RESTORE_KEEP]:
        remove_inside(expired, base)
    return target


def create_restore_backup(root: Path, config: AppConfig, restored_env_file: str) -> Path:
    """Keep the complete local state until the restored processes are verified."""
    backup = root / f".restore-backup-{secrets.token_hex(6)}"
    backup.mkdir(mode=0o700)
    paths = list(
        dict.fromkeys(("current", "data", "venv", "node", "aqua", ".nodock", "nodock.yml", config.env_file, restored_env_file))
    )
    entries = []
    try:
        for index, name in enumerate(paths):
            source = root / name
            ensure_inside(source, root)
            exists = source.exists() or source.is_symlink()
            entries.append({"path": name, "existed": exists, "backup": str(index)})
            if exists:
                _copy_path(source, backup / str(index), skip=UNSAVED_NODOCK_DIRS if name == ".nodock" else ())
        atomic_write_text(backup / "manifest.json", json.dumps(entries))
    except BaseException:
        shutil.rmtree(backup)
        raise
    return backup


def rollback_restore(root: Path, backup: Path) -> None:
    ensure_inside(backup, root)
    entries = json.loads((backup / "manifest.json").read_text())
    for entry in entries:
        target = root / entry["path"]
        remove_inside(target, root)
        if entry["existed"]:
            target.parent.mkdir(parents=True, exist_ok=True)
            _copy_path(backup / entry["backup"], target)


def _copy_path(source: Path, destination: Path, skip: tuple[str, ...] = ()) -> None:
    """Copy a file, link or directory; `skip` names top-level entries of a directory that are left out."""
    if source.is_symlink():
        destination.symlink_to(source.readlink(), target_is_directory=source.is_dir())
    elif source.is_dir():
        shutil.copytree(source, destination, symlinks=True, ignore=shutil.ignore_patterns(*skip) if skip else None)
    else:
        shutil.copy2(source, destination)
