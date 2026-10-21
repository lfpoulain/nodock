"""Startup recovery of a deploy interrupted by a NoDock crash (simulated on disk)."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

from nodock.config import get_settings
from nodock.database import create_engine, create_session_factory, init_db
from nodock.models import App, Deployment, Job
from nodock.services.app_config import AppConfig
from nodock.services.deploy import (
    BACKUP_PREFIX,
    INTERRUPTED_KEPT_MESSAGE,
    INTERRUPTED_LOST_MESSAGE,
    INTERRUPTED_RESTORED_MESSAGE,
    DeployService,
)
from nodock.services.deployed_state import record_deployed_state
from nodock.services.jobs import JobRunner
from nodock.services.pm2 import read_desired_state, record_desired_state

TOKEN = "ab" * 16


class InterruptedDeployRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temporary.name))
        self.engine = create_engine(self.settings)
        self.factory = create_session_factory(self.engine)
        await init_db(self.engine)
        self.root = self.settings.apps_dir / "sample-app"
        self.current = self.root / "current"
        self.state_dir = self.root / ".nodock"
        self.state_dir.mkdir(parents=True)
        self.data = self.root / "data" / "uploads"
        self.data.mkdir(parents=True)
        (self.data / "state.txt").write_text("user-data")
        self.config = AppConfig(
            path=self.root / "nodock.yml", name="sample-app", runtime_type="node", start_command="node main.js",
            storage_paths=("uploads",), port=18423,
        )
        self.log = self.settings.logs_dir / "jobs" / "deploy.log"
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.started = datetime.now(tz=timezone.utc)
        async with self.factory() as db:
            app = App(name="sample-app", runtime_type="node", status="deploying", port=18500, pm2_name="nodock-sample-app")
            db.add(app)
            await db.commit()
            self.app_id = app.id
            db.add(Deployment(
                app_id=app.id, status="running", trigger="manual", log_path=str(self.log), started_at=self.started,
            ))
            db.add(Job(kind="deploy", title="Deploy", status="running", related_app_id=app.id, log_path=str(self.log)))
            await db.commit()
        self.service = DeployService(self.settings, self.factory)
        self.deleted = AsyncMock()
        self.restarts = AsyncMock()
        self.stopped = AsyncMock(return_value=False)

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temporary.cleanup()

    def previous_version(self):
        """The deployed version, as the deploy found it."""
        self.current.mkdir()
        (self.current / "main.js").write_text("v1")
        (self.current / "uploads").symlink_to(self.data, target_is_directory=True)
        (self.root / "venv").mkdir()
        (self.root / "venv" / "marker").write_text("venv-v1")
        (self.state_dir / "ecosystem.config.json").write_text('{"version": 1}')
        record_deployed_state(
            self.root, self.config, {"MODE": "live"}, commit_hash="a" * 40,
            deployed_at=self.started - timedelta(hours=1),
        )

    def keep_aside(self, *, venv=True):
        """`_activate` up to the swap: copies of the state files and venv."""
        backup = self.root / f"{BACKUP_PREFIX}{TOKEN}-state"
        backup.mkdir()
        for name in ("ecosystem.config.json", "desired-state.json"):
            if (self.state_dir / name).exists():
                (backup / name).write_text((self.state_dir / name).read_text())
        if venv and (self.root / "venv").is_dir():
            copy = self.root / f"{BACKUP_PREFIX}{TOKEN}-venv"
            copy.mkdir()
            (copy / "marker").write_text("venv-v1")

    def swap(self):
        """The swap and the start of the install, then NoDock dies."""
        if self.current.exists():
            self.current.rename(self.root / f"{BACKUP_PREFIX}{TOKEN}")
        self.current.mkdir()
        (self.current / "main.js").write_text("v2")
        (self.current / "uploads").symlink_to(self.data, target_is_directory=True)
        (self.root / "venv").mkdir(exist_ok=True)
        (self.root / "venv" / "marker").write_text("venv-v2")
        (self.state_dir / "ecosystem.config.json").write_text('{"version": 2}')

    async def recover(self):
        with (
            patch("nodock.services.deploy.delete_process", new=self.deleted),
            patch("nodock.services.deploy.start_or_reload_ecosystem", new=self.restarts),
            patch("nodock.services.deploy.stop_app_processes", new=self.stopped),
        ):
            return await self.service.recover_interrupted_deploys()

    async def rows(self):
        async with self.factory() as db:
            return (
                await db.get(App, self.app_id),
                (await db.execute(select(Deployment))).scalar_one(),
                (await db.execute(select(Job))).scalar_one(),
            )

    def assert_data_untouched(self):
        self.assertEqual((self.data / "state.txt").read_text(), "user-data")
        self.assertEqual((self.current / "uploads" / "state.txt").read_text(), "user-data")

    async def test_crash_after_swap_restores_and_restarts_the_previous_version(self):
        self.previous_version()
        record_desired_state(self.root, running=True)
        self.keep_aside()
        self.swap()

        self.assertEqual(await self.recover(), ["sample-app"])

        self.assertEqual((self.current / "main.js").read_text(), "v1")
        self.assertEqual((self.root / "venv" / "marker").read_text(), "venv-v1")
        self.assertEqual(json.loads((self.state_dir / "ecosystem.config.json").read_text()), {"version": 1})
        self.assertFalse(list(self.root.glob(f"{BACKUP_PREFIX}*")))
        self.assert_data_untouched()
        self.deleted.assert_awaited_once()
        self.restarts.assert_awaited_once()
        app, deployment, job = await self.rows()
        self.assertEqual((app.status, app.port), ("running", 18423))
        self.assertEqual(deployment.status, "rolled_back")
        self.assertIsNotNone(deployment.finished_at)
        self.assertEqual((job.status, job.error), ("failed", INTERRUPTED_RESTORED_MESSAGE))
        self.assertIn(INTERRUPTED_RESTORED_MESSAGE, self.log.read_text())

        # Settled once: the interrupted-job sweep leaves it alone and a second start does nothing.
        await JobRunner(self.settings, self.factory).mark_interrupted_jobs()
        self.assertEqual(await self.recover(), [])
        app, _, job = await self.rows()
        self.assertEqual((app.status, job.error), ("running", INTERRUPTED_RESTORED_MESSAGE))

    async def test_previous_version_stays_stopped_when_it_should_not_run(self):
        self.previous_version()
        record_desired_state(self.root, running=False)
        self.keep_aside()
        self.swap()
        await self.recover()
        self.assertEqual((self.current / "main.js").read_text(), "v1")
        self.restarts.assert_not_awaited()
        app, deployment, _ = await self.rows()
        self.assertEqual((app.status, deployment.status), ("stopped", "rolled_back"))

    async def test_stopped_app_stays_stopped_after_a_crash_once_the_new_version_started(self):
        self.previous_version()
        record_desired_state(self.root, running=False)
        self.keep_aside()
        self.swap()
        record_desired_state(self.root, running=True)  # The new version had started when NoDock died.
        await self.recover()
        self.restarts.assert_not_awaited()
        app, _, _ = await self.rows()
        self.assertEqual(app.status, "stopped")
        self.assertIs(read_desired_state(self.root), False)

    async def test_crash_before_swap_keeps_and_restarts_the_deployed_version(self):
        self.previous_version()
        record_desired_state(self.root, running=True)
        self.keep_aside()
        await self.recover()
        self.assertEqual((self.current / "main.js").read_text(), "v1")
        self.assertEqual((self.root / "venv" / "marker").read_text(), "venv-v1")
        self.assertFalse(list(self.root.glob(f"{BACKUP_PREFIX}*")))
        self.deleted.assert_not_awaited()
        self.restarts.assert_awaited_once()
        app, deployment, job = await self.rows()
        self.assertEqual((app.status, deployment.status, job.error), ("running", "failed", INTERRUPTED_KEPT_MESSAGE))

    async def test_interrupted_first_deploy_is_marked_crashed(self):
        self.keep_aside()
        self.swap()
        await self.recover()
        self.assertEqual((self.current / "main.js").read_text(), "v2")
        self.assertFalse(list(self.root.glob(f"{BACKUP_PREFIX}*")))
        self.assert_data_untouched()
        self.stopped.assert_awaited_once()
        self.restarts.assert_not_awaited()
        app, deployment, job = await self.rows()
        self.assertEqual((app.status, deployment.status), ("crashed", "failed"))
        self.assertEqual((job.status, job.error), ("failed", INTERRUPTED_LOST_MESSAGE))

    async def test_failed_restore_keeps_the_copies_and_says_so(self):
        self.previous_version()
        self.keep_aside()
        self.swap()
        with patch("nodock.services.deploy._restore_files", side_effect=OSError("disque plein")):
            await self.recover()
        self.assertTrue((self.root / f"{BACKUP_PREFIX}{TOKEN}").is_dir())
        app, deployment, job = await self.rows()
        self.assertEqual((app.status, deployment.status), ("crashed", "failed"))
        self.assertIn("restauration impossible : disque plein", job.error)
        self.assertIn(f"{BACKUP_PREFIX}{TOKEN}", job.error)

    async def test_deploy_recorded_before_the_crash_keeps_the_new_version(self):
        self.previous_version()
        self.keep_aside()
        self.swap()
        record_deployed_state(self.root, self.config, {}, commit_hash="b" * 40)
        await self.recover()
        self.assertEqual((self.current / "main.js").read_text(), "v2")
        self.assertFalse(list(self.root.glob(f"{BACKUP_PREFIX}*")))
        self.restarts.assert_not_awaited()
        app, deployment, job = await self.rows()
        self.assertEqual((deployment.status, job.status, job.error), ("success", "success", None))
        self.assertIsNotNone(app.last_deployed_at)
        self.assertEqual(app.status, "deploying")  # left to the PM2 reading of mark_interrupted_jobs

    async def test_copies_of_a_finished_deploy_are_left_alone(self):
        self.previous_version()
        self.keep_aside()
        self.swap()
        async with self.factory() as db:
            (await db.execute(select(Deployment))).scalar_one().status = "failed"
            await db.commit()
        self.assertEqual(await self.recover(), [])
        self.assertEqual((self.current / "main.js").read_text(), "v2")
        self.assertTrue((self.root / f"{BACKUP_PREFIX}{TOKEN}").is_dir())

    async def test_apps_without_copies_are_untouched(self):
        self.previous_version()
        self.assertEqual(await self.recover(), [])
        app, deployment, _ = await self.rows()
        self.assertEqual((app.status, deployment.status), ("deploying", "running"))
