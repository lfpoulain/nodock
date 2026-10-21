"""Path rules shared by the Files tab: the deployed code (current/) and the kept data (data/)."""

from __future__ import annotations

import os
from pathlib import Path

from nodock.services.paths import ensure_inside, normalize_relative_path
from nodock.services.persistence import kept_path_containing

TEXT_EDITOR_MAX_BYTES = 200 * 1024
DATA_USAGE_MAX_ENTRIES = 100_000


def normalize_file_root(value: str | None) -> str:
    """Files tab roots: "code" browses current/, "data" browses the kept data in data/."""
    return "data" if (value or "").strip() == "data" else "code"


def normalize_browser_path(value: str) -> str:
    return normalize_relative_path(value, allow_empty=True, error="Chemin refuse.")


def safe_browser_target(base: Path, file_root: str, rel_path: str, persistent_paths: tuple[str, ...]) -> Path:
    if normalize_file_root(file_root) == "data":
        return safe_data_target(base, rel_path)
    return safe_file_target(base, rel_path, persistent_paths)


def safe_file_target(current: Path, rel_path: str, persistent_paths: tuple[str, ...]) -> Path:
    """Resolve a path of current/; only kept paths may lead into data/ through their link."""
    rel_path = normalize_browser_path(rel_path)
    raw = current / rel_path if rel_path else current
    target = raw.resolve()
    try:
        ensure_inside(target, current)
        if raw.is_symlink() and not is_storage_relative_path(rel_path, persistent_paths):
            raise ValueError("Lien symbolique non gere par NoDock.")
        return target
    except ValueError:
        if not is_storage_relative_path(rel_path, persistent_paths):
            raise
        ensure_inside(target, current.parent / "data")
        return target


def safe_data_target(data_dir: Path, rel_path: str) -> Path:
    """Resolve a path of data/; links created by the app may not lead outside data/."""
    rel_path = normalize_browser_path(rel_path)
    target = (data_dir / rel_path if rel_path else data_dir).resolve()
    ensure_inside(target, data_dir)
    return target


def is_storage_relative_path(rel_path: str, persistent_paths: tuple[str, ...]) -> bool:
    return kept_path_containing(normalize_browser_path(rel_path), persistent_paths) is not None


def read_text_preview(path: Path, max_bytes: int = TEXT_EDITOR_MAX_BYTES) -> tuple[str | None, bool]:
    """Return (text, truncated); text is None for binary or non UTF-8 content."""
    with path.open("rb") as handle:
        raw = handle.read(max_bytes + 1)
    if b"\x00" in raw:
        return None, False
    try:
        content = raw[:max_bytes].decode("utf-8")
    except UnicodeDecodeError:
        return None, False
    return content, len(raw) > max_bytes or path.stat().st_size > max_bytes


def looks_binary(path: Path, max_bytes: int = TEXT_EDITOR_MAX_BYTES) -> bool:
    try:
        return read_text_preview(path, max_bytes)[0] is None
    except OSError:
        return True


def is_navigable_dir(path: Path) -> bool:
    try:
        return path.is_dir() and not path.is_symlink()
    except OSError:
        return False


def data_usage(data_dir: Path, max_entries: int = DATA_USAGE_MAX_ENTRIES) -> dict[str, int | bool]:
    """Size and file count of data/, without following links; stops after max_entries entries."""
    total = files = seen = 0
    pending = [data_dir]
    truncated = False
    while pending and not truncated:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    seen += 1
                    if seen > max_entries:
                        truncated = True
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            files += 1
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return {"bytes": total, "files": files, "truncated": truncated}
