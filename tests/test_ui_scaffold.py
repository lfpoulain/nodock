"""Phase 2 scaffolding: labels, Jinja filters and macros, app_state, split app page, shared static files."""

from __future__ import annotations

import re
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from unittest.mock import patch

from fastapi.testclient import TestClient

from nodock.config import get_settings
from tests.runtime_fixtures import seed_node_runtime
from nodock.web.labels import duration, filesize, is_secret_key, isotime, localtime


class FilterTests(unittest.TestCase):
    def test_duration(self):
        self.assertEqual(duration(42), "42 s")
        self.assertEqual(duration(185), "3 min 5 s")
        self.assertEqual(duration(3720), "1 h 2 min")
        self.assertEqual(duration(None), "-")

    def test_filesize_uses_decimal_comma(self):
        self.assertEqual(filesize(512), "512 octets")
        self.assertEqual(filesize(int(12.4 * 1024 * 1024)), "12,4 Mo")
        self.assertEqual(filesize(None), "-")

    def test_localtime_treats_naive_as_utc(self):
        naive = datetime(2026, 1, 15, 10, 30, 0)
        aware = naive.replace(tzinfo=timezone.utc).astimezone()
        self.assertEqual(localtime(naive), aware.strftime("%d/%m %H:%M"))
        self.assertEqual(localtime(naive, "full"), aware.strftime("%d/%m/%Y %H:%M:%S"))
        self.assertEqual(isotime(naive), aware.isoformat(timespec="seconds"))
        self.assertEqual(localtime(None), "-")
        self.assertEqual(localtime("not a date"), "-")

    def test_secret_keys(self):
        self.assertTrue(is_secret_key("API_TOKEN"))
        self.assertTrue(is_secret_key("db_password"))
        self.assertFalse(is_secret_key("LOG_LEVEL"))


class ScaffoldPageTests(unittest.TestCase):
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
        self.client.post("/login", data={"username": "admin", "password": "admin"})
        page = self.client.get("/apps/new")
        self.csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        from nodock.web.routes import app_create

        async def preload(config, *args):
            return config, "Modele importe"

        with patch.object(app_create, "_preload_remote_config_for_new_app", side_effect=preload):
            created = self.client.post(
                "/apps",
                data={
                    "csrf_token": self.csrf,
                    "name": "sample",
                    "source_url": "/fixture.git",
                    "source_branch": "main",
                    "runtime_type": "node",
                    "start_command": "node server.js",
                },
                follow_redirects=False,
            )
        assert created.status_code == 303, created.text

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def test_routes_are_registered_once(self):
        paths = [(route.path, tuple(sorted(route.methods or ()))) for route in self.app.routes if hasattr(route, "methods")]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertNotIn(("/api/v1/sync/pm2", ("POST",)), paths)

    def test_app_page_is_split_and_loads_shared_scripts(self):
        page = self.client.get("/apps/sample")
        self.assertEqual(page.status_code, 200)
        # Server-side tabs: each link opens a page that renders only its own panel.
        panels = ("overview", "config", "variables", "files", "backups")
        for panel in panels:
            tab = self.client.get(f"/apps/sample?tab={panel}")
            self.assertEqual(tab.status_code, 200)
            self.assertIn(f'id="panel-{panel}"', tab.text)
            self.assertEqual(tab.text.count('class="tab-panel"'), 1)
            self.assertIn(f'<a class="tab active" href="/apps/sample?tab={panel}" aria-current="page">', tab.text)
        self.assertNotIn('id="panel-config"', page.text)
        self.assertNotIn('id="panel-danger"', page.text)
        self.assertIn('id="danger"', self.client.get("/apps/sample?tab=config").text)
        self.assertIn('id="app-page"', page.text)
        self.assertIn('data-app="sample"', page.text)
        self.assertIn("/static/js/app-detail.js", page.text)
        self.assertIn("/static/js/nodock.js", page.text)
        self.assertIn("window.NODOCK_LABELS", page.text)
        self.assertNotIn("function openTab", page.text)

    def test_only_the_active_tab_is_built(self):
        from nodock.web.routes.config import ConfigRoutes
        from nodock.web.routes.files import FileRoutes
        from nodock.web.routes.lifecycle import LifecycleRoutes

        builders = [
            patch.object(ConfigRoutes, "_config_tab_context", side_effect=AssertionError("config built")),
            patch.object(ConfigRoutes, "_variables_tab_context", side_effect=AssertionError("variables built")),
            patch.object(FileRoutes, "_files_tab_context", side_effect=AssertionError("files built")),
            patch.object(LifecycleRoutes, "_backups_tab_context", side_effect=AssertionError("backups built")),
        ]
        for builder in builders:
            builder.start()
            self.addCleanup(builder.stop)
        self.assertEqual(self.client.get("/apps/sample").status_code, 200)
        self.assertEqual(self.client.get("/apps/sample?tab=nonsense").status_code, 200)

    def test_flash_messages_come_from_the_url(self):
        page = self.client.get("/apps/sample?error=Boom&warning=Attention&message=Fait")
        self.assertIn('<div class="form-error"', page.text)
        self.assertIn("Boom", page.text)
        self.assertIn('<div class="form-warn"', page.text)
        self.assertIn('<div class="form-success"', page.text)

    def test_shared_static_files_are_served(self):
        for name in ("nodock", "log-viewer", "app-detail", "config-form", "deploy-recap", "app-new", "env-editor", "config-editor"):
            self.assertEqual(self.client.get(f"/static/js/{name}.js").status_code, 200, name)

    def test_macros_render_french_labels(self):
        templates = self.app.state.templates.env
        source = (
            '{% from "_macros.html" import status_badge, job_badge, deploy_result, chip, scope_chip, change_chip,'
            ' masked, when, commit, trigger_label, snapshot_trigger, crumb_sep %}'
            "{{ status_badge('running') }}|{{ status_badge('draft') }}|{{ job_badge('queued') }}"
            "|{{ deploy_result('failed', true) }}|{{ chip('ok', 'x') }}|{{ scope_chip('next') }}|{{ scope_chip('now') }}"
            "|{{ change_chip('added') }}|{{ change_chip('supprime') }}|{{ masked('') }}|{{ masked('s3') }}"
            "|{{ commit('abcdef1234', 'sujet') }}|{{ trigger_label('manual-clean-data') }}|{{ snapshot_trigger('pre-deploy') }}"
            "|{{ when(none) }}"
        )
        html = templates.from_string(source).render()
        for expected in (
            "en marche",
            "jamais deploye",
            "en attente",
            "echoue - version precedente restauree",
            "Au prochain deploy",
            "Applique immediatement",
            "nouveau",
            "supprime",
            "vide - a remplir",
            'data-value="s3"',
            "abcdef1",
            "Deploy (donnees effacees)",
            "avant deploy",
        ):
            self.assertIn(expected, html)

    def test_app_state_of_a_draft(self):
        import asyncio

        async def run():
            from sqlalchemy import select

            from nodock.models import App

            async with self.app.state.session_factory() as db:
                row = (await db.execute(select(App).where(App.name == "sample"))).scalar_one()

                class Req:
                    url = type("U", (), {"hostname": "localhost"})()
                    app = self.app

                return await self.app.state.routes.app_state(Req(), db, row)

        state = asyncio.run(run())
        self.assertTrue(state["is_draft"])
        self.assertEqual(state["display_status"], "draft")
        self.assertIsNone(state["deployed"])
        self.assertTrue(state["pending"]["first_deploy"])
        self.assertIsNone(state["last_deploy"])
        self.assertIsNone(state["active_job"])
        self.assertEqual(state["links"], {"public_url": None, "direct_url": None})


if __name__ == "__main__":
    unittest.main()
