from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from nodock.services import app_state
from nodock.services.app_config import AppConfig
from nodock.services.app_state import (
    deployed_info,
    env_example_suggestions,
    pending_changes,
    read_deployed_info,
    read_pending_changes,
    repo_config_changes,
)
from nodock.services.detection import static_start_command
from nodock.services.deployed_state import load_deployed_state, read_deployed_state, record_deployed_state
from nodock.services.start_processes import StartProcess


class AppStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "sample"
        (self.root / "current").mkdir(parents=True)
        self.prepared = AppConfig(
            path=self.root / "nodock.yml", name="sample", source_url="https://example.invalid/app.git",
            source_branch="auto", runtime_type="auto", start_command="node main.js",
        )
        self.resolved = replace(self.prepared, source_branch="main", runtime_type="node", package_manager="npm", port=18001)

    def test_damaged_deployed_state_reads_as_never_deployed(self):
        # The page already shows such an app as a draft: deploy, restore and start must not crash on it.
        (self.root / ".nodock").mkdir(parents=True, exist_ok=True)
        (self.root / ".nodock" / "deployed-state.json").write_text("{not json", encoding="utf-8")
        self.assertIsNone(read_deployed_state(self.root))
        (self.root / ".nodock" / "deployed-state.json").write_text('{"env": {}}', encoding="utf-8")
        self.assertIsNone(read_deployed_state(self.root))

    def tearDown(self):
        self.tmp.cleanup()

    def record(self, **kwargs):
        record_deployed_state(
            self.root, self.resolved, {"MODE": "live", "TOKEN": "a"}, commit_hash="c" * 40,
            source_config=self.prepared, trigger="manual",
            commit={"subject": "Fix login", "author": "Ada", "date": "2026-10-01T10:00:00+00:00"}, **kwargs,
        )

    def test_never_deployed_is_a_first_deploy(self):
        self.assertIsNone(deployed_info(self.root))
        changes = pending_changes(self.root, self.prepared, {"MODE": "x"})
        self.assertTrue(changes.first_deploy)
        self.assertTrue(changes.has_changes)
        self.assertEqual(changes.env_added, ["MODE"])

    def test_deployed_info_exposes_commit_and_resolved_values(self):
        self.record(runtime_version="24.1.0")
        info = deployed_info(self.root)
        self.assertEqual((info.commit_hash, info.commit_subject, info.commit_author), ("c" * 40, "Fix login", "Ada"))
        self.assertEqual(info.config.runtime_type, "node")
        self.assertEqual(info.config.port, 18001)
        self.assertEqual(info.runtime_version, "24.1.0")
        self.assertEqual(info.trigger, "manual")
        self.assertIsNotNone(info.deployed_at)
        self.assertEqual(info.env, {"MODE": "live", "TOKEN": "a"})

    def test_async_readers_run_off_the_event_loop(self):
        self.record()
        info = asyncio.run(read_deployed_info(self.root))
        self.assertEqual(info.commit_hash, "c" * 40)
        changes = asyncio.run(read_pending_changes(self.root, self.prepared, {"MODE": "live", "TOKEN": "a"}))
        self.assertFalse(changes.has_changes)

    def test_auto_choices_are_not_pending_changes(self):
        self.record()
        changes = pending_changes(self.root, self.prepared, {"MODE": "live", "TOKEN": "a"})
        self.assertFalse(changes.first_deploy)
        self.assertFalse(changes.has_changes)

    def test_a_static_site_without_start_command_is_not_modified_after_its_deploy(self):
        # The plan freezes a static site with the built-in server command; the saved config stays empty.
        static = replace(self.prepared, runtime_type="static", start_command=None)
        approved = replace(static, start_command=static_start_command())
        record_deployed_state(self.root, replace(approved, port=18001), {}, commit_hash="c" * 40, source_config=approved)
        self.assertFalse(pending_changes(self.root, static, {}).has_changes)

    def test_repository_nodock_yml_changes_are_listed_only_when_the_file_changed(self):
        target = Path(self.tmp.name) / "target"
        target.mkdir()
        deployed = self.root / "current"
        prepared = replace(self.prepared, runtime_type="node", port=18001)
        self.assertEqual(repo_config_changes(prepared, target, deployed), [])  # no nodock.yml in the repository
        (target / "nodock.yml").write_text("start:\n  command: node server.js\nnetwork:\n  port: 18002\n")
        self.assertEqual(repo_config_changes(prepared, target, deployed), ["Commande de demarrage", "Port"])
        # Same file as in the deployed commit: what to keep from it was already decided.
        (deployed / "nodock.yml").write_text((target / "nodock.yml").read_text())
        self.assertEqual(repo_config_changes(prepared, target, deployed), [])
        (target / "nodock.yml").write_text("start: [broken")
        self.assertEqual(repo_config_changes(prepared, target, deployed), ["nodock.yml illisible"])

    def test_config_and_env_changes_list_keys_never_values(self):
        self.record()
        prepared = replace(
            self.prepared, runtime_type="python", port=18050, start_command="python app.py",
            start_processes=(StartProcess(name="worker", command="python worker.py"),), storage_paths=("uploads",),
        )
        changes = pending_changes(self.root, prepared, {"MODE": "next", "NEW": "1"})
        by_key = {key: (label, before, after) for key, label, before, after in changes.config_changes}
        self.assertEqual(by_key["runtime_type"], ("Runtime", "auto (node)", "python"))
        self.assertEqual(by_key["port"], ("Port", "auto (18001)", "18050"))
        self.assertEqual(by_key["start_command"][1:], ("node main.js", "python app.py"))
        self.assertEqual(by_key["start_processes"][2], "worker: python worker.py")
        self.assertEqual(by_key["persistent_paths"], ("Fichiers conserves", "aucun", "uploads"))
        self.assertNotIn("source_branch", by_key)
        self.assertEqual((changes.env_added, changes.env_changed, changes.env_removed), (["NEW"], ["MODE"], ["TOKEN"]))
        self.assertNotIn("next", repr(changes))

    def test_legacy_state_without_source_config_tolerates_auto(self):
        path = self.root / ".nodock/deployed-state.json"
        record_deployed_state(self.root, self.resolved, {}, commit_hash=None)
        data = json.loads(path.read_text())
        data.pop("deployed_at")
        path.write_text(json.dumps(data))
        self.assertEqual(read_deployed_state(self.root)[0].port, 18001)
        info = deployed_info(self.root)
        self.assertIsNone(info.deployed_at)
        self.assertIsNone(info.commit_hash)
        self.assertFalse(pending_changes(self.root, self.prepared, {}, deployed=info).has_changes)
        changes = pending_changes(self.root, replace(self.prepared, package_manager="pnpm"), {}, deployed=info)
        self.assertEqual([item[0] for item in changes.config_changes], ["package_manager"])

    def test_corrupt_state_reads_as_never_deployed(self):
        path = self.root / ".nodock/deployed-state.json"
        path.parent.mkdir()
        path.write_text("{not json")
        self.assertIsNone(load_deployed_state(self.root))
        self.assertIsNone(deployed_info(self.root))

    def test_commit_details_fall_back_to_the_deployed_checkout(self):
        current = self.root / "current"
        for args in (["init", "-q", "-b", "main"], ["config", "user.name", "Grace"], ["config", "user.email", "g@x.invalid"]):
            subprocess.run(["git", "-C", str(current), *args], check=True, capture_output=True)
        (current / "main.js").write_text("v1")
        subprocess.run(["git", "-C", str(current), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(current), "commit", "-qm", "Initial import"], check=True, capture_output=True)
        sha = subprocess.check_output(["git", "-C", str(current), "rev-parse", "HEAD"], text=True).strip()
        record_deployed_state(self.root, self.resolved, {}, commit_hash=sha)
        info = deployed_info(self.root)
        self.assertEqual((info.commit_subject, info.commit_author), ("Initial import", "Grace"))

    def test_deployed_info_is_cached_until_the_state_file_changes(self):
        self.record()
        with patch("nodock.services.app_state.load_deployed_state", wraps=load_deployed_state) as load:
            # Just written: its timestamps cannot tell a later rewrite apart yet, so read every time.
            deployed_info(self.root)
            deployed_info(self.root)
            self.assertEqual(load.call_count, 2)
            with patch.object(app_state, "RACY_SECONDS", -60):  # as if written a minute ago
                first = deployed_info(self.root)
                self.assertIs(deployed_info(self.root), first)
                self.assertEqual(load.call_count, 3)
                # A new deploy or restore rewrites the file: the next read sees it.
                record_deployed_state(self.root, self.resolved, {"MODE": "next"}, commit_hash="d" * 40)
                self.assertEqual(deployed_info(self.root).commit_hash, "d" * 40)
                (self.root / ".nodock/deployed-state.json").unlink()
                self.assertIsNone(deployed_info(self.root))

    def test_pending_changes_are_cached_per_prepared_values(self):
        self.record()
        env = {"MODE": "live", "TOKEN": "a"}
        with patch.object(app_state, "RACY_SECONDS", -60), patch(
            "nodock.services.app_state._config_changes", wraps=app_state._config_changes
        ) as compare:
            info = deployed_info(self.root)
            first = pending_changes(self.root, self.prepared, env, deployed=info)
            self.assertIs(pending_changes(self.root, self.prepared, dict(env), deployed=info), first)
            self.assertEqual(compare.call_count, 1)
            self.assertFalse(first.has_changes)
            changed = pending_changes(self.root, self.prepared, {**env, "MODE": "edited"}, deployed=info)
            self.assertEqual(changed.env_changed, ["MODE"])
            edited = replace(self.prepared, start_command="node next.js")
            self.assertEqual([row[0] for row in pending_changes(self.root, edited, env).config_changes], ["start_command"])
            self.assertEqual(compare.call_count, 3)
            # A DeployedInfo that is not the cached one (built by a caller) is never cached.
            other = replace(info)
            pending_changes(self.root, self.prepared, env, deployed=other)
            pending_changes(self.root, self.prepared, env, deployed=other)
            self.assertEqual(compare.call_count, 5)

    def test_failed_git_fallback_is_retried(self):
        (self.root / "current" / ".git").mkdir()
        record_deployed_state(self.root, self.resolved, {}, commit_hash="e" * 40)
        with patch.object(app_state, "RACY_SECONDS", -60), patch(
            "nodock.services.app_state.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 5)
        ) as run:
            deployed_info(self.root)
            deployed_info(self.root)
        self.assertEqual(run.call_count, 2)

    def test_env_example_suggestions_only_list_missing_keys(self):
        (self.root / "current/.env.example").write_text("DEBUG=true\nAPI_KEY=changeme\nPORT=9999\n")
        self.assertEqual(env_example_suggestions(self.root / "current", {"DEBUG": "false"}), {"API_KEY": "changeme"})
        self.assertEqual(env_example_suggestions(self.root / "missing", {}), {})

    def test_app_suggestions_prefer_the_commit_the_recap_targets(self):
        from nodock.services.app_state import app_env_suggestions

        (self.root / "current/.env.example").write_text("MODE=old\n")
        target = self.root / ".nodock/deploy-plans/" / ("a" * 32) / "source"
        target.mkdir(parents=True)
        (target / ".env.example").write_text("MODE=new\nTIMEZONE=Europe/Paris\n")
        self.assertEqual(app_env_suggestions(self.root, {}), {"MODE": "new", "TIMEZONE": "Europe/Paris"})


if __name__ == "__main__":
    unittest.main()
