from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nodock.config import app_host_reachable, apps_bind_host
from nodock.services.app_config import AppConfig
from nodock.services.deploy_preflight import run_deploy_preflight
from nodock.services.detection import MappingReader, detect, python_command_with_port, static_start_command

BEHIND_CADDY = {"NODOCK_PROXY": "caddy", "NODOCK_APPS_HOST": ""}
LAN = {"NODOCK_PROXY": "", "NODOCK_APPS_HOST": ""}


class AppsBindHostTests(unittest.TestCase):
    def test_lan_mode_listens_on_every_interface(self) -> None:
        with patch.dict(os.environ, LAN):
            self.assertEqual(apps_bind_host(), "0.0.0.0")
            self.assertTrue(app_host_reachable("0.0.0.0"))
            self.assertFalse(app_host_reachable("127.0.0.1"))

    def test_behind_caddy_listens_on_loopback_only(self) -> None:
        with patch.dict(os.environ, BEHIND_CADDY):
            self.assertEqual(apps_bind_host(), "127.0.0.1")
            self.assertTrue(app_host_reachable("127.0.0.1"))
            self.assertTrue(app_host_reachable("0.0.0.0"))
            self.assertFalse(app_host_reachable("localhost"))

    def test_explicit_host_wins_and_invalid_values_are_ignored(self) -> None:
        with patch.dict(os.environ, {**BEHIND_CADDY, "NODOCK_APPS_HOST": "10.8.0.1"}):
            self.assertEqual(apps_bind_host(), "10.8.0.1")
        with patch.dict(os.environ, {**BEHIND_CADDY, "NODOCK_APPS_HOST": "0.0.0.0; rm -rf /"}):
            self.assertEqual(apps_bind_host(), "127.0.0.1")

    def test_detected_commands_follow_the_mode(self) -> None:
        fastapi = {"main.py": "from fastapi import FastAPI\napp = FastAPI()\n", "requirements.txt": "fastapi\nuvicorn\n"}
        flask = {"app.py": "from flask import Flask\napp = Flask(__name__)\n", "requirements.txt": "flask\ngunicorn\n"}
        with patch.dict(os.environ, BEHIND_CADDY):
            self.assertIn("--host 127.0.0.1 --port $PORT", detect(MappingReader(fastapi)).values["start_command"])
            self.assertIn("--bind 127.0.0.1:$PORT", detect(MappingReader(flask)).values["start_command"])
            self.assertIn("--bind 127.0.0.1 ", static_start_command("dist"))
        with patch.dict(os.environ, LAN):
            self.assertIn("--host 0.0.0.0 --port $PORT", detect(MappingReader(fastapi)).values["start_command"])

    def test_uvicorn_host_is_rewritten_at_deploy_behind_caddy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "main.py").write_text("app = None\n", encoding="utf-8")
            with patch.dict(os.environ, BEHIND_CADDY):
                command = python_command_with_port(Path(tmp), "uvicorn main:app --host 0.0.0.0 --port 8000")
        self.assertEqual(command, "uvicorn main:app --host 127.0.0.1 --port $PORT")

    def test_vite_on_loopback_passes_preflight_only_behind_caddy(self) -> None:
        command = "npm --prefix client run dev -- --host 127.0.0.1 --port $PORT"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = root / "current"
            (current / "client").mkdir(parents=True)
            (current / "client" / "package.json").write_text(json.dumps({"scripts": {"dev": "vite"}}), encoding="utf-8")
            config = AppConfig(
                path=root / "nodock.yml",
                name="demo",
                source_url="https://example.invalid/demo.git",
                source_branch="main",
                runtime_type="node",
                package_manager="npm",
                start_command=command,
            )

            def warnings() -> list[str]:
                with patch("nodock.services.deploy_preflight.shutil.which", return_value="/usr/bin/npm"):
                    result = run_deploy_preflight(
                        config=config, root=root, current=current, commands=[{"label": "start", "command": command}]
                    )
                return [issue.message for issue in result.warnings]

            with patch.dict(os.environ, BEHIND_CADDY):
                self.assertFalse(any("host explicite" in message for message in warnings()))
            with patch.dict(os.environ, LAN):
                self.assertTrue(any("host explicite" in message for message in warnings()))


if __name__ == "__main__":
    unittest.main()
