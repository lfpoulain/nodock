from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

from nodock.config import get_settings
from nodock.database import create_engine, create_session_factory, init_db
from nodock.models import App, Job
from nodock.services import app_processes, pm2
from nodock.services.app_config import AppConfig, write_app_config
from nodock.services.deployed_state import record_deployed_state
from nodock.services.pm2 import (
    FILTER_INHERITED_ENV,
    ManagedProcess,
    PM2Error,
    _command_parts,
    _pm2_app_entry,
    aggregate_process_status,
    app_env,
    app_status_from_pm2,
    managed_process_names,
    parse_pm2_jlist,
    pm2_command_env,
    read_desired_state,
    record_desired_state,
    stored_app_status,
)

SECRETS = {
    "NODOCK_ADMIN_PASSWORD": "admin-secret",
    "NODOCK_ADMIN_USER": "admin",
    "NODOCK_GITHUB_TOKEN": "ghp_nodock",
    "GITHUB_TOKEN": "ghp_host",
    "SERVICE_API_KEY": "sk-test",
}


def entry(command: str, env: dict[str, str] | None = None) -> dict[str, object]:
    return _pm2_app_entry(
        name="nodock-demo", cwd=Path("/apps/demo/current"), command=command,
        env={"PORT": "18500", **(env or {})}, logs_dir=Path("/apps/demo/logs"),
    )


class EnvironmentIsolationTests(unittest.TestCase):
    def test_app_env_for_pm2_never_contains_nodock_secrets(self):
        with patch.dict("os.environ", {**SECRETS, "PATH": "/usr/bin", "HOME": "/opt/nodock", "LC_ALL": "C.UTF-8"}):
            env = app_env({"CUSTOM": "value"}, 18000, Path("/apps/demo/venv"), {"NODOCK_APP_NAME": "demo"})
            process = _pm2_app_entry(
                name="nodock-demo", cwd=Path("/apps/demo/current"), command="python main.py",
                env=env, logs_dir=Path("/apps/demo/logs"),
            )
        for key in SECRETS:
            self.assertNotIn(key, env)
            self.assertNotIn(key, process["env"])
        self.assertEqual(env["NODOCK_APP_NAME"], "demo")
        self.assertEqual(env["LC_ALL"], "C.UTF-8")
        self.assertTrue(env["PATH"].startswith("/apps/demo/venv/bin:"))
        # PM2 also merges the environment of the CLI call unless the entry filters it.
        self.assertEqual(process["filter_env"], FILTER_INHERITED_ENV)

    def test_every_pm2_call_runs_with_a_sanitized_environment(self):
        with patch.dict("os.environ", {**SECRETS, "PATH": "/usr/bin", "PM2_HOME": "/opt/nodock/.pm2"}):
            env = pm2_command_env()
        self.assertEqual(env["PM2_HOME"], "/opt/nodock/.pm2")
        self.assertEqual(env["PATH"], "/usr/bin")
        for key in SECRETS:
            self.assertNotIn(key, env)

    def test_start_process_writes_a_filtered_ecosystem_and_passes_the_sanitized_env(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = replace(get_settings(), home=Path(temp))
            current = settings.apps_dir / "demo" / "current"
            current.mkdir(parents=True)
            calls: list[dict[str, object]] = []

            async def record(**kwargs):
                calls.append(kwargs)
                return ""

            with (
                patch.dict("os.environ", SECRETS),
                patch.object(pm2, "run_command", side_effect=record),
                patch.object(pm2, "wait_for_running_processes", new=AsyncMock()),
            ):
                import asyncio

                asyncio.run(pm2.start_process(
                    settings=settings, app_name="demo", cwd=current, command="python main.py",
                    env=app_env({}, 18000, None), log_path=Path(temp) / "job.log",
                    processes=(ManagedProcess("worker", "python worker.py"),),
                ))
            ecosystem = json.loads((current.parent / ".nodock/ecosystem.config.json").read_text())
            self.assertEqual([app["name"] for app in ecosystem["apps"]], ["nodock-demo", "nodock-demo_worker"])
            for app in ecosystem["apps"]:
                self.assertEqual(app["filter_env"], FILTER_INHERITED_ENV)
                self.assertFalse(set(SECRETS) & set(app["env"]))
            self.assertTrue(calls)
            for call in calls:
                self.assertFalse(set(SECRETS) & set(call["env"]))
            self.assertIs(read_desired_state(current.parent), True)


class StartCommandTests(unittest.TestCase):
    def test_plain_commands_are_executed_directly_with_port_expansion(self):
        process = entry("uvicorn app:app --port $PORT --root-path=${PORT}")
        self.assertEqual(process["interpreter"], "none")
        self.assertTrue(str(process["script"]).endswith("uvicorn"))
        self.assertEqual(process["args"], ["app:app", "--port", "18500", "--root-path=18500"])

    def test_shell_syntax_runs_through_bash(self):
        for command, script in (
            ("gunicorn -b 0.0.0.0:${PORT:-8000} app:app", "exec gunicorn -b 0.0.0.0:${PORT:-8000} app:app"),
            ("python main.py --data $NODOCK_APP_DATA", "exec python main.py --data $NODOCK_APP_DATA"),
            ("python app.py 2>&1", "exec python app.py 2>&1"),
            ("npm run build&&npm start", "npm run build&&npm start"),
            ("node a.js | tee out.log", "node a.js | tee out.log"),
            ("HOST=0.0.0.0 node server.js > out.log", "HOST=0.0.0.0 node server.js > out.log"),
            ("node server.js --name=$PORTAL", "exec node server.js --name=$PORTAL"),
        ):
            with self.subTest(command=command):
                process = entry(command)
                self.assertTrue(str(process["script"]).endswith("bash"))
                self.assertEqual(process["interpreter"], "none")
                self.assertEqual(process["args"], ["-c", script])
                # The shell expands variables itself: the command is passed untouched.
                self.assertEqual(process["env"]["PORT"], "18500")

    def test_port_prefix_of_another_variable_is_not_mangled(self):
        self.assertIsNone(_command_parts("node server.js --x=$PORTAL", {"PORT": "1"}))

    def test_leading_assignments_go_to_the_environment(self):
        env = {"PORT": "18500"}
        self.assertEqual(_command_parts("HOST=0.0.0.0 LISTEN=:$PORT node server.js", env), ["node", "server.js"])
        self.assertEqual(env["LISTEN"], ":18500")


class ProcessNameTests(unittest.TestCase):
    def test_extra_processes_cannot_take_another_app_name(self):
        shop = managed_process_names("nodock-shop", ["api", "Api", "web worker", ""])
        self.assertEqual(shop, ["nodock-shop", "nodock-shop_api", "nodock-shop_api-2", "nodock-shop_web-worker", "nodock-shop_process"])
        self.assertNotIn("nodock-shop-api", shop)

    def test_legacy_stale_name_owned_by_another_app_is_not_deleted(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = replace(get_settings(), home=Path(temp))
            for app_name, names in (("shop", ["nodock-shop", "nodock-shop-api"]), ("shop-api", ["nodock-shop-api"])):
                path = settings.apps_dir / app_name / ".nodock/ecosystem.config.json"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps({"apps": [{"name": name} for name in names]}))
            current = settings.apps_dir / "shop" / "current"
            current.mkdir()
            calls: list[list[str]] = []

            async def record(**kwargs):
                calls.append(kwargs["args"][1:])
                return ""

            with (
                patch.object(pm2, "run_command", side_effect=record),
                patch.object(pm2, "wait_for_running_processes", new=AsyncMock()),
            ):
                import asyncio

                asyncio.run(pm2.start_process(
                    settings=settings, app_name="shop", cwd=current, command="node a.js", env={"PORT": "1"},
                    log_path=Path(temp) / "job.log", processes=(ManagedProcess("api", "node api.js"),),
                ))
            self.assertFalse([call for call in calls if call[0] == "delete"])
            self.assertEqual(pm2._ecosystem_process_names(settings, "nodock-shop_api"), ["nodock-shop", "nodock-shop_api"])


class StatusModelTests(unittest.TestCase):
    def test_jlist_that_starts_the_daemon_still_parses(self):
        # After a reboot the first `pm2 jlist` spawns the daemon and prints its messages first.
        rows = json.dumps([{"name": "nodock-a", "pm2_env": {"status": "online"}}])
        text = "\n".join(["[PM2] Spawning PM2 daemon with pm2_home=/tmp/x", "[PM2] PM2 Successfully daemonized", rows, ""])
        self.assertEqual(parse_pm2_jlist(text), {"nodock-a": "running"})

    def test_pm2_never_produces_deploying(self):
        self.assertEqual(app_status_from_pm2("launching"), "starting")
        self.assertEqual(app_status_from_pm2("waiting restart"), "starting")
        self.assertEqual(app_status_from_pm2("errored"), "crashed")
        self.assertEqual(app_status_from_pm2("one-launch-status"), "stopped")
        statuses = parse_pm2_jlist(json.dumps([{"name": "nodock-a", "pm2_env": {"status": "launching"}}]))
        self.assertEqual(statuses, {"nodock-a": "starting"})

    def test_starting_is_displayed_but_not_stored(self):
        settings = get_settings()
        self.assertEqual(aggregate_process_status(settings, "nodock-absent-app", {"nodock-absent-app": "starting"}), "starting")
        self.assertEqual(stored_app_status("starting", "crashed"), "crashed")
        self.assertEqual(stored_app_status("starting", "deploying"), "running")
        self.assertEqual(stored_app_status(None, "running"), "stopped")


class AppProcessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temp.name), pm2_binary="/absent-test-pm2")
        self.engine = create_engine(self.settings)
        self.factory = create_session_factory(self.engine)
        await init_db(self.engine)
        self.root = self.settings.apps_dir / "sample"
        (self.root / "current").mkdir(parents=True)
        (self.root / ".nodock").mkdir()
        (self.root / ".nodock/ecosystem.config.json").write_text(json.dumps({"apps": [{"name": "nodock-sample"}]}))
        async with self.factory() as db:
            app = App(name="sample", pm2_name="nodock-sample", status="running")
            db.add(app)
            await db.commit()
            self.app_id = app.id
        self.log = Path(self.temp.name) / "job.log"

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temp.cleanup()

    async def status(self) -> str:
        async with self.factory() as db:
            return (await db.get(App, self.app_id)).status

    async def test_restart_crash_fails_the_job_without_masking(self):
        crash = AsyncMock(side_effect=PM2Error("Un process de nodock-sample a echoue au demarrage."))
        with (
            patch.object(app_processes, "start_or_reload_ecosystem", new=crash),
            patch.object(app_processes, "restart_process", new=AsyncMock()) as restart,
            patch.object(app_processes, "read_process_status", new=AsyncMock(return_value="crashed")),
        ):
            with self.assertRaisesRegex(PM2Error, "echoue"):
                await app_processes.run_app_action(self.settings, self.factory, self.app_id, "restart", self.log)
        restart.assert_not_called()
        self.assertEqual(await self.status(), "crashed")

    async def test_missing_ecosystem_falls_back_to_the_recorded_process_name(self):
        (self.root / ".nodock/ecosystem.config.json").unlink()
        async with self.factory() as db:
            (await db.get(App, self.app_id)).pm2_name = "nodock-legacy-name"
            await db.commit()
        with (
            patch.object(pm2, "run_command", new=AsyncMock()),
            patch.object(app_processes, "restart_process", new=AsyncMock()) as restart,
            patch.object(app_processes, "wait_for_running_processes", new=AsyncMock()) as wait,
        ):
            await app_processes.run_app_action(self.settings, self.factory, self.app_id, "restart", self.log)
        self.assertEqual(restart.await_args.args[1], "nodock-legacy-name")
        wait.assert_awaited_once()
        self.assertIn("Ecosystem NoDock absent", self.log.read_text())

    async def test_start_only_relinks_deployed_kept_paths(self):
        prepared = AppConfig(path=self.root / "nodock.yml", name="sample", storage_paths=("pending.db",))
        write_app_config(prepared)
        record_deployed_state(self.root, replace(prepared, storage_paths=("state.db", "uploads")), {})
        current = self.root / "current"
        (current / "pending.db").write_text("saved but not deployed")
        (self.root / "data").mkdir()
        (self.root / "data/state.db").write_text("kept")
        with patch.object(app_processes, "start_or_reload_ecosystem", new=AsyncMock()):
            await app_processes.run_app_action(self.settings, self.factory, self.app_id, "start", self.log)
        self.assertFalse((current / "pending.db").is_symlink())
        self.assertEqual((current / "state.db").read_text(), "kept")
        self.assertTrue((current / "uploads").is_symlink())
        self.assertEqual(await self.status(), "running")

    async def test_stop_records_the_desired_state_and_saves_the_process_list(self):
        record_desired_state(self.root, running=True)
        with (
            patch.object(app_processes, "stop_app_processes", new=AsyncMock(return_value=True)),
            patch.object(app_processes, "save_process_list", new=AsyncMock()) as save,
        ):
            await app_processes.run_app_action(self.settings, self.factory, self.app_id, "stop", self.log)
        save.assert_awaited_once()
        self.assertIs(read_desired_state(self.root), False)
        self.assertEqual(await self.status(), "stopped")

    async def test_stop_ignores_processes_pm2_no_longer_knows(self):
        (self.root / ".nodock/ecosystem.config.json").write_text(
            json.dumps({"apps": [{"name": "nodock-sample"}, {"name": "nodock-sample_worker"}]})
        )
        statuses = AsyncMock(side_effect=[{"nodock-sample": "running"}, {"nodock-sample": "stopped"}])
        with (
            patch.object(pm2, "read_process_statuses", new=statuses),
            patch.object(pm2, "run_command", new=AsyncMock()) as command,
        ):
            await pm2.stop_app_processes(self.settings, "nodock-sample", self.log)
        self.assertEqual(command.await_args.kwargs["args"][1:], ["stop", "nodock-sample", "--no-color"])

    async def test_sync_clears_a_stale_deploying_status_but_keeps_an_active_one(self):
        async with self.factory() as db:
            (await db.get(App, self.app_id)).status = "deploying"
            await db.commit()
        with patch.object(app_processes, "read_process_statuses", new=AsyncMock(return_value={"nodock-sample": "starting"})):
            async with self.factory() as db:
                job = Job(kind="deploy", title="Deploy", related_app_id=self.app_id, status="running")
                db.add(job)
                await db.commit()
                rows = list((await db.execute(select(App))).scalars())
                await app_processes.sync_app_statuses(self.settings, db, rows)
                self.assertEqual(rows[0].status, "deploying")
                job.status = "success"
                await db.commit()
                await app_processes.sync_app_statuses(self.settings, db, rows)
                self.assertEqual(rows[0].process_status, "starting")
        self.assertEqual(await self.status(), "running")

    async def test_sync_never_overwrites_a_status_claimed_during_the_pm2_read(self):
        async def claim(_settings):
            async with self.factory() as other:
                (await other.get(App, self.app_id)).status = "deploying"
                await other.commit()
            return {}

        with patch.object(app_processes, "read_process_statuses", new=claim):
            async with self.factory() as db:
                await app_processes.sync_app_statuses(self.settings, db, list((await db.execute(select(App))).scalars()))
        self.assertEqual(await self.status(), "deploying")

    async def test_startup_resumes_apps_that_should_run_but_pm2_forgot(self):
        async with self.factory() as db:
            db.add(App(name="paused", pm2_name="nodock-paused", status="stopped"))
            await db.commit()
        paused = self.settings.apps_dir / "paused"
        (paused / ".nodock").mkdir(parents=True)
        (paused / ".nodock/ecosystem.config.json").write_text(json.dumps({"apps": [{"name": "nodock-paused"}]}))
        candidates = await app_processes.collect_resume_candidates(self.settings, self.factory)
        # Apps deployed before the desired state existed keep their last known status.
        self.assertEqual([candidate.name for candidate in candidates], ["sample"])
        self.assertIs(read_desired_state(self.root), True)
        self.assertIs(read_desired_state(paused), False)
        ecosystem = json.loads((self.root / ".nodock/ecosystem.config.json").read_text())
        self.assertEqual(ecosystem["apps"][0]["filter_env"], FILTER_INHERITED_ENV)

        runner = AsyncMock()
        with patch.object(app_processes, "read_process_statuses", new=AsyncMock(return_value={})):
            await app_processes.resume_desired_apps(self.settings, self.factory, runner, candidates)
        runner.enqueue.assert_awaited_once()
        self.assertEqual(runner.enqueue.await_args.kwargs["related_app_id"], self.app_id)

        runner.reset_mock()
        with patch.object(app_processes, "read_process_statuses", new=AsyncMock(return_value={"nodock-sample": "stopped"})):
            await app_processes.resume_desired_apps(self.settings, self.factory, runner, candidates)
        runner.enqueue.assert_not_called()


if __name__ == "__main__":
    unittest.main()
