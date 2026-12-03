"""Kept data: paths of current/ that live in data/ and are linked back into each new checkout."""

from __future__ import annotations

import os
import secrets
import shutil
from pathlib import Path, PurePosixPath

from nodock.services.jobs import append_log
from nodock.services.paths import ensure_inside, normalize_relative_path, remove_inside

RESERVED_ENV_ROOTS = {"current", "data", "venv", "aqua", "logs", "snapshots", ".nodock", "nodock.yml"}


def ensure_app_data_dir(root: Path) -> Path:
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    ensure_inside(data_dir, root)
    return data_dir


def clear_app_data_dir(root: Path, log_path: Path | None = None) -> None:
    """Empty data/ without ever following a link that the app created there."""
    data_dir = ensure_app_data_dir(root)
    for child in list(data_dir.iterdir()):
        remove_inside(child, data_dir)
    _log(log_path, "Contenu du dossier data/ vide avant redeploiement.\n")


def normalize_persistent_path(value: str) -> str:
    return normalize_relative_path(value, allow_empty=False, error="Chemin de stockage invalide.")


def normalize_env_file(value: str) -> str:
    raw = value.strip().replace("\\", "/")
    clean = normalize_persistent_path(raw)
    if raw.endswith("/") or clean.split("/")[0] in RESERVED_ENV_ROOTS or clean.startswith((".restore-", ".before-restore-")):
        raise ValueError("env_file doit designer un fichier relatif hors des dossiers reserves a NoDock.")
    return clean


def merge_persistent_paths(*path_groups: tuple[str, ...]) -> tuple[str, ...]:
    paths: list[str] = []
    for group in path_groups:
        for value in group:
            clean = normalize_persistent_path(value)
            if kept_path_containing(clean, paths):
                continue
            paths = [existing for existing in paths if not existing.startswith(f"{clean}/")]
            paths.append(clean)
    return tuple(paths)


def kept_path_containing(rel_path: str, kept_paths: tuple[str, ...] | list[str]) -> str | None:
    """Return the kept path equal to rel_path or containing it."""
    for path in kept_paths:
        if rel_path == path or rel_path.startswith(f"{path}/"):
            return path
    return None


def prepare_persistent_paths(
    root: Path,
    current: Path,
    paths: tuple[str, ...],
    log_path: Path | None,
    *,
    overwrite_data_from_current: bool = False,
    sync_unlinked_current: bool = False,
) -> None:
    for rel_path in paths:
        activate_persistent_path(
            root,
            current,
            rel_path,
            log_path=log_path,
            overwrite_data_from_current=overwrite_data_from_current,
            sync_unlinked_current=sync_unlinked_current,
        )


def repair_persistent_paths(root: Path, current: Path, paths: tuple[str, ...], log_path: Path | None = None) -> None:
    prepare_persistent_paths(root, current, paths, log_path, sync_unlinked_current=True)


def activate_persistent_path(
    root: Path,
    current: Path,
    rel_path: str,
    *,
    log_path: Path | None = None,
    overwrite_data_from_current: bool = False,
    sync_unlinked_current: bool = False,
    kind: str | None = None,
) -> None:
    """Make current/<rel_path> a link to data/<rel_path>.

    By default existing data wins and a missing data copy is seeded from current/. overwrite_data_from_current
    makes current/ win; sync_unlinked_current makes it win when an app replaced the link by a real file.
    The data copy is replaced only once the new copy is complete, and files of current/ that are links into
    the old data copy (kept children) are merged instead of lost. `kind` ("file" or "dir") says what a path that
    does not exist yet will be: a folder is created in data/, a file is left for the app to create through the link.
    """
    rel_path = normalize_persistent_path(rel_path)
    data_dir = ensure_app_data_dir(root)
    current_path = current / rel_path
    data_path = (data_dir / rel_path).resolve()
    ensure_inside(current_path.parent, current)
    ensure_inside(data_path, data_dir)

    data_path.parent.mkdir(parents=True, exist_ok=True)
    current_path.parent.mkdir(parents=True, exist_ok=True)
    should_be_directory = _should_initialize_as_directory(rel_path, current_path, data_path, kind)
    linked_to_data = current_path.is_symlink() and current_path.resolve() == data_path

    if current_path.exists() and not linked_to_data and (
        overwrite_data_from_current
        or not data_path.exists()
        or (sync_unlinked_current and not current_path.is_symlink())
    ):
        _copy_into_data(current_path, data_path, data_dir)
        action = "synchronise" if sync_unlinked_current else "initialise"
        _log(log_path, f"Chemin persistant {action}: {rel_path}\n")

    if should_be_directory and not data_path.exists():
        data_path.mkdir(parents=True, exist_ok=True)
        _log(log_path, f"Dossier persistant initialise: {rel_path}\n")

    if current_path.exists() or current_path.is_symlink():
        remove_inside(current_path, current)
    current_path.symlink_to(data_path, target_is_directory=data_path.is_dir())
    _log(log_path, f"Chemin persistant lie: {rel_path} -> data/{rel_path}\n")


def restore_persistent_path_to_current(root: Path, current: Path, rel_path: str) -> None:
    """Replace the current/ link by a real copy of the kept data; data/ keeps its copy."""
    rel_path = normalize_persistent_path(rel_path)
    data_dir = ensure_app_data_dir(root)
    current_path = current / rel_path
    data_path = (data_dir / rel_path).resolve()
    ensure_inside(current_path.parent, current)
    ensure_inside(data_path, data_dir)
    if current_path.exists() and not current_path.is_symlink():
        return
    current_path.parent.mkdir(parents=True, exist_ok=True)
    if data_path.exists():
        staging = current_path.with_name(f".{current_path.name}.nodock-copy-{secrets.token_hex(4)}")
        try:
            _copy_tree_or_file(data_path, staging, root)
        except BaseException:
            remove_inside(staging, current)
            raise
        if current_path.is_symlink():
            current_path.unlink()
        staging.rename(current_path)
    elif current_path.is_symlink():
        current_path.unlink()


def _copy_into_data(source: Path, data_path: Path, data_dir: Path) -> None:
    token = secrets.token_hex(4)
    staging = data_path.with_name(f".{data_path.name}.nodock-new-{token}")
    previous = data_path.with_name(f".{data_path.name}.nodock-old-{token}")
    merge = source.is_dir() and data_path.is_dir() and _has_links_into(source, data_path)
    try:
        if merge:
            shutil.copytree(data_path, staging, symlinks=True)
        _copy_tree_or_file(source, staging, data_dir.parent)
        if data_path.exists() or data_path.is_symlink():
            data_path.rename(previous)
        staging.rename(data_path)
    except BaseException:
        if (previous.exists() or previous.is_symlink()) and not data_path.exists():
            previous.rename(data_path)
        remove_inside(staging, data_dir)
        raise
    remove_inside(previous, data_dir)


def _copy_tree_or_file(source: Path, destination: Path, root: Path) -> None:
    """Copy, following links, but only to files of the app folder: a link the app planted toward
    NoDock's own files (session key...) must not end up copied where the app can read it."""

    def copy_file(src: str, dst: str) -> str:
        ensure_inside(Path(src), root)
        # Never write through a link that the merged data copy contains.
        if os.path.islink(dst):
            os.unlink(dst)
        return shutil.copy2(src, dst)

    if source.is_dir():
        ensure_inside(source, root)
        shutil.copytree(
            source, destination, symlinks=False, ignore_dangling_symlinks=True, dirs_exist_ok=True,
            copy_function=copy_file,
        )
    else:
        copy_file(str(source), str(destination))


def _has_links_into(source: Path, data_path: Path) -> bool:
    for directory, dirnames, filenames in os.walk(source):
        for name in (*dirnames, *filenames):
            path = Path(directory, name)
            if path.is_symlink() and path.resolve().is_relative_to(data_path):
                return True
    return False


def _should_initialize_as_directory(rel_path: str, current_path: Path, data_path: Path, kind: str | None = None) -> bool:
    if data_path.exists():
        return data_path.is_dir()
    if current_path.exists():
        return current_path.is_dir()
    if kind in {"file", "dir"}:
        return kind == "dir"
    return _looks_like_directory_path(rel_path)


def _looks_like_directory_path(rel_path: str) -> bool:
    name = PurePosixPath(rel_path).name
    if name in {".env", ".env.local", ".env.production", ".env.development", ".env.test"}:
        return False
    return PurePosixPath(rel_path).suffix == ""


def _log(log_path: Path | None, message: str) -> None:
    if log_path is not None:
        append_log(log_path, message)
