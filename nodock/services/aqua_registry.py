from __future__ import annotations

import asyncio
import json
import time
import urllib.request
from pathlib import Path
from typing import Any

from nodock.config import Settings
from nodock.services.aqua_tools import AQUA_REGISTRY_REF
from nodock.services.downloads import github_headers

# Suggest the packages of the registry version that installs actually use.
AQUA_REGISTRY_TREE_URL = f"https://api.github.com/repos/aquaproj/aqua-registry/git/trees/{AQUA_REGISTRY_REF}?recursive=1"
AQUA_REGISTRY_CACHE_SECONDS = 6 * 60 * 60
# A failed fetch without disk cache is retried after this delay, not after the full cache window.
AQUA_REGISTRY_RETRY_SECONDS = 60
_registry_cache: tuple[float, tuple[str, ...]] | None = None  # (expires_at, names)
_registry_lock = asyncio.Lock()


async def suggest_aqua_packages(settings: Settings, query: str, limit: int = 12) -> list[dict[str, str]]:
    clean_limit = max(1, min(int(limit or 12), 30))
    names = await load_aqua_package_names(settings)
    return [{"name": name} for name in package_suggestions(names, query, clean_limit)]


async def load_aqua_package_names(settings: Settings) -> tuple[str, ...]:
    global _registry_cache
    if _registry_cache and time.monotonic() < _registry_cache[0]:
        return _registry_cache[1]

    async with _registry_lock:
        now = time.monotonic()
        if _registry_cache and now < _registry_cache[0]:
            return _registry_cache[1]

        cache_path = _cache_path(settings)
        try:
            names = await asyncio.to_thread(_fetch_aqua_package_names)
        except Exception:
            names = ()
        if names:
            _write_cache(cache_path, names)
        else:
            names = _read_cache(cache_path)
        ttl = AQUA_REGISTRY_CACHE_SECONDS if names else AQUA_REGISTRY_RETRY_SECONDS
        _registry_cache = (now + ttl, names)
        return names


def cached_registry_names(settings: Settings) -> tuple[str, ...]:
    """Package names already known (memory, then disk), whatever their age. Never touches the network."""
    if _registry_cache and _registry_cache[1]:
        return _registry_cache[1]
    return _read_cache(_cache_path(settings))


def package_suggestions(names: tuple[str, ...], query: str, limit: int = 12) -> list[str]:
    clean = query.strip().lower().split("@", 1)[0]
    if len(clean) < 3:
        return []

    ranked: list[tuple[int, str]] = []
    for name in names:
        lower_name = name.lower()
        repo_name = lower_name.rsplit("/", 1)[-1]
        if lower_name.startswith(clean):
            score = 0
        elif repo_name.startswith(clean):
            score = 1
        elif clean in lower_name:
            score = 2
        else:
            continue
        ranked.append((score, name))

    return [name for _, name in sorted(ranked, key=lambda item: (item[0], item[1].lower()))[:limit]]


def package_names_from_tree(data: dict[str, Any]) -> tuple[str, ...]:
    names: set[str] = set()
    for item in data.get("tree") or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        if not path.startswith("pkgs/") or not path.endswith(("/pkg.yaml", "/registry.yaml")):
            continue
        package_name = path.removeprefix("pkgs/")
        package_name = package_name.removesuffix("/pkg.yaml").removesuffix("/registry.yaml")
        if package_name:
            names.add(package_name)
    return tuple(sorted(names, key=str.lower))


def _fetch_aqua_package_names() -> tuple[str, ...]:
    req = urllib.request.Request(AQUA_REGISTRY_TREE_URL, headers=github_headers())
    with urllib.request.urlopen(req, timeout=30) as response:
        data = json.loads(response.read().decode("utf-8", errors="replace"))
    return package_names_from_tree(data)


def _cache_path(settings: Settings) -> Path:
    return settings.tools_dir / "aqua" / "registry-packages.json"


def _read_cache(path: Path) -> tuple[str, ...]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ()
    if not isinstance(data, list):
        return ()
    return tuple(str(item) for item in data if str(item).strip())


def _write_cache(path: Path, names: tuple[str, ...]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(list(names), indent=2), encoding="utf-8")
    except OSError:
        pass
