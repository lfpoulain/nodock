from __future__ import annotations

import importlib
import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from nodock.config import get_settings
from nodock.models import App
from nodock.security import LoginThrottle
from nodock.services.app_config import read_app_config
from nodock.services.app_env import read_local_env_values
from tests.runtime_fixtures import seed_node_runtime
from tests.test_config_parsing import TRICKY_ENV_VALUES


class ConfigWebTests(unittest.TestCase):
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
        self.login()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def login(self, password: str = "admin"):
        self.client.post("/login", data={"username": "admin", "password": password})
        self.csrf = re.search(r'name="csrf_token" value="([^"]+)"', self.client.get("/apps/new").text).group(1)

    def create(self, name: str = "sample", **overrides):
        async def preload(config, *args):
            return config, "Modele importe"

        data = {
            "csrf_token": self.csrf,
            "name": name,
            "source_url": "/fixture.git",
            "source_branch": "main",
            "runtime_type": "node",
            "start_command": "node server.js",
            "port": "auto",
            **overrides,
        }
        with patch.object(self.web, "_preload_remote_config_for_new_app", side_effect=preload):
            response = self.client.post("/apps", data=data, follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        return self.settings.apps_dir / name

    def post(self, path: str, **data):
        return self.client.post(path, data={"csrf_token": self.csrf, **data}, follow_redirects=False)

    def test_damaged_prepared_config_keeps_pages_up_and_points_to_the_editor(self):
        root = self.create()
        (root / "nodock.yml").write_text("runtime:\n  type: node\n  version: '>=22'\n", encoding="utf-8")
        for path in ("/", "/apps/sample", "/apps/sample/config/edit", "/settings"):
            with self.subTest(path=path):
                page = self.client.get(path)
                self.assertEqual(page.status_code, 200, page.text[-500:])
                self.assertIn('href="/apps/sample/config/edit"', page.text)
                self.assertIn("Configuration invalide pour sample", page.text)
        self.assertIn("version: &#39;&gt;=22&#39;", self.client.get("/apps/sample/config/edit").text)
        api = self.client.get("/api/v1/apps")
        self.assertEqual(api.status_code, 200)
        self.assertIn("Version Node invalide", api.json()[0]["config_error"])
        self.assertEqual(self.client.get("/api/v1/apps/sample").status_code, 200)

        action = self.post("/apps/sample/settings", start_command="node other.js")
        self.assertEqual(action.status_code, 409)
        self.assertIn('href="/apps/sample/config/edit"', action.text)
        self.assertEqual(self.post("/apps/sample/env/edit", env_key="A", env_value="1").status_code, 409)

        # A failed save re-renders the editor (no 500) and keeps the typed text.
        failed = self.post("/apps/sample/config/edit", nodock_config_text="runtime: {type: nope}\n")
        self.assertEqual(failed.status_code, 400)
        self.assertIn("type: nope", failed.text)

        fixed = self.post("/apps/sample/config/edit", nodock_config_text="runtime:\n  type: node\n  version: '24'\n")
        self.assertEqual(fixed.status_code, 303)
        self.assertIn("Sera+applique+au+prochain+deploy", fixed.headers["location"])
        self.assertNotIn("Configuration invalide", self.client.get("/").text)

    def test_damaged_deployed_state_does_not_break_the_dashboard(self):
        root = self.create()
        (root / ".nodock").mkdir()
        (root / ".nodock" / "deployed-state.json").write_text("{not json", encoding="utf-8")

        async def mark_running():
            async with self.factory() as db:
                app = (await db.execute(select(App).where(App.name == "sample"))).scalar_one()
                app.pm2_name, app.status = "nodock-sample", "running"
                await db.commit()

        self.client.portal.call(mark_running)
        with self.assertLogs("nodock.web.routes.helpers", level="WARNING"):
            self.assertEqual(self.client.get("/").status_code, 200)
            self.assertEqual(self.client.get("/apps/sample").status_code, 200)

    def test_a_damaged_neighbour_does_not_block_other_apps(self):
        self.create("first")
        broken = self.create("second")
        (broken / "nodock.yml").write_text("runtime: [\n", encoding="utf-8")
        response = self.post("/apps/first/address", subdomain="shop")
        self.assertEqual(response.headers["location"], "/apps/first?tab=config&settings_status=address_saved#address")
        self.assertEqual(self.client.get("/apps/first/env/edit").status_code, 200)

    def test_validation_reports_unknown_keys_and_the_save_says_so(self):
        self.create()
        text = "runtime:\n  type: node\npersistence:\n  paths: [uploads]\nstorage:\n  path: [cache]\n"
        result = self.client.post(
            "/api/v1/apps/sample/config/validate", json={"nodock_config_text": text}, headers={"x-csrf-token": self.csrf}
        ).json()
        self.assertTrue(result["ok"])
        # The parser's "x: cle inconnue" lines are grouped in one sentence for the editor.
        self.assertIn("Cles ignorees : storage.path.", result["warnings"])
        self.assertIn("storage:\n  paths:\n  - uploads", result["normalized_yaml"])
        saved = self.post("/apps/sample/config/edit", nodock_config_text=text)
        self.assertIn("Cles+ignorees", saved.headers["location"])
        self.assertEqual(read_app_config(self.settings.apps_dir / "sample").storage_paths, ("uploads",))

    def test_expired_session_sends_html_forms_to_login_and_keeps_json_for_scripts(self):
        self.create()
        self.client.cookies.clear()
        response = self.post("/apps/sample/address", subdomain="shop")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/login?expired=1")
        self.assertIn("Session expiree", self.client.get("/login?expired=1").text)
        self.assertEqual(self.post("/logout").headers["location"], "/login?expired=1")
        script = self.client.post(
            "/api/v1/apps/sample/config/validate", json={"nodock_config_text": "a: 1"}, headers={"x-csrf-token": "bad"}
        )
        self.assertEqual(script.status_code, 403)
        self.assertEqual(script.json()["detail"], "CSRF token invalide")

    def test_admin_password_can_be_changed_from_settings(self):
        page = self.client.get("/settings")
        self.assertIn("mot de passe administrateur par defaut", page.text)
        self.assertIn('action="/settings/password"', page.text)
        for data, expected in (
            ({"current_password": "wrong", "new_password": "longenough", "new_password_confirm": "longenough"}, "actuel+incorrect"),
            ({"current_password": "admin", "new_password": "short", "new_password_confirm": "short"}, "au+moins+8"),
            ({"current_password": "admin", "new_password": "longenough", "new_password_confirm": "different"}, "differentes"),
        ):
            with self.subTest(data=data):
                self.assertIn(expected, self.post("/settings/password", **data).headers["location"])
        old_cookie = self.client.cookies.get("nd_session")
        response = self.post(
            "/settings/password", current_password="admin", new_password="a-better-pass", new_password_confirm="a-better-pass"
        )
        self.assertEqual(response.headers["location"], "/settings?password_status=saved#admin-password")
        # This browser keeps a fresh session; a session opened with the old password stops working.
        self.assertNotIn("mot de passe administrateur par defaut", self.client.get("/settings").text)
        self.client.cookies.set("nd_session", old_cookie)
        self.assertEqual(self.client.get("/settings", follow_redirects=False).status_code, 303)
        self.client.cookies.clear()
        with patch("nodock.web.routes.auth.FAILED_LOGIN_DELAY_SECONDS", 0):
            self.assertEqual(self.client.post("/login", data={"username": "admin", "password": "admin"}).status_code, 401)
        self.login("a-better-pass")
        self.assertEqual(self.client.get("/settings").status_code, 200)

    def test_repeated_failed_logins_lock_the_address_for_a_while(self):
        self.client.cookies.clear()
        with patch("nodock.web.routes.auth.FAILED_LOGIN_DELAY_SECONDS", 0):
            for _ in range(5):
                self.assertEqual(self.client.post("/login", data={"username": "admin", "password": "nope"}).status_code, 401)
            # Even the right password waits: guessing cannot continue in parallel.
            locked = self.client.post("/login", data={"username": "admin", "password": "admin"})
        self.assertEqual(locked.status_code, 429)
        self.assertIn("Trop de tentatives de connexion. Reessaie dans 15 min.", locked.text)
        self.assertGreater(int(locked.headers["retry-after"]), 0)

    def test_env_editor_keeps_input_on_error_and_round_trips_tricky_values(self):
        root = self.create()
        keys = ["GOOD", "API-KEY"]
        rejected = self.client.post(
            "/apps/sample/env/edit",
            data={"csrf_token": self.csrf, "env_key": keys, "env_value": ["kept value", "typed"], "action": "save"},
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("API-KEY", rejected.text)
        self.assertIn("kept value", rejected.text)
        self.assertEqual(read_local_env_values(root, read_app_config(root)), {})

        values = {f"KEY_{index}": value for index, value in enumerate(TRICKY_ENV_VALUES)}
        saved = self.client.post(
            "/apps/sample/env/edit",
            data={"csrf_token": self.csrf, "env_key": list(values), "env_value": list(values.values()), "action": "save"},
            follow_redirects=False,
        )
        self.assertEqual(saved.status_code, 303, saved.text)
        self.assertEqual(read_local_env_values(root, read_app_config(root)), values)

        # The expert page is gone: only its GET remains, as a redirect to the row editor.
        expert = self.post("/apps/sample/env/expert", nodock_config_text="runtime: {type: node}\n", env_text="PORT=1\n")
        self.assertEqual(expert.status_code, 405)

    def test_env_example_is_only_a_suggestion_and_adding_it_leaves_current_env_alone(self):
        root = self.create()
        (root / "current").mkdir()
        (root / "current" / ".env").write_text("MODE=live\n", encoding="utf-8")
        (root / "current" / ".env.example").write_text("MODE=example\nEXTRA=1\n", encoding="utf-8")
        self.post("/apps/sample/env/edit", env_key="MODE", env_value="pending", action="save")
        page = self.client.get("/apps/sample/env/edit").text
        self.assertIn('data-suggestion-key="EXTRA"', page)
        self.assertNotIn('data-suggestion-key="MODE"', page)

        # The import button is gone: a suggestion becomes a row through ?add= and is kept by a save.
        self.assertEqual(self.post("/apps/sample/env/import-example").status_code, 404)
        added = self.client.get("/apps/sample/env/edit?add=EXTRA").text
        self.assertIn('value="EXTRA"', added)
        self.assertIn("a verifier", added)
        self.assertNotIn('data-suggestion-key="EXTRA"', added)
        response = self.post(
            "/apps/sample/env/edit", env_key=["MODE", "EXTRA"], env_value=["pending", "1"], action="save"
        )
        self.assertEqual(response.headers["location"], "/apps/sample?tab=variables&env_status=saved")
        self.assertEqual((root / "current" / ".env").read_text(encoding="utf-8"), "MODE=live\n")
        self.assertEqual(read_local_env_values(root, read_app_config(root)), {"EXTRA": "1", "MODE": "pending"})
        self.assertIn("Sera applique au prochain deploy", self.client.get(response.headers["location"]).text)

    def test_shared_variables_message_describes_a_one_time_copy(self):
        response = self.post("/settings/global-env", global_key=["SMTP_HOST"], global_value=["mail"])
        self.assertEqual(response.headers["location"], "/settings?global_env_status=saved")
        page = self.client.get(response.headers["location"]).text
        self.assertIn("gardent leur ancienne valeur", page)
        self.assertNotIn("liront au prochain deploy", page)

    def test_removed_routes(self):
        self.create()
        self.assertIn(self.post("/apps/sample/env", env_text="A=1").status_code, {404, 405})
        self.assertEqual(self.post("/apps/sample/config-yaml", nodock_config_text="a: 1").status_code, 404)

    def test_a_leftover_ai_yml_from_an_older_install_is_ignored(self):
        self.settings.config_dir.mkdir(parents=True, exist_ok=True)
        (self.settings.config_dir / "ai.yml").write_text("enabled: true\napi_key: sk-old\n", encoding="utf-8")
        for path in ("/settings", "/apps/new"):
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200, path)
            self.assertNotIn("sk-old", page.text)
        self.assertEqual(self.client.post("/settings/ai", data={"csrf_token": self.csrf}).status_code, 404)

    def test_loading_the_repo_model_checks_the_subdomain_and_saves_nothing(self):
        self.create("first", subdomain="shop")
        root = self.create("second")
        (root / "current").mkdir()
        (root / "current" / "nodock.yml").write_text("network: {subdomain: shop}\nruntime: {type: node}\n", encoding="utf-8")
        page = self.client.get("/apps/second/config/edit?load=repo")
        self.assertEqual(page.status_code, 200)
        self.assertIn("deja utilise", page.text)
        self.assertIsNone(read_app_config(root).subdomain)
        (root / "current" / "nodock.yml").write_text("network: {subdomain: other}\ncolour: blue\n", encoding="utf-8")
        page = self.client.get("/apps/second/config/edit?load=repo")
        self.assertIn("subdomain: other", page.text)
        self.assertIn("Cles ignorees : colour.", page.text)
        self.assertIsNone(read_app_config(root).subdomain)  # loading is not saving
        saved = self.post("/apps/second/config/edit", nodock_config_text="network: {subdomain: other}\nruntime: {type: node}\n")
        self.assertEqual(saved.status_code, 303)
        self.assertEqual(read_app_config(root).subdomain, "other")
        self.assertEqual(self.post("/apps/second/settings/import-config").status_code, 404)


if __name__ == "__main__":
    unittest.main()


class LoginThrottleTests(unittest.TestCase):
    def test_failures_expire_with_the_window_and_a_success_clears_them(self):
        throttle = LoginThrottle(max_failures=3, window=100)
        for moment in (0, 10, 20):
            throttle.failed("a", now=moment)
        self.assertEqual(throttle.retry_after("a", now=30), 70)
        self.assertEqual(throttle.retry_after("b", now=30), 0)
        self.assertEqual(throttle.retry_after("a", now=101), 0)  # the failure at 0 left the window
        throttle.failed("a", now=102)
        throttle.succeeded("a")
        self.assertEqual(throttle.retry_after("a", now=103), 0)
