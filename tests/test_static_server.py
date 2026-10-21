from __future__ import annotations

import json
import tempfile
import threading
import unittest
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

from nodock.services.static_server import StaticHandler
from nodock.services.app_config import AppConfig, write_app_config
from nodock.services.pm2 import FILTER_INHERITED_ENV, upgrade_ecosystem


class QuietHandler(StaticHandler):
    def log_message(self, *args):
        pass


class StaticServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "public"
        self.root.mkdir()
        (self.root / "index.html").write_text("public page")
        (self.root / ".env").write_text("TOKEN=private")
        (self.root / "config").mkdir()
        (self.root / "config/runtime.env").write_text("TOKEN=private")
        outside = Path(self.temp.name) / "outside.txt"
        outside.write_text("outside data")
        (self.root / "linked.txt").symlink_to(outside)
        (self.root / "env-alias.txt").symlink_to(self.root / ".env")
        (self.root / "config-alias.txt").symlink_to(self.root / "config/runtime.env")
        (self.root / "linked-index").mkdir()
        (self.root / "linked-index/index.html").symlink_to(outside)
        (self.root / "empty").mkdir()
        handler = partial(QuietHandler, directory=str(self.root), denied_paths=("config/runtime.env",))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def test_serves_public_pages_and_rejects_private_files(self):
        base = f"http://127.0.0.1:{self.server.server_port}"
        with urlopen(base + "/") as response:
            self.assertEqual(response.read(), b"public page")
        for path in (
            "/.env", "/%2eenv", "/config/runtime.env", "/linked.txt", "/empty/", "/../outside.txt",
            "/env-alias.txt", "/config-alias.txt", "/linked-index/", "/%00",
        ):
            with self.subTest(path=path), self.assertRaises(HTTPError) as error:
                urlopen(base + path)
            self.assertEqual(error.exception.code, 404)


class CachedStaticCommandTests(unittest.TestCase):
    def test_startup_upgrades_an_existing_http_server_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_app_config(AppConfig(
                path=root / "nodock.yml", name="sample", runtime_type="static",
                env_file="config/runtime.env", settings_files=("private.json",),
            ))
            ecosystem = root / ".nodock/ecosystem.config.json"
            ecosystem.parent.mkdir()
            ecosystem.write_text(json.dumps({"apps": [{
                "script": "/managed/bin/python3", "args": ["-m", "http.server", "18000", "--directory", "."],
            }]}))
            self.assertTrue(upgrade_ecosystem(root))
            process = json.loads(ecosystem.read_text())["apps"][0]
            self.assertTrue(process["args"][0].endswith("static_server.py"))
            self.assertIn("config/runtime.env", process["args"])
            self.assertIn("private.json", process["args"])
            # Ecosystems written before the environment filter stop inheriting NoDock's environment.
            self.assertEqual(process["filter_env"], FILTER_INHERITED_ENV)
            protected = ecosystem.read_text()
            self.assertFalse(upgrade_ecosystem(root))
            self.assertEqual(ecosystem.read_text(), protected)
