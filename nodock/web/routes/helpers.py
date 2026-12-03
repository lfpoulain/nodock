from __future__ import annotations
import asyncio
import logging
import time
from dataclasses import fields
from datetime import datetime
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from nodock.config import Settings
from nodock.models import App, Job, NodeVersion, PythonVersion, Snapshot
from nodock.security import (
    check_csrf,
    get_session,
)
from nodock.services.app_config import (
    AppConfig,
    AppConfigError,
    app_config_from_app,
    app_config_path,
    read_app_config,
    sync_app_cache_from_config,
    write_app_config,
)
from nodock.services.app_env import read_local_env_values
from nodock.services.app_state import DeployedInfo, PendingChanges, read_deployed_info, read_pending_changes
from nodock.services.deploy import DeploymentRow, list_deployments
from nodock.services.file_io import run_file_operation
from nodock.services.jobs import redact_text
from nodock.services.nodock_config import NodockConfig, NodockConfigError, read_nodock_config
from nodock.services.paths import app_root
from nodock.services.app_processes import sync_app_statuses
from nodock.services.pm2 import PM2Error, ProcessRun, read_process_statuses
from nodock.services.run_mode import DEFAULT_RUN_MODE, next_cron_run
from nodock.services.runtime_pool import sort_versions
from nodock.services.runtimes import ensure_default_python_version
from nodock.services.start_processes import start_processes_from_pairs
from nodock.services.node_runtimes import ensure_default_node_version
from nodock.services.instance_config import (
    InstanceConfig,
    app_direct_url,
    app_open_url,
    app_subdomain,
    read_instance_config,
)
from nodock.services.publishing import read_publication
from nodock.services.deployed_state import deployed_state_path

from nodock.web.context import WebContext
from nodock.web.labels import RUNTIME_LABELS, localtime

ACTIVE_JOB_STATUSES = ("queued", "running")
# Substring of deploy.ROLLBACK_MESSAGE, for rows recorded before the rolled_back status existed.
ROLLED_BACK_MARKER = "version precedente restauree"
# PM2 is asked at most once per this many seconds, whatever the number of pages and pollers.
PM2_CACHE_TTL = 3.0
# Longest value shown in a "deployed -> next" line of the pending-changes summary.
SUMMARY_VALUE_MAX = 40


def _short_value(value: object) -> str:
    text = " ".join(str(value if value is not None else "").split())
    if not text:
        return "(vide)"
    return text if len(text) <= SUMMARY_VALUE_MAX else text[: SUMMARY_VALUE_MAX - 3] + "..."


class RouteHelpers(WebContext):
    def __init__(self, app: FastAPI) -> None:
        super().__init__(app)
        # Last known error of each app's prepared nodock.yml, refreshed whenever that file is loaded.
        self._config_errors: dict[str, str] = {}
        # PM2 status cache: (monotonic time, statuses or the PM2Error raised) and the last sync outcome.
        self._pm2_lock = asyncio.Lock()
        self._pm2_cache: tuple[float, dict[str, str] | PM2Error] | None = None
        self._pm2_last: dict[str, object] = {"ok": None, "error": None}
        # Apps with an active task when the cache was filled: a change (task started or ended) drops the cache,
        # so a status written by a finished task is never overwritten with a stale PM2 reading.
        self._pm2_busy: frozenset[int] = frozenset()

    def page_context(self, request: Request, **extra: object) -> dict[str, object]:
        session = get_session(request)
        return {
            "request": request,
            "settings": request.app.state.settings,
            "session": session,
            "csrf_token": session.csrf if session else "",
            "config_errors": self._current_config_errors() if session else {},
            "pm2_status": self._pm2_last,
            **extra,
        }

    def require_ajax_csrf(self, request: Request) -> None:
        check_csrf(request)

    def _current_config_errors(self) -> dict[str, str]:
        return {
            name: error
            for name, error in sorted(self._config_errors.items())
            if app_config_path(app_root(self.settings, name)).exists()
        }

    async def read_json_object(self, request: Request) -> dict:
        """The JSON body of the request, which must be an object (400 otherwise, never a 500)."""
        try:
            payload = await request.json()
        except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError
            raise HTTPException(status_code=400, detail="Payload JSON invalide.") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Payload JSON invalide.")
        return payload

    def _load_app_config(
        self, settings: Settings, app_row: App, *, persist: bool = True
    ) -> tuple[AppConfig, str | None]:
        """Read the prepared config; a damaged file falls back to the DB cache and returns its error.

        A missing file is rebuilt from the DB cache and written unless `persist` is False (read-only views)."""
        root = app_root(settings, app_row.name)
        try:
            config = read_app_config(root, app_row)
        except AppConfigError as exc:
            message = redact_text(str(exc))
            self._config_errors[app_row.name] = message
            return app_config_from_app(root, app_row), message
        self._config_errors.pop(app_row.name, None)
        if persist and not config.path.exists():
            write_app_config(config)
        sync_app_cache_from_config(app_row, config)
        return config, None

    def _app_config(self, settings: Settings, app_row: App) -> AppConfig:
        """Prepared config for an action; a damaged file raises AppConfigError (rendered by the middleware)."""

        config, error = self._load_app_config(settings, app_row)
        if error is not None:
            raise AppConfigError(config.path, error)
        return config

    def _display_app_config(self, settings: Settings, app_row: App, *, persist: bool = True) -> AppConfig:
        """Prepared config for display only: never fails; the page banner explains a damaged file."""

        return self._load_app_config(settings, app_row, persist=persist)[0]

    async def sync_pm2_apps(self, action_settings: Settings, db: AsyncSession, apps: list[App]) -> str | None:
        """Refresh the apps' statuses from PM2 (cached about 3 s). Returns the PM2 error, if any.

        The outcome is remembered for the sidebar line (`pm2_status` in every page context).
        """
        await self._drop_pm2_cache_when_tasks_change(db)
        error = await sync_app_statuses(
            action_settings, db, apps, read_statuses=lambda: self._cached_pm2_statuses(action_settings)
        )
        if any(item.pm2_name and item.status != "deleting" for item in apps):
            self._pm2_last = {"ok": error is None, "error": error}
        return error

    async def _drop_pm2_cache_when_tasks_change(self, db: AsyncSession) -> None:
        rows = await db.execute(select(Job.related_app_id).where(Job.status.in_(ACTIVE_JOB_STATUSES)))
        busy = frozenset(app_id for app_id in rows.scalars() if app_id is not None)
        if busy != self._pm2_busy:
            self._pm2_busy = busy
            self._pm2_cache = None

    async def _cached_pm2_statuses(self, action_settings: Settings) -> dict[str, str]:
        """PM2 process statuses; concurrent callers share one read, and a failure is cached too."""
        async with self._pm2_lock:
            cached = self._pm2_cache
            if cached is None or time.monotonic() - cached[0] > PM2_CACHE_TTL:
                try:
                    value: dict[str, str] | PM2Error = await read_process_statuses(action_settings)
                except PM2Error as exc:
                    value = exc
                cached = self._pm2_cache = (time.monotonic(), value)
        if isinstance(cached[1], PM2Error):
            raise cached[1]
        return cached[1]

    def invalidate_pm2_cache(self) -> None:
        """Forget cached PM2 statuses after an action that changes processes (deploy, start, stop...)."""
        self._pm2_cache = None

    async def app_state(
        self, request: Request, db: AsyncSession, app_row: App, *, instance_config: InstanceConfig | None = None,
    ) -> dict[str, object]:
        """Everything the UI shows about one app: the four states, the process status and the last deploy.

        Run the PM2 sync on `app_row` first: it sets the transient `process_status` ('starting').
        Read-only; a damaged deployed-state file counts as never deployed.
        """
        settings: Settings = request.app.state.settings
        root = app_root(settings, app_row.name)
        prepared_config = self._display_app_config(settings, app_row, persist=False)
        try:
            prepared_env = await run_file_operation(read_local_env_values, root, prepared_config, errors=[])
        except (OSError, UnicodeDecodeError, ValueError):
            prepared_env = {}
        try:
            info = await read_deployed_info(root)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            logging.getLogger(__name__).warning("Etat deploye de %s illisible: %s", app_row.name, redact_text(str(exc)))
            info = None
        if info is None and deployed_state_path(root).exists():
            logging.getLogger(__name__).warning("Etat deploye de %s illisible: il est ignore.", app_row.name)
        try:
            pending = await read_pending_changes(root, prepared_config, prepared_env, deployed=info)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            logging.getLogger(__name__).warning("Ecart de %s illisible: %s", app_row.name, redact_text(str(exc)))
            pending = PendingChanges(first_deploy=info is None)
        deployments = await list_deployments(db, app_row.id, limit=1)
        state: dict[str, object] = {
            "display_status": self._display_status(app_row, info),
            "is_draft": info is None,
            "root": root,
            "prepared_config": prepared_config,
            "prepared_env": prepared_env,
            "deployed": self._deployed_payload(info),
            "pending": self._pending_payload(pending),
            "last_deploy": self._last_deploy_payload(deployments[0]) if deployments else None,
            "active_job": await self._active_job_payload(db, app_row.id),
            "git": self.cached_git_status(app_row.name),
        }
        state["runtime"] = self.runtime_info(state["deployed"], prepared_config)
        state["run"] = self.run_info(state["deployed"], state["display_status"])
        public_url = direct_url = None
        if state["display_status"] == "running":
            public_url, direct_url = self.app_links(
                instance_config or read_instance_config(settings), request.url.hostname or "127.0.0.1", app_row, state
            )
        state["links"] = {"public_url": public_url, "direct_url": direct_url}
        return state

    def runtime_info(self, deployed: dict[str, object] | None, prepared: AppConfig) -> dict[str, object]:
        """Language shown for an app: what is deployed, or the prepared values (`planned`) before a first deploy."""
        if deployed is not None:
            config: AppConfig = deployed["config"]
            version = deployed.get("runtime_version") or config.runtime_version
            runtime_type = config.runtime_type
        else:
            version, runtime_type = prepared.runtime_version, prepared.runtime_type
        return {
            "type": runtime_type,
            "label": RUNTIME_LABELS.get(runtime_type, runtime_type),
            "version": version,
            "planned": deployed is None,
        }

    def run_info(self, deployed: dict[str, object] | None, display_status: str) -> dict[str, object]:
        """How the deployed app runs: its mode, its schedule and, for a live cron app, the next run."""
        config: AppConfig | None = deployed["config"] if deployed else None
        mode = config.run_mode if config else DEFAULT_RUN_MODE
        cron = config.cron if config else None
        live = display_status in {"scheduled", "running", "starting", "crashed"}
        return {
            "mode": mode,
            "cron": cron,
            "next_run": next_cron_run(cron) if mode == "cron" and live else None,
        }

    def last_run_payload(self, runs: list[ProcessRun]) -> dict[str, object] | None:
        """The run to show on Apercu: the first process that failed, else the primary one."""
        if not runs:
            return None
        run = next((item for item in runs if item.status == "crashed"), runs[0])
        return {"status": run.status, "exit_code": run.exit_code, "started_at": run.started_at}

    def pending_summary(self, pending: dict[str, object]) -> dict[str, object]:
        """Short descriptions of the pending changes: `config` (one line per field), `variables` (counts, or ""),
        `title` for a chip."""
        config = [
            f"{label} : {_short_value(old)} -> {_short_value(new)}" for _key, label, old, new in pending["config_changes"]
        ]
        counts = [
            (len(pending["env_added"]), "nouveau", "nouveaux"),
            (len(pending["env_changed"]), "modifie", "modifies"),
            (len(pending["env_removed"]), "supprime", "supprimes"),
        ]
        variables = sum(count for count, _one, _many in counts)
        titles = [label for _key, label, _old, _new in pending["config_changes"]]
        if variables:
            titles.append(f"{variables} variable{'s' if variables > 1 else ''}")
        return {
            "config": config,
            "variables": ", ".join(f"{c} {one if c == 1 else many}" for c, one, many in counts if c),
            "title": ", ".join(titles),
        }

    def app_links(
        self, instance_config: InstanceConfig, request_host: str, app_row: App, state: dict[str, object],
    ) -> tuple[str | None, str | None]:
        """(public_url, direct_url) of what runs: the deployed port and the current subdomain.

        The subdomain applies immediately (SPEC S1), so it comes from the prepared config. Both are None
        when nothing is deployed or the deployed config has no port.
        """
        deployed = state.get("deployed")
        port = deployed["config"].port if isinstance(deployed, dict) else None
        if not port:
            return None, None
        prepared = state.get("prepared_config")
        subdomain = prepared.subdomain if isinstance(prepared, AppConfig) else deployed["config"].subdomain
        public_url = app_open_url(
            instance_config, request_host=request_host, app_name=app_row.name, port=port, subdomain=subdomain
        )
        if self.settings.proxy_enabled:
            # Published through Caddy: the real HTTPS address wins over the address template.
            publication = read_publication(self.settings, app_row.name)
            if publication is not None and publication.enabled and publication.url:
                public_url = publication.url
        return public_url, app_direct_url(instance_config, request_host=request_host, port=port)

    def _display_status(self, app_row: App, deployed: DeployedInfo | None) -> str:
        """running, starting, stopped, crashed, finished, scheduled, deploying, deleting or draft (never deployed).

        `finished` is a `once` script that exited with code 0; a `cron` app in that state is `scheduled`."""
        if app_row.status in {"deploying", "deleting"}:
            return app_row.status
        if deployed is None:
            return "draft"
        process_status = getattr(app_row, "process_status", None) or app_row.status
        if process_status == "finished":
            return "scheduled" if deployed.config.run_mode == "cron" else "finished"
        return process_status if process_status in {"running", "starting", "stopped", "crashed"} else app_row.status

    def _deployed_payload(self, info: DeployedInfo | None) -> dict[str, object] | None:
        if info is None:
            return None
        payload: dict[str, object] = {item.name: getattr(info, item.name) for item in fields(info)}
        payload["commit_short"] = info.commit_hash[:7] if info.commit_hash else None
        return payload

    def _pending_payload(self, pending: PendingChanges) -> dict[str, object]:
        count = 0
        if not pending.first_deploy:
            count = (
                len(pending.config_changes) + len(pending.env_added) + len(pending.env_changed) + len(pending.env_removed)
            )
        return {
            "first_deploy": pending.first_deploy,
            "config_changes": pending.config_changes,
            "env_added": pending.env_added,
            "env_changed": pending.env_changed,
            "env_removed": pending.env_removed,
            "has_changes": pending.has_changes,
            "pending_count": count,
        }

    def _last_deploy_payload(self, row: DeploymentRow) -> dict[str, object]:
        rolled_back = row.status == "rolled_back" or ROLLED_BACK_MARKER in (row.error or "")
        duration_s = None
        if row.started_at and row.finished_at:
            duration_s = max((row.finished_at - row.started_at).total_seconds(), 0.0)
        return {
            "status": "failed" if row.status == "rolled_back" else row.status,
            "trigger": row.trigger,
            "commit_hash": row.commit_hash,
            "started_at": row.started_at,
            "finished_at": row.finished_at,
            "duration_s": duration_s,
            "job_id": row.job_id,
            "error": row.error,
            "rolled_back": rolled_back,
        }

    async def _active_job_payload(self, db: AsyncSession, app_id: int) -> dict[str, object] | None:
        job = (
            await db.execute(
                select(Job)
                .where(Job.related_app_id == app_id, Job.status.in_(ACTIVE_JOB_STATUSES))
                .order_by(Job.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        if job is None:
            return None
        return {"id": job.id, "kind": job.kind, "title": job.title, "started_at": job.started_at or job.created_at}

    def app_payload(self, item: App, state: dict[str, object] | None = None) -> dict[str, object]:
        payload: dict[str, object] = {
            "id": item.id,
            "name": item.name,
            "display_name": item.display_name,
            "runtime_type": item.runtime_type,
            "runtime_version": item.runtime_version,
            "status": item.status,
            "process_status": getattr(item, "process_status", None) or item.status,
            "port": item.port,
            "source_type": item.source_type,
            "source_url": item.source_url,
            "pm2_name": item.pm2_name,
            "last_deployed_at": item.last_deployed_at.isoformat() if item.last_deployed_at else None,
            "config_error": self._config_errors.get(item.name),
        }
        if state is None:
            return payload
        deployed = state["deployed"]
        pending = state["pending"]
        last_deploy = state["last_deploy"]
        active_job = state["active_job"]
        git = state["git"]
        links = state["links"]
        deployed_at = deployed["deployed_at"] if deployed else None
        payload.update(
            display_status=state["display_status"],
            has_changes=pending["has_changes"],
            pending_count=pending["pending_count"],
            deployed_commit=deployed["commit_hash"] if deployed else None,
            deployed_at=deployed_at.isoformat() if isinstance(deployed_at, datetime) else None,
            last_deploy_status=last_deploy["status"] if last_deploy else None,
            active_job_id=active_job["id"] if active_job else None,
            git_state=git.get("state") if isinstance(git, dict) else None,
            open_url=links["public_url"],
            direct_url=links["direct_url"],
            deployed_port=deployed["config"].port if deployed else None,
            deployed_at_label=localtime(deployed_at) if deployed_at else None,
            last_deploy_at_label=localtime(last_deploy["started_at"]) if last_deploy else None,
            pending_title=self.pending_summary(pending)["title"],
            runtime=state["runtime"],
            run_mode=state["run"]["mode"],
            next_run=state["run"]["next_run"].isoformat() if state["run"]["next_run"] else None,
            next_run_label=localtime(state["run"]["next_run"]) if state["run"]["next_run"] else None,
        )
        return payload

    def state_json(self, state: dict[str, object]) -> dict[str, object]:
        """The part of `app_state` the app page script compares with the API to detect a change."""
        last_deploy = state["last_deploy"]
        active_job = state["active_job"]
        return {
            "display_status": state["display_status"],
            "active_job_id": active_job["id"] if active_job else None,
            "has_changes": state["pending"]["has_changes"],
            "last_deploy_status": last_deploy["status"] if last_deploy else None,
        }

    def _start_command_value(self, value: str | None) -> str:
        return (value or "").strip()

    def _start_processes_from_form(self, form) -> tuple:
        names = [str(item) for item in form.getlist("start_process_name")]
        commands = [str(item) for item in form.getlist("start_process_command")]
        return start_processes_from_pairs(names, commands)

    def _repo_nodock_config(self, root: Path) -> tuple[NodockConfig | None, str | None]:
        """The nodock.yml found in `current/` (the deployed code) and the error that made it unreadable."""
        try:
            return read_nodock_config(root / "current"), None
        except NodockConfigError as exc:
            return None, str(exc)

    async def latest_snapshot(self, db: AsyncSession, app_id: int) -> Snapshot | None:
        return (
            await db.execute(select(Snapshot).where(Snapshot.app_id == app_id).order_by(desc(Snapshot.created_at), desc(Snapshot.id)).limit(1))
        ).scalar_one_or_none()

    def _read_text_if_exists(self, path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8") if path.exists() else ""
        except OSError:
            return ""

    async def _installed_python_versions(self, db: AsyncSession) -> list[PythonVersion]:
        async with self.app.state.runtime_coordinator.lock:
            await ensure_default_python_version(db)
        result = await db.execute(select(PythonVersion).where(PythonVersion.installed.is_(True)))
        return sort_versions(result.scalars())

    async def _installed_node_versions(self, db: AsyncSession) -> list[NodeVersion]:
        async with self.app.state.runtime_coordinator.lock:
            await ensure_default_node_version(db)
        result = await db.execute(select(NodeVersion).where(NodeVersion.installed.is_(True), NodeVersion.source == "nodock"))
        return sort_versions(result.scalars())

    async def _validate_subdomain_available(self, db: AsyncSession, name: str, subdomain: str | None) -> None:
        alias = app_subdomain(name, subdomain)
        for app in (await db.execute(select(App))).scalars():
            if app.name == name:
                continue
            root = app_root(self.settings, app.name)
            try:
                other_subdomain = read_app_config(root, app).subdomain
            except AppConfigError:
                other_subdomain = None  # A damaged neighbour keeps its default alias instead of blocking this save.
            if app_subdomain(app.name, other_subdomain) == alias:
                raise ValueError(f"Ce sous-domaine est deja utilise par l'app {app.name}.")

    def job_payload(self, item: Job, related_app_name: str | None = None) -> dict[str, object]:
        return {
            "id": item.id,
            "kind": item.kind,
            "title": item.title,
            "status": item.status,
            "process_status": getattr(item, "process_status", None) or item.status,
            "related_app_id": item.related_app_id,
            "related_app_name": related_app_name,
            "error": item.error,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "started_at": item.started_at.isoformat() if item.started_at else None,
            "finished_at": item.finished_at.isoformat() if item.finished_at else None,
            "has_log": bool(item.log_path),
        }
