from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from nodock.services.detection import (
    DirectoryReader,
    MappingReader,
    detect,
    detect_runtime,
    detect_runtime_from_remote_files,
    python_command_with_port,
    static_command_with_python_binary,
)
from nodock.services.pm2 import _pm2_app_entry

HOST_PORT = "--host 0.0.0.0 --port $PORT"


def detect_everywhere(files: dict[str, str]) -> dict:
    """Run the local checkout detector and the remote (no-clone) detector on the same files."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        local = detect_runtime(root, use_repo_config=False)
    remote = detect(MappingReader(files), use_repo_config=False).values
    assert local == remote, f"local and remote detection drifted: {local} != {remote}"
    return local


class PythonDetectionTests(unittest.TestCase):
    def test_plain_script_runs_with_python_not_uvicorn(self) -> None:
        for entry in ("main.py", "app.py", "bot.py"):
            with self.subTest(entry=entry):
                detected = detect_everywhere({"requirements.txt": "requests\n", entry: "print('hello')\n"})
                self.assertEqual(detected["runtime_type"], "python")
                self.assertEqual(detected["package_manager"], "pip")
                self.assertEqual(detected["start_command"], f"python {entry}")

    def test_script_without_any_dependency_file_is_python(self) -> None:
        self.assertEqual(detect_everywhere({"bot.py": "import time\n"})["start_command"], "python bot.py")

    def test_single_unnamed_script_is_the_entrypoint(self) -> None:
        detected = detect_everywhere({"scraper.py": "print(1)\n", "README.md": "x"})
        self.assertEqual((detected["runtime_type"], detected["start_command"]), ("python", "python scraper.py"))

    def test_several_unnamed_scripts_are_not_guessed(self) -> None:
        detected = detect_everywhere({"requirements.txt": "x\n", "a.py": "", "b.py": ""})
        self.assertEqual(detected["runtime_type"], "python")
        self.assertIsNone(detected["start_command"])

    def test_fastapi_uses_uvicorn_bound_to_port(self) -> None:
        detected = detect_everywhere(
            {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "from fastapi import FastAPI\napp = FastAPI()\n"}
        )
        self.assertEqual(detected["start_command"], f"uvicorn main:app {HOST_PORT}")

    def test_asgi_variable_and_package_layout_are_followed(self) -> None:
        detected = detect_everywhere(
            {"requirements.txt": "starlette\n", "app/main.py": "from starlette.applications import Starlette\napi = Starlette()\n"}
        )
        self.assertEqual(detected["start_command"], f"uvicorn app.main:api {HOST_PORT}")

    def test_missing_uvicorn_dependency_is_reported(self) -> None:
        files = {"requirements.txt": "fastapi\n", "main.py": "app = FastAPI()\n"}
        self.assertTrue(any("uvicorn" in warning for warning in detect(MappingReader(files)).warnings))
        files["requirements.txt"] = "fastapi\nuvicorn[standard]\n"
        self.assertFalse(detect(MappingReader(files)).warnings)

    def test_flask_binds_to_port_with_flask_cli_or_gunicorn(self) -> None:
        source = "from flask import Flask\napp = Flask(__name__)\n"
        detected = detect_everywhere({"requirements.txt": "flask\n", "app.py": source})
        self.assertEqual(detected["start_command"], f"python -m flask --app app run {HOST_PORT}")
        detected = detect_everywhere({"requirements.txt": "flask\ngunicorn\n", "app.py": source})
        self.assertEqual(detected["start_command"], "gunicorn --bind 0.0.0.0:$PORT app:app")

    def test_a_web_framework_entrypoint_wins_over_a_plain_script(self) -> None:
        detected = detect_everywhere(
            {"requirements.txt": "fastapi\n", "bot.py": "print(1)\n", "server.py": "app = FastAPI()\n"}
        )
        self.assertEqual(detected["start_command"], f"uvicorn server:app {HOST_PORT}")

    def test_pyproject_only_projects_get_an_install_command(self) -> None:
        detected = detect_everywhere({"pyproject.toml": "[project]\nname='x'\n", "main.py": "print(1)\n"})
        self.assertEqual((detected["install_command"], detected["package_manager"]), ("pip install .", "pip"))
        poetry = detect_everywhere({"pyproject.toml": "[tool.poetry]\nname='x'\n", "main.py": "print(1)\n"})
        self.assertEqual(poetry["package_manager"], "poetry")
        with_requirements = detect_everywhere({"pyproject.toml": "[project]\nname='x'\n", "requirements.txt": "x\n"})
        self.assertIsNone(with_requirements["install_command"])

    def test_lockfiles_and_pipfile_alone_mean_python(self) -> None:
        self.assertEqual(detect_everywhere({"uv.lock": "", "main.py": "print(1)"})["package_manager"], "uv")
        self.assertEqual(detect_everywhere({"Pipfile": "", "main.py": "print(1)"})["runtime_type"], "python")
        self.assertEqual(detect_everywhere({"app/server.py": "print(1)"})["start_command"], "python app/server.py")

    def test_python_wins_over_frontend_tooling_without_a_production_script(self) -> None:
        detected = detect_everywhere(
            {
                "package.json": json.dumps({"scripts": {"dev": "vite", "build": "vite build"}}),
                "requirements.txt": "flask\n",
                "main.py": "print(1)\n",
            }
        )
        self.assertEqual((detected["runtime_type"], detected["package_manager"]), ("python", "pip"))
        self.assertEqual(detected["start_command"], "python main.py")

    def test_uvicorn_command_is_repaired_when_module_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "server.py").write_text("app = FastAPI()\n", encoding="utf-8")
            self.assertEqual(
                python_command_with_port(root, "uvicorn main:app --port 8000"),
                "uvicorn server:app --port $PORT --host 0.0.0.0",
            )


class NodeDetectionTests(unittest.TestCase):
    def test_start_script_uses_npm_start_and_build_when_available(self) -> None:
        package = {"scripts": {"build": "next build", "start": "next start", "dev": "next dev"}}
        detected = detect_everywhere({"package.json": json.dumps(package)})
        self.assertEqual(detected["runtime_type"], "node")
        self.assertEqual(detected["package_manager"], "npm")
        self.assertEqual(detected["start_command"], "npm start")
        self.assertEqual(detected["build_command"], "npm run build")

    def test_start_script_without_build_has_no_build_command(self) -> None:
        detected = detect_everywhere({"package.json": json.dumps({"scripts": {"start": "node server.js"}})})
        self.assertEqual((detected["start_command"], detected["build_command"]), ("npm start", None))

    def test_package_manager_comes_from_lockfile_or_package_manager_field(self) -> None:
        package = json.dumps({"scripts": {"start": "node x.js", "build": "tsc"}})
        pnpm = detect_everywhere({"package.json": package, "pnpm-lock.yaml": ""})
        self.assertEqual((pnpm["package_manager"], pnpm["start_command"], pnpm["build_command"]), ("pnpm", "pnpm start", "pnpm run build"))
        yarn = detect_everywhere({"package.json": package, "yarn.lock": ""})
        self.assertEqual((yarn["start_command"], yarn["build_command"]), ("yarn start", "yarn build"))
        bun = detect_everywhere({"package.json": package, "bun.lockb": ""})
        self.assertEqual(bun["start_command"], "bun run start")
        declared = json.dumps({"scripts": {"start": "node x.js"}, "packageManager": "pnpm@9.1.0"})
        self.assertEqual(detect_everywhere({"package.json": declared})["package_manager"], "pnpm")

    def test_vite_site_builds_then_serves_preview_on_port(self) -> None:
        package = {"scripts": {"dev": "vite", "build": "vite build", "preview": "vite preview"}}
        detected = detect_everywhere({"package.json": json.dumps(package)})
        self.assertEqual(detected["build_command"], "npm run build")
        self.assertEqual(detected["start_command"], f"npm run preview -- {HOST_PORT}")
        pnpm = detect_everywhere({"package.json": json.dumps(package), "pnpm-lock.yaml": ""})
        self.assertEqual(pnpm["start_command"], f"pnpm run preview {HOST_PORT}")

    def test_dev_server_is_only_a_last_resort_and_is_reported(self) -> None:
        files = {"package.json": json.dumps({"scripts": {"dev": "vite"}}), "pnpm-lock.yaml": ""}
        detected = detect_everywhere(files)
        self.assertEqual(detected["start_command"], f"pnpm run dev {HOST_PORT}")
        self.assertTrue(detect(MappingReader(files)).warnings)

    def test_production_main_beats_dev_script(self) -> None:
        package = {"main": "server.js", "scripts": {"dev": "nodemon server.js"}}
        self.assertEqual(detect_everywhere({"package.json": json.dumps(package)})["start_command"], "node server.js")

    def test_start_script_that_is_a_dev_server_falls_back_to_preview(self) -> None:
        package = {"scripts": {"start": "react-scripts start", "build": "react-scripts build"}}
        detected = detect_everywhere({"package.json": json.dumps(package)})
        self.assertEqual(detected["start_command"], "npm start")  # nothing better exists
        package["scripts"]["preview"] = "vite preview"
        detected = detect_everywhere({"package.json": json.dumps(package)})
        self.assertEqual(detected["start_command"], f"npm run preview -- {HOST_PORT}")

    def test_node_engine_version_is_kept_only_when_exact(self) -> None:
        exact = {"scripts": {"start": "x"}, "engines": {"node": "22"}}
        self.assertEqual(detect_everywhere({"package.json": json.dumps(exact)})["runtime_version"], "22")
        ranged = {"scripts": {"start": "x"}, "engines": {"node": ">=22"}}
        self.assertIsNone(detect_everywhere({"package.json": json.dumps(ranged)})["runtime_version"])

    def test_broken_package_json_does_not_crash(self) -> None:
        detected = detect_everywhere({"package.json": "{not json"})
        self.assertEqual((detected["runtime_type"], detected["start_command"]), ("node", None))

    def test_remote_detection_uses_marker_files_without_worktree(self) -> None:
        files = {
            "package.json": json.dumps({"scripts": {"dev": "vite"}, "engines": {"node": ">=22"}}),
            "pnpm-lock.yaml": "",
        }

        detected = detect_runtime_from_remote_files(files, set(files))

        self.assertEqual(detected["runtime_type"], "node")
        self.assertIsNone(detected["runtime_version"])
        self.assertEqual(detected["package_manager"], "pnpm")
        self.assertEqual(detected["start_command"], f"pnpm run dev {HOST_PORT}")

    def test_node_detection_keeps_start_command_simple(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(
                json.dumps(
                    {
                        "scripts": {
                            "dev": "concurrently \"npm run dev:server\" \"npm run dev:client\"",
                            "dev:server": "npm run dev --prefix server",
                            "dev:client": "npm run dev --prefix client",
                        }
                    }
                ),
                encoding="utf-8",
            )
            (root / "client").mkdir()
            (root / "server").mkdir()
            (root / "client" / "package.json").write_text(
                json.dumps({"scripts": {"dev": "vite"}}),
                encoding="utf-8",
            )
            (root / "server" / "package.json").write_text(
                json.dumps({"scripts": {"dev": "node server.js"}}),
                encoding="utf-8",
            )
            (root / "client" / "vite.config.js").write_text(
                "export default { server: { proxy: { '/api': 'http://localhost:6174' } } }",
                encoding="utf-8",
            )

            detected = detect_runtime(root, use_repo_config=False)

            self.assertEqual(detected["start_command"], "npm run dev")


class StaticDetectionTests(unittest.TestCase):
    def test_plain_static_site(self) -> None:
        detected = detect_everywhere({"index.html": "<html></html>"})
        self.assertEqual(detected["runtime_type"], "static")
        self.assertEqual(
            detected["start_command"], "python -m http.server $PORT --bind 0.0.0.0 --directory ."
        )

    def test_static_output_folder_is_served(self) -> None:
        detected = detect_everywhere({"dist/index.html": "<html></html>"})
        self.assertEqual(
            detected["start_command"], "python -m http.server $PORT --bind 0.0.0.0 --directory dist"
        )

    def test_static_site_with_a_bare_package_json_stays_static(self) -> None:
        detected = detect_everywhere({"index.html": "<html></html>", "package.json": json.dumps({"name": "site"})})
        self.assertEqual(detected["runtime_type"], "static")

    def test_unknown_repository_has_no_runtime(self) -> None:
        detected = detect_everywhere({"README.md": "hello"})
        self.assertIsNone(detected["runtime_type"])
        self.assertIsNone(detected["start_command"])


class RepoConfigTests(unittest.TestCase):
    def test_remote_detection_applies_nodock_config(self) -> None:
        files = {
            "nodock.yml": """
runtime:
  type: python
start:
  command: python main.py
network:
  port: 18500
""",
            "package.json": json.dumps({"scripts": {"dev": "vite"}}),
        }

        detected = detect_runtime_from_remote_files(files, set(files))

        self.assertEqual(detected["runtime_type"], "python")
        self.assertEqual(detected["start_command"], "python main.py")
        self.assertEqual(detected["port"], 18500)
        self.assertIsNone(detected["package_manager"])

    def test_repo_runtime_is_not_mixed_with_another_detected_runtime(self) -> None:
        files = {
            "nodock.yml": "runtime:\n  type: python\n",
            "package.json": json.dumps({"scripts": {"dev": "vite"}, "engines": {"node": "22"}}),
            "main.py": "print('hi')\n",
        }
        for detected in (
            detect_runtime_from_remote_files(files),
            detect(MappingReader(files)).values,
        ):
            self.assertEqual(detected["runtime_type"], "python")
            self.assertEqual(detected["package_manager"], "pip")
            self.assertEqual(detected["start_command"], "python main.py")
            self.assertIsNone(detected["runtime_version"])

    def test_every_value_reports_where_it_comes_from(self) -> None:
        files = {
            "nodock.yml": "runtime:\n  type: node\nstart:\n  command: node app.js\n",
            "package.json": json.dumps({"scripts": {"build": "tsc"}}),
        }
        result = detect(MappingReader(files))
        self.assertEqual(result.config_path, "nodock.yml")
        self.assertEqual(result.sources["runtime_type"], "nodock.yml")
        self.assertEqual(result.sources["start_command"], "nodock.yml")
        self.assertEqual(result.sources["build_command"], "detection")
        self.assertEqual(result.sources["install_command"], "default")
        self.assertEqual(result.values["build_command"], "npm run build")

    def test_explicit_runtime_selection_restricts_detection(self) -> None:
        files = {"package.json": json.dumps({"scripts": {"start": "node a.js"}}), "main.py": "print(1)\n"}
        forced = detect(MappingReader(files), runtime_type="python")
        self.assertEqual(forced.values["runtime_type"], "python")
        self.assertEqual(forced.values["start_command"], "python main.py")
        self.assertEqual(forced.sources["runtime_type"], "selection")
        static = detect(MappingReader({"README.md": "x"}), runtime_type="static")
        self.assertEqual(static.values["start_command"], "python -m http.server $PORT --bind 0.0.0.0 --directory .")

    def test_invalid_repo_config_is_reported_not_raised(self) -> None:
        files = {"nodock.yml": "runtime: [unclosed", "main.py": "print(1)\n"}
        result = detect(MappingReader(files))
        self.assertEqual(result.values["start_command"], "python main.py")
        self.assertTrue(any("nodock.yml" in warning for warning in result.warnings))

    def test_local_reader_does_not_follow_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            outside = Path(tmp) / "outside.json"
            outside.write_text(json.dumps({"scripts": {"start": "node x.js"}}), encoding="utf-8")
            try:
                os.symlink(outside, root / "package.json")
            except OSError:
                self.skipTest("symlinks unavailable")
            self.assertFalse(DirectoryReader(root).exists("package.json"))
            self.assertIsNone(detect_runtime(root, use_repo_config=False)["runtime_type"])


class CommandTests(unittest.TestCase):
    def test_pm2_entry_expands_port_without_shell_for_simple_commands(self) -> None:
        entry = _pm2_app_entry(
            name="nodock-demo",
            cwd=Path("/apps/demo/current"),
            command="npm run dev -- --host 0.0.0.0 --port $PORT",
            env={"PORT": "18500"},
            logs_dir=Path("/apps/demo/logs"),
        )

        self.assertEqual(entry["script"], "npm")
        self.assertEqual(entry["interpreter"], "none")
        self.assertEqual(entry["args"], ["run", "dev", "--", "--host", "0.0.0.0", "--port", "18500"])

    def test_pm2_entry_keeps_leading_env_without_shell(self) -> None:
        entry = _pm2_app_entry(
            name="nodock-demo",
            cwd=Path("/apps/demo/current"),
            command="HOST=0.0.0.0 npm run dev -- --port $PORT",
            env={"PORT": "18500"},
            logs_dir=Path("/apps/demo/logs"),
        )

        self.assertEqual(entry["script"], "npm")
        self.assertEqual(entry["interpreter"], "none")
        self.assertEqual(entry["args"], ["run", "dev", "--", "--port", "18500"])
        self.assertEqual(entry["env"]["HOST"], "0.0.0.0")

    def test_pm2_entry_resolves_executable_from_injected_path(self) -> None:
        executable = Path(sys.executable)
        entry = _pm2_app_entry(
            name="nodock-demo",
            cwd=Path("/apps/demo/current"),
            command=f"{executable.name} -m uvicorn app.main:app --port $PORT",
            env={"PORT": "18500", "PATH": str(executable.parent)},
            logs_dir=Path("/apps/demo/logs"),
        )

        self.assertEqual(Path(entry["script"]), executable)
        self.assertEqual(entry["interpreter"], "none")
        self.assertEqual(entry["args"], ["-m", "uvicorn", "app.main:app", "--port", "18500"])

    def test_static_command_uses_standalone_python_for_custom_server(self) -> None:
        command = static_command_with_python_binary("python server.py $PORT", "/opt/nodock/python/bin/python")

        self.assertEqual(command, "/opt/nodock/python/bin/python server.py $PORT")

    def test_static_command_uses_standalone_python_for_http_server(self) -> None:
        command = static_command_with_python_binary(
            "python -m http.server $PORT --bind 0.0.0.0 --directory .",
            "/opt/nodock/python/bin/python",
        )

        self.assertTrue(command.startswith("/opt/nodock/python/bin/python "))
        self.assertIn("static_server.py $PORT --bind 0.0.0.0 --directory .", command)
        self.assertNotIn("-m http.server", command)


class ExplicitRuntimeTests(unittest.TestCase):
    """Deploy-time detection honours the app's chosen runtime on mixed repositories."""

    FILES = {
        "package.json": json.dumps({"scripts": {"build": "vite build", "preview": "vite preview"}, "devDependencies": {"vite": "5"}}),
        "main.py": "print('x')\n",
        "index.html": "<html></html>",
    }

    def _detect(self, runtime_type: str | None) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            for name, content in self.FILES.items():
                (Path(tmp) / name).write_text(content, encoding="utf-8")
            return detect_runtime(Path(tmp), use_repo_config=False, runtime_type=runtime_type)

    def test_python_choice_ignores_package_json(self) -> None:
        detected = self._detect("python")
        self.assertEqual(detected["runtime_type"], "python")
        self.assertEqual(detected["start_command"], "python main.py")
        self.assertFalse(detected["build_command"])

    def test_static_choice_gets_no_node_commands(self) -> None:
        detected = self._detect("static")
        self.assertEqual(detected["runtime_type"], "static")
        self.assertFalse(detected["build_command"])
        self.assertNotIn("npm", str(detected["start_command"]))

    def test_vite_preview_warns_about_allowed_hosts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "package.json").write_text(self.FILES["package.json"], encoding="utf-8")
            result = detect(DirectoryReader(Path(tmp)), use_repo_config=False)
        self.assertTrue(any("allowedHosts" in warning for warning in result.warnings))


if __name__ == "__main__":
    unittest.main()
