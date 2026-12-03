"""Build independent NoDock applications without opening a database on import."""

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from nodock import __version__
from nodock.config import Settings, get_settings
from nodock.database import create_engine, create_session_factory, init_db
from nodock.security import bootstrap_admin
from nodock.services.app_processes import collect_resume_candidates, resume_desired_apps
from nodock.services.config_state import adopt_legacy_deployments, reconcile_app_configs
from nodock.services.deploy import DeployService
from nodock.services.deploy_plan import DeployPlanService
from nodock.services.jobs import JobRunner, configure_runner
from nodock.services.ports import PortAllocator
from nodock.services import github_app
from nodock.services.publishing import safe_sync_proxy_spec
from nodock.services.runtime_usage import RuntimeCoordinator
from nodock.services.runtimes import scan_python_versions
from nodock.services.node_runtimes import scan_node_versions
from nodock.web.labels import UI_LABELS, change_chip_info, duration, exit_code_label, filesize, isotime, localtime, status_label
from nodock.web.middleware import coordinate_mutations, security_headers
from nodock.web.routes import ROUTE_GROUPS, WebRoutes

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    instance_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine = create_engine(instance_settings)
        session_factory = create_session_factory(engine)
        app.state.engine = engine
        app.state.session_factory = session_factory
        job_runner = JobRunner(instance_settings, session_factory)
        # Deploys, restores and deletes change ports or remove apps: the published list follows.
        job_runner.after_job.append(lambda: safe_sync_proxy_spec(instance_settings))
        app.state.job_runner = job_runner
        app.state.port_allocator = PortAllocator(instance_settings, session_factory)
        app.state.runtime_coordinator = RuntimeCoordinator(instance_settings)
        app.state.deploy_plans = DeployPlanService(instance_settings)
        app.state.deploy_service = DeployService(
            instance_settings,
            session_factory,
            port_allocator=app.state.port_allocator,
            runtime_coordinator=app.state.runtime_coordinator,
            plan_service=app.state.deploy_plans,
        )
        resume_task: asyncio.Task[None] | None = None
        try:
            await init_db(engine)
            async with session_factory() as db:
                await bootstrap_admin(instance_settings, db)
                await reconcile_app_configs(instance_settings, db)
                await adopt_legacy_deployments(instance_settings, db)
                for scan in (scan_python_versions, scan_node_versions):
                    try:
                        await scan(instance_settings, db)
                    except Exception:  # a broken runtime must not prevent NoDock from starting
                        await db.rollback()
                        logger.exception("Scan des runtimes impossible au demarrage")
            # A deploy cut short by a crash gets its previous version back before anything reads the apps.
            try:
                await app.state.deploy_service.recover_interrupted_deploys()
            except Exception:
                logger.exception("Reprise des deploys interrompus impossible au demarrage")
            # Read the desired states before any status sync can overwrite the last known ones.
            safe_sync_proxy_spec(instance_settings)
            candidates = await collect_resume_candidates(instance_settings, session_factory)
            await job_runner.mark_interrupted_jobs()
            await job_runner.cleanup_old_jobs(days=7)
            # Apps that should run come back after a reboot; PM2 may be slow, so do not block startup.
            resume_task = asyncio.create_task(
                resume_desired_apps(instance_settings, session_factory, job_runner, candidates)
            )
            yield
        finally:
            if resume_task is not None:
                resume_task.cancel()
                await asyncio.gather(resume_task, return_exceptions=True)
            await job_runner.shutdown()
            await engine.dispose()

    # No /docs, /redoc or /openapi.json: they would publish the route map without a login.
    app = FastAPI(
        title="Nodock", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.settings = instance_settings
    github_app.configure(instance_settings)  # Git commands read private repositories through it
    # Commands that execute app code run as the apps user through nodock-runner (when isolated).
    configure_runner(instance_settings.runner_socket)
    package_root = Path(__file__).resolve().parents[1]
    app.state.templates = _templates(package_root / "templates")
    routes = WebRoutes(app)
    app.state.routes = routes
    app.middleware("http")(coordinate_mutations)
    # Registered last so it wraps every response, error pages included.
    app.middleware("http")(security_headers)
    app.mount("/static", StaticFiles(directory=str(package_root / "static")), name="static")
    for group in ROUTE_GROUPS:
        router = APIRouter()
        for path, handler, options in group:
            router.add_api_route(path, getattr(routes, handler), **options)
        app.include_router(router)
    return app


def _templates(directory: Path) -> Jinja2Templates:
    """Jinja environment with the shared UI labels and display filters (times, durations, sizes)."""
    templates = Jinja2Templates(directory=str(directory))
    templates.env.globals["ui_labels"] = UI_LABELS
    # Cache-busting for /static assets: a NoDock upgrade never runs with stale CSS or JS.
    templates.env.globals["asset_version"] = __version__
    templates.env.globals["change_chip_info"] = change_chip_info
    templates.env.globals["status_label"] = status_label
    templates.env.filters.update(
        localtime=localtime, isotime=isotime, duration=duration, filesize=filesize, exit_code=exit_code_label
    )
    return templates
