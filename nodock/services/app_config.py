from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from nodock.services.file_io import atomic_write_text
from nodock.models import App
from nodock.services.nodock_config import NodockConfig, NodockConfigError, parse_config_document
from nodock.services.instance_config import normalize_subdomain
from nodock.services.node_runtimes import normalize_node_version
from nodock.services.persistence import merge_persistent_paths, normalize_persistent_path
from nodock.services.run_mode import DEFAULT_RUN_MODE
from nodock.services.start_processes import StartProcess, start_processes_to_yaml
from nodock.services.tool_config import SystemTool, ToolPackage, tools_to_yaml

APP_CONFIG_FILENAME = "nodock.yml"
CONCRETE_RUNTIMES = frozenset({"python", "node", "static"})


class AppConfigError(NodockConfigError):
    """The prepared nodock.yml of an app cannot be read; it has to be repaired in the YAML editor."""

    def __init__(self, path: Path, message: str) -> None:
        super().__init__(message)
        self.path = path

    @property
    def app_name(self) -> str:
        return self.path.parent.name


@dataclass(frozen=True)
class AppConfig:
    path: Path
    name: str
    display_name: str | None = None
    source_type: str = "git"
    source_url: str | None = None
    source_branch: str = "main"
    runtime_type: str = "auto"
    runtime_version: str | None = None
    package_manager: str | None = None
    install_command: str | None = None
    build_command: str | None = None
    migrate_command: str | None = None
    start_command: str | None = None
    start_processes: tuple[StartProcess, ...] = ()
    run_mode: str = DEFAULT_RUN_MODE
    cron: str | None = None
    port: int | None = None
    subdomain: str | None = None
    env_file: str = ".env"
    settings_files: tuple[str, ...] = ()
    storage_paths: tuple[str, ...] = ()
    tool_packages: tuple[ToolPackage, ...] = ()
    system_tools: tuple[SystemTool, ...] = ()
    snapshot_include_venv: bool | None = None
    snapshot_predeploy_include_venv: bool | None = None

    @property
    def persistent_paths(self) -> tuple[str, ...]:
        return merge_persistent_paths(self.settings_files, self.storage_paths)


_APP_CONFIG_FIELDS = frozenset(AppConfig.__dataclass_fields__) - {"path"}


def app_config_path(root: Path) -> Path:
    return root / APP_CONFIG_FILENAME


def read_app_config(root: Path, app: App | None = None) -> AppConfig:
    path = app_config_path(root)
    if path.exists():
        try:
            return parse_app_config_text(path, path.read_text(encoding="utf-8"))
        except (ValueError, OSError, UnicodeDecodeError) as exc:
            raise AppConfigError(path, str(exc)) from exc
    if app is None:
        raise FileNotFoundError(path)
    return app_config_from_app(root, app)


def parse_app_config_text(path: Path, text: str) -> AppConfig:
    return parse_app_config_document(path, text)[0]


def parse_app_config_document(path: Path, text: str) -> tuple[AppConfig, tuple[str, ...]]:
    """Parse a prepared nodock.yml with the shared schema reader; return the config and its warnings."""

    document = parse_config_document(path, text)
    fields = {name: value for name, value in document.fields.items() if name in _APP_CONFIG_FIELDS}
    if str(fields.get("source_type", "git")).lower() != "git":
        raise NodockConfigError(f"{path.name}: source.type: seul git est supporte.")
    fields["source_type"] = "git"
    fields.setdefault("name", path.parent.name)
    return AppConfig(path=path, **fields), document.warnings


def app_config_from_app(root: Path, app: App) -> AppConfig:
    return AppConfig(
        path=app_config_path(root),
        name=app.name,
        display_name=app.display_name,
        source_type=app.source_type or "git",
        source_url=app.source_url,
        source_branch=app.source_branch or "main",
        runtime_type=app.runtime_type or "auto",
        runtime_version=app.runtime_version,
        package_manager=app.package_manager,
        install_command=app.install_command,
        start_command=app.start_command,
        port=app.port,
    )


def write_app_config(config: AppConfig) -> None:
    # Changing the env filename must not silently turn an existing app's env empty.
    if config.path.exists():
        try:
            previous = read_app_config(config.path.parent)
        except ValueError:
            previous = None  # An invalid configuration must remain repairable.
        if previous and previous.env_file != config.env_file:
            from nodock.services.app_env import local_env_path

            source = local_env_path(config.path.parent, previous)
            target = local_env_path(config.path.parent, config)
            if source.exists() and not target.exists():
                atomic_write_text(target, source.read_text(encoding="utf-8"))
    atomic_write_text(config.path, app_config_to_yaml(config))


def app_config_to_yaml(config: AppConfig) -> str:
    return yaml.safe_dump(_to_yaml_data(config), sort_keys=False, allow_unicode=False)


def sync_app_cache_from_config(app: App, config: AppConfig) -> None:
    app.display_name = config.display_name or config.name
    app.source_type = config.source_type
    app.source_url = config.source_url
    app.source_branch = config.source_branch
    if config.runtime_type in CONCRETE_RUNTIMES or app.runtime_type not in CONCRETE_RUNTIMES:
        # "auto" keeps the runtime resolved by the last deploy in the cache (SPEC S3).
        app.runtime_type = config.runtime_type
    app.runtime_version = config.runtime_version
    app.package_manager = config.package_manager
    app.install_command = config.install_command
    app.start_command = config.start_command
    if config.port is not None:
        # "auto" keeps the port reserved by the last deploy: it stays sticky (SPEC S3).
        app.port = config.port


def with_storage_path(config: AppConfig, rel_path: str) -> AppConfig:
    return replace(config, storage_paths=merge_persistent_paths(config.storage_paths, (rel_path,)))


def without_storage_path(config: AppConfig, rel_path: str) -> AppConfig:
    clean = normalize_persistent_path(rel_path)
    return replace(config, storage_paths=tuple(path for path in config.storage_paths if path != clean))


def import_repo_model(prepared: AppConfig, repo: NodockConfig) -> AppConfig:
    """Apply a repository nodock.yml model to the prepared config (app creation and the import button).

    Values set in the model replace prepared values. List fields are replaced when the model
    declares some, except kept paths, which are merged so paths kept on the server stay kept.
    """

    updates: dict[str, Any] = {}
    if repo.display_name:
        updates["display_name"] = repo.display_name
    if repo.runtime_type and repo.runtime_type != "auto" and repo.runtime_type != prepared.runtime_type:
        updates["runtime_type"] = repo.runtime_type
        updates["runtime_version"] = None  # A version of the previous runtime would be meaningless.
    for name in (
        "runtime_version",
        "package_manager",
        "install_command",
        "build_command",
        "migrate_command",
        "start_command",
        "source_branch",
        "port",
        "subdomain",
        "env_file",
        "snapshot_include_venv",
        "snapshot_predeploy_include_venv",
    ):
        value = getattr(repo, name)
        if value is not None:
            updates[name] = value
    for name in ("start_processes", "tool_packages", "system_tools"):
        value = getattr(repo, name)
        if value:
            updates[name] = value
    if repo.run_mode is not None:
        updates["run_mode"] = repo.run_mode
        updates["cron"] = repo.cron  # the schedule belongs to the mode the model declares
    settings_files = merge_persistent_paths(prepared.settings_files, repo.settings_files)
    updates["settings_files"] = settings_files
    updates["storage_paths"] = merge_persistent_paths(
        prepared.storage_paths, tuple(path for path in repo.storage_paths if path not in settings_files)
    )
    return replace(prepared, **updates)


def _to_yaml_data(config: AppConfig) -> dict[str, Any]:
    data: dict[str, Any] = {
        "name": config.name,
        "source": {
            "type": config.source_type,
            "url": config.source_url or "",
            "branch": config.source_branch or "main",
        },
        "runtime": {
            "type": config.runtime_type or "auto",
        },
    }
    if config.display_name and config.display_name != config.name:
        data["display_name"] = config.display_name
    if config.runtime_version:
        data["runtime"]["version"] = normalize_node_version(config.runtime_version) if config.runtime_type == "node" else config.runtime_version
    if config.package_manager:
        data["runtime"]["package_manager"] = config.package_manager
    if config.install_command:
        data["install"] = {"command": config.install_command}
    if config.build_command:
        data["build"] = {"command": config.build_command}
    if config.migrate_command:
        data["migrate"] = {"command": config.migrate_command}
    scheduled = config.run_mode != DEFAULT_RUN_MODE
    if config.start_command or config.start_processes or scheduled:
        start_data: dict[str, Any] = {}
        if config.start_command:
            start_data["command"] = config.start_command
        if config.start_processes:
            start_data["processes"] = start_processes_to_yaml(config.start_processes)
        if scheduled:
            start_data["mode"] = config.run_mode
            if config.cron:
                start_data["cron"] = config.cron
        data["start"] = start_data
    network: dict[str, Any] = {}
    if config.port is not None:
        network["port"] = config.port
    if config.subdomain:
        network["subdomain"] = normalize_subdomain(config.subdomain)
    if network:
        data["network"] = network
    data["env_file"] = config.env_file or ".env"
    if config.settings_files:
        data["settings_files"] = list(config.settings_files)
    if config.storage_paths:
        data["storage"] = {"paths": list(config.storage_paths)}
    if config.tool_packages or config.system_tools:
        data["tools"] = tools_to_yaml(config.tool_packages, config.system_tools)
    snapshot_data: dict[str, Any] = {}
    if config.snapshot_include_venv is not None:
        snapshot_data["include_venv"] = config.snapshot_include_venv
    if config.snapshot_predeploy_include_venv is not None:
        snapshot_data["pre_deploy_include_venv"] = config.snapshot_predeploy_include_venv
    if snapshot_data:
        data["snapshots"] = snapshot_data
    return data
