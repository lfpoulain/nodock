"""Shared variables: values kept once in NoDock and copied into an app's env when picked in its editor.

They are not references: changing a shared value later does not update apps that copied it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from nodock.config import Settings
from nodock.services.file_io import atomic_write_text
from nodock.services.env_vars import EnvParseError, is_reserved_env_key, validate_env_key

GLOBAL_ENV_FILENAME = "global-env.yml"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GlobalEnvEntry:
    key: str
    value: str = ""
    is_secret: bool = False


def global_env_path(settings: Settings) -> Path:
    return settings.config_dir / GLOBAL_ENV_FILENAME


def read_global_env(settings: Settings) -> tuple[GlobalEnvEntry, ...]:
    """Read shared variables; a hand-edited invalid entry is skipped so the settings page stays usable."""

    path = global_env_path(settings)
    if not path.exists():
        return ()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError, UnicodeDecodeError) as exc:
        logger.warning("%s illisible: %s", path, exc)
        return ()
    env = raw.get("env") if isinstance(raw, dict) else None
    if not isinstance(env, dict):
        return ()
    entries: list[GlobalEnvEntry] = []
    for key, value in env.items():
        raw_key = str(key).strip()
        if is_reserved_env_key(raw_key):
            continue
        try:
            clean_key = validate_env_key(raw_key)
        except EnvParseError as exc:
            logger.warning("%s: variable partagee ignoree: %s", path, exc)
            continue
        if isinstance(value, dict):
            entries.append(
                GlobalEnvEntry(key=clean_key, value=str(value.get("value") or ""), is_secret=bool(value.get("secret")))
            )
        else:
            entries.append(GlobalEnvEntry(key=clean_key, value=str(value or "")))
    return tuple(sorted(entries, key=lambda item: item.key))


def write_global_env(settings: Settings, pairs: list[tuple[str, str]]) -> None:
    """Replace the shared variables. Rows with neither key nor value are ignored; secret flags are kept."""

    previous_secret = {entry.key for entry in read_global_env(settings) if entry.is_secret}
    clean: dict[str, str] = {}
    for raw_key, value in pairs:
        if not raw_key.strip() and not value:
            continue
        key = validate_env_key(raw_key)
        if key in clean:
            raise EnvParseError(f"Variable partagee dupliquee: {key}.")
        clean[key] = value or ""

    path = global_env_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {
        "env": {
            key: {"value": value, **({"secret": True} if key in previous_secret else {})}
            for key, value in sorted(clean.items())
        }
    }
    atomic_write_text(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=False))


def global_env_choices(settings: Settings) -> list[dict[str, str]]:
    return [
        {"ref": f"global:{entry.key}", "label": f"Partagee - {entry.key}", "value": entry.value}
        for entry in read_global_env(settings)
    ]
