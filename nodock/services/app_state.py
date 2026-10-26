"""Read-only views of an app: what is deployed, and what the next deploy would change.

Vocabulary (SPEC): "Deploye" is `.nodock/deployed-state.json` + `current/`; "Prochain deploy" is the
prepared `nodock.yml` + env file. Nothing here writes to disk or talks to PM2.

Dashboards and API polls read these views for every app every few seconds, so results are cached
per app root and keyed on the deployed-state file's identity (inode, size, mtime, ctime) plus the
prepared values compared. A file changed within RACY_SECONDS is never cached (timestamps are coarse),
so any later rewrite changes the key.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from nodock.services.app_config import AppConfig, import_repo_model
from nodock.services.deployed_state import COMMIT_DETAIL_KEYS, deployed_state_path, load_deployed_state
from nodock.services.detection import python_command_with_port, with_static_start
from nodock.services.env_vars import is_reserved_env_key, read_env_example
from nodock.services.file_io import run_file_operation
from nodock.services.nodock_config import find_nodock_config, parse_nodock_config_text
from nodock.services.git_remote import git_env, normalize_branch
from nodock.services.run_mode import RUN_MODE_LABELS

AUTO = "auto"
NONE_COMMAND = "aucune"
NONE_LIST = "aucun"
_MISSING = object()
RACY_SECONDS = 2.0

# (field key, French label) in display order; values are compared on the normalized form below.
CONFIG_FIELDS: tuple[tuple[str, str], ...] = (
    ("source_url", "Depot Git"),
    ("source_branch", "Branche"),
    ("runtime_type", "Runtime"),
    ("runtime_version", "Version du runtime"),
    ("package_manager", "Gestionnaire de paquets"),
    ("install_command", "Commande d'installation"),
    ("build_command", "Commande de build"),
    ("migrate_command", "Commande de migration"),
    ("start_command", "Commande de demarrage"),
    ("start_processes", "Process supplementaires"),
    ("run_mode", "Type d'execution"),
    ("cron", "Planification"),
    ("port", "Port"),
    ("persistent_paths", "Fichiers conserves"),
    ("tool_packages", "Outils aqua"),
    ("system_tools", "Outils systeme"),
)
# Fields where an empty prepared value means "let NoDock decide" (resolved at deploy time).
AUTO_FIELDS = frozenset({"source_branch", "runtime_type", "runtime_version", "package_manager", "port"})


@dataclass(frozen=True)
class DeployedInfo:
    config: AppConfig
    env: dict[str, str]
    commit_hash: str | None = None
    commit_subject: str | None = None
    commit_author: str | None = None
    commit_date: str | None = None
    deployed_at: datetime | None = None
    trigger: str | None = None
    runtime_version: str | None = None
    # Prepared configuration as approved for that deploy (None for deploys made before it was recorded).
    source_config: AppConfig | None = None


@dataclass(frozen=True)
class PendingChanges:
    first_deploy: bool
    config_changes: list[tuple[str, str, str, str]] = field(default_factory=list)
    env_added: list[str] = field(default_factory=list)
    env_changed: list[str] = field(default_factory=list)
    env_removed: list[str] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        """True when a deploy would apply something new (always true before the first deploy)."""
        return self.first_deploy or bool(self.config_changes or self.env_added or self.env_changed or self.env_removed)


def deployed_info(root: Path) -> DeployedInfo | None:
    """Blocking (file read, maybe `git log`): async routes use `read_deployed_info` instead.

    The result is shared with other callers: treat it as read-only.
    """
    key = _state_key(root)
    cached = _DEPLOYED_CACHE.get(root)
    if key is not None and cached is not None and cached[0] == key:
        return cached[1]
    info, complete = _load_deployed_info(root)
    if key is not None and complete:
        _DEPLOYED_CACHE[root] = (key, info)
    else:
        _DEPLOYED_CACHE.pop(root, None)
    return info


async def read_deployed_info(root: Path) -> DeployedInfo | None:
    return await run_file_operation(deployed_info, root)


async def read_pending_changes(
    root: Path, prepared_config: AppConfig, prepared_env: Mapping[str, str], deployed: object = _MISSING,
) -> PendingChanges:
    return await run_file_operation(pending_changes, root, prepared_config, prepared_env, deployed)


def pending_changes(
    root: Path, prepared_config: AppConfig, prepared_env: Mapping[str, str], deployed: object = _MISSING,
) -> PendingChanges:
    """Compare "Prochain deploy" with "Deploye". Env changes list keys only, never values.

    `deployed` may pass an already loaded DeployedInfo (or None) to avoid reading the state twice.
    """
    info = deployed_info(root) if deployed is _MISSING else deployed
    cache_key = _pending_key(root, info, prepared_config, prepared_env)
    cached = _PENDING_CACHE.get(root)
    if cache_key is not None and cached is not None and cached[0] == cache_key:
        return cached[1]
    changes = _pending_changes(root, info, prepared_config, prepared_env)
    if cache_key is not None:
        _PENDING_CACHE[root] = (cache_key, changes)
    return changes


def _pending_changes(
    root: Path, info: object, prepared_config: AppConfig, prepared_env: Mapping[str, str],
) -> PendingChanges:
    prepared_values = _app_env(prepared_env)
    if not isinstance(info, DeployedInfo):
        return PendingChanges(first_deploy=True, env_added=sorted(prepared_values))
    deployed_values = _app_env(info.env)
    return PendingChanges(
        first_deploy=False,
        config_changes=_config_changes(root, info, prepared_config),
        env_added=sorted(set(prepared_values) - set(deployed_values)),
        env_changed=sorted(key for key in set(prepared_values) & set(deployed_values) if prepared_values[key] != deployed_values[key]),
        env_removed=sorted(set(deployed_values) - set(prepared_values)),
    )


def env_example_suggestions(source_dir: Path, prepared_env: Mapping[str, str]) -> dict[str, str]:
    """Keys of `source_dir/.env.example` missing from the prepared env, with their example values."""
    try:
        example = read_env_example(source_dir)
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    return {key: value for key, value in example.items() if key not in prepared_env and not is_reserved_env_key(key)}


def app_env_suggestions(root: Path, prepared_env: Mapping[str, str]) -> dict[str, str]:
    """Suggestions for an app: the deployed code's .env.example, then the one of the commit the
    latest deploy recap targets (it wins: that is the code the next deploy installs)."""
    sources = [root / "current"]
    plans = root / ".nodock" / "deploy-plans"
    checkouts = [path for path in plans.glob("*/source") if path.is_dir()] if plans.is_dir() else []
    if checkouts:
        sources.append(max(checkouts, key=lambda path: path.stat().st_mtime))
    suggestions: dict[str, str] = {}
    for source in sources:
        suggestions.update(env_example_suggestions(source, prepared_env))
    return suggestions


def _load_deployed_info(root: Path) -> tuple[DeployedInfo | None, bool]:
    """The deployed info, and False when a failed `git log` left it incomplete (not to be cached)."""
    state = load_deployed_state(root)
    if state is None:
        return None, True
    details = dict(state.commit) or _git_commit_details(root / "current", state.commit_hash)
    found = details or {}
    info = DeployedInfo(
        config=state.config,
        env=dict(state.env),
        commit_hash=state.commit_hash,
        commit_subject=found.get("subject"),
        commit_author=found.get("author"),
        commit_date=found.get("date"),
        deployed_at=state.deployed_at,
        trigger=state.trigger,
        runtime_version=state.runtime_version,
        source_config=state.source_config,
    )
    return info, details is not None


# Per app root: (cache key, value). Keys change whenever the files or values behind them change.
_DEPLOYED_CACHE: dict[Path, tuple[tuple[int, ...], DeployedInfo | None]] = {}
_PENDING_CACHE: dict[Path, tuple[tuple[object, ...], PendingChanges]] = {}


def _state_key(root: Path) -> tuple[int, ...] | None:
    """Identity of deployed-state.json, or None when it is missing or too recent to trust its mtime."""
    try:
        stat = os.stat(deployed_state_path(root))
    except (OSError, ValueError):
        return None
    # The change time also moves on in-place edits and cannot be set back like the mtime.
    if time.time() - max(stat.st_mtime, stat.st_ctime) < RACY_SECONDS:
        return None
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _pending_key(
    root: Path, info: object, prepared_config: AppConfig, prepared_env: Mapping[str, str],
) -> tuple[object, ...] | None:
    """Cache key of a comparison, or None when it must be recomputed.

    Only the shared DeployedInfo of the current deployed-state file is cacheable. Legacy states
    without the approved configuration also look inside current/, which no key covers.
    """
    if info is None:
        return None
    cached = _DEPLOYED_CACHE.get(root)
    if cached is None or cached[1] is not info or not isinstance(info, DeployedInfo) or info.source_config is None:
        return None
    try:
        return (cached[0], prepared_config, tuple(sorted(prepared_env.items())))
    except TypeError:
        return None


def _config_changes(root: Path, info: DeployedInfo, prepared: AppConfig) -> list[tuple[str, str, str, str]]:
    # Compare with the configuration approved at deploy time when known, so "auto" stays "auto".
    baseline = with_static_start(info.source_config or info.config)
    prepared = with_static_start(prepared)
    exact = info.source_config is not None
    changes: list[tuple[str, str, str, str]] = []
    for key, label in CONFIG_FIELDS:
        before = _field_value(baseline, key)
        after = _field_value(prepared, key)
        resolved = _field_value(info.config, key)
        if not exact:
            if key in AUTO_FIELDS and after == AUTO:
                continue
            if key == "start_command" and info.config.runtime_type == "python" and prepared.start_command:
                after = _field_value(
                    replace(prepared, start_command=python_command_with_port(root / "current", prepared.start_command)),
                    key,
                )
        if before == after:
            continue
        # An "auto" choice is shown with the value it resolved to: "auto (node)".
        shown = f"{before} ({resolved})" if before == AUTO and resolved != AUTO else before
        changes.append((key, label, shown, after))
    return changes


def repo_config_changes(prepared: AppConfig, checkout: Path, deployed_checkout: Path | None = None) -> list[str]:
    """Labels of the settings that the repository nodock.yml of `checkout` would change in `prepared`.

    The local nodock.yml stays the one deployed; this only warns. Empty when the repository has no nodock.yml,
    when it says the same as `prepared`, or when it is the same file as in `deployed_checkout`: what to keep
    from it was already decided. A file that cannot be read is reported as such.
    """
    path = find_nodock_config(checkout)
    if path is None:
        return []
    try:
        text = path.read_text(encoding="utf-8")
        previous = find_nodock_config(deployed_checkout) if deployed_checkout is not None else None
        if previous is not None and previous.name == path.name and previous.read_text(encoding="utf-8") == text:
            return []
        merged = import_repo_model(prepared, parse_nodock_config_text(path, text))
    except (OSError, UnicodeDecodeError, ValueError):
        return [f"{path.name} illisible"]
    return [label for key, label in CONFIG_FIELDS if _field_value(merged, key) != _field_value(prepared, key)]


def _field_value(config: AppConfig, key: str) -> str:
    value = getattr(config, key)
    if key == "source_branch":
        return normalize_branch(value) or AUTO
    if key == "runtime_type":
        return value or AUTO
    if key in {"runtime_version", "package_manager"}:
        return str(value).strip() if value else AUTO
    if key == "port":
        return str(value) if value else AUTO
    if key == "source_url":
        return (value or "").strip() or NONE_COMMAND
    if key.endswith("_command"):
        return (value or "").strip() or NONE_COMMAND
    if key == "run_mode":
        return RUN_MODE_LABELS.get(value, value)
    if key == "cron":
        return (value or "").strip() or NONE_COMMAND
    if key == "start_processes":
        return "; ".join(f"{process.name}: {process.command}" for process in value) or NONE_LIST
    if key == "persistent_paths":
        return ", ".join(sorted(value)) or NONE_LIST
    if key in {"tool_packages", "system_tools"}:
        return ", ".join(sorted(item.display_name for item in value)) or NONE_LIST
    return str(value)


def _app_env(values: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in values.items() if not is_reserved_env_key(key)}


def _git_commit_details(current: Path, commit: str | None) -> dict[str, str] | None:
    """Fallback for deploys recorded before commit details were stored in the deployed state.

    Empty when there is nothing to read, None when `git log` could not run (it may work next time).
    """
    if not commit or not (current / ".git").exists():
        return {}
    try:
        result = subprocess.run(
            ["git", "-C", str(current), "log", "-1", "--format=%s%x00%an%x00%cI", commit, "--"],
            capture_output=True, text=True, timeout=5, env=git_env(), stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    fields = result.stdout.strip().split("\0")
    if result.returncode != 0 or len(fields) != len(COMMIT_DETAIL_KEYS):
        return {}
    return dict(zip(COMMIT_DETAIL_KEYS, fields))

