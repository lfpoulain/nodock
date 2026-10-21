from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from nodock.config import Settings
from nodock.services.app_config import (
    AppConfig,
    app_config_to_yaml,
    import_repo_model,
    parse_app_config_text,
    read_app_config,
)
from nodock.services.env_vars import EnvParseError
from nodock.services.app_env import (
    merge_local_env_values,
    read_local_env_values,
    runtime_env_path,
    write_local_env_text,
    write_runtime_env_text,
)
from nodock.services.aqua_tools import _aqua_config_data, app_tools_env, write_app_aqua_files
from nodock.services.instance_config import (
    InstanceConfig,
    app_open_url,
    read_instance_config,
    validate_app_url_template,
    write_instance_config,
)
from nodock.services.nodock_config import NodockConfigError, parse_nodock_config_text, read_nodock_config
from nodock.services.persistence import normalize_persistent_path
from nodock.services.start_processes import StartProcess
from nodock.services.system_tools import ensure_system_tools
from nodock.services.tool_config import (
    parse_system_tools_text,
    parse_tool_packages,
    parse_tool_packages_text,
    system_tools_to_text,
    tool_packages_to_text,
)


def _test_settings(root: Path) -> Settings:
    return Settings(
        home=root,
        bind_host="127.0.0.1",
        bind_port=8080,
        admin_username="admin",
        admin_password="admin",
        port_min=18000,
        port_max=18999,
        pm2_binary="pm2",
        secure_cookies=False,
        snapshot_predeploy_retention=5,
    )


class ToolConfigTests(unittest.TestCase):
    def test_instance_config_app_open_url_template(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = _test_settings(root)
            config = InstanceConfig(
                path=settings.config_dir / "instance.yml",
                app_url_template="https://{name}.apps.local",
            )

            write_instance_config(settings, config)
            loaded = read_instance_config(settings)

            self.assertEqual(loaded.app_url_template, "https://{name}.apps.local")
            self.assertEqual(
                app_open_url(loaded, request_host="192.0.2.10", app_name="demo", port=18000),
                "https://demo.apps.local",
            )
            self.assertIsNone(app_open_url(loaded, request_host="192.0.2.10", app_name="demo", port=None))
            self.assertIsNone(app_open_url(loaded, request_host="192.0.2.10", app_name="demo", port=0))

    def test_instance_config_falls_back_to_host_port(self) -> None:
        config = InstanceConfig(path=Path("instance.yml"))

        self.assertEqual(
            app_open_url(config, request_host="192.0.2.10", app_name="demo", port=18000),
            "http://192.0.2.10:18000",
        )
        self.assertIsNone(app_open_url(config, request_host="192.0.2.10", app_name="demo", port=None))
        self.assertIsNone(app_open_url(config, request_host="192.0.2.10", app_name="demo", port=0))

    def test_instance_config_rejects_invalid_app_url_template(self) -> None:
        with self.assertRaisesRegex(ValueError, "Placeholder inconnu"):
            validate_app_url_template("https://{slug}.apps.local")
        with self.assertRaisesRegex(ValueError, "URL http"):
            validate_app_url_template("{name}.apps.local")

    def test_instance_config_invalid_file_falls_back_to_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = _test_settings(root)
            (settings.config_dir).mkdir(parents=True)
            (settings.config_dir / "instance.yml").write_text("app_url_template: https://{slug}.local\n", encoding="utf-8")

            loaded = read_instance_config(settings)

            self.assertEqual(loaded.app_url_template, "")

    def test_parse_tool_packages_text(self) -> None:
        packages = parse_tool_packages_text(
            """
            FiloSottile/age@v1.1.1
            mikefarah/yq@v4.45.1
            """
        )

        self.assertEqual([package.name for package in packages], ["FiloSottile/age", "mikefarah/yq"])
        self.assertEqual(packages[0].version, "v1.1.1")
        self.assertEqual(tool_packages_to_text(packages).splitlines()[0], "FiloSottile/age@v1.1.1")

    def test_rejects_unknown_custom_registry(self) -> None:
        with self.assertRaisesRegex(ValueError, "tools.system"):
            parse_tool_packages(["custom,owner/repo@v1.0.0"])

    def test_rejects_removed_local_registry_prefix(self) -> None:
        with self.assertRaisesRegex(ValueError, "tools.system"):
            parse_tool_packages(["local,yt-dlp/yt-dlp@2026.03.17"])

    def test_parse_system_tools_text(self) -> None:
        tools = parse_system_tools_text(
            """
            yt-dlp=/home/nodock/.local/bin/yt-dlp
            ffmpeg=/usr/bin/ffmpeg
            """
        )

        self.assertEqual([tool.name for tool in tools], ["yt-dlp", "ffmpeg"])
        self.assertEqual(tools[0].path, "/home/nodock/.local/bin/yt-dlp")
        self.assertEqual(system_tools_to_text(tools).splitlines()[0], "yt-dlp=/home/nodock/.local/bin/yt-dlp")

    def test_app_config_roundtrip_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = AppConfig(
                path=root / "nodock.yml",
                name="demo",
                tool_packages=parse_tool_packages(["FiloSottile/age@v1.1.1"]),
            )
            config.path.write_text(app_config_to_yaml(config), encoding="utf-8")

            loaded = read_app_config(root)

            self.assertEqual(loaded.tool_packages[0].name, "FiloSottile/age")
            self.assertEqual(loaded.tool_packages[0].version, "v1.1.1")

    def test_app_config_roundtrip_system_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = AppConfig(
                path=root / "nodock.yml",
                name="demo",
                system_tools=parse_system_tools_text("yt-dlp=/home/nodock/.local/bin/yt-dlp"),
            )
            config.path.write_text(app_config_to_yaml(config), encoding="utf-8")

            loaded = read_app_config(root)

            self.assertEqual(loaded.system_tools[0].name, "yt-dlp")
            self.assertEqual(loaded.system_tools[0].path, "/home/nodock/.local/bin/yt-dlp")

    def test_app_config_roundtrip_start_processes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = AppConfig(
                path=root / "nodock.yml",
                name="demo",
                start_command="npm run dev -- --host 0.0.0.0 --port $PORT",
                start_processes=(StartProcess(name="server", command="PORT=6174 npm --prefix server run dev"),),
            )
            config.path.write_text(app_config_to_yaml(config), encoding="utf-8")

            loaded = read_app_config(root)
            repo_config = read_nodock_config(root)

            self.assertEqual(loaded.start_processes[0].name, "server")
            self.assertEqual(loaded.start_processes[0].command, "PORT=6174 npm --prefix server run dev")
            self.assertEqual(repo_config.start_processes[0].name, "server")

    def test_app_config_writes_env_file_and_settings_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = AppConfig(
                path=root / "nodock.yml",
                name="demo",
                env_file=".env",
                settings_files=("config.json",),
            )
            text = app_config_to_yaml(config)
            loaded = parse_app_config_text(root / "nodock.yml", text)

            self.assertIn("env_file: .env", text)
            self.assertNotIn("\nenv:", text)
            self.assertEqual(loaded.env_file, ".env")
            self.assertEqual(loaded.settings_files, ("config.json",))
            self.assertEqual(loaded.persistent_paths, ("config.json",))

    def test_app_config_rejects_env_values_in_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            with self.assertRaisesRegex(ValueError, "env: les valeurs applicatives"):
                parse_app_config_text(root / "nodock.yml", "env:\n  TOKEN: abc\n")

            (root / "nodock.yml").write_text("env:\n  TOKEN: abc\n", encoding="utf-8")
            with self.assertRaisesRegex(NodockConfigError, "env n'est plus supporte"):
                read_nodock_config(root)

    def test_new_app_repo_config_merge_keeps_env_out_of_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_config = AppConfig(
                path=root / "nodock.yml",
                name="demo",
                source_url="https://git.example.test/demo.git",
                source_branch="main",
            )
            repo_config = parse_nodock_config_text(
                root / "repo-nodock.yml",
                """
runtime:
  type: node
  package_manager: npm
start:
  command: npm start
network:
  port: 18004
env_file: .env
""",
            )

            merged = import_repo_model(local_config, repo_config)
            text = app_config_to_yaml(merged)

            self.assertEqual(merged.runtime_type, "node")
            self.assertEqual(merged.start_command, "npm start")
            self.assertEqual(merged.port, 18004)
            self.assertNotIn("\nenv:", text)

    def test_local_env_file_is_source_of_truth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = AppConfig(path=root / "nodock.yml", name="demo")

            # Typed input must explain why PORT is refused instead of silently dropping it.
            with self.assertRaisesRegex(EnvParseError, "PORT est reserve"):
                write_local_env_text(root, config, "PORT=1234\nTOKEN=abc\n")
            write_local_env_text(root, config, "TOKEN=abc\n")
            imported = merge_local_env_values(root, config, {"TOKEN": "def", "API_URL": "http://localhost"})

            self.assertEqual(imported, 1)
            self.assertEqual(read_local_env_values(root, config), {"API_URL": "http://localhost", "TOKEN": "abc"})

    def test_runtime_env_replaces_legacy_storage_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = root / "current"
            data = root / "data"
            current.mkdir()
            data.mkdir()
            legacy_target = data / ".env"
            legacy_target.write_text("TOKEN=old\n", encoding="utf-8")
            (current / ".env").symlink_to(legacy_target)
            config = AppConfig(path=root / "nodock.yml", name="demo")

            path = runtime_env_path(current, config)
            written = write_runtime_env_text(current, config, "TOKEN=new\n")

            self.assertEqual(path, current / ".env")
            self.assertEqual(written, current / ".env")
            self.assertFalse((current / ".env").is_symlink())
            self.assertEqual((current / ".env").read_text(encoding="utf-8"), "TOKEN=new\n")
            self.assertEqual(legacy_target.read_text(encoding="utf-8"), "TOKEN=old\n")

    def test_parse_app_config_text_reports_invalid_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            with self.assertRaisesRegex(ValueError, "YAML invalide"):
                parse_app_config_text(root / "nodock.yml", "runtime: [")

    def test_local_app_config_rejects_invalid_paths_and_ports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            for text, expected in (
                ("env_file: /tmp/.env\n", "env_file"),
                ("settings_files:\n  - C:\\\\tmp\\\\config.json\n", "settings_files"),
                ("storage:\n  paths:\n    - /var/uploads\n", "storage.paths"),
                ("network:\n  port: nope\n", "port"),
            ):
                with self.subTest(text=text):
                    with self.assertRaisesRegex(ValueError, expected):
                        parse_app_config_text(root / "nodock.yml", text)

    def test_nodock_repo_config_rejects_absolute_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "nodock.yml").write_text("storage:\n  paths:\n    - /etc/passwd\n", encoding="utf-8")

            with self.assertRaisesRegex(NodockConfigError, "storage.paths"):
                read_nodock_config(root)

    def test_persistent_path_rejects_absolute_values(self) -> None:
        for value in ("/etc/passwd", "C:\\tmp\\config.json", "../config.json", ".git/config"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "Chemin de stockage invalide"):
                    normalize_persistent_path(value)

    def test_aqua_config_uses_standard_registry_only(self) -> None:
        packages = parse_tool_packages(["FiloSottile/age@v1.1.1"])
        data = _aqua_config_data(packages)

        self.assertEqual(data["registries"], [{"type": "standard", "ref": "v4.486.0"}])
        self.assertEqual(data["packages"], [{"name": "FiloSottile/age", "version": "v1.1.1"}])

    def test_write_app_aqua_files_and_env_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "aqua").mkdir()
            (root / "aqua" / "stale.yaml").write_text("packages: []\n", encoding="utf-8")
            packages = parse_tool_packages(["FiloSottile/age@v1.1.1"])
            config_path = write_app_aqua_files(root, packages)
            aqua_data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
            env = app_tools_env(root, packages, {"PATH": "/usr/bin"}, Path("/opt/nodock/tools/aqua/bin"))

            self.assertEqual(aqua_data["packages"][0]["name"], "FiloSottile/age")
            self.assertEqual(config_path, root / "aqua" / "aqua.yaml")
            self.assertTrue(env["PATH"].startswith(str(root / "aqua" / "root" / "bin")))
            self.assertIn(str(Path("/opt/nodock/tools/aqua/bin")), env["PATH"])
            self.assertNotIn("AQUA_DISABLE_POLICY", env)
            self.assertFalse((root / "aqua" / "stale.yaml").exists())

    def test_ensure_system_tools_links_binary_and_updates_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source-tool"
            log_path = root / "deploy.log"
            source.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            source.chmod(0o755)
            tools = parse_system_tools_text(f"yt-dlp={source}")

            env = ensure_system_tools(root=root, tools=tools, env={"PATH": "/usr/bin"}, log_path=log_path)

            self.assertTrue((root / "tools" / "bin" / "yt-dlp").exists())
            self.assertTrue(env["PATH"].startswith(str(root / "tools" / "bin")))
            self.assertIn("Outil systeme yt-dlp", log_path.read_text(encoding="utf-8"))

    def test_repo_config_reports_invalid_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "nodock.yml").write_text(
                """
tools:
  manager: custom
  packages: []
""",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(NodockConfigError, "tools invalide"):
                read_nodock_config(root)


if __name__ == "__main__":
    unittest.main()
