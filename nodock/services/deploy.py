"""Run an approved deploy plan; restore the previous version when it fails.

Order of a deploy:
1. checks that cannot touch the running app (plan, start command, runtime, port reservation);
2. stop the processes, pre-deploy snapshot, protect kept paths;
3. keep the previous `current/`, venv and PM2/runtime files aside, then activate the new checkout;
4. install, build, migrate and start;
5. only then record `.nodock/deployed-state.json` and drop the kept-aside copies.
Any failure in 3-5 puts the previous version back and restarts it if it was running.
Deploy never writes the prepared `nodock.yml` or env file: resolved values live in the deployed state.
If NoDock itself dies during 3-5, `recover_interrupted_deploys` settles that deploy at the next startup.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nodock.config import Settings
from nodock.models import App, Deployment, Job
from nodock.services.app_config import CONCRETE_RUNTIMES, AppConfig
from nodock.services.app_processes import relink_deployed_paths
from nodock.services.deploy_plan import DeployPlan, DeployPlanService
from nodock.services.deploy_preflight import (
    RUNTIME_LABELS,
    installed_runtime_binary,
    missing_runtime_message,
    recommended_runtime_version,
    requested_runtime_version,
    runtime_kind,
)
from nodock.services.deployed_state import DeployedState, load_deployed_state, record_deployed_state
from nodock.services.file_io import run_file_operation
from nodock.services.git_updates import app_deployed_commit, commit_details
from nodock.services.jobs import append_log, redact_text
from nodock.services.lifecycle import (
    default_install_command, prepare_release_env, run_lifecycle_command, select_runtime, start_release_processes,
)
from nodock.services.node_environment import ensure_node_environment
from nodock.services.node_runtimes import get_node_binary, install_node_version, scan_node_versions, set_default_node_version
from nodock.services.paths import app_root, deploy_plans_dir, ensure_inside, remove_tree, share_with_apps
from nodock.services.persistence import (
    clear_app_data_dir,
    ensure_app_data_dir,
    prepare_persistent_paths,
)
from nodock.services.pm2 import (
    PM2Error,
    delete_process,
    pm2_process_name,
    read_desired_state,
    read_process_status,
    start_or_reload_ecosystem,
    stop_app_processes,
)
from nodock.services.ports import PortAllocator
from nodock.services.python_venv import ensure_python_venv
from nodock.services.run_mode import DEFAULT_RUN_MODE, run_mode_problem
from nodock.services.runtime_usage import RuntimeCoordinator
from nodock.services.runtimes import get_python_binary, install_python_version, scan_python_versions, set_default_python_version
from nodock.services.snapshots import create_pre_deploy_snapshot

# PM2 and runtime-selection files that describe the previous version and must come back with it.
STATE_FILES = ("ecosystem.config.json", "python-runtime.json", "node-runtime.json", "desired-state.json")
# Restored only when saved: apps deployed before desired-state existed keep the new value.
OPTIONAL_STATE_FILES = frozenset({"desired-state.json"})
BACKUP_PREFIX = ".before-deploy-"
BACKUP_NAME_RE = re.compile(rf"{re.escape(BACKUP_PREFIX)}(?P<token>[a-f0-9]{{32}})(?:-venv|-state)?")
DEPLOYMENT_HISTORY_LIMIT = 50
ROLLBACK_MESSAGE = "Deploy echoue - version precedente restauree"
INTERRUPTED_MESSAGE = "Deploy interrompu par un arret de NoDock"
INTERRUPTED_RESTORED_MESSAGE = f"{INTERRUPTED_MESSAGE} - version precedente restauree au redemarrage."
INTERRUPTED_KEPT_MESSAGE = f"{INTERRUPTED_MESSAGE} avant l'activation - version precedente conservee."
INTERRUPTED_LOST_MESSAGE = f"{INTERRUPTED_MESSAGE} - aucune version precedente a restaurer. Relance le deploy."
UNFINISHED_DEPLOYMENT_STATUSES = ("pending", "running")

logger = logging.getLogger(__name__)


class DeployRolledBack(RuntimeError):
    """The deploy failed and the previous version was put back."""


@dataclass(frozen=True)
class DeploymentRow:
    id: int
    status: str
    trigger: str | None
    commit_hash: str | None
    started_at: datetime | None
    finished_at: datetime | None
    job_id: int | None
    error: str | None


@dataclass
class _DeployTransaction:
    """What a deploy changed so far, to undo it in reverse order."""

    root: Path
    token: str
    previous_port: int | None
    previous_pm2_name: str | None
    previous_status: str
    app_name: str
    # App status to store when the deploy fails; None means "crashed".
    failure_status: str | None = None
    was_running: bool = False
    swapped: bool = False
    checkout_backup: Path | None = None
    venv_backup: Path | None = None
    state_backup: Path | None = None
    processes_touched: bool = False
    detached_paths: tuple[str, ...] = ()

    @property
    def backup_paths(self) -> tuple[Path, ...]:
        return tuple(path for path in (self.checkout_backup, self.venv_backup, self.state_backup) if path is not None)


async def ensure_runtime_for_deploy(
    settings: Settings, session_factory: async_sessionmaker[AsyncSession], runtime_type: str | None,
    version: str | None, log_path: Path,
) -> None:
    """S10: when the app needs Python or Node in "auto" and none is installed, install the recommended
    version (Python: highest with patch >= 1; Node: highest LTS) and make it the default.

    Runs before anything touches the running app. An explicit version that is not installed stays an error.
    """
    kind = runtime_kind(runtime_type)
    if kind is None:
        return
    scan = scan_node_versions if kind == "node" else scan_python_versions
    async with session_factory() as db:
        if await installed_runtime_binary(db, kind, version):
            return
        # Runtime files may exist without their database row (or the row may point at removed files).
        await scan(settings, db)
        if await installed_runtime_binary(db, kind, version):
            return
    requested = requested_runtime_version(version)
    if requested:
        raise RuntimeError(missing_runtime_message(kind, requested))
    label = RUNTIME_LABELS[kind]
    recommended = await recommended_runtime_version(kind)
    append_log(log_path, f"Aucune version {label} installee : installation automatique de {label} {recommended}.\n")
    if kind == "node":
        await install_node_version(settings, recommended, log_path)
    else:
        await install_python_version(settings, recommended, log_path)
    async with session_factory() as db:
        rows = await scan(settings, db)
        row = next((item for item in rows if item.version == recommended and item.installed), None)
        if row is None:
            raise RuntimeError(f"{label} {recommended} installe mais introuvable apres installation.")
        if kind == "node":
            await set_default_node_version(db, row.id)
        else:
            await set_default_python_version(db, row.id)
    append_log(log_path, f"{label} {recommended} installe et choisi par defaut.\n")


async def list_deployments(db: AsyncSession, app_id: int, limit: int = 20) -> list[DeploymentRow]:
    """Deploy history, newest first. Status: running, success, failed or rolled_back.

    job_id/error come from the deploy job while it is kept (finished jobs are cleaned up after 7 days).
    """
    rows = await db.execute(
        select(Deployment, Job.id, Job.error)
        .outerjoin(Job, (Job.log_path == Deployment.log_path) & (Job.related_app_id == Deployment.app_id))
        .where(Deployment.app_id == app_id)
        .order_by(Deployment.started_at.desc(), Deployment.id.desc())
        .limit(limit)
    )
    return [
        DeploymentRow(
            id=deployment.id, status=deployment.status, trigger=deployment.trigger, commit_hash=deployment.commit_hash,
            started_at=deployment.started_at, finished_at=deployment.finished_at, job_id=job_id, error=error,
        )
        for deployment, job_id, error in rows.all()
    ]


class DeployService:
    def __init__(
        self, settings: Settings, session_factory: async_sessionmaker[AsyncSession], *,
        port_allocator: PortAllocator | None = None, runtime_coordinator: RuntimeCoordinator | None = None,
        plan_service: DeployPlanService | None = None,
    ) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.port_allocator = port_allocator or PortAllocator(settings, session_factory)
        self.runtime_coordinator = runtime_coordinator or RuntimeCoordinator(settings)
        self.plan_service = plan_service or DeployPlanService(settings)

    async def deploy_app(
        self, app_id: int, log_path: Path, *, plan: DeployPlan, trigger: str = "manual", reset_data: bool = False,
    ) -> None:
        """Deploy a claimed plan; the plan directory is always removed afterwards."""
        try:
            await self.plan_service.verify(plan, log_path)
            if trigger == "git-update" and not reset_data:
                async with self.session_factory() as db:
                    app = await db.get(App, app_id)
                    if app is None:
                        raise RuntimeError("Application introuvable")
                    current_commit = await app_deployed_commit(app_root(self.settings, app.name), app, log_path=log_path)
                if current_commit == plan.commit_hash:
                    append_log(log_path, f"Deja a jour : commit {current_commit}. Aucun redeploiement.\n")
                    return
            await self._deploy_claimed(app_id, log_path, trigger, reset_data, plan)
        finally:
            try:
                await self.plan_service.remove(plan)
            except (OSError, ValueError) as exc:
                append_log(log_path, f"Nettoyage du plan de deploy impossible: {exc}\n")

    async def _deploy_claimed(
        self, app_id: int, log_path: Path, trigger: str, reset_data: bool, plan: DeployPlan,
    ) -> None:
        async with self.session_factory() as db:
            app = await db.get(App, app_id)
            if app is None:
                raise RuntimeError("Application introuvable")
            transaction = _DeployTransaction(
                root=app_root(self.settings, app.name), token=plan.token, previous_port=app.port,
                previous_pm2_name=app.pm2_name, previous_status=app.status, app_name=app.name,
            )
            deployment = Deployment(
                app_id=app.id, status="running", trigger=trigger, log_path=str(log_path),
                commit_hash=plan.commit_hash, started_at=_utcnow(),
            )
            db.add(deployment)
            app.status = "deploying"
            await db.commit()
            deployment_id = deployment.id
            await _prune_deployments(db, app_id)

        try:
            await self._deploy(app_id, log_path, transaction, reset_data=reset_data, plan=plan, trigger=trigger)
        except (Exception, asyncio.CancelledError) as exc:
            await self._finish(
                app_id, deployment_id,
                deployment_status="rolled_back" if isinstance(exc, DeployRolledBack) else "failed",
                app_status=transaction.failure_status or "crashed",
            )
            raise
        await self._finish(
            app_id, deployment_id, deployment_status="success", app_status=await self._status_after_start(plan, app_id),
            deployed=True, resolved_runtime=_resolved_runtime_for_cache(plan),
        )

    async def _status_after_start(self, plan: DeployPlan, app_id: int) -> str:
        """Status of a freshly started app: "running", or "finished" for a script that already exited with 0."""
        if plan.config.run_mode == DEFAULT_RUN_MODE:
            return "running"
        async with self.session_factory() as db:
            app = await db.get(App, app_id)
            pm2_name = app.pm2_name if app else None
        try:
            status = await read_process_status(self.settings, pm2_name) if pm2_name else None
        except PM2Error:
            return "running"
        return status if status in {"running", "finished"} else "running"

    async def _finish(
        self, app_id: int, deployment_id: int, *, deployment_status: str, app_status: str, deployed: bool = False,
        resolved_runtime: str | None = None,
    ) -> None:
        async with self.session_factory() as db:
            app = await db.get(App, app_id)
            deployment = await db.get(Deployment, deployment_id)
            now = _utcnow()
            if app:
                app.status = app_status
                if deployed:
                    app.last_deployed_at = now
                if resolved_runtime:
                    app.runtime_type = resolved_runtime
            if deployment:
                deployment.status = deployment_status
                deployment.finished_at = now
            await db.commit()

    async def _deploy(
        self, app_id: int, log_path: Path, transaction: _DeployTransaction, *, reset_data: bool, plan: DeployPlan,
        trigger: str,
    ) -> None:
        root = transaction.root
        app_name = transaction.app_name
        current = root / "current"
        config = plan.config
        # 1. Everything that can fail without touching the running app.
        transaction.failure_status = transaction.previous_status
        if config.name != app_name:
            raise ValueError("Le plan appartient a une autre application.")
        runtime_type = config.runtime_type
        if runtime_type not in CONCRETE_RUNTIMES:
            raise RuntimeError(f"Runtime non supporte: {runtime_type}")
        if not (config.start_command or "").strip():
            raise RuntimeError("Commande de demarrage introuvable. Renseigne start_command.")
        run_mode_error = run_mode_problem(config.run_mode, config.cron, runtime_type)
        if run_mode_error:
            raise RuntimeError(run_mode_error)
        root.mkdir(parents=True, exist_ok=True)
        (root / ".nodock").mkdir(exist_ok=True)
        ensure_app_data_dir(root)
        if reset_data and not current.exists() and any((root / "data").iterdir()):
            raise RuntimeError("Donnees presentes sans checkout actuel : sauvegarde-les avant un deploy sans data.")
        await run_file_operation(_sweep_stale_backups, root, plan.token, log_path)
        await ensure_runtime_for_deploy(self.settings, self.session_factory, runtime_type, config.runtime_version, log_path)
        await self._check_runtime_available(runtime_type, config.runtime_version)
        details = await self._commit_details(plan, log_path)
        port = await self._reserve_port(app_id, config, load_deployed_state(root), transaction.previous_port, log_path)
        config = replace(config, port=port)

        # 2-5. Stop, swap, install and start; undone by _rollback on any failure.
        try:
            await self._activate(app_id, log_path, plan, config, transaction, reset_data=reset_data)
            effective_version = await self._install_and_start(app_id, app_name, log_path, config, plan.env, transaction)
            record_deployed_state(
                root, config, dict(plan.env), commit_hash=plan.commit_hash, source_config=plan.prepared_config,
                trigger=trigger, commit=details, runtime_version=effective_version,
            )
        except BaseException as exc:
            try:
                restored = await self._rollback(app_id, log_path, transaction, exc)
            except Exception as rollback_error:
                transaction.failure_status = "crashed"
                append_log(
                    log_path,
                    f"[error] Restauration de la version precedente impossible: {redact_text(str(rollback_error))}. "
                    f"Copies conservees dans {root}/{BACKUP_PREFIX}{plan.token}*; le snapshot pre-deploy permet aussi "
                    "de revenir en arriere.\n",
                )
                raise exc from rollback_error
            if not restored or not isinstance(exc, Exception):
                raise
            raise DeployRolledBack(f"{ROLLBACK_MESSAGE}. Cause: {redact_text(str(exc)) or type(exc).__name__}") from exc

        for path in transaction.backup_paths:
            await run_file_operation(_remove_tree, path, root, log_path)
        try:
            await self.runtime_coordinator.release_other_runtime(root, runtime_type)
        except OSError as exc:
            append_log(log_path, f"Liberation de l'ancien runtime impossible: {exc}\n")

    async def _check_runtime_available(self, runtime_type: str, version: str | None) -> None:
        async with self.session_factory() as db:
            if runtime_type == "node":
                await get_node_binary(db, version)
            else:
                await get_python_binary(db, version)

    async def _commit_details(self, plan: DeployPlan, log_path: Path) -> dict[str, str]:
        try:
            return await commit_details(plan.checkout, plan.commit_hash, log_path=log_path)
        except (RuntimeError, OSError, ValueError):
            return {}

    async def _reserve_port(
        self, app_id: int, config: AppConfig, deployed: DeployedState | None, reserved: int | None, log_path: Path,
    ) -> int:
        """An explicit port wins; "auto" keeps the deployed (or reserved) port; a new one only if none."""
        if config.port is not None:
            return await self.port_allocator.reserve(app_id, config.port)
        for candidate in (deployed.config.port if deployed else None, reserved):
            if candidate is not None and await self._keep_own_port(app_id, candidate):
                return candidate
            if candidate is not None:
                append_log(log_path, f"Port {candidate} attribue a une autre app, attribution d'un nouveau port.\n")
        return await self.port_allocator.reserve(app_id, None)

    async def _keep_own_port(self, app_id: int, port: int) -> bool:
        # The running app holds this port, so the free-socket check of a new reservation would fail.
        async with self.port_allocator.lock:
            async with self.session_factory() as db:
                taken = (await db.execute(select(App.id).where(App.port == port, App.id != app_id))).scalar_one_or_none()
                app = await db.get(App, app_id)
                if taken is not None or app is None:
                    return False
                app.port = port
                try:
                    await db.commit()
                except IntegrityError:
                    return False
                return True

    async def _activate(
        self, app_id: int, log_path: Path, plan: DeployPlan, config: AppConfig,
        transaction: _DeployTransaction, *, reset_data: bool,
    ) -> None:
        root = transaction.root
        current = root / "current"
        if current.exists() and transaction.previous_pm2_name:
            append_log(log_path, "Arret du process PM2 avant mise a jour des fichiers.\n")
            transaction.was_running = await stop_app_processes(self.settings, transaction.previous_pm2_name, log_path)
            if transaction.was_running:
                transaction.failure_status = "stopped"
        if current.is_dir():
            append_log(log_path, "Creation du point de restauration pre-deploy.\n")
            await create_pre_deploy_snapshot(
                settings=self.settings, session_factory=self.session_factory, app_id=app_id, log_path=log_path,
                force=reset_data,
            )
        persistent_paths = config.persistent_paths
        if current.exists() and not reset_data:
            await run_file_operation(prepare_persistent_paths, root, current, persistent_paths, log_path, sync_unlinked_current=True)

        transaction.state_backup = await run_file_operation(_backup_state_files, root, plan.token)
        if (root / "venv").is_dir():
            append_log(log_path, "Copie de securite du venv avant installation.\n")
            transaction.venv_backup = await run_file_operation(_link_copy, root / "venv", root / f"{BACKUP_PREFIX}{plan.token}-venv")
        append_log(log_path, f"Activation du commit valide: {plan.commit_hash}\n")
        transaction.checkout_backup = await run_file_operation(
            _replace_checkout, plan.checkout, current, root, plan.token, deploy_plans_dir(self.settings, root.name)
        )
        transaction.swapped = True
        if reset_data:
            # Emptied only once the new code is in place: an earlier failure leaves data/ untouched.
            # Kept links of the previous code then point into an emptied data/: relink them on rollback.
            transaction.detached_paths = persistent_paths
            await run_file_operation(clear_app_data_dir, root, log_path)
        await run_file_operation(prepare_persistent_paths, root, current, persistent_paths, log_path, overwrite_data_from_current=reset_data)
        # The new code came from NoDock's private folder: the app (apps user) installs and builds in it.
        await run_file_operation(share_with_apps, self.settings, root)

    async def _install_and_start(
        self, app_id: int, app_name: str, log_path: Path, config: AppConfig, env: dict[str, str],
        transaction: _DeployTransaction,
    ) -> str | None:
        root = transaction.root
        current = root / "current"
        runtime_type = config.runtime_type
        assert config.port is not None
        env_values = dict(env)
        selected = await select_runtime(self.runtime_coordinator, self.session_factory, root, config, log_path)
        venv_path: Path | None = None
        if runtime_type == "python":
            assert selected.python_binary is not None
            venv_path = await ensure_python_venv(root=root, python_binary=selected.python_binary, log_path=log_path)

        runtime_env = await prepare_release_env(
            self.settings, root, config, env_values, selected.version, venv_path, log_path
        )
        await run_lifecycle_command("install", default_install_command(config, current), current, runtime_env, log_path)
        await run_lifecycle_command("build", config.build_command, current, runtime_env, log_path)
        await run_lifecycle_command("migrate", config.migrate_command, current, runtime_env, log_path)

        await self._set_pm2_name(app_id, pm2_process_name(app_name))
        transaction.processes_touched = True
        await start_release_processes(
            self.settings, root, config, runtime_env, log_path, python_binary=selected.python_binary
        )
        return selected.version

    async def _set_pm2_name(self, app_id: int, pm2_name: str | None) -> None:
        async with self.session_factory() as db:
            app = await db.get(App, app_id)
            if app is not None:
                app.pm2_name = pm2_name
                await db.commit()

    async def _rollback(
        self, app_id: int, log_path: Path, transaction: _DeployTransaction, error: BaseException,
    ) -> bool:
        """Undo the deploy and set the app status to store. Return True when a previous version came back."""
        root = transaction.root
        append_log(log_path, f"\n[error] Deploy en echec: {redact_text(str(error)) or type(error).__name__}\n")
        if not transaction.swapped:
            # Nothing was replaced: put back the port and the processes that were stopped.
            await self._restore_port(app_id, transaction.previous_port)
            await run_file_operation(_discard_backups, transaction, log_path)
            if transaction.was_running:
                restarted = await self._restart_previous(root, log_path)
                transaction.failure_status = "running" if restarted else "crashed"
            return False
        if transaction.checkout_backup is None:
            append_log(log_path, "Premier deploy en echec: aucune version precedente a restaurer.\n")
            transaction.failure_status = "crashed"
            await run_file_operation(_discard_backups, transaction, log_path)
            if transaction.processes_touched:
                await self._stop_new_processes(app_id, log_path)
            return False

        append_log(log_path, "Restauration de la version precedente.\n")
        if transaction.processes_touched:
            # Removes every process of the new ecosystem, including new extra processes.
            try:
                await delete_process(self.settings, pm2_process_name(transaction.app_name), log_path)
            except RuntimeError as exc:
                append_log(log_path, f"Suppression des process du deploy echoue ignoree: {exc}\n")
        await run_file_operation(_restore_files, transaction, log_path)
        if transaction.detached_paths:
            # The reset unlinked the kept paths of the previous code: link them again to the (emptied) data/.
            await run_file_operation(prepare_persistent_paths, root, root / "current", transaction.detached_paths, log_path)
        await self._restore_node_environment(root, log_path)
        await self._restore_port(app_id, transaction.previous_port)
        await self._set_pm2_name(app_id, transaction.previous_pm2_name)
        append_log(
            log_path,
            "Code, venv et configuration PM2 precedents restaures. Le dossier persistant (data/) ne revient "
            "pas en arriere: utilise le snapshot pre-deploy si une migration les a modifiees.\n",
        )
        if transaction.was_running:
            restarted = await self._restart_previous(root, log_path)
            transaction.failure_status = "running" if restarted else "crashed"
        elif transaction.previous_status in {"running", "finished", "deploying"}:
            transaction.failure_status = "stopped"
        return True

    async def _restart_previous(self, root: Path, log_path: Path) -> bool:
        append_log(log_path, "Redemarrage de la version precedente.\n")
        try:
            await start_or_reload_ecosystem(self.settings, root / ".nodock" / "ecosystem.config.json", log_path)
        except (RuntimeError, OSError, ValueError) as exc:
            append_log(log_path, f"[error] Redemarrage de la version precedente impossible: {redact_text(str(exc))}\n")
            return False
        return True

    async def _stop_new_processes(self, app_id: int, log_path: Path) -> None:
        async with self.session_factory() as db:
            app = await db.get(App, app_id)
            pm2_name = app.pm2_name if app else None
        if not pm2_name:
            return
        try:
            await stop_app_processes(self.settings, pm2_name, log_path)
        except RuntimeError as exc:
            append_log(log_path, f"Arret des process du deploy echoue impossible: {exc}\n")

    async def _restore_node_environment(self, root: Path, log_path: Path) -> None:
        marker = root / ".nodock" / "node-runtime.json"
        try:
            binary = json.loads(marker.read_text(encoding="utf-8"))["binary"] if marker.exists() else None
            if binary:
                await run_file_operation(ensure_node_environment, root, binary)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            append_log(log_path, f"Restauration de l'environnement Node impossible: {exc}\n")

    async def _restore_port(self, app_id: int, port: int | None) -> None:
        async with self.port_allocator.lock:
            async with self.session_factory() as db:
                app = await db.get(App, app_id)
                if app is None or app.port == port:
                    return
                if port is not None:
                    taken = (await db.execute(select(App.id).where(App.port == port, App.id != app_id))).scalar_one_or_none()
                    if taken is not None:
                        return
                app.port = port
                try:
                    await db.commit()
                except IntegrityError:
                    await db.rollback()

    async def recover_interrupted_deploys(self) -> list[str]:
        """At startup, settle the deploys a NoDock crash cut short; return the names of those apps.

        Such a deploy left `.before-deploy-<token>*` copies and an unfinished deployment row. A deploy
        already recorded only loses its copies. Otherwise the previous current/, venv and PM2/runtime
        files come back (data/ is never touched) and the previous processes restart when the desired
        state says running; without a previous version the app is marked crashed. Run before
        `JobRunner.mark_interrupted_jobs`, which then handles every other interrupted job.
        """
        async with self.session_factory() as db:
            apps = [(row.id, row.name) for row in (await db.execute(select(App))).scalars()]
        recovered: list[str] = []
        for app_id, app_name in apps:
            try:
                transaction = await run_file_operation(_leftover_transaction, app_root(self.settings, app_name), app_name)
                if transaction is None:
                    continue
                async with self.session_factory() as db:
                    deployment = (await db.execute(
                        select(Deployment)
                        .where(Deployment.app_id == app_id)
                        .order_by(Deployment.started_at.desc(), Deployment.id.desc())
                        .limit(1)
                    )).scalar_one_or_none()
                # A finished deploy whose copies remain is a failed rollback: they stay for a manual restore.
                if deployment is None or deployment.status not in UNFINISHED_DEPLOYMENT_STATUSES:
                    continue
                await self._recover_deploy(app_id, deployment, transaction)
                recovered.append(app_name)
            except Exception:  # one app must not prevent NoDock from starting
                logger.exception("Reprise du deploy interrompu de %s impossible", app_name)
        return recovered

    async def _recover_deploy(self, app_id: int, deployment: Deployment, transaction: _DeployTransaction) -> None:
        root = transaction.root
        log_path = (
            Path(deployment.log_path) if deployment.log_path
            else self.settings.logs_dir / "jobs" / f"recovery-{transaction.app_name}.log"
        )
        log_path.parent.mkdir(parents=True, exist_ok=True)
        append_log(log_path, f"\n[error] {INTERRUPTED_MESSAGE}. Reprise au redemarrage de NoDock.\n")
        state = load_deployed_state(root)
        started_at = _as_utc(deployment.started_at)
        if state is not None and state.deployed_at is not None and started_at is not None and state.deployed_at >= started_at:
            # Step 5 had begun: the new version is recorded, only its kept-aside copies remain.
            append_log(log_path, "Le deploy etait enregistre : la nouvelle version reste en place.\n")
            await run_file_operation(_discard_backups, transaction, log_path)
            await self._settle_interrupted(
                app_id, deployment, deployment_status="success", app_status=None, error=None,
                deployed_at=state.deployed_at,
            )
            return
        try:
            app_status, deployment_status, error = await self._undo_interrupted(app_id, transaction, state, log_path)
        except Exception as exc:
            app_status, deployment_status = "crashed", "failed"
            error = (
                f"{INTERRUPTED_MESSAGE} - restauration impossible : {redact_text(str(exc)) or type(exc).__name__}. "
                f"Copies conservees dans {root}/{BACKUP_PREFIX}{transaction.token}*."
            )
        append_log(log_path, f"[error] {error}\n")
        await self._settle_interrupted(
            app_id, deployment, deployment_status=deployment_status, app_status=app_status, error=error,
        )

    async def _undo_interrupted(
        self, app_id: int, transaction: _DeployTransaction, state: DeployedState | None, log_path: Path,
    ) -> tuple[str, str, str]:
        """Put the previous version back; return the app status, the deployment status and the message."""
        root = transaction.root
        if transaction.checkout_backup is not None:
            # Interrupted after the swap: undo it like `_rollback`, from what the copies on disk tell.
            append_log(log_path, "Restauration de la version precedente.\n")
            try:
                await delete_process(self.settings, pm2_process_name(transaction.app_name), log_path)
            except RuntimeError as exc:
                append_log(log_path, f"Suppression des process du deploy interrompu ignoree: {exc}\n")
            await run_file_operation(_restore_files, transaction, log_path)
            await run_file_operation(relink_deployed_paths, root, log_path)
            await self._restore_node_environment(root, log_path)
            previous = load_deployed_state(root)
            if previous is not None and previous.config.port is not None:
                await self._restore_port(app_id, previous.config.port)
            append_log(
                log_path, "Code, venv et configuration PM2 precedents restaures. Dossier persistant (data/) inchange.\n",
            )
            deployment_status, message = "rolled_back", INTERRUPTED_RESTORED_MESSAGE
        elif state is not None and (root / "current").is_dir():
            # Interrupted before the swap: current/, venv and PM2 files are still the deployed version.
            await run_file_operation(_discard_backups, transaction, log_path)
            deployment_status, message = "failed", INTERRUPTED_KEPT_MESSAGE
        else:
            await run_file_operation(_discard_backups, transaction, log_path)
            await self._stop_new_processes(app_id, log_path)
            return "crashed", "failed", INTERRUPTED_LOST_MESSAGE
        if not read_desired_state(root):
            return "stopped", deployment_status, message
        restarted = await self._restart_previous(root, log_path)
        return ("running" if restarted else "crashed"), deployment_status, message

    async def _settle_interrupted(
        self, app_id: int, deployment: Deployment, *, deployment_status: str, app_status: str | None,
        error: str | None, deployed_at: datetime | None = None,
    ) -> None:
        """Close the deployment row and its job; app_status None leaves the app to `mark_interrupted_jobs`."""
        now = _utcnow()
        async with self.session_factory() as db:
            row = await db.get(Deployment, deployment.id)
            if row is not None:
                row.status = deployment_status
                row.finished_at = now
            app = await db.get(App, app_id)
            if app is not None:
                if app_status is not None:
                    app.status = app_status
                if deployed_at is not None:
                    app.last_deployed_at = deployed_at
            if deployment.log_path:
                jobs = (await db.execute(
                    select(Job).where(
                        Job.related_app_id == app_id, Job.log_path == deployment.log_path,
                        Job.status.in_(("queued", "running")),
                    )
                )).scalars()
                for job in jobs:
                    job.status = "failed" if error else "success"
                    job.error = error
                    job.finished_at = now
            await db.commit()


async def _prune_deployments(db: AsyncSession, app_id: int) -> None:
    stale = (await db.execute(
        select(Deployment)
        .where(Deployment.app_id == app_id)
        .order_by(Deployment.started_at.desc(), Deployment.id.desc())
        .offset(DEPLOYMENT_HISTORY_LIMIT)
    )).scalars().all()
    for row in stale:
        await db.delete(row)
    if stale:
        await db.commit()


def _utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite returns the stored UTC times without their timezone."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _replace_checkout(checkout: Path, current: Path, root: Path, token: str, plans: Path) -> Path | None:
    """Move the plan checkout to current/; return where the previous current/ was kept."""
    ensure_inside(checkout, plans)
    ensure_inside(current, root)
    backup = root / f"{BACKUP_PREFIX}{token}"
    had_previous = current.exists() or current.is_symlink()
    if had_previous:
        current.rename(backup)
    try:
        checkout.rename(current)
    except BaseException:
        if had_previous:
            backup.rename(current)
        raise
    return backup if had_previous else None


def _backup_state_files(root: Path, token: str) -> Path:
    state_dir = root / ".nodock"
    backup = root / f"{BACKUP_PREFIX}{token}-state"
    ensure_inside(backup, root)
    backup.mkdir(mode=0o700)
    for name in STATE_FILES:
        source = state_dir / name
        if source.is_file() and not source.is_symlink():
            shutil.copy2(source, backup / name)
    return backup


def _link_copy(source: Path, target: Path) -> Path:
    """Copy a tree with hard links: instant, and pip replaces files instead of editing them in place."""
    ensure_inside(target, source.parent)
    try:
        shutil.copytree(source, target, symlinks=True, copy_function=os.link)
    except OSError:
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(source, target, symlinks=True)
    return target


def _restore_files(transaction: _DeployTransaction, log_path: Path) -> None:
    root = transaction.root
    current = root / "current"
    if transaction.checkout_backup is not None:
        _remove_path(current, root)
        transaction.checkout_backup.rename(current)
        transaction.checkout_backup = None
    if transaction.venv_backup is not None:
        _remove_path(root / "venv", root)
        transaction.venv_backup.rename(root / "venv")
        transaction.venv_backup = None
    if transaction.state_backup is not None:
        for name in STATE_FILES:
            saved = transaction.state_backup / name
            target = root / ".nodock" / name
            if saved.is_file():
                os.replace(saved, target)
            elif name not in OPTIONAL_STATE_FILES:
                target.unlink(missing_ok=True)
        _remove_tree(transaction.state_backup, root, log_path)
        transaction.state_backup = None


def _discard_backups(transaction: _DeployTransaction, log_path: Path) -> None:
    for path in transaction.backup_paths:
        _remove_tree(path, transaction.root, log_path)
    transaction.venv_backup = transaction.state_backup = None


def _leftover_transaction(root: Path, app_name: str) -> _DeployTransaction | None:
    """The newest deploy whose kept-aside copies (see `_activate`) are still in the app folder."""
    newest: dict[str, float] = {}
    for path in root.glob(f"{BACKUP_PREFIX}*"):
        match = BACKUP_NAME_RE.fullmatch(path.name)
        if match:
            token = match["token"]
            newest[token] = max(newest.get(token, 0.0), path.lstat().st_mtime)
    if not newest:
        return None
    token = max(newest, key=newest.__getitem__)

    def kept(suffix: str) -> Path | None:
        path = root / f"{BACKUP_PREFIX}{token}{suffix}"
        return path if path.exists() or path.is_symlink() else None

    checkout_backup = kept("")
    return _DeployTransaction(
        root=root, token=token, previous_port=None, previous_pm2_name=None, previous_status="deploying",
        app_name=app_name, swapped=checkout_backup is not None, checkout_backup=checkout_backup,
        venv_backup=kept("-venv"), state_backup=kept("-state"),
    )


def _resolved_runtime_for_cache(plan: DeployPlan) -> str | None:
    """Runtime the DB cache shows after a deploy whose prepared runtime was "auto" (SPEC S3)."""
    prepared = plan.prepared_config.runtime_type if plan.prepared_config else "auto"
    if prepared in CONCRETE_RUNTIMES or plan.config.runtime_type not in CONCRETE_RUNTIMES:
        return None
    return plan.config.runtime_type


def _sweep_stale_backups(root: Path, token: str, log_path: Path) -> None:
    """Remove copies left by a deploy interrupted by a NoDock crash (a snapshot covers that deploy)."""
    for path in root.glob(f"{BACKUP_PREFIX}*"):
        if not path.name.startswith(f"{BACKUP_PREFIX}{token}"):
            append_log(log_path, f"Suppression d'une copie de deploy abandonnee: {path.name}\n")
            _remove_tree(path, root, log_path)


def _remove_tree(path: Path, root: Path, log_path: Path) -> None:
    try:
        _remove_path(path, root)
    except OSError as exc:
        append_log(log_path, f"Suppression impossible ({path.name}): {exc}\n")


def _remove_path(path: Path, root: Path) -> None:
    ensure_inside(path, root)
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        remove_tree(path)
