from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from nodock.services.git_status import check_remote_head
from nodock.services.git_updates import commit_details, deployed_commit


class GitUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.source = self.base / "source"
        self.source.mkdir()
        self.root = self.base / "app"
        self.root.mkdir()
        self.log = self.root / ".nodock/check.log"
        for args in (
            ["init", "-b", "main"],
            ["config", "user.name", "NoDock Tests"],
            ["config", "user.email", "tests@nodock.local"],
        ):
            self.git(*args)
        (self.source / "server.js").write_text("v1")
        self.git("add", ".")
        self.git("commit", "-m", "Initial version")
        self.first = self.git("rev-parse", "HEAD")
        subprocess.run(["git", "clone", "--quiet", str(self.source), str(self.root / "current")], check=True)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.source), *args], text=True).strip()

    def marker(self, commit):
        path = self.root / ".nodock/deployed-state.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"commit_hash": commit}))

    async def test_legacy_checkout_is_only_a_deployed_revision_after_a_successful_deploy(self):
        self.assertIsNone(await deployed_commit(self.root, previously_deployed=False, log_path=self.log))
        self.assertEqual(await deployed_commit(self.root, previously_deployed=True, log_path=self.log), self.first)

    async def test_successful_marker_wins_over_a_failed_or_modified_checkout(self):
        self.marker("a" * 40)
        self.assertEqual(await deployed_commit(self.root, previously_deployed=True, log_path=self.log), "a" * 40)

    async def test_legacy_snapshot_without_revision_remains_unknown(self):
        self.marker(None)
        self.assertIsNone(await deployed_commit(self.root, previously_deployed=True, log_path=self.log))

    async def test_inspection_resolves_auto_and_reports_the_latest_subject(self):
        (self.source / "server.js").write_text("v2")
        self.git("commit", "-am", "Fix <script> & Unicode é")
        branch, sha = await check_remote_head(str(self.source), "auto")
        self.assertEqual(branch, "main")
        self.assertEqual(sha, self.git("rev-parse", "HEAD"))
        details = await commit_details(self.source, sha, log_path=self.log)
        self.assertEqual(details["subject"], "Fix <script> & Unicode é")
        self.assertEqual(details["author"], "NoDock Tests")
        self.assertEqual((self.root / "current/server.js").read_text(), "v1")

    async def test_missing_remote_branch_cannot_be_reported_as_up_to_date(self):
        with self.assertRaises((RuntimeError, ValueError)):
            await check_remote_head(str(self.source), "missing")

    async def test_option_like_url_and_branch_never_reach_git_as_options(self):
        marker = self.base / "pwned"
        for url, branch in (
            (f"--upload-pack=touch {marker}", "main"),
            (str(self.source), f"--upload-pack=touch {marker}"),
            (str(self.source), "@{-1}"),
        ):
            with self.subTest(url=url, branch=branch), self.assertRaises((RuntimeError, ValueError)):
                await check_remote_head(url, branch)
        self.assertFalse(marker.exists())

    async def test_corrupt_marker_is_unknown_without_git_fallback(self):
        path = self.root / ".nodock/deployed-state.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text("{broken")
        self.assertIsNone(await deployed_commit(self.root, previously_deployed=True, log_path=self.log))
