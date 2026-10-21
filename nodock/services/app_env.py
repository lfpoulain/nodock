from __future__ import annotations

from pathlib import Path

from nodock.services.file_io import atomic_write_text
from nodock.services.app_config import AppConfig
from nodock.services.env_vars import parse_env_text, render_env_text
from nodock.services.paths import ensure_inside
from nodock.services.persistence import normalize_env_file


def env_file_name(config: AppConfig) -> str:
    return normalize_env_file(config.env_file or ".env")


def local_env_path(root: Path, config: AppConfig) -> Path:
    path = (root / env_file_name(config)).resolve()
    ensure_inside(path, root)
    return path


def runtime_env_path(current: Path, config: AppConfig) -> Path:
    path = current / env_file_name(config)
    ensure_inside(path.parent, current)
    return path


def write_runtime_env_text(current: Path, config: AppConfig, text: str) -> Path:
    path = runtime_env_path(current, config)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        path.unlink()
    if path.exists() and path.is_dir():
        raise ValueError(f"{config.env_file} doit pointer vers un fichier.")
    atomic_write_text(path, text)
    return path


def read_local_env_text(root: Path, config: AppConfig) -> str:
    path = local_env_path(root, config)
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")


def read_local_env_values(root: Path, config: AppConfig, *, errors: list[str] | None = None) -> dict[str, str]:
    """Read the prepared env. With ``errors``, damaged lines are reported there instead of raising."""

    text = read_local_env_text(root, config)
    if not text:
        return {}
    return parse_env_text(text, skip_reserved=True, errors=errors)


def write_local_env_values(root: Path, config: AppConfig, values: dict[str, str]) -> Path:
    path = local_env_path(root, config)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, render_env_text(values))
    return path


def write_local_env_text(root: Path, config: AppConfig, text: str) -> tuple[Path, dict[str, str]]:
    """Save user-typed KEY=value text; NoDock-owned keys such as PORT are rejected with an explanation."""

    values = parse_env_text(text)
    return write_local_env_values(root, config, values), values


def merge_local_env_values(root: Path, config: AppConfig, values: dict[str, str]) -> int:
    existing = read_local_env_values(root, config)
    imported = 0
    for key, value in sorted(values.items()):
        if key in existing:
            continue
        existing[key] = value
        imported += 1
    if imported or not local_env_path(root, config).exists():
        write_local_env_values(root, config, existing)
    return imported
