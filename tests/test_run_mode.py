"""Run modes (`start.mode`: service, once, cron): parsing, PM2 ecosystem, deploy success rules, statuses, UI."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from nodock.config import get_settings
from nodock.models import App
from nodock.services import app_processes, pm2
from nodock.services.app_config import (
    AppConfig,
    app_config_to_yaml,
    import_repo_model,
    parse_app_config_document,
    read_app_config,
)
from nodock.services.app_state import pending_changes
from nodock.services.deploy import DeployService
from nodock.services.deploy_preflight import run_deploy_preflight
from nodock.services.deployed_state import record_deployed_state
from nodock.services.detection import MappingReader, detect
from nodock.services.nodock_config import parse_nodock_config_text
from nodock.services.pm2 import (
    PM2Error,
    ProcessRun,
    _pm2_app_entry,
    aggregate_process_status,
    app_status_from_pm2,
    parse_pm2_jlist,
    parse_pm2_runs,
    stored_app_status,
    wait_for_running_processes,
)
from nodock.services.run_mode import (
    CronError,
    cron_problem,
    next_cron_run,
    normalize_run_mode,
    parse_cron,
    run_mode_problem,
    validate_cron,
)
from nodock.web.labels import exit_code_label, status_label
from tests.runtime_fixtures import seed_node_runtime
from tests.test_deploy_plan import GitAppTestCase

PATH = Path("apps/demo/nodock.yml")


def parse(text: str):
    return parse_nodock_config_text(PATH, text)


class CronTests(unittest.TestCase):
    def local(self, *parts: int) -> datetime:
        return datetime(*parts).astimezone()

    def test_valid_expressions_and_their_next_run(self):
        after = self.local(2026, 10, 21, 13, 54)
        for expression, expected in (
            ("* * * * *", (2026, 10, 21, 13, 55)),
            ("*/15 * * * *", (2026, 10, 21, 14, 0)),
            ("0 3 * * 1-5", (2026, 10, 22, 3, 0)),
            ("0 9 * * mon,fri", (2026, 10, 23, 9, 0)),
            ("0 0 1 jan *", (2027, 1, 1, 0, 0)),
            ("30 2 29 2 *", (2028, 2, 29, 2, 30)),
            ("0,30 8-9 * * *", (2026, 10, 22, 8, 0)),
        ):
            with self.subTest(expression=expression):
                self.assertIsNone(cron_problem(expression))
                following = next_cron_run(expression, after)
                self.assertEqual((following.year, following.month, following.day, following.hour, following.minute), expected)

    def test_the_next_run_is_strictly_after_the_reference(self):
        on_the_dot = self.local(2026, 10, 21, 14, 0)
        self.assertEqual(next_cron_run("0 14 * * *", on_the_dot).day, 22)

    def test_day_of_month_and_weekday_must_both_match_like_pm2(self):
        # 2026-10-21 is a Wednesday: the 21st that is also a Thursday does not exist before 2027.
        following = next_cron_run("0 0 21 * thu", self.local(2026, 10, 21, 0, 0))
        self.assertEqual((following.year, following.month, following.day), (2027, 1, 21))

    def test_sunday_is_zero_or_seven(self):
        self.assertEqual(parse_cron("0 0 * * 7").weekdays, frozenset({0}))
        self.assertEqual(parse_cron("0 0 * * sun").weekdays, frozenset({0}))

    def test_invalid_expressions_are_explained(self):
        for expression, reason in (
            ("", "vide"),
            ("* * * *", "5 champs"),
            ("* * * * * *", "5 champs"),
            ("61 * * * *", "hors de 0-59"),
            ("* 24 * * *", "hors de 0-23"),
            ("* * 0 * *", "hors de 1-31"),
            ("* * * 13 *", "hors de 1-12"),
            ("*/0 * * * *", "pas invalide"),
            ("5-1 * * * *", "a l'envers"),
            ("@daily", "5 champs"),
            ("a,b * * * *", "valeur inconnue"),
            ("1,,2 * * * *", "element vide"),
        ):
            with self.subTest(expression=expression):
                self.assertIn(reason, cron_problem(expression) or "")
                self.assertIsNone(next_cron_run(expression))
        with self.assertRaises(CronError):
            validate_cron("nope")
        self.assertEqual(validate_cron("  */5   *  * * * "), "*/5 * * * *")

    def test_run_mode_rules(self):
        self.assertEqual(normalize_run_mode(" ONCE "), "once")
        self.assertIsNone(normalize_run_mode("daemon"))
        self.assertIsNone(run_mode_problem("service", None, "python"))
        self.assertIsNone(run_mode_problem("once", None, "python"))
        self.assertIsNone(run_mode_problem("cron", "0 3 * * *", "python"))
        self.assertIn("Planification", run_mode_problem("cron", None, "python"))
        self.assertIn("invalide", run_mode_problem("cron", "oops", "python"))
        self.assertIn("statique", run_mode_problem("once", None, "static"))
        self.assertIn("invalide", run_mode_problem("daemon", None, "python"))


class ParsingTests(unittest.TestCase):
    def test_default_mode_is_absent_from_the_repository_model(self):
        config = parse("start:\n  command: python main.py\n")
        self.assertIsNone(config.run_mode)
        self.assertIsNone(config.cron)
        self.assertEqual(config.warnings, ())

    def test_once_and_cron_are_read_from_start(self):
        once = parse("start:\n  command: python job.py\n  mode: once\n")
        self.assertEqual((once.run_mode, once.cron), ("once", None))
        cron = parse('start:\n  command: python job.py\n  mode: Cron\n  cron: "  0 3 *  * * "\n')
        self.assertEqual((cron.run_mode, cron.cron), ("cron", "0 3 * * *"))
        self.assertEqual(cron.warnings, ())
        self.assertEqual(cron.detection_overrides()["run_mode"], "cron")

    def test_bad_values_warn_instead_of_failing(self):
        unknown = parse("start:\n  mode: forever\n")
        self.assertIsNone(unknown.run_mode)
        self.assertTrue(any("start.mode" in item and "forever" in item for item in unknown.warnings))
        missing = parse("start:\n  mode: cron\n")
        self.assertEqual((missing.run_mode, missing.cron), ("cron", None))
        self.assertTrue(any("start.cron: obligatoire" in item for item in missing.warnings))
        invalid = parse('start:\n  mode: cron\n  cron: "61 * * * *"\n')
        self.assertEqual((invalid.run_mode, invalid.cron), ("cron", None))
        self.assertTrue(any("start.cron" in item and "hors de 0-59" in item for item in invalid.warnings))
        stray = parse('start:\n  mode: once\n  cron: "* * * * *"\n')
        self.assertEqual((stray.run_mode, stray.cron), ("once", None))
        self.assertTrue(any("start.cron: ignore" in item for item in stray.warnings))
        for config in (unknown, missing, invalid, stray):
            self.assertFalse(any("cle inconnue" in item for item in config.warnings))

    def test_the_prepared_config_reads_the_same_keys_and_round_trips(self):
        text = 'name: demo\nruntime: {type: python}\nstart:\n  command: python job.py\n  mode: cron\n  cron: "*/10 * * * *"\n'
        config, warnings = parse_app_config_document(PATH, text)
        self.assertEqual((config.run_mode, config.cron), ("cron", "*/10 * * * *"))
        self.assertEqual(warnings, ())
        again = parse_app_config_document(PATH, app_config_to_yaml(config))[0]
        self.assertEqual((again.run_mode, again.cron, again.start_command), ("cron", "*/10 * * * *", "python job.py"))
        service = AppConfig(path=PATH, name="demo", start_command="python main.py")
        self.assertEqual(service.run_mode, "service")
        self.assertNotIn("mode", app_config_to_yaml(service))
        self.assertEqual(parse_app_config_document(PATH, app_config_to_yaml(service))[0].run_mode, "service")

    def test_a_mode_without_command_is_still_written(self):
        written = app_config_to_yaml(AppConfig(path=PATH, name="demo", run_mode="once"))
        self.assertEqual(parse_app_config_document(PATH, written)[0].run_mode, "once")

    def test_import_repo_model_applies_the_declared_mode_and_schedule(self):
        prepared = AppConfig(path=PATH, name="demo", run_mode="cron", cron="0 1 * * *")
        repo = parse("start:\n  mode: service\n")
        self.assertEqual((import_repo_model(prepared, repo).run_mode, import_repo_model(prepared, repo).cron), ("service", None))
        repo = parse('start:\n  mode: cron\n  cron: "5 4 * * *"\n')
        imported = import_repo_model(AppConfig(path=PATH, name="demo"), repo)
        self.assertEqual((imported.run_mode, imported.cron), ("cron", "5 4 * * *"))
        # A model that says nothing about the mode leaves the prepared one alone.
        untouched = import_repo_model(prepared, parse("start:\n  command: python x.py\n"))
        self.assertEqual((untouched.run_mode, untouched.cron), ("cron", "0 1 * * *"))

    def test_pending_changes_name_the_mode_and_the_schedule(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            deployed = AppConfig(path=root / "nodock.yml", name="demo", start_command="python job.py")
            record_deployed_state(root, deployed, {}, commit_hash="a" * 40)
            prepared = replace(deployed, run_mode="cron", cron="0 3 * * *")
            changes = {key: (old, new) for key, _label, old, new in pending_changes(root, prepared, {}).config_changes}
        self.assertIn("service", changes["run_mode"][0])
        self.assertIn("planifie", changes["run_mode"][1])
        self.assertEqual(changes["cron"], ("aucune", "0 3 * * *"))


class EcosystemTests(unittest.TestCase):
    def entry(self, **kwargs):
        return _pm2_app_entry(
            name="nodock-demo", cwd=Path("/apps/demo/current"), command="python job.py", env={"PORT": "1"},
            logs_dir=Path("/apps/demo/logs"), **kwargs,
        )

    def test_service_keeps_the_restart_policy(self):
        entry = self.entry()
        self.assertEqual((entry["min_uptime"], entry["max_restarts"]), (5000, 10))
        self.assertNotIn("autorestart", entry)
        self.assertNotIn("cron_restart", entry)

    def test_once_never_restarts(self):
        entry = self.entry(run_mode="once")
        self.assertIs(entry["autorestart"], False)
        self.assertNotIn("cron_restart", entry)
        self.assertNotIn("max_restarts", entry)

    def test_cron_restarts_on_schedule_only(self):
        entry = self.entry(run_mode="cron", cron="*/5 * * * *")
        self.assertIs(entry["autorestart"], False)
        self.assertEqual(entry["cron_restart"], "*/5 * * * *")
        self.assertNotIn("max_restarts", entry)
        self.assertNotIn("cron_restart", self.entry(run_mode="cron"))

    def test_start_process_applies_the_mode_to_every_process(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = replace(get_settings(), home=Path(temp))
            current = settings.apps_dir / "demo" / "current"
            current.mkdir(parents=True)
            with (
                patch.object(pm2, "run_command", new=AsyncMock(return_value="")),
                patch.object(pm2, "wait_for_running_processes", new=AsyncMock()),
            ):
                import asyncio

                asyncio.run(pm2.start_process(
                    settings=settings, app_name="demo", cwd=current, command="python job.py", env={"PORT": "1"},
                    log_path=Path(temp) / "job.log", processes=(pm2.ManagedProcess("extra", "python extra.py"),),
                    run_mode="cron", cron="0 3 * * *",
                ))
            ecosystem = json.loads((current.parent / ".nodock/ecosystem.config.json").read_text())
        self.assertEqual(len(ecosystem["apps"]), 2)
        for process in ecosystem["apps"]:
            self.assertIs(process["autorestart"], False)
            self.assertEqual(process["cron_restart"], "0 3 * * *")

    def test_changing_the_mode_deletes_the_old_process_before_the_reload(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = replace(get_settings(), home=Path(temp))
            current = settings.apps_dir / "demo" / "current"
            current.mkdir(parents=True)
            eco = current.parent / ".nodock/ecosystem.config.json"
            eco.parent.mkdir()
            eco.write_text(json.dumps({"apps": [{"name": "nodock-demo", "min_uptime": 5000}]}))
            calls: list[list[str]] = []

            async def record(**kwargs):
                calls.append(kwargs["args"][1:3])
                return ""

            with (
                patch.object(pm2, "run_command", side_effect=record),
                patch.object(pm2, "read_process_statuses", new=AsyncMock(return_value={"nodock-demo": "stopped"})),
                patch.object(pm2, "wait_for_running_processes", new=AsyncMock()),
            ):
                import asyncio

                asyncio.run(pm2.start_process(
                    settings=settings, app_name="demo", cwd=current, command="python job.py", env={"PORT": "1"},
                    log_path=Path(temp) / "job.log", run_mode="once",
                ))
        self.assertEqual([call[0] for call in calls], ["delete", "startOrReload", "save"])

    def test_upgrade_does_not_give_a_one_shot_process_a_restart_policy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            eco = root / ".nodock/ecosystem.config.json"
            eco.parent.mkdir()
            eco.write_text(json.dumps({"apps": [{"name": "nodock-demo", "autorestart": False}]}))
            pm2.upgrade_ecosystem(root)
            process = json.loads(eco.read_text())["apps"][0]
        self.assertNotIn("max_restarts", process)
        self.assertIs(process["autorestart"], False)


class StatusTests(unittest.TestCase):
    def row(self, name: str, status: str, exit_code, autorestart: bool, **env):
        return {"name": name, "pid": 0, "pm2_env": {"status": status, "exit_code": exit_code, "autorestart": autorestart, **env}}

    def test_a_script_that_ended_by_itself_is_finished_or_crashed_never_just_stopped(self):
        self.assertEqual(app_status_from_pm2("stopped", exit_code=0, autorestart=False), "finished")
        self.assertEqual(app_status_from_pm2("stopped", exit_code=3, autorestart=False), "crashed")
        self.assertEqual(app_status_from_pm2("stopped", exit_code=None, autorestart=False), "stopped")
        self.assertEqual(app_status_from_pm2("online", exit_code=0, autorestart=False), "running")
        # A service that was stopped on purpose stays "stopped", whatever its last exit code.
        self.assertEqual(app_status_from_pm2("stopped", exit_code=1, autorestart=True), "stopped")
        self.assertEqual(app_status_from_pm2("stopped", exit_code=0), "stopped")

    def test_jlist_rows_use_the_exit_code_and_autorestart_flag(self):
        rows = [
            self.row("nodock-ok", "stopped", 0, False),
            self.row("nodock-bad", "stopped", 3, False),
            self.row("nodock-svc", "stopped", 0, True),
            self.row("nodock-live", "online", 0, False),
        ]
        self.assertEqual(
            parse_pm2_jlist(json.dumps(rows)),
            {"nodock-ok": "finished", "nodock-bad": "crashed", "nodock-svc": "stopped", "nodock-live": "running"},
        )

    def test_runs_carry_the_exit_code_and_the_last_start_time(self):
        rows = [self.row("nodock-ok", "stopped", 0, False, pm_uptime=1792583116910)]
        run = parse_pm2_runs(json.dumps(rows))["nodock-ok"]
        self.assertEqual((run.status, run.exit_code, run.pid), ("finished", 0, None))
        self.assertEqual(run.started_at.timestamp(), 1792583116.910)
        empty = parse_pm2_runs(json.dumps([{"name": "x", "pm2_env": {"status": "online"}}]))["x"]
        self.assertEqual((empty.exit_code, empty.started_at), (None, None))

    def test_aggregate_and_stored_statuses(self):
        settings = get_settings()
        agg = lambda values: aggregate_process_status(settings, "nodock-absent-app", {"nodock-absent-app": values})  # noqa: E731
        self.assertEqual(agg("finished"), "finished")
        self.assertEqual(stored_app_status("finished", "running"), "finished")
        self.assertEqual(stored_app_status("starting", "finished"), "finished")

    def test_aggregate_over_several_processes(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = replace(get_settings(), home=Path(temp))
            eco = settings.apps_dir / "demo/.nodock/ecosystem.config.json"
            eco.parent.mkdir(parents=True)
            eco.write_text(json.dumps({"apps": [{"name": "nodock-demo"}, {"name": "nodock-demo_extra"}]}))

            def agg(first, second):
                return aggregate_process_status(settings, "nodock-demo", {"nodock-demo": first, "nodock-demo_extra": second})

            self.assertEqual(agg("finished", "finished"), "finished")
            self.assertEqual(agg("finished", "running"), "running")
            self.assertEqual(agg("finished", "crashed"), "crashed")
            self.assertEqual(agg("finished", "stopped"), "stopped")


class LabelTests(unittest.TestCase):
    def test_status_words_are_french_without_accents(self):
        self.assertEqual(status_label("finished"), "termine")
        self.assertEqual(status_label("scheduled"), "planifie")
        self.assertEqual(status_label("crashed"), "plante")
        self.assertEqual(status_label("running"), "en marche")

    def test_a_scheduled_app_names_its_next_run(self):
        label = status_label("scheduled", datetime(2026, 10, 22, 3, 0).astimezone())
        self.assertEqual(label, "planifie (prochaine execution 22/10 03:00)")
        self.assertEqual(status_label("finished", datetime(2026, 10, 22, 3, 0).astimezone()), "termine")

    def test_exit_code_label(self):
        self.assertEqual(exit_code_label(0), "code 0 (succes)")
        self.assertEqual(exit_code_label(3), "code 3 (echec)")
        self.assertEqual(exit_code_label(None), "-")
        self.assertEqual(exit_code_label(True), "-")

    def test_macro_and_client_labels_share_the_same_words(self):
        from nodock.web.labels import UI_LABELS

        self.assertEqual(UI_LABELS["status"]["finished"], "termine")
        self.assertEqual(UI_LABELS["next_run"], "prochaine execution")
        self.assertIn("planifie", UI_LABELS["run_mode"]["cron"])


class WaitForRunTests(unittest.IsolatedAsyncioTestCase):
    """A deploy of a `once` or `cron` app succeeds when the first run exits 0 or stays alive."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temp.name), pm2_binary="/absent-test-pm2")
        self.eco = self.settings.apps_dir / "demo/.nodock/ecosystem.config.json"
        self.eco.parent.mkdir(parents=True)

    async def asyncTearDown(self):
        self.temp.cleanup()

    def write(self, **entry):
        self.eco.write_text(json.dumps({"apps": [{"name": "nodock-demo", **entry}]}))

    async def wait(self, statuses, **kwargs):
        sequence = AsyncMock(side_effect=statuses) if isinstance(statuses, list) else AsyncMock(return_value=statuses)
        with patch("nodock.services.pm2.read_process_status", new=sequence):
            await wait_for_running_processes(self.settings, "nodock-demo", timeout=1, **kwargs)

    async def test_a_clean_exit_is_a_successful_first_run(self):
        self.write(autorestart=False)
        await self.wait("finished")
        await self.wait(["starting", "running", "finished"])

    async def test_a_script_still_running_after_the_stability_window_succeeds(self):
        self.write(autorestart=False, cron_restart="* * * * *")
        await self.wait("running", stable_for=0)

    async def test_a_failing_first_run_fails_the_deploy_with_its_exit_code(self):
        self.write(autorestart=False)
        runs = [ProcessRun("nodock-demo", "crashed", exit_code=3)]
        with patch("nodock.services.pm2.read_process_runs", new=AsyncMock(return_value=runs)):
            with self.assertRaisesRegex(PM2Error, r"script.*code de sortie 3"):
                await self.wait("crashed")

    async def test_a_service_that_exits_is_still_a_failure_and_never_finished(self):
        self.write()
        with self.assertRaisesRegex(PM2Error, "echoue au demarrage"):
            await self.wait("crashed")
        with self.assertRaises(PM2Error):
            await self.wait("stopped")


class StopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temp.name), pm2_binary="/absent-test-pm2")
        self.eco = self.settings.apps_dir / "demo/.nodock/ecosystem.config.json"
        self.eco.parent.mkdir(parents=True)
        self.log = Path(self.temp.name) / "job.log"

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def stop(self, apps, statuses):
        self.eco.write_text(json.dumps({"apps": apps}))
        reads = AsyncMock(side_effect=statuses)
        with (
            patch.object(pm2, "read_process_statuses", new=reads),
            patch.object(pm2, "run_command", new=AsyncMock()) as command,
        ):
            was_running = await pm2.stop_app_processes(self.settings, "nodock-demo", self.log)
        return was_running, [call.kwargs["args"][1:-1] for call in command.await_args_list]

    async def test_stopping_a_cron_app_deletes_it_so_the_schedule_cannot_fire(self):
        apps = [{"name": "nodock-demo", "autorestart": False, "cron_restart": "* * * * *"}]
        was_running, calls = await self.stop(apps, [{"nodock-demo": "finished"}, {}])
        self.assertTrue(was_running)  # waiting for its next run counts as active
        self.assertEqual(calls, [["stop", "nodock-demo"], ["delete", "nodock-demo"]])

    async def test_a_finished_once_script_is_not_restarted_after_a_failed_deploy(self):
        apps = [{"name": "nodock-demo", "autorestart": False}]
        was_running, calls = await self.stop(apps, [{"nodock-demo": "finished"}, {}])
        self.assertFalse(was_running)
        self.assertEqual(calls[-1], ["delete", "nodock-demo"])

    async def test_stopping_a_service_still_only_stops_it(self):
        was_running, calls = await self.stop([{"name": "nodock-demo"}], [{"nodock-demo": "running"}, {"nodock-demo": "stopped"}])
        self.assertTrue(was_running)
        self.assertEqual(calls, [["stop", "nodock-demo"]])


class DeployRunModeTests(GitAppTestCase):
    """`once` and `cron` deploys with a fake PM2."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.factory() as db:
            app = App(name="sample", runtime_type="node", port=self.config.port)
            db.add(app)
            await db.commit()
            self.app_id = app.id

    async def deploy(self, config, process_status="finished"):
        write_config = replace(config)
        from nodock.services.app_config import write_app_config

        write_app_config(write_config)
        plan = await self.service.build(config, {})
        self.service.claim(plan)
        start = AsyncMock(return_value="nodock-sample")
        with (
            patch("nodock.services.lifecycle.prepare_runtime_env", new=AsyncMock(return_value={"PATH": os.environ["PATH"]})),
            patch("nodock.services.deploy.run_lifecycle_command", new=AsyncMock()),
            patch("nodock.services.lifecycle.start_process", new=start),
            patch("nodock.services.deploy.read_process_status", new=AsyncMock(return_value=process_status)),
            patch("nodock.services.deploy.create_pre_deploy_snapshot", new=AsyncMock()),
        ):
            await DeployService(self.settings, self.factory).deploy_app(self.app_id, self.log, plan=plan)
        return start

    async def status(self):
        async with self.factory() as db:
            return (await db.get(App, self.app_id)).status

    async def test_once_deploy_starts_the_script_without_restart_and_ends_finished(self):
        start = await self.deploy(replace(self.config, run_mode="once"))
        self.assertEqual(start.await_args.kwargs["run_mode"], "once")
        self.assertIsNone(start.await_args.kwargs["cron"])
        self.assertEqual(await self.status(), "finished")
        self.assertEqual(load_mode(self.root), ("once", None))

    async def test_cron_deploy_passes_the_schedule(self):
        start = await self.deploy(replace(self.config, run_mode="cron", cron="0 3 * * *"), process_status="running")
        self.assertEqual(start.await_args.kwargs["cron"], "0 3 * * *")
        self.assertEqual(await self.status(), "running")
        self.assertEqual(load_mode(self.root), ("cron", "0 3 * * *"))

    async def test_a_service_deploy_is_unchanged(self):
        start = await self.deploy(self.config, process_status="finished")
        self.assertEqual(start.await_args.kwargs["run_mode"], "service")
        self.assertEqual(await self.status(), "running")

    async def test_cron_without_a_valid_schedule_is_refused_before_anything_starts(self):
        for cron in (None, "not a cron"):
            with self.subTest(cron=cron), self.assertRaisesRegex(RuntimeError, "Planification"):
                await self.deploy(replace(self.config, run_mode="cron", cron=cron))
        self.assertIsNone(load_deployed_state_safe(self.root))
        self.assertEqual(await self.status(), "stopped")  # nothing was touched: the previous status stays

    def test_preflight_reports_a_missing_schedule_and_a_static_script(self):
        def run(config):
            checked = run_deploy_preflight(config=config, root=self.root, current=self.root / "current", commands=[])
            return [issue.message for issue in checked.errors]

        self.assertTrue(any("Planification" in item for item in run(replace(self.config, run_mode="cron"))))
        self.assertTrue(any("statique" in item for item in run(replace(self.config, runtime_type="static", run_mode="once"))))
        self.assertEqual(run(replace(self.config, run_mode="cron", cron="*/5 * * * *")), [])


def load_deployed_state_safe(root):
    from nodock.services.deployed_state import load_deployed_state

    return load_deployed_state(root)


def load_mode(root):
    state = load_deployed_state_safe(root)
    return state.config.run_mode, state.config.cron


class AppProcessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from nodock.database import create_engine, create_session_factory, init_db

        self.temp = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temp.name), pm2_binary="/absent-test-pm2")
        self.engine = create_engine(self.settings)
        self.factory = create_session_factory(self.engine)
        await init_db(self.engine)
        root = self.settings.apps_dir / "sample"
        (root / "current").mkdir(parents=True)
        (root / ".nodock").mkdir()
        (root / ".nodock/ecosystem.config.json").write_text(json.dumps({"apps": [{"name": "nodock-sample", "autorestart": False}]}))
        async with self.factory() as db:
            app = App(name="sample", pm2_name="nodock-sample", status="finished")
            db.add(app)
            await db.commit()
            self.app_id = app.id
        self.log = Path(self.temp.name) / "job.log"

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temp.cleanup()

    async def status(self):
        async with self.factory() as db:
            return (await db.get(App, self.app_id)).status

    async def test_sync_stores_finished_and_a_new_run_makes_the_app_running_again(self):
        async with self.factory() as db:
            rows = list((await db.execute(select(App))).scalars())
            with patch.object(app_processes, "read_process_statuses", new=AsyncMock(return_value={"nodock-sample": "running"})):
                await app_processes.sync_app_statuses(self.settings, db, rows)
            self.assertEqual(rows[0].status, "running")
            with patch.object(app_processes, "read_process_statuses", new=AsyncMock(return_value={"nodock-sample": "finished"})):
                await app_processes.sync_app_statuses(self.settings, db, rows)
            self.assertEqual(rows[0].status, "finished")
            self.assertEqual(rows[0].process_status, "finished")

    async def test_restart_of_a_script_that_already_ended_reports_finished(self):
        with (
            patch.object(app_processes, "start_or_reload_ecosystem", new=AsyncMock()),
            patch.object(app_processes, "read_process_status", new=AsyncMock(return_value="finished")),
        ):
            await app_processes.run_app_action(self.settings, self.factory, self.app_id, "restart", self.log)
        self.assertEqual(await self.status(), "finished")

    async def test_stop_marks_the_app_stopped_not_finished(self):
        with (
            patch.object(app_processes, "stop_app_processes", new=AsyncMock(return_value=True)),
            patch.object(app_processes, "save_process_list", new=AsyncMock()),
        ):
            await app_processes.run_app_action(self.settings, self.factory, self.app_id, "stop", self.log)
        self.assertEqual(await self.status(), "stopped")


class DetectionTests(unittest.TestCase):
    def mode(self, files):
        return detect(MappingReader(files)).values["run_mode"]

    def test_a_plain_script_is_suggested_as_once(self):
        self.assertEqual(self.mode({"main.py": "import requests\nprint(requests.get('http://x').text)\n", "requirements.txt": "requests\n"}), "once")
        self.assertEqual(self.mode({"main.py": "import subprocess\nsubprocess.run(['ls'])\nprint('the port is fine')\n"}), "once")

    def test_servers_bots_and_loops_stay_services(self):
        for name, files in {
            "port": {"main.py": "import os\nprint(os.environ['PORT'])"},
            "flask": {"main.py": "from flask import Flask\napp = Flask(__name__)"},
            "framework in requirements": {"main.py": "print('hi')", "requirements.txt": "streamlit\n"},
            "http.server": {"main.py": "import http.server\nprint(1)"},
            "endless loop": {"main.py": "import time\nwhile True:\n    time.sleep(5)\n"},
            "bot library": {"main.py": "import discord\nclient = discord.Client()\n"},
            "bot.run": {"main.py": "bot.run('token')"},
            "bot file name": {"bot.py": "print('hello')"},
            "scheduler": {"main.py": "import schedule\nschedule.every().day.do(print)"},
            "empty entry": {"main.py": ""},
        }.items():
            with self.subTest(name):
                self.assertIsNone(self.mode(files))

    def test_node_and_static_projects_are_never_suggested(self):
        self.assertIsNone(self.mode({"package.json": '{"scripts":{"start":"node a.js"}}'}))
        self.assertIsNone(self.mode({"index.html": "<html></html>"}))

    def test_the_repository_nodock_yml_wins_over_the_suggestion(self):
        text = 'start:\n  command: python main.py\n  mode: cron\n  cron: "0 4 * * *"\n'
        result = detect(MappingReader({"nodock.yml": text, "main.py": "print('hi')"}))
        self.assertEqual((result.values["run_mode"], result.values["cron"]), ("cron", "0 4 * * *"))
        self.assertEqual(result.sources["run_mode"], "nodock.yml")
        suggested = detect(MappingReader({"main.py": "print('hi')"}))
        self.assertEqual(suggested.sources["run_mode"], "detection")


class WebTests(unittest.TestCase):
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
        self.app_create = app_create

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def post(self, url, **data):
        return self.client.post(url, data={"csrf_token": self.csrf, **data}, follow_redirects=False)

    def create(self, name="sample", **overrides):
        async def preload(config, *args):
            return config, ""

        data = {
            "csrf_token": self.csrf, "name": name, "source_url": "/fixture.git", "source_branch": "main",
            "runtime_type": "node", "start_command": "node job.js", "port": "auto", **overrides,
        }
        with patch.object(self.app_create, "_preload_remote_config_for_new_app", side_effect=preload):
            return self.client.post("/apps", data=data, follow_redirects=False)

    def mark_deployed(self, name="sample", status="finished", **config_changes):
        root = self.settings.apps_dir / name
        config = replace(read_app_config(root), **config_changes)
        record_deployed_state(root, config, {}, commit_hash="a" * 40)
        (root / "current").mkdir(exist_ok=True)

        async def mark():
            async with self.app.state.session_factory() as db:
                row = (await db.execute(select(App).where(App.name == name))).scalar_one()
                row.pm2_name, row.status = f"nodock-{name}", status
                await db.commit()

        self.client.portal.call(mark)
        return root

    def test_new_app_page_offers_the_run_mode_in_the_advanced_options(self):
        html = self.client.get("/apps/new").text
        advanced = html[html.index('id="advanced-options"'):]
        for expected in ("Type d'execution", 'name="run_mode"', 'name="cron"', "Une fois - script qui se termine", "Planifie"):
            self.assertIn(expected, advanced)

    def test_creation_stores_the_chosen_mode_and_schedule(self):
        response = self.create(run_mode="cron", cron=" 0 3  * * * ")
        self.assertEqual(response.status_code, 303, response.text)
        config = read_app_config(self.settings.apps_dir / "sample")
        self.assertEqual((config.run_mode, config.cron), ("cron", "0 3 * * *"))
        once = self.create("second", run_mode="once", cron="* * * * *")
        self.assertEqual(once.status_code, 303)
        config = read_app_config(self.settings.apps_dir / "second")
        self.assertEqual((config.run_mode, config.cron), ("once", None))
        auto = self.create("third", run_mode="")
        self.assertEqual(auto.status_code, 303)
        self.assertEqual(read_app_config(self.settings.apps_dir / "third").run_mode, "service")

    def test_creation_rejects_a_missing_or_invalid_schedule(self):
        for fields, expected in (
            ({"run_mode": "cron", "cron": ""}, "Planification"),
            ({"run_mode": "cron", "cron": "99 * * * *"}, "hors de 0-59"),
            ({"run_mode": "weekly"}, "Type d&#39;execution invalide"),
            ({"run_mode": "once", "runtime_type": "static"}, "statique"),
        ):
            with self.subTest(fields=fields):
                response = self.create(**fields)
                self.assertEqual(response.status_code, 400)
                self.assertIn(expected, response.text)
        self.assertFalse((self.settings.apps_dir / "sample").exists())

    def test_the_configuration_tab_edits_the_run_mode_and_applies_it_at_the_next_deploy(self):
        self.assertEqual(self.create().status_code, 303)
        html = self.client.get("/apps/sample?tab=config").text
        self.assertIn('name="run_mode"', html)
        self.assertIn("Type d'execution", html)
        self.assertIn('id="cron-field"', html)
        response = self.post(
            "/apps/sample/settings", config_form="1", source_url="/fixture.git", run_mode="cron", cron="*/20 * * * *",
            start_command="node job.js", action="save",
        )
        self.assertEqual(response.status_code, 303, response.text[-400:])
        config = read_app_config(self.settings.apps_dir / "sample")
        self.assertEqual((config.run_mode, config.cron), ("cron", "*/20 * * * *"))
        again = self.client.get("/apps/sample?tab=config").text
        self.assertIn('value="*/20 * * * *"', again)
        self.assertIn('<option value="cron" selected>', again)
        # Back to a service: the schedule goes away with the mode.
        self.post("/apps/sample/settings", config_form="1", source_url="/fixture.git", run_mode="service", cron="*/20 * * * *")
        config = read_app_config(self.settings.apps_dir / "sample")
        self.assertEqual((config.run_mode, config.cron), ("service", None))

    def test_the_configuration_tab_refuses_a_bad_schedule_and_keeps_what_was_typed(self):
        self.assertEqual(self.create().status_code, 303)
        for cron, expected in (("", "Planification"), ("every day", "5 champs")):
            response = self.post(
                "/apps/sample/settings", config_form="1", source_url="/fixture.git", run_mode="cron", cron=cron,
                start_command="node typed.js",
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn(expected, response.text)
            self.assertIn("node typed.js", response.text)
        self.assertEqual(read_app_config(self.settings.apps_dir / "sample").run_mode, "service")
        response = self.post("/apps/sample/settings", config_form="1", source_url="/fixture.git", run_mode="daemon")
        self.assertEqual(response.status_code, 400)

    def test_a_finished_script_shows_termine_and_its_last_run(self):
        self.assertEqual(self.create(run_mode="once").status_code, 303)
        self.mark_deployed(status="finished", run_mode="once")
        started = datetime(2026, 10, 21, 13, 46, 39).astimezone()
        runs = [ProcessRun("nodock-sample", "finished", exit_code=0, started_at=started)]
        with patch(
            "nodock.services.app_processes.read_process_statuses", new=AsyncMock(return_value={"nodock-sample": "finished"})
        ), patch("nodock.web.routes.apps.read_process_runs", new=AsyncMock(return_value=runs)):
            page = self.client.get("/apps/sample")
            api = self.client.get("/api/v1/apps").json()[0]
        self.assertEqual(page.status_code, 200)
        self.assertEqual(api["display_status"], "finished")
        self.assertEqual(api["run_mode"], "once")
        self.assertIn(">termine</span>", page.text)
        self.assertNotIn(">plante</span>", page.text)
        self.assertIn('id="run-card"', page.text)
        self.assertIn("une fois (script qui se termine)", page.text)
        self.assertIn("code 0 (succes)", page.text)
        self.assertIn("21/10 13:46", page.text)
        self.assertIn("Relancer", page.text)

    def test_a_crashed_script_shows_its_exit_code(self):
        self.assertEqual(self.create(run_mode="once").status_code, 303)
        self.mark_deployed(status="crashed", run_mode="once")
        runs = [ProcessRun("nodock-sample", "crashed", exit_code=3, started_at=datetime(2026, 10, 21, 13, 46).astimezone())]
        with patch(
            "nodock.services.app_processes.read_process_statuses", new=AsyncMock(return_value={"nodock-sample": "crashed"})
        ), patch("nodock.web.routes.apps.read_process_runs", new=AsyncMock(return_value=runs)):
            page = self.client.get("/apps/sample").text
        self.assertIn(">plante</span>", page)
        self.assertIn("code 3 (echec)", page)

    def test_a_cron_app_between_runs_is_planifie_with_its_next_run(self):
        self.assertEqual(self.create(run_mode="cron", cron="0 3 * * *").status_code, 303)
        self.mark_deployed(status="finished", run_mode="cron", cron="0 3 * * *")
        runs = [ProcessRun("nodock-sample", "finished", exit_code=0, started_at=datetime(2026, 10, 21, 3, 0).astimezone())]
        with patch(
            "nodock.services.app_processes.read_process_statuses", new=AsyncMock(return_value={"nodock-sample": "finished"})
        ), patch("nodock.web.routes.apps.read_process_runs", new=AsyncMock(return_value=runs)):
            page = self.client.get("/apps/sample").text
            dashboard = self.client.get("/").text
            api = self.client.get("/api/v1/apps").json()[0]
        self.assertEqual(api["display_status"], "scheduled")
        self.assertRegex(api["next_run_label"], r"^\d\d/\d\d 03:00$")
        self.assertRegex(page, r"planifie \(prochaine execution \d\d/\d\d 03:00\)")
        self.assertRegex(dashboard, r"planifie \(prochaine execution \d\d/\d\d 03:00\)")
        self.assertIn("Prochaine execution", page)
        self.assertIn("0 3 * * *", page)
        self.assertIn("Arreter", page)
        # The schedule is shown in its own card, not as a crash.
        self.assertNotIn('id="crash-block"', page)

    def test_a_stopped_cron_app_is_arrete(self):
        self.assertEqual(self.create(run_mode="cron", cron="0 3 * * *").status_code, 303)
        self.mark_deployed(status="stopped", run_mode="cron", cron="0 3 * * *")
        with patch("nodock.services.app_processes.read_process_statuses", new=AsyncMock(return_value={})):
            api = self.client.get("/api/v1/apps").json()[0]
        self.assertEqual(api["display_status"], "stopped")
        self.assertIsNone(api["next_run"])


if __name__ == "__main__":
    unittest.main()
