from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from nodock.config import get_settings
from nodock.database import create_engine, create_session_factory, init_db
from nodock.models import App, PythonVersion
from nodock.services.runtime_usage import RuntimeCoordinator


class RuntimeUsageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temp.name))
        self.engine = create_engine(self.settings)
        self.factory = create_session_factory(self.engine)
        await init_db(self.engine)
        self.coordinator = RuntimeCoordinator(self.settings)
        self.binary = self.settings.runtimes_dir / "python/3.14.4/bin/python3"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_text("fixture interpreter")
        async with self.factory() as db:
            runtime = PythonVersion(version="3.14.4", binary_path=str(self.binary), installed=True, is_default=True)
            db.add(runtime)
            await db.commit()
            self.runtime_id = runtime.id

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temp.cleanup()

    async def test_auto_and_minor_version_prevent_deletion(self):
        for version in (None, "3.14"):
            async with self.factory() as db:
                app = App(name="sample", runtime_type="python", runtime_version=version)
                db.add(app)
                await db.commit()
                with self.assertRaisesRegex(ValueError, "sample"):
                    await self.coordinator.delete(db, self.runtime_id)
                self.assertTrue(self.binary.exists())
                await db.delete(app)
                await db.commit()

    async def test_recorded_interpreter_remains_protected_after_configuration_changes(self):
        root = self.settings.apps_dir / "sample"
        async with self.factory() as db:
            db.add(App(name="sample", runtime_type="node"))
            await db.commit()
            await self.coordinator.select(db, root, None)
            with self.assertRaisesRegex(ValueError, "sample"):
                await self.coordinator.delete(db, self.runtime_id)
        self.assertTrue(self.binary.exists())

    async def test_existing_venv_without_runtime_record_prevents_deletion(self):
        root = self.settings.apps_dir / "sample"
        (root / "venv").mkdir(parents=True)
        (root / "venv/pyvenv.cfg").write_text(f"home = {self.binary.parent}\n")
        async with self.factory() as db:
            db.add(App(name="sample", runtime_type="node"))
            await db.commit()
            with self.assertRaisesRegex(ValueError, "sample"):
                await self.coordinator.delete(db, self.runtime_id)

    async def test_unused_runtime_can_be_deleted(self):
        async with self.factory() as db:
            await self.coordinator.delete(db, self.runtime_id)
            self.assertIsNone(await db.get(PythonVersion, self.runtime_id))
        self.assertFalse(self.binary.parent.parent.exists())

    async def test_successful_node_deploy_releases_an_unused_old_venv(self):
        from nodock.services.app_config import AppConfig, write_app_config
        from nodock.services.deployed_state import record_deployed_state

        root = self.settings.apps_dir / "sample"
        (root / "venv").mkdir(parents=True)
        (root / "venv/pyvenv.cfg").write_text(f"home = {self.binary.parent}\n")
        config = AppConfig(path=root / "nodock.yml", name="sample", runtime_type="node")
        write_app_config(config)
        record_deployed_state(root, config, {})
        async with self.factory() as db:
            db.add(App(name="sample", runtime_type="node"))
            await db.commit()
            await self.coordinator.select(db, root, None)
            await self.coordinator.release_other_runtime(root, "node")
            await self.coordinator.delete(db, self.runtime_id)
        self.assertFalse(self.binary.exists())
