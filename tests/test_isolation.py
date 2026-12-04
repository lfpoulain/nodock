"""Step 1 of the app isolation: app code runs as the apps user (nodock-runner), never as NoDock."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from nodock import runner
from nodock.config import get_settings
from nodock.services import jobs
from nodock.services.app_config import AppConfigError, read_app_config
from nodock.services.config_state import _checkout_commit
from nodock.services.deploy_plan import DeployPlanService
from nodock.services.paths import read_app_text, share_with_apps
from nodock.services.persistence import _copy_tree_or_file

UNIX = os.name != "nt"
COMMIT = "a" * 40


@unittest.skipUnless(UNIX, "nodock-runner uses Unix sockets and process groups")
class RunnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        # Unix socket paths are limited to ~100 characters: keep it short.
        self.socket = tempfile.mktemp(prefix="nd-", suffix=".sock", dir="/tmp")
        self.server = await asyncio.start_unix_server(runner.handle, path=self.socket)
        jobs.configure_runner(self.socket)
        self.log = self.dir / "job.log"

    async def asyncTearDown(self):
        jobs.configure_runner(None)
        self.server.close()
        await self.server.wait_closed()
        Path(self.socket).unlink(missing_ok=True)
        self.tmp.cleanup()

    async def test_streams_output_and_exit_code(self):
        output = await jobs.run_command(
            args=[sys.executable, "-c", "import os; print('hello'); print(os.getcwd())"],
            log_path=self.log, cwd=self.dir, env={"PATH": os.environ.get("PATH", "")}, capture=True, as_app=True,
        )
        self.assertEqual(output.splitlines(), ["hello", str(self.dir.resolve())])
        self.assertIn("hello", self.log.read_text())
        with self.assertRaisesRegex(RuntimeError, "code 3"):
            await jobs.run_command(args=[sys.executable, "-c", "raise SystemExit(3)"], log_path=self.log, as_app=True)
        with self.assertRaisesRegex(RuntimeError, "introuvable"):
            await jobs.run_command(args=["/absent/binary"], log_path=self.log, as_app=True)

    async def test_identity_comes_from_the_runner(self):
        with patch.dict(os.environ, {"HOME": "/home/apps-test"}):
            output = await jobs.run_command(
                args=[sys.executable, "-c", "import os; print(os.environ.get('HOME'))"],
                log_path=self.log, env={"HOME": "/opt/nodock", "PATH": os.environ.get("PATH", "")}, capture=True,
                as_app=True,
            )
        self.assertEqual(output.strip(), "/home/apps-test")

    async def test_timeout_stops_the_whole_process_group(self):
        pid_file = self.dir / "child.pid"
        script = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
        with self.assertRaisesRegex(RuntimeError, "expiree"):
            await jobs.run_command(args=[sys.executable, "-c", script], log_path=self.log, timeout=1.5, as_app=True)
        pid = int(pid_file.read_text())
        for _ in range(60):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            await asyncio.sleep(0.1)
        else:
            self.fail("the command kept running after the timeout")

    async def test_capture_mode(self):
        code, stdout, stderr = await jobs.capture_command(
            [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(2)"],
            env={"PATH": os.environ.get("PATH", "")}, as_app=True,
        )
        self.assertEqual((code, stdout.strip(), stderr.strip()), (2, "out", "err"))

    async def test_remove_as_app_from_a_thread(self):
        tree = self.dir / "node_modules" / "pkg"
        tree.mkdir(parents=True)
        (tree / "index.js").write_text("x")
        self.assertTrue(await asyncio.to_thread(jobs.remove_as_app, self.dir / "node_modules"))
        self.assertFalse((self.dir / "node_modules").exists())

    async def test_share_tree_makes_private_app_files_group_readable(self):
        accounts = self.dir / "data" / "accounts"
        accounts.mkdir(parents=True)
        accounts.chmod(0o700)
        secret = accounts / "library.json"
        secret.write_text("{}")
        secret.chmod(0o600)
        outside = self.dir / "outside.json"
        outside.write_text("{}")
        outside.chmod(0o600)
        (self.dir / "data" / "link.json").symlink_to(outside)

        self.assertTrue(await asyncio.to_thread(jobs.share_tree_with_nodock, self.dir / "data"))
        self.assertEqual(secret.stat().st_mode & 0o777, 0o640)
        self.assertEqual(accounts.stat().st_mode & 0o777, 0o750)
        # A link is not followed: what it points to keeps its mode.
        self.assertEqual(outside.stat().st_mode & 0o777, 0o600)

    def test_share_tree_needs_the_runner(self):
        jobs.configure_runner(None)
        self.assertFalse(jobs.share_tree_with_nodock(self.dir))


@unittest.skipUnless(UNIX, "Unix sockets")
class RunnerFailsClosedTests(unittest.IsolatedAsyncioTestCase):
    async def test_nothing_runs_as_nodock_when_the_runner_is_down(self):
        marker = Path(tempfile.mkdtemp()) / "ran"
        jobs.configure_runner("/tmp/nodock-runner-absent.sock")
        try:
            with self.assertRaisesRegex(RuntimeError, "nodock-runner ne repond pas"):
                await jobs.run_command(
                    args=["touch", str(marker)], log_path=marker.with_name("log"), as_app=True,
                )
            with self.assertRaises(OSError):
                await jobs.capture_command(["touch", str(marker)], as_app=True)
            self.assertFalse(jobs.remove_as_app(marker.parent))
        finally:
            jobs.configure_runner(None)
        self.assertFalse(marker.exists())
        # NoDock's own commands (git, runtime probes) still run directly.
        await jobs.run_command(args=["touch", str(marker)], log_path=marker.with_name("log"))
        self.assertTrue(marker.exists())


class PrivateFilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.settings = replace(get_settings(), home=self.home)
        self.root = self.settings.apps_dir / "demo"
        self.root.mkdir(parents=True)
        self.secret = self.settings.data_dir / "session.key"
        self.secret.parent.mkdir(parents=True)
        self.secret.write_text("NODOCK-SECRET")

    def tearDown(self):
        self.tmp.cleanup()

    def test_deploy_plans_live_in_nodock_private_folder(self):
        plans = DeployPlanService(self.settings).plans_dir("demo")
        self.assertEqual(plans, self.settings.data_dir / "deploy-plans" / "demo")
        with self.assertRaises(ValueError):
            DeployPlanService(self.settings).plans_dir("../x")

    def test_checkout_commit_is_read_without_running_git(self):
        current = self.root / "current"
        (current / ".git" / "refs" / "heads").mkdir(parents=True)
        (current / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        with patch("subprocess.run", side_effect=AssertionError("git must not run in current/")):
            self.assertIsNone(_checkout_commit(current))
            (current / ".git" / "packed-refs").write_text(f"# pack-refs\n{COMMIT} refs/heads/main\n")
            self.assertEqual(_checkout_commit(current), COMMIT)
            (current / ".git" / "refs" / "heads" / "main").write_text("b" * 40 + "\n")
            self.assertEqual(_checkout_commit(current), "b" * 40)
            (current / ".git" / "HEAD").write_text("c" * 40)
            self.assertEqual(_checkout_commit(current), "c" * 40)
            (current / ".git" / "HEAD").write_text("ref: ../../../data/session.key")
            self.assertIsNone(_checkout_commit(current))

    @unittest.skipUnless(UNIX, "symlinks need privileges on Windows")
    def test_links_planted_by_an_app_never_reach_nodock_secrets(self):
        (self.root / "nodock.yml").symlink_to(self.secret)
        with self.assertRaises(AppConfigError):
            read_app_config(self.root)
        with self.assertRaises(ValueError):
            read_app_text(self.root / "nodock.yml", self.root)
        # A kept path copied into data/ through a link toward NoDock's files.
        current = self.root / "current"
        current.mkdir()
        (current / "kept").mkdir()
        (current / "kept" / "stolen").symlink_to(self.secret)
        with self.assertRaises(ValueError):
            _copy_tree_or_file(current / "kept", self.root / "data" / "kept", self.root)
        self.assertFalse((self.root / "data" / "kept" / "stolen").exists())

    @unittest.skipUnless(UNIX, "Unix permissions")
    def test_files_written_in_a_shared_app_folder_are_readable_by_the_apps(self):
        import stat

        from nodock.services.file_io import atomic_write_text

        shared = self.root / ".nodock"
        shared.mkdir()
        shared.chmod(0o2770)  # what the installer sets on the app folders when the apps are isolated
        atomic_write_text(shared / "ecosystem.config.json", "{}")
        self.assertEqual(stat.S_IMODE((shared / "ecosystem.config.json").stat().st_mode), 0o660)
        atomic_write_text(self.settings.data_dir / "private.json", "{}")  # NoDock's own folder
        self.assertEqual(stat.S_IMODE((self.settings.data_dir / "private.json").stat().st_mode), 0o600)

    @unittest.skipUnless(UNIX, "Unix permissions")
    def test_share_with_apps_makes_files_group_writable(self):
        import grp
        import stat

        group = grp.getgrgid(os.getgid()).gr_name
        settings = replace(self.settings, apps_group=group)
        code = self.root / "current"
        (code / "src").mkdir(parents=True)
        (code / "src").chmod(0o700)
        (code / "run.sh").write_text("echo")
        (code / "run.sh").chmod(0o700)
        (code / "README").write_text("x")
        (code / "README").chmod(0o600)
        (code / "link").symlink_to(self.secret)
        self.secret.chmod(0o600)
        share_with_apps(settings, self.root)
        self.assertEqual(stat.S_IMODE((code / "src").stat().st_mode), 0o2770)
        self.assertEqual(stat.S_IMODE((code / "run.sh").stat().st_mode), 0o770)
        self.assertEqual(stat.S_IMODE((code / "README").stat().st_mode), 0o660)
        self.assertEqual(stat.S_IMODE(self.secret.stat().st_mode), 0o600)  # links are not followed
        share_with_apps(replace(self.settings, apps_group=""), self.root)  # no isolation: no-op


@unittest.skipUnless(UNIX, "Unix groups")
class SetgidRefusedTests(unittest.TestCase):
    """NoDock under systemd RestrictSUIDSGID: setgid is refused, the group access must remain."""

    def setUp(self):
        import grp

        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.group = grp.getgrgid(os.getegid()).gr_name

    def tearDown(self):
        self.tmp.cleanup()

    def test_share_with_apps_keeps_group_access_when_setgid_is_refused(self):
        import stat

        folder = self.dir / "current"
        folder.mkdir()
        folder.chmod(0o700)
        (folder / ".env").write_text("X=1")
        (folder / ".env").chmod(0o600)
        real_chmod = os.chmod

        def sandboxed_chmod(path, mode, *args, **kwargs):
            if mode & stat.S_ISGID:
                raise PermissionError(1, "Operation not permitted")
            return real_chmod(path, mode, *args, **kwargs)

        settings = replace(get_settings(), apps_group=self.group)
        with patch("os.chmod", sandboxed_chmod):
            share_with_apps(settings, folder)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o770)
        self.assertEqual(stat.S_IMODE((folder / ".env").stat().st_mode), 0o660)

    def test_atomic_write_shares_files_in_an_apps_group_folder_without_setgid(self):
        import stat

        from nodock.services.file_io import atomic_write_text

        folder = self.dir / "current"
        folder.mkdir()
        folder.chmod(0o770)
        with patch.dict(os.environ, {"NODOCK_APPS_GROUP": self.group}):
            atomic_write_text(folder / ".env", "X=1\n")
        self.assertEqual(stat.S_IMODE((folder / ".env").stat().st_mode), 0o660)
        with patch.dict(os.environ, {"NODOCK_APPS_GROUP": ""}):
            atomic_write_text(folder / "private.json", "{}")
        self.assertEqual(stat.S_IMODE((folder / "private.json").stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
