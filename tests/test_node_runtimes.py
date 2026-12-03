from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import select

from nodock.config import get_settings
from nodock.database import create_engine, create_session_factory, init_db
from nodock.models import App, NodeVersion
from nodock.services import node_runtimes
from nodock.services.app_config import AppConfig, write_app_config
from nodock.services.deployed_state import record_deployed_state
from nodock.services.downloads import safe_extract
from nodock.services.node_environment import ensure_node_environment, node_environment_env
from nodock.services.runtime_usage import RuntimeCoordinator
from tests.runtime_fixtures import seed_node_runtime


class NodeInstallationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temp.name))
        self.log = self.settings.home / "install.log"

    async def asyncTearDown(self):
        self.temp.cleanup()

    def distribution(self):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:xz") as tar:
            for name, content in (
                ("node", b"#!/bin/sh\necho v24.1.0\n"), ("npm", b"#!/bin/sh\nexit 0\n"),
            ):
                member = tarfile.TarInfo(f"node-v24.1.0-linux-x64/bin/{name}")
                member.mode, member.size = 0o755, len(content)
                tar.addfile(member, io.BytesIO(content))
        return data.getvalue()

    def response(self, archive, checksum=None):
        digest = checksum or hashlib.sha256(archive).hexdigest()
        def open_url(request, **kwargs):
            if request.full_url.endswith("SHASUMS256.txt"):
                return io.BytesIO(f"{digest}  node-v24.1.0-linux-x64.tar.xz\n".encode())
            return io.BytesIO(archive)
        return open_url

    async def test_verified_archive_is_installed_atomically_and_reinstall_is_idempotent(self):
        archive = self.distribution()
        with patch.object(node_runtimes, "_node_arch", return_value="x64"), patch("urllib.request.urlopen", side_effect=self.response(archive)) as network:
            await node_runtimes.install_node_version(self.settings, "24.1.0", self.log)
            await node_runtimes.install_node_version(self.settings, "v24.1.0", self.log)
        self.assertEqual(network.call_count, 2)
        self.assertEqual(node_runtimes._read_node_version(self.settings.runtimes_dir / "node/24.1.0/bin/node"), "24.1.0")
        self.assertEqual([path.name for path in (self.settings.runtimes_dir / "node").iterdir()], ["24.1.0"])

    async def test_checksum_mismatch_leaves_no_partial_installation(self):
        with patch.object(node_runtimes, "_node_arch", return_value="x64"), patch("urllib.request.urlopen", side_effect=self.response(self.distribution(), "0" * 64)):
            with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                await node_runtimes.install_node_version(self.settings, "24.1.0", self.log)
        self.assertEqual(list((self.settings.runtimes_dir / "node").iterdir()), [])

    async def test_invalid_install_version_never_reaches_network(self):
        for value in ("../../outside", "24", "24.1", "24.1.0; echo bad", "https://example.com", ""):
            with self.subTest(value=value), patch("urllib.request.urlopen") as network:
                with self.assertRaises(ValueError):
                    await node_runtimes.install_node_version(self.settings, value, self.log)
                network.assert_not_called()

    def test_archive_paths_and_external_links_are_rejected(self):
        for name, link in (("../escaped", ""), ("/escaped", ""), ("unexpected/bin/node", ""), ("node-v24.1.0-linux-x64/bin/node", "/tmp/outside")):
            archive = Path(self.temp.name) / "malicious.tar.xz"
            with tarfile.open(archive, "w:xz") as tar:
                member = tarfile.TarInfo(name)
                if link:
                    member.type, member.linkname = tarfile.SYMTYPE, link
                tar.addfile(member)
            with self.subTest(name=name, link=link), self.assertRaises((RuntimeError, tarfile.FilterError)):
                safe_extract(archive, Path(self.temp.name) / "stage", "node-v24.1.0-linux-x64", max_total=1024 * 1024)

    async def test_available_versions_are_latest_per_major_for_the_server_architecture(self):
        releases = [
            {"version": "v24.1.0", "files": ["linux-x64"], "lts": "Krypton"},
            {"version": "v24.2.0", "files": ["linux-x64"], "lts": "Krypton"},
            {"version": "v26.0.0", "files": ["linux-x64"], "lts": False},
            {"version": "v22.5.0", "files": ["linux-arm64"], "lts": "Jod"},
            # nodejs.org lists pre-releases too (seen with Node 27): skipped, never a failure.
            {"version": "v27.0.0-alpha.0.2.0", "files": ["linux-x64"], "lts": False},
            {"version": None, "files": ["linux-x64"]},
            {"version": "v25.0.0", "lts": False},
        ]
        with patch.object(node_runtimes, "_node_arch", return_value="test-x64"), patch.dict(node_runtimes._available_cache, {}, clear=True), patch.object(node_runtimes, "read_url", return_value=json.dumps(releases).replace("linux-x64", "linux-test-x64").encode()):
            self.assertEqual(await node_runtimes.fetch_available_node_versions(), ["24.2.0", "26.0.0"])


class NodeRuntimeUsageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temp.name))
        self.engine = create_engine(self.settings)
        self.factory = create_session_factory(self.engine)
        await init_db(self.engine)
        self.binary = seed_node_runtime(self.settings)
        self.older = seed_node_runtime(self.settings, "22.5.0")
        self.coordinator = RuntimeCoordinator(self.settings)
        async with self.factory() as db:
            await node_runtimes.scan_node_versions(self.settings, db)
            self.runtime_id = (await db.execute(select(NodeVersion.id).where(NodeVersion.version == "24.1.0"))).scalar_one()

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temp.cleanup()

    async def test_scan_ignores_host_node_and_marks_missing_runtimes(self):
        self.binary.unlink()
        async with self.factory() as db:
            await node_runtimes.scan_node_versions(self.settings, db)
            row = await db.get(NodeVersion, self.runtime_id)
            self.assertFalse(row.installed)
            self.assertFalse(row.is_default)
            self.assertEqual(await node_runtimes.get_node_binary(db, None), str(self.older))

    async def test_auto_major_minor_exact_selection_and_explicit_missing_error(self):
        async with self.factory() as db:
            for version in (None, "24", "24.1", "24.1.0", "v24.1.0"):
                self.assertEqual(await node_runtimes.get_node_binary(db, version), str(self.binary))
            for version in ("2", "24.10", "24.0.0"):
                with self.assertRaisesRegex(RuntimeError, "pas installe"):
                    await node_runtimes.get_node_binary(db, version)
            older = (await db.execute(select(NodeVersion).where(NodeVersion.version == "22.5.0"))).scalar_one()
            await node_runtimes.set_default_node_version(db, older.id)
            self.assertEqual(await node_runtimes.get_node_binary(db, None), str(self.older))
            self.assertEqual(await node_runtimes.get_node_binary(db, "24"), str(self.binary))

    async def test_empty_pool_never_falls_back_to_host_node(self):
        async with self.factory() as db:
            for row in (await db.execute(select(NodeVersion))).scalars():
                row.installed = False
            db.add(NodeVersion(version="99.0.0", binary_path="/usr/bin/node", source="system", installed=True))
            await db.commit()
            with self.assertRaisesRegex(RuntimeError, "packagee"):
                await node_runtimes.get_node_binary(db, None)

    async def test_auto_and_prefix_app_configs_prevent_deletion(self):
        async with self.factory() as db:
            for version in (None, "24", "24.1", "24.1.0"):
                app = App(name="sample", runtime_type="node", runtime_version=version)
                db.add(app)
                await db.commit()
                with self.assertRaisesRegex(ValueError, "sample"):
                    await self.coordinator.delete_node(db, self.runtime_id)
                await db.delete(app)
                await db.commit()
        self.assertTrue(self.binary.exists())

    async def test_selected_interpreter_is_protected_after_pending_config_changes(self):
        root = self.settings.apps_dir / "sample"
        async with self.factory() as db:
            db.add(App(name="sample", runtime_type="python"))
            await db.commit()
            await self.coordinator.select_node(db, root, "24")
            with self.assertRaisesRegex(ValueError, "sample"):
                await self.coordinator.delete_node(db, self.runtime_id)
            await self.coordinator.release_other_runtime(root, "python")
            await self.coordinator.delete_node(db, self.runtime_id)
        self.assertFalse(self.binary.exists())

    async def test_deployed_config_is_protected_even_without_selection_marker(self):
        root = self.settings.apps_dir / "sample"
        config = AppConfig(path=root / "nodock.yml", name="sample", runtime_type="node", runtime_version="24")
        record_deployed_state(root, config, {})
        write_app_config(replace(config, runtime_version="22"))
        async with self.factory() as db:
            db.add(App(name="sample", runtime_type="node", runtime_version="22"))
            await db.commit()
            with self.assertRaisesRegex(ValueError, "sample"):
                await self.coordinator.delete_node(db, self.runtime_id)

    def test_node_launchers_caches_and_global_packages_are_per_app(self):
        environments = []
        for name in ("one", "two"):
            root = self.settings.apps_dir / name
            environment = ensure_node_environment(root, str(self.binary))
            env = node_environment_env(root, {"PATH": "/usr/bin", "PORT": "18444"})
            environments.append(env)
            self.assertEqual((environment / "bin/node").resolve(), self.binary)
            self.assertEqual(env["PATH"].split(":")[0], str(environment / "bin"))
            self.assertEqual(env["PORT"], "18444")
        self.assertNotEqual(environments[0]["NPM_CONFIG_CACHE"], environments[1]["NPM_CONFIG_CACHE"])
        self.assertNotEqual(environments[0]["NPM_CONFIG_PREFIX"], environments[1]["NPM_CONFIG_PREFIX"])

    def test_managed_node_replaces_old_launchers_when_version_changes(self):
        root = self.settings.apps_dir / "sample"
        ensure_node_environment(root, str(self.older))
        ensure_node_environment(root, str(self.binary))
        self.assertEqual((root / "node/bin/node").resolve(), self.binary)
        self.assertTrue(os.access(root / "node/bin/npm", os.X_OK))
