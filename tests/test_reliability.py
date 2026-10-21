from __future__ import annotations

import asyncio
import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

from nodock.config import get_settings
from nodock.database import create_engine, create_session_factory, init_db
from nodock.models import App, Deployment, Job, Snapshot
from nodock.services.app_config import AppConfig, write_app_config
from nodock.services.deploy import DeployService
from nodock.services.deploy_plan import DeployPlanService
from nodock.services.file_io import atomic_write_text
from nodock.services.jobs import JobRunner, append_log, capture_command, host_env, run_command
from nodock.services.pm2 import PM2Error, wait_for_running_processes
from nodock.services.snapshots import SnapshotOptions, create_manual_snapshot, restore_snapshot
from nodock.services.node_runtimes import scan_node_versions
from tests.runtime_fixtures import seed_node_runtime


class ReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temporary.name))
        self.engine = create_engine(self.settings)
        self.factory = create_session_factory(self.engine)
        await init_db(self.engine)
        seed_node_runtime(self.settings)
        async with self.factory() as db:
            await scan_node_versions(self.settings, db)
        source = Path(self.temporary.name) / "source"
        source.mkdir()
        (source / "main.js").write_text("original-code")
        for args in (
            ["init", "-b", "main"], ["config", "user.name", "NoDock Tests"],
            ["config", "user.email", "tests@nodock.local"], ["add", "."], ["commit", "-m", "fixture"],
        ):
            subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True)
        self.root = self.settings.apps_dir / "sample-app"
        self.current = self.root / "current"
        self.current.mkdir(parents=True)
        (self.current / "main.js").write_text("original-code")
        self.data = self.root / "data" / "uploads"
        self.data.mkdir(parents=True)
        (self.data / "state.txt").write_text("user-data")
        (self.current / "uploads").symlink_to(self.data, target_is_directory=True)
        self.config = AppConfig(
            path=self.root / "nodock.yml",
            name="sample-app",
            runtime_type="node",
            source_url=str(source),
            start_command="node main.js",
            storage_paths=("uploads",),
            port=18423,
        )
        write_app_config(self.config)
        async with self.factory() as db:
            app = App(
                name=self.config.name,
                runtime_type="node",
                start_command=self.config.start_command,
                port=self.config.port,
            )
            db.add(app)
            await db.commit()
            self.app_id = app.id
        self.log = self.settings.logs_dir / "test.log"

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temporary.cleanup()

    async def reset_plan(self, settings):
        service = DeployPlanService(settings)
        plan = await service.build(self.config, {}, trigger="manual-clean-data", reset_data=True, log_path=self.log)
        service.claim(plan)
        return plan

    async def test_reset_keeps_original_data_in_snapshot_even_if_retention_disabled(self):
        settings = replace(self.settings, snapshot_predeploy_retention=0)
        direct = self.root / "data/direct.sqlite"
        direct.write_bytes(b"original database")
        plan = await self.reset_plan(settings)
        with patch("nodock.services.lifecycle.prepare_runtime_env", new=AsyncMock(side_effect=RuntimeError("install failed"))):
            with self.assertRaisesRegex(RuntimeError, "version precedente restauree. Cause: install failed"):
                await DeployService(settings, self.factory).deploy_app(self.app_id, self.log, plan=plan, reset_data=True)
        async with self.factory() as db:
            snapshot = (await db.execute(select(Snapshot))).scalar_one()
            deployment = (await db.execute(select(Deployment))).scalar_one()
            self.assertEqual(deployment.status, "rolled_back")
        # The previous code is back; the emptied data stays recoverable from the forced snapshot.
        self.assertEqual((self.current / "main.js").read_text(), "original-code")
        self.assertTrue((self.current / "uploads").is_symlink())
        self.assertFalse((self.root / ".nodock/deployed-state.json").exists())
        with zipfile.ZipFile(snapshot.archive_path) as archive:
            self.assertEqual(archive.read("data/uploads/state.txt"), b"user-data")
            self.assertEqual(archive.read("data/direct.sqlite"), b"original database")
        self.assertFalse(direct.exists())

    async def test_failed_stop_prevents_snapshot_and_file_changes(self):
        async with self.factory() as db:
            app = await db.get(App, self.app_id)
            app.pm2_name = "nodock-sample-app"
            await db.commit()
        plan = await self.reset_plan(self.settings)
        with patch("nodock.services.deploy.stop_app_processes", new=AsyncMock(side_effect=PM2Error("stop failed"))):
            with self.assertRaises(PM2Error):
                await DeployService(self.settings, self.factory).deploy_app(self.app_id, self.log, plan=plan, reset_data=True)
        self.assertEqual((self.data / "state.txt").read_text(), "user-data")
        self.assertEqual((self.current / "main.js").read_text(), "original-code")

    async def test_failed_snapshot_preserves_data(self):
        plan = await self.reset_plan(self.settings)
        with patch(
            "nodock.services.deploy.create_pre_deploy_snapshot", new=AsyncMock(side_effect=OSError("disk full"))
        ):
            with self.assertRaises(OSError):
                await DeployService(self.settings, self.factory).deploy_app(self.app_id, self.log, plan=plan, reset_data=True)
        self.assertEqual((self.data / "state.txt").read_text(), "user-data")

    async def test_snapshot_uses_deployed_config_and_env_not_pending_edits(self):
        from nodock.services.deployed_state import record_deployed_state

        record_deployed_state(self.root, self.config, {"MODE": "live"}, commit_hash="a" * 40)
        write_app_config(replace(self.config, start_command="node next.js", source_branch="next"))
        (self.root / ".env").write_text("MODE=pending\n")
        sid = await self.snapshot()
        async with self.factory() as db:
            snapshot = await db.get(Snapshot, sid)
        with zipfile.ZipFile(snapshot.archive_path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        self.assertIn("command: node main.js", manifest["app_config_yaml"])
        self.assertIn("branch: main", manifest["app_config_yaml"])
        self.assertEqual(manifest["commit_hash"], "a" * 40)
        self.assertEqual(snapshot.commit_hash, "a" * 40)
        self.assertIn("live", str(manifest["env"]))
        self.assertNotIn("pending", str(manifest["env"]))

    async def test_env_rename_preserves_values_and_rejects_reserved_paths(self):
        from nodock.services.app_config import parse_app_config_text

        (self.root / ".env").write_text("MODE=keep\n")
        write_app_config(replace(self.config, env_file="config/.env.production"))
        self.assertEqual((self.root / "config/.env.production").read_text(), "MODE=keep\n")
        for value in ["current/.env", "nodock.yml", "snapshots/secret", "folder/"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_app_config_text(self.config.path, f"env_file: {value}\n")

    async def test_restore_preserves_the_snapshot_revision_instead_of_the_latest_deploy(self):
        from nodock.services.deployed_state import record_deployed_state

        record_deployed_state(self.root, self.config, {}, commit_hash="a" * 40)
        sid = await self.snapshot()
        record_deployed_state(self.root, self.config, {}, commit_hash="b" * 40)
        with (
            patch("nodock.services.snapshots.stop_app_processes", new=AsyncMock(return_value=False)),
            patch("nodock.services.snapshots.run_lifecycle_command", new=AsyncMock()),
            patch("nodock.services.lifecycle.start_process", new=AsyncMock(return_value="nodock-sample-app")),
            patch("nodock.services.snapshots.read_process_status", new=AsyncMock(return_value="running")),
        ):
            await restore_snapshot(
                settings=self.settings, session_factory=self.factory, app_id=self.app_id,
                snapshot_id=sid, log_path=self.log,
            )
        marker = json.loads((self.root / ".nodock/deployed-state.json").read_text())
        self.assertEqual(marker["commit_hash"], "a" * 40)

    async def test_restore_keeps_the_run_mode_and_schedule_of_a_cron_app(self):
        from nodock.services.deployed_state import record_deployed_state

        scheduled = replace(self.config, run_mode="cron", cron="0 3 * * *")
        record_deployed_state(self.root, scheduled, {}, commit_hash="a" * 40)
        sid = await self.snapshot()
        start = AsyncMock(return_value="nodock-sample-app")
        with (
            patch("nodock.services.snapshots.stop_app_processes", new=AsyncMock(return_value=True)),
            patch("nodock.services.snapshots.run_lifecycle_command", new=AsyncMock()),
            patch("nodock.services.lifecycle.start_process", new=start),
            patch("nodock.services.snapshots.read_process_status", new=AsyncMock(return_value="finished")),
        ):
            await restore_snapshot(
                settings=self.settings, session_factory=self.factory, app_id=self.app_id,
                snapshot_id=sid, log_path=self.log,
            )
        self.assertEqual((start.await_args.kwargs["run_mode"], start.await_args.kwargs["cron"]), ("cron", "0 3 * * *"))
        async with self.factory() as db:
            self.assertEqual((await db.get(App, self.app_id)).status, "finished")

    async def test_explicit_missing_python_never_falls_back_to_default(self):
        from nodock.models import PythonVersion
        from nodock.services.runtimes import get_python_binary

        async with self.factory() as db:
            db.add(PythonVersion(version="3.14.1", binary_path="/fixture/python", installed=True, is_default=True))
            await db.commit()
            with self.assertRaisesRegex(RuntimeError, "3.1 n'est pas installe"):
                await get_python_binary(db, "3.1")
            self.assertEqual(await get_python_binary(db, None), "/fixture/python")

    async def snapshot(self, **kwargs):
        return await create_manual_snapshot(
            settings=self.settings,
            session_factory=self.factory,
            app_id=self.app_id,
            name="test",
            description="",
            log_path=self.log,
            **kwargs,
        )

    async def test_snapshot_excludes_custom_env_and_is_private(self):
        self.config = replace(self.config, env_file=".env.production")
        write_app_config(self.config)
        (self.root / ".env.production").write_text("API_TOKEN=synthetic-secret\n")
        (self.current / ".env.production").write_text("API_TOKEN=synthetic-secret\n")
        old_umask = os.umask(0o022)
        try:
            sid = await self.snapshot(options=SnapshotOptions(include_env=False))
        finally:
            os.umask(old_umask)
        async with self.factory() as db:
            row = await db.get(Snapshot, sid)
        path = Path(row.archive_path)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with zipfile.ZipFile(path) as archive:
            self.assertNotIn("code/.env.production", archive.namelist())
            self.assertIsNone(json.loads(archive.read("manifest.json"))["env"])

    async def test_snapshot_restores_data_written_directly_in_app_data(self):
        from nodock.services.snapshot_archive import extract_snapshot_data

        direct = self.root / "data" / "direct.sqlite"
        direct.write_bytes(b"original database")
        (self.root / "data" / "empty").mkdir()
        sid = await self.snapshot()
        async with self.factory() as db:
            snapshot = await db.get(Snapshot, sid)
        with zipfile.ZipFile(snapshot.archive_path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(archive.read("data/direct.sqlite"), b"original database")
        direct.write_bytes(b"new database")
        (self.root / "data" / "new-file").write_text("later")
        extract_snapshot_data(Path(snapshot.archive_path), self.root, manifest, self.log)
        self.assertEqual(direct.read_bytes(), b"original database")
        self.assertTrue((self.root / "data" / "empty").is_dir())
        self.assertFalse((self.root / "data" / "new-file").exists())

    async def test_legacy_snapshot_keeps_unlisted_data(self):
        from nodock.services.snapshot_archive import extract_snapshot_data

        direct = self.root / "data" / "direct.sqlite"
        direct.write_bytes(b"keep")
        path = self.root / "legacy.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("data/uploads/state.txt", "legacy data")
        extract_snapshot_data(path, self.root, {"storage": {"paths": ["uploads"]}}, self.log)
        self.assertEqual(direct.read_bytes(), b"keep")
        self.assertEqual((self.data / "state.txt").read_text(), "legacy data")

    async def test_failed_restore_rolls_back_code_data_and_config_after_stopping(self):
        sid = await self.snapshot()
        (self.current / "main.js").write_text("latest-code")
        (self.data / "state.txt").write_text("latest-data")
        events = []

        async def stop(*args, **kwargs):
            events.append("stop")
            return False

        async def failed_start(**kwargs):
            events.append("start")
            self.assertEqual(events[0], "stop")
            self.assertEqual((self.current / "main.js").read_text(), "original-code")
            self.assertEqual((self.data / "state.txt").read_text(), "user-data")
            raise PM2Error("application crashed")

        with (
            patch("nodock.services.snapshots.stop_app_processes", new=stop),
            patch("nodock.services.snapshots.run_lifecycle_command", new=AsyncMock()),
            patch("nodock.services.lifecycle.start_process", new=failed_start),
        ):
            with self.assertRaises(PM2Error):
                await restore_snapshot(
                    settings=self.settings,
                    session_factory=self.factory,
                    app_id=self.app_id,
                    snapshot_id=sid,
                    log_path=self.log,
                )
        self.assertEqual(events, ["stop", "start", "stop"])
        self.assertEqual((self.current / "main.js").read_text(), "latest-code")
        self.assertEqual((self.data / "state.txt").read_text(), "latest-data")
        self.assertFalse(list(self.root.glob(".restore-backup-*")))
        async with self.factory() as db:
            self.assertEqual((await db.get(App, self.app_id)).status, "stopped")

    async def test_restart_reconciles_jobs_deployments_and_apps(self):
        async with self.factory() as db:
            app = await db.get(App, self.app_id)
            app.status, app.pm2_name = "deploying", "nodock-sample-app"
            db.add(Job(kind="deploy", title="test", status="running", related_app_id=app.id))
            db.add(Deployment(app_id=app.id, status="running"))
            await db.commit()
        with patch(
            "nodock.services.pm2.read_process_statuses", new=AsyncMock(return_value={"nodock-sample-app": "running"})
        ):
            await JobRunner(self.settings, self.factory).mark_interrupted_jobs()
        async with self.factory() as db:
            self.assertEqual((await db.get(App, self.app_id)).status, "running")
            self.assertEqual((await db.execute(select(Job))).scalar_one().status, "failed")
            self.assertEqual((await db.execute(select(Deployment))).scalar_one().status, "failed")

    async def test_pm2_success_requires_all_processes_running(self):
        with patch("nodock.services.pm2.read_process_status", new=AsyncMock(return_value="crashed")):
            with self.assertRaises(PM2Error):
                await wait_for_running_processes(self.settings, "nodock-sample-app", timeout=0.1, stable_for=0)
        with patch("nodock.services.pm2.read_process_status", new=AsyncMock(return_value="stopped")):
            with self.assertRaises(PM2Error):
                await wait_for_running_processes(self.settings, "nodock-sample-app", timeout=0.01, stable_for=0)
        with patch("nodock.services.pm2.read_process_status", new=AsyncMock(return_value="running")):
            await wait_for_running_processes(self.settings, "nodock-sample-app", timeout=0.1, stable_for=0)

    async def test_log_redacts_commands_at_the_write_boundary(self):
        append_log(self.log, 'Execution install: API_TOKEN="synthetic secret" true\n')
        self.assertNotIn("synthetic", self.log.read_text())
        self.assertIn("<redacted>", self.log.read_text())

    async def test_command_accepts_long_output_lines(self):
        await run_command(args=["python3", "-c", "print('a' * 70000)"], log_path=self.log)
        self.assertIn("a" * 70000, self.log.read_text())

    async def test_captured_command_returns_when_a_daemon_keeps_its_output(self):
        loop = asyncio.get_running_loop()
        started = loop.time()
        code, stdout, _ = await capture_command(["bash", "-c", "sleep 30 & echo listed"], timeout=10)
        self.assertLess(loop.time() - started, 5)
        self.assertEqual((code, stdout.strip()), (0, "listed"))

    async def test_tool_commands_never_inherit_nodock_settings(self):
        leaked = {"NODOCK_ADMIN_PASSWORD": "synthetic", "PYTHONPATH": "/srv/nodock", "PYTHONHOME": "/srv/py"}
        with patch.dict(os.environ, leaked):
            env = host_env()
        self.assertFalse(set(leaked) & set(env))
        self.assertIn("PATH", env)

    async def test_command_returns_when_background_child_keeps_output_open(self):
        # PM2 spawning its daemon behaves like this: the command exits, a child keeps stdout.
        loop = asyncio.get_running_loop()
        started = loop.time()
        await run_command(args=["bash", "-c", "sleep 30 & echo started"], log_path=self.log, timeout=20)
        self.assertLess(loop.time() - started, 10)
        self.assertIn("started", self.log.read_text())
        self.assertIn("sortie detachee", self.log.read_text())

    async def test_command_timeout_stops_process(self):
        # A timeout used to surface as a bare TimeoutError: the job failed with an empty message.
        marker = self.root / "should-not-exist"
        with self.assertRaisesRegex(RuntimeError, "Commande expiree apres 0.05s: bash -c"):
            await run_command(
                args=["bash", "-c", 'sleep 0.5; touch "$1"', "bash", str(marker)], log_path=self.log, timeout=0.05
            )
        await asyncio.sleep(0.6)
        self.assertFalse(marker.exists())

    async def test_logs_drop_terminal_colors_and_redrawn_progress(self):
        append_log(self.log, "\x1b[32m[PM2]\x1b[39m done\r\n10%\r50%\r100%\n\x1b]0;title\x07ok\n")
        self.assertEqual(self.log.read_text(), "[PM2] done\n100%\nok\n")

    async def test_command_never_waits_for_interactive_input(self):
        output = await run_command(args=["bash", "-c", "read -r answer; echo got:$answer"], log_path=self.log, capture=True)
        self.assertEqual(output.strip(), "got:")

    async def test_job_cancelled_before_running_releases_its_resources(self):
        runner = JobRunner(self.settings, self.factory)
        lock = runner._lock_for_app(self.app_id)
        await lock.acquire()
        released, work = AsyncMock(), AsyncMock()
        job = await runner.enqueue(kind="deploy", title="t", related_app_id=self.app_id, work=work, on_skip=released)
        await asyncio.sleep(0)
        await runner.cancel_queued_for_app(self.app_id)
        await asyncio.gather(*runner._tasks, return_exceptions=True)
        lock.release()
        work.assert_not_awaited()
        released.assert_awaited_once()
        async with self.factory() as db:
            self.assertEqual((await db.get(Job, job.id)).status, "cancelled")

    async def test_failed_atomic_write_preserves_previous_content(self):
        path = self.root / "atomic.txt"
        path.write_text("original")
        with patch("nodock.services.file_io.os.replace", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                atomic_write_text(path, "replacement")
        self.assertEqual(path.read_text(), "original")
        self.assertFalse(list(self.root.glob(".atomic.txt-*")))
