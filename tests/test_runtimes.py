from __future__ import annotations

import hashlib
import io
import os
import re
import stat
import tarfile
import tempfile
import time
import unittest
import urllib.error
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient

from nodock.config import get_settings
from nodock.services import aqua_registry, aqua_tools, runtimes
from nodock.services.runtime_pool import version_key, version_output

ASSET = runtimes.StandaloneAsset(
    version="3.13.5", build="20260101", target="x86_64-unknown-linux-gnu-install_only",
    url="https://example.invalid/cpython.tar.gz", tag="20260101",
    name="cpython-3.13.5+20260101-x86_64-unknown-linux-gnu-install_only.tar.gz",
)


def standalone_archive(version: str = "3.13.5") -> bytes:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        script = f"#!/bin/sh\necho Python {version}\n".encode()
        member = tarfile.TarInfo("python/bin/python3.13")
        member.mode, member.size = 0o755, len(script)
        tar.addfile(member, io.BytesIO(script))
        link = tarfile.TarInfo("python/bin/python3")
        link.type, link.linkname = tarfile.SYMTYPE, "python3.13"
        tar.addfile(link)
    return data.getvalue()


def network(archive: bytes, checksums: str | None):
    def open_url(request, **_kwargs):
        if request.full_url.endswith("SHA256SUMS"):
            if checksums is None:
                raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)
            return io.BytesIO(checksums.encode())
        return io.BytesIO(archive)
    return open_url


class PythonInstallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temp.name))
        self.log = Path(self.temp.name) / "install.log"
        self.pool = self.settings.runtimes_dir / "python"

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def install(self, archive: bytes, checksums: str | None):
        with (
            patch.object(runtimes, "_resolve_standalone_asset", new=AsyncMock(return_value=ASSET)),
            patch("urllib.request.urlopen", side_effect=network(archive, checksums)) as opened,
        ):
            await runtimes.install_python_version(self.settings, "3.13.5", self.log)
        return opened

    async def test_verified_archive_is_installed_atomically_and_reinstall_is_idempotent(self):
        archive = standalone_archive()
        await self.install(archive, f"{hashlib.sha256(archive).hexdigest()}  {ASSET.name}\n")
        self.assertEqual(runtimes._installed_python_version(self.pool / "3.13.5"), "3.13.5")
        self.assertEqual(sorted(path.name for path in self.pool.iterdir()), ["3.13.5"])
        self.assertIn("Somme SHA-256 verifiee", self.log.read_text())
        opened = await self.install(archive, None)
        opened.assert_not_called()

    async def test_checksum_mismatch_leaves_no_partial_installation(self):
        with self.assertRaisesRegex(RuntimeError, "SHA-256"):
            await self.install(standalone_archive(), f"{'0' * 64}  {ASSET.name}\n")
        self.assertEqual(list(self.pool.iterdir()), [])

    async def test_broken_previous_install_is_replaced(self):
        broken = self.pool / "3.13.5" / "bin"
        broken.mkdir(parents=True)
        (broken / "python3").write_text("#!/bin/sh\nexit 1\n")
        (broken / "python3").chmod(0o755)
        await self.install(standalone_archive(), None)
        self.assertEqual(runtimes._installed_python_version(self.pool / "3.13.5"), "3.13.5")
        self.assertIn("archive non verifiee", self.log.read_text())

    async def test_invalid_version_never_reaches_network(self):
        for value in ("../x", "3.13", "3.13.5; rm", ""):
            with self.subTest(value=value), patch("urllib.request.urlopen") as opened:
                with self.assertRaises(ValueError):
                    await runtimes.install_python_version(self.settings, value, self.log)
                opened.assert_not_called()

    def test_version_reader_survives_a_binary_that_hangs(self):
        script = Path(self.temp.name) / "slow-python"
        script.write_text("#!/bin/sh\nsleep 5\necho Python 3.13.5\n")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        started = time.monotonic()
        self.assertEqual(version_output(script, timeout=0.3), "")
        self.assertLess(time.monotonic() - started, 4)

    def test_version_key_tolerates_partial_versions(self):
        self.assertEqual(sorted(["3.9.1", "3.13.0", "3.13", "x.y"], key=version_key, reverse=True), ["3.13.0", "3.13", "3.9.1", "x.y"])


class RuntimeLockTests(unittest.TestCase):
    def test_install_downloads_without_holding_the_runtime_lock(self):
        from nodock.web.application import create_app
        from nodock.web.routes import runtimes as runtime_routes

        with tempfile.TemporaryDirectory() as temp:
            settings = replace(get_settings(), home=Path(temp), admin_password="admin", pm2_binary="/absent-test-pm2")
            app = create_app(settings)
            seen: list[bool] = []

            async def install(_settings, _version, _log):
                seen.append(app.state.runtime_coordinator.lock.locked())

            with TestClient(app) as client, patch.object(runtime_routes, "install_python_version", new=install):
                client.portal.call(app.state.routes._install_python_job, settings, "3.13.5", Path(temp) / "job.log")
            self.assertEqual(seen, [False])


class AquaBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.temp.name))
        self.log = Path(self.temp.name) / "aqua.log"

    def tearDown(self):
        self.temp.cleanup()

    def archive(self) -> bytes:
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:gz") as tar:
            content = b"#!/bin/sh\necho aqua\n"
            member = tarfile.TarInfo("aqua")
            member.mode, member.size = 0o644, len(content)
            tar.addfile(member, io.BytesIO(content))
        return data.getvalue()

    def bootstrap(self, checksum: str):
        archive = self.archive()

        def open_url(request, **_kwargs):
            if request.full_url.endswith("_checksums.txt"):
                return io.BytesIO(f"{checksum or hashlib.sha256(archive).hexdigest()}  aqua_linux_amd64.tar.gz\n".encode())
            return io.BytesIO(archive)

        with (
            patch.object(aqua_tools, "_aqua_release_asset", return_value="aqua_linux_amd64.tar.gz"),
            patch("urllib.request.urlopen", side_effect=open_url),
        ):
            return aqua_tools.ensure_aqua_binary(self.settings, self.log)

    def test_truncated_leftover_is_replaced_by_a_verified_executable(self):
        leftover = aqua_tools._aqua_binary_path(self.settings)
        leftover.parent.mkdir(parents=True)
        leftover.write_bytes(b"\x7fEL")
        binary = self.bootstrap("")
        self.assertTrue(os.access(binary, os.X_OK))
        self.assertEqual(binary.read_bytes(), b"#!/bin/sh\necho aqua\n")
        self.assertIn(aqua_tools.AQUA_BOOTSTRAP_VERSION, self.log.read_text())

    def test_checksum_mismatch_installs_nothing(self):
        with self.assertRaisesRegex(RuntimeError, "SHA-256"):
            self.bootstrap("0" * 64)
        self.assertEqual(list(aqua_tools._aqua_binary_path(self.settings).parent.iterdir()), [])


class AquaRegistryCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_fetch_is_retried_after_a_short_delay(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = replace(get_settings(), home=Path(temp))
            fetch = Mock(side_effect=[OSError("offline"), ("aquaproj/aqua",)])
            clock = [1000.0]
            with (
                patch.object(aqua_registry, "_registry_cache", None),
                patch.object(aqua_registry, "_fetch_aqua_package_names", new=fetch),
                patch.object(aqua_registry.time, "monotonic", side_effect=lambda: clock[0]),
            ):
                self.assertEqual(await aqua_registry.load_aqua_package_names(settings), ())
                clock[0] += aqua_registry.AQUA_REGISTRY_RETRY_SECONDS + 1
                self.assertEqual(await aqua_registry.load_aqua_package_names(settings), ("aquaproj/aqua",))
            self.assertTrue(re.search(aqua_tools.AQUA_REGISTRY_REF, aqua_registry.AQUA_REGISTRY_TREE_URL))


if __name__ == "__main__":
    unittest.main()
