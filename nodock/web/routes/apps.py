from __future__ import annotations
from pathlib import Path
from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from nodock.config import Settings
from nodock.models import App, Job
from nodock.security import (
    require_login,
)
from nodock.services.app_config import (
    app_config_path,
)
from nodock.services.app_env import (
    local_env_path,
    runtime_env_path,
)
from nodock.services.deploy import list_deployments
from nodock.services.deployed_state import deployed_state_path
from nodock.services.file_browser import data_usage
from nodock.services.file_io import run_file_operation
from nodock.services.instance_config import (
    read_instance_config,
)
from nodock.services.logs import safe_tail
from nodock.services.pm2 import PM2Error, read_process_runs
from nodock.services.run_mode import DEFAULT_RUN_MODE
from nodock.services.nodock_config import (
    CONFIG_FILENAMES,
    find_nodock_config,
)

from nodock.web.context import WebContext, get_db

# Lines of logs/stderr.log shown on the Apercu of a crashed app.
STDERR_TAIL_LINES = 30
STDERR_TAIL_BYTES = 40_000


class AppRoutes(WebContext):
    async def dashboard(
        self,
        request: Request,
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ):
        apps = list((await db.execute(select(App).order_by(App.name))).scalars())
        pm2_sync_error = await self.sync_pm2_apps(request.app.state.settings, db, apps)
        instance_config = read_instance_config(request.app.state.settings)
        rows = []
        for item in apps:
            state = await self.app_state(request, db, item, instance_config=instance_config)
            last_deploy = state["last_deploy"]
            rows.append(
                {
                    "app": item,
                    "state": state,
                    "summary": self.pending_summary(state["pending"]),
                    "deploy_failed": bool(last_deploy and last_deploy["status"] == "failed"),
                }
            )
        deployed = [row for row in rows if not row["state"]["is_draft"]]
        counts = {
            "total": len(rows),
            "running": len([row for row in rows if row["state"]["display_status"] in {"running", "scheduled"}]),
            "deployed": len(deployed),
            "draft": len(rows) - len(deployed),
            "check": len([row for row in rows if row["deploy_failed"] or row["state"]["display_status"] in {"crashed", "starting"}]),
            "pending": len([row for row in deployed if row["state"]["pending"]["has_changes"]]),
            "new_commit": len([row for row in deployed if isinstance(row["state"]["git"], dict) and row["state"]["git"].get("state") == "new_commit"]),
        }
        return self.templates.TemplateResponse(
            request,
            "dashboard.html",
            self.page_context(request, rows=rows, counts=counts, pm2_sync_error=pm2_sync_error),
        )

    async def app_detail(
        self,
        request: Request,
        name: str,
        tab: str = "",
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ):
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        action_settings: Settings = request.app.state.settings
        pm2_sync_error = await self.sync_pm2_apps(action_settings, db, [app_row])
        instance_config = read_instance_config(action_settings)
        state = await self.app_state(request, db, app_row, instance_config=instance_config)
        links = state["links"]
        resolved_tab = APP_TAB_ALIASES.get(tab, tab)
        active_tab = resolved_tab if resolved_tab in APP_TABS else "overview"
        # Only the active tab is built and rendered: the other panels cost nothing on this page load.
        builders = {
            "overview": self._overview_tab_context,
            "config": self._config_tab_context,
            "variables": self._variables_tab_context,
            "files": self._files_tab_context,
            "backups": self._backups_tab_context,
            "publish": self._publish_tab_context,
        }
        tab_context = await builders[active_tab](request, db, app_row, state)
        return self.templates.TemplateResponse(
            request,
            "app_detail.html",
            self.page_context(
                request,
                app=app_row,
                state=state,
                state_json=self.state_json(state),
                active_tab=active_tab,
                scroll_to="danger" if tab == "danger" else "",
                public_url=links["public_url"],
                direct_url=links["direct_url"],
                pm2_sync_error=pm2_sync_error,
                **{f"tab_{active_tab}": tab_context},
            ),
        )

    async def _overview_tab_context(
        self, request: Request, db: AsyncSession, app_row: App, state: dict[str, object]
    ) -> dict[str, object]:
        """Apercu tab: deploy history, recent tasks, stderr tail, data size and paths. Private to `_overview.html`."""
        root: Path = state["root"]
        prepared_config = state["prepared_config"]
        current = root / "current"
        jobs = list(
            (
                await db.execute(
                    select(Job).where(Job.related_app_id == app_row.id).order_by(desc(Job.created_at)).limit(5)
                )
            ).scalars()
        )
        history = [self._last_deploy_payload(row) for row in await list_deployments(db, app_row.id, limit=10)]
        stderr_tail = ""
        if state["display_status"] in {"crashed", "starting"}:
            stderr_tail = await run_file_operation(self._stderr_tail, root)
        last_run = None
        if state["run"]["mode"] != DEFAULT_RUN_MODE and app_row.pm2_name:
            try:
                last_run = self.last_run_payload(await read_process_runs(self.settings, app_row.pm2_name))
            except PM2Error:
                last_run = None
        paths = {
            "root": root,
            "current": current,
            "data": root / "data",
            "logs": root / "logs",
            "prepared_config": app_config_path(root),
            "prepared_env": local_env_path(root, prepared_config),
            "deployed_state": deployed_state_path(root),
            "runtime_env": runtime_env_path(current, prepared_config),
            "env_example": current / ".env.example",
            "repo_nodock_config": find_nodock_config(current) or current / CONFIG_FILENAMES[0],
        }
        usage = await run_file_operation(data_usage, root / "data")
        return {
            "jobs": jobs,
            "history": history,
            "stderr_tail": stderr_tail,
            "last_run": last_run,
            "paths": paths,
            "data_usage": usage,
            "kept_count": len(prepared_config.persistent_paths),
            "latest_snapshot": await self.latest_snapshot(db, app_row.id),
            "pending_summary": self.pending_summary(state["pending"]),
        }

    def _stderr_tail(self, root: Path) -> str:
        """The last lines of the app's stderr log ('' when there is none)."""
        try:
            text = safe_tail(root / "logs" / "stderr.log", root, max_bytes=STDERR_TAIL_BYTES)
        except (OSError, ValueError):
            return ""
        return "\n".join(text.splitlines()[-STDERR_TAIL_LINES:])

    async def api_apps(
        self, request: Request, _: object = Depends(require_login), db: AsyncSession = Depends(get_db)
    ) -> list[dict[str, object]]:
        """Read-only status of every app (PM2 statuses are cached about 3 s)."""
        rows = list((await db.execute(select(App).order_by(App.name))).scalars())
        await self.sync_pm2_apps(self.settings, db, rows)
        instance_config = read_instance_config(self.settings)
        return [
            self.app_payload(item, await self.app_state(request, db, item, instance_config=instance_config))
            for item in rows
        ]

    async def api_app_detail(
        self, request: Request, name: str, _: object = Depends(require_login), db: AsyncSession = Depends(get_db)
    ) -> dict[str, object]:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        await self.sync_pm2_apps(self.settings, db, [app_row])
        return self.app_payload(app_row, await self.app_state(request, db, app_row))


APP_TABS = ("overview", "config", "variables", "files", "backups", "publish")
# Old tab names still reach the page from bookmarks and redirects.
APP_TAB_ALIASES = {"settings": "config", "env": "variables", "snapshots": "backups", "danger": "config"}

ROUTES = (
    ('/', 'dashboard', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/apps/{name}', 'app_detail', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/api/v1/apps', 'api_apps', {'methods': ['GET']}),
    ('/api/v1/apps/{name}', 'api_app_detail', {'methods': ['GET']}),
)
