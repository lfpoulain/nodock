"""Start, stop and restart deployed apps, and bring them back after a reboot.

These actions only replay what was deployed (ecosystem + deployed-state); the prepared
nodock.yml is never read, so saving a configuration never changes what runs.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import set_committed_value

from nodock.config import Settings
from nodock.models import App, Job
from nodock.services.deployed_state import read_deployed_state
from nodock.services.file_io import run_file_operation
from nodock.services.jobs import JobRunner, append_log
from nodock.services.paths import app_root
from nodock.services.persistence import activate_persistent_path, normalize_persistent_path
from nodock.services.pm2 import (
    EcosystemMissing,
    PM2Error,
    aggregate_process_status,
    ecosystem_path,
    read_desired_state,
    read_process_status,
    read_process_statuses,
    record_desired_state,
    restart_process,
    save_process_list,
    start_existing_process,
    start_or_reload_ecosystem,
    stop_app_processes,
    stored_app_status,
    upgrade_ecosystem,
    wait_for_running_processes,
)

logger = logging.getLogger(__name__)
PROCESS_ACTIONS = ("start", "stop", "restart")


async def run_app_action(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    app_id: int,
    action: str,
    log_path: Path,
) -> None:
    """Job body of Demarrer / Arreter / Redemarrer. A process that does not run fails the job."""
    if action not in PROCESS_ACTIONS:
        raise RuntimeError(f"Action PM2 inconnue: {action}")
    async with session_factory() as db:
        app_row = await db.get(App, app_id)
        if app_row is None:
            raise RuntimeError("Application introuvable")
        if not app_row.pm2_name:
            raise RuntimeError("Aucun process PM2 connu. Lance un deploiement d'abord.")
        pm2_name = app_row.pm2_name
        root = app_root(settings, app_row.name)

    if action == "stop":
        await stop_app_processes(settings, pm2_name, log_path)
        record_desired_state(root, running=False)
        await save_process_list(settings, log_path)
        await set_app_status(session_factory, app_id, "stopped")
        return

    await run_file_operation(relink_deployed_paths, root, log_path)
    try:
        await _replay_deployed_processes(settings, root, pm2_name, action, log_path)
    except PM2Error:
        await set_app_status(session_factory, app_id, await _status_after_failure(settings, pm2_name))
        raise
    await set_app_status(session_factory, app_id, await _status_after_start(settings, pm2_name))


async def _replay_deployed_processes(settings: Settings, root: Path, pm2_name: str, action: str, log_path: Path) -> None:
    try:
        await start_or_reload_ecosystem(settings, ecosystem_path(root), log_path)
    except EcosystemMissing:
        append_log(log_path, f"Ecosystem NoDock absent: relance du process PM2 {pm2_name} par son nom.\n")
        record_desired_state(root, running=True)
        if action == "restart":
            await restart_process(settings, pm2_name, log_path)
        else:
            await start_existing_process(settings, pm2_name, log_path)
        await wait_for_running_processes(settings, pm2_name)


async def _status_after_start(settings: Settings, pm2_name: str) -> str:
    """"running", or "finished" when a `once` script already exited with code 0 before the status was read."""
    try:
        status = await read_process_status(settings, pm2_name)
    except PM2Error:
        return "running"
    return "finished" if status == "finished" else "running"


async def _status_after_failure(settings: Settings, pm2_name: str) -> str:
    try:
        status = await read_process_status(settings, pm2_name)
    except PM2Error:
        return "crashed"
    return "stopped" if status == "stopped" else "crashed"


def relink_deployed_paths(root: Path, log_path: Path | None = None) -> None:
    """Recreate missing or broken links of the deployed kept paths.

    Only the deployed state is used, and a real file in current/ is never replaced.
    """
    deployed = read_deployed_state(root)
    current = root / "current"
    if deployed is None or not current.is_dir():
        return
    for value in deployed[0].persistent_paths:
        rel_path = normalize_persistent_path(value)
        current_path = current / rel_path
        data_path = root / "data" / rel_path
        if current_path.is_symlink():
            if current_path.resolve() == data_path.resolve() and current_path.exists():
                continue
        elif current_path.exists():
            continue
        activate_persistent_path(root, current, rel_path, log_path=log_path)


async def set_app_status(session_factory: async_sessionmaker[AsyncSession], app_id: int, status: str) -> None:
    async with session_factory() as db:
        app_row = await db.get(App, app_id)
        if app_row is not None:
            app_row.status = status
            await db.commit()


async def busy_app_ids(db: AsyncSession, app_ids: list[int]) -> set[int]:
    """Apps with a queued or running job (deploy, restore, delete...)."""
    if not app_ids:
        return set()
    rows = await db.execute(
        select(Job.related_app_id).where(Job.related_app_id.in_(app_ids), Job.status.in_(["queued", "running"]))
    )
    return {app_id for app_id in rows.scalars() if app_id is not None}


async def sync_app_statuses(
    settings: Settings,
    db: AsyncSession,
    apps: list[App],
    *,
    read_statuses: Callable[[], Awaitable[dict[str, str]]] | None = None,
) -> str | None:
    """Refresh statuses from PM2 and set each row's transient `process_status`.

    `read_statuses` replaces the PM2 read (the web layer passes a short-lived cache); it raises PM2Error.

    `deploying` belongs to deploy jobs: it is kept while the app has an active job and
    cleared from PM2 otherwise. PM2 never produces `deploying`; launching or waiting
    restart shows as `starting` without being stored.
    """
    pm2_apps = [item for item in apps if item.pm2_name and item.status != "deleting"]
    for item in apps:
        item.process_status = item.status
    if not pm2_apps:
        return None
    try:
        statuses = await (read_statuses() if read_statuses else read_process_statuses(settings))
    except PM2Error as exc:
        return str(exc)

    busy = await busy_app_ids(db, [item.id for item in pm2_apps])
    changed = False
    for item in pm2_apps:
        if item.status == "deploying" and item.id in busy:
            continue
        assert item.pm2_name is not None
        process_status = aggregate_process_status(settings, item.pm2_name, statuses)
        stored = stored_app_status(process_status, item.status)
        if stored != item.status:
            # Compare-and-set: a deploy may have claimed the row while PM2 was being read.
            result = await db.execute(
                update(App)
                .where(App.id == item.id, App.status == item.status)
                .values(status=stored)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount:
                set_committed_value(item, "status", stored)
                changed = True
        item.process_status = "starting" if process_status == "starting" else item.status
    if changed:
        await db.commit()
    return None


@dataclass(frozen=True)
class ResumeCandidate:
    app_id: int
    name: str
    pm2_name: str


async def collect_resume_candidates(
    settings: Settings, session_factory: async_sessionmaker[AsyncSession],
) -> list[ResumeCandidate]:
    """Deployed apps whose desired state is running, read before any status sync.

    Also upgrades old ecosystems and records the desired state of apps deployed
    before it existed (from their last known status).
    """
    async with session_factory() as db:
        apps = list((await db.execute(select(App).where(App.pm2_name.is_not(None)))).scalars())
    candidates: list[ResumeCandidate] = []
    for app_row in apps:
        root = app_root(settings, app_row.name)
        if not ecosystem_path(root).exists():
            continue
        try:
            await run_file_operation(upgrade_ecosystem, root)
        except Exception as exc:  # one broken app must not block NoDock startup
            logger.warning("Mise a niveau de l'ecosystem PM2 de %s impossible: %s", app_row.name, exc)
        desired = read_desired_state(root)
        if desired is None:
            desired = app_row.status in {"running", "finished"}
            try:
                record_desired_state(root, running=desired)
            except OSError as exc:
                logger.warning("Etat voulu de %s non enregistre: %s", app_row.name, exc)
        if desired:
            candidates.append(ResumeCandidate(app_row.id, app_row.name, app_row.pm2_name))
    return candidates


async def resume_desired_apps(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    job_runner: JobRunner,
    candidates: list[ResumeCandidate],
) -> None:
    """Queue a start job for each app that should run but that PM2 does not list."""
    if not candidates:
        return
    try:
        statuses = await read_process_statuses(settings)
    except PM2Error as exc:
        logger.warning("Reprise des apps apres demarrage impossible: %s", exc)
        return
    for candidate in candidates:
        if aggregate_process_status(settings, candidate.pm2_name, statuses) is not None:
            continue
        await job_runner.enqueue(
            kind="pm2-start",
            title=f"Reprise de {candidate.name} apres redemarrage",
            related_app_id=candidate.app_id,
            work=lambda _job_id, log_path, app_id=candidate.app_id: run_app_action(
                settings, session_factory, app_id, "start", log_path
            ),
        )
