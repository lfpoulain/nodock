from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

from nodock.config import get_settings
from nodock.database import create_engine, create_session_factory, init_db
from nodock.models import App, Deployment
from nodock.services.pm2 import PM2Error
from nodock.services.app_config import AppConfig, read_app_config, sync_app_cache_from_config, write_app_config
from nodock.services.app_env import read_local_env_values
from nodock.services.deploy import DeployService, list_deployments
from nodock.services.deploy_plan import MAX_UNCLAIMED_PLANS, DeployPlanService
from nodock.services.deployed_state import load_deployed_state
from nodock.services.git_remote import GitRemoteError
from nodock.services.deploy_preflight import run_deploy_preflight
from nodock.services.node_runtimes import scan_node_versions
from tests.runtime_fixtures import seed_node_runtime


class GitAppTestCase(unittest.IsolatedAsyncioTestCase):
    """A local Git source and a prepared node app named sample."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temp.name) / "nodock")
        self.engine = create_engine(self.settings)
        self.factory = create_session_factory(self.engine)
        await init_db(self.engine)
        seed_node_runtime(self.settings)
        async with self.factory() as db:
            await scan_node_versions(self.settings, db)
        self.source = Path(self.temp.name) / "source"
        self.source.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "NoDock Tests")
        self.git("config", "user.email", "tests@nodock.local")
        self.commit("v1")
        self.root = self.settings.apps_dir / "sample"
        self.config = AppConfig(
            path=self.root / "nodock.yml",
            name="sample",
            source_url=str(self.source),
            source_branch="main",
            runtime_type="node",
            start_command="node main.js",
            port=18423,
        )
        write_app_config(self.config)
        self.service = DeployPlanService(self.settings)
        self.log = self.settings.logs_dir / "test.log"

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temp.cleanup()

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.source), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, version):
        (self.source / "main.js").write_text(version)
        (self.source / "package.json").write_text(json.dumps({"scripts": {version: "node main.js"}}))
        self.git("add", ".")
        self.git("commit", "-m", version)


class DeployPlanTests(GitAppTestCase):
    async def test_execution_uses_reviewed_commit_config_and_env_when_branch_moves(self):
        plan = await self.service.build(self.config, {"MODE": "reviewed"})
        self.service.claim(plan)
        self.commit("v2")
        write_app_config(replace(self.config, start_command="node other.js"))
        async with self.factory() as db:
            app = App(name="sample", runtime_type="node", port=self.config.port)
            db.add(app)
            await db.commit()
            app_id = app.id
        with (
            patch("nodock.services.lifecycle.prepare_runtime_env", new=AsyncMock(return_value={"PORT": "18423"})),
            patch("nodock.services.deploy.run_lifecycle_command", new=AsyncMock()),
            patch("nodock.services.lifecycle.start_process", new=AsyncMock(return_value="nodock-sample")),
        ):
            await DeployService(self.settings, self.factory).deploy_app(app_id, self.log, plan=plan)
        self.assertEqual((self.root / "current/main.js").read_text(), "v1")
        # The reviewed config and env run; the prepared edit made meanwhile stays for the next deploy (S1/S3).
        deployed = load_deployed_state(self.root)
        self.assertEqual(deployed.config.start_command, "node main.js")
        self.assertEqual(deployed.env, {"MODE": "reviewed"})
        self.assertEqual(deployed.commit_hash, plan.commit_hash)
        self.assertEqual(deployed.commit["subject"], "v1")
        self.assertIn("MODE=reviewed", (self.root / "current/.env").read_text())
        self.assertEqual(read_app_config(self.root).start_command, "node other.js")
        self.assertEqual(read_local_env_values(self.root, read_app_config(self.root)), {})
        async with self.factory() as db:
            deployment = (await db.execute(select(Deployment))).scalar_one()
            self.assertEqual(deployment.commit_hash, plan.commit_hash)
            self.assertEqual(deployment.status, "success")

    async def test_preflight_checks_new_commit_instead_of_previous_checkout(self):
        (self.root / "current").mkdir()
        (self.root / "current/package.json").write_text('{"scripts":{"old":"node old.js"}}')
        self.commit("new")
        config = replace(self.config, start_command="npm run new")
        plan = await self.service.build(config, {})
        with patch("nodock.services.deploy_preflight.shutil.which", return_value="/usr/bin/node"):
            preflight = run_deploy_preflight(
                config=plan.config,
                root=self.root,
                current=plan.checkout,
                commands=[{"label": "start", "command": config.start_command}],
            )
        self.assertFalse(preflight.blocking)
        self.assertIn("old", (self.root / "current/package.json").read_text())

    async def test_git_update_worker_skips_rebuild_and_restart_if_commit_is_already_deployed(self):
        from nodock.services.deployed_state import record_deployed_state

        plan = await self.service.build(self.config, {}, trigger="git-update")
        self.service.claim(plan)
        record_deployed_state(self.root, self.config, {}, commit_hash=plan.commit_hash)
        async with self.factory() as db:
            app = App(name="sample", runtime_type="node", pm2_name="nodock-sample", status="running")
            db.add(app)
            await db.commit()
            app_id = app.id
        service = DeployService(self.settings, self.factory)
        with patch.object(service, "_deploy_claimed", new=AsyncMock()) as deploy:
            await service.deploy_app(app_id, self.log, trigger="git-update", plan=plan)
            deploy.assert_not_awaited()
        async with self.factory() as db:
            self.assertEqual((await db.get(App, app_id)).status, "running")
            self.assertEqual(len((await db.execute(select(Deployment))).scalars().all()), 0)
        self.assertIn("Aucun redeploiement", self.log.read_text())
        self.assertFalse(plan.directory.exists())

    async def test_manual_redeploy_still_runs_the_same_commit(self):
        from nodock.services.deployed_state import record_deployed_state

        plan = await self.service.build(self.config, {})
        self.service.claim(plan)
        record_deployed_state(self.root, self.config, {}, commit_hash=plan.commit_hash)
        service = DeployService(self.settings, self.factory)
        with patch.object(service, "_deploy_claimed", new=AsyncMock()) as deploy:
            await service.deploy_app(1, self.log, trigger="manual", plan=plan)
            deploy.assert_awaited_once()

    async def test_confirmation_rejects_changed_configuration_env_and_reset_choice(self):
        plan = await self.service.build(self.config, {"MODE": "old"})
        for config, env, reset in (
            (replace(self.config, start_command="node changed.js"), {"MODE": "old"}, False),
            (self.config, {"MODE": "new"}, False),
            (self.config, {"MODE": "old"}, True),
        ):
            with self.subTest(config=config.start_command, env=env, reset=reset), self.assertRaises(ValueError):
                self.service.load(config, env, plan.token, trigger="manual", reset_data=reset)
        loaded = self.service.load(self.config, {"MODE": "old"}, plan.token, trigger="manual", reset_data=False)
        self.assertEqual(loaded.commit_hash, plan.commit_hash)
        self.service.claim(loaded)
        with self.assertRaises(ValueError):
            self.service.claim(loaded)

    async def test_deploy_keeps_auto_choices_and_reuses_the_deployed_port(self):
        auto = replace(self.config, runtime_type="auto", package_manager=None, port=None, source_branch="auto")
        write_app_config(auto)
        async with self.factory() as db:
            app = App(name="sample", runtime_type="auto")
            db.add(app)
            await db.commit()
            app_id = app.id
        service = DeployService(self.settings, self.factory)
        ports = []
        for _ in range(2):
            plan = await self.service.build(read_app_config(self.root), {})
            self.service.claim(plan)
            with (
                patch("nodock.services.lifecycle.prepare_runtime_env", new=AsyncMock(return_value={})),
                patch("nodock.services.deploy.run_lifecycle_command", new=AsyncMock()),
                patch("nodock.services.lifecycle.start_process", new=AsyncMock(return_value="nodock-sample")),
                patch("nodock.services.deploy.stop_app_processes", new=AsyncMock(return_value=True)),
                patch("nodock.services.deploy.create_pre_deploy_snapshot", new=AsyncMock()),
            ):
                await service.deploy_app(app_id, self.log, plan=plan)
            ports.append(load_deployed_state(self.root).config.port)
        prepared = read_app_config(self.root)
        self.assertEqual((prepared.runtime_type, prepared.package_manager, prepared.port), ("auto", None, None))
        self.assertEqual(prepared.source_branch, "auto")
        deployed = load_deployed_state(self.root)
        self.assertEqual((deployed.config.runtime_type, deployed.config.source_branch), ("node", "main"))
        self.assertEqual(deployed.source_config.runtime_type, "auto")
        self.assertIsNotNone(ports[0])
        self.assertEqual(ports[0], ports[1])
        async with self.factory() as db:
            row = await db.get(App, app_id)
            self.assertEqual(row.port, ports[0])
            # The DB cache shows the resolved runtime; re-syncing the "auto" config keeps it.
            self.assertEqual(row.runtime_type, "node")
            sync_app_cache_from_config(row, prepared)
            self.assertEqual(row.runtime_type, "node")
            sync_app_cache_from_config(row, replace(prepared, runtime_type="python"))
            self.assertEqual(row.runtime_type, "python")

    async def test_env_example_is_never_merged_into_the_plan(self):
        (self.source / ".env.example").write_text("DEBUG=true\nAPI_KEY=changeme\n")
        self.git("add", ".")
        self.git("commit", "-m", "example")
        plan = await self.service.build(self.config, {"MODE": "prod"})
        self.assertEqual(plan.env, {"MODE": "prod"})
        from nodock.services.app_state import env_example_suggestions

        self.assertEqual(env_example_suggestions(plan.checkout, plan.env), {"DEBUG": "true", "API_KEY": "changeme"})

    async def test_abandoned_recap_plans_are_pruned(self):
        claimed = await self.service.build(self.config, {})
        self.service.claim(claimed)
        for _ in range(MAX_UNCLAIMED_PLANS + 2):
            await self.service.build(self.config, {})
        plans = [path for path in self.service.plans_dir("sample").iterdir() if path.is_dir()]
        unclaimed = [path for path in plans if not (path / "claimed").exists()]
        self.assertEqual(len(unclaimed), MAX_UNCLAIMED_PLANS)
        self.assertTrue(claimed.directory.exists())

    async def test_invalid_branch_names_are_rejected_before_any_fetch(self):
        for branch in ("--upload-pack=touch /tmp/pwned", "bad..name"):
            with self.subTest(branch=branch), self.assertRaises((RuntimeError, ValueError)):
                await self.service.build(replace(self.config, source_branch=branch), {})
        with self.assertRaises(GitRemoteError):
            await self.service.build(replace(self.config, source_url="--upload-pack=touch /tmp/pwned"), {})
        self.assertEqual([path for path in self.service.plans_dir("sample").iterdir()], [])


class DeployRollbackTests(GitAppTestCase):
    """A failed deploy restores the previous version (SPEC S5) with a fake PM2."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.factory() as db:
            app = App(name="sample", runtime_type="node", port=self.config.port)
            db.add(app)
            await db.commit()
            self.app_id = app.id
        self.ecosystem = self.root / ".nodock/ecosystem.config.json"
        self.restarts = AsyncMock()
        self.deleted = AsyncMock()

    async def fake_start(self, **kwargs):
        self.ecosystem.parent.mkdir(parents=True, exist_ok=True)
        self.ecosystem.write_text(json.dumps({"apps": [{"name": "nodock-sample", "args": [kwargs["command"]]}]}))
        if (kwargs["cwd"] / "main.js").read_text() == "crash":
            raise PM2Error("Un process de nodock-sample a echoue au demarrage.")
        return "nodock-sample"

    async def deploy(self, config):
        write_app_config(config)
        plan = await self.service.build(config, {"MODE": config.start_command})
        self.service.claim(plan)
        with (
            patch("nodock.services.lifecycle.prepare_runtime_env", new=AsyncMock(return_value={"PATH": os.environ["PATH"]})),
            patch("nodock.services.lifecycle.start_process", new=self.fake_start),
            patch("nodock.services.deploy.stop_app_processes", new=AsyncMock(return_value=True)),
            patch("nodock.services.deploy.start_or_reload_ecosystem", new=self.restarts),
            patch("nodock.services.deploy.delete_process", new=self.deleted),
            patch("nodock.services.deploy.create_pre_deploy_snapshot", new=AsyncMock()),
        ):
            await DeployService(self.settings, self.factory).deploy_app(self.app_id, self.log, plan=plan)
        return plan

    async def test_failed_install_restores_code_venv_ecosystem_and_restarts_previous(self):
        first = await self.deploy(replace(self.config, install_command="true"))
        venv = self.root / "venv"
        venv.mkdir()
        (venv / "lib.txt").write_text("original")
        before = self.ecosystem.read_text()
        self.commit("v2")
        failing = replace(
            self.config, start_command="node v2.js",
            install_command="rm -f ../venv/lib.txt && echo broken > ../venv/lib.txt && exit 3",
        )
        with self.assertRaisesRegex(RuntimeError, "Deploy echoue - version precedente restauree"):
            await self.deploy(failing)
        self.assertEqual((self.root / "current/main.js").read_text(), "v1")
        self.assertEqual((venv / "lib.txt").read_text(), "original")
        self.assertEqual(self.ecosystem.read_text(), before)
        self.assertEqual(load_deployed_state(self.root).commit_hash, first.commit_hash)
        self.assertEqual(load_deployed_state(self.root).env, {"MODE": "node main.js"})
        self.restarts.assert_awaited_once()
        self.deleted.assert_not_awaited()
        self.assertFalse(list(self.root.glob(".before-deploy-*")))
        self.assertIn("version precedente", self.log.read_text())
        async with self.factory() as db:
            self.assertEqual((await db.get(App, self.app_id)).status, "running")
            history = await list_deployments(db, self.app_id)
        self.assertEqual([row.status for row in history], ["rolled_back", "success"])
        self.assertEqual(history[0].commit_hash, self.git("rev-parse", "HEAD"))

    async def test_crash_at_start_removes_new_processes_and_restores_previous(self):
        await self.deploy(self.config)
        (self.source / "main.js").write_text("crash")
        self.git("commit", "-am", "crash")
        with self.assertRaisesRegex(RuntimeError, "version precedente restauree"):
            await self.deploy(self.config)
        self.deleted.assert_awaited_once()
        self.restarts.assert_awaited_once()
        self.assertEqual((self.root / "current/main.js").read_text(), "v1")
        self.assertEqual(load_deployed_state(self.root).commit["subject"], "v1")

    async def test_first_deploy_failure_has_nothing_to_restore(self):
        with self.assertRaisesRegex(RuntimeError, "code 3"):
            await self.deploy(replace(self.config, install_command="exit 3"))
        self.assertIsNone(load_deployed_state(self.root))
        self.assertEqual((self.root / "current/main.js").read_text(), "v1")
        self.restarts.assert_not_awaited()
        async with self.factory() as db:
            self.assertEqual((await db.get(App, self.app_id)).status, "crashed")

    async def test_failure_before_stopping_leaves_the_running_app_alone(self):
        await self.deploy(self.config)
        async with self.factory() as db:
            app = await db.get(App, self.app_id)
            app.pm2_name = "nodock-sample"
            await db.commit()
        stop = AsyncMock(return_value=True)
        plan = await self.service.build(replace(self.config, runtime_version="99"), {})
        self.service.claim(plan)
        with patch("nodock.services.deploy.stop_app_processes", new=stop), self.assertRaisesRegex(RuntimeError, "99"):
            await DeployService(self.settings, self.factory).deploy_app(self.app_id, self.log, plan=plan)
        stop.assert_not_awaited()
        async with self.factory() as db:
            self.assertEqual((await db.get(App, self.app_id)).status, "running")

