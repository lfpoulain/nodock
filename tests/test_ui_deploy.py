"""Deploy flow (BLUEPRINT 2.9 / 4.2): recap page, confirmation, Git status and S10 runtime install."""

from __future__ import annotations

import re
import subprocess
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
from nodock.models import App, NodeVersion, PythonVersion
from nodock.services import deploy as deploy_service
from nodock.services import deploy_preflight
from nodock.services.app_config import AppConfig, app_config_path, read_app_config, write_app_config
from nodock.services.deployed_state import record_deployed_state
from tests.runtime_fixtures import seed_node_runtime

PYTHON_VERSIONS = ["3.14.0", "3.13.2", "3.12.10"]


def fake_python(settings, version: str) -> None:
    binary = settings.runtimes_dir / "python" / version / "bin" / "python3"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text(f"#!/bin/sh\necho 'Python {version}'\n")
    binary.chmod(0o755)


def fake_node(settings, version: str) -> None:
    seed_node_runtime(settings, version)


def git(source: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True, text=True).stdout.strip()


class RecommendedVersionTests(unittest.TestCase):
    def test_python_prefers_the_highest_version_with_a_patch_release(self):
        self.assertEqual(deploy_preflight.recommended_python_version(PYTHON_VERSIONS), "3.13.2")
        self.assertEqual(deploy_preflight.recommended_python_version(["3.14.1", "3.13.2"]), "3.14.1")
        self.assertEqual(deploy_preflight.recommended_python_version(["3.14.0", "3.13.0"]), "3.14.0")
        self.assertIsNone(deploy_preflight.recommended_python_version([]))

    def test_node_takes_the_first_listed_version_which_is_the_highest_lts(self):
        self.assertEqual(deploy_preflight.recommended_node_version(["22.11.0", "20.18.0", "23.3.0"]), "22.11.0")

    def test_no_scan_hint_is_left_in_the_sources(self):
        root = Path(deploy_service.__file__).resolve().parents[1]
        for path in root.rglob("*"):
            if path.suffix in {".py", ".html", ".js"}:
                self.assertNotIn("ance un scan", path.read_text(encoding="utf-8"), str(path))


class RuntimeInstallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.tmp.name))
        self.settings.runtimes_dir.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(self.settings)
        await init_db(self.engine)
        self.factory = create_session_factory(self.engine)
        self.log = Path(self.tmp.name) / "deploy.log"

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.tmp.cleanup()

    async def rows(self, model):
        async with self.factory() as db:
            return list((await db.execute(select(model))).scalars())

    async def test_auto_python_is_installed_and_made_default(self):
        installer = AsyncMock(side_effect=lambda settings, version, log: fake_python(settings, version))
        with (
            patch.object(deploy_preflight, "fetch_available_versions", new=AsyncMock(return_value=PYTHON_VERSIONS)),
            patch.object(deploy_service, "install_python_version", new=installer),
        ):
            info = await deploy_preflight.runtime_preflight(self.factory, "static", None)
            self.assertEqual(info.severity, "info")
            self.assertEqual(info.message, "Python 3.13.2 sera installe automatiquement (aucune version Python installee).")
            await deploy_service.ensure_runtime_for_deploy(self.settings, self.factory, "python", "auto", self.log)
        installer.assert_awaited_once()
        self.assertEqual(installer.await_args.args[1], "3.13.2")
        rows = await self.rows(PythonVersion)
        self.assertEqual([(row.version, row.installed, row.is_default) for row in rows], [("3.13.2", True, True)])
        self.assertIn("installation automatique de Python 3.13.2", self.log.read_text())
        self.assertIsNone(await deploy_preflight.runtime_preflight(self.factory, "python", None))

    async def test_auto_node_installs_the_highest_lts(self):
        installer = AsyncMock(side_effect=lambda settings, version, log: fake_node(settings, version))
        with (
            patch.object(deploy_preflight, "fetch_available_node_versions", new=AsyncMock(return_value=["22.11.0", "20.18.0"])),
            patch.object(deploy_service, "install_node_version", new=installer),
        ):
            await deploy_service.ensure_runtime_for_deploy(self.settings, self.factory, "node", None, self.log)
        self.assertEqual(installer.await_args.args[1], "22.11.0")
        rows = await self.rows(NodeVersion)
        self.assertEqual([(row.version, row.is_default) for row in rows], [("22.11.0", True)])

    async def test_explicit_missing_version_stays_an_error(self):
        installer = AsyncMock()
        with patch.object(deploy_service, "install_python_version", new=installer):
            issue = await deploy_preflight.runtime_preflight(self.factory, "python", "3.12")
            self.assertEqual(issue.severity, "error")
            self.assertIn("Python 3.12 n'est pas installe", issue.message)
            with self.assertRaisesRegex(RuntimeError, "Python 3.12 n'est pas installe"):
                await deploy_service.ensure_runtime_for_deploy(self.settings, self.factory, "python", "3.12", self.log)
        installer.assert_not_awaited()

    async def test_installed_runtime_is_used_without_download(self):
        fake_python(self.settings, "3.12.10")
        fetch = AsyncMock(return_value=PYTHON_VERSIONS)
        installer = AsyncMock()
        with (
            patch.object(deploy_preflight, "fetch_available_versions", new=fetch),
            patch.object(deploy_service, "install_python_version", new=installer),
        ):
            # Files present but never scanned: the deploy scans before deciding to install.
            await deploy_service.ensure_runtime_for_deploy(self.settings, self.factory, "python", None, self.log)
        installer.assert_not_awaited()
        fetch.assert_not_awaited()
        self.assertEqual([row.version for row in await self.rows(PythonVersion)], ["3.12.10"])

    async def test_unreadable_version_list_is_a_warning(self):
        with patch.object(deploy_preflight, "fetch_available_versions", new=AsyncMock(side_effect=RuntimeError("hors ligne"))):
            issue = await deploy_preflight.runtime_preflight(self.factory, "python", None)
        self.assertEqual(issue.severity, "warning")
        self.assertIn("hors ligne", issue.message)


class DeployRecapPageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = replace(
            get_settings(), home=Path(self.tmp.name), admin_password="admin", pm2_binary="/absent-test-pm2"
        )
        from nodock.web.application import create_app

        self.app = create_app(self.settings)
        seed_node_runtime(self.settings)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.factory = self.app.state.session_factory
        self.client.post("/login", data={"username": "admin", "password": "admin"})
        self.csrf = re.search(r'name="csrf_token" value="([^"]+)"', self.client.get("/apps/new").text).group(1)
        self.source = Path(self.tmp.name) / "repo"
        self.source.mkdir()
        git(self.source, "init", "-b", "main")
        git(self.source, "config", "user.name", "NoDock Tests")
        git(self.source, "config", "user.email", "tests@nodock.local")
        self.commit("Initial version")
        self.root = self.settings.apps_dir / "sample"

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def commit(self, message: str) -> str:
        (self.source / "server.js").write_text(f"// {message}\nsetInterval(() => {{}}, 1000)")
        (self.source / ".env.example").write_text("API_KEY=\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-m", message)
        return git(self.source, "rev-parse", "HEAD")

    def make_app(self, **overrides) -> AppConfig:
        self.root.mkdir(parents=True, exist_ok=True)
        config = AppConfig(
            path=app_config_path(self.root), name="sample", source_url=str(self.source), source_branch="main",
            runtime_type="node", start_command="node server.js", **overrides,
        )
        write_app_config(config)

        async def insert():
            async with self.factory() as db:
                db.add(App(name="sample", runtime_type="node", source_url=str(self.source), source_branch="main"))
                await db.commit()

        self.client.portal.call(insert)
        return config

    def deploy_current(self, env: dict[str, str] | None = None) -> str:
        sha = git(self.source, "rev-parse", "HEAD")
        subprocess.run(["git", "clone", "--quiet", str(self.source), str(self.root / "current")], check=True)
        record_deployed_state(self.root, read_app_config(self.root), env or {}, commit_hash=sha)

        async def running():
            async with self.factory() as db:
                app = (await db.execute(select(App).where(App.name == "sample"))).scalar_one()
                app.pm2_name, app.status = "nodock-sample", "running"
                await db.commit()

        self.client.portal.call(running)
        return sha

    def recap(self, query: str = "") -> str:
        response = self.client.get(f"/apps/sample/deploy{query}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.text

    def test_first_deploy(self):
        self.make_app()
        (self.root / ".env").write_text("API_KEY=\nMODE=prod\n")
        sha = git(self.source, "rev-parse", "HEAD")
        page = self.recap()
        self.assertIn("<h1>Premier deploy</h1>", page)
        self.assertIn(f"Premier deploy de main, commit {sha[:7]} &#34;Initial version&#34;.", page)
        self.assertIn("Lancer le premier deploy", page)
        self.assertIn("Rien n'est deploye.", page)
        self.assertIn("2 variables", page)
        self.assertIn("Variables vides : API_KEY", page)
        self.assertIn("/apps/sample/env/edit?next=deploy", page)
        self.assertIn("S'il echoue, rien n'est demarre", page)
        # A first deploy with an empty data/ hides the wipe option.
        self.assertNotIn('name="reset_data"', page)
        self.assertNotIn("Lance un scan", page)
        self.assertNotIn('title="Corrige les erreurs ci-dessus"', page)

    def test_first_python_deploy_announces_the_automatic_install(self):
        self.make_app()
        write_app_config(replace(read_app_config(self.root), runtime_type="python", start_command="python server.py"))
        (self.source / "server.py").write_text("print('ok')\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-m", "Python entry point")
        with patch.object(deploy_preflight, "fetch_available_versions", new=AsyncMock(return_value=PYTHON_VERSIONS)):
            page = self.recap()
        self.assertIn("Python 3.13.2 sera installe automatiquement (aucune version Python installee).", page)
        self.assertIn('class="form-info"', page)

    def test_new_commit_lists_commits_and_confirms(self):
        self.make_app()
        self.deploy_current()
        self.commit("Fix the app")
        self.commit("Polish")
        page = self.recap()
        self.assertIn("<h1>Deployer</h1>", page)
        self.assertIn("Ce deploy installe 2 nouveaux commits.", page)
        self.assertIn("2 nouveaux commits</span>", page)
        self.assertIn("Fix the app", page)
        self.assertIn("Aucune modification de configuration.", page)
        self.assertNotIn('id="repo-config-warning"', page)
        self.assertIn("Variables suggerees par .env.example absentes : API_KEY", page)
        self.assertIn("/apps/sample/env/edit?add=API_KEY&next=deploy", page)
        token = re.search(r'name="plan_token" value="([^"]+)"', page).group(1)
        prepared = re.search(r'name="prepared_hash" value="([^"]+)"', page).group(1)
        enqueue = AsyncMock(return_value=SimpleNamespace(id=7))
        with patch.object(self.app.state.job_runner, "enqueue", new=enqueue):
            response = self.client.post(
                "/apps/sample/deploy",
                data={"csrf_token": self.csrf, "plan_token": token, "prepared_hash": prepared, "reset_data": "1"},
                follow_redirects=False,
            )
        self.assertEqual(response.headers["location"], "/jobs/7")
        self.assertEqual(enqueue.await_args.kwargs["title"], "Deploy de sample (donnees effacees)")

    def test_a_changed_repository_nodock_yml_is_signalled_not_applied(self):
        self.make_app()
        self.deploy_current()
        (self.source / "nodock.yml").write_text("start:\n  command: node worker.js\n")
        self.commit("Switch to the worker")
        page = self.recap()
        self.assertIn('id="repo-config-warning"', page)
        self.assertIn("Il propose d'autres reglages : Commande de demarrage.", page)
        self.assertIn("/apps/sample/config/edit?load=repo&next=deploy", page)
        self.assertEqual(read_app_config(self.root).start_command, "node server.js")

    def test_nothing_changed(self):
        self.make_app()
        self.deploy_current()
        page = self.recap()
        self.assertIn("Rien n&#39;a change depuis le dernier deploy. Deployer reinstalle la meme version", page)
        self.assertIn("Meme commit", page)
        self.assertIn("Si le deploy echoue, la version actuelle est restauree automatiquement.", page)

    def test_pending_variables_are_listed_by_key_only(self):
        self.make_app()
        self.deploy_current({"MODE": "old", "GONE": "x"})
        (self.root / ".env").write_text("MODE=secret-new-value\nTOKEN=abc\n")
        page = self.recap()
        sha = git(self.source, "rev-parse", "HEAD")
        self.assertIn(f"Meme code (commit {sha[:7]}) : ce deploy applique 3 modifications en attente.", page)
        self.assertIn("modifie", page)
        self.assertIn("nouveau", page)
        self.assertIn("supprime", page)
        self.assertNotIn("secret-new-value", page)

    def test_reset_data_option(self):
        self.make_app(storage_paths=("db",))
        self.deploy_current()
        (self.root / "data" / "db").mkdir(parents=True)
        (self.root / "data" / "db" / "app.sqlite3").write_bytes(b"x" * 2048)
        page = self.recap("?reset_data=1")
        self.assertRegex(page, r'name="reset_data" value="1" form="deploy-confirm-form" data-reset-data\s+checked')
        self.assertIn("Effacer les donnees et deployer", page)
        self.assertIn("btn btn-danger", page)
        self.assertIn("Vider le dossier persistant avant le deploy", page)
        self.assertIn("conserve</span>", page)
        self.assertIn("/apps/sample?tab=config&next=deploy&amp;reset_data=1", page)

    def test_preflight_error_blocks_with_a_fix_link(self):
        self.make_app()
        write_app_config(replace(read_app_config(self.root), start_command=None))
        page = self.recap()
        self.assertIn("Commande de demarrage introuvable : indique comment lancer ton app.", page)
        self.assertIn('href="/apps/sample?tab=config&amp;next=deploy#start"', page)
        self.assertIn('title="Corrige les erreurs ci-dessus"', page)

    def test_unreadable_repository_shows_the_error_and_disables_confirm(self):
        self.make_app()
        write_app_config(replace(read_app_config(self.root), source_url=str(Path(self.tmp.name) / "missing")))
        page = self.recap()
        self.assertIn("Impossible de lire le depot Git :", page)
        self.assertIn("Reessayer", page)
        self.assertIn('title="Corrige les erreurs ci-dessus"', page)

    def test_recap_shows_the_message_and_warning_sent_after_creation(self):
        self.make_app()
        page = self.recap("?message=Depot+lu&warning=Port+deja+pris")
        self.assertEqual(page.count("Depot lu"), 1)
        self.assertEqual(page.count("Port deja pris"), 1)
        self.assertIn('<div class="form-success"', page)
        self.assertIn('<div class="form-warn"', page)

    def test_busy_app_sends_back_to_the_recap_with_a_warning(self):
        self.make_app()

        async def hold():
            async with self.factory() as db:
                app_id = (await db.execute(select(App.id).where(App.name == "sample"))).scalar_one()
            lock = self.app.state.job_runner._lock_for_app(app_id)
            await lock.acquire()
            return lock

        lock = self.client.portal.call(hold)
        try:
            response = self.client.post("/apps/sample/deploy", data={"csrf_token": self.csrf}, follow_redirects=False)
        finally:
            self.client.portal.call(lock.release)
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers["location"].startswith("/apps/sample/deploy?warning="))
        self.assertIn("Une tache est deja en cours pour cette app.", self.recap("?warning=Une+tache+est+deja+en+cours+pour+cette+app."))
