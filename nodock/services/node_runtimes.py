"""Official, verified Node distributions managed independently of the host Node."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import shutil
import tempfile
import time
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from nodock.config import Settings
from nodock.models import NodeVersion
from nodock.services.downloads import checksum_for, download_file, read_url, safe_extract
from nodock.services.file_io import run_file_operation
from nodock.services.jobs import append_log
from nodock.services.paths import ensure_inside
from nodock.services.runtime_pool import (
    ensure_default,
    record_scan,
    select_installed,
    set_default,
    version_key,
    version_output,
)

NODE_DIST_URL = "https://nodejs.org/dist"
_VERSION_RE = re.compile(r"\d+(?:\.\d+){0,2}\Z")
_MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
_MAX_EXTRACTED_BYTES = 1024 * 1024 * 1024
_available_cache: dict[str, tuple[float, list[str]]] = {}
_install_locks: dict[str, asyncio.Lock] = {}


def normalize_node_version(value: str | None, *, exact: bool = False) -> str | None:
    clean = (value or "").strip().removeprefix("v")
    if not clean:
        if exact:
            raise ValueError("Version Node manquante.")
        return None
    if not _VERSION_RE.fullmatch(clean) or (exact and clean.count(".") != 2):
        raise ValueError("Version Node invalide : utilise une version numerique (24, 24.1 ou 24.1.0).")
    return clean


def _node_arch() -> str:
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "armv7l": "armv7l",
            "ppc64le": "ppc64le", "s390x": "s390x"}.get(platform.machine().lower())
    if platform.system() != "Linux" or arch is None:
        raise RuntimeError("Les runtimes Node packages necessitent Linux sur une architecture supportee par Node.js.")
    return arch


async def fetch_available_node_versions() -> list[str]:
    arch = _node_arch()
    cached = _available_cache.get(arch)
    if cached and time.monotonic() - cached[0] < 900:
        return list(cached[1])
    raw = await asyncio.to_thread(read_url, f"{NODE_DIST_URL}/index.json", 8 * 1024 * 1024)
    releases = json.loads(raw)
    # Offer the latest patch of each recent major; the complete numeric version
    # can also be installed explicitly. LTS entries are shown before Current.
    latest: dict[int, tuple[str, bool]] = {}
    for release in releases:
        try:
            version = normalize_node_version(release.get("version"), exact=True)
        except ValueError:
            continue  # pre-releases (v27.0.0-alpha.0) and anything unexpected: never offered
        if not isinstance(release.get("files"), list):
            continue
        major = int(version.split(".")[0])
        if major < 20 or f"linux-{arch}" not in release.get("files", []):
            continue
        if major not in latest or version_key(version) > version_key(latest[major][0]):
            latest[major] = (version, bool(release.get("lts")))
    versions = [item[0] for item in sorted(latest.values(), key=lambda item: (item[1], version_key(item[0])), reverse=True)]
    _available_cache[arch] = (time.monotonic(), versions)
    return versions


def _read_node_version(binary: Path) -> str | None:
    try:
        return normalize_node_version(version_output(binary, timeout=5).split()[0], exact=True)
    except (IndexError, ValueError):
        return None


def _installed_node_version(target: Path) -> str | None:
    return _read_node_version(target / "bin" / "node") if (target / "bin" / "npm").is_file() else None


def _install_node(settings: Settings, version: str, arch: str, log_path: Path) -> None:
    pool = settings.runtimes_dir / "node"
    pool.mkdir(parents=True, exist_ok=True)
    target = pool / version
    ensure_inside(target, pool)
    if target.is_symlink():
        raise RuntimeError("Le dossier du runtime Node ne doit pas etre un lien symbolique.")
    if _installed_node_version(target) == version:
        append_log(log_path, f"Node {version} deja installe.\n")
        return
    name = f"node-v{version}-linux-{arch}"
    filename = f"{name}.tar.xz"
    base_url = f"{NODE_DIST_URL}/v{version}"
    expected_hash = checksum_for(read_url(f"{base_url}/SHASUMS256.txt", 2 * 1024 * 1024).decode("ascii"), filename)
    if expected_hash is None:
        raise RuntimeError(f"Node {version} indisponible pour Linux {arch} dans le manifeste officiel.")
    with tempfile.TemporaryDirectory(prefix=".install-", dir=pool) as temporary:
        staging = Path(temporary)
        archive = staging / filename
        append_log(log_path, f"Telechargement de Node {version} (Linux {arch}) et verification SHA-256...\n")
        download_file(f"{base_url}/{filename}", archive, sha256=expected_hash, max_bytes=_MAX_ARCHIVE_BYTES)
        extracted = safe_extract(archive, staging, name, max_total=_MAX_EXTRACTED_BYTES)
        if _installed_node_version(extracted) != version:
            raise RuntimeError("Le runtime Node telecharge n'est pas executable ou npm est absent.")
        if target.exists():
            append_log(log_path, f"Installation incomplete remplacee: {target}\n")
            shutil.rmtree(target)
        extracted.rename(target)
    append_log(log_path, f"Node {version} et npm installes dans {target}.\n")


async def install_node_version(settings: Settings, version: str, log_path: Path) -> None:
    clean = normalize_node_version(version, exact=True)
    async with _install_locks.setdefault(f"{settings.runtimes_dir}:{clean}", asyncio.Lock()):
        await run_file_operation(_install_node, settings, clean, _node_arch(), log_path)


def _node_candidates(settings: Settings) -> dict[str, Path]:
    pool = settings.runtimes_dir / "node"
    discovered: dict[str, Path] = {}
    if pool.exists():
        for child in sorted(pool.iterdir()):
            if child.is_symlink() or not child.is_dir() or not re.fullmatch(r"\d+\.\d+\.\d+", child.name):
                continue
            if _installed_node_version(child) == child.name:
                discovered[child.name] = child / "bin" / "node"
    return discovered


async def scan_node_versions(settings: Settings, db: AsyncSession) -> list[NodeVersion]:
    return await record_scan(db, NodeVersion, await run_file_operation(_node_candidates, settings))


async def ensure_default_node_version(db: AsyncSession) -> NodeVersion | None:
    return await ensure_default(db, NodeVersion, source="nodock")


async def set_default_node_version(db: AsyncSession, version_id: int) -> NodeVersion:
    return await set_default(
        db, NodeVersion, version_id, source="nodock", error="Version Node introuvable ou non installee par NoDock.",
    )


async def get_node_binary(db: AsyncSession, version: str | None) -> str:
    clean = normalize_node_version(version)
    row = await select_installed(db, NodeVersion, clean, source="nodock")
    if row is None:
        label = f"Node {clean} n'est pas installe." if clean else "Aucune version Node packagee disponible."
        raise RuntimeError(f"{label} Installe une version dans la page Python et Node puis choisis cette version ou Auto.")
    binary = Path(row.binary_path)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise RuntimeError("Binaire Node absent : reinstalle cette version dans Versions Python et Node.")
    return str(binary)
