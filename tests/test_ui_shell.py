"""Phase 2 shell (BLUEPRINT 4.1): sidebar, dashboard, app frame, Apercu, danger card, jobs and logs pages."""

from __future__ import annotations

import asyncio
import html as htmllib
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from nodock.config import get_settings
from nodock.models import App, Deployment, Job, Snapshot
from nodock.services.app_config import read_app_config, write_app_config
from nodock.services.deployed_state import record_deployed_state
from nodock.services.pm2 import PM2Error
from nodock.web.routes import helpers as helpers_module
from tests.runtime_fixtures import seed_node_runtime

COMMIT = "abcdef1234567890abcdef1234567890abcdef12"
S2_SENTENCE = "Redemarrer n'applique pas les modifications en attente — Deployer pour les appliquer"
ROLLBACK = "Deploy echoue - version precedente restauree. Cause: npm install a echoue"


class ShellTestCase(unittest.TestCase):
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
        page = self.client.get("/apps/new")
        self.csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def get(self, path: str) -> str:
        """Page text with HTML entities decoded (the templates escape apostrophes and ampersands)."""
        return htmllib.unescape(self.client.get(path).text)

    def create(self, name: str = "sample", port: str = "18777") -> Path:
        from nodock.web.routes import app_create

        async def preload(config, *args):
            return config, "Modele importe"

        with patch.object(app_create, "_preload_remote_config_for_new_app", side_effect=preload):
            response = self.client.post(
                "/apps",
                data={
                    "csrf_token": self.csrf,
                    "name": name,
                    "source_url": "/fixture.git",
                    "source_branch": "main",
                    "runtime_type": "node",
                    "start_command": "node server.js",
                    "port": port,
                },
                follow_redirects=False,
            )
        assert response.status_code == 303, response.text
        return self.settings.apps_dir / name

    def db(self, operation):
        async def run():
            async with self.factory() as db:
                result = await operation(db)
                await db.commit()
                return result

        return self.client.portal.call(run)

    def deploy(self, name: str = "sample", *, status: str = "running", pm2: bool = True, port: int = 18777) -> Path:
        """Mark the app as deployed on commit COMMIT with the resolved Node 24.1.0."""
        root = self.settings.apps_dir / name
        config = read_app_config(root)
        record_deployed_state(
            root, replace(config, runtime_type="node", port=port), {"MODE": "live"}, commit_hash=COMMIT,
            source_config=config, trigger="manual", runtime_version="24.1.0",
            commit={"subject": "Fix the login page", "author": "Ada", "date": "2026-10-01T10:00:00+00:00"},
        )
        (root / ".env").write_text("MODE=live\n", encoding="utf-8")

        async def mark(db):
            app = (await db.execute(select(App).where(App.name == name))).scalar_one()
            app.status = status
            if pm2:
                app.pm2_name = f"nodock-{name}"

        self.db(mark)
        return root

    def add_deployment(self, name: str, status: str, *, error: str | None = None, trigger: str = "manual") -> int:
        async def add(db):
            app = (await db.execute(select(App).where(App.name == name))).scalar_one()
            log = Path(self.tmp.name) / f"deploy-{status}.log"
            log.write_text("log\n", encoding="utf-8")
            started = datetime.now(tz=timezone.utc).replace(tzinfo=None) - timedelta(minutes=2)
            job = Job(
                kind="deploy", title=f"Deploy de {name}", status="failed" if status != "success" else "success",
                log_path=str(log), related_app_id=app.id, error=error, started_at=started,
                finished_at=started + timedelta(seconds=42),
            )
            db.add(job)
            db.add(
                Deployment(
                    app_id=app.id, status=status, trigger=trigger, commit_hash=COMMIT, log_path=str(log),
                    started_at=started, finished_at=started + timedelta(seconds=42),
                )
            )
            await db.flush()
            return job.id

        return self.db(add)


class SidebarAndDashboardTests(ShellTestCase):
    def test_sidebar_uses_the_french_vocabulary(self):
        html = self.get("/jobs")
        for expected in ("Taches", "Python et Node", "Journal NoDock", "Applications", "Parametres", "PM2 repond"):
            self.assertIn(expected, html)
        for banned in (">Jobs<", "Logs Python", ">Runtimes<", "PM2 pilote les apps"):
            self.assertNotIn(banned, html)

    def test_empty_dashboard_invites_the_first_deploy(self):
        html = self.get("/")
        self.assertIn("Aucune app pour le moment", html)
        self.assertIn("Deployer ma premiere app", html)
        self.assertIn("Tes apps deployees depuis Git sur ce serveur, sans Docker.", html)
        self.assertNotIn("Rafraichir", html)

    def test_dashboard_row_of_a_draft(self):
        self.create()
        html = self.get("/")
        for expected in (
            "jamais deploye", "a deployer", "0 / 1", "0 deployee - 1 jamais deployee", "/fixture.git @ main",
            'data-status="draft"', "Jamais deployees", "A verifier", "Rechercher", "Adresse", "Langage",
        ):
            self.assertIn(expected, html)
        self.assertIn("Node (prevu)", html)
        self.assertNotIn("Echec", html)
        self.assertNotIn(">draft<", html)
        # A draft has nothing pending yet: the tiles stay quiet.
        self.assertIn('class="stat stat-pending is-quiet" data-stat="pending"', html)
        self.assertIn('class="stat stat-check is-quiet" data-stat="check"', html)

    def test_dashboard_row_of_a_running_app_with_pending_changes(self):
        root = self.create()
        self.deploy()
        config = read_app_config(root)
        write_app_config(replace(config, port=20031))
        self.add_deployment("sample", "success")
        html = self.get("/")
        for expected in (
            "en marche", "1 / 1", "1 deployee - 0 jamais deployee", "abcdef1", "modifs en attente",
            'title="Port"', "Node 24.1.0", ":18777", 'aria-label="Ouvrir sample"', 'data-status="running"',
        ):
            self.assertIn(expected, html)
        self.assertIn("<time datetime=", html)
        self.assertNotIn(">running<", html)
        self.assertIn('chip chip-danger hidden" data-failed-chip', html)
        self.assertIn('class="stat stat-pending" data-stat="pending"', html)
        self.assertIn('class="stat stat-running" data-stat="running"', html)

    def test_dashboard_flags_a_failed_last_deploy_and_a_pm2_outage(self):
        self.create()
        self.deploy(status="crashed")
        self.add_deployment("sample", "rolled_back", error=ROLLBACK)
        html = self.get("/")
        self.assertIn("plante", html)
        self.assertIn('data-failed="1"', html)
        self.assertIn('class="stat stat-check" data-stat="check"', html)
        self.assertIn("PM2 ne repond pas :", html)
        self.assertIn("Les etats affiches peuvent etre faux.", html)
        # The sidebar line turns red with the error as title.
        self.assertIn("PM2 ne repond pas", self.get("/jobs"))
        self.assertIn("pm2-dot-off", self.get("/jobs"))

    def test_api_apps_is_read_only_and_carries_the_ui_state(self):
        root = self.create()
        self.deploy()
        config_file = root / "nodock.yml"
        env_file = root / ".env"
        config_file.unlink()
        before = env_file.exists()
        payload = self.client.get("/api/v1/apps").json()
        self.assertFalse(config_file.exists(), "reading the API must not write nodock.yml")
        self.assertEqual(env_file.exists(), before)
        item = payload[0]
        for key in (
            "display_status", "has_changes", "pending_count", "deployed_commit", "deployed_at", "last_deploy_status",
            "active_job_id", "git_state", "open_url", "direct_url", "deployed_port", "deployed_at_label",
            "pending_title", "runtime",
        ):
            self.assertIn(key, item)
        self.assertEqual(item["display_status"], "running")
        self.assertEqual(item["deployed_commit"], COMMIT)
        self.assertEqual(item["deployed_port"], 18777)
        self.assertEqual(item["direct_url"], "http://testserver:18777")
        self.assertEqual(item["runtime"]["label"], "Node")
        self.assertEqual(self.client.get("/api/v1/apps/sample").json()["display_status"], "running")

    def test_new_commit_chip_comes_from_the_git_status_cache_only(self):
        self.create()
        self.deploy()
        routes = self.app.state.routes
        cached = {"state": "new_commit", "remote_commit": "f" * 40, "deployed_commit": COMMIT}
        with patch.object(routes, "cached_git_status", return_value=cached):
            html = self.get("/")
            self.assertIn("nouveau commit", html)
            self.assertEqual(self.client.get("/api/v1/apps/sample").json()["git_state"], "new_commit")
        self.assertNotIn("nouveau commit", self.get("/"))
        self.assertIn("a jour", self.get("/"))

    def test_api_links_exist_only_when_the_app_runs(self):
        self.create()
        self.deploy(status="stopped")
        item = self.client.get("/api/v1/apps/sample").json()
        self.assertEqual(item["display_status"], "stopped")
        self.assertIsNone(item["open_url"])
        self.assertIsNone(item["direct_url"])


class Pm2CacheTests(ShellTestCase):
    def test_statuses_are_cached_then_forgotten_on_invalidate(self):
        calls: list[int] = []

        async def fake(settings, timeout=15.0):
            calls.append(1)
            return {"nodock-sample": "online"}

        routes = self.app.state.routes
        with patch.object(helpers_module, "read_process_statuses", side_effect=fake):

            async def run():
                await routes._cached_pm2_statuses(self.settings)
                await routes._cached_pm2_statuses(self.settings)
                self.assertEqual(len(calls), 1)
                routes.invalidate_pm2_cache()
                await routes._cached_pm2_statuses(self.settings)
                self.assertEqual(len(calls), 2)

            asyncio.run(run())

    def test_a_task_starting_or_ending_drops_the_cache(self):
        self.create()
        self.deploy()
        calls: list[int] = []

        async def fake(settings, timeout=15.0):
            calls.append(1)
            return {"nodock-sample": "online"}

        routes = self.app.state.routes

        async def sync():
            async with self.factory() as db:
                apps = list((await db.execute(select(App))).scalars())
                await routes.sync_pm2_apps(self.settings, db, apps)

        with patch.object(helpers_module, "read_process_statuses", side_effect=fake):
            self.client.portal.call(sync)
            self.client.portal.call(sync)
            self.assertEqual(len(calls), 1)

            async def queue(db):
                app = (await db.execute(select(App).where(App.name == "sample"))).scalar_one()
                db.add(Job(kind="pm2-stop", title="Arret de sample", status="running", related_app_id=app.id))

            self.db(queue)
            self.client.portal.call(sync)
            self.assertEqual(len(calls), 2)
            self.client.portal.call(sync)
            self.assertEqual(len(calls), 2)
            self.db(lambda db: db.execute(Job.__table__.update().values(status="success")))
            self.client.portal.call(sync)
            self.assertEqual(len(calls), 3)

    def test_a_pm2_failure_is_cached_and_remembered(self):
        calls: list[int] = []

        async def failing(settings, timeout=15.0):
            calls.append(1)
            raise PM2Error("pm2 est arrete")

        routes = self.app.state.routes

        async def run():
            await routes._cached_pm2_statuses(self.settings)

        with patch.object(helpers_module, "read_process_statuses", side_effect=failing):
            for _ in range(2):
                with self.assertRaises(PM2Error):
                    asyncio.run(run())
        self.assertEqual(len(calls), 1)

    def test_jobs_active_reports_counts_and_pm2(self):
        self.create()
        self.deploy()

        async def queue(db):
            app = (await db.execute(select(App).where(App.name == "sample"))).scalar_one()
            job = Job(kind="deploy", title="Deploy de sample", status="running", related_app_id=app.id)
            db.add(job)
            db.add(Job(kind="python-install", title="Installation de Python 3.13.1", status="queued"))
            db.add(Job(kind="deploy", title="Deploy ancien", status="success", related_app_id=app.id))
            await db.flush()
            return job.id

        job_id = self.db(queue)
        data = self.client.get("/api/v1/jobs/active").json()
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["by_app"], {"sample": job_id})
        self.assertEqual(data["apps_total"], 1)
        self.assertFalse(data["pm2"]["ok"])
        self.assertIn("error", data["pm2"])

    def test_jobs_active_requires_a_session(self):
        anonymous = TestClient(self.app)
        response = anonymous.get("/api/v1/jobs/active", follow_redirects=False)
        self.assertIn(response.status_code, {303, 401, 403})


class AppFrameTests(ShellTestCase):
    def test_draft_app_page(self):
        self.create()
        html = self.get("/apps/sample")
        for expected in (
            "jamais deploye", "Pas encore en ligne", "Lancer le premier deploy", "Depot Git",
            "Dossier persistant", "Aucune sauvegarde", "Aucun fichier conserve",
            "Le dernier commit sera installe au premier deploy.", "Aucun deploy pour l'instant.",
            "Emplacements sur le serveur", "Taches recentes", "Node (prevu)", "/fixture.git @ main",
            'href="/apps/sample/deploy"', 'data-spinner-title="Preparation du recap"', "Apercu", "Sauvegardes",
        ):
            self.assertIn(expected, html)
        shell = html  # frame + Apercu: the other panels are not rendered
        for banned in (
            "Mettre a jour Git", "Redeployer", "Sans data", "Zone danger</button>", "Configuration active",
            "Code actif", "Variables applicatives locales", "Configurer start", "Preparer le premier deploy",
            "Modele de reference",
        ):
            self.assertNotIn(banned, shell)
        self.assertNotIn("update-git-modal", html)
        # No process action before a first deploy; the danger zone (Configuration tab) hides the data wipe.
        self.assertNotIn("Redemarrer</button>", html)
        danger = self.get("/apps/sample?tab=config")
        self.assertNotIn("Vider le dossier persistant", danger)
        self.assertIn("Supprimer l'app", danger)

    def test_running_app_actions_and_deployed_card(self):
        self.create()
        self.deploy()
        html = self.get("/apps/sample")
        for expected in (
            'href="http://testserver:18777"', "Ouvrir", "Arreter", "Redemarrer", "Logs",
            "Relance la version deployee (abcdef1). N'applique pas les modifications en attente.",
            "Fix the login page", "Port 18777", "data/ : 0 octet", "Node 24.1.0", "Verification du depot Git...",
        ):
            self.assertIn(expected, html)
        self.assertNotIn('id="pending-bar"', html)
        # Nothing pending: the version card shows only the version online, without a deploy button.
        self.assertIn('class="version-card" id="state-strip"', html)
        self.assertIn('class="version-node is-live" id="card-deployed"', html)
        self.assertIn("data-version-cta hidden", html)
        self.assertNotIn("Mise a jour disponible", html)
        danger = self.get("/apps/sample?tab=config")
        for expected in ("Vider le dossier persistant", "Deployer en vidant data/", "/apps/sample/deploy?reset_data=1"):
            self.assertIn(expected, danger)

    def test_stopped_and_crashed_apps_get_the_right_lifecycle_button(self):
        self.create()
        self.deploy(status="stopped")
        html = self.get("/apps/sample")
        self.assertIn('action="/apps/sample/start"', html)
        self.assertIn("Demarrer", html)
        self.assertNotIn(">Ouvrir\n", html.replace("Ouvrir l'app", ""))
        self.deploy(status="crashed")
        html = self.get("/apps/sample")
        self.assertIn("Relancer", html)
        self.assertIn('action="/apps/sample/start"', html)

    def test_pending_changes_show_chips_badge_dot_and_the_s2_bar(self):
        root = self.create()
        self.deploy()
        write_app_config(replace(read_app_config(root), port=20031))
        (root / ".env").write_text("NEW_KEY=1\nMODE=other\n", encoding="utf-8")
        html = self.get("/apps/sample")
        self.assertIn("3 modifications en attente", html)
        self.assertIn('id="pending-bar"', html)
        self.assertIn(S2_SENTENCE, html)
        self.assertIn('id="pending-bar" style=', html)
        self.assertIn('class="form-warn hidden" id="pending-bar"', html)  # hidden on Apercu, shown on the other tabs
        self.assertIn('class="btn-badge" id="deploy-badge">3<', html)
        self.assertIn("Deployer (3 modifications en attente)", html)
        self.assertEqual(html.count('class="tab-dot"'), 2)
        # Version card: the saved settings sit above the version online, one line per field, then the variables.
        for line in ("Mise a jour disponible", "Tes reglages enregistres", "Port : ", "Variables : 1 nouveau, 1 modifie"):
            self.assertIn(line, html)
        self.assertIn('class="version-card is-update" id="state-strip"', html)
        self.assertIn("Voir et deployer", html)
        self.assertNotIn("data-version-cta hidden", html)
        other_tab = self.get("/apps/sample?tab=files")
        self.assertIn('class="tab active" href="/apps/sample?tab=files"', other_tab)
        self.assertIn('id="panel-files"', other_tab)
        self.assertNotIn('id="panel-overview"', other_tab)

    def test_failed_deploy_with_rollback_is_shown_apart_from_the_process_status(self):
        self.create()
        self.deploy()
        job_id = self.add_deployment("sample", "rolled_back", error=ROLLBACK)
        html = self.get("/apps/sample")
        self.assertIn("Dernier deploy", html)
        self.assertIn("Deploy echoue — version precedente restauree : l'app tourne toujours sur abcdef1.", html)
        self.assertIn("echoue - version precedente restauree", html)
        self.assertIn("npm install a echoue", html)
        self.assertIn(f'href="/jobs/{job_id}">Voir le log du deploy', html)
        self.assertIn('href="/apps/sample?tab=config&next=deploy"', html)
        self.assertIn('href="/apps/sample/env/edit?next=deploy"', html)
        self.assertIn("dernier deploy echoue", html)
        self.assertIn("en marche", html)

    def test_first_deploy_failure_message(self):
        self.create()
        self.add_deployment("sample", "failed", error="Echec du clone")
        html = self.get("/apps/sample")
        self.assertIn("Le premier deploy a echoue. Rien n'a ete demarre.", html)
        self.assertIn("Echec du clone", html)

    def test_crashed_app_shows_the_stderr_tail(self):
        root = self.create()
        self.deploy(status="crashed")
        (root / "logs").mkdir(exist_ok=True)
        lines = [f"ligne {index}" for index in range(60)] + ["Traceback: KeyError DATABASE_URL"]
        (root / "logs" / "stderr.log").write_text("\n".join(lines), encoding="utf-8")
        html = self.get("/apps/sample")
        self.assertIn("L'app s'est arretee en erreur (plante).", html)
        self.assertIn("Dernieres erreurs de l'app", html)
        self.assertIn("Traceback: KeyError DATABASE_URL", html)
        self.assertIn("ligne 31", html)
        self.assertNotIn("ligne 29\n", html)
        self.assertIn("/apps/sample/logs?stream=stderr", html)
        self.assertIn("Voir tous les logs", html)

    def test_overview_lists_the_deploy_history(self):
        self.create()
        self.deploy()
        self.add_deployment("sample", "success")
        self.add_deployment("sample", "rolled_back", error=ROLLBACK)
        html = self.get("/apps/sample")
        self.assertIn("Historique des deploys", html)
        self.assertEqual(html.count(">Log</a>"), 2)
        self.assertIn("reussi", html)
        self.assertIn("42 s", html)
        self.assertIn('class="col-opt">Declencheur', html)

    def test_overview_shows_the_last_backup_and_kept_data(self):
        root = self.create()
        self.deploy()
        write_app_config(replace(read_app_config(root), storage_paths=("db.sqlite3", "uploads")))
        (root / "data").mkdir(exist_ok=True)
        (root / "data" / "db.sqlite3").write_bytes(b"x" * 2048)

        async def snapshot(db):
            app = (await db.execute(select(App).where(App.name == "sample"))).scalar_one()
            db.add(Snapshot(app_id=app.id, name="s1", archive_path="/nope.tgz", trigger="manual"))

        self.db(snapshot)
        html = self.get("/apps/sample")
        self.assertIn("2 fichiers conserves", html)
        self.assertIn("data/ : 2,0 Ko", html)
        self.assertIn("Derniere sauvegarde :", html)
        self.assertNotIn("Aucune sauvegarde", html)
        self.assertIn("/apps/sample?tab=files&root=data", html)
        # The danger zone (Configuration tab) links the latest backup for download before a deletion.
        self.assertIn("Telecharger la derniere sauvegarde", self.get("/apps/sample?tab=config"))

    def test_active_deploy_task_banner_and_button(self):
        self.create()
        self.deploy()

        async def queue(db):
            app = (await db.execute(select(App).where(App.name == "sample"))).scalar_one()
            job = Job(kind="deploy", title="Deploy de sample", status="running", related_app_id=app.id)
            job.started_at = datetime.now(tz=timezone.utc).replace(tzinfo=None)
            db.add(job)
            await db.flush()
            return job.id

        job_id = self.db(queue)
        html = self.get("/apps/sample")
        self.assertIn("Deploy en cours (lance a ", html)
        self.assertIn("Suivre le deploy", html)
        self.assertIn(f'href="/jobs/{job_id}"', html)
        self.assertNotIn('action="/apps/sample/restart"', html)

        async def other(db):
            await db.execute(Job.__table__.update().values(kind="pm2-restart", title="Redemarrage de sample"))

        self.db(other)
        html = self.get("/apps/sample")
        self.assertIn("Tache en cours : Redemarrage de sample.", html)

    def test_legacy_tab_names_open_the_new_tabs(self):
        self.create()
        expected = {"settings": "config", "env": "variables", "snapshots": "backups", "danger": "config"}
        for legacy, tab in expected.items():
            html = self.get(f"/apps/sample?tab={legacy}")
            self.assertIn(f'class="tab active" href="/apps/sample?tab={tab}"', html, legacy)
            self.assertIn(f'id="panel-{tab}"', html, legacy)
        self.assertIn('data-scroll-to="danger"', self.get("/apps/sample?tab=danger"))
        self.assertIn('data-scroll-to=""', self.get("/apps/sample?tab=settings"))
        self.assertIn('id="panel-overview"', self.get("/apps/sample?tab=nonsense"))

    def test_danger_zone_is_the_last_card_of_the_configuration_panel(self):
        self.create()
        self.deploy()
        html = self.get("/apps/sample?tab=config")
        panel = html[html.index('id="panel-config"'):]
        self.assertNotIn("<section", panel[len('id="panel-config"'):])
        self.assertIn('id="danger"', panel)
        self.assertIn("Supprimer definitivement", panel)
        self.assertIn("Tape <code", panel)
        self.assertNotIn("Arreter l'app", html)

    def test_flash_messages_come_after_the_banners(self):
        self.create()
        self.deploy()
        html = self.get("/apps/sample?error=Boom")
        self.assertEqual(html.count("Boom"), 1)
        self.assertLess(html.index('id="reload-strip"'), html.index("Boom"))
        self.assertLess(html.index("Boom"), html.index('id="detail-tabs"'))
        self.assertEqual(self.get("/apps/sample?message=Fait").count("Fait"), 1)

    def test_unknown_app_is_a_404(self):
        self.assertEqual(self.client.get("/apps/nope").status_code, 404)

    def test_app_page_keeps_working_with_a_damaged_nodock_yml(self):
        root = self.create()
        (root / "nodock.yml").write_text("runtime: [\n", encoding="utf-8")
        self.assertEqual(self.client.get("/apps/sample").status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 200)


class JobPagesTests(ShellTestCase):
    def make_job(self, name: str | None, kind: str, status: str, error: str | None = None, title: str = "Deploy de sample") -> int:
        async def add(db):
            app_id = None
            if name:
                app_id = (await db.execute(select(App).where(App.name == name))).scalar_one().id
            log = Path(self.tmp.name) / f"job-{kind}.log"
            log.write_text("Etape 1\nEtape 2\n", encoding="utf-8")
            started = datetime.now(tz=timezone.utc).replace(tzinfo=None) - timedelta(seconds=90)
            job = Job(
                kind=kind, title=title, status=status, log_path=str(log), related_app_id=app_id, error=error,
                started_at=started, finished_at=None if status in {"queued", "running"} else started + timedelta(seconds=42),
            )
            db.add(job)
            await db.flush()
            return job.id

        return self.db(add)

    def test_jobs_page_uses_french_statuses_and_localtime(self):
        self.create()
        self.make_job("sample", "deploy", "success")
        self.make_job("sample", "pm2-start", "failed", error="PM2 a echoue", title="Demarrage de sample")
        html = self.get("/jobs")
        for expected in (
            "Taches", "Deploys, demarrages, sauvegardes et installations lances par NoDock.", "reussi", "echoue",
            "Nettoyer les taches terminees", "<time datetime=", "Cree", 'data-confirm="Nettoyer les taches terminees',
        ):
            self.assertIn(expected, html)
        for banned in (">success<", ">failed<", "Job</th>", ">queued<", "Rafraichir", "pm2-start"):
            self.assertNotIn(banned, html)
        self.assertEqual(self.get("/jobs?cleanup_status=3").count("3 tache(s) terminee(s) supprimee(s)."), 1)

    def test_finished_job_page_never_redirects(self):
        self.create()
        self.deploy()
        job_id = self.make_job("sample", "deploy", "success")
        html = self.get(f"/jobs/{job_id}")
        self.assertIn("Deploy reussi : l'app tourne sur abcdef1.", html)
        self.assertIn("Ouvrir l'app", html)
        self.assertIn("Retour a l'app", html)
        self.assertIn("duree 42 s", html)
        self.assertIn("lance le", html)
        self.assertIn("Toutes les taches", html)
        self.assertIn("data-initial-status='\"success\"'", html)
        self.assertIn("/static/js/job-detail.js", html)
        self.assertNotIn("window.location.href", html)
        self.assertNotIn(">success<", html)
        self.assertNotIn("Corriger", html)

    def test_job_page_for_a_running_task(self):
        self.create()
        job_id = self.make_job("sample", "pm2-restart", "running", title="Redemarrage de sample")
        html = self.get(f"/jobs/{job_id}")
        self.assertIn("En cours. Tu peux quitter cette page : la tache continue.", html)
        self.assertIn("en cours", html)
        self.assertIn("data-initial-status='\"running\"'", html)
        self.assertIn("Aller en bas", html)
        self.assertIn("Copier", html)
        self.assertIn("Etape 2", html)

    def test_rolled_back_deploy_failure_banner_and_fix_buttons(self):
        self.create()
        self.deploy()
        job_id = self.make_job("sample", "deploy", "failed", error=ROLLBACK)
        html = self.get(f"/jobs/{job_id}")
        self.assertIn("Deploy echoue — version precedente restauree.", html)
        self.assertIn("npm install a echoue", html)
        self.assertIn('href="/apps/sample?tab=config&next=deploy"', html)
        self.assertIn('href="/apps/sample/env/edit?next=deploy"', html)
        self.assertIn("Retour a l'app", html)
        self.assertNotIn("Corriger</a>", html)

    def test_first_deploy_failure_banner(self):
        self.create()
        job_id = self.make_job("sample", "deploy", "failed", error="Clone impossible")
        html = self.get(f"/jobs/{job_id}")
        self.assertIn("Premier deploy echoue. Rien n'a ete demarre.", html)
        self.assertIn("Clone impossible", html)

    def test_other_task_failures_and_restore_success(self):
        self.create()
        self.deploy()
        failed = self.get(f"/jobs/{self.make_job('sample', 'pm2-start', 'failed', error='PM2 a echoue')}")
        self.assertIn("PM2 a echoue", failed)
        self.assertIn("/apps/sample/logs", failed)
        self.assertIn("Logs de l'app", failed)
        restored = self.get(f"/jobs/{self.make_job('sample', 'snapshot-restore', 'success')}")
        self.assertIn("Sauvegarde restauree. L'ancien prochain deploy est garde dans .nodock/pre-restore/.", restored)
        runtime = self.get(f"/jobs/{self.make_job(None, 'python-install', 'success', title='Installation de Python 3.13.1')}")
        self.assertIn("Installation de Python 3.13.1", runtime)
        self.assertNotIn("Voir l'app", runtime)

    def test_job_log_is_served_as_text(self):
        job_id = self.make_job(None, "python-install", "success")
        response = self.client.get(f"/jobs/{job_id}/log")
        self.assertIn("Etape 2", response.text)
        self.assertEqual(self.client.get("/jobs/9999").status_code, 404)


class LogPagesTests(ShellTestCase):
    def test_draft_app_logs_page(self):
        self.create()
        html = self.get("/apps/sample/logs")
        self.assertIn("L'app n'a jamais ete deployee : pas encore de logs.", html)
        self.assertIn("jamais deploye", html)
        self.assertIn('href="/apps/sample/deploy"', html)
        self.assertNotIn("Erreurs (stderr)", html)

    def test_logs_page_streams_state_bar_and_default_stream(self):
        root = self.create()
        self.deploy(status="running")
        (root / "logs").mkdir(exist_ok=True)
        (root / "logs" / "stdout.log").write_text("hello out\n", encoding="utf-8")
        (root / "logs" / "stderr.log").write_text("boom err\n", encoding="utf-8")
        html = self.get("/apps/sample/logs")
        for expected in (
            "Erreurs (stderr)", "Sortie (stdout)", "Tout (stdout puis stderr)", "sortie de la version deployee",
            "abcdef1", "Deploye :", "identique au deploye", "Aller en bas", "Retour a l'app",
            "Les erreurs d'installation ou de build sont dans le log du deploy.", "hello out",
        ):
            self.assertIn(expected, html)
        self.assertIn('<a href="/apps/sample/logs?stream=combined" class="active">', html)
        self.assertNotIn("Log du dernier deploy", html)
        self.assertNotIn("Tout separe", html)
        self.deploy(status="crashed")
        crashed = self.get("/apps/sample/logs")
        self.assertIn('<a href="/apps/sample/logs?stream=stderr" class="active">', crashed)
        self.assertIn("boom err", crashed)
        explicit = self.get("/apps/sample/logs?stream=stdout")
        self.assertIn('<a href="/apps/sample/logs?stream=stdout" class="active">', explicit)
        self.assertEqual(self.client.get("/apps/sample/logs?stream=nope").status_code, 400)
        self.assertEqual(self.get("/apps/sample/logs/raw?stream=stderr"), "boom err\n")

    def test_logs_page_links_the_last_deploy_log(self):
        self.create()
        self.deploy()
        job_id = self.add_deployment("sample", "success")
        html = self.get("/apps/sample/logs")
        self.assertIn(f'href="/jobs/{job_id}">Log du dernier deploy', html)

    def test_pending_changes_show_in_the_state_bar(self):
        root = self.create()
        self.deploy()
        write_app_config(replace(read_app_config(root), port=20031))
        html = self.get("/apps/sample/logs")
        self.assertIn("1 modification en attente", html)
        self.assertIn("Voir le recap", html)

    def test_nodock_log_page_is_named_journal_nodock(self):
        html = self.get("/settings/logs")
        for expected in (
            "Journal NoDock", "Logs du serveur NoDock lui-meme (pas ceux de tes apps).", "Erreurs (stderr)",
            "Sortie (stdout)", "Tout (stdout puis stderr)", "Aller en bas",
        ):
            self.assertIn(expected, html)
        self.assertNotIn("Logs Python", html)
        self.assertNotIn("Tout separe", html)


class MacrosAndPagesTests(ShellTestCase):
    def test_action_error_template_is_plain_ascii_french(self):
        source = (Path(self.app.state.templates.env.loader.searchpath[0]) / "action_error.html").read_text(encoding="utf-8")
        self.assertTrue(source.isascii())
        self.assertIn("Retour {{ back_label or", source)

    def test_localtime_accepts_a_time_format(self):
        from nodock.web.labels import localtime

        naive = datetime(2026, 1, 15, 10, 30, 0)
        self.assertEqual(localtime(naive, "time"), naive.replace(tzinfo=timezone.utc).astimezone().strftime("%H:%M"))


if __name__ == "__main__":
    unittest.main()
