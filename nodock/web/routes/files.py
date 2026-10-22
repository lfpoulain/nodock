from __future__ import annotations

import os
from pathlib import Path

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nodock.config import Settings
from nodock.models import App
from nodock.security import require_csrf
from nodock.services.app_config import AppConfig, read_app_config
from nodock.services.app_env import env_file_name
from nodock.services.file_browser import (
    TEXT_EDITOR_MAX_BYTES,
    data_usage,
    looks_binary,
    normalize_browser_path,
    normalize_file_root,
    safe_data_target,
    safe_file_target,
)
from nodock.services.file_io import run_file_operation
from nodock.services.jobs import JobRunner
from nodock.services.kept_paths import (
    app_kept_paths,
    check_keep_path,
    check_release_path,
    keep_app_path,
    normalize_kind,
    release_app_path,
)
from nodock.services.paths import app_root
from nodock.services.persistence import kept_path_containing, repair_persistent_paths
from nodock.web.context import WebContext, get_db
from nodock.web.file_views import (
    _app_files_redirect,
    _file_browser_context,
    _file_viewer_context,
    _files_href,
    _parent_browser_path,
    file_kind,
    read_only_kind,
)
from nodock.web.labels import filesize

KEPT_PATH_JOBS = {"kept-path-add", "kept-path-remove"}
READ_ONLY_MESSAGE = "Ce fichier est en lecture seule ici."


def _file_root_value(query_or_form) -> str:
    """The Files root from `root` (new name) or `file_root` (old name)."""
    return normalize_file_root(query_or_form.get("root") or query_or_form.get("file_root") or "")


def _env_file_rel(config: AppConfig) -> str | None:
    """The generated env file as a path of current/ (the viewer shows it read-only)."""
    try:
        return env_file_name(config)
    except ValueError:
        return None


def _guess_kind(current: Path, rel_path: str) -> str:
    """"dir" or "file" for a kept path proposed by the repository, to keep it before it exists."""
    target = current / rel_path
    if target.is_dir():
        return "dir"
    if target.exists():
        return "file"
    return "file" if Path(rel_path).suffix else "dir"


def _path_size(path: Path) -> int | None:
    try:
        if path.is_dir():
            return int(data_usage(path)["bytes"])
        return path.stat().st_size if path.exists() else None
    except OSError:
        return None


def _kept_rows(root: Path, kept: tuple[str, ...], repo_paths: tuple[str, ...]) -> list[dict]:
    current = root / "current"
    data_dir = root / "data"
    rows: list[dict] = []
    for path in kept:
        link = current / path
        try:
            linked = link.is_symlink() and Path(os.path.realpath(link)) == (data_dir / path).resolve()
        except OSError:
            linked = False
        data_path = data_dir / path
        rows.append(
            {
                "path": path,
                "is_dir": data_path.is_dir() or (not data_path.exists() and link.is_dir()),
                "size": _path_size(data_path),
                "state": "linked" if linked else "pending",
                "kind": "",
            }
        )
    for path in repo_paths:
        if kept_path_containing(path, kept) is None:
            kind = _guess_kind(current, path)
            rows.append({"path": path, "is_dir": kind == "dir", "size": None, "state": "proposed", "kind": kind})
    return rows


class FileRoutes(WebContext):
    async def add_app_storage_path(
        self,
        request: Request,
        name: str,
        path: str = Form(...),
        kind: str = Form(""),
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        """Conserver: applied immediately by a job (stop, move into data/ + link, record, restart)."""
        return await self._enqueue_kept_path_job(request, db, name, path, keep=True, kind=kind)

    async def remove_app_storage_path(
        self,
        request: Request,
        name: str,
        path: str = Form(...),
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        """Retirer: copy the data back into current/, forget the path; data/ keeps its copy."""
        return await self._enqueue_kept_path_job(request, db, name, path, keep=False)

    async def _enqueue_kept_path_job(
        self, request: Request, db: AsyncSession, name: str, path: str, *, keep: bool, kind: str = ""
    ) -> RedirectResponse:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        settings: Settings = request.app.state.settings
        root = app_root(settings, app_row.name)
        try:
            clean_kind = normalize_kind(kind) if keep else None
            kept = app_kept_paths(root, read_app_config(root, app_row))
            rel_path = (
                check_keep_path(root / "current", path, kept, clean_kind) if keep else check_release_path(path, kept)
            )
        except ValueError as exc:
            return _app_files_redirect(name, rel_path=_parent_browser_path(str(path)), error=str(exc))
        runner: JobRunner = request.app.state.job_runner
        action = keep_app_path if keep else release_app_path
        extra = {"kind": clean_kind} if keep else {}
        await runner.enqueue(
            kind="kept-path-add" if keep else "kept-path-remove",
            title=f"{'Conserver' if keep else 'Retirer'} {rel_path} ({name})",
            related_app_id=app_row.id,
            work=lambda _job_id, log_path: action(
                settings=settings,
                session_factory=self.session_factory,
                app_id=app_row.id,
                rel_path=rel_path,
                log_path=log_path,
                **extra,
            ),
        )
        self.invalidate_pm2_cache()
        # The job runs right after this request: the Files tab reports the outcome from the real state on disk.
        return _app_files_redirect(
            name,
            rel_path=_parent_browser_path(rel_path),
            status="storage-added" if keep else "storage-removed",
            kept_path=rel_path,
        )

    async def edit_app_text_file(
        self,
        request: Request,
        name: str,
        path: str = Form(...),
        content: str = Form(""),
        file_root: str = Form(""),
        root: str = Form(""),
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        files_root = normalize_file_root(root or file_root)
        app_dir = app_root(request.app.state.settings, app_row.name)
        current = app_dir / "current"
        try:
            rel_path = normalize_browser_path(path)
            if files_root == "data":
                raise ValueError("Les donnees conservees sont en lecture seule ici : modifie le fichier depuis l'app.")
            if len(content.encode("utf-8")) > TEXT_EDITOR_MAX_BYTES:
                raise ValueError("Fichier trop volumineux pour l'editeur leger.")
            prepared = read_app_config(app_dir, app_row)
            kept = app_kept_paths(app_dir, prepared)
            if read_only_kind(file_kind(rel_path, files_root, kept, _env_file_rel(prepared))):
                raise ValueError(READ_ONLY_MESSAGE)
            target = safe_data_target(app_dir / "data", rel_path) if files_root == "data" else safe_file_target(
                current, rel_path, kept
            )
            if not target.is_file():
                raise ValueError("Fichier introuvable ou non editable.")
            if looks_binary(target):
                raise ValueError("Fichier binaire ou non UTF-8, edition refusee.")
            target.write_text(content, encoding="utf-8")
            # A kept file replaced by a real file is synced back to data/ and linked again. Files inside a kept
            # folder were written through its link, so data/ already holds them.
            if rel_path in kept:
                repair_persistent_paths(app_dir, current, (rel_path,), None)
        except (OSError, ValueError) as exc:
            return _app_files_redirect(
                name, rel_path=_parent_browser_path(path), view_file=path, edit_file=path, error=str(exc),
                file_root=files_root,
            )
        return _app_files_redirect(
            name, rel_path=_parent_browser_path(rel_path), view_file=rel_path, status="file-saved", file_root=files_root
        )

    def _files_status_notice(
        self, status: str, kept_path: str, kept: tuple[str, ...], state: dict[str, object]
    ) -> tuple[str, str, str]:
        """(success message, info message, error message) of the last Files action, from the real state."""
        job = state.get("active_job")
        running = isinstance(job, dict) and job.get("kind") in KEPT_PATH_JOBS
        if status == "file-saved":
            return "Fichier enregistre. Redemarre l'app pour qu'elle le relise.", "", ""
        if status == "storage-added" and kept_path:
            if kept_path_containing(kept_path, kept) == kept_path:
                return f"{kept_path} conserve. Applique immediatement.", "", ""
            if running:
                return "", f"Conservation de {kept_path} en cours : l'app est arretee quelques secondes.", ""
            return "", "", f"La conservation de {kept_path} n'a pas abouti : ouvre la tache pour voir pourquoi."
        if status == "storage-removed" and kept_path:
            if kept_path_containing(kept_path, kept) != kept_path:
                return (
                    f"{kept_path} retire des fichiers conserves. Applique immediatement. Une copie reste dans data/.",
                    "",
                    "",
                )
            if running:
                return "", f"Retrait de {kept_path} en cours : l'app est arretee quelques secondes.", ""
            return "", "", f"Le retrait de {kept_path} n'a pas abouti : ouvre la tache pour voir pourquoi."
        return "", "", ""

    async def _files_tab_context(
        self, request: Request, db: AsyncSession, app_row: App, state: dict[str, object]
    ) -> dict[str, object]:
        """Fichiers tab: two roots, explorer, viewer and the merged kept paths. Keys are private to `_files.html`."""
        query = request.query_params
        root: Path = state["root"]
        prepared = state["prepared_config"]
        current = root / "current"
        files_root = _file_root_value(query)
        file_path = query.get("file_path", "")
        view_file = query.get("view_file", "")
        edit_file = query.get("edit_file", "")
        files_error = query.get("files_error", "")
        try:
            kept = app_kept_paths(root, prepared)
        except (OSError, ValueError, KeyError, TypeError):
            kept = prepared.persistent_paths  # a damaged deployed state must not break the page
        nodock_config, _ = self._repo_nodock_config(root)
        if edit_file and not view_file:
            view_file = edit_file
        effective_file_path = file_path or _parent_browser_path(view_file) if view_file else file_path
        file_browser, browser_error = await run_file_operation(
            _file_browser_context, app_row.name, current, effective_file_path, view_file, kept, file_root=files_root,
            env_file=_env_file_rel(prepared),
        )
        file_viewer, viewer_error = await run_file_operation(
            _file_viewer_context, current, view_file, kept, file_root=files_root, env_file=_env_file_rel(prepared)
        )
        try:
            normalized_edit_file = normalize_browser_path(edit_file) if edit_file else ""
            normalized_view_file = normalize_browser_path(view_file) if view_file else ""
        except ValueError as exc:
            normalized_edit_file = ""
            normalized_view_file = ""
            files_error = files_error or str(exc)
        file_viewer["edit_mode"] = (
            bool(normalized_edit_file)
            and normalized_edit_file == normalized_view_file
            and bool(file_viewer.get("ready"))
            and bool(file_viewer.get("editable"))
            and not bool(file_viewer.get("readonly"))
            and not bool(file_viewer.get("binary"))
        )
        if file_viewer.get("ready"):
            viewer_path = str(file_viewer.get("path") or "")
            file_viewer["view_href"] = _files_href(
                app_row.name, rel_path=effective_file_path, view_file=viewer_path, file_root=files_root
            )
            file_viewer["edit_href"] = _files_href(
                app_row.name, rel_path=effective_file_path, view_file=viewer_path, edit_file=viewer_path,
                file_root=files_root,
            )
        files_error = files_error or browser_error or viewer_error or ""
        usage = file_browser.get("usage") if files_root == "data" else None
        usage = usage or await run_file_operation(data_usage, root / "data")
        data_bytes = int(usage["bytes"])
        kept_rows = await run_file_operation(
            _kept_rows, root, kept, nodock_config.persistent_paths if nodock_config else ()
        )
        deployed = state.get("deployed")
        success, info, error = self._files_status_notice(
            query.get("files_status", ""),
            query.get("files_path", ""),
            kept,
            state,
        )
        data_label = f"Donnees conservees (data/) - {filesize(data_bytes)}"
        return {
            "root": files_root,
            "root_links": [
                {"key": "code", "label": "Dossier de l'app (current/)", "href": _files_href(app_row.name),
                 "active": files_root == "code"},
                {"key": "data", "label": data_label, "href": _files_href(app_row.name, file_root="data"),
                 "active": files_root == "data"},
            ],
            "files_message": success,
            "files_info": info,
            "files_error": files_error or error,
            "files_job_id": state["active_job"]["id"] if state.get("active_job") else None,
            "file_browser": file_browser,
            "file_viewer": file_viewer,
            "kept_rows": kept_rows,
            "kept_count": len([row for row in kept_rows if row["state"] != "proposed"]),
            "deployed_commit": deployed["commit_short"] if isinstance(deployed, dict) else None,
            "can_restart": bool(deployed) and state.get("display_status") not in {"deploying", "deleting"},
            "saved_file": query.get("files_status", "") == "file-saved",
        }


ROUTES = (
    ('/apps/{name}/files/storage-paths', 'add_app_storage_path', {'methods': ['POST']}),
    ('/apps/{name}/files/storage-paths/remove', 'remove_app_storage_path', {'methods': ['POST']}),
    ('/apps/{name}/files/edit', 'edit_app_text_file', {'methods': ['POST']}),
)
