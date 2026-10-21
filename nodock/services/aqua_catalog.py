"""What the aqua registry and GitHub say about one package: description, commands and release tags.

Everything here is read-only and best effort. Registry details come from the `registry.yaml` of the
registry version that installs use (cached in memory and on disk); release tags come from the GitHub
releases API (cached in memory, with the same token helper as the other GitHub calls). A network failure
never raises to callers: they get nothing (or the last known tags) and a message.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from nodock.config import Settings
from nodock.services.aqua_tools import AQUA_REGISTRY_REF
from nodock.services.downloads import github_headers, read_url
from nodock.services.tool_config import TOOL_NAME_RE, TOOL_VERSION_RE

REGISTRY_RAW_URL = "https://raw.githubusercontent.com/aquaproj/aqua-registry/{ref}/pkgs/{name}/registry.yaml"
GITHUB_API_URL = "https://api.github.com/repos"
MAX_REGISTRY_FILE_BYTES = 512 * 1024
MAX_GITHUB_JSON_BYTES = 8 * 1024 * 1024  # releases carry their notes and assets: about 120 KB each
TAGS_CACHE_SECONDS = 15 * 60
TAGS_FAILURE_SECONDS = 60
TAGS_LIMIT = 20
INFO_FAILURE_SECONDS = 60
INFO_FETCH_TIMEOUT = 10
COMMAND_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+-]*$")

_info_cache: dict[str, PackageInfo] = {}
_info_failures: dict[str, float] = {}
_tags_cache: dict[str, tuple[float, tuple[str, ...]]] = {}
_tags_failures: dict[str, tuple[float, str]] = {}


@dataclass(frozen=True)
class PackageInfo:
    name: str
    description: str = ""
    commands: tuple[str, ...] = ()
    repo: str = ""  # owner/repo on GitHub
    version_prefix: str = ""

    def to_dict(self) -> dict[str, object]:
        return {"name": self.name, "description": self.description, "commands": list(self.commands), "repo": self.repo}


@dataclass(frozen=True)
class ReleaseTags:
    tags: tuple[str, ...] = ()
    error: str = ""
    stale: bool = False

    @property
    def latest(self) -> str | None:
        return self.tags[0] if self.tags else None


def reset_caches() -> None:
    """Forget everything remembered in memory (tests)."""
    _info_cache.clear()
    _info_failures.clear()
    _tags_cache.clear()
    _tags_failures.clear()


def valid_package_name(name: str) -> bool:
    return bool(TOOL_NAME_RE.fullmatch(name)) and ".." not in name.split("/")


def fallback_repo(name: str) -> str:
    """`owner/repo` of a package name (`NetApp/trident/tridentctl` lives in `NetApp/trident`)."""
    return "/".join(name.split("/")[:2])


def fallback_commands(name: str, repo: str = "") -> tuple[str, ...]:
    base = (repo or fallback_repo(name)).rsplit("/", 1)[-1]
    return (base,) if COMMAND_RE.fullmatch(base) else ()


def parse_package_info(name: str, text: str) -> PackageInfo:
    """Details of a package from its `registry.yaml` (empty details when the file is unusable)."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        data = None
    entries = data.get("packages") if isinstance(data, dict) else None
    entry: dict[str, Any] = next((item for item in entries or [] if isinstance(item, dict)), {})
    owner, repo_name = str(entry.get("repo_owner") or "").strip(), str(entry.get("repo_name") or "").strip()
    repo = f"{owner}/{repo_name}" if owner and repo_name else fallback_repo(name)
    commands: list[str] = []
    for item in entry.get("files") or []:
        command = str(item.get("name") or "").strip() if isinstance(item, dict) else ""
        if COMMAND_RE.fullmatch(command) and command not in commands:
            commands.append(command)
    return PackageInfo(
        name=name,
        description=" ".join(str(entry.get("description") or "").split())[:300],
        commands=tuple(commands) or fallback_commands(name, repo),
        repo=repo,
        version_prefix=str(entry.get("version_prefix") or "").strip(),
    )


def fallback_info(name: str) -> PackageInfo:
    """What is known of a package without the registry: its name gives the repository and the command."""
    return PackageInfo(name=name, commands=fallback_commands(name), repo=fallback_repo(name))


# ---------------------------------------------------------------------------------- registry details


def _info_path(settings: Settings, name: str) -> Path:
    return settings.tools_dir / "aqua" / "registry-info" / f"{name.replace('/', '__')}.json"


def cached_package_info(settings: Settings, name: str) -> PackageInfo | None:
    """Details already known (memory, then disk). Never touches the network."""
    if name in _info_cache:
        return _info_cache[name]
    if not valid_package_name(name):
        return None
    try:
        data = json.loads(_info_path(settings, name).read_text(encoding="utf-8"))
        info = PackageInfo(
            name=name,
            description=str(data.get("description") or ""),
            commands=tuple(str(item) for item in data.get("commands") or [] if COMMAND_RE.fullmatch(str(item))),
            repo=str(data.get("repo") or fallback_repo(name)),
            version_prefix=str(data.get("version_prefix") or ""),
        )
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    _info_cache[name] = info
    return info


def _fetch_package_info(name: str) -> PackageInfo:
    url = REGISTRY_RAW_URL.format(ref=AQUA_REGISTRY_REF, name=name)
    data = read_url(url, MAX_REGISTRY_FILE_BYTES, timeout=INFO_FETCH_TIMEOUT)
    return parse_package_info(name, data.decode("utf-8", errors="replace"))


def _store_info(settings: Settings, info: PackageInfo) -> None:
    _info_cache[info.name] = info
    path = _info_path(settings, info.name)
    payload = {**info.to_dict(), "version_prefix": info.version_prefix}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        pass


async def _load_one_info(settings: Settings, name: str) -> PackageInfo | None:
    known = cached_package_info(settings, name)
    if known is not None:
        return known
    if _info_failures.get(name, 0.0) > time.monotonic():
        return None
    try:
        info = await asyncio.to_thread(_fetch_package_info, name)
    except Exception:
        _info_failures[name] = time.monotonic() + INFO_FAILURE_SECONDS
        return None
    _store_info(settings, info)
    return info


async def load_package_infos(settings: Settings, names: list[str] | tuple[str, ...], *, limit: int = 20) -> dict[str, PackageInfo]:
    """Details of several packages, fetching the unknown ones in parallel. Missing ones are left out."""
    unique = [name for name in dict.fromkeys(names) if valid_package_name(name)][:limit]
    results = await asyncio.gather(*(_load_one_info(settings, name) for name in unique))
    return {name: info for name, info in zip(unique, results) if info is not None}


# ---------------------------------------------------------------------------------- release tags


def _github_json(path: str) -> Any:
    try:
        raw = read_url(f"{GITHUB_API_URL}/{path}", MAX_GITHUB_JSON_BYTES, headers=github_headers(), timeout=15)
    except urllib.error.HTTPError as exc:
        if exc.code in {403, 429}:
            raise RuntimeError(
                "Limite de requetes GitHub atteinte. Definis NODOCK_GITHUB_TOKEN sur le serveur, ou saisis la version."
            ) from exc
        if exc.code == 404:
            raise LookupError("Depot GitHub introuvable.") from exc
        raise RuntimeError(f"GitHub a repondu {exc.code}.") from exc
    except (OSError, TimeoutError) as exc:
        raise RuntimeError("GitHub est injoignable depuis le serveur.") from exc
    except RuntimeError as exc:  # read_url: answer over the size cap
        raise RuntimeError("Reponse GitHub trop volumineuse.") from exc
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise RuntimeError("Reponse GitHub illisible.") from exc


def _clean_tags(values: list[str], prefix: str, limit: int) -> tuple[str, ...]:
    tags: list[str] = []
    for tag in values:
        if not TOOL_VERSION_RE.fullmatch(tag) or (prefix and not tag.startswith(prefix)) or tag in tags:
            continue
        tags.append(tag)
    return tuple(tags[:limit])


def fetch_release_tags(repo: str, *, prefix: str = "", limit: int = TAGS_LIMIT) -> tuple[str, ...]:
    """Recent release tags of `owner/repo`, newest first (drafts and pre-releases skipped).

    Raises LookupError when the repository does not exist and RuntimeError with a user message otherwise.
    A repository without releases falls back to its Git tags.
    """
    releases = _github_json(f"{repo}/releases?per_page=20")
    tags = _clean_tags(
        [
            str(item.get("tag_name") or "")
            for item in releases if isinstance(item, dict) and not item.get("draft") and not item.get("prerelease")
        ] if isinstance(releases, list) else [],
        prefix,
        limit,
    )
    if tags:
        return tags
    listed = _github_json(f"{repo}/tags?per_page=50")
    return _clean_tags(
        [str(item.get("name") or "") for item in listed if isinstance(item, dict)] if isinstance(listed, list) else [],
        prefix,
        limit,
    )


async def recent_tags(settings: Settings, name: str, *, limit: int = TAGS_LIMIT) -> ReleaseTags:
    """Recent tags of a package, cached for a few minutes; the last known ones survive a GitHub outage."""
    if not valid_package_name(name):
        return ReleaseTags(error="Nom de package invalide.")
    now = time.monotonic()
    cached = _tags_cache.get(name)
    if cached and cached[0] > now:
        return ReleaseTags(tags=cached[1][:limit])
    failure = _tags_failures.get(name)
    if failure and failure[0] > now:
        return ReleaseTags(tags=cached[1][:limit] if cached else (), error=failure[1], stale=bool(cached))
    info = cached_package_info(settings, name) or fallback_info(name)
    try:
        tags = await asyncio.to_thread(fetch_release_tags, info.repo or fallback_repo(name), prefix=info.version_prefix)
        error = "" if tags else "Aucune release trouvee sur GitHub pour ce package."
    except LookupError:
        tags, error = (), f"Depot GitHub introuvable pour {name}."
    except Exception as exc:
        tags, error = (), str(exc) if isinstance(exc, RuntimeError) else "GitHub est injoignable depuis le serveur."
    if tags:
        _tags_cache[name] = (now + TAGS_CACHE_SECONDS, tags)
        _tags_failures.pop(name, None)
        return ReleaseTags(tags=tags[:limit])
    _tags_failures[name] = (now + TAGS_FAILURE_SECONDS, error)
    return ReleaseTags(tags=cached[1][:limit] if cached else (), error=error, stale=bool(cached))
