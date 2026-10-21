from __future__ import annotations
from pathlib import Path
from urllib.parse import quote_plus

from fastapi import Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import desc, select, or_
from sqlalchemy.ext.asyncio import AsyncSession
from nodock.config import Settings
from nodock.models import App, Job
from nodock.security import (
    redirect,
    require_csrf,
    require_login,
)
from nodock.services.app_config import AppConfig, AppConfigError, read_app_config
from nodock.services.app_state import read_deployed_info
from nodock.services.jobs import JobRunner
from nodock.services.paths import app_root
from nodock.services.runtimes import (
    install_python_version,
    normalize_python_version,
    scan_python_versions,
    set_default_python_version,
)

from nodock.web.context import WebContext, get_db
from nodock.services.node_runtimes import (
    install_node_version, normalize_node_version, scan_node_versions, set_default_node_version,
)

INSTALL_JOB_KINDS = {"python": "python-install", "node": "node-install"}
ACTIVE_JOB_STATUSES = ("queued", "running")


def _back(*, message: str | None = None, error: str | None = None):
    """Back to the page with a banner: a failed action never ends on a raw JSON error page."""
    if error:
        return redirect(f"/settings/runtimes?error={quote_plus(error)}")
    return redirect(f"/settings/runtimes?message={quote_plus(message)}" if message else "/settings/runtimes")


def _resolve_installed(installed, wanted: str | None):
    """The installed version a configured value ("", "24" or "3.12.7") resolves to, and whether it came from Auto."""
    if not wanted:
        default = next((item for item in installed if item.is_default), installed[0] if installed else None)
        return (default.version if default else None), True
    for item in installed:
        if item.version == wanted or item.version.startswith(f"{wanted}."):
            return item.version, False
    return None, False


class RuntimeRoutes(WebContext):
    async def _runtime_usage(self, db: AsyncSession, versions, node_versions) -> dict[str, list[dict[str, object]]]:
        """Which apps use each installed version ("kind:version"), from Deploye and from Prochain deploy."""
        installed = {"python": versions, "node": node_versions}
        usage: dict[str, dict[str, dict[str, object]]] = {}

        def record(app_name: str, config: AppConfig | None, resolved: str | None, concrete_type: str, *, now: bool) -> None:
            if config is None:
                return
            runtime_type = config.runtime_type if config.runtime_type != "auto" else concrete_type
            if runtime_type not in {"python", "static", "node"}:
                return
            kind = "node" if runtime_type == "node" else "python"
            wanted = resolved if resolved is not None else config.runtime_version
            version, auto = _resolve_installed(installed[kind], wanted)
            if version is None:
                return
            entry = usage.setdefault(f"{kind}:{version}", {}).setdefault(
                app_name, {"name": app_name, "auto": auto, "now": False, "next": False}
            )
            entry["now" if now else "next"] = True
            entry["auto"] = bool(entry["auto"]) and auto

        for app in (await db.execute(select(App).order_by(App.name))).scalars():
            root = app_root(self.settings, app.name)
            try:
                deployed = await read_deployed_info(root)
            except (OSError, ValueError):
                deployed = None
            try:
                prepared = read_app_config(root, app)
            except (AppConfigError, OSError, ValueError):
                prepared = None
            concrete_type = deployed.config.runtime_type if deployed else ""
            if deployed:
                wanted = deployed.runtime_version or deployed.config.runtime_version
                record(app.name, deployed.config, wanted, concrete_type, now=True)
            record(app.name, prepared, None, concrete_type, now=False)
        return {key: sorted(entries.values(), key=lambda item: str(item["name"])) for key, entries in usage.items()}

    async def runtimes_page(
        self,
        request: Request,
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ):
        versions = await self._installed_python_versions(db)
        node_versions = await self._installed_node_versions(db)
        jobs = list(
            (
                await db.execute(select(Job).where(or_(Job.kind.like("python%"), Job.kind.like("node%"))).order_by(desc(Job.created_at)).limit(10))
            ).scalars()
        )
        active = (
            await db.execute(select(Job).where(Job.kind.in_(INSTALL_JOB_KINDS.values()), Job.status.in_(ACTIVE_JOB_STATUSES)))
        ).scalars()
        install_jobs: dict[str, list[dict[str, object]]] = {"python": [], "node": []}
        for job in active:
            kind = "node" if job.kind.startswith("node") else "python"
            install_jobs[kind].append({"id": job.id, "version": job.title.rsplit(" ", 1)[-1]})
        return self.templates.TemplateResponse(
            request,
            "runtimes.html",
            self.page_context(
                request,
                versions=versions,
                node_versions=node_versions,
                jobs=jobs,
                usage=await self._runtime_usage(db, versions, node_versions),
                install_jobs=install_jobs,
            ),
        )

    async def scan_python(
        self,
        request: Request,
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        async with request.app.state.runtime_coordinator.lock:
            await scan_python_versions(request.app.state.settings, db)
        return _back(message="Dossier des versions Python relu.")

    async def scan_node(self, request: Request, _: None = Depends(require_csrf), db: AsyncSession = Depends(get_db)):
        async with self.app.state.runtime_coordinator.lock:
            await scan_node_versions(self.settings, db)
        return _back(message="Dossier des versions Node relu.")

    async def install_node(self, request: Request, _: None = Depends(require_csrf), version: str = Form(...)):
        try:
            clean = normalize_node_version(version, exact=True)
        except ValueError as exc:
            return _back(error=str(exc))
        await request.app.state.job_runner.enqueue(
            kind="node-install", title=f"Installation Node {clean}", related_app_id=None,
            work=lambda _job_id, log_path: self._install_node_job(clean, log_path),
        )
        return _back(message=f"Installation de Node {clean} lancee.")

    async def _install_node_job(self, version: str, log_path: Path) -> None:
        # The download runs outside the runtime lock: pages and deploys stay responsive.
        await install_node_version(self.settings, version, log_path)
        async with self.app.state.runtime_coordinator.lock, self.session_factory() as db:
            await scan_node_versions(self.settings, db)

    async def set_default_node_runtime(self, version_id: int, _: None = Depends(require_csrf), db: AsyncSession = Depends(get_db)):
        try:
            async with self.app.state.runtime_coordinator.lock:
                await set_default_node_version(db, version_id)
        except RuntimeError as exc:
            return _back(error=str(exc))
        return _back(message="Version Node par defaut modifiee.")

    async def delete_node_runtime(self, version_id: int, _: None = Depends(require_csrf), db: AsyncSession = Depends(get_db)):
        try:
            await self.app.state.runtime_coordinator.delete_node(db, version_id)
        except (LookupError, ValueError) as exc:
            return _back(error=str(exc))
        except OSError:
            return _back(error="Suppression de la version Node impossible.")
        return _back(message="Version Node supprimee.")

    async def install_python(
        self,
        request: Request,
        _: None = Depends(require_csrf),
        version: str = Form(...),
    ) -> RedirectResponse:
        try:
            clean_version = normalize_python_version(version)
        except ValueError as exc:
            return _back(error=str(exc))
        runner: JobRunner = request.app.state.job_runner
        runtime_settings: Settings = request.app.state.settings
        await runner.enqueue(
            kind="python-install",
            title=f"Installation Python {clean_version}",
            related_app_id=None,
            work=lambda _job_id, log_path: self._install_python_job(runtime_settings, clean_version, log_path),
        )
        return _back(message=f"Installation de Python {clean_version} lancee.")

    async def set_default_python_runtime(
        self,
        version_id: int,
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        try:
            async with self.app.state.runtime_coordinator.lock:
                await set_default_python_version(db, version_id)
        except RuntimeError as exc:
            return _back(error=str(exc))
        return _back(message="Version Python par defaut modifiee.")

    async def _install_python_job(self, runtime_settings: Settings, version: str, log_path: Path) -> None:
        # The download runs outside the runtime lock: pages and deploys stay responsive.
        await install_python_version(runtime_settings, version, log_path)
        async with self.app.state.runtime_coordinator.lock, self.session_factory() as db:
            await scan_python_versions(runtime_settings, db)

    async def delete_python_runtime(
        self,
        request: Request,
        version_id: int,
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        try:
            await request.app.state.runtime_coordinator.delete(db, version_id)
        except (LookupError, ValueError) as exc:
            return _back(error=str(exc))
        except OSError:
            return _back(error="Suppression de la version Python impossible.")
        return _back(message="Version Python supprimee.")


ROUTES = (
    ('/settings/runtimes', 'runtimes_page', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/settings/runtimes/python/scan', 'scan_python', {'methods': ['POST']}),
    ('/settings/runtimes/python/install', 'install_python', {'methods': ['POST']}),
    ('/settings/runtimes/python/{version_id}/default', 'set_default_python_runtime', {'methods': ['POST']}),
    ('/settings/runtimes/python/{version_id}/delete', 'delete_python_runtime', {'methods': ['POST']}),
    ('/settings/runtimes/node/scan', 'scan_node', {'methods': ['POST']}),
    ('/settings/runtimes/node/install', 'install_node', {'methods': ['POST']}),
    ('/settings/runtimes/node/{version_id}/default', 'set_default_node_runtime', {'methods': ['POST']}),
    ('/settings/runtimes/node/{version_id}/delete', 'delete_node_runtime', {'methods': ['POST']}),
)
