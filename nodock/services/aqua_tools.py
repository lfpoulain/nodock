from __future__ import annotations

import os
import platform
import shutil
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

import yaml

from nodock.config import Settings
from nodock.services.downloads import checksum_for, download_file, read_url
from nodock.services.file_io import run_file_operation
from nodock.services.jobs import append_log, run_command
from nodock.services.paths import ensure_inside, remove_tree
from nodock.services.tool_config import (
    ToolPackage,
    tool_packages_to_aqua_packages,
)

AQUA_BOOTSTRAP_VERSION = "v2.64.0"
AQUA_RELEASES_URL = "https://github.com/aquaproj/aqua/releases/download"
AQUA_REGISTRY_REF = "v4.486.0"
_MAX_AQUA_ARCHIVE_BYTES = 100 * 1024 * 1024


async def ensure_app_tools(
    *,
    settings: Settings,
    root: Path,
    packages: tuple[ToolPackage, ...],
    env: dict[str, str],
    log_path: Path,
) -> dict[str, str]:
    if not packages:
        write_app_aqua_files(root, packages)
        return env

    aqua_binary = await run_file_operation(ensure_aqua_binary, settings, log_path)
    runtime_env = app_tools_env(root, packages, env, aqua_binary.parent)
    config_path = write_app_aqua_files(root, packages)
    append_log(log_path, f"Installation outils aqua: {', '.join(package.display_name for package in packages)}\n")
    await run_command(
        args=[str(aqua_binary), "-c", str(config_path), "i"],
        cwd=root,
        env=runtime_env,
        log_path=log_path,
        as_app=True,
    )
    return runtime_env


def app_tools_env(
    root: Path,
    packages: tuple[ToolPackage, ...],
    env: dict[str, str],
    aqua_bin_dir: Path | None = None,
) -> dict[str, str]:
    if not packages:
        return env
    aqua_root = app_aqua_root(root)
    config_path = _aqua_config_path(root)
    next_env = dict(env)
    next_env["AQUA_ROOT_DIR"] = str(aqua_root)
    next_env["AQUA_CONFIG"] = str(config_path)
    next_env["AQUA_LOG_COLOR"] = "never"
    next_env["AQUA_PROGRESS_BAR"] = "false"
    next_env["PATH"] = _path_with_tools(
        next_env,
        aqua_root / "bin",
        *((aqua_bin_dir,) if aqua_bin_dir else ()),
    )
    return next_env


def write_app_aqua_files(
    root: Path,
    packages: tuple[ToolPackage, ...],
) -> Path:
    if not packages:
        _remove_app_aqua_files(root)
        return _aqua_config_path(root)
    _prepare_app_aqua_dir(root)
    config_path = _aqua_config_path(root)
    config_path.write_text(
        yaml.safe_dump(_aqua_config_data(packages), sort_keys=False, allow_unicode=False),
        encoding="utf-8",
    )
    return config_path


def ensure_aqua_binary(settings: Settings, log_path: Path) -> Path:
    """Install the pinned aqua release once, verified against its published checksums."""
    binary_path = _aqua_binary_path(settings)
    if binary_path.is_file() and os.access(binary_path, os.X_OK):
        return binary_path
    binary_path.unlink(missing_ok=True)
    binary_path.parent.mkdir(parents=True, exist_ok=True)
    asset = _aqua_release_asset()
    base_url = f"{AQUA_RELEASES_URL}/{AQUA_BOOTSTRAP_VERSION}"
    append_log(log_path, f"Installation aqua {AQUA_BOOTSTRAP_VERSION} depuis {base_url}/{asset}\n")
    try:
        checksums = read_url(f"{base_url}/aqua_{AQUA_BOOTSTRAP_VERSION.removeprefix('v')}_checksums.txt", 1024 * 1024)
        expected = checksum_for(checksums.decode("utf-8", errors="replace"), asset)
        if expected is None:
            raise RuntimeError(f"{asset} absent des sommes de controle aqua.")
        with tempfile.TemporaryDirectory(prefix=".aqua-bootstrap-", dir=binary_path.parent) as temp_dir:
            archive_path = Path(temp_dir) / asset
            download_file(f"{base_url}/{asset}", archive_path, sha256=expected, max_bytes=_MAX_AQUA_ARCHIVE_BYTES)
            staged = Path(temp_dir) / "aqua"
            _extract_aqua_binary(archive_path, staged)
            staged.chmod(0o755)
            os.replace(staged, binary_path)
    except OSError as exc:
        raise RuntimeError(f"Telechargement aqua impossible: {exc}") from exc
    return binary_path


def _aqua_config_data(packages: tuple[ToolPackage, ...]) -> dict[str, object]:
    return {
        "registries": [
            {
                "type": "standard",
                "ref": AQUA_REGISTRY_REF,
            }
        ],
        "packages": tool_packages_to_aqua_packages(packages),
    }


def _aqua_binary_path(settings: Settings) -> Path:
    return settings.tools_dir / "aqua" / "bin" / "aqua"


def app_aqua_root(root: Path) -> Path:
    return root / "aqua" / "root"


def _aqua_config_path(root: Path) -> Path:
    return root / "aqua" / "aqua.yaml"


def _prepare_app_aqua_dir(root: Path) -> None:
    aqua_dir = root / "aqua"
    ensure_inside(aqua_dir, root)
    aqua_dir.mkdir(parents=True, exist_ok=True)
    for child in aqua_dir.iterdir():
        if child.name == "root":
            continue
        if child.is_dir():
            remove_tree(child)
        else:
            child.unlink(missing_ok=True)


def _remove_app_aqua_files(root: Path) -> None:
    aqua_dir = root / "aqua"
    ensure_inside(aqua_dir, root)
    if aqua_dir.exists():
        remove_tree(aqua_dir)


def _aqua_release_asset() -> str:
    os_name = platform.system().lower()
    machine = platform.machine().lower()
    arch = "amd64" if machine in {"x86_64", "amd64"} else "arm64" if machine in {"aarch64", "arm64"} else ""
    if os_name != "linux" or not arch:
        raise RuntimeError("Bootstrap aqua supporte seulement Linux amd64/arm64 pour le moment.")
    return f"aqua_linux_{arch}.tar.gz"


def _extract_aqua_binary(archive_path: Path, destination: Path) -> None:
    with tarfile.open(archive_path, "r:gz") as archive:
        member = _find_aqua_member(archive)
        with archive.extractfile(member) as source:
            if source is None:
                raise RuntimeError("Archive aqua invalide: binaire introuvable.")
            with destination.open("wb") as handle:
                shutil.copyfileobj(source, handle)


def _find_aqua_member(archive: tarfile.TarFile) -> tarfile.TarInfo:
    for member in archive.getmembers():
        name = PurePosixPath(member.name)
        if name.is_absolute() or ".." in name.parts:
            raise RuntimeError(f"Archive aqua invalide: {member.name}")
        if member.isfile() and name.name == "aqua":
            return member
    raise RuntimeError("Archive aqua invalide: aucun binaire aqua.")


def _path_with_tools(env: dict[str, str], *bin_dirs: Path) -> str:
    current = env.get("PATH", "")
    parts = [part for part in current.split(os.pathsep) if part]
    bin_values = [str(bin_dir) for bin_dir in bin_dirs]
    for bin_value in bin_values:
        if bin_value in parts:
            parts.remove(bin_value)
    venv = env.get("VIRTUAL_ENV")
    if venv:
        venv_bin = str(Path(venv) / "bin")
        if parts and parts[0] == venv_bin:
            return os.pathsep.join([parts[0], *bin_values, *parts[1:]])
    return os.pathsep.join([*bin_values, *parts])
