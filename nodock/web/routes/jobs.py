from __future__ import annotations
from pathlib import Path
from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from nodock.models import App, Job
from nodock.security import (
    redirect,
    require_csrf,
    require_login,
)
from nodock.services.jobs import JobRunner
from nodock.services.logs import tail_text

from nodock.web.context import WebContext, get_db
from nodock.web.routes.helpers import ACTIVE_JOB_STATUSES, ROLLED_BACK_MARKER

DEPLOY_KINDS = ("deploy",)
PM2_KINDS = ("pm2-start", "pm2-stop", "pm2-restart")


class JobRoutes(WebContext):
    async def jobs_page(
        self,
        request: Request,
        cleanup_status: str = "",
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ):
        jobs = list((await db.execute(select(Job).order_by(desc(Job.created_at)).limit(50))).scalars())
        app_rows = list((await db.execute(select(App))).scalars())
        job_apps = {item.id: item.name for item in app_rows}
        return self.templates.TemplateResponse(
            request,
            "jobs.html",
            self.page_context(request, jobs=jobs, job_apps=job_apps, cleanup_status=cleanup_status),
        )

    async def cleanup_jobs(self, request: Request, _: None = Depends(require_csrf)) -> RedirectResponse:
        runner: JobRunner = request.app.state.job_runner
        deleted = await runner.cleanup_finished_jobs()
        return redirect(f"/jobs?cleanup_status={deleted}")

    async def job_detail(
        self,
        request: Request,
        job_id: int,
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ):
        job = await db.get(Job, job_id)
        if job is None:
            raise HTTPException(status_code=404)
        related_app = await db.get(App, job.related_app_id) if job.related_app_id else None
        state = None
        if related_app is not None:
            await self.sync_pm2_apps(request.app.state.settings, db, [related_app])
            state = await self.app_state(request, db, related_app)
        log_text = tail_text(Path(job.log_path)) if job.log_path else ""
        started = job.started_at or job.created_at
        duration_s = None
        if job.started_at and job.finished_at:
            duration_s = max((job.finished_at - job.started_at).total_seconds(), 0.0)
        return self.templates.TemplateResponse(
            request,
            "job_detail.html",
            self.page_context(
                request,
                job=job,
                log_text=log_text,
                related_app=related_app,
                started_at=started,
                duration_s=duration_s,
                result=self.job_result(job, related_app, state),
            ),
        )

    def job_result(self, job: Job, related_app: App | None, state: dict[str, object] | None) -> dict[str, object]:
        """The banner of the job page: `tone` (info, success, error), `message`, `detail` and `actions`."""
        name = related_app.name if related_app else None
        back = {"label": "Retour a l'app", "href": f"/apps/{name}"} if name else None
        if job.status in ACTIVE_JOB_STATUSES:
            return {"tone": "info", "message": "En cours. Tu peux quitter cette page : la tache continue.", "actions": []}
        if job.status == "cancelled":
            return {"tone": "info", "message": "Tache annulee.", "actions": [back] if back else []}
        error = (job.error or "").strip()
        if job.status == "success":
            return self._job_success_result(job, state, name, back)
        actions: list[dict[str, object]] = []
        if job.kind in DEPLOY_KINDS and name:
            actions = [
                back,
                {"label": "Modifier la configuration", "href": f"/apps/{name}?tab=config&next=deploy"},
                {"label": "Modifier les variables", "href": f"/apps/{name}/env/edit?next=deploy"},
            ]
            if ROLLED_BACK_MARKER in error:
                message = "Deploy echoue — version precedente restauree."
            elif state is not None and state["is_draft"]:
                message = "Premier deploy echoue. Rien n'a ete demarre."
            else:
                message = "Deploy echoue."
            return {"tone": "error", "message": message, "detail": error, "actions": actions}
        if job.kind in PM2_KINDS and name:
            actions = [{"label": "Logs de l'app", "href": f"/apps/{name}/logs"}]
        elif back:
            actions = [back]
        return {"tone": "error", "message": error or "La tache a echoue.", "detail": "", "actions": actions}

    def _job_success_result(
        self, job: Job, state: dict[str, object] | None, name: str | None, back: dict[str, object] | None
    ) -> dict[str, object]:
        actions = [back] if back else []
        if job.kind in DEPLOY_KINDS:
            deployed = state["deployed"] if state else None
            commit = deployed["commit_short"] if deployed else None
            message = f"Deploy reussi : l'app tourne sur {commit}." if commit else "Deploy reussi."
            links = state["links"] if state else None
            open_url = (links["public_url"] or links["direct_url"]) if links else None
            if open_url:
                actions = [{"label": "Ouvrir l'app", "href": open_url, "external": True, "primary": True}, *actions]
            return {"tone": "success", "message": message, "actions": actions}
        if job.kind == "snapshot-restore":
            message = "Sauvegarde restauree. L'ancien prochain deploy est garde dans .nodock/pre-restore/."
            return {"tone": "success", "message": message, "actions": actions}
        return {"tone": "success", "message": "Tache terminee.", "actions": actions}

    async def job_log_raw(
        self,
        job_id: int,
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ) -> str:
        job = await db.get(Job, job_id)
        if job is None:
            raise HTTPException(status_code=404)
        if not job.log_path:
            return "Aucun log pour le moment."
        return tail_text(Path(job.log_path)) or "Aucun log pour le moment."

    async def api_job_detail(
        self, job_id: int, _: object = Depends(require_login), db: AsyncSession = Depends(get_db)
    ) -> dict[str, object]:
        job = await db.get(Job, job_id)
        if job is None:
            raise HTTPException(status_code=404)
        related_app = await db.get(App, job.related_app_id) if job.related_app_id else None
        return self.job_payload(job, related_app.name if related_app else None)

    async def api_jobs_active(
        self, request: Request, _: object = Depends(require_login), db: AsyncSession = Depends(get_db)
    ) -> dict[str, object]:
        """Queued and running tasks, for the sidebar. Also carries the app counts and the PM2 state of the sidebar."""
        rows = (
            await db.execute(
                select(Job.id, App.name)
                .outerjoin(App, App.id == Job.related_app_id)
                .where(Job.status.in_(ACTIVE_JOB_STATUSES))
                .order_by(Job.id)
            )
        ).all()
        by_app: dict[str, int] = {}
        for job_id, app_name in rows:
            if app_name:
                by_app.setdefault(app_name, job_id)
        apps = list((await db.execute(select(App))).scalars())
        await self.sync_pm2_apps(request.app.state.settings, db, apps)
        return {
            "count": len(rows),
            "by_app": by_app,
            "apps_total": len(apps),
            "apps_running": len([item for item in apps if getattr(item, "process_status", item.status) == "running"]),
            "pm2": dict(self._pm2_last),
        }


ROUTES = (
    ('/jobs', 'jobs_page', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/jobs/cleanup', 'cleanup_jobs', {'methods': ['POST']}),
    ('/jobs/{job_id}', 'job_detail', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/jobs/{job_id}/log', 'job_log_raw', {'methods': ['GET'], 'response_class': PlainTextResponse}),
    # Before /api/v1/jobs/{job_id}: "active" must not be read as a job id.
    ('/api/v1/jobs/active', 'api_jobs_active', {'methods': ['GET']}),
    ('/api/v1/jobs/{job_id}', 'api_job_detail', {'methods': ['GET']}),
)
