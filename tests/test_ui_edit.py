"""Phase 2, U4: the edit tabs (Configuration, Variables, Fichiers, Sauvegardes), the two editors and the lifecycle routes."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from nodock.config import get_settings
from nodock.models import App, Snapshot
from nodock.services.app_config import read_app_config, write_app_config
from nodock.services.app_env import read_local_env_values, write_local_env_values
from nodock.services.deployed_state import record_deployed_state
from nodock.services.global_env import write_global_env
from nodock.services.kept_paths import check_keep_path, normalize_kind
from nodock.services.persistence import activate_persistent_path
from tests.runtime_fixtures import seed_node_runtime

BANNED = (
    "Configuration active",
    "Parametres de deploy",
    "Variables applicatives locales",
    "Storage paths",
    "Binaires aqua",
    "Package manager",
    "Importer .env.example",
    "Mode expert",
    "Sans data",
    "actif et actuel",
)


def plain(html: str) -> str:
    """Visible text of a page: scripts, styles and tags removed, entities decoded, spaces collapsed."""
    html = re.sub(r"<script.*?</script>|<style.*?</style>|<svg.*?</svg>", "", html, flags=re.S)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def panel(html: str, key: str) -> str:
    """The HTML of the tab panel of the app page (only the active tab is rendered)."""
    return html[html.index(f'id="panel-{key}"'):]


class EditPagesCase(unittest.TestCase):
    runtime = "node"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = replace(
            get_settings(), home=Path(self.tmp.name), admin_password="admin", pm2_binary="/absent-test-pm2"
        )
        from nodock.web.application import create_app
        from nodock.web.routes import app_create

        self.app = create_app(self.settings)
        seed_node_runtime(self.settings)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.client.post("/login", data={"username": "admin", "password": "admin"})
        self.csrf = re.search(r'name="csrf_token" value="([^"]+)"', self.client.get("/apps/new").text).group(1)

        async def preload(config, *args):
            return config, ""

        with patch.object(app_create, "_preload_remote_config_for_new_app", side_effect=preload):
            created = self.client.post(
                "/apps",
                data={
                    "csrf_token": self.csrf, "name": "sample", "source_url": "/fixture.git", "source_branch": "main",
                    "runtime_type": self.runtime, "start_command": "node server.js", "port": "auto",
                },
                follow_redirects=False,
            )
        self.assertEqual(created.status_code, 303, created.text)
        self.root = self.settings.apps_dir / "sample"
        self.current = self.root / "current"

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def get(self, path: str, **kwargs):
        return self.client.get(path, follow_redirects=False, **kwargs)

    def post(self, url: str, /, **data):
        return self.client.post(url, data={"csrf_token": self.csrf, **data}, follow_redirects=False)

    def page(self, path: str) -> str:
        response = self.get(path)
        self.assertEqual(response.status_code, 200, response.text[-600:])
        return response.text

    def deploy(self, env: dict[str, str] | None = None, *, commit: str = "abc1234" + "d" * 33, **config_changes):
        """Pretend a deploy happened: deployed-state, a current/ folder and a running process."""
        config = replace(read_app_config(self.root), **config_changes)
        record_deployed_state(self.root, config, env or {}, commit_hash=commit)
        self.current.mkdir(exist_ok=True)

        async def mark():
            async with self.app.state.session_factory() as db:
                row = (await db.execute(select(App).where(App.name == "sample"))).scalar_one()
                row.pm2_name, row.status = "nodock-sample", "running"
                await db.commit()

        self.client.portal.call(mark)
        return config


    def add_snapshot(self, **fields):
        async def add():
            async with self.app.state.session_factory() as db:
                app_id = (await db.execute(select(App.id))).scalar_one()
                db.add(Snapshot(app_id=app_id, archive_path="x.zip", **fields))
                await db.commit()

        self.client.portal.call(add)


class ConfigurationTabTests(EditPagesCase):
    def test_form_is_labelled_with_the_four_states_vocabulary(self):
        html = self.page("/apps/sample?tab=config")
        text = plain(html)
        for expected in (
            "Prochain deploy", "Au prochain deploy", "Depot Git", "URL du depot", "Branche", "Lancement", "Langage",
            "Commande de demarrage", "Options avancees", "Gestionnaire de paquets", "Commande d'installation",
            "Commande de build", "Commande avant demarrage", "Processus supplementaires", "Outils",
            "Ajouter un outil", "Editer en texte", "Binaire du serveur (non reproductible)", "Nom et adresse", "Applique immediatement", "nodock.yml du depot", "Modifier en YAML",
            "Enregistrer et deployer",
        ):
            self.assertIn(expected, text)
        for banned in BANNED:
            self.assertNotIn(banned, plain(panel(html, "config")))
        for anchor in ("source", "start", "port", "tools", "address"):
            self.assertIn(f'id="{anchor}"', html)
        self.assertIn("data-dirty-guard", html)
        # Enter saves: the first submit button of the form is the hidden "save", never "deploy".
        form = html[html.index('id="config-form"'):]
        self.assertLess(form.index('value="save"'), form.index('value="deploy"'))
        self.assertIn("Version Node", text)
        self.assertIn("Auto - defaut NoDock (Node 24.1.0)", text)

    def test_save_never_deploys_and_says_so(self):
        response = self.post(
            "/apps/sample/settings", config_form="1", source_url="/fixture.git", source_branch="dev", runtime_type="node",
            runtime_version="24", start_command="node app.js", port="19555", install_command="npm ci",
            build_command="npm run build", migrate_command="node migrate.js", start_process_name=["worker"],
            start_process_command=["node worker.js"], tool_packages="mikefarah/yq@v4.45.1", system_tools="", action="save",
        )
        self.assertEqual(response.headers["location"], "/apps/sample?tab=config&settings_status=saved")
        config = read_app_config(self.root)
        self.assertEqual((config.source_branch, config.runtime_version, config.start_command, config.port), ("dev", "24", "node app.js", 19555))
        self.assertEqual((config.install_command, config.build_command, config.migrate_command), ("npm ci", "npm run build", "node migrate.js"))
        self.assertEqual([(p.name, p.command) for p in config.start_processes], [("worker", "node worker.js")])
        self.assertEqual([p.display_name for p in config.tool_packages], ["mikefarah/yq@v4.45.1"])
        self.assertIn("Enregistre. Sera applique au prochain deploy.", plain(self.page(response.headers["location"])))
        self.assertFalse(self.current.exists())

    def test_deploy_action_and_next_round_trip_go_to_the_recap(self):
        data = {"config_form": "1", "start_command": "node server.js"}
        self.assertEqual(self.post("/apps/sample/settings", **data, action="deploy").headers["location"], "/apps/sample/deploy")
        self.assertEqual(
            self.post("/apps/sample/settings", **data, action="deploy", reset_data="1").headers["location"],
            "/apps/sample/deploy?reset_data=1",
        )
        # With next=deploy a plain save also returns to the recap.
        self.assertEqual(
            self.post("/apps/sample/settings", **data, action="save", next="deploy", reset_data="1").headers["location"],
            "/apps/sample/deploy?reset_data=1",
        )
        page = plain(self.page("/apps/sample?tab=config&next=deploy&reset_data=1"))
        self.assertIn("Tu modifies le prochain deploy depuis le recap.", page)
        self.assertIn("Retour au recap", page)
        self.assertIn("Enregistrer et revenir au recap", page)
        self.assertNotIn("Enregistrer et deployer", page)

    def test_validation_error_rerenders_the_page_with_the_submitted_values(self):
        response = self.post(
            "/apps/sample/settings", config_form="1", source_url="/fixture.git", port="not-a-port",
            start_command="node typed-by-the-user.js", build_command="npm run typed", action="save",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Le port doit etre un nombre", response.text)
        self.assertIn("node typed-by-the-user.js", response.text)
        self.assertIn("npm run typed", response.text)
        self.assertEqual(read_app_config(self.root).start_command, "node server.js")
        for url in ("-oops", "javascript:alert(1)"):
            self.assertEqual(self.post("/apps/sample/settings", config_form="1", source_url=url).status_code, 400)

    def test_a_partial_post_only_changes_what_it_carries(self):
        before = read_app_config(self.root)
        self.assertEqual(self.post("/apps/sample/settings", start_command="node other.js").status_code, 303)
        after = read_app_config(self.root)
        self.assertEqual(after.start_command, "node other.js")
        self.assertEqual((after.runtime_type, after.source_url, after.source_branch), (before.runtime_type, before.source_url, before.source_branch))

    def test_changed_fields_show_what_is_deployed(self):
        self.deploy(start_command="node old.js", port=18777)
        text = plain(self.page("/apps/sample?tab=config"))
        self.assertIn("modifie - deploye : node old.js", text)
        self.assertIn("Port actuel : 18777", text)
        self.assertNotIn("modifie - deploye : node server.js", text)

    def test_address_card_applies_immediately_and_never_touches_the_prepared_form(self):
        response = self.post("/apps/sample/address", display_name="Ma boutique")
        self.assertEqual(response.headers["location"], "/apps/sample?tab=config&settings_status=address_saved#address")
        self.assertEqual(read_app_config(self.root).display_name, "Ma boutique")
        self.assertEqual(read_app_config(self.root).start_command, "node server.js")
        self.assertIn("Nom et adresse enregistres. Applique immediatement.", plain(self.page(response.headers["location"])))

        async def display_name():
            async with self.app.state.session_factory() as db:
                return (await db.execute(select(App.display_name))).scalar_one()

        self.assertEqual(self.client.portal.call(display_name), "Ma boutique")
        text = plain(self.page("/apps/sample?tab=config"))
        self.assertIn("Disponible apres le premier deploy", text)
        self.deploy(port=18777)
        self.assertIn("http://testserver:18777", self.page("/apps/sample?tab=config"))

    def test_repo_nodock_yml_is_never_applied_without_the_editor(self):
        source = Path(self.tmp.name) / "repo"
        source.mkdir()
        (source / "nodock.yml").write_text("runtime: {type: node}\nstart: {command: node from-repo.js}\n")
        (source / "package.json").write_text("{}")
        for args in (["init", "-b", "main"], ["config", "user.name", "T"], ["config", "user.email", "t@t"], ["add", "."], ["commit", "-m", "x"]):
            subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True)
        write_app_config(replace(read_app_config(self.root), source_url=str(source), source_branch="main"))
        info = self.client.get("/api/v1/apps/sample/repo-config").json()
        sha = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
        self.assertEqual((info["state"], info["fallback"], info["differs"]), ("found", None, True))
        self.assertEqual(info["ref"], f"main @ {sha[:7]}")
        self.assertIn("from-repo.js", info["text"])
        self.assertEqual(read_app_config(self.root).start_command, "node server.js")
        editor = self.page("/apps/sample/config/edit?load=repo")
        self.assertIn("from-repo.js", editor)
        self.assertIn(f"main @ {sha[:7]}", plain(editor))
        self.assertIn("Rien n'est enregistre tant que tu ne cliques pas Enregistrer", plain(editor))
        self.assertEqual(read_app_config(self.root).start_command, "node server.js")

    def test_repo_nodock_yml_states(self):
        absent = Path(self.tmp.name) / "plain-repo"
        absent.mkdir()
        (absent / "package.json").write_text("{}")
        for args in (["init", "-b", "main"], ["config", "user.name", "T"], ["config", "user.email", "t@t"], ["add", "."], ["commit", "-m", "x"]):
            subprocess.run(["git", "-C", str(absent), *args], check=True, capture_output=True)
        write_app_config(replace(read_app_config(self.root), source_url=str(absent), source_branch="main"))
        info = self.client.get("/api/v1/apps/sample/repo-config").json()
        self.assertEqual((info["state"], info["text"], info["fallback"]), ("absent", "", None))
        # Unreadable repository: the file of the deployed commit stands in for it, and the answer says so.
        write_app_config(replace(read_app_config(self.root), source_url="git@example.invalid:team/app.git"))
        self.deploy(commit="abc1234" + "d" * 33)
        (self.current / "nodock.yml").write_text("runtime: {type: node}\n")
        info = self.client.get("/api/v1/apps/sample/repo-config").json()
        self.assertEqual((info["state"], info["fallback"], info["ref"]), ("unreachable", "deployed", "commit deploye abc1234"))
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/api/v1/apps/sample/repo-config", follow_redirects=False).status_code, 303)


class VariablesTabTests(EditPagesCase):
    def test_states_are_compared_with_the_deployed_env_and_values_are_masked(self):
        self.deploy({"KEEP": "same", "CHANGED": "old", "GONE": "x"})
        write_local_env_values(self.root, read_app_config(self.root), {"KEEP": "same", "CHANGED": "new", "NEW": "fresh"})
        html = self.page("/apps/sample?tab=variables")
        text = plain(html)
        self.assertIn("Prochain deploy : 3 - Deploye : 3", text)
        for chip in ("1 nouveau", "1 modifie", "1 supprime"):
            self.assertIn(chip, text)
        self.assertIn("********", html)
        self.assertNotIn("fresh</", html)
        self.assertIn('class="is-removed"', html)
        self.assertIn("Sera retiree au prochain deploy", html)
        order = [html.index(f'<td class="mono">{key}</td>') for key in ("CHANGED", "GONE", "NEW", "KEEP")]
        self.assertEqual(order, sorted(order), "changed rows come first")
        for banned in BANNED:
            self.assertNotIn(banned, plain(panel(html, "variables")))
        self.assertIn("Modifier les variables", text)

    def test_draft_hides_the_state_column(self):
        text = plain(self.page("/apps/sample?tab=variables"))
        self.assertIn("Aucune variable.", text)
        write_local_env_values(self.root, read_app_config(self.root), {"A": "1"})
        text = plain(self.page("/apps/sample?tab=variables"))
        self.assertIn("Rien n'est deploye : ces variables seront utilisees au premier deploy.", text)
        self.assertNotIn(" Etat ", text)

    def test_example_keys_are_suggestions_and_provided_variables_are_listed(self):
        self.deploy({"A": "1"}, port=18777)
        write_local_env_values(self.root, read_app_config(self.root), {"A": "1"})
        (self.current / ".env.example").write_text("A=1\nSMTP_HOST=smtp.example.com\n")
        html = self.page("/apps/sample?tab=variables")
        text = plain(html)
        self.assertIn("Suggerees par .env.example", text)
        self.assertIn("Rien n'est ajoute sans ton accord.", text)
        self.assertIn('href="/apps/sample/env/edit?add=SMTP_HOST"', html)
        self.assertIn('href="/apps/sample/env/edit?add=all"', html)
        self.assertIn("Variables fournies par NoDock", text)
        self.assertIn("Ecris ici les fichiers a garder entre les deploys.", text)
        write_app_config(replace(read_app_config(self.root), port=19999))
        self.assertIn("au prochain deploy : 19999", plain(self.page("/apps/sample?tab=variables")))


class EnvEditorTests(EditPagesCase):
    def test_page_shows_rows_masks_secrets_and_keeps_the_recap_round_trip(self):
        self.deploy({"API_TOKEN": "t0k", "MODE": "old"})
        write_local_env_values(self.root, read_app_config(self.root), {"API_TOKEN": "t0k", "MODE": "new", "ADDED": "1"})
        html = self.page("/apps/sample/env/edit?next=deploy&reset_data=1")
        text = plain(html)
        for expected in (
            "Variables du prochain deploy", "Au prochain deploy", "Retour au recap", "Enregistrer et revenir au recap",
            "Ajouter une variable", "Coller un fichier .env", "Variables fournies par NoDock", "Deploye :",
        ):
            self.assertIn(expected, text)
        for banned in BANNED + ("Continuer vers les commandes", "Configurer des binaires"):
            self.assertNotIn(banned, text)
        self.assertRegex(html, r'name="env_value" type="password" value="t0k"')
        self.assertRegex(html, r'name="env_value" type="text" value="new"')
        self.assertIn('name="next" value="deploy"', html)
        self.assertIn('name="reset_data" value="1"', html)
        self.assertIn('href="/apps/sample/deploy?reset_data=1"', html)
        self.assertIn("data-dirty-guard", html)
        self.assertNotIn("env_text", html)
        form = html[html.index('id="env-editor-form"'):]
        self.assertLess(form.index('value="save"'), form.index("Ajouter une variable"))

    def test_add_prefills_suggestions_and_focuses_the_first_row(self):
        self.deploy({})
        (self.current / ".env.example").write_text("SMTP_HOST=smtp.example.com\nAPI_KEY=\nOTHER=1\n")
        html = self.page("/apps/sample/env/edit?add=API_KEY,SMTP_HOST")
        self.assertIn("data-focus", html)
        self.assertIn('value="smtp.example.com"', html)
        self.assertEqual(html.count("data-focus"), 1)
        self.assertIn("a verifier", plain(html))
        self.assertIn('data-suggestion-key="OTHER"', html)
        self.assertNotIn('data-suggestion-key="API_KEY"', html)
        everything = self.page("/apps/sample/env/edit?add=all")
        self.assertNotIn("data-suggestion-key", everything)
        # An unknown key is simply added empty (the recap sends missing keys this way).
        self.assertIn('value="NOT_IN_EXAMPLE"', self.page("/apps/sample/env/edit?add=NOT_IN_EXAMPLE"))

    def test_rows_are_validated_one_by_one_and_nothing_is_written_on_error(self):
        write_local_env_values(self.root, read_app_config(self.root), {"KEPT": "1"})
        response = self.post(
            "/apps/sample/env/edit",
            env_key=["PORT", "DUP", "DUP", "1BAD", "NODOCK_APP_DATA", "FINE", ""],
            env_value=["3000", "a", "b", "x", "y", "ok", "orphan value"],
            action="save",
        )
        self.assertEqual(response.status_code, 400)
        text = plain(response.text)
        self.assertIn("Corrige les lignes en rouge.", text)
        self.assertIn("PORT est gere par NoDock. Change le port dans Configuration.", text)
        self.assertIn("Nom deja utilise.", text)
        self.assertIn("Lettres, chiffres et _ uniquement, sans commencer par un chiffre.", text)
        self.assertIn("NODOCK_APP_DATA est fourni par NoDock", text)
        self.assertIn("Une valeur n'a pas de nom.", text)
        self.assertIn('value="orphan value"', response.text)  # every submitted row is kept
        self.assertEqual(read_local_env_values(self.root, read_app_config(self.root)), {"KEPT": "1"})

    def test_a_variable_that_is_not_posted_is_really_deleted(self):
        config = read_app_config(self.root)
        write_local_env_values(self.root, config, {"A": "1", "B": "2", "C": "3"})
        response = self.post("/apps/sample/env/edit", env_key=["A", "C"], env_value=["1", "changed"], action="save")
        self.assertEqual(response.headers["location"], "/apps/sample?tab=variables&env_status=saved")
        self.assertEqual(read_local_env_values(self.root, config), {"A": "1", "C": "changed"})
        self.post("/apps/sample/env/edit", action="save")
        self.assertEqual(read_local_env_values(self.root, config), {})

    def test_pasted_lines_are_added_or_replace_existing_keys(self):
        config = read_app_config(self.root)
        response = self.post(
            "/apps/sample/env/edit", env_key=["A", "B"], env_value=["1", "2"],
            env_paste="# comment\nB=replaced\nexport C='three words'\nD=4\n", action="save",
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            read_local_env_values(self.root, config), {"A": "1", "B": "replaced", "C": "three words", "D": "4"}
        )
        rejected = self.post("/apps/sample/env/edit", env_key=["A"], env_value=["1"], env_paste="NOEQUALS\nPORT=1\n")
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("Coller un fichier .env", plain(rejected.text))
        self.assertIn("NOEQUALS", rejected.text)

    def test_save_and_deploy_and_recap_round_trip(self):
        self.assertEqual(
            self.post("/apps/sample/env/edit", env_key=["A"], env_value=["1"], action="deploy").headers["location"],
            "/apps/sample/deploy",
        )
        self.assertEqual(
            self.post("/apps/sample/env/edit", env_key=["A"], env_value=["1"], next="deploy", reset_data="1").headers["location"],
            "/apps/sample/deploy?reset_data=1",
        )
        # The old wizard input is ignored, not an error.
        self.assertEqual(self.get("/apps/sample/env/edit?trigger=manual-clean-data").status_code, 200)

    def test_shared_values_are_fetched_only_when_picked(self):
        write_global_env(self.settings, [("SMTP_HOST", "mail.example.com")])
        html = self.page("/apps/sample/env/edit")
        self.assertIn("Inserer une valeur partagee...", html)
        self.assertIn('<option value="SMTP_HOST">', html)
        self.assertNotIn("mail.example.com", html)
        self.assertEqual(self.client.get("/api/v1/global-env/SMTP_HOST").json(), {"value": "mail.example.com"})
        self.assertEqual(self.client.get("/api/v1/global-env/UNKNOWN").status_code, 404)
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/api/v1/global-env/SMTP_HOST", follow_redirects=False).status_code, 303)

    def test_old_editors_redirect_and_their_posts_are_gone(self):
        expert = self.get("/apps/sample/env/expert")
        self.assertEqual((expert.status_code, expert.headers["location"]), (303, "/apps/sample/env/edit"))
        tools = self.get("/apps/sample/tools/edit?trigger=manual")
        self.assertEqual((tools.status_code, tools.headers["location"]), (303, "/apps/sample?tab=config#tools"))
        self.assertEqual(self.post("/apps/sample/env/expert", env_text="A=1").status_code, 405)
        self.assertEqual(self.post("/apps/sample/tools/edit", tool_packages="").status_code, 405)
        self.assertEqual(self.post("/apps/sample/env/import-example").status_code, 404)
        self.assertEqual(self.post("/apps/sample/settings/import-config").status_code, 404)


class ConfigEditorTests(EditPagesCase):
    def validate(self, text: str) -> dict:
        response = self.client.post(
            "/api/v1/apps/sample/config/validate", json={"nodock_config_text": text}, headers={"x-csrf-token": self.csrf}
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_a_fresh_load_has_nothing_to_save_and_no_reformat_notice(self):
        html = self.page("/apps/sample/config/edit")
        text = plain(html)
        for expected in (
            "nodock.yml - Prochain deploy", "Verification", "Changements non enregistres", "Aucun changement.",
            "Ecart avec la version deployee", "Rien n'est deploye.", "nodock.yml du depot", "Verifier et normaliser",
            "Enregistrer et deployer", "Retour a l'app",
        ):
            self.assertIn(expected, text)
        saved = (self.root / "nodock.yml").read_text()
        result = self.validate(saved)
        self.assertTrue(result["ok"])
        self.assertEqual((result["diff"], result["diff_saved"]), ("", ""))
        self.assertEqual(result["normalized_yaml"].strip(), saved.strip())
        self.assertIn("A l'enregistrement, NoDock reformate ce fichier", text)  # shown only when the script says so
        self.assertIn('data-config-reformat', html)

    def test_validate_reports_line_warnings_and_the_diff_against_the_saved_file(self):
        invalid = self.validate("runtime: [\n")
        self.assertFalse(invalid["ok"])
        self.assertIsInstance(invalid["line"], int)
        text = "name: another\nruntime: {type: node}\nfoo: 1\nbar: 2\nstart: {command: node changed.js}\n"
        result = self.validate(text)
        self.assertTrue(result["ok"], result)
        self.assertIn("Cles ignorees : foo, bar.", result["warnings"])
        self.assertIn("name est ignore : le nom de l'app ne change pas.", result["warnings"])
        self.assertIn("+  command: node changed.js", result["diff_saved"])
        self.assertTrue(result["normalized_yaml"].startswith("name: sample"))
        # A script/session problem is not hidden: the endpoint answers 403 and the page script says so.
        refused = self.client.post(
            "/api/v1/apps/sample/config/validate", json={"nodock_config_text": "a: 1"}, headers={"x-csrf-token": "bad"}
        )
        self.assertEqual(refused.status_code, 403)

    def test_save_deploy_and_recap_round_trip(self):
        text = "runtime: {type: node}\nstart: {command: node saved.js}\n"
        saved = self.post("/apps/sample/config/edit", nodock_config_text=text)
        self.assertEqual(saved.status_code, 303)
        self.assertTrue(saved.headers["location"].startswith("/apps/sample/config/edit?message="))
        self.assertIn("Sera+applique+au+prochain+deploy", saved.headers["location"])
        self.assertIn("Enregistre. Sera applique au prochain deploy.", plain(self.page(saved.headers["location"])))
        self.assertEqual(read_app_config(self.root).start_command, "node saved.js")
        self.assertEqual(
            self.post("/apps/sample/config/edit", nodock_config_text=text, action="deploy").headers["location"],
            "/apps/sample/deploy",
        )
        self.assertEqual(
            self.post("/apps/sample/config/edit", nodock_config_text=text, next="deploy", reset_data="1").headers["location"],
            "/apps/sample/deploy?reset_data=1",
        )
        failed = self.post("/apps/sample/config/edit", nodock_config_text="runtime: {type: nope}\n", next="deploy")
        self.assertEqual(failed.status_code, 400)
        self.assertIn("type: nope", failed.text)
        self.assertIn("Enregistrer et revenir au recap", plain(failed.text))

    def test_the_gap_with_the_deployed_version_comes_from_the_pending_changes(self):
        self.deploy(start_command="node old.js")
        text = plain(self.page("/apps/sample/config/edit"))
        self.assertIn("Ecart avec la version deployee", text)
        self.assertIn("Commande de demarrage", text)
        self.assertIn("node old.js", text)
        write_app_config(replace(read_app_config(self.root), start_command="node old.js"))
        self.assertIn("Identique au deploye", plain(self.page("/apps/sample/config/edit")))
        self.assertNotIn("Verifier et normaliser", plain(self.page("/apps/sample/config/edit?next=deploy")))

    def test_the_state_bar_is_shown_on_both_editors(self):
        self.deploy({"A": "1"})
        for path in ("/apps/sample/config/edit", "/apps/sample/env/edit"):
            text = plain(self.page(path))
            self.assertIn("Deploye :", text)
            self.assertIn("abc1234", text)


class FilesTabTests(EditPagesCase):
    def setUp(self):
        super().setUp()
        (self.current / "uploads").mkdir(parents=True)
        (self.current / "uploads" / "note.txt").write_text("before")
        (self.current / "README.md").write_text("readme")
        (self.current / ".env").write_text("PORT=18777\n")
        (self.current / "nodock.yml").write_text("runtime: {type: node}\n")

    def test_draft_explains_where_the_code_will_appear(self):
        shutil.rmtree(self.current)
        text = plain(self.page("/apps/sample?tab=files"))
        self.assertIn("Le code apparaitra ici apres le premier deploy.", text)
        self.assertNotIn("n'existe pas encore", text)

    def test_code_root_offers_conserver_with_the_confirmation_text(self):
        self.deploy()
        html = self.page("/apps/sample?tab=files")
        text = plain(html)
        for expected in (
            "Dossier de l'app (current/)", "Donnees conservees (data/)", "Explorateur", "Fichiers conserves",
            "Fichiers du depot Git (commit abc1234) : remplaces a chaque deploy",
            "une modification ici est permanente",
            "Conserver un chemin", "Aucun fichier conserve.", "Choisis un fichier dans l'explorateur",
        ):
            self.assertIn(expected, text)
        for banned in BANNED:
            self.assertNotIn(banned, plain(panel(html, "files")))
        self.assertIn(
            'data-confirm="uploads sera deplace dans data/ et garde entre les deploys. '
            "L'app est arretee quelques secondes pendant l'operation.\"",
            html.replace("&#39;", "'"),
        )
        self.assertIn('name="kind" value="dir"', html)
        self.assertIn('name="kind" value="file"', html)
        self.assertIn('<option value="file">fichier</option>', html)

    def test_kept_state_comes_from_the_real_link(self):
        self.deploy()
        config = replace(read_app_config(self.root), storage_paths=("uploads", "README.md"))
        write_app_config(config)
        activate_persistent_path(self.root, self.current, "uploads", overwrite_data_from_current=True)
        html = self.page("/apps/sample?tab=files")
        text = plain(html)
        self.assertIn("conserve", text)
        self.assertIn("conserve au prochain deploy", text)  # README.md is configured but not linked yet
        self.assertIn('class="chip chip-data" title="Lien vers data/uploads', html)
        self.assertEqual(text.count("Retirer"), 0 + 2, "one Retirer per kept path")
        self.assertIn("2 chemin(s)", text)
        self.assertIn("Retirer uploads des fichiers conserves ?", html)
        self.assertIn("une copie reste dans data/", html.replace("&#39;", "'"))
        notice = plain(self.page("/apps/sample?tab=files&files_status=storage-added&files_path=uploads"))
        self.assertIn("uploads conserve. Applique immediatement.", notice)
        pending = plain(self.page("/apps/sample?tab=files&files_status=storage-added&files_path=other.txt"))
        self.assertIn("La conservation de other.txt n'a pas abouti", pending)

    def test_viewer_banners_depend_on_the_kind_of_file(self):
        self.deploy()
        base = "/apps/sample?tab=files&view_file="
        env = self.page(base + ".env")
        self.assertIn(".env genere par NoDock au deploy. Modifie les valeurs dans Variables.", plain(env))
        self.assertIn("Ouvrir Variables", plain(env))
        self.assertNotIn("files/edit", env)
        repo = plain(self.page(base + "nodock.yml"))
        self.assertIn("nodock.yml du depot (commit abc1234) : il n'est pas applique tel quel.", repo)
        self.assertIn("Ouvrir Configuration", repo)
        code = self.page(base + "README.md")
        self.assertIn("Modification temporaire : ce fichier vient du depot", plain(code))
        self.assertIn("Conserver ce fichier", plain(code))
        self.assertIn("Modifier", plain(code))
        editing = self.page(base + "README.md&edit_file=README.md")
        self.assertIn('action="/apps/sample/files/edit"', editing)
        self.assertIn("UTF-8, 200 Ko maximum.", plain(editing))
        (self.current / "blob.bin").write_bytes(b"a\x00b")
        self.assertIn("Fichier binaire ou non UTF-8 : affichage impossible.", plain(self.page(base + "blob.bin")))

    def test_generated_env_and_repo_file_cannot_be_written(self):
        self.deploy()
        for path in (".env", "nodock.yml"):
            response = self.post("/apps/sample/files/edit", path=path, content="x")
            self.assertIn("files_error", response.headers["location"])
        self.assertEqual((self.current / ".env").read_text(), "PORT=18777\n")
        saved = self.post("/apps/sample/files/edit", path="README.md", content="changed")
        self.assertIn("files_status=file-saved", saved.headers["location"])
        page = plain(self.page(saved.headers["location"]))
        self.assertIn("Fichier enregistre. Redemarre l'app pour qu'elle le relise.", page)
        self.assertIn("Redemarrer", page)

    def test_data_root_is_read_only_and_says_what_is_linked(self):
        self.deploy()
        write_app_config(replace(read_app_config(self.root), storage_paths=("uploads",)))
        empty = plain(self.page("/apps/sample?tab=files&root=data"))
        self.assertIn("data/ est vide.", empty)
        self.assertIn("Ces fichiers survivent aux deploys", empty)
        activate_persistent_path(self.root, self.current, "uploads", overwrite_data_from_current=True)
        (self.root / "data" / "orphan.txt").write_text("kept copy")
        text = plain(self.page("/apps/sample?tab=files&root=data"))
        self.assertIn("lie a uploads", text)
        self.assertIn("non lie (copie gardee)", text)
        self.assertNotIn("Conserver", text.split("Fichiers conserves")[0])
        self.assertIn("Lecture seule ici", plain(self.page("/apps/sample?tab=files&root=data&view_file=orphan.txt")))

    def test_conserver_accepts_a_path_that_does_not_exist_yet_with_its_kind(self):
        self.deploy()
        enqueue = AsyncMock(return_value=SimpleNamespace(id=7))
        with patch.object(self.app.state.job_runner, "enqueue", new=enqueue):
            refused = self.post("/apps/sample/files/storage-paths", path="db.sqlite3")
            self.assertIn("files_error=", refused.headers["location"])
            self.assertIn("introuvable", refused.headers["location"])
            enqueue.assert_not_awaited()
            wrong = self.post("/apps/sample/files/storage-paths", path="db.sqlite3", kind="socket")
            self.assertIn("files_error=", wrong.headers["location"])
            accepted = self.post("/apps/sample/files/storage-paths", path="db.sqlite3", kind="file")
            self.assertEqual(
                accepted.headers["location"], "/apps/sample?tab=files&files_status=storage-added&files_path=db.sqlite3"
            )
            enqueue.assert_awaited_once()
            self.assertEqual(enqueue.await_args.kwargs["kind"], "kept-path-add")
        self.assertFalse((self.current / "db.sqlite3").exists())

    def test_kind_decides_what_a_missing_kept_path_becomes(self):
        self.assertEqual((normalize_kind(""), normalize_kind("file"), normalize_kind("dir")), (None, "file", "dir"))
        with self.assertRaises(ValueError):
            normalize_kind("socket")
        with self.assertRaisesRegex(ValueError, "introuvable"):
            check_keep_path(self.current, "db.sqlite3", ())
        self.assertEqual(check_keep_path(self.current, "db.sqlite3", (), "file"), "db.sqlite3")
        activate_persistent_path(self.root, self.current, "db.sqlite3", kind="file")
        activate_persistent_path(self.root, self.current, "cache.d", kind="dir")
        activate_persistent_path(self.root, self.current, "plain", kind="dir")
        self.assertTrue((self.current / "db.sqlite3").is_symlink())
        self.assertFalse((self.root / "data" / "db.sqlite3").exists(), "the app creates the file through the link")
        self.assertTrue((self.root / "data" / "cache.d").is_dir())
        self.assertTrue((self.root / "data" / "plain").is_dir())
        (self.current / "db.sqlite3").write_text("created by the app")
        self.assertEqual((self.root / "data" / "db.sqlite3").read_text(), "created by the app")


class BackupsTabTests(EditPagesCase):
    def test_draft_cannot_create_a_backup_and_says_when(self):
        text = plain(self.page("/apps/sample?tab=backups"))
        self.assertIn("Disponible apres le premier deploy.", text)
        self.assertIn("Aucune sauvegarde pour cette app. Une sauvegarde sera creee automatiquement avant le prochain deploy.", text)
        response = self.post("/apps/sample/snapshots", snapshot_name="x")
        self.assertIn("tab=backups", response.headers["location"])
        self.assertIn("error=", response.headers["location"])

    def test_texts_describe_the_content_the_restore_and_the_triggers(self):
        self.deploy()
        (self.root / "data").mkdir(exist_ok=True)
        (self.root / "data" / "x.bin").write_bytes(b"x" * 2048)
        self.add_snapshot(name="avant-migration", trigger="pre-deploy", size_bytes=3 * 1024 * 1024, pinned=True, runtime_type="node")
        self.add_snapshot(name="manuelle-1", trigger="manual", size_bytes=1024)
        html = self.page("/apps/sample?tab=backups")
        text = plain(html)
        for expected in (
            "Creer une sauvegarde", "avant-migration", "Contenu", "le code deploye (commit abc1234 , sans .git, venv ni node_modules)",
            "la configuration et les variables deployees", "les donnees conservees (data/, 2,0 Ko)",
            "L'app est arretee pendant la creation", "ne le partage pas", "Creer la sauvegarde", "Sauvegardes",
            "2 - 3,0 Mo au total", "creee automatiquement avant chaque deploy (les 5 dernieres sont gardees)",
            "epinglee", "avant deploy", "manuelle", "Restaurer",
        ):
            self.assertIn(expected, text)
        self.assertNotIn("pip freeze", text)
        self.assertNotIn("Inclure l'environnement Python complet", text)
        for banned in BANNED + ("Snapshot", "Restaurations", "Point de restauration"):
            self.assertNotIn(banned, plain(panel(html, "backups")))
        decoded = html.replace("&#39;", "'")
        self.assertIn("Restaurer avant-migration (", decoded)
        self.assertIn("seront remplaces par ceux de la sauvegarde. Tes modifications en attente seront mises de cote dans .nodock/pre-restore/.", decoded)
        self.assertIn("Supprimer definitivement la sauvegarde avant-migration ?", decoded)

    def test_snapshot_actions_return_to_the_backups_tab(self):
        self.deploy()
        self.add_snapshot(name="one", trigger="manual")
        async def snapshot_id():
            async with self.app.state.session_factory() as db:
                return (await db.execute(select(Snapshot.id))).scalar_one()

        sid = self.client.portal.call(snapshot_id)
        self.assertEqual(self.post(f"/apps/sample/snapshots/{sid}/pin", pinned="1").headers["location"], "/apps/sample?tab=backups")
        enqueue = AsyncMock(return_value=SimpleNamespace(id=9))
        with patch.object(self.app.state.job_runner, "enqueue", new=enqueue):
            created = self.post("/apps/sample/snapshots", snapshot_name="x")
            self.assertEqual(created.headers["location"], "/apps/sample?tab=backups")
            self.assertEqual(enqueue.await_args.kwargs["title"], "Sauvegarde de sample")
            restored = self.post(f"/apps/sample/snapshots/{sid}/restore")
            self.assertEqual(restored.headers["location"], "/jobs/9")
            self.assertEqual(enqueue.await_args.kwargs["title"], "Restauration de la sauvegarde one de sample")
        deleted = self.post(f"/apps/sample/snapshots/{sid}/delete")
        self.assertEqual(deleted.headers["location"], "/apps/sample?tab=backups")


class PythonBackupsTests(EditPagesCase):
    runtime = "python"

    def setUp(self):
        super().setUp()
        write_app_config(replace(read_app_config(self.root), runtime_type="python", start_command="python app.py"))

    def test_python_apps_get_the_freeze_line_and_the_venv_option(self):
        self.deploy(runtime_type="python", start_command="python app.py")
        write_app_config(replace(read_app_config(self.root), snapshot_include_venv=True))
        text = plain(self.page("/apps/sample?tab=backups"))
        self.assertIn("la liste des paquets Python (pip freeze)", text)
        self.assertIn("Inclure l'environnement Python complet (venv)", text)
        self.assertIn("Restauration sans reinstallation, mais ZIP plus lourd et lie a ce serveur.", text)
        html = self.page("/apps/sample?tab=backups")
        self.assertIn("checked", html[html.index("include_venv"):][:200])


class LifecycleRouteTests(EditPagesCase):
    def test_never_deployed_apps_cannot_be_started_stopped_or_restarted(self):
        enqueue = AsyncMock()
        with patch.object(self.app.state.job_runner, "enqueue", new=enqueue):
            for action in ("start", "stop", "restart"):
                response = self.post(f"/apps/sample/{action}")
                self.assertEqual(response.status_code, 303)
                self.assertTrue(response.headers["location"].startswith("/apps/sample?error="))
                self.assertIn("jamais+ete+deployee", response.headers["location"])
            enqueue.assert_not_awaited()
        page = plain(self.page("/apps/sample?error=Cette app n'a jamais ete deployee : lance d'abord un deploy."))
        self.assertIn("Cette app n'a jamais ete deployee : lance d'abord un deploy.", page)

    def test_process_actions_have_french_titles_and_forget_the_pm2_cache(self):
        self.deploy()
        enqueue = AsyncMock(return_value=SimpleNamespace(id=3))
        with patch.object(self.app.state.job_runner, "enqueue", new=enqueue), patch.object(
            self.app.state.routes, "invalidate_pm2_cache"
        ) as invalidate:
            for action, title in (("start", "Demarrage de sample"), ("stop", "Arret de sample"), ("restart", "Redemarrage de sample")):
                response = self.post(f"/apps/sample/{action}")
                self.assertEqual(response.headers["location"], "/apps/sample")
                self.assertEqual(enqueue.await_args.kwargs["title"], title)
                self.assertEqual(enqueue.await_args.kwargs["kind"], f"pm2-{action}")
            self.assertEqual(invalidate.call_count, 3)

    def test_a_wrong_delete_confirmation_redirects_to_the_danger_zone(self):
        response = self.post("/apps/sample/delete", confirm_name="other")
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers["location"].startswith("/apps/sample?tab=config&error="))
        self.assertTrue(response.headers["location"].endswith("#danger"))

        async def status():
            async with self.app.state.session_factory() as db:
                return (await db.execute(select(App.status))).scalar_one()

        self.assertNotEqual(self.client.portal.call(status), "deleting")


if __name__ == "__main__":
    unittest.main()
