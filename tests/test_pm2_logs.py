from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from nodock.config import get_settings
from nodock.services.pm2 import PM2Error, nodock_pm2_process_name, parse_pm2_log_paths


class PM2LogPathTests(unittest.TestCase):
    def test_parse_pm2_log_paths_for_process(self) -> None:
        payload = json.dumps(
            [
                {
                    "name": "other",
                    "pm2_env": {
                        "pm_out_log_path": "/tmp/other-out.log",
                        "pm_err_log_path": "/tmp/other-error.log",
                    },
                },
                {
                    "name": "nodock",
                    "pm2_env": {
                        "pm_out_log_path": "/home/nodock/.pm2/logs/nodock-out.log",
                        "pm_err_log_path": "/home/nodock/.pm2/logs/nodock-error.log",
                    },
                },
            ]
        )

        paths = parse_pm2_log_paths(payload, "nodock")

        self.assertEqual(paths["stdout"], Path("/home/nodock/.pm2/logs/nodock-out.log"))
        self.assertEqual(paths["stderr"], Path("/home/nodock/.pm2/logs/nodock-error.log"))

    def test_parse_pm2_log_paths_rejects_missing_process(self) -> None:
        with self.assertRaises(PM2Error):
            parse_pm2_log_paths("[]", "nodock")

    def test_parse_pm2_log_paths_rejects_invalid_json(self) -> None:
        with self.assertRaises(PM2Error):
            parse_pm2_log_paths("{", "nodock")


class SystemLogSourceTests(unittest.TestCase):
    def setUp(self):
        from nodock.web.application import create_app

        self.temp = tempfile.TemporaryDirectory()
        self.settings = replace(
            get_settings(), home=Path(self.temp.name), admin_password="admin", pm2_binary="/absent-test-pm2"
        )
        self.environ = patch.dict(os.environ)
        self.environ.start()
        for key in ("pm_id", "name", "NODOCK_PM2_PROCESS_NAME"):
            os.environ.pop(key, None)
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()
        self.client.post("/login", data={"username": "admin", "password": "admin"})

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.environ.stop()
        self.temp.cleanup()

    def test_systemd_install_reads_the_files_written_by_the_service(self):
        missing = self.client.get("/settings/logs/raw")
        self.assertEqual(missing.status_code, 400)
        self.assertIn("Aucun fichier de log NoDock", missing.text)
        (self.settings.logs_dir / "nodock.err.log").write_text("INFO: Uvicorn running\n")
        page = self.client.get("/settings/logs")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Uvicorn running", self.client.get("/settings/logs/raw").text)
        self.assertIsNone(re.search("Process PM2 introuvable", page.text))

    def test_pm2_source_is_used_only_when_nodock_runs_under_pm2(self):
        self.assertIsNone(nodock_pm2_process_name())
        with patch.dict(os.environ, {"pm_id": "3", "name": "nodock-server"}):
            self.assertEqual(nodock_pm2_process_name(), "nodock-server")


if __name__ == "__main__":
    unittest.main()
