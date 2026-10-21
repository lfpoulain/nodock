"""The single parser of the ``nodock.yml`` schema.

The same reader is used for the repository model (``NodockConfig``) and for the
prepared configuration of an app (``AppConfig`` in ``app_config``), so both accept
the same aliases, apply the same validation and report the same warnings.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from nodock.services.config_yaml import TextFloat, load_yaml, scalar_text
from nodock.services.instance_config import normalize_subdomain
from nodock.services.node_runtimes import normalize_node_version
from nodock.services.persistence import merge_persistent_paths, normalize_env_file, normalize_persistent_path
from nodock.services.run_mode import CRON, RUN_MODES, CronError, normalize_run_mode, validate_cron
from nodock.services.start_processes import StartProcess, parse_start_processes
from nodock.services.tool_config import TOOLS_SECTION_KEYS, SystemTool, ToolPackage, parse_tools_section

CONFIG_FILENAMES = ("nodock.yml", "nodock.yaml", ".nodock.yml", ".nodock.yaml")
RUNTIME_TYPES = ("auto", "python", "node", "static")
PACKAGE_MANAGERS = ("pip", "uv", "poetry", "npm", "pnpm", "yarn", "bun")

# Known keys of each mapping section. Anything else is reported as a warning.
SECTION_KEYS: dict[str, tuple[str, ...]] = {
    "source": ("type", "url", "branch"),
    "git": ("branch",),
    "runtime": ("type", "version", "package_manager"),
    "install": ("command",),
    "build": ("command",),
    "migrate": ("command",),
    "start": ("command", "processes", "mode", "cron"),
    "network": ("port", "subdomain"),
    "storage": ("paths",),
    "persistence": ("paths",),
    "tools": TOOLS_SECTION_KEYS,
    "snapshots": ("include_venv", "copy_venv", "pre_deploy_include_venv", "predeploy_include_venv"),
}
FLAT_KEYS = (
    "name",
    "display_name",
    "env_file",
    "settings_files",
    "branch",
    "runtime_version",
    "package_manager",
    "install_command",
    "build_command",
    "migrate_command",
    "start_command",
    "start_processes",
    "port",
    "persistent_paths",
)
# Sections described by the historical spec that NoDock does not implement.
UNSUPPORTED_KEYS = ("healthcheck", "hooks", "secrets", "expose", "domains", "cron", "workers")


class NodockConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ConfigDocument:
    """Canonical fields present in a ``nodock.yml`` (absent ones are omitted) and parser warnings."""

    fields: dict[str, Any]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class NodockConfig:
    path: Path
    display_name: str | None = None
    runtime_type: str | None = None
    runtime_version: str | None = None
    package_manager: str | None = None
    install_command: str | None = None
    build_command: str | None = None
    migrate_command: str | None = None
    start_command: str | None = None
    start_processes: tuple[StartProcess, ...] = ()
    run_mode: str | None = None
    cron: str | None = None
    source_branch: str | None = None
    port: int | None = None
    subdomain: str | None = None
    env_file: str | None = None
    settings_files: tuple[str, ...] = ()
    storage_paths: tuple[str, ...] = ()
    tool_packages: tuple[ToolPackage, ...] = ()
    system_tools: tuple[SystemTool, ...] = ()
    snapshot_include_venv: bool | None = None
    snapshot_predeploy_include_venv: bool | None = None
    warnings: tuple[str, ...] = field(default=(), compare=False)

    @property
    def persistent_paths(self) -> tuple[str, ...]:
        return merge_persistent_paths(self.settings_files, self.storage_paths)

    def detection_overrides(self) -> dict[str, str | int | None]:
        return {
            "runtime_type": None if self.runtime_type == "auto" else self.runtime_type,
            "runtime_version": self.runtime_version,
            "package_manager": self.package_manager,
            "install_command": self.install_command,
            "build_command": self.build_command,
            "migrate_command": self.migrate_command,
            "start_command": self.start_command,
            "run_mode": self.run_mode,
            "cron": self.cron,
            "source_branch": self.source_branch,
            "port": self.port,
            "subdomain": self.subdomain,
        }


_NODOCK_CONFIG_FIELDS = tuple(
    name for name in NodockConfig.__dataclass_fields__ if name not in {"path", "warnings"}
)


def find_nodock_config(project_dir: Path) -> Path | None:
    for filename in CONFIG_FILENAMES:
        path = project_dir / filename
        if path.is_file():
            return path
    return None


def read_nodock_config(project_dir: Path) -> NodockConfig | None:
    path = find_nodock_config(project_dir)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise NodockConfigError(f"{path.name}: lecture impossible: {exc}") from exc
    return parse_nodock_config_text(path, text)


def parse_nodock_config_text(path: Path, text: str) -> NodockConfig:
    document = parse_config_document(path, text)
    values = {name: value for name, value in document.fields.items() if name in _NODOCK_CONFIG_FIELDS}
    return NodockConfig(path=path, warnings=document.warnings, **values)


def parse_config_document(path: Path, text: str) -> ConfigDocument:
    try:
        data = load_yaml(text)
    except yaml.YAMLError as exc:
        raise NodockConfigError(f"{path.name}: YAML invalide: {exc}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise NodockConfigError(f"{path.name}: la racine doit etre un objet YAML.")
    if data.get("env") is not None:
        raise NodockConfigError(
            f"{path.name}: env: les valeurs applicatives ne sont plus stockees dans nodock.yml "
            "(env n'est plus supporte). Utilise env_file et le .env local."
        )
    reader = _Reader(path, data)
    try:
        fields = reader.read()
    except NodockConfigError:
        raise
    except ValueError as exc:
        raise NodockConfigError(f"{path.name}: {exc}") from exc
    return ConfigDocument(fields={key: value for key, value in fields.items() if value not in (None, ())},
                          warnings=tuple(reader.warnings))


class _Reader:
    def __init__(self, path: Path, data: dict[str, Any]) -> None:
        self.path = path
        self.data = data
        self.warnings: list[str] = []

    def read(self) -> dict[str, Any]:
        data = self.data
        self._report_unknown_keys()
        source = self._section("source")
        git = self._section("git")
        runtime_value = data.get("runtime")
        runtime = self._section("runtime") if isinstance(runtime_value, dict) or runtime_value is None else {}
        network = self._section("network")
        snapshots = self._section("snapshots")
        storage = self._section("storage")
        persistence = self._section("persistence")
        start = data.get("start")

        runtime_type = self._pick(
            "runtime.type",
            _text(runtime, "type"),
            ("runtime", None if isinstance(runtime_value, dict) else scalar_text(runtime_value)),
        )
        runtime_type = self._choice("runtime.type", runtime_type, RUNTIME_TYPES)
        runtime_version = self._pick(
            "runtime.version", self._version(runtime, "version"), ("runtime_version", self._version(data, "runtime_version"))
        )
        if runtime_type == "node":
            runtime_version = normalize_node_version(runtime_version)
        package_manager = self._pick(
            "runtime.package_manager", _text(runtime, "package_manager"), ("package_manager", _text(data, "package_manager"))
        )
        processes_value = self._pick(
            "start.processes",
            start.get("processes") if isinstance(start, dict) else None,
            ("start_processes", data.get("start_processes")),
        )
        try:
            start_processes = parse_start_processes(processes_value)
        except ValueError as exc:
            raise NodockConfigError(f"{self.path.name}: {exc}") from exc
        run_mode, cron = self._run_mode(start)
        try:
            tool_packages, system_tools = parse_tools_section(data.get("tools"))
        except ValueError as exc:
            raise NodockConfigError(f"{self.path.name}: tools invalide: {exc}") from exc
        storage_value = self._pick(
            "storage.paths",
            storage.get("paths"),
            ("persistence.paths", persistence.get("paths")),
            ("persistent_paths", data.get("persistent_paths")),
        )
        return {
            "name": _text(data, "name"),
            "display_name": _text(data, "display_name"),
            "source_type": _text(source, "type"),
            "source_url": _text(source, "url"),
            "source_branch": self._pick(
                "source.branch", _text(source, "branch"), ("git.branch", _text(git, "branch")), ("branch", _text(data, "branch"))
            ),
            "runtime_type": runtime_type,
            "runtime_version": runtime_version,
            "package_manager": self._choice("runtime.package_manager", package_manager, PACKAGE_MANAGERS),
            "install_command": self._command("install"),
            "build_command": self._command("build"),
            "migrate_command": self._command("migrate"),
            "start_command": self._command("start"),
            "start_processes": start_processes,
            "run_mode": run_mode,
            "cron": cron,
            "port": self._pick("network.port", self._port(network.get("port")), ("port", self._port(data.get("port")))),
            "subdomain": normalize_subdomain(_text(network, "subdomain")),
            "env_file": self._env_file(data.get("env_file")),
            "settings_files": self._paths(data.get("settings_files"), "settings_files"),
            "storage_paths": self._paths(storage_value, "storage.paths"),
            "tool_packages": tool_packages,
            "system_tools": system_tools,
            "snapshot_include_venv": self._pick(
                "snapshots.include_venv",
                self._bool(snapshots, "include_venv"),
                ("snapshots.copy_venv", self._bool(snapshots, "copy_venv")),
            ),
            "snapshot_predeploy_include_venv": self._pick(
                "snapshots.pre_deploy_include_venv",
                self._bool(snapshots, "pre_deploy_include_venv"),
                ("snapshots.predeploy_include_venv", self._bool(snapshots, "predeploy_include_venv")),
            ),
        }

    def _report_unknown_keys(self) -> None:
        for key in self.data:
            name = str(key)
            if name in SECTION_KEYS or name in FLAT_KEYS or name == "runtime":
                continue
            if name in UNSUPPORTED_KEYS:
                self.warnings.append(f"{name}: section non supportee par NoDock, ignoree.")
            else:
                self.warnings.append(f"{name}: cle inconnue, ignoree.")
        for section, allowed in SECTION_KEYS.items():
            value = self.data.get(section)
            if not isinstance(value, dict):
                continue
            for key in value:
                if str(key) not in allowed:
                    self.warnings.append(f"{section}.{key}: cle inconnue, ignoree.")

    def _section(self, key: str) -> dict[str, Any]:
        value = self.data.get(key)
        if value is None:
            return {}
        if not isinstance(value, dict):
            expected = ", ".join(SECTION_KEYS[key])
            raise NodockConfigError(f"{self.path.name}: {key} doit etre un objet ({expected}).")
        return value

    def _pick(self, canonical: str, value: Any, *aliases: tuple[str, Any]) -> Any:
        """Return the canonical value, else the first alias; report ignored or legacy aliases."""

        chosen = value
        chosen_name = canonical
        for alias, alias_value in aliases:
            if alias_value is None:
                continue
            if chosen is None:
                chosen, chosen_name = alias_value, alias
                self.warnings.append(f"{alias}: ancienne forme de {canonical}, enregistree sous {canonical}.")
            else:
                self.warnings.append(f"{alias}: ignore car {chosen_name} est deja defini.")
        return chosen

    def _choice(self, key: str, value: str | None, allowed: tuple[str, ...]) -> str | None:
        if value is None:
            return None
        clean = value.strip().lower()
        if clean not in allowed:
            raise NodockConfigError(f"{self.path.name}: {key} doit etre parmi: {', '.join(allowed)}.")
        return clean

    def _command(self, section_key: str) -> str | None:
        flat_key = f"{section_key}_command"
        value = self.data.get(section_key)
        if isinstance(value, dict):
            command = _text(value, "command")
        elif value is None or isinstance(value, str):
            command = scalar_text(value)
        else:
            raise NodockConfigError(f"{self.path.name}: {section_key} doit etre une commande ou un objet {{command}}.")
        return self._pick(f"{section_key}.command", command, (flat_key, _text(self.data, flat_key)))

    def _run_mode(self, start: Any) -> tuple[str | None, str | None]:
        """`start.mode` and `start.cron`. A bad value is reported and ignored, never a parse error."""
        if not isinstance(start, dict):
            return None, None
        raw_mode = scalar_text(start.get("mode"))
        raw_cron = scalar_text(start.get("cron"))
        mode = None
        if raw_mode is not None:
            mode = normalize_run_mode(raw_mode)
            if mode is None:
                self.warnings.append(
                    f"start.mode: valeur inconnue '{raw_mode}' (attendu: {', '.join(RUN_MODES)}), ignoree."
                )
        if raw_cron is None:
            if mode == CRON:
                self.warnings.append("start.cron: obligatoire avec start.mode: cron (5 champs, entre guillemets).")
            return mode, None
        if mode != CRON:
            self.warnings.append("start.cron: ignore, il ne sert qu'avec start.mode: cron.")
            return mode, None
        try:
            return mode, validate_cron(raw_cron)
        except CronError as exc:
            self.warnings.append(f"start.cron: {exc} Planification ignoree.")
            return mode, None

    def _version(self, data: dict[str, Any], key: str) -> str | None:
        value = data.get(key)
        if isinstance(value, (dict, list)):
            raise NodockConfigError(f"{self.path.name}: {key}: version texte attendue, par exemple \"3.12\".")
        return scalar_text(value)

    def _port(self, value: Any) -> int | None:
        if value is None or isinstance(value, str) and value.strip().lower() in {"", "auto"}:
            return None
        if isinstance(value, bool) or isinstance(value, TextFloat):
            raise NodockConfigError(f"{self.path.name}: port: valeur numerique invalide.")
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise NodockConfigError(f"{self.path.name}: port: valeur numerique invalide.") from exc

    def _bool(self, data: dict[str, Any], key: str) -> bool | None:
        value = data.get(key)
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            return value
        clean = str(value).strip().lower()
        if clean in {"1", "true", "yes", "on"}:
            return True
        if clean in {"0", "false", "no", "off"}:
            return False
        raise NodockConfigError(f"{self.path.name}: snapshots.{key}: booleen invalide.")

    def _env_file(self, value: Any) -> str | None:
        clean = scalar_text(value)
        if clean is None:
            return None
        try:
            return normalize_env_file(clean)
        except ValueError as exc:
            raise NodockConfigError(f"{self.path.name}: env_file: {exc}") from exc

    def _paths(self, raw: Any, key: str) -> tuple[str, ...]:
        if raw is None:
            return ()
        raw_values = [raw] if isinstance(raw, str) else raw
        if not isinstance(raw_values, list):
            raise NodockConfigError(f"{self.path.name}: {key}: liste de chemins attendue.")
        paths: list[str] = []
        for value in raw_values:
            text = scalar_text(value)
            if text is None:
                continue
            try:
                paths.append(normalize_persistent_path(text))
            except ValueError as exc:
                raise NodockConfigError(f"{self.path.name}: {key}: chemin invalide: {value}.") from exc
        return merge_persistent_paths(tuple(paths))


def _text(data: dict[str, Any], key: str) -> str | None:
    return scalar_text(data.get(key))
