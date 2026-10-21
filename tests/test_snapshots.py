from __future__ import annotations

import io
import json
import os
import shutil
import tarfile
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nodock.config import get_settings
from nodock.database import create_engine, create_session_factory, init_db
from nodock.models import App, Snapshot
from nodock.services.app_config import AppConfig, read_app_config, write_app_config
from nodock.services.deployed_state import read_deployed_state, record_deployed_state
from nodock.services.node_runtimes import scan_node_versions
from nodock.services.ports import PortAllocator
from nodock.services.restore_backup import create_restore_backup
from nodock.services.snapshot_archive import (
    _archive_venv,
    extract_snapshot_data,
    read_snapshot_manifest,
    restore_snapshot_venv,
)
from nodock.services.snapshots import create_manual_snapshot, prune_snapshots, restore_snapshot, snapshot_archive_path
from tests.runtime_fixtures import seed_node_runtime


class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temporary.name))
        self.engine = create_engine(self.settings)
        self.factory = create_session_factory(self.engine)
        await init_db(self.engine)
        self.node_binary = seed_node_runtime(self.settings)
        async with self.factory() as db:
            await scan_node_versions(self.settings, db)
        self.root = self.settings.apps_dir / "sample-app"
        self.current = self.root / "current"
        self.current.mkdir(parents=True)
        (self.current / "main.js").write_text("snapshot-code")
        self.data = self.root / "data"
        (self.data / "uploads").mkdir(parents=True)
        (self.data / "uploads" / "state.txt").write_text("snapshot-data")
        (self.current / "uploads").symlink_to(self.data / "uploads", target_is_directory=True)
        self.config = AppConfig(
            path=self.root / "nodock.yml", name="sample-app", runtime_type="node", runtime_version="24",
            source_url="/fixture.git", start_command="node main.js", storage_paths=("uploads",), port=18423,
        )
        write_app_config(self.config)
        (self.root / ".env").write_text("MODE=live\n")
        record_deployed_state(self.root, self.config, {"MODE": "live"}, commit_hash="a" * 40)
        async with self.factory() as db:
            app = App(name="sample-app", runtime_type="node", start_command="node main.js", port=18423)
            db.add(app)
            await db.commit()
            self.app_id = app.id
        self.log = self.settings.logs_dir / "test.log"
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.allocator = PortAllocator(self.settings, self.factory)

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temporary.cleanup()

    async def snapshot(self, **kwargs) -> Snapshot:
        snapshot_id = await create_manual_snapshot(
            settings=self.settings, session_factory=self.factory, app_id=self.app_id, name="test",
            description="", log_path=self.log, **kwargs,
        )
        async with self.factory() as db:
            return await db.get(Snapshot, snapshot_id)

    async def restore(self, snapshot_id: int, **patches) -> AsyncMock:
        start = patches.pop("start_process", AsyncMock(return_value="nodock-sample-app"))
        with (
            patch("nodock.services.snapshots.stop_app_processes", new=AsyncMock(return_value=False)),
            patch("nodock.services.snapshots.run_lifecycle_command", new=patches.pop("run_lifecycle_command", AsyncMock())),
            patch("nodock.services.lifecycle.start_process", new=start),
            patch("nodock.services.snapshots.read_process_status", new=AsyncMock(return_value="running")),
        ):
            await restore_snapshot(
                settings=self.settings, session_factory=self.factory, app_id=self.app_id,
                snapshot_id=snapshot_id, log_path=self.log, port_allocator=self.allocator, **patches,
            )
        return start

    def change_everything(self):
        (self.current / "main.js").write_text("later-code")
        (self.data / "uploads" / "state.txt").write_text("later-data")

    async def test_restore_keeps_configured_runtime_runs_exact_one_and_saves_pending_config(self):
        node = self.root / "node" / "bin" / "node"
        node.parent.mkdir(parents=True)
        node.symlink_to(self.node_binary)
        snapshot = await self.snapshot()
        self.assertEqual(snapshot.runtime_version, "24.1.0")
        manifest = read_snapshot_manifest(Path(snapshot.archive_path))
        self.assertEqual(manifest["detected_runtime_version"], "24.1.0")
        self.assertIn("version: '24'", manifest["app_config_yaml"])

        self.change_everything()
        write_app_config(replace(self.config, start_command="node pending.js"))
        (self.root / ".env").write_text("MODE=pending\n")
        await self.restore(snapshot.id)

        prepared = read_app_config(self.root)
        self.assertEqual((prepared.runtime_version, prepared.start_command), ("24", "node main.js"))
        self.assertEqual((self.root / ".env").read_text().strip(), "MODE=live")
        self.assertIn("24.1.0", (self.root / ".nodock" / "node-runtime.json").read_text())
        self.assertEqual((self.current / "main.js").read_text(), "snapshot-code")
        self.assertEqual((self.data / "uploads" / "state.txt").read_text(), "snapshot-data")
        self.assertTrue((self.current / "uploads").is_symlink())
        saved = list((self.root / ".nodock" / "pre-restore").iterdir())
        self.assertEqual(len(saved), 1)
        self.assertIn("node pending.js", (saved[0] / "nodock.yml").read_text())
        self.assertEqual((saved[0] / ".env").read_text(), "MODE=pending\n")
        self.assertIn("pre-restore", self.log.read_text())

    async def test_old_format_snapshot_still_restores(self):
        archive = self.root / "snapshots" / "20240101-000000-legacy-abcd.zip"
        archive.parent.mkdir()
        manifest = {
            "manifest_version": 3, "commit_hash": "b" * 40, "runtime_type": "node", "runtime_version": "24.1.0",
            "app_config": {
                "source_url": "/fixture.git", "source_branch": "main", "display_name": None, "runtime_type": "node",
                "runtime_version": "24.1.0", "package_manager": None, "install_command": None, "build_command": None,
                "migrate_command": None, "start_command": "node main.js", "start_processes": [], "port": 18423,
                "env_file": ".env", "settings_files": [], "storage_paths": ["uploads"], "tools": [],
                "system_tools": [],
            },
            "env": {"encrypted": False, "file": ".env", "rows": [{"key": "MODE", "value": "legacy"}]},
            "deps": {"python_freeze": None, "venv_archive": None},
            "options": {"include_app_config": True, "include_env": True},
            "storage": {"paths": ["uploads"], "archive_prefix": "data/", "complete": True},
            "includes": ["current/"], "excludes": [".git"],
        }
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("manifest.json", json.dumps(manifest))
            handle.writestr("code/main.js", "legacy-code")
            handle.writestr("data/uploads/state.txt", "legacy-data")
        async with self.factory() as db:
            row = Snapshot(app_id=self.app_id, name="legacy", archive_path=str(archive), trigger="manual")
            db.add(row)
            await db.commit()
            snapshot_id = row.id

        await self.restore(snapshot_id)

        self.assertEqual((self.current / "main.js").read_text(), "legacy-code")
        self.assertEqual((self.data / "uploads" / "state.txt").read_text(), "legacy-data")
        self.assertTrue((self.current / "uploads").is_symlink())
        self.assertEqual((self.root / ".env").read_text().strip(), "MODE=legacy")
        self.assertEqual(read_app_config(self.root).storage_paths, ("uploads",))
        self.assertEqual(json.loads((self.root / ".nodock/deployed-state.json").read_text())["commit_hash"], "b" * 40)

    async def test_restore_does_not_hold_the_global_port_lock_during_install(self):
        snapshot = await self.snapshot()
        locked = []

        async def install(*args, **kwargs):
            locked.append(self.allocator.lock.locked())

        await self.restore(snapshot.id, run_lifecycle_command=install)
        self.assertTrue(locked)
        self.assertFalse(any(locked))

    async def test_restore_runs_a_custom_install_command_after_the_freeze(self):
        python_config = replace(
            self.config, runtime_type="python", runtime_version="3.12", start_command="python main.py",
            install_command="pip install -r requirements.txt && python post_install.py",
        )
        write_app_config(python_config)
        record_deployed_state(self.root, python_config, {}, commit_hash="a" * 40)
        with patch(
            "nodock.services.snapshots._freeze_python_requirements", new=AsyncMock(return_value="flask==3.0.0\n")
        ):
            snapshot = await self.snapshot()
        commands = []

        async def lifecycle(label, command, *args):
            commands.append((label, command))

        coordinator = SimpleNamespace(
            select=AsyncMock(return_value="/usr/bin/python3"), release_other_runtime=AsyncMock()
        )
        with (
            patch("nodock.services.snapshots.ensure_python_venv", new=AsyncMock()),
            patch("nodock.services.snapshots.run_command", new=AsyncMock()) as freeze_install,
        ):
            await self.restore(snapshot.id, run_lifecycle_command=lifecycle, runtime_coordinator=coordinator)
        self.assertIn("-r", freeze_install.await_args.kwargs["args"])
        self.assertIn(("install", python_config.install_command), commands)
        self.assertEqual(read_app_config(self.root).runtime_version, "3.12")

    async def test_kept_path_added_from_the_files_tab_survives_snapshot_and_restore(self):
        from nodock.services.kept_paths import keep_app_path

        (self.current / "cache").mkdir()
        (self.current / "cache" / "item.txt").write_text("cached")
        await keep_app_path(
            settings=self.settings, session_factory=self.factory, app_id=self.app_id, rel_path="cache",
            log_path=self.log,
        )
        self.assertIn("cache", read_deployed_state(self.root)[0].persistent_paths)
        snapshot = await self.snapshot()
        (self.current / "cache").unlink()

        await self.restore(snapshot.id)

        self.assertTrue((self.current / "cache").is_symlink())
        self.assertEqual((self.current / "cache" / "item.txt").read_text(), "cached")

    async def test_restore_repairs_a_broken_prepared_config(self):
        snapshot = await self.snapshot()
        broken = "runtime: [unclosed\n"
        (self.root / "nodock.yml").write_text(broken)

        await self.restore(snapshot.id)

        self.assertEqual(read_app_config(self.root).start_command, "node main.js")
        saved = next((self.root / ".nodock" / "pre-restore").iterdir())
        self.assertEqual((saved / "nodock.yml").read_text(), broken)

    async def test_restore_backup_leaves_out_prepared_deploy_plans(self):
        plan = self.root / ".nodock" / "deploy-plans" / ("a" * 32) / "source"
        plan.mkdir(parents=True)
        (plan / "app.py").write_text("prepared")
        (self.root / ".nodock" / "pre-restore").mkdir()

        backup = create_restore_backup(self.root, self.config, ".env")
        try:
            index = {entry["path"]: entry["backup"] for entry in json.loads((backup / "manifest.json").read_text())}
            saved = backup / index[".nodock"]
            self.assertTrue((saved / "pre-restore").is_dir())
            self.assertFalse((saved / "deploy-plans").exists())
            self.assertTrue((saved / "deployed-state.json").is_file())
        finally:
            shutil.rmtree(backup)

    async def test_newer_manifest_versions_are_refused(self):
        archive = self.root / "future.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("manifest.json", json.dumps({"manifest_version": 99}))
        with self.assertRaisesRegex(RuntimeError, "non supportee"):
            read_snapshot_manifest(archive)

    async def test_archives_are_found_by_name_after_the_home_moved(self):
        snapshot = await self.snapshot()
        moved = f"/old/home/apps/sample-app/snapshots/{Path(snapshot.archive_path).name}"
        async with self.factory() as db:
            row = await db.get(Snapshot, snapshot.id)
            row.archive_path, row.trigger = moved, "pre-deploy"
            await db.commit()
        self.assertEqual(snapshot_archive_path(self.root, moved), Path(snapshot.archive_path))
        await prune_snapshots(
            settings=self.settings, session_factory=self.factory, app_id=self.app_id, trigger="pre-deploy", keep=0,
            log_path=self.log,
        )
        self.assertFalse(Path(snapshot.archive_path).exists())
        for name in ("..", "", "."):
            with self.subTest(name=name), self.assertRaises(ValueError):
                snapshot_archive_path(self.root, name)

    async def test_data_restore_keeps_file_modes(self):
        script = self.data / "run.sh"
        script.write_text("#!/bin/sh\n")
        script.chmod(0o750)
        snapshot = await self.snapshot()
        script.unlink()
        extract_snapshot_data(
            Path(snapshot.archive_path), self.root, read_snapshot_manifest(Path(snapshot.archive_path)), self.log
        )
        self.assertEqual(script.stat().st_mode & 0o777, 0o750)

    async def test_carbon_copy_venv_keeps_links_without_duplicating_lib(self):
        venv = self.root / "venv"
        (venv / "lib" / "site-packages").mkdir(parents=True)
        (venv / "lib" / "site-packages" / "module.py").write_text("x = 1")
        (venv / "lib64").symlink_to("lib")
        (venv / "bin").mkdir()
        (venv / "bin" / "python").symlink_to(self.node_binary)
        (venv / "bin" / "tool").write_text("#!/bin/sh\n")
        (venv / "bin" / "tool").chmod(0o755)
        archive = self.root / "venv.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            _archive_venv(handle, venv)
            names = handle.namelist()
        self.assertNotIn("deps/venv/lib64/site-packages/module.py", names)

        restore_snapshot_venv(archive, {"deps": {"venv_dir": "deps/venv"}}, self.root, self.log)

        self.assertEqual(os.readlink(venv / "lib64"), "lib")
        self.assertEqual(os.readlink(venv / "bin" / "python"), str(self.node_binary))
        self.assertEqual((venv / "lib64" / "site-packages" / "module.py").read_text(), "x = 1")
        self.assertTrue(os.access(venv / "bin" / "tool", os.X_OK))

    async def test_legacy_venv_tarball_still_restores(self):
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as tar:
            content = b"x = 1"
            info = tarfile.TarInfo("venv/lib/module.py")
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
        archive = self.root / "legacy-venv.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("deps/venv.tar.gz", payload.getvalue())

        restore_snapshot_venv(archive, {"deps": {"venv_archive": "deps/venv.tar.gz"}}, self.root, self.log)

        self.assertEqual((self.root / "venv" / "lib" / "module.py").read_text(), "x = 1")


if __name__ == "__main__":
    unittest.main()
