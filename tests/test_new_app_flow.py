from __future__ import annotations

import asyncio
import importlib
import re
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nodock.config import get_settings
from nodock.database import create_engine, create_session_factory, init_db
from nodock.models import App
from nodock.services import git_remote
from nodock.services.app_config import AppConfig, read_app_config
from nodock.services.apps import delete_app
from nodock.services.jobs import append_log


def make_repo(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True)
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "NoDock Tests"],
        ["config", "user.email", "tests@nodock.local"],
        ["add", "."],
        ["commit", "-q", "-m", "fixture"],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    return root


class NewAppFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = replace(
            get_settings(), home=Path(self.tmp.name), admin_password="admin", pm2_binary="/absent-test-pm2"
        )
        from nodock.web.application import create_app

        self.web = importlib.import_module("nodock.web.routes.app_create")
        self.app = create_app(self.settings)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.factory = self.app.state.session_factory
        self.client.post("/login", data={"username": "admin", "password": "admin"})
        self.csrf = re.search(r'name="csrf_token" value="([^"]+)"', self.client.get("/apps/new").text).group(1)
        self.headers = {"x-csrf-token": self.csrf}
        git_remote._probe_cache.clear()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def post_app(self, **overrides):
        data = {
            "csrf_token": self.csrf,
            "name": "sample",
            "source_url": "https://example.test/acme/sample.git",
            "source_branch": "main",
            "runtime_type": "auto",
            **overrides,
        }

        async def preload(config, *args):
            return config, "Modele importe"

        with patch.object(self.web, "_preload_remote_config_for_new_app", side_effect=preload):
            return self.client.post("/apps", data=data, follow_redirects=False)

    def app_count(self) -> int:
        async def count():
            async with self.factory() as db:
                return len(list((await db.execute(select(App))).scalars()))

        return self.client.portal.call(count)

    # --- git endpoints -------------------------------------------------------------------------

    def test_git_probes_need_the_csrf_header_so_other_sites_cannot_trigger_them(self):
        for path in ("/api/v1/git/branches", "/api/v1/git/runtime", "/api/v1/git/nodock-config"):
            response = self.client.get(path, params={"source_url": "https://example.test/a/b.git"})
            self.assertEqual(response.status_code, 403, path)

    def test_git_probes_reject_option_like_urls_and_branches(self):
        for path in ("/api/v1/git/branches", "/api/v1/git/runtime", "/api/v1/git/nodock-config"):
            response = self.client.get(
                path, params={"source_url": "--upload-pack=touch /tmp/pwn", "source_branch": "main"}, headers=self.headers
            )
            self.assertEqual(response.status_code, 400, path)
        response = self.client.get(
            "/api/v1/git/runtime",
            params={"source_url": "https://example.test/a/b.git", "source_branch": "--exec=touch /tmp/pwn"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 400)

    def test_runtime_probe_reports_private_or_ssh_repositories_explicitly(self):
        response = self.client.get(
            "/api/v1/git/runtime",
            params={"source_url": "git@github.com:acme/private.git", "source_branch": "main"},
            headers=self.headers,
        )
        data = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(data["readable"])
        self.assertEqual(
            data["message"], "Lecture distante impossible (depot prive ou SSH) : la detection se fera au premier deploy"
        )
        self.assertIsNone(data["runtime_type"])
        self.assertEqual(data["sources"]["start_command"], "default")
        self.assertFalse(data["repo_config"]["found"])
        self.assertIn("Lecture distante impossible", data["repo_config"]["message"])

    def test_runtime_probe_returns_values_and_their_origin(self):
        repo = make_repo(
            Path(self.tmp.name) / "script-repo",
            {"requirements.txt": "requests\n", "main.py": "print('hello')\n", "nodock.yml": "network:\n  port: 18555\n"},
        )
        response = self.client.get(
            "/api/v1/git/runtime", params={"source_url": str(repo), "source_branch": ""}, headers=self.headers
        )
        data = response.json()
        self.assertEqual(response.status_code, 200, data)
        self.assertTrue(data["readable"])
        self.assertEqual(data["source_branch"], "main")
        self.assertEqual((data["runtime_type"], data["package_manager"]), ("python", "pip"))
        self.assertEqual(data["start_command"], "python main.py")
        self.assertEqual(data["port"], 18555)
        self.assertEqual(data["sources"]["start_command"], "detection")
        self.assertEqual(data["sources"]["port"], "nodock.yml")
        self.assertEqual(data["sources"]["install_command"], "default")
        self.assertTrue(data["repo_config"]["found"])
        self.assertEqual(data["repo_config"]["path"], "nodock.yml")
        forced = self.client.get(
            "/api/v1/git/runtime",
            params={"source_url": str(repo), "source_branch": "main", "runtime_type": "node"},
            headers=self.headers,
        ).json()
        self.assertEqual(forced["runtime_type"], "node")
        self.assertIsNone(forced["start_command"])
        config = self.client.get(
            "/api/v1/git/nodock-config", params={"source_url": str(repo)}, headers=self.headers
        ).json()
        self.assertTrue(config["found"])
        self.assertEqual(config["source_branch"], "main")

    # --- creation ----------------------------------------------------------------------------

    def test_creation_rejects_unsafe_git_values(self):
        for overrides in ({"source_url": "--upload-pack=touch /tmp/pwn"}, {"source_branch": "--exec=touch /tmp/pwn"}):
            self.assertEqual(self.post_app(**overrides).status_code, 400, overrides)
        self.assertEqual(self.app_count(), 0)

    def test_failed_creation_leaves_no_orphan_and_can_be_retried(self):
        data = {
            "csrf_token": self.csrf,
            "name": "sample",
            "source_url": "https://example.test/acme/sample.git",
            "source_branch": "main",
        }
        with patch.object(self.web, "_preload_remote_config_for_new_app", side_effect=RuntimeError("disk exploded")):
            response = self.client.post("/apps", data=data, follow_redirects=False)
        self.assertEqual(response.status_code, 500)
        self.assertIn("Creation impossible", response.text)
        self.assertEqual(self.app_count(), 0)
        self.assertFalse((self.settings.apps_dir / "sample").exists())
        self.assertEqual(self.post_app().status_code, 303)
        self.assertEqual(self.app_count(), 1)

    def test_concurrent_duplicate_submit_gets_a_form_error_not_a_500(self):
        original_commit = AsyncSession.commit
        failed = []

        async def commit(session, *args, **kwargs):
            if any(isinstance(item, App) for item in session.new) and not failed:
                failed.append(True)
                raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed: apps.name"))
            return await original_commit(session, *args, **kwargs)

        with patch.object(AsyncSession, "commit", commit):
            response = self.post_app()
        self.assertEqual(response.status_code, 400)
        self.assertIn("existe deja", response.text)
        self.assertEqual(self.app_count(), 0)
        self.assertEqual(self.post_app().status_code, 303)

    def test_preload_for_an_ssh_repository_explains_why_nothing_was_read(self):
        from nodock.web import repository

        root = Path(self.tmp.name) / "preload"
        root.mkdir()
        config = AppConfig(path=root / "nodock.yml", name="preload")
        with patch.object(repository, "read_remote_files", new=AsyncMock(return_value=({}, False))):
            _, message = asyncio.run(
                repository._preload_remote_config_for_new_app(config, "git@github.com:acme/private.git", "main", root)
            )
        self.assertIn("Lecture distante impossible (depot prive ou SSH)", message)

    def test_config_write_failure_does_not_block_a_retry(self):
        with patch.object(self.web, "write_app_config", side_effect=OSError("read-only file system")):
            self.assertEqual(self.post_app().status_code, 500)
        self.assertEqual(self.app_count(), 0)
        self.assertEqual(self.post_app().status_code, 303)

    def test_package_manager_from_another_runtime_is_dropped(self):
        response = self.post_app(runtime_type="python", package_manager="npm")
        self.assertEqual(response.status_code, 303)
        self.assertIsNone(read_app_config(self.settings.apps_dir / "sample").package_manager)
        response = self.post_app(name="second", runtime_type="node", package_manager="pnpm", runtime_version="")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(read_app_config(self.settings.apps_dir / "second").package_manager, "pnpm")

    def test_static_start_command_is_left_to_deploy_time_detection(self):
        self.assertEqual(self.post_app(runtime_type="static").status_code, 303)
        self.assertIsNone(read_app_config(self.settings.apps_dir / "sample").start_command)


class DeleteAppFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_delete_does_not_leave_the_app_deleting(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = replace(get_settings(), home=Path(tmp))
            engine = create_engine(settings)
            factory = create_session_factory(engine)
            await init_db(engine)
            (settings.apps_dir / "doomed").mkdir(parents=True)
            async with factory() as db:
                app = App(name="doomed", runtime_type="python", port=18400, status="stopped")
                db.add(app)
                await db.commit()
                app_id = app.id
            log = Path(tmp) / "delete.log"
            append_log(log, "")
            with patch("nodock.services.apps.remove_app_root", side_effect=OSError("permission denied")):
                with self.assertRaises(OSError):
                    await delete_app(settings=settings, session_factory=factory, app_id=app_id, log_path=log)
            async with factory() as db:
                row = (await db.execute(select(App).where(App.id == app_id))).scalar_one()
                self.assertNotEqual(row.status, "deleting")
                self.assertEqual(row.status, "crashed")
            self.assertIn("Suppression echouee", log.read_text())
            await asyncio.sleep(0)
            await engine.dispose()


if __name__ == "__main__":
    unittest.main()
