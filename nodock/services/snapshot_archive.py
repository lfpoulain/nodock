"""Snapshot archive format: a ZIP with manifest.json, code/, data/ and deps/.

code/ is current/ without links, dependencies and env files; data/ is the whole kept data folder; deps/ holds the
pip freeze and, for a carbon copy, the venv (deps/venv/, links stored as links). Manifests up to version 3 stored
the venv as a dereferenced deps/venv.tar.gz and may list only some data paths; both still restore.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

from nodock.services.env_vars import is_reserved_env_key
from nodock.services.jobs import append_log
from nodock.services.paths import ensure_inside, remove_inside
from nodock.services.persistence import (
    clear_app_data_dir,
    ensure_app_data_dir,
    kept_path_containing,
    normalize_persistent_path,
)

EXCLUDED_DIRS = {".git", ".hg", ".svn", ".nodock", "__pycache__", ".pytest_cache", ".mypy_cache", "node_modules", "venv", ".venv"}
EXCLUDED_FILES = {".env"}
# 4: app_config_yaml (same YAML as nodock.yml) + detected_runtime_version, venv stored as deps/venv/ members.
# 1-3: flat app_config dict whose runtime_version is the exact interpreter, venv stored as deps/venv.tar.gz.
SNAPSHOT_MANIFEST_VERSION = 4
FREEZE_MEMBER = "deps/requirements.freeze.txt"
VENV_MEMBER = "deps/venv"


def write_snapshot_archive(
    archive_path: Path,
    root: Path,
    manifest: dict[str, object],
    freeze: str,
    include_venv: bool,
    env_file: str,
    include_env: bool,
    log_path: Path,
) -> tuple[int, int]:
    temporary = archive_path.with_suffix(".partial")
    os.close(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            archive.writestr("manifest.json", json.dumps(manifest, indent=2, sort_keys=True))
            if freeze:
                archive.writestr(FREEZE_MEMBER, freeze)
            if include_venv:
                _archive_venv(archive, root / "venv")
            storage_file_count = _archive_app_data(archive, root, log_path, excluded_env=None if include_env else env_file)
            file_count = _archive_code(archive, root / "current", env_file, log_path)
        with zipfile.ZipFile(temporary) as archive:
            if archive.testzip() is not None:
                raise RuntimeError("Verification du snapshot impossible.")
        os.replace(temporary, archive_path)
    finally:
        temporary.unlink(missing_ok=True)
    return file_count, storage_file_count


def _archive_code(archive: zipfile.ZipFile, current: Path, env_file: str, log_path: Path) -> int:
    file_count = 0
    for directory, dirnames, filenames in current.walk():
        rel_dir = directory.relative_to(current)
        skipped = sorted(name for name in dirnames if name in EXCLUDED_DIRS)
        for name in skipped:
            append_log(log_path, f"skip {(rel_dir / name).as_posix()}/\n")
        dirnames[:] = sorted(name for name in dirnames if name not in EXCLUDED_DIRS)
        for name in sorted(filenames):
            path = directory / name
            rel_path = (rel_dir / name).as_posix()
            if path.is_symlink():
                append_log(log_path, f"skip symlink {rel_path}\n")
            elif name in EXCLUDED_FILES or rel_path == env_file:
                append_log(log_path, f"skip {rel_path}\n")
            elif path.is_file():
                archive.write(path, f"code/{rel_path}")
                file_count += 1
    return file_count


def _archive_app_data(
    archive: zipfile.ZipFile,
    root: Path,
    log_path: Path,
    *,
    excluded_env: str | None = None,
) -> int:
    data_dir = root / "data"
    if not data_dir.exists():
        return 0
    ensure_inside(data_dir, root)
    archive.writestr("data/", "")
    file_count = 0
    for source in sorted(data_dir.rglob("*")):
        rel_path = source.relative_to(data_dir).as_posix()
        if excluded_env and kept_path_containing(rel_path, (excluded_env,)):
            continue
        if source.is_symlink():
            append_log(log_path, f"skip data symlink {rel_path}\n")
            continue
        ensure_inside(source, data_dir)
        member = f"data/{rel_path}"
        if source.is_dir():
            archive.writestr(member + "/", "")
        elif source.is_file():
            archive.write(source, member)
            file_count += 1
    return file_count


def _archive_venv(archive: zipfile.ZipFile, venv: Path) -> None:
    """Store the venv as is: links stay links (no duplicated lib64, interpreter links keep their target)."""
    for directory, dirnames, filenames in venv.walk():
        dirnames.sort()
        rel_dir = directory.relative_to(venv)
        if rel_dir.parts:
            archive.writestr(f"{VENV_MEMBER}/{rel_dir.as_posix()}/", "")
        for name in sorted(filenames):
            path = directory / name
            member = f"{VENV_MEMBER}/{(rel_dir / name).as_posix()}"
            if path.is_symlink():
                info = zipfile.ZipInfo(member)
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(info, os.readlink(path))
            elif path.is_file():
                archive.write(path, member)


def _member_parts(info: zipfile.ZipInfo) -> tuple[str, ...]:
    member = PurePosixPath(info.filename)
    if member.is_absolute() or ".." in member.parts:
        raise RuntimeError(f"Archive snapshot invalide: {info.filename}")
    return member.parts


def _write_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path, base: Path) -> int:
    """Extract one ZIP member to target (inside base) with its file mode; return 1 for a file."""
    ensure_inside(target, base)
    if info.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    with archive.open(info) as source, target.open("wb") as destination:
        shutil.copyfileobj(source, destination)
    mode = (info.external_attr >> 16) & 0o777
    if mode:
        try:
            target.chmod(mode)
        except OSError:
            pass
    return 1


def extract_snapshot_code(archive_path: Path, target_root: Path, log_path: Path) -> None:
    target_root.mkdir(parents=True, exist_ok=True)
    extracted_files = 0
    with zipfile.ZipFile(archive_path) as archive:
        for info in archive.infolist():
            parts = _member_parts(info)
            if not parts or parts[0] not in {"code", "data", "deps", "manifest.json"}:
                raise RuntimeError(f"Entree inattendue dans le snapshot: {info.filename}")
            if parts[0] == "code" and len(parts) > 1:
                extracted_files += _write_member(archive, info, target_root.joinpath(*parts[1:]), target_root)
    if extracted_files == 0:
        raise RuntimeError("Snapshot vide: aucun fichier sous code/")
    append_log(log_path, f"{extracted_files} fichier(s) restaure(s)\n")


def extract_snapshot_data(archive_path: Path, root: Path, manifest: dict[str, object], log_path: Path) -> None:
    """Replace data/ by the snapshot copy; legacy snapshots without a complete copy only replace their paths."""
    storage = manifest.get("storage")
    if not isinstance(storage, dict):
        return
    complete = storage.get("complete") is True
    paths = storage.get("paths") if isinstance(storage.get("paths"), list) else []
    clean_paths = tuple(normalize_persistent_path(str(item)) for item in paths if str(item).strip())
    if not complete and not clean_paths:
        return

    data_dir = ensure_app_data_dir(root)
    restored = 0
    with zipfile.ZipFile(archive_path) as archive:
        members = []
        for info in archive.infolist():
            parts = _member_parts(info)
            if len(parts) < 2 or parts[0] != "data":
                continue
            if complete or kept_path_containing("/".join(parts[1:]), clean_paths):
                members.append((info, parts[1:]))
        if complete:
            clear_app_data_dir(root)
        else:
            for rel_path in clean_paths:
                remove_inside(data_dir / rel_path, data_dir)
        for info, parts in members:
            restored += _write_member(archive, info, data_dir.joinpath(*parts), data_dir)
    if restored:
        append_log(log_path, f"Donnees conservees restaurees: {restored} fichier(s)\n")


def restore_snapshot_venv(archive_path: Path, manifest: dict[str, object], root: Path, log_path: Path) -> bool:
    deps = _snapshot_deps(manifest)
    legacy_member = deps.get("venv_archive")
    if not deps.get("venv_dir") and not legacy_member:
        return False
    venv_path = root / "venv"
    if venv_path.exists() or venv_path.is_symlink():
        append_log(log_path, "Remplacement du venv par la copie du snapshot.\n")
        remove_inside(venv_path, root)
    with zipfile.ZipFile(archive_path) as archive:
        if legacy_member:
            _extract_legacy_venv(archive, str(legacy_member), root)
        else:
            _extract_venv_members(archive, venv_path)
    append_log(log_path, "Venv restaure depuis le snapshot.\n")
    return True


def _extract_venv_members(archive: zipfile.ZipFile, venv_path: Path) -> None:
    venv_path.mkdir()
    links: list[tuple[Path, str]] = []
    for info in archive.infolist():
        parts = _member_parts(info)
        if parts[:2] != tuple(VENV_MEMBER.split("/")) or len(parts) == 2:
            continue
        target = venv_path.joinpath(*parts[2:])
        if stat.S_ISLNK(info.external_attr >> 16):
            links.append((target, archive.read(info).decode("utf-8")))
        else:
            _write_member(archive, info, target, venv_path)
    # Links are created last, so that no extracted file can be written through one of them.
    for target, link in links:
        ensure_inside(target.parent, venv_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(link)


def _extract_legacy_venv(archive: zipfile.ZipFile, member: str, root: Path) -> None:
    """Snapshots up to manifest version 3 stored the venv as a dereferenced deps/venv.tar.gz."""
    with archive.open(member) as source, tarfile.open(fileobj=source, mode="r|gz") as tar:
        for info in tar:
            name = PurePosixPath(info.name)
            if name.is_absolute() or ".." in name.parts:
                raise RuntimeError(f"Archive venv invalide: {info.name}")
            if not name.parts or name.parts[0] != "venv":
                raise RuntimeError(f"Entree inattendue dans l'archive venv: {info.name}")
            tar.extract(info, root, filter="data")


def read_snapshot_manifest(archive_path: Path) -> dict[str, object]:
    with zipfile.ZipFile(archive_path) as archive:
        with archive.open("manifest.json") as handle:
            data = json.loads(handle.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError("Manifest snapshot invalide.")
    version = data.get("manifest_version")
    if version is not None and (not isinstance(version, int) or version > SNAPSHOT_MANIFEST_VERSION):
        raise RuntimeError("Version de snapshot non supportee par cette version de NoDock.")
    return data


def snapshot_env_rows(env_values: dict[str, str]) -> list[dict[str, object]]:
    return [
        {"key": key, "value": value or ""}
        for key, value in sorted(env_values.items())
        if not is_reserved_env_key(key)
    ]


def snapshot_env_values(manifest: dict[str, object]) -> dict[str, str] | None:
    env_block = manifest.get("env")
    if env_block is None:
        return None
    if not isinstance(env_block, dict) or not isinstance(env_block.get("rows"), list):
        raise RuntimeError("Variables snapshot invalides.")
    values: dict[str, str] = {}
    for row in env_block["rows"]:
        if not isinstance(row, dict):
            raise RuntimeError("Variable snapshot invalide.")
        key = str(row.get("key") or "").strip()
        if key and not is_reserved_env_key(key):
            values[key] = str(row.get("value") or "")
    return values


def _snapshot_deps(manifest: dict[str, object]) -> dict[str, object]:
    deps = manifest.get("deps")
    if deps is None:
        return {}
    if not isinstance(deps, dict):
        raise RuntimeError("Bloc deps snapshot invalide.")
    return deps


def snapshot_python_freeze(archive_path: Path, manifest: dict[str, object]) -> str:
    member = _snapshot_deps(manifest).get("python_freeze")
    if not member:
        return ""
    with zipfile.ZipFile(archive_path) as archive:
        return archive.read(str(member)).decode("utf-8")
