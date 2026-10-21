from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from nodock.config import get_settings
from nodock.database import create_engine, create_session_factory, init_db
from nodock.models import App
from nodock.services.app_config import AppConfig, write_app_config
from nodock.services.app_state import pending_changes
from nodock.services.config_state import adopt_legacy_deployments
from nodock.services.deployed_state import load_deployed_state


class LegacyAdoptionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temporary.name))
        self.engine = create_engine(self.settings)
        self.factory = create_session_factory(self.engine)
        await init_db(self.engine)

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temporary.cleanup()

    def app_dir(self, name: str, *, deployed: bool) -> Path:
        root = self.settings.apps_dir / name
        root.mkdir(parents=True)
        write_app_config(AppConfig(path=root / "nodock.yml", name=name, runtime_type="python", start_command="python app.py"))
        (root / ".env").write_text("GREETING=hi\n")
        if deployed:
            (root / "current").mkdir()
            (root / "current" / ".env").write_text("GREETING=hi\nPORT=18008\nNODOCK_APP_NAME=x\n")
        return root

    async def adopt(self, *rows: App) -> list[str]:
        async with self.factory() as db:
            db.add_all(rows)
            await db.commit()
            return await adopt_legacy_deployments(self.settings, db)

    async def test_apps_deployed_before_the_state_file_are_not_drafts(self):
        legacy = self.app_dir("legacy", deployed=True)
        draft = self.app_dir("draft", deployed=False)
        adopted = await self.adopt(
            App(name="legacy", pm2_name="nodock-legacy", port=18008, last_deployed_at=datetime(2026, 5, 27, 13, 41)),
            App(name="draft"),
        )
        self.assertEqual(adopted, ["legacy"])
        state = load_deployed_state(legacy)
        self.assertEqual(state.env, {"GREETING": "hi"})
        self.assertEqual(state.config.port, 18008)
        self.assertEqual(state.deployed_at.year, 2026)
        self.assertFalse(pending_changes(legacy, state.source_config, {"GREETING": "hi"}).has_changes)
        self.assertIsNone(load_deployed_state(draft))

    async def test_an_existing_state_is_never_replaced(self):
        root = self.app_dir("legacy", deployed=True)
        (root / ".nodock").mkdir()
        (root / ".nodock" / "deployed-state.json").write_text("{not json")
        self.assertEqual(await self.adopt(App(name="legacy", pm2_name="nodock-legacy")), [])
        self.assertEqual((root / ".nodock" / "deployed-state.json").read_text(), "{not json")


if __name__ == "__main__":
    unittest.main()
