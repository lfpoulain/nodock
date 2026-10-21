from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import yaml

from nodock.config import get_settings
from nodock.services.app_config import (
    AppConfig,
    AppConfigError,
    app_config_to_yaml,
    import_repo_model,
    parse_app_config_document,
    parse_app_config_text,
    read_app_config,
)
from nodock.services.env_vars import (
    EnvParseError,
    env_values_from_rows,
    parse_env_text,
    render_env_text,
    render_runtime_env_file,
)
from nodock.services.global_env import global_env_choices, read_global_env, write_global_env
from nodock.services.instance_config import InstanceConfig, app_direct_url, app_open_url, read_instance_config
from nodock.services.nodock_config import NodockConfigError, parse_nodock_config_text, read_nodock_config
from nodock.services.start_processes import parse_start_processes, start_processes_from_pairs
from nodock.services.tool_config import parse_tools_section

PATH = Path("apps/demo/nodock.yml")

TRICKY_ENV_VALUES = (
    r"a\nb",
    r"C:\new\table",
    "line1\nline2",
    "tab\there",
    "carriage\rreturn",
    'say "hi"',
    "it's",
    "'quoted'",
    '"double"',
    "a # not a comment",
    "#starts-with-hash",
    "  leading and trailing  ",
    "trailing backslash\\",
    "\\",
    "-----BEGIN KEY-----\\nabc\\n-----END KEY-----",
    "x=y=z",
    "unicode éàü",
    "",
)


class SharedParserTests(unittest.TestCase):
    def test_repo_model_and_prepared_config_read_the_same_fields(self) -> None:
        text = """
runtime: {type: python, version: "3.12", package_manager: pip}
git: {branch: develop}
network: {port: 18010, subdomain: Shop}
persistence: {paths: [uploads]}
snapshots: {copy_venv: true, predeploy_include_venv: false}
start: {command: python app.py}
"""
        prepared = parse_app_config_text(PATH, text)
        repo = parse_nodock_config_text(PATH, text)
        for field in (
            "runtime_type",
            "runtime_version",
            "package_manager",
            "port",
            "subdomain",
            "storage_paths",
            "start_command",
            "snapshot_include_venv",
            "snapshot_predeploy_include_venv",
        ):
            with self.subTest(field=field):
                self.assertEqual(getattr(prepared, field), getattr(repo, field))
        self.assertEqual((prepared.source_branch, repo.source_branch), ("develop", "develop"))
        self.assertEqual(prepared.storage_paths, ("uploads",))
        self.assertTrue(prepared.snapshot_include_venv)

    def test_recognised_aliases_survive_a_save_in_canonical_form(self) -> None:
        config, warnings = parse_app_config_document(
            PATH, "persistence:\n  paths: [uploads]\nbranch: next\nport: 18020\nstart_command: node a.js\n"
        )
        saved = yaml.safe_load(app_config_to_yaml(config))
        self.assertEqual(saved["storage"], {"paths": ["uploads"]})
        self.assertEqual(saved["source"]["branch"], "next")
        self.assertEqual(saved["network"]["port"], 18020)
        self.assertEqual(saved["start"]["command"], "node a.js")
        self.assertTrue(any("persistence.paths: ancienne forme de storage.paths" in item for item in warnings))
        self.assertEqual(parse_app_config_text(PATH, app_config_to_yaml(config)).storage_paths, ("uploads",))

    def test_unknown_keys_and_unsupported_sections_are_reported(self) -> None:
        config, warnings = parse_app_config_document(
            PATH, "storage:\n  path: [uploads]\nstart:\n  cmd: python a.py\nhealthcheck: /health\ncolour: blue\n"
        )
        self.assertEqual(config.storage_paths, ())
        self.assertIn("storage.path: cle inconnue, ignoree.", warnings)
        self.assertIn("start.cmd: cle inconnue, ignoree.", warnings)
        self.assertIn("healthcheck: section non supportee par NoDock, ignoree.", warnings)
        self.assertIn("colour: cle inconnue, ignoree.", warnings)
        self.assertEqual(parse_nodock_config_text(PATH, "storage:\n  path: [x]\n").warnings, ("storage.path: cle inconnue, ignoree.",))

    def test_alias_shadowed_by_canonical_key_is_reported(self) -> None:
        config, warnings = parse_app_config_document(PATH, "network: {port: 18030}\nport: 18031\n")
        self.assertEqual(config.port, 18030)
        self.assertIn("port: ignore car network.port est deja defini.", warnings)

    def test_unquoted_versions_keep_their_text(self) -> None:
        node = parse_app_config_text(PATH, "runtime:\n  type: node\n  version: 22.10\n")
        python = parse_app_config_text(PATH, "runtime:\n  type: python\n  version: 3.10\n")
        flat = parse_nodock_config_text(PATH, "runtime: python\nruntime_version: 3.20\n")
        self.assertEqual((node.runtime_version, python.runtime_version, flat.runtime_version), ("22.10", "3.10", "3.20"))
        self.assertEqual(parse_app_config_text(PATH, app_config_to_yaml(python)).runtime_version, "3.10")
        tools = parse_nodock_config_text(PATH, "tools:\n  packages:\n    - {name: owner/tool, version: 1.10}\n")
        self.assertEqual(tools.tool_packages[0].version, "1.10")

    def test_wrong_shapes_are_errors_not_silent_drops(self) -> None:
        for text, expected in (
            ("storage: [uploads]\n", "storage doit etre un objet"),
            ("start:\n  processes: {worker: python w.py}\n", "start.processes doit etre une liste"),
            ("tools: yq\n", "tools invalide"),
            ("network: 18000\n", "network doit etre un objet"),
            ("snapshots:\n  include_venv: maybe\n", "booleen invalide"),
            ("env_file: data/.env\n", "env_file"),
            ("env_file: ../x\n", "env_file"),
            ("source:\n  type: svn\n", "seul git"),
        ):
            with self.subTest(text=text):
                with self.assertRaisesRegex(ValueError, expected):
                    parse_app_config_text(PATH, text)

    def test_invalid_repo_env_file_is_a_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "nodock.yml").write_text("env_file: data/.env\n", encoding="utf-8")
            with self.assertRaisesRegex(NodockConfigError, "env_file"):
                read_nodock_config(Path(tmp))

    def test_tools_short_list_means_aqua_packages(self) -> None:
        packages, system = parse_tools_section(["mikefarah/yq@v4.45.1"])
        self.assertEqual([item.display_name for item in packages], ["mikefarah/yq@v4.45.1"])
        self.assertEqual(system, ())
        repo = parse_nodock_config_text(PATH, "tools: [mikefarah/yq@v4.45.1]\n")
        self.assertEqual(repo.tool_packages[0].name, "mikefarah/yq")

    def test_process_names_must_stay_unique(self) -> None:
        with self.assertRaisesRegex(ValueError, "duplique: w"):
            parse_start_processes([{"name": "w", "command": "a"}, {"name": "W", "command": "b"}])
        processes = parse_start_processes([{"name": "process-2", "command": "a"}, "b"])
        self.assertEqual([item.name for item in processes], ["process-2", "process-2-2"])
        paired = start_processes_from_pairs(["worker", "Worker", ""], ["a", "b", "c"])
        self.assertEqual([item.name for item in paired], ["worker", "worker-2", "process-3"])

    def test_read_app_config_reports_the_damaged_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "demo"
            root.mkdir()
            (root / "nodock.yml").write_text("runtime: [\n", encoding="utf-8")
            with self.assertRaises(AppConfigError) as caught:
                read_app_config(root)
            self.assertEqual(caught.exception.app_name, "demo")
            self.assertIn("YAML invalide", str(caught.exception))


class RepoImportTests(unittest.TestCase):
    def test_import_applies_runtime_and_branch_and_keeps_server_kept_paths(self) -> None:
        prepared = AppConfig(
            PATH, "demo", runtime_type="python", runtime_version="3.12", storage_paths=("uploads",), source_branch="main"
        )
        repo = parse_nodock_config_text(
            PATH, "runtime: {type: node}\nsource: {branch: release}\nstorage: {paths: [cache]}\nsettings_files: [config.json]\n"
        )
        merged = import_repo_model(prepared, repo)
        self.assertEqual((merged.runtime_type, merged.runtime_version, merged.source_branch), ("node", None, "release"))
        self.assertEqual(merged.storage_paths, ("uploads", "cache"))
        self.assertEqual(merged.settings_files, ("config.json",))


class EnvRoundTripTests(unittest.TestCase):
    def test_tricky_values_survive_write_then_read(self) -> None:
        for value in TRICKY_ENV_VALUES:
            with self.subTest(value=value):
                self.assertEqual(parse_env_text(render_env_text({"KEY": value})), {"KEY": value})
                runtime = render_runtime_env_file({"KEY": value}, 18000)
                self.assertEqual(parse_env_text(runtime, skip_reserved=True)["KEY"], value)

    def test_all_tricky_values_in_one_file(self) -> None:
        values = {f"KEY_{index}": value for index, value in enumerate(TRICKY_ENV_VALUES)}
        self.assertEqual(parse_env_text(render_env_text(values)), values)

    def test_editor_rows_name_the_offending_key(self) -> None:
        self.assertEqual(env_values_from_rows(["A", "", "B"], ["1", "", "two words"]), {"A": "1", "B": "two words"})
        for keys, values, expected in (
            (["API-KEY"], ["x"], "API-KEY"),
            (["A", "A"], ["1", "2"], "dupliquee: A"),
            (["PORT"], ["3000"], "PORT est reserve"),
            ([""], ["orphan"], "pas de nom"),
        ):
            with self.subTest(keys=keys), self.assertRaisesRegex(EnvParseError, expected):
                env_values_from_rows(keys, values)

    def test_lenient_read_reports_damaged_lines(self) -> None:
        errors: list[str] = []
        values = parse_env_text("GOOD=1\nbad line\nmy-key=2\nPORT=1\n", skip_reserved=True, errors=errors)
        self.assertEqual(values, {"GOOD": "1"})
        self.assertEqual(len(errors), 2)


class SharedVariablesTests(unittest.TestCase):
    def test_damaged_file_does_not_break_reading(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = replace(get_settings(), home=Path(tmp))
            settings.config_dir.mkdir(parents=True)
            path = settings.config_dir / "global-env.yml"
            path.write_text("env:\n  PORT: 8000\n  my-key: x\n  SMTP_HOST: {value: mail, secret: true}\n", encoding="utf-8")
            with self.assertLogs("nodock.services.global_env", level="WARNING"):
                self.assertEqual([entry.key for entry in read_global_env(settings)], ["SMTP_HOST"])
                choices = global_env_choices(settings)
                write_global_env(settings, [("SMTP_HOST", "mail2"), ("", "")])
            self.assertEqual(choices, [{"ref": "global:SMTP_HOST", "label": "Partagee - SMTP_HOST", "value": "mail"}])
            self.assertTrue(read_global_env(settings)[0].is_secret)
            with self.assertRaisesRegex(EnvParseError, "dupliquee"):
                write_global_env(settings, [("A", "1"), ("A", "2")])
            path.write_text("env: [\n", encoding="utf-8")
            with self.assertLogs("nodock.services.global_env", level="WARNING"):
                self.assertEqual(read_global_env(settings), ())


class InstanceHostTests(unittest.TestCase):
    def test_request_hosts_that_are_not_dns_names_do_not_fail(self) -> None:
        config = InstanceConfig(path=Path("instance.yml"))
        self.assertEqual(app_direct_url(config, request_host="nodock_srv", port=18000), "http://nodock_srv:18000")
        self.assertEqual(app_direct_url(config, request_host="example.com.", port=18000), "http://example.com:18000")
        self.assertIsNone(app_direct_url(config, request_host="bad host!", port=18000))
        templated = InstanceConfig(path=Path("instance.yml"), app_url_template="http://{host}:{port}/{name}")
        self.assertIsNone(app_open_url(templated, request_host="bad host!", app_name="demo", port=18000))

    def test_malformed_instance_file_falls_back_to_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = replace(get_settings(), home=Path(tmp))
            settings.config_dir.mkdir(parents=True)
            (settings.config_dir / "instance.yml").write_text("app_host: [\n", encoding="utf-8")
            with self.assertLogs("nodock.services.instance_config", level="WARNING"):
                self.assertEqual(read_instance_config(settings).app_host, "")


if __name__ == "__main__":
    unittest.main()
