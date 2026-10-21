"""Bounded HTTP downloads with checksum verification and safe archive extraction."""

from __future__ import annotations

import hashlib
import os
import re
import tarfile
import urllib.request
from pathlib import Path, PurePosixPath

USER_AGENT = "NoDock"
_SHA256_RE = re.compile(r"[a-fA-F0-9]{64}")


def github_headers(accept: str = "application/vnd.github+json") -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT, "Accept": accept}
    token = os.getenv("NODOCK_GITHUB_TOKEN") or os.getenv("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def read_url(url: str, limit: int, *, headers: dict[str, str] | None = None, timeout: float = 30) -> bytes:
    request = urllib.request.Request(url, headers=headers or {"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError(f"Reponse trop volumineuse: {url}")
    return data


def checksum_for(manifest: str, filename: str) -> str | None:
    """SHA-256 of `filename` in a `<sha256>  <name>` manifest (SHASUMS256.txt, SHA256SUMS...)."""
    for line in manifest.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == filename and _SHA256_RE.fullmatch(parts[0]):
            return parts[0].lower()
    return None


def download_file(url: str, destination: Path, *, sha256: str | None, max_bytes: int, timeout: float = 60) -> None:
    """Stream `url` to `destination`, enforcing a size cap and the expected SHA-256 when given.

    The destination lives in a staging directory: a failed download never reaches its final place.
    """
    digest = hashlib.sha256()
    total = 0
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response, destination.open("wb") as handle:
        while chunk := response.read(1024 * 1024):
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeError(f"Telechargement trop volumineux: {url}")
            digest.update(chunk)
            handle.write(chunk)
    if sha256 is not None and digest.hexdigest() != sha256:
        raise RuntimeError(f"Archive invalide : la somme SHA-256 de {destination.name} ne correspond pas au manifeste officiel.")


def safe_extract(archive: Path, destination: Path, top_dir: str, *, max_total: int) -> Path:
    """Extract an archive whose entries all live under `top_dir`; links cannot escape it."""
    with tarfile.open(archive, "r:*") as tar:
        members = tar.getmembers()
        if sum(member.size for member in members) > max_total:
            raise RuntimeError(f"Archive {archive.name} decompressee trop volumineuse.")
        for member in members:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] != top_dir:
                raise RuntimeError(f"Chemin invalide dans l'archive {archive.name} : {member.name}")
            if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
                raise RuntimeError(f"Entree invalide dans l'archive {archive.name} : {member.name}")
        tar.extractall(destination, members=members, filter="data")
    return destination / top_dir
