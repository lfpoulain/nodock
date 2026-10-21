from __future__ import annotations

import re
import shutil
from pathlib import Path

from nodock.config import Settings

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,78}[a-z0-9]$")


def validate_slug(value: str) -> str:
    value = value.strip().lower()
    if not SLUG_RE.fullmatch(value):
        raise ValueError("Le nom doit contenir seulement lettres minuscules, chiffres et tirets.")
    return value


def app_root(settings: Settings, app_name: str) -> Path:
    name = validate_slug(app_name)
    root = (settings.apps_dir / name).resolve()
    ensure_inside(root, settings.apps_dir)
    return root


def ensure_inside(path: Path, parent: Path) -> None:
    resolved = path.resolve()
    parent_resolved = parent.resolve()
    if resolved != parent_resolved and parent_resolved not in resolved.parents:
        raise ValueError(f"Chemin hors du dossier autorise: {path}")


def normalize_relative_path(value: str, *, allow_empty: bool, error: str) -> str:
    """Return a clean POSIX path relative to an app folder, refusing escapes and Git internals."""
    raw = (value or "").strip().replace("\\", "/")
    if raw.startswith("/") or has_windows_drive(raw):
        raise ValueError(error)
    parts = [part for part in raw.split("/") if part not in {"", "."}]
    if (not parts and not allow_empty) or ".." in parts or ".git" in parts:
        raise ValueError(error)
    return "/".join(parts)


def has_windows_drive(value: str) -> bool:
    return len(value) >= 2 and value[0].isalpha() and value[1] == ":"


def remove_inside(path: Path, parent: Path) -> None:
    """Remove a file, a symlink (never its target) or a tree located inside parent; missing is fine."""
    if path.is_symlink():
        ensure_inside(path.parent, parent)
        path.unlink()
        return
    ensure_inside(path, parent)
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()
