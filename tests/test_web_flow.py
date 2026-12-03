from __future__ import annotations

import importlib
import re
import socket
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import select, text

from nodock.config import get_settings
from nodock.database import Base, create_engine, create_session_factory, init_db
from nodock.models import App, Job, NodeVersion
from nodock.services.app_config import read_app_config
from nodock.services.config_state import reconcile_app_configs
from tests.runtime_fixtures import seed_node_runtime


class CreationFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = replace(
            get_settings(), home=Path(self.tmp.name), admin_password="admin", pm2_binary="/absent-test-pm2"
        )
        from nodock.web.application import create_app

        self.web = importlib.import_module("nodock.web.routes.app_create")
        self.app = create_app(self.settings)
        seed_node_runtime(self.settings)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.factory = self.app.state.session_factory
        self.client.post("/login", data={"username": "admin", "password": "admin"})
        self.csrf = re.search(r'name="csrf_token" value="([^"]+)"', self.client.get("/apps/new").text).group(1)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def create(self, **overrides):
        async def preload(config, *args):
            return replace(config, runtime_type="python", start_command="python old.py", port=18777), "Modele importe"

        data = {
            "csrf_token": self.csrf,
            "name": "sample",
            "source_url": "/fixture.git",
            "source_branch": "chosen",
            "runtime_type": "node",
            "start_command": "node server.js",
            **overrides,
        }
        with patch.object(self.web, "_preload_remote_config_for_new_app", side_effect=preload):
            return self.client.post("/apps", data=data, follow_redirects=False)

    def test_explicit_choices_override_repository_defaults(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        response = self.create(port=str(port), runtime_version="24")
        self.assertEqual(response.status_code, 303)
        config = read_app_config(self.settings.apps_dir / "sample")
        self.assertEqual((config.runtime_type, config.runtime_version, config.port), ("node", "24", port))
        self.assertEqual((config.start_command, config.source_branch), ("node server.js", "chosen"))

    def test_auto_port_overrides_repository_default(self):
        self.assertEqual(self.create(port="auto").status_code, 303)
        self.assertIsNone(read_app_config(self.settings.apps_dir / "sample").port)

    def test_node_versions_are_offered_at_creation_and_in_app_settings(self):
        self.assertIn('data-label="Node 24.1.0"', self.client.get("/apps/new").text)
        self.assertEqual(self.create(runtime_version="24").status_code, 303)
        page = self.client.get("/apps/sample?tab=config")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Version Node", page.text)
        self.assertIn("Node 24.1.0", page.text)
        runtimes = self.client.get("/settings/runtimes")
        self.assertEqual(runtimes.status_code, 200)
        self.assertIn("/settings/runtimes/node/install", runtimes.text)

    def test_node_default_and_invalid_install_routes(self):
        async def version_id():
            async with self.factory() as db:
                return (await db.execute(select(NodeVersion.id))).scalar_one()

        runtime_id = self.client.portal.call(version_id)
        response = self.client.post(
            f"/settings/runtimes/node/{runtime_id}/default", data={"csrf_token": self.csrf}, follow_redirects=False
        )
        self.assertEqual(response.status_code, 303)
        response = self.client.post(
            "/settings/runtimes/node/install",
            data={"csrf_token": self.csrf, "version": "../../outside"},
            follow_redirects=False,
        )
        # Phase 2: an invalid version comes back to the page as an ?error banner, never a raw JSON page.
        self.assertEqual(response.status_code, 303)
        self.assertIn("/settings/runtimes?error=", response.headers["location"])
        self.assertEqual(self.create(runtime_version="not-a-version").status_code, 400)

    def test_custom_address_has_domain_and_ip_links_only_for_what_runs(self):
        from nodock.services.deployed_state import record_deployed_state

        response = self.client.post(
            "/settings/instance",
            data={
                "csrf_token": self.csrf,
                "app_url_template": "https://{subdomain}.example.com",
                "app_host": "192.168.1.10",
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.create(subdomain="Shop").status_code, 303)
        # Links come from what is deployed: before the first deploy the card says so.
        root = self.settings.apps_dir / "sample"
        draft = self.client.get("/apps/sample?tab=config")
        self.assertEqual(draft.status_code, 200)
        self.assertIn("Disponible apres le premier deploy", draft.text)
        self.assertNotIn('href="https://shop.example.com"', draft.text)
        self.assertNotIn('href="http://192.168.1.10:18777"', draft.text)
        record_deployed_state(root, read_app_config(root), {})

        async def mark_running():
            async with self.factory() as db:
                app = (await db.execute(select(App).where(App.name == "sample"))).scalar_one()
                app.pm2_name, app.status = "nodock-sample", "running"
                await db.commit()

        self.client.portal.call(mark_running)
        page = self.client.get("/apps/sample?tab=config")
        self.assertEqual(page.status_code, 200)
        self.assertIn('href="https://shop.example.com"', page.text)
        self.assertIn('href="http://192.168.1.10:18777"', page.text)
        response = self.client.post(
            "/apps/sample/address", data={"csrf_token": self.csrf, "subdomain": "store"}, follow_redirects=False
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(read_app_config(self.settings.apps_dir / "sample").subdomain, "store")
        dashboard = self.client.get("/")
        self.assertIn('href="https://store.example.com"', dashboard.text)
        self.assertIn('href="http://192.168.1.10:18777"', dashboard.text)

        async def job_count():
            async with self.factory() as db:
                return len(list((await db.execute(select(Job))).scalars()))

        self.assertEqual(self.client.portal.call(job_count), 0)

    def test_duplicate_subdomain_and_invalid_address_are_rejected(self):
        self.assertEqual(self.create(subdomain="shop").status_code, 303)
        response = self.create(name="another", subdomain="SHOP")
        self.assertEqual(response.status_code, 400)
        self.assertIn("deja utilise", response.text)
        self.assertEqual(self.create(name="shop").status_code, 400)
        self.assertEqual(self.create(name="second", port="auto", subdomain="other").status_code, 303)
        for alias in ("shop", "not.a.label"):
            response = self.client.post(
                "/apps/second/address", data={"csrf_token": self.csrf, "subdomain": alias}, follow_redirects=False
            )
            self.assertIn("settings_error=", response.headers["location"])
            self.assertEqual(read_app_config(self.settings.apps_dir / "second").subdomain, "other")

    def test_links_keep_the_deployed_port_when_a_new_port_is_pending(self):
        from nodock.services.app_config import write_app_config
        from nodock.services.deployed_state import record_deployed_state

        self.assertEqual(self.create().status_code, 303)
        root = self.settings.apps_dir / "sample"
        config = read_app_config(root)
        record_deployed_state(root, config, {})
        write_app_config(replace(config, port=20031))

        async def mark_running():
            async with self.factory() as db:
                app = (await db.execute(select(App).where(App.name == "sample"))).scalar_one()
                app.pm2_name, app.status = "nodock-sample", "running"
                await db.commit()

        self.client.portal.call(mark_running)
        for path in ("/", "/apps/sample"):
            page = self.client.get(path)
            self.assertIn('href="http://testserver:18777"', page.text)
            self.assertNotIn('href="http://testserver:20031"', page.text)

    def test_non_ascii_login_returns_authentication_error(self):
        response = self.client.post("/login", data={"username": "élodie", "password": "invalid"})
        self.assertEqual(response.status_code, 401)

    def test_file_and_configuration_edits_are_rejected_during_a_job(self):
        self.assertEqual(self.create().status_code, 303)
        root = self.settings.apps_dir / "sample"
        (root / "current").mkdir()
        target = root / "current/README.md"
        target.write_text("original")

        async def hold():
            async with self.factory() as db:
                app_id = (await db.execute(select(App.id).where(App.name == "sample"))).scalar_one()
            lock = self.app.state.job_runner._lock_for_app(app_id)
            await lock.acquire()
            return lock

        lock = self.client.portal.call(hold)
        try:
            for endpoint, data in (
                ("files/edit", {"path": "README.md", "content": "changed"}),
                ("env/edit", {"env_key": "MODE", "env_value": "changed"}),
                ("deploy/commands", {"start_command": "node changed.js"}),
                ("address", {"subdomain": "changed"}),
            ):
                response = self.client.post(f"/apps/sample/{endpoint}", data={"csrf_token": self.csrf, **data})
                self.assertEqual(response.status_code, 409)
            self.assertEqual(target.read_text(), "original")
            self.assertEqual(read_app_config(root).start_command, "node server.js")
        finally:
            self.client.portal.call(lock.release)

    def test_existing_directory_is_preserved(self):
        root = self.settings.apps_dir / "sample"
        root.mkdir()
        (root / "keep.txt").write_text("existing data")
        self.assertEqual(self.create().status_code, 400)
        self.assertEqual((root / "keep.txt").read_text(), "existing data")

    def test_invalid_port_creates_no_app(self):
        self.assertEqual(self.create(port="70000").status_code, 400)
        self.assertFalse((self.settings.apps_dir / "sample").exists())

    def test_env_can_skip_tools_or_save_without_changing_live_env(self):
        self.assertEqual(self.create().status_code, 303)
        root = self.settings.apps_dir / "sample"
        (root / "current").mkdir()
        (root / "current" / ".env").write_text("MODE=live\n")
        data = {"csrf_token": self.csrf, "env_key": "MODE", "env_value": "pending", "action": "save"}
        response = self.client.post("/apps/sample/env/edit", data=data, follow_redirects=False)
        # The Variables tab now confirms the save applies at the next deploy (spec S1).
        self.assertEqual(response.headers["location"], "/apps/sample?tab=variables&env_status=saved")
        self.assertIn("Sera applique au prochain deploy", self.client.get(response.headers["location"]).text)
        self.assertEqual((root / "current" / ".env").read_text(), "MODE=live\n")
        self.assertIn("pending", (root / ".env").read_text())
        # "Enregistrer et deployer" goes to the one recap (the commands wizard is gone).
        response = self.client.post(
            "/apps/sample/env/edit", data={**data, "action": "deploy"}, follow_redirects=False
        )
        self.assertEqual(response.headers["location"], "/apps/sample/deploy")
        response = self.client.post(
            "/apps/sample/env/edit", data={**data, "action": "deploy", "reset_data": "1"}, follow_redirects=False
        )
        self.assertEqual(response.headers["location"], "/apps/sample/deploy?reset_data=1")

        async def job_count():
            async with self.factory() as db:
                return len((await db.execute(select(Job))).scalars().all())

        self.assertEqual(self.client.portal.call(job_count), 0)

    def test_old_deploy_wizard_urls_redirect_or_are_gone(self):
        # The commands step of the old wizard is gone (BLUEPRINT 3.4): commands live in the Configuration tab.
        self.create()
        response = self.client.get("/apps/sample/deploy/commands", follow_redirects=False)
        self.assertEqual(response.headers["location"], "/apps/sample?tab=config#start")
        response = self.client.get("/apps/sample/deploy/preview?trigger=manual-clean-data", follow_redirects=False)
        self.assertEqual(response.headers["location"], "/apps/sample/deploy?reset_data=1")
        for path in ("deploy/commands", "deploy/confirm", "update", "deploy-clean-data"):
            response = self.client.post(f"/apps/sample/{path}", data={"csrf_token": self.csrf}, follow_redirects=False)
            self.assertIn(response.status_code, {404, 405}, path)
        self.assertEqual(self.client.get("/api/v1/apps/sample/git-update").status_code, 404)

    def test_missing_python_blocks_before_enqueue(self):
        # S10: an "auto" Python is installed by the deploy; only an explicit missing version blocks.
        source = Path(self.tmp.name) / "source"
        source.mkdir()
        (source / "server.py").write_text("print('fixture')")
        for args in (
            ["init", "-b", "main"],
            ["config", "user.name", "NoDock Tests"],
            ["config", "user.email", "tests@nodock.local"],
            ["add", "."],
            ["commit", "-m", "fixture"],
        ):
            subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True)
        self.create(
            runtime_type="python", runtime_version="3.12.4", start_command="python server.py",
            source_url=str(source), source_branch="main",
        )
        page = self.client.get("/apps/sample/deploy")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Python 3.12.4 n&#39;est pas installe", page.text)
        self.assertIn('href="/settings/runtimes"', page.text)
        self.assertIn('title="Corrige les erreurs ci-dessus"', page.text)

    def test_double_confirmation_preserves_the_original_queued_job(self):
        source = Path(self.tmp.name) / "source"
        source.mkdir()
        (source / "server.js").write_text("setInterval(() => {}, 1000)")
        for args in (
            ["init", "-b", "main"],
            ["config", "user.name", "NoDock Tests"],
            ["config", "user.email", "tests@nodock.local"],
            ["add", "."],
            ["commit", "-m", "fixture"],
        ):
            subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True)
        self.assertEqual(self.create(source_url=str(source), source_branch="main").status_code, 303)
        preview = self.client.get("/apps/sample/deploy")
        token = re.search(r'name="plan_token" value="([^"]+)"', preview.text).group(1)
        prepared = re.search(r'name="prepared_hash" value="([^"]+)"', preview.text).group(1)
        runner = self.app.state.job_runner

        async def enqueue_fixture(**kwargs):
            async with self.factory() as db:
                job = Job(
                    kind=kwargs["kind"], title=kwargs["title"], status="queued", related_app_id=kwargs["related_app_id"]
                )
                db.add(job)
                await db.commit()
                return job

        data = {"csrf_token": self.csrf, "plan_token": token, "prepared_hash": prepared}
        with patch.object(runner, "enqueue", new=AsyncMock(side_effect=enqueue_fixture)):
            first = self.client.post("/apps/sample/deploy", data=data, follow_redirects=False)
            self.assertEqual(first.status_code, 303, first.text)
            self.assertTrue(first.headers["location"].startswith("/jobs/"))
            # The plan token is single-use: the second confirmation goes back to a fresh recap.
            second = self.client.post("/apps/sample/deploy", data=data, follow_redirects=False)
            self.assertEqual(second.headers["location"], "/apps/sample/deploy?stale=1", second.text)

            async def job_status():
                async with self.factory() as db:
                    return (await db.execute(select(Job.status))).scalar_one()

            self.assertEqual(self.client.portal.call(job_status), "queued")

    def git_app(self):
        from nodock.services.deployed_state import record_deployed_state

        source = Path(self.tmp.name) / "git-source"
        source.mkdir()
        for args in (
            ["init", "-b", "main"],
            ["config", "user.name", "NoDock Tests"],
            ["config", "user.email", "tests@nodock.local"],
        ):
            subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True)
        self.git_commit(source, "Initial version")
        self.assertEqual(self.create(source_url=str(source), source_branch="main").status_code, 303)
        root = self.settings.apps_dir / "sample"
        subprocess.run(["git", "clone", "--quiet", str(source), str(root / "current")], check=True)
        sha = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
        record_deployed_state(root, read_app_config(root), {}, commit_hash=sha)

        async def running():
            async with self.factory() as db:
                app = (await db.execute(select(App).where(App.name == "sample"))).scalar_one()
                app.pm2_name, app.status = "nodock-sample", "running"
                await db.commit()

        self.client.portal.call(running)
        return source, root, sha

    def git_commit(self, source, message):
        (source / "server.js").write_text(f"// {message}\nsetInterval(() => {{}}, 1000)")
        subprocess.run(["git", "-C", str(source), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(source), "commit", "-m", message], check=True, capture_output=True)

    def test_git_status_reports_up_to_date_and_new_commits_without_deploying(self):
        source, root, sha = self.git_app()
        with (
            patch.object(self.app.state.deploy_plans, "build", new=AsyncMock()) as build,
            patch.object(self.app.state.job_runner, "enqueue", new=AsyncMock()) as enqueue,
        ):
            result = self.client.get("/api/v1/apps/sample/git-status")
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["state"], "up_to_date")
            self.assertEqual(result.json()["remote_commit"], sha)
            self.git_commit(source, "Fix the app")
            # Cached for 60 s unless a refresh is asked.
            self.assertEqual(self.client.get("/api/v1/apps/sample/git-status").json()["state"], "up_to_date")
            info = self.client.get("/api/v1/apps/sample/git-status?refresh=1").json()
            self.assertEqual(info["state"], "new_commit")
            self.assertEqual(info["deployed_commit"], sha)
            self.assertEqual(info["branch"], "main")
            # The Apercu asks for the new commits themselves: read from a throwaway clone, nothing deployed.
            updates = self.client.get("/api/v1/apps/sample/updates").json()
            self.assertEqual((updates["state"], updates["count"], updates["more"]), ("new_commit", 1, 0))
            self.assertEqual(updates["commits"][0]["subject"], "Fix the app")
            self.assertTrue(updates["commits"][0]["author"] and updates["commits"][0]["date_label"])
            self.assertTrue(updates["checked_at_label"])
            self.assertFalse(updates["config_changed"])
            # A commit that touches the repository nodock.yml is flagged: the deploy keeps the local one.
            (source / "nodock.yml").write_text("start:\n  command: node server.js\n")
            self.git_commit(source, "Add a nodock.yml")
            self.assertTrue(self.client.get("/api/v1/apps/sample/updates?refresh=1").json()["config_changed"])
            build.assert_not_awaited()
            enqueue.assert_not_awaited()
        self.assertEqual(self.app.state.routes.cached_git_status("sample")["state"], "new_commit")
        self.assertEqual((root / "current/server.js").read_text().splitlines()[0], "// Initial version")

    def test_recap_confirmation_deploys_the_displayed_commit(self):
        from types import SimpleNamespace

        source, root, old = self.git_app()
        self.git_commit(source, "Fix the app")
        page = self.client.get("/apps/sample/deploy")
        self.assertEqual(page.status_code, 200, page.text)
        self.assertIn("Ce deploy installe 1 nouveau commit", page.text)
        self.assertIn("Fix the app", page.text)
        token = re.search(r'name="plan_token" value="([^"]+)"', page.text).group(1)
        prepared = re.search(r'name="prepared_hash" value="([^"]+)"', page.text).group(1)
        self.git_commit(source, "Later unreviewed change")
        with patch.object(
            self.app.state.job_runner, "enqueue", new=AsyncMock(return_value=SimpleNamespace(id=42))
        ) as enqueue:
            response = self.client.post(
                "/apps/sample/deploy",
                data={"csrf_token": self.csrf, "plan_token": token, "prepared_hash": prepared},
                follow_redirects=False,
            )
            self.assertEqual(response.headers["location"], "/jobs/42", response.text)
            enqueue.assert_awaited_once()
            self.assertEqual(enqueue.await_args.kwargs["title"], "Deploy de sample")
        checkout = self.app.state.deploy_plans.plans_dir("sample") / token / "source"
        self.assertEqual((checkout / "server.js").read_text().splitlines()[0], "// Fix the app")

    def test_recap_confirmation_is_refused_when_the_prepared_files_changed(self):
        source, root, old = self.git_app()
        page = self.client.get("/apps/sample/deploy")
        self.assertIn("Rien n&#39;a change depuis le dernier deploy", page.text)
        token = re.search(r'name="plan_token" value="([^"]+)"', page.text).group(1)
        prepared = re.search(r'name="prepared_hash" value="([^"]+)"', page.text).group(1)
        (root / ".env").write_text("MODE=changed\n")
        with patch.object(self.app.state.job_runner, "enqueue", new=AsyncMock()) as enqueue:
            response = self.client.post(
                "/apps/sample/deploy",
                data={"csrf_token": self.csrf, "plan_token": token, "prepared_hash": prepared, "reset_data": "1"},
                follow_redirects=False,
            )
            self.assertEqual(response.headers["location"], "/apps/sample/deploy?reset_data=1&stale=1")
            enqueue.assert_not_awaited()
        self.assertIn("Le recap a change depuis son ouverture", self.client.get(response.headers["location"]).text)

    def test_git_status_reports_an_error_for_a_missing_branch(self):
        from nodock.services.app_config import write_app_config

        source, root, sha = self.git_app()
        write_app_config(replace(read_app_config(root), source_branch="missing"))
        response = self.client.get("/api/v1/apps/sample/git-status?refresh=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "error")
        self.assertTrue(response.json()["message"])

    def test_git_status_requires_a_logged_in_user(self):
        self.git_app()
        self.client.cookies.clear()
        response = self.client.get("/api/v1/apps/sample/git-status", follow_redirects=False)
        self.assertEqual(response.status_code, 303)


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_adopts_legacy_database_and_reconciles_authoritative_yaml(self):
        from nodock.services.app_config import AppConfig, write_app_config

        with tempfile.TemporaryDirectory() as tmp:
            settings = replace(get_settings(), home=Path(tmp))
            engine = create_engine(settings)
            factory = create_session_factory(engine)
            try:
                async with engine.begin() as connection:
                    await connection.run_sync(Base.metadata.create_all)
                async with factory() as db:
                    db.add(App(name="existing", start_command="old"))
                    await db.commit()
                await init_db(engine)
                await init_db(engine)
                write_app_config(
                    AppConfig(path=settings.apps_dir / "existing" / "nodock.yml", name="existing", start_command="new")
                )
                async with factory() as db:
                    await reconcile_app_configs(settings, db)
                    app = (await db.execute(select(App))).scalar_one()
                    self.assertEqual(app.start_command, "new")
                    self.assertEqual(
                        (await db.execute(text("SELECT version_num FROM alembic_version"))).scalar_one(), "0002_snapshot_commit"
                    )
                    db.add(App(name="other", port=19444, start_command="untouched"))
                    await db.commit()
                    write_app_config(
                        AppConfig(
                            path=settings.apps_dir / "existing" / "nodock.yml",
                            name="existing",
                            port=19444,
                        )
                    )
                    with self.assertLogs("nodock.services.config_state", level="WARNING"):
                        await reconcile_app_configs(settings, db)
                    # A YAML/DB conflict is isolated and does not break startup.
                    existing = (await db.execute(select(App).where(App.name == "existing"))).scalar_one()
                    self.assertIsNone(existing.port)
                    self.assertEqual(existing.start_command, "new")
            finally:
                await engine.dispose()

    async def test_adds_snapshot_commit_to_a_database_without_it(self):
        from nodock.models import Snapshot

        with tempfile.TemporaryDirectory() as tmp:
            settings = replace(get_settings(), home=Path(tmp))
            engine = create_engine(settings)
            factory = create_session_factory(engine)
            try:
                async with engine.begin() as connection:
                    await connection.run_sync(
                        lambda sync: Base.metadata.create_all(
                            sync, tables=[table for table in Base.metadata.sorted_tables if table.name != "snapshots"]
                        )
                    )
                    # The snapshots table as migration 0001 created it.
                    await connection.execute(text(
                        "CREATE TABLE snapshots (id INTEGER PRIMARY KEY, app_id INTEGER NOT NULL, name VARCHAR(180) NOT NULL, "
                        "description TEXT, archive_path TEXT NOT NULL, size_bytes INTEGER, runtime_type VARCHAR(24), "
                        "runtime_version VARCHAR(40), trigger VARCHAR(40), pinned BOOLEAN NOT NULL, "
                        "created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL)"
                    ))
                    await connection.execute(text(
                        "INSERT INTO apps (name, runtime_type, source_type, source_branch, status) "
                        "VALUES ('old', 'node', 'git', 'main', 'stopped')"
                    ))
                    await connection.execute(text(
                        "INSERT INTO snapshots (app_id, name, archive_path, pinned) VALUES (1, 'before', 'a.zip', 0)"
                    ))
                await init_db(engine)
                await init_db(engine)
                async with factory() as db:
                    snapshot = (await db.execute(select(Snapshot))).scalar_one()
                    self.assertEqual(snapshot.name, "before")
                    self.assertIsNone(snapshot.commit_hash)
                    snapshot.commit_hash = "a" * 40
                    await db.commit()
            finally:
                await engine.dispose()


class ApplicationFactoryTests(unittest.TestCase):
    def test_construction_has_no_filesystem_side_effects_and_instances_are_isolated(self):
        from nodock.web.application import create_app

        with tempfile.TemporaryDirectory() as tmp:
            base = replace(get_settings(), admin_password="admin", pm2_binary="/absent-test-pm2")
            first = create_app(replace(base, home=Path(tmp) / "first"))
            second = create_app(replace(base, home=Path(tmp) / "second"))
            self.assertFalse(first.state.settings.home.exists())
            self.assertFalse(second.state.settings.home.exists())
            with TestClient(first) as a, TestClient(second) as b:
                self.assertIsNot(first.state.engine, second.state.engine)
                self.assertIsNot(first.state.session_factory, second.state.session_factory)
                self.assertEqual(a.get("/health").status_code, 200)
                self.assertEqual(b.get("/health").status_code, 200)
                self.assertEqual(a.post("/login", data={"username": "admin", "password": "admin"}).status_code, 200)
                self.assertEqual(b.get("/apps/new", follow_redirects=False).status_code, 303)
                self.assertIs(first.state.routes.settings, first.state.settings)
                self.assertIs(second.state.routes.settings, second.state.settings)
