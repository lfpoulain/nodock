"""Managed Python runtimes from python-build-standalone, verified and installed atomically."""

from __future__ import annotations

import asyncio
import html
import os
import platform
import re
import shutil
import tempfile
import time
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote

from sqlalchemy.ext.asyncio import AsyncSession

from nodock.config import Settings
from nodock.models import PythonVersion
from nodock.services.downloads import checksum_for, download_file, github_headers, read_url, safe_extract
from nodock.services.file_io import run_file_operation
from nodock.services.jobs import append_log
from nodock.services.paths import ensure_inside
from nodock.services.python_venv import read_python_version_sync
from nodock.services.runtime_pool import ensure_default, record_scan, select_installed, set_default, version_key

PYTHON_BUILD_RELEASES_WEB = "https://github.com/astral-sh/python-build-standalone/releases"
STANDALONE_ASSET_RE = re.compile(
    r"^cpython-(\d+\.\d+\.\d+)\+(\d+)-(.+)\.tar\.gz$"
)
WEB_ASSET_RE = re.compile(
    r"/astral-sh/python-build-standalone/releases/download/([^\"']+)/([^\"']+\.tar\.gz)"
)
RELEASE_TAG_RE = re.compile(r"(?:https://github\.com)?/astral-sh/python-build-standalone/releases/tag/([^<\"']+)")
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
_MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
_MAX_EXTRACTED_BYTES = 2 * 1024 * 1024 * 1024
_version_install_locks: dict[str, asyncio.Lock] = {}
_available_versions_cache: dict[str, tuple[float, list[str]]] = {}
_AVAILABLE_VERSIONS_TTL_SECONDS = 15 * 60


@dataclass(frozen=True)
class StandaloneAsset:
    version: str
    build: str
    target: str
    url: str
    tag: str
    name: str


async def fetch_available_versions() -> list[str]:
    """Versions of the latest python-build-standalone release for this server. Raises when offline."""
    arch = platform.machine()
    cached = _available_versions_cache.get(arch)
    now = time.monotonic()
    if cached and now - cached[0] < _AVAILABLE_VERSIONS_TTL_SECONDS:
        return list(cached[1])
    assets = await _fetch_latest_standalone_assets(arch)
    if not assets:
        raise RuntimeError(
            "Impossible de lire la derniere release python-build-standalone sur GitHub. "
            "Verifie la connexion reseau du serveur."
        )
    versions = sorted({asset.version for asset in assets}, key=version_key, reverse=True)
    _available_versions_cache[arch] = (now, versions)
    return list(versions)


async def _resolve_standalone_asset(version: str) -> StandaloneAsset | None:
    assets = await _fetch_latest_standalone_assets(platform.machine())
    if not assets:
        raise RuntimeError(
            "Impossible de lire la derniere release python-build-standalone sur GitHub. "
            "Verifie la connexion reseau du serveur puis retente l'installation."
        )
    matches = [asset for asset in assets if asset.version == version]
    return sorted(matches, key=_asset_preference_key)[0] if matches else None


async def _fetch_latest_standalone_assets(arch: str) -> list[StandaloneAsset]:
    tag = await _fetch_latest_release_tag()
    if not tag:
        return []
    return await _fetch_standalone_assets_from_web(tag, arch)


async def _fetch_latest_release_tag() -> str | None:
    text = await _fetch_text(PYTHON_BUILD_RELEASES_WEB)
    match = RELEASE_TAG_RE.search(text or "")
    return unquote(html.unescape(match.group(1))) if match else None


async def _fetch_standalone_assets_from_web(tag: str, arch: str) -> list[StandaloneAsset]:
    text = await _fetch_text(f"{PYTHON_BUILD_RELEASES_WEB}/expanded_assets/{tag}")
    if not text:
        return []
    assets: list[StandaloneAsset] = []
    for match in WEB_ASSET_RE.finditer(text):
        asset = _standalone_asset_from_name(
            unquote(html.unescape(match.group(2))), unquote(html.unescape(match.group(1))), arch,
        )
        if asset:
            assets.append(asset)
    return assets


async def _fetch_text(url: str) -> str | None:
    try:
        data = await asyncio.to_thread(
            read_url, url, 16 * 1024 * 1024, headers=github_headers("text/html,application/atom+xml"), timeout=15,
        )
    except (OSError, RuntimeError):
        return None
    return data.decode("utf-8", errors="replace")


def _standalone_asset_from_name(name: str, tag: str, arch: str) -> StandaloneAsset | None:
    match = STANDALONE_ASSET_RE.match(name)
    if not match:
        return None
    version, build, target = match.groups()
    if not _is_supported_linux_install_only(target, arch):
        return None
    url = f"{PYTHON_BUILD_RELEASES_WEB}/download/{quote(tag, safe='')}/{quote(name, safe='')}"
    return StandaloneAsset(version=version, build=build, target=target, url=url, tag=tag, name=name)


def _is_supported_linux_install_only(target: str, arch: str) -> bool:
    if f"{arch}-unknown-linux" not in target:
        return False
    if "install_only" not in target:
        return False
    if "debug" in target or "freethreaded" in target:
        return False
    return True


def _asset_preference_key(asset: StandaloneAsset) -> tuple[int, int]:
    if "install_only_stripped" in asset.target:
        install_kind = 0
    elif asset.target.endswith("install_only"):
        install_kind = 1
    else:
        install_kind = 2
    return (install_kind, -int(asset.build))


def normalize_python_version(value: str) -> str:
    clean = value.strip()
    if not _VERSION_RE.fullmatch(clean):
        raise ValueError("Version Python invalide : utilise une version complete (ex. 3.14.0).")
    return clean


async def install_python_version(settings: Settings, version: str, log_path: Path) -> None:
    clean = normalize_python_version(version)
    lock = _version_install_locks.setdefault(f"{settings.runtimes_dir}:{clean}", asyncio.Lock())
    if lock.locked():
        append_log(log_path, f"Installation de Python {clean} deja en cours. Attente...\n")
    async with lock:
        target = settings.runtimes_dir / "python" / clean
        if await run_file_operation(_installed_python_version, target) == clean:
            append_log(log_path, f"Python {clean} deja installe dans {target}\n")
            return
        arch = platform.machine()
        append_log(log_path, f"Recherche de Python {clean} (standalone, {arch})...\n")
        asset = await _resolve_standalone_asset(clean)
        if asset is None:
            raise RuntimeError(await _missing_version_message(clean, arch))
        await run_file_operation(_install_python, settings, asset, log_path)


async def _missing_version_message(version: str, arch: str) -> str:
    try:
        available = await fetch_available_versions()
    except RuntimeError:
        available = []
    hint_versions = _same_minor_versions(version, available) or available[:8]
    hint = f" Versions disponibles: {', '.join(hint_versions)}." if hint_versions else ""
    return f"Python {version} introuvable dans les releases python-build-standalone pour {arch}.{hint}"


def _install_python(settings: Settings, asset: StandaloneAsset, log_path: Path) -> None:
    """Download, verify and extract into a staging directory, then move the runtime into place."""
    pool = settings.runtimes_dir / "python"
    pool.mkdir(parents=True, exist_ok=True)
    target = pool / asset.version
    ensure_inside(target, pool)
    if target.is_symlink():
        raise RuntimeError("Le dossier du runtime Python ne doit pas etre un lien symbolique.")
    expected = _published_checksum(asset, log_path)
    with tempfile.TemporaryDirectory(prefix=".install-", dir=pool) as temporary:
        staging = Path(temporary)
        archive = staging / asset.name
        append_log(log_path, f"Telechargement de Python {asset.version} ({asset.target})...\n")
        download_file(asset.url, archive, sha256=expected, max_bytes=_MAX_ARCHIVE_BYTES)
        if expected:
            append_log(log_path, "Somme SHA-256 verifiee.\n")
        extracted = safe_extract(archive, staging, "python", max_total=_MAX_EXTRACTED_BYTES)
        _ensure_python_symlinks(extracted)
        if _installed_python_version(extracted) != asset.version:
            raise RuntimeError(
                f"Python {asset.version} telecharge mais non executable sur ce serveur. "
                "L'architecture ou la release standalone n'est pas compatible."
            )
        if target.exists():
            append_log(log_path, f"Installation incomplete remplacee: {target}\n")
            shutil.rmtree(target)
        extracted.rename(target)
    append_log(log_path, f"\nPython {asset.version} installe avec succes: {_find_runtime_binary(target)}\n")


def _published_checksum(asset: StandaloneAsset, log_path: Path) -> str | None:
    url = f"{PYTHON_BUILD_RELEASES_WEB}/download/{quote(asset.tag, safe='')}/SHA256SUMS"
    try:
        manifest = read_url(url, 4 * 1024 * 1024, timeout=30).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code != 404:
            raise RuntimeError(f"Lecture des sommes SHA-256 impossible ({exc.code}).") from exc
        append_log(log_path, "[warning] Release sans SHA256SUMS : archive non verifiee.\n")
        return None
    expected = checksum_for(manifest, asset.name)
    if expected is None:
        raise RuntimeError(f"{asset.name} absent du manifeste SHA256SUMS officiel.")
    return expected


async def scan_python_versions(settings: Settings, db: AsyncSession) -> list[PythonVersion]:
    discovered: dict[str, Path] = {}
    for binary in await run_file_operation(_python_candidates, settings):
        version = await asyncio.to_thread(read_python_version_sync, binary)
        if version and version not in discovered:
            discovered[version] = binary
    return await record_scan(db, PythonVersion, discovered)


async def ensure_default_python_version(db: AsyncSession) -> PythonVersion | None:
    return await ensure_default(db, PythonVersion)


async def set_default_python_version(db: AsyncSession, version_id: int) -> PythonVersion:
    return await set_default(db, PythonVersion, version_id, source=None, error="Version Python introuvable ou non installee.")


async def get_python_binary(db: AsyncSession, version: str | None) -> str:
    row = await select_installed(db, PythonVersion, version)
    if row is not None:
        return row.binary_path
    if version:
        raise RuntimeError(f"Python {version} n'est pas installe. Installe cette version dans la page Python et Node ou choisis Auto.")
    raise RuntimeError("Aucune version Python disponible. Installe une version dans la page Python et Node.")


def _python_candidates(settings: Settings) -> list[Path]:
    runtime_root = settings.runtimes_dir / "python"
    if not runtime_root.exists():
        return []
    candidates: list[Path] = []
    for child in sorted(runtime_root.iterdir()):
        if child.name.startswith(".") or not child.is_dir():
            continue
        binary = _find_runtime_binary(child)
        if binary is not None:
            candidates.append(binary)
    return candidates


def _installed_python_version(target: Path) -> str | None:
    binary = _find_runtime_binary(target)
    return read_python_version_sync(binary) if binary else None


def _ensure_python_symlinks(target_dir: Path) -> None:
    bin_dir = target_dir / "bin"
    if not bin_dir.exists():
        return
    real = next(
        (candidate for candidate in sorted(bin_dir.iterdir()) if candidate.name.startswith("python") and candidate.is_file()),
        None,
    )
    if real is None:
        return
    for name in ("python3", "python"):
        link = bin_dir / name
        if not link.exists():
            link.symlink_to(real.name)


def _find_runtime_binary(target_dir: Path) -> Path | None:
    for relative in ("bin/python3", "bin/python"):
        binary = target_dir / relative
        if binary.is_file() and os.access(binary, os.X_OK):
            return binary
    bin_dir = target_dir / "bin"
    if bin_dir.is_dir():
        for entry in sorted(bin_dir.iterdir()):
            if entry.name.startswith("python3") and entry.is_file() and os.access(entry, os.X_OK):
                return entry
    return None


def _same_minor_versions(version: str, available: list[str]) -> list[str]:
    parts = version.split(".")
    if len(parts) < 2:
        return []
    prefix = f"{parts[0]}.{parts[1]}."
    return [item for item in available if item.startswith(prefix)][:8]

