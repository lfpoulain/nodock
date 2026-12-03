from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nodock.services.app_config import AppConfig
from nodock.services.deploy_preflight import run_deploy_preflight
from nodock.services.start_processes import StartProcess
from nodock.services.tool_config import SystemTool


class DeployPreflightTests(unittest.TestCase):
    def test_node_missing_script_blocks_deploy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            (current / "package.json").write_text(json.dumps({"scripts": {"start": "node server.js"}}), encoding="utf-8")
            config = self._config(root, runtime_type="node", package_manager="npm", start_command="npm run missing")

            with patch("nodock.services.deploy_preflight.shutil.which", return_value="/usr/bin/npm"):
                result = run_deploy_preflight(
                    config=config,
                    root=root,
                    current=current,
                    commands=[{"label": "start", "command": "npm run missing"}],
                )

            self.assertTrue(result.blocking)
            self.assertIn("Script npm absent", result.errors[0].message)

    def test_node_prefix_script_is_validated_in_sub_package(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            (current / "server").mkdir()
            (current / "server" / "package.json").write_text(json.dumps({"scripts": {"dev": "node server.js"}}), encoding="utf-8")
            (current / "server" / "server.js").write_text("", encoding="utf-8")
            config = self._config(
                root,
                runtime_type="node",
                package_manager="npm",
                start_command="npm --prefix server run dev",
            )

            with patch("nodock.services.deploy_preflight.shutil.which", return_value="/usr/bin/npm"):
                result = run_deploy_preflight(
                    config=config,
                    root=root,
                    current=current,
                    commands=[{"label": "start", "command": "npm --prefix server run dev"}],
                )

            self.assertFalse(result.blocking)

    def test_missing_package_json_in_plan_checkout_blocks_deploy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            config = self._config(root, runtime_type="node", package_manager="npm", start_command="npm run start")

            with patch("nodock.services.deploy_preflight.shutil.which", return_value="/usr/bin/npm"):
                result = run_deploy_preflight(
                    config=config,
                    root=root,
                    current=current,
                    commands=[{"label": "start", "command": "npm run start"}],
                )

            self.assertTrue(result.blocking)
            self.assertIn("package.json introuvable", result.errors[0].message)

    def test_pyproject_only_python_project_installs_declared_dependencies(self) -> None:
        from nodock.services.lifecycle import default_install_command

        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            (current / "main.py").write_text("print('ok')\n", encoding="utf-8")
            (current / "pyproject.toml").write_text(
                '[project]\nname = "demo"\nversion = "1"\ndependencies = ["fastapi[standard]>=0.115", "httpx"]\n',
                encoding="utf-8",
            )
            (current / "uv.lock").write_text("version = 1\n", encoding="utf-8")
            config = self._config(root, runtime_type="python", package_manager="uv", start_command="python main.py")

            self.assertEqual(
                default_install_command(config, current), "pip install 'fastapi[standard]>=0.115' httpx",
            )
            result = run_deploy_preflight(
                config=config,
                root=root,
                current=current,
                commands=[{"label": "start", "command": "python main.py"}],
            )

            self.assertFalse(result.blocking)
            self.assertTrue(any("uv.lock non utilise" in issue.message for issue in result.warnings))

    def test_packaged_pyproject_is_installed_and_poetry_without_project_blocks(self) -> None:
        from nodock.services.lifecycle import default_install_command

        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            (current / "main.py").write_text("print('ok')\n", encoding="utf-8")
            pyproject = current / "pyproject.toml"
            config = self._config(root, runtime_type="python", start_command="python main.py")
            commands = [{"label": "start", "command": "python main.py"}]

            pyproject.write_text(
                '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
                '[project]\nname = "demo"\nversion = "1"\n',
                encoding="utf-8",
            )
            self.assertEqual(default_install_command(config, current), "pip install .")

            pyproject.write_text(
                '[tool.poetry]\nname = "demo"\npackage-mode = false\n'
                '[tool.poetry.dependencies]\npython = "^3.12"\nrequests = "*"\n'
                '[build-system]\nrequires = ["poetry-core"]\nbuild-backend = "poetry.core.masonry.api"\n',
                encoding="utf-8",
            )
            result = run_deploy_preflight(config=config, root=root, current=current, commands=commands)
            self.assertTrue(result.blocking)
            self.assertIn("Poetry", result.errors[0].message)

            explicit = self._config(
                root, runtime_type="python", start_command="python main.py", install_command="poetry install",
            )
            self.assertFalse(run_deploy_preflight(config=explicit, root=root, current=current, commands=commands).blocking)

    def test_python_missing_uvicorn_module_blocks_deploy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            config = self._config(root, runtime_type="python", start_command="uvicorn missing.main:app --port $PORT")

            result = run_deploy_preflight(
                config=config,
                root=root,
                current=current,
                commands=[{"label": "start", "command": "uvicorn missing.main:app --port $PORT"}],
            )

            self.assertTrue(result.blocking)
            self.assertIn("Module ASGI introuvable", result.errors[0].message)

    def test_system_tool_invalid_path_blocks_deploy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            config = self._config(
                root,
                runtime_type="python",
                start_command="python main.py",
                system_tools=(SystemTool(name="yt-dlp", path=str(root / "missing-tool")),),
            )
            (current / "main.py").write_text("print('ok')\n", encoding="utf-8")

            result = run_deploy_preflight(
                config=config,
                root=root,
                current=current,
                commands=[{"label": "start", "command": "python main.py"}],
            )

            self.assertTrue(result.blocking)
            self.assertIn("chemin introuvable", result.errors[0].message)

    def test_settings_file_without_extension_warns_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            (current / "main.py").write_text("print('ok')\n", encoding="utf-8")
            config = self._config(
                root,
                runtime_type="python",
                start_command="python main.py",
                settings_files=("config",),
            )

            result = run_deploy_preflight(
                config=config,
                root=root,
                current=current,
                commands=[{"label": "start", "command": "python main.py"}],
            )

            self.assertFalse(result.blocking)
            self.assertIn("settings_files", result.warnings[0].target)

    def test_start_process_supervisor_warns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            (current / "package.json").write_text(
                json.dumps({"scripts": {"start": "concurrently \"node a.js\" \"node b.js\""}}),
                encoding="utf-8",
            )
            (current / "api.js").write_text("", encoding="utf-8")
            config = self._config(
                root,
                runtime_type="node",
                package_manager="npm",
                start_command="npm run start",
                start_processes=(StartProcess(name="api", command="node api.js && node worker.js"),),
            )

            with patch("nodock.services.deploy_preflight.shutil.which", return_value="/usr/bin/npm"):
                result = run_deploy_preflight(
                    config=config,
                    root=root,
                    current=current,
                    commands=[
                        {"label": "start", "command": "npm run start"},
                        {"label": "start:api", "command": "node api.js && node worker.js"},
                    ],
                )

            self.assertFalse(result.blocking)
            self.assertTrue(any("Commande composee" in issue.message for issue in result.warnings))

    def test_vite_public_start_warns_without_port_and_host(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            (current / "client").mkdir()
            (current / "client" / "package.json").write_text(
                json.dumps({"scripts": {"dev": "vite"}}),
                encoding="utf-8",
            )
            (current / "server.js").write_text("", encoding="utf-8")
            config = self._config(
                root,
                runtime_type="node",
                package_manager="npm",
                start_command="npm --prefix client run dev",
            )

            with patch("nodock.services.deploy_preflight.shutil.which", return_value="/usr/bin/npm"):
                result = run_deploy_preflight(
                    config=config,
                    root=root,
                    current=current,
                    commands=[{"label": "start", "command": "npm --prefix client run dev"}],
                )

            self.assertFalse(result.blocking)
            self.assertTrue(any("port NoDock" in issue.message for issue in result.warnings))
            self.assertTrue(any("host explicite" in issue.message for issue in result.warnings))

    def test_vite_public_start_accepts_host_and_runtime_port_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            (current / "client").mkdir()
            (current / "client" / "package.json").write_text(
                json.dumps({"scripts": {"dev": "vite"}}),
                encoding="utf-8",
            )
            command = "npm --prefix client run dev -- --host 0.0.0.0 --port $PORT"
            config = self._config(
                root,
                runtime_type="node",
                package_manager="npm",
                start_command=command,
            )

            with patch("nodock.services.deploy_preflight.shutil.which", return_value="/usr/bin/npm"):
                result = run_deploy_preflight(
                    config=config,
                    root=root,
                    current=current,
                    commands=[{"label": "start", "command": command}],
                )

            self.assertFalse(result.blocking)
            self.assertFalse(any("Vite" in issue.message for issue in result.warnings))

    def test_vite_sidecar_does_not_require_public_port(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            (current / "client").mkdir()
            (current / "client" / "package.json").write_text(
                json.dumps({"scripts": {"dev": "vite"}}),
                encoding="utf-8",
            )
            config = self._config(
                root,
                runtime_type="node",
                package_manager="npm",
                start_command="node server.js",
                start_processes=(StartProcess(name="client", command="npm --prefix client run dev"),),
            )

            with patch("nodock.services.deploy_preflight.shutil.which", return_value="/usr/bin/npm"):
                result = run_deploy_preflight(
                    config=config,
                    root=root,
                    current=current,
                    commands=[
                        {"label": "start", "command": "node server.js"},
                        {"label": "start:client", "command": "npm --prefix client run dev"},
                    ],
                )

            self.assertFalse(any("Vite" in issue.message for issue in result.warnings))

    def _root_and_current(self, tmp: Path) -> tuple[Path, Path]:
        root = tmp / "app"
        current = root / "current"
        current.mkdir(parents=True)
        return root, current

    def _config(self, root: Path, **updates: object) -> AppConfig:
        values = {
            "path": root / "nodock.yml",
            "name": "demo",
            "source_url": "https://example.invalid/demo.git",
            "source_branch": "main",
        }
        values.update(updates)
        return AppConfig(**values)


if __name__ == "__main__":
    unittest.main()
