from __future__ import annotations
from pathlib import Path
from urllib.parse import quote_plus
from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from nodock.config import Settings
from nodock.models import App, Snapshot
from nodock.security import (
    redirect,
    require_csrf,
    require_login,
)
from nodock.services.app_processes import run_app_action
from nodock.services.apps import delete_app, remove_app_root
from nodock.services.jobs import JobRunner
from nodock.services.file_browser import data_usage
from nodock.services.file_io import run_file_operation
from nodock.services.paths import app_root, ensure_inside
from nodock.services.snapshots import SnapshotOptions, create_manual_snapshot, restore_snapshot, snapshot_archive_path

from nodock.web.context import WebContext, get_db


NEVER_DEPLOYED = "Cette app n'a jamais ete deployee : lance d'abord un deploy."
PROCESS_ACTION_TITLES = {
    "start": "Demarrage de {name}",
    "stop": "Arret de {name}",
    "restart": "Redemarrage de {name}",
}


def _never_deployed_redirect(name: str, tab: str = "") -> RedirectResponse:
    suffix = f"?tab={tab}&" if tab else "?"
    return redirect(f"/apps/{name}{suffix}error={quote_plus(NEVER_DEPLOYED)}")


class LifecycleRoutes(WebContext):
    async def start_app(
        self, request: Request, name: str, _: None = Depends(require_csrf), db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        return await self._enqueue_process_action(request, db, name, "start")

    async def stop_app(
        self, request: Request, name: str, _: None = Depends(require_csrf), db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        return await self._enqueue_process_action(request, db, name, "stop")

    async def restart_app(
        self, request: Request, name: str, _: None = Depends(require_csrf), db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        return await self._enqueue_process_action(request, db, name, "restart")

    async def _enqueue_process_action(
        self, request: Request, db: AsyncSession, name: str, action: str,
    ) -> RedirectResponse:
        """Queue a start/stop/restart of the deployed processes (never the prepared config)."""
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        if not app_row.pm2_name:
            # Nothing was ever deployed: there is no process to start, stop or restart.
            return _never_deployed_redirect(name)
        runner: JobRunner = request.app.state.job_runner
        action_settings: Settings = request.app.state.settings
        await runner.enqueue(
            kind=f"pm2-{action}",
            title=PROCESS_ACTION_TITLES[action].format(name=name),
            related_app_id=app_row.id,
            work=lambda _job_id, log_path: run_app_action(
                action_settings, self.session_factory, app_row.id, action, log_path
            ),
        )
        self.invalidate_pm2_cache()
        return redirect(f"/apps/{name}")

    async def create_app_snapshot(
        self,
        request: Request,
        name: str,
        _: None = Depends(require_csrf),
        snapshot_name: str = Form(""),
        description: str = Form(""),
        include_venv: str = Form(""),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)

        if not app_row.pm2_name:
            return redirect(f"/apps/{name}?tab=backups&error={quote_plus('Disponible apres le premier deploy.')}")
        runner: JobRunner = request.app.state.job_runner
        snapshot_settings: Settings = request.app.state.settings
        options = SnapshotOptions(include_venv=bool(include_venv))
        await runner.enqueue(
            kind="snapshot-create",
            title=f"Sauvegarde de {name}",
            related_app_id=app_row.id,
            work=lambda _job_id, log_path: create_manual_snapshot(
                settings=snapshot_settings,
                session_factory=self.session_factory,
                app_id=app_row.id,
                name=snapshot_name,
                description=description,
                options=options,
                log_path=log_path,
            ),
        )
        # The tab shows the running task and refreshes itself when the backup is done.
        return redirect(f"/apps/{name}?tab=backups")

    async def _cleanup_failed_new_app(
        self,
        action_settings: Settings,
        db: AsyncSession,
        app_id: int,
        app_path: Path,
    ) -> None:
        app_row = await db.get(App, app_id)
        if app_row is not None:
            await db.delete(app_row)
            await db.commit()
        try:
            ensure_inside(app_path, action_settings.apps_dir)
            if app_path.exists():
                remove_app_root(app_path, action_settings.apps_dir)
        except (OSError, ValueError):
            pass

    async def download_app_snapshot(
        self,
        request: Request,
        name: str,
        snapshot_id: int,
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ) -> FileResponse:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        snapshot = await db.get(Snapshot, snapshot_id)
        if snapshot is None or snapshot.app_id != app_row.id:
            raise HTTPException(status_code=404)
        try:
            archive = snapshot_archive_path(app_root(request.app.state.settings, app_row.name), snapshot.archive_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not archive.exists():
            raise HTTPException(status_code=404, detail="Archive introuvable sur disque")
        return FileResponse(archive, filename=archive.name, media_type="application/zip")

    async def restore_app_snapshot(
        self,
        request: Request,
        name: str,
        snapshot_id: int,
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        snapshot = await db.get(Snapshot, snapshot_id)
        if snapshot is None or snapshot.app_id != app_row.id:
            raise HTTPException(status_code=404)

        runner: JobRunner = request.app.state.job_runner
        restore_settings: Settings = request.app.state.settings
        # The mutation middleware already refused this request if a job was queued or running.
        job = await runner.enqueue(
            kind="snapshot-restore",
            title=f"Restauration de la sauvegarde {snapshot.name} de {name}",
            related_app_id=app_row.id,
            work=lambda _job_id, log_path: restore_snapshot(
                settings=restore_settings,
                session_factory=self.session_factory,
                app_id=app_row.id,
                snapshot_id=snapshot.id,
                log_path=log_path,
                runtime_coordinator=request.app.state.runtime_coordinator,
                port_allocator=request.app.state.port_allocator,
            ),
        )
        return redirect(f"/jobs/{job.id}")

    async def pin_app_snapshot(
        self,
        name: str,
        snapshot_id: int,
        _: None = Depends(require_csrf),
        pinned: str = Form("1"),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        snapshot = await db.get(Snapshot, snapshot_id)
        if snapshot is None or snapshot.app_id != app_row.id:
            raise HTTPException(status_code=404)
        snapshot.pinned = pinned == "1"
        await db.commit()
        return redirect(f"/apps/{name}?tab=backups")

    async def delete_app_snapshot(
        self,
        request: Request,
        name: str,
        snapshot_id: int,
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        snapshot = await db.get(Snapshot, snapshot_id)
        if snapshot is None or snapshot.app_id != app_row.id:
            raise HTTPException(status_code=404)
        try:
            archive = snapshot_archive_path(app_root(request.app.state.settings, app_row.name), snapshot.archive_path)
        except ValueError as exc:
            return redirect(f"/apps/{name}?tab=backups&error={quote_plus(str(exc))}")
        try:
            archive.unlink(missing_ok=True)
        except OSError as exc:
            return redirect(f"/apps/{name}?tab=backups&error={quote_plus(f'Suppression impossible : {exc}')}")
        await db.delete(snapshot)
        await db.commit()
        return redirect(f"/apps/{name}?tab=backups")

    async def delete_app_route(
        self,
        request: Request,
        name: str,
        _: None = Depends(require_csrf),
        confirm_name: str = Form(...),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        if confirm_name.strip() != app_row.name:
            message = "Le nom de confirmation ne correspond pas : rien n'a ete supprime."
            return redirect(f"/apps/{name}?tab=config&error={quote_plus(message)}#danger")

        app_row.status = "deleting"
        await db.commit()

        runner: JobRunner = request.app.state.job_runner
        await runner.cancel_queued_for_app(app_row.id)
        settings_for_job: Settings = request.app.state.settings
        job = await runner.enqueue(
            kind="app-delete",
            title=f"Suppression de {name}",
            related_app_id=app_row.id,
            work=lambda _job_id, log_path: delete_app(
                settings=settings_for_job,
                session_factory=self.session_factory,
                app_id=app_row.id,
                log_path=log_path,
            ),
        )
        return redirect(f"/jobs/{job.id}")

    async def _backups_tab_context(
        self, request: Request, db: AsyncSession, app_row: App, state: dict[str, object]
    ) -> dict[str, object]:
        """Sauvegardes tab: the app's backups and what a new one would contain. Keys are private to `_backups.html`."""
        snapshots = list(
            (
                await db.execute(
                    select(Snapshot).where(Snapshot.app_id == app_row.id).order_by(desc(Snapshot.created_at)).limit(50)
                )
            ).scalars()
        )
        root = state["root"]
        prepared = state["prepared_config"]
        deployed = state["deployed"]
        data_bytes = int((await run_file_operation(data_usage, root / "data"))["bytes"])
        runtime_type = (deployed["config"].runtime_type if deployed else None) or prepared.runtime_type
        if runtime_type == "auto":
            runtime_type = app_row.runtime_type
        nodock_config, _ = self._repo_nodock_config(root)
        if prepared.snapshot_include_venv is not None:
            include_venv = bool(prepared.snapshot_include_venv)
        else:
            include_venv = bool(nodock_config and nodock_config.snapshot_include_venv)
        return {
            "snapshots": snapshots,
            "total_bytes": sum(item.size_bytes or 0 for item in snapshots),
            "retention": request.app.state.settings.snapshot_predeploy_retention,
            "data_bytes": data_bytes,
            "deployed_commit": deployed["commit_hash"] if deployed else None,
            "is_python": runtime_type == "python",
            "include_venv": include_venv,
            "can_create": bool(deployed),
        }


ROUTES = (
    ('/apps/{name}/start', 'start_app', {'methods': ['POST']}),
    ('/apps/{name}/stop', 'stop_app', {'methods': ['POST']}),
    ('/apps/{name}/restart', 'restart_app', {'methods': ['POST']}),
    ('/apps/{name}/snapshots', 'create_app_snapshot', {'methods': ['POST']}),
    ('/apps/{name}/snapshots/{snapshot_id}/download', 'download_app_snapshot', {'methods': ['GET']}),
    ('/apps/{name}/snapshots/{snapshot_id}/restore', 'restore_app_snapshot', {'methods': ['POST']}),
    ('/apps/{name}/snapshots/{snapshot_id}/pin', 'pin_app_snapshot', {'methods': ['POST']}),
    ('/apps/{name}/snapshots/{snapshot_id}/delete', 'delete_app_snapshot', {'methods': ['POST']}),
    ('/apps/{name}/delete', 'delete_app_route', {'methods': ['POST']}),
)
