from __future__ import annotations

import importlib
import json
import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from nodock.config import get_settings
from nodock.database import create_engine, create_session_factory, init_db
from nodock.models import App
from nodock.services.app_config import AppConfig, read_app_config, write_app_config
from nodock.services.deployed_state import read_deployed_state, record_deployed_state
from nodock.services.kept_paths import check_keep_path, keep_app_path, release_app_path


class KeptPathJobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temporary.name))
        self.engine = create_engine(self.settings)
        self.factory = create_session_factory(self.engine)
        await init_db(self.engine)
        self.root = self.settings.apps_dir / "sample"
        self.current = self.root / "current"
        (self.current / "conf").mkdir(parents=True)
        (self.current / "app.db").write_text("live-db")
        (self.current / "conf" / "settings.json").write_text("{}")
        (self.current / "conf" / "code.py").write_text("print()")
        self.config = AppConfig(
            path=self.root / "nodock.yml", name="sample", runtime_type="node", start_command="node main.js",
            port=18501, settings_files=("conf/settings.json",),
        )
        write_app_config(self.config)
        record_deployed_state(self.root, self.config, {"MODE": "live"}, commit_hash="a" * 40)
        state_path = self.root / ".nodock" / "deployed-state.json"
        state = json.loads(state_path.read_text())
        state["future_field"] = {"kept": True}
        state_path.write_text(json.dumps(state))
        from nodock.services.persistence import activate_persistent_path

        activate_persistent_path(self.root, self.current, "conf/settings.json")
        async with self.factory() as db:
            app = App(name="sample", runtime_type="node", port=18501, pm2_name="nodock-sample", status="running")
            db.add(app)
            await db.commit()
            self.app_id = app.id
        self.log = self.settings.logs_dir / "kept.log"
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.events: list[str] = []

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temporary.cleanup()

    def pm2(self, *, running: bool):
        async def stop(*args, **kwargs):
            self.events.append("stop")
            return running

        async def start(*args, **kwargs):
            self.events.append("start")

        return (
            patch("nodock.services.kept_paths.stop_app_processes", new=stop),
            patch("nodock.services.kept_paths.start_or_reload_ecosystem", new=start),
            patch("nodock.services.kept_paths.read_process_status", new=AsyncMock(return_value="running")),
        )

    async def run_job(self, action, rel_path, *, running=True):
        stop, start, status = self.pm2(running=running)
        with stop, start, status:
            await action(
                settings=self.settings, session_factory=self.factory, app_id=self.app_id, rel_path=rel_path,
                log_path=self.log,
            )

    def deployed_state(self) -> dict:
        return json.loads((self.root / ".nodock" / "deployed-state.json").read_text())

    async def test_keep_stops_moves_records_both_configs_and_restarts(self):
        await self.run_job(keep_app_path, "app.db")

        self.assertEqual(self.events, ["stop", "start"])
        self.assertTrue((self.current / "app.db").is_symlink())
        self.assertEqual((self.root / "data" / "app.db").read_text(), "live-db")
        self.assertEqual(read_app_config(self.root).storage_paths, ("app.db",))
        self.assertIn("app.db", read_deployed_state(self.root)[0].persistent_paths)
        state = self.deployed_state()
        self.assertEqual(state["future_field"], {"kept": True})
        self.assertEqual(state["commit_hash"], "a" * 40)
        self.assertEqual(state["env"], {"MODE": "live"})
        async with self.factory() as db:
            self.assertEqual((await db.get(App, self.app_id)).status, "running")

    async def test_keep_records_a_path_that_does_not_exist_yet_with_its_kind(self):
        stop, start, status = self.pm2(running=True)
        with stop, start, status:
            for rel_path, kind in (("db.sqlite3", "file"), ("uploads", "dir")):
                await keep_app_path(
                    settings=self.settings, session_factory=self.factory, app_id=self.app_id, rel_path=rel_path,
                    log_path=self.log, kind=kind,
                )
            with self.assertRaisesRegex(ValueError, "introuvable"):  # without a kind a missing path is still refused
                await keep_app_path(
                    settings=self.settings, session_factory=self.factory, app_id=self.app_id, rel_path="other.db",
                    log_path=self.log,
                )
        self.assertTrue((self.current / "db.sqlite3").is_symlink())
        self.assertFalse((self.root / "data" / "db.sqlite3").exists(), "the app creates the file through the link")
        self.assertTrue((self.root / "data" / "uploads").is_dir())
        self.assertEqual(read_app_config(self.root).storage_paths, ("db.sqlite3", "uploads"))
        self.assertTrue({"db.sqlite3", "uploads"} <= set(read_deployed_state(self.root)[0].persistent_paths))
        (self.current / "db.sqlite3").write_text("created by the app")
        self.assertEqual((self.root / "data" / "db.sqlite3").read_text(), "created by the app")

    async def test_keeping_the_parent_of_a_kept_file_merges_its_data(self):
        (self.current / "conf" / "settings.json").write_text('{"user": true}')

        await self.run_job(keep_app_path, "conf", running=False)

        self.assertEqual(self.events, ["stop"])
        self.assertTrue((self.current / "conf").is_symlink())
        self.assertEqual((self.root / "data" / "conf" / "settings.json").read_text(), '{"user": true}')
        self.assertEqual((self.root / "data" / "conf" / "code.py").read_text(), "print()")
        self.assertEqual(read_deployed_state(self.root)[0].persistent_paths, ("conf",))

    async def test_release_copies_back_forgets_the_path_and_keeps_data(self):
        await self.run_job(keep_app_path, "app.db", running=False)
        (self.current / "app.db").write_text("written-after-keep")

        await self.run_job(release_app_path, "app.db")

        self.assertFalse((self.current / "app.db").is_symlink())
        self.assertEqual((self.current / "app.db").read_text(), "written-after-keep")
        self.assertEqual((self.root / "data" / "app.db").read_text(), "written-after-keep")
        self.assertEqual(read_app_config(self.root).storage_paths, ())
        self.assertNotIn("app.db", read_deployed_state(self.root)[0].persistent_paths)
        self.assertEqual(self.deployed_state()["future_field"], {"kept": True})

    async def test_release_of_a_settings_file_removes_it_everywhere(self):
        await self.run_job(release_app_path, "conf/settings.json", running=False)

        self.assertFalse((self.current / "conf" / "settings.json").is_symlink())
        self.assertEqual(read_app_config(self.root).settings_files, ())
        self.assertEqual(read_deployed_state(self.root)[0].persistent_paths, ())

    async def test_failed_move_restarts_the_app_and_changes_no_config(self):
        stop, start, status = self.pm2(running=True)
        with stop, start, status, patch(
            "nodock.services.kept_paths.activate_persistent_path", side_effect=OSError("disk full")
        ):
            with self.assertRaises(OSError):
                await keep_app_path(
                    settings=self.settings, session_factory=self.factory, app_id=self.app_id, rel_path="app.db",
                    log_path=self.log,
                )
        self.assertEqual(self.events, ["stop", "start"])
        self.assertEqual(read_app_config(self.root).storage_paths, ())
        self.assertNotIn("app.db", read_deployed_state(self.root)[0].persistent_paths)

    async def test_keep_refuses_kept_paths_links_and_missing_paths(self):
        (self.current / "link").symlink_to(self.current / "conf", target_is_directory=True)
        kept = ("conf/settings.json", "uploads")
        for path, message in (
            ("conf/settings.json", "deja partie des fichiers conserves"),
            ("uploads/photo.png", "deja conserve avec le dossier uploads"),
            ("link", "lien symbolique ne peut pas"),
            ("link/code.py", "sous un lien symbolique"),
            ("missing.txt", "introuvable"),
            ("../outside", "invalide"),
        ):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, message):
                check_keep_path(self.current, path, kept)


class KeptPathRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = replace(
            get_settings(), home=Path(self.tmp.name), admin_password="admin", pm2_binary="/absent-test-pm2"
        )
        from nodock.web.application import create_app

        web = importlib.import_module("nodock.web.routes.app_create")
        self.app = create_app(self.settings)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.client.post("/login", data={"username": "admin", "password": "admin"})
        self.csrf = re.search(r'name="csrf_token" value="([^"]+)"', self.client.get("/apps/new").text).group(1)

        async def preload(config, *args):
            return replace(config, runtime_type="node", start_command="node server.js", port=18777), ""

        with patch.object(web, "_preload_remote_config_for_new_app", side_effect=preload):
            response = self.client.post(
                "/apps",
                data={
                    "csrf_token": self.csrf, "name": "sample", "source_url": "/fixture.git", "source_branch": "main",
                    "runtime_type": "node", "start_command": "node server.js",
                },
                follow_redirects=False,
            )
        self.assertEqual(response.status_code, 303, response.text)
        self.root = self.settings.apps_dir / "sample"
        self.current = self.root / "current"
        (self.current / "uploads").mkdir(parents=True)
        (self.current / "uploads" / "notes.txt").write_text("before")
        (self.current / "README.md").write_text("readme")
        config = replace(read_app_config(self.root), storage_paths=("uploads",))
        write_app_config(config)
        record_deployed_state(self.root, config, {})
        from nodock.services.persistence import prepare_persistent_paths

        prepare_persistent_paths(self.root, self.current, ("uploads",), None)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def post(self, endpoint, **data):
        return self.client.post(
            f"/apps/sample/{endpoint}", data={"csrf_token": self.csrf, **data}, follow_redirects=False
        )

    def test_editing_a_file_inside_a_kept_folder_succeeds(self):
        response = self.post("files/edit", path="uploads/notes.txt", content="after")
        location = response.headers["location"]
        self.assertIn("files_status=file-saved", location)
        self.assertNotIn("files_error", location)
        self.assertEqual((self.root / "data" / "uploads" / "notes.txt").read_text(), "after")
        self.assertTrue((self.current / "uploads").is_symlink())

    def test_data_root_files_can_be_viewed_but_not_edited(self):
        (self.root / "data" / "direct.txt").write_text("direct")
        # `root` is the query name; the old `file_root` is still understood.
        for query in ("root=data", "file_root=data"):
            page = self.client.get(f"/apps/sample?tab=files&{query}&view_file=direct.txt")
            self.assertEqual(page.status_code, 200)
            self.assertIn("Lecture seule ici", page.text)
        editing = self.client.get("/apps/sample?tab=files&root=data&view_file=direct.txt&edit_file=direct.txt").text
        self.assertNotIn('action="/apps/sample/files/edit"', editing)
        for field in ("root", "file_root"):
            response = self.post("files/edit", path="direct.txt", content="edited", **{field: "data"})
            self.assertIn("files_error", response.headers["location"])
            self.assertIn("root=data", response.headers["location"])
        self.assertEqual((self.root / "data" / "direct.txt").read_text(), "direct")
        response = self.post("files/edit", path="../current/README.md", content="x", root="data")
        self.assertIn("files_error", response.headers["location"])
        self.assertEqual((self.current / "README.md").read_text(), "readme")

    def test_keep_and_release_are_validated_then_run_as_jobs(self):
        enqueue = AsyncMock(return_value=SimpleNamespace(id=42))
        with patch.object(self.app.state.job_runner, "enqueue", new=enqueue):
            refused = self.post("files/storage-paths", path="uploads/notes.txt")
            self.assertIn("files_error=", refused.headers["location"])
            enqueue.assert_not_awaited()
            # The job runs after the request: the Files tab shows the outcome (from the real state on disk).
            accepted = self.post("files/storage-paths", path="README.md")
            self.assertEqual(
                accepted.headers["location"], "/apps/sample?tab=files&files_status=storage-added&files_path=README.md"
            )
            self.assertEqual(enqueue.await_args.kwargs["kind"], "kept-path-add")
            refused = self.post("files/storage-paths/remove", path="README.md")
            self.assertIn("files_error=", refused.headers["location"])
            accepted = self.post("files/storage-paths/remove", path="uploads")
            self.assertEqual(
                accepted.headers["location"], "/apps/sample?tab=files&files_status=storage-removed&files_path=uploads"
            )
            self.assertEqual(enqueue.await_args.kwargs["kind"], "kept-path-remove")
        # Validation alone changes nothing on disk.
        self.assertFalse((self.current / "README.md").is_symlink())

        async def app_status():
            async with self.app.state.session_factory() as db:
                return (await db.execute(select(App.status).where(App.name == "sample"))).scalar_one()

        self.assertNotEqual(self.client.portal.call(app_status), "deploying")


if __name__ == "__main__":
    unittest.main()


class DeployedKeptPathTests(unittest.TestCase):
    def test_kept_path_applied_now_is_not_a_pending_change(self):
        from nodock.services.app_state import pending_changes
        from nodock.services.kept_paths import update_deployed_kept_path

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "sample"
            (root / ".nodock").mkdir(parents=True)
            prepared = AppConfig(path=root / "nodock.yml", name="sample", start_command="python app.py")
            resolved = replace(prepared, runtime_type="python", port=18000)
            record_deployed_state(root, resolved, {}, source_config=prepared)
            update_deployed_kept_path(root, "db.sqlite3", keep=True)
            kept = replace(prepared, storage_paths=("db.sqlite3",))
            self.assertFalse(pending_changes(root, kept, {}).has_changes)
            update_deployed_kept_path(root, "db.sqlite3", keep=False)
            self.assertFalse(pending_changes(root, prepared, {}).has_changes)
