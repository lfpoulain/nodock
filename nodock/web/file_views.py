"""Template contexts of the Files tab for both roots: deployed code (current/) and kept data (data/)."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote_plus

from fastapi.responses import RedirectResponse

from nodock.security import redirect
from nodock.services.file_browser import (
    data_usage,
    is_navigable_dir,
    normalize_browser_path,
    normalize_file_root,
    read_text_preview,
    safe_browser_target,
)
from nodock.services.nodock_config import CONFIG_FILENAMES
from nodock.services.persistence import kept_path_containing

HIDDEN_CODE_ENTRIES = {".git", "node_modules", ".venv", "venv", "__pycache__"}
ROOT_LABELS = {"code": "current", "data": "data"}


def _root_dir(current: Path, file_root: str) -> Path:
    return current.parent / "data" if file_root == "data" else current


def file_kind(rel_path: str, file_root: str, storage_paths: tuple[str, ...], env_file: str | None = None) -> str:
    """What a file is for the viewer: data, generated-env, repo-config, kept or code."""
    if normalize_file_root(file_root) == "data":
        return "data"
    if env_file and rel_path == env_file:
        return "generated-env"
    if rel_path in CONFIG_FILENAMES:
        return "repo-config"
    if kept_path_containing(rel_path, storage_paths) is not None:
        return "kept"
    return "code"


def read_only_kind(kind: str) -> bool:
    """Files that are never edited here: kept data (edit it through the app), generated env, repo nodock.yml."""
    return kind in {"data", "generated-env", "repo-config"}


def _kept_state(rel_path: str, item: Path, owner: str | None, data_dir: Path) -> str:
    """State of a code entry that is (or sits inside) a kept path, from the real link on disk."""
    if owner is None:
        return ""
    if owner != rel_path:
        return "child"
    try:
        linked = item.is_symlink() and Path(os.path.realpath(item)) == (data_dir / rel_path).resolve()
    except OSError:
        linked = False
    return "linked" if linked else "pending"


def _file_browser_context(
    app_name: str,
    current: Path,
    file_path: str,
    view_file: str,
    storage_paths: tuple[str, ...],
    *,
    file_root: str = "code",
    env_file: str | None = None,
) -> tuple[dict[str, object], str | None]:
    file_root = normalize_file_root(file_root)
    label = ROOT_LABELS[file_root]
    base = _root_dir(current, file_root)
    empty_context = {
        "ready": False,
        "root": file_root,
        "current_path": "",
        "current_label": f"{label}/",
        "parent_path": None,
        "parent_href": "",
        "breadcrumbs": [],
        "entries": [],
        "usage": None,
    }
    if not base.is_dir():
        # Nothing deployed yet (or an empty data/): the tab explains it in the explorer, it is not an error.
        return empty_context, None

    error = None
    try:
        rel_dir = normalize_browser_path(file_path)
        directory = safe_browser_target(base, file_root, rel_dir, storage_paths)
        if not directory.is_dir():
            raise ValueError("Chemin introuvable ou non navigable.")
    except ValueError as exc:
        rel_dir = ""
        directory = base.resolve()
        error = str(exc)
    try:
        children = sorted(directory.iterdir(), key=lambda path: (not is_navigable_dir(path), path.name.lower()))
    except OSError as exc:
        children = []
        error = error or f"Dossier illisible: {exc.strerror or exc}"

    try:
        selected_file = normalize_browser_path(view_file) if view_file else ""
    except ValueError:
        selected_file = ""
    storage_set = set(storage_paths)
    data_dir = base if file_root == "data" else base.parent / "data"
    entries = []
    for item in children:
        if file_root == "code" and item.name in HIDDEN_CODE_ENTRIES:
            continue
        rel_path = f"{rel_dir}/{item.name}" if rel_dir else item.name
        try:
            is_symlink = item.is_symlink()
        except OSError:
            continue
        try:
            target = safe_browser_target(base, file_root, rel_path, storage_paths)
            is_dir = target.is_dir()
            is_file = target.is_file()
            size = target.stat().st_size
        except (OSError, ValueError):
            if file_root == "code" and is_symlink and rel_path in storage_set:
                # A kept file that the app has not created yet: the link exists, its target does not.
                is_dir, is_file, size = False, False, 0
            else:
                continue
        owner = kept_path_containing(rel_path, storage_paths)
        entries.append(
            {
                "name": item.name,
                "path": rel_path,
                "href": _files_href(app_name, rel_path=rel_path, file_root=file_root) if is_dir else "",
                "view_href": (
                    _files_href(app_name, rel_path=rel_dir, view_file=rel_path, file_root=file_root) if is_file else ""
                ),
                "is_viewed": rel_path == selected_file,
                "is_dir": is_dir,
                "is_file": is_file or (not is_dir and is_symlink),
                "is_symlink": is_symlink,
                "size": size,
                "storage": rel_path in storage_set,
                "storage_child": owner is not None and rel_path not in storage_set,
                # Code root: "linked" (real link into data/), "pending" (configured, not linked yet), "child".
                "kept": _kept_state(rel_path, item, owner, data_dir) if file_root == "code" else "",
                # Data root: the kept path that links to this entry; empty for a copy nothing links to.
                "linked_to": (owner or "") if file_root == "data" else "",
                # Generated env and repo nodock.yml are rewritten by each deploy: never offer to keep them.
                "kind": file_kind(rel_path, file_root, storage_paths, env_file),
            }
        )

    breadcrumbs = [{"label": label, "path": "", "href": _files_href(app_name, file_root=file_root)}]
    parts = rel_dir.split("/") if rel_dir else []
    for index, part in enumerate(parts):
        crumb_path = "/".join(parts[: index + 1])
        breadcrumbs.append(
            {"label": part, "path": crumb_path, "href": _files_href(app_name, rel_path=crumb_path, file_root=file_root)}
        )
    parent_path = _parent_browser_path(rel_dir) if rel_dir else None

    return (
        {
            **empty_context,
            "ready": True,
            "current_path": rel_dir,
            "current_label": f"{label}/{rel_dir}" if rel_dir else f"{label}/",
            "parent_path": parent_path,
            "parent_href": (
                _files_href(app_name, rel_path=parent_path, file_root=file_root) if parent_path is not None else ""
            ),
            "breadcrumbs": breadcrumbs,
            "entries": entries,
            "usage": data_usage(base) if file_root == "data" else None,
        },
        error,
    )


def _file_viewer_context(
    current: Path,
    view_file: str,
    storage_paths: tuple[str, ...],
    *,
    file_root: str = "code",
    env_file: str | None = None,
) -> tuple[dict[str, object], str | None]:
    file_root = normalize_file_root(file_root)
    empty_context = {
        "ready": False,
        "root": file_root,
        "path": "",
        "size": 0,
        "content": "",
        "truncated": False,
        "binary": False,
        "editable": False,
        "kind": "",
        "readonly": True,
    }
    if not view_file:
        return empty_context, None
    base = _root_dir(current, file_root)
    if not base.is_dir():
        return empty_context, f"Le dossier {ROOT_LABELS[file_root]}/ n'existe pas encore."
    try:
        rel_path = normalize_browser_path(view_file)
        target = safe_browser_target(base, file_root, rel_path, storage_paths)
        if not target.is_file():
            raise ValueError("Fichier introuvable ou non lisible.")
        size = target.stat().st_size
        content, truncated = read_text_preview(target)
    except (OSError, ValueError) as exc:
        return empty_context, str(exc)
    kind = file_kind(rel_path, file_root, storage_paths, env_file)
    base_context = {**empty_context, "ready": True, "path": rel_path, "size": size, "kind": kind}
    if content is None:
        return {**base_context, "binary": True}, None
    return (
        {
            **base_context,
            "content": content,
            "truncated": truncated,
            "editable": not truncated,
            "readonly": read_only_kind(kind),
        },
        None,
    )


def _parent_browser_path(rel_path: str) -> str:
    return "/".join(rel_path.split("/")[:-1])


def _app_files_redirect(
    name: str,
    *,
    rel_path: str = "",
    view_file: str = "",
    edit_file: str = "",
    status: str = "",
    error: str = "",
    file_root: str = "code",
    kept_path: str = "",
) -> RedirectResponse:
    return redirect(
        _files_href(
            name, rel_path=rel_path, view_file=view_file, edit_file=edit_file, status=status, error=error,
            file_root=file_root, kept_path=kept_path,
        )
    )


def _files_href(
    name: str,
    *,
    rel_path: str = "",
    view_file: str = "",
    edit_file: str = "",
    status: str = "",
    error: str = "",
    file_root: str = "code",
    kept_path: str = "",
) -> str:
    query = "tab=files"
    if normalize_file_root(file_root) == "data":
        query += "&root=data"
    for key, value in (("file_path", rel_path), ("view_file", view_file), ("edit_file", edit_file)):
        if not value:
            continue
        try:
            query += f"&{key}={quote_plus(normalize_browser_path(value))}"
        except ValueError:
            pass
    if status:
        query += f"&files_status={quote_plus(status)}"
    if kept_path:
        query += f"&files_path={quote_plus(kept_path)}"
    if error:
        query += f"&files_error={quote_plus(error)}"
    return f"/apps/{name}?{query}"
