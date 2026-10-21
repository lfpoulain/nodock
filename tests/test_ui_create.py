"""Phase 2 (U3): URL-first new app page, POST /apps after=recap|save, versions page and settings renames."""

from __future__ import annotations

import html
import importlib
import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from nodock.config import get_settings
from nodock.services.app_config import read_app_config
from nodock.services.git_remote import RemoteRepo
from tests.runtime_fixtures import seed_node_runtime


class CreateUiTests(unittest.TestCase):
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
        self.client.post("/login", data={"username": "admin", "password": "admin"})
        self.csrf = re.search(r'name="csrf_token" value="([^"]+)"', self.client.get("/apps/new").text).group(1)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def create(self, preload_config=lambda config: config, **overrides):
        async def preload(config, *args):
            return preload_config(config), "Modele importe"

        data = {
            "csrf_token": self.csrf,
            "name": "sample",
            "source_url": "/fixture.git",
            "source_branch": "main",
            "runtime_type": "node",
            "start_command": "node server.js",
            **overrides,
        }
        with patch.object(self.web, "_preload_remote_config_for_new_app", side_effect=preload):
            return self.client.post("/apps", data=data, follow_redirects=False)

    # --- 2.2 the page ---------------------------------------------------------------------------

    def test_new_app_page_is_url_first_with_the_blueprint_labels(self):
        page = html.unescape(self.client.get("/apps/new").text)
        for label in (
            "Colle l'URL de ton depot Git",
            "URL du depot Git",
            "Depot Git",
            "Ce que NoDock va lancer",
            "Nom de l'app",
            "Commande de demarrage",
            "Options avancees",
            "Commande d'installation",
            "Commande de build",
            "Commande avant demarrage",
            "Enregistrer sans deployer",
            "Continuer",
            "Rien n'est lance avant ta confirmation",
            "https://github.com/moi/mon-script.git",
        ):
            self.assertIn(label, page)
        for banned in ("Branches</button>", "Git uniquement", ">Source<", "Continuer vers les variables", "Static<"):
            self.assertNotIn(banned, page)
        self.assertIn('name="ignore_repo_port"', page)
        self.assertIn('/static/js/app-new.js', page)
        # The hidden default submit comes first: Enter means "Continuer", never "Enregistrer sans deployer".
        self.assertLess(page.index('name="after" value="recap"'), page.index('name="after" value="save"'))

    def test_subdomain_field_only_when_an_address_template_exists(self):
        self.assertNotIn('name="subdomain"', self.client.get("/apps/new").text)
        self.client.post(
            "/settings/instance",
            data={"csrf_token": self.csrf, "app_url_template": "https://{subdomain}.example.com", "app_host": ""},
            follow_redirects=False,
        )
        page = self.client.get("/apps/new").text
        self.assertIn('name="subdomain"', page)
        self.assertIn("https://{subdomain}.example.com", page)

    def test_error_rerenders_with_every_submitted_value_and_opens_advanced_options(self):
        response = self.create(name="Bad Name!", install_command="make install", build_command="make")
        self.assertEqual(response.status_code, 400)
        page = response.text
        self.assertIn("form-error", page)
        self.assertIn('value="/fixture.git"', page)
        self.assertIn('value="make install"', page)
        self.assertIn('id="advanced-options" open', page)
        self.assertNotRegex(page, r'id="launch-card"[^>]*hidden')

    def test_detection_payload_lists_markers_and_env_example(self):
        from nodock.web import repository

        files = {"package.json": '{"scripts": {"start": "node index.js"}}', ".env.example": "A=1\nB=\nC=\n"}
        repo = RemoteRepo("https://example.test/a/b.git", "main", files, "http")
        with patch.object(repository, "inspect_remote_repo", new=AsyncMock(return_value=repo)):
            data = asyncio_run(repository._inspect_git_runtime(self.settings, repo.source_url, "main"))
        self.assertEqual(data["env_example"], {"found": True, "count": 3, "empty": 2})
        self.assertIn("package.json", data["marker_files"])
        self.assertTrue(data["repo_config"]["found"] is False)
        self.assertEqual(data["sources"]["start_command"], "detection")

    # --- POST /apps ---------------------------------------------------------------------------

    def test_continue_goes_to_the_recap_and_save_goes_to_the_app_page(self):
        response = self.create(after="recap")
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers["location"].startswith("/apps/sample/deploy?message="), response.headers)
        self.assertEqual(self.create(name="other", after="save").headers["location"].split("?")[0], "/apps/other")

    def test_default_after_is_the_recap(self):
        self.assertTrue(self.create().headers["location"].startswith("/apps/sample/deploy"))

    def test_warnings_travel_as_warning_not_as_success_message(self):
        async def failing(config, *args):
            raise OSError("disk full")

        data = {"csrf_token": self.csrf, "name": "sample", "source_url": "/fixture.git", "source_branch": "main"}
        with patch.object(self.web, "_preload_remote_config_for_new_app", side_effect=failing):
            response = self.client.post("/apps", data=data, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        location = response.headers["location"]
        self.assertIn("&warning=Preparation+distante+ignoree", location)
        self.assertNotIn("message=Preparation", location)

    def test_repository_port_is_kept_unless_ignore_repo_port_is_checked(self):
        def with_port(config):
            return replace(config, port=18321)

        self.assertEqual(self.create(preload_config=with_port).status_code, 303)
        self.assertEqual(read_app_config(self.settings.apps_dir / "sample").port, 18321)
        self.assertEqual(
            self.create(preload_config=with_port, name="second", ignore_repo_port="1").status_code, 303
        )
        self.assertIsNone(read_app_config(self.settings.apps_dir / "second").port)

    def test_a_typed_port_wins_over_ignore_repo_port(self):
        import socket

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        response = self.create(port=str(port), ignore_repo_port="1")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(read_app_config(self.settings.apps_dir / "sample").port, port)

    def test_detected_install_and_build_commands_are_not_stored(self):
        self.assertEqual(self.create(runtime_type="auto", start_command="", install_command="", build_command="").status_code, 303)
        config = read_app_config(self.settings.apps_dir / "sample")
        self.assertIsNone(config.install_command)
        self.assertIsNone(config.build_command)

    def test_env_example_prefills_the_prepared_env_once(self):
        from nodock.web import repository

        repo = RemoteRepo("/fixture.git", "main", {".env.example": "A=1\nAPI_KEY=\n"}, "http")
        data = {"csrf_token": self.csrf, "name": "sample", "source_url": "/fixture.git", "source_branch": "main"}
        with patch.object(repository, "inspect_remote_repo", new=AsyncMock(return_value=repo)):
            response = self.client.post("/apps", data=data, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        env = (self.settings.apps_dir / "sample" / ".env").read_text()
        self.assertIn("A=1", env)
        self.assertIn("API_KEY=", env)

    # --- 2.15 versions page -------------------------------------------------------------------

    def test_versions_page_labels(self):
        page = self.client.get("/settings/runtimes").text
        content = page.split("</aside>")[-1]  # the sidebar entry belongs to the shell, not to this page
        for label in (
            "Versions Python et Node",
            "Les apps en Auto utilisent la version par defaut.",
            "Utilisee par",
            "Details techniques",
            "Relire le dossier des versions",
            "par defaut",
            "Aucune version Python installee. Le premier deploy en installera une automatiquement.",
        ):
            self.assertIn(label, page)
        for banned in (">Runtimes<", "Scanner", "Jobs runtime", "Runtimes Python et Node"):
            self.assertNotIn(banned, content)

    def test_versions_page_shows_usage_and_disables_delete_while_in_use(self):
        self.assertIn("Aucune app", self.client.get("/settings/runtimes").text)
        self.assertEqual(self.create(runtime_version="24").status_code, 303)
        page = self.client.get("/settings/runtimes").text
        self.assertIn('href="/apps/sample"', page)
        self.assertIn("au prochain deploy", page)
        self.assertRegex(page, r'<button class="btn btn-sm btn-danger" type="submit" disabled title="Utilisee par : sample">')

    def test_auto_usage_is_labelled_auto(self):
        self.assertEqual(self.create(runtime_version="").status_code, 303)
        page = self.client.get("/settings/runtimes").text
        self.assertIn("(auto)", page)

    def test_versions_page_banners_and_no_raw_json_on_errors(self):
        page = self.client.get("/settings/runtimes?error=Version+introuvable").text
        self.assertRegex(page, r'class="form-error"[^>]*>\s*Version introuvable')
        response = self.client.post(
            "/settings/runtimes/node/9999/delete", data={"csrf_token": self.csrf}, follow_redirects=False
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("/settings/runtimes?error=", response.headers["location"])
        response = self.client.post(
            "/settings/runtimes/python/9999/default", data={"csrf_token": self.csrf}, follow_redirects=False
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])
        self.assertEqual(self.client.get(response.headers["location"]).status_code, 200)

    def test_deleting_a_version_in_use_comes_back_with_an_error_banner(self):
        self.assertEqual(self.create(runtime_version="24").status_code, 303)
        from nodock.models import NodeVersion
        from sqlalchemy import select

        async def version_id():
            async with self.app.state.session_factory() as db:
                return (await db.execute(select(NodeVersion.id))).scalars().first()

        runtime_id = self.client.portal.call(version_id)
        response = self.client.post(
            f"/settings/runtimes/node/{runtime_id}/delete", data={"csrf_token": self.csrf}, follow_redirects=False
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("utilisee+par+l%27app+sample", response.headers["location"])
        self.assertIn("utilisee par l'app sample", html.unescape(self.client.get(response.headers["location"]).text))

    def test_install_job_in_progress_is_announced(self):
        from nodock.models import Job

        async def add_job():
            async with self.app.state.session_factory() as db:
                db.add(Job(kind="node-install", title="Installation Node 25.0.0", status="running"))
                await db.commit()

        self.client.portal.call(add_job)
        page = self.client.get("/settings/runtimes").text
        self.assertIn("Installation de Node 25.0.0 en cours...", page)

    # --- /settings renames --------------------------------------------------------------------

    def test_settings_labels(self):
        page = html.unescape(self.client.get("/settings").text)
        self.assertIn("Chemins de l'instance", page)
        self.assertIn("Journal NoDock", page)
        self.assertIn("Copiees dans une app quand tu les inseres", page)
        self.assertNotIn("Logs Python</a>", page.split("</aside>")[-1])
        self.assertNotIn("Runtimes Python et Node", page)


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


if __name__ == "__main__":
    unittest.main()
