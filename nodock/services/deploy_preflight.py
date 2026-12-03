from __future__ import annotations

import json
import os
import re
import shlex
import shutil
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nodock.config import app_host_reachable, apps_bind_host
from nodock.models import NodeVersion, PythonVersion
from nodock.services.app_config import AppConfig
from nodock.services.jobs import redact_text
from nodock.services.node_runtimes import fetch_available_node_versions, normalize_node_version
from nodock.services.runtime_pool import select_installed, version_key
from nodock.services.runtimes import fetch_available_versions
from nodock.services.lifecycle import python_default_install
from nodock.services.persistence import normalize_persistent_path
from nodock.services.run_mode import run_mode_problem
from nodock.services.tool_config import SystemTool


@dataclass(frozen=True)
class PreflightIssue:
    severity: str
    target: str
    message: str


@dataclass(frozen=True)
class DeployPreflight:
    errors: tuple[PreflightIssue, ...] = ()
    warnings: tuple[PreflightIssue, ...] = ()
    # Not problems: things the deploy will do on its own (S10 runtime install).
    infos: tuple[PreflightIssue, ...] = ()

    def adding(self, issue: PreflightIssue | None) -> DeployPreflight:
        if issue is None:
            return self
        if issue.severity == "error":
            return replace(self, errors=(*self.errors, issue))
        if issue.severity == "warning":
            return replace(self, warnings=(*self.warnings, issue))
        return replace(self, infos=(*self.infos, issue))

    @property
    def blocking(self) -> bool:
        return bool(self.errors)


@dataclass(frozen=True)
class _CommandCheck:
    label: str
    command: str


@dataclass(frozen=True)
class _PackageJson:
    path: str
    scripts: dict[str, str]


_SHELL_SUPERVISOR_RE = re.compile(r"(^|\s)(concurrently|npm-run-all|pm2|foreman|honcho)(\s|$)")
_SHELL_CONTROL_RE = re.compile(r"(^|\s)(&&|\|\||\||;|&)(\s|$)")
_VITE_COMMAND_RE = re.compile(r"(^|\s)(vite|vite\.js)(\s|$)")
_NODE_PACKAGE_PATHS = (
    "package.json",
    "client/package.json",
    "server/package.json",
    "api/package.json",
    "backend/package.json",
    "frontend/package.json",
    "web/package.json",
)
START_COMMAND_MISSING = "Commande de demarrage introuvable : indique comment lancer ton app."
_STATIC_INDEX_PATHS = ("index.html", "public/index.html", "dist/index.html", "build/index.html")
_PYTHON_ENTRYPOINTS = (
    "main.py",
    "app.py",
    "server.py",
    "run.py",
    "app/main.py",
    "app/app.py",
    "app/server.py",
    "src/main.py",
    "src/app.py",
)


def run_deploy_preflight(
    *,
    config: AppConfig,
    root: Path,
    current: Path,
    commands: list[dict[str, str]],
) -> DeployPreflight:
    """Check the frozen plan checkout (`current`) before anything touches the running app."""
    checker = _PreflightChecker(config=config, root=root, current=current)
    checker.run([_CommandCheck(label=item["label"], command=item.get("command") or "") for item in commands])
    return DeployPreflight(errors=tuple(checker.errors), warnings=tuple(checker.warnings))


RUNTIME_LABELS = {"python": "Python", "node": "Node"}
RUNTIMES_PAGE = "Versions Python et Node"


def runtime_kind(runtime_type: str | None) -> str | None:
    """Managed runtime a deploy needs: static sites are served by Python."""
    if runtime_type in {"python", "static"}:
        return "python"
    if runtime_type == "node":
        return "node"
    return None


def requested_runtime_version(version: str | None) -> str | None:
    clean = (version or "").strip()
    return None if clean.lower() in {"", "auto"} else clean


def recommended_python_version(versions: list[str]) -> str | None:
    """Highest version whose patch is >= 1 (a x.y.0 is often too fresh for packages), else the highest."""
    ordered = sorted(set(versions), key=version_key, reverse=True)
    return next((version for version in ordered if version_key(version)[2] >= 1), ordered[0] if ordered else None)


def recommended_node_version(versions: list[str]) -> str | None:
    """Highest LTS: fetch_available_node_versions lists LTS releases first, newest first."""
    return versions[0] if versions else None


async def recommended_runtime_version(kind: str) -> str:
    """Version installed automatically when the app needs `kind` and none is installed (S10)."""
    if kind == "node":
        version = recommended_node_version(await fetch_available_node_versions())
    else:
        version = recommended_python_version(await fetch_available_versions())
    if not version:
        raise RuntimeError(f"Aucune version {RUNTIME_LABELS[kind]} disponible au telechargement.")
    return version


async def installed_runtime_binary(db: AsyncSession, kind: str, version: str | None) -> str | None:
    """Binary of the installed runtime a deploy would use, or None (nothing installed or files gone)."""
    requested = requested_runtime_version(version)
    if kind == "node":
        row = await select_installed(db, NodeVersion, normalize_node_version(requested), source="nodock")
    else:
        row = await select_installed(db, PythonVersion, requested)
    if row is None:
        return None
    binary = Path(row.binary_path)
    return str(binary) if binary.is_file() and os.access(binary, os.X_OK) else None


def missing_runtime_message(kind: str, version: str) -> str:
    label = RUNTIME_LABELS[kind]
    return f"{label} {version} n'est pas installe : installe cette version dans {RUNTIMES_PAGE} ou choisis Auto."


async def runtime_preflight(
    session_factory: async_sessionmaker[AsyncSession], runtime_type: str | None, version: str | None,
) -> PreflightIssue | None:
    """Runtime check of the recap: an explicit missing version is an error, a missing "auto" one is info."""
    kind = runtime_kind(runtime_type)
    if kind is None:
        return None
    label = RUNTIME_LABELS[kind]
    target = f"Runtime {label}"
    requested = requested_runtime_version(version)
    try:
        async with session_factory() as db:
            if await installed_runtime_binary(db, kind, version):
                return None
    except ValueError as exc:
        return PreflightIssue("error", target, str(exc))
    if requested:
        return PreflightIssue("error", target, missing_runtime_message(kind, requested))
    try:
        recommended = await recommended_runtime_version(kind)
    except (RuntimeError, OSError, ValueError) as exc:
        return PreflightIssue(
            "warning", target,
            f"Aucune version {label} installee : le deploy en installera une, mais la liste des versions "
            f"est illisible pour l'instant ({redact_text(str(exc))}).",
        )
    return PreflightIssue("info", target, f"{label} {recommended} sera installe automatiquement (aucune version {label} installee).")


class _PreflightChecker:
    def __init__(self, *, config: AppConfig, root: Path, current: Path) -> None:
        self.config = config
        self.root = root
        self.current = current
        self.errors: list[PreflightIssue] = []
        self.warnings: list[PreflightIssue] = []

    def run(self, commands: list[_CommandCheck]) -> None:
        self._check_runtime()
        self._check_storage_paths()
        self._check_system_tools()
        for command in commands:
            self._check_command(command)

    def error(self, target: str, message: str) -> None:
        self.errors.append(PreflightIssue(severity="error", target=target, message=message))

    def warn(self, target: str, message: str) -> None:
        self.warnings.append(PreflightIssue(severity="warning", target=target, message=message))

    def _check_runtime(self) -> None:
        runtime_type = self.config.runtime_type
        run_mode_error = run_mode_problem(self.config.run_mode, self.config.cron, runtime_type)
        if run_mode_error:
            self.error("Type d'execution", run_mode_error)
        if runtime_type == "python" and not self.config.install_command:
            install = python_default_install(self.current)
            if install.error:
                self.error("install", install.error)
            if install.warning:
                self.warn("install", install.warning)
        if runtime_type == "node":
            package_manager = self.config.package_manager or "npm"
            if package_manager != "npm" and not self.config.install_command and shutil.which(package_manager) is None:
                self.error("Runtime Node", f"Package manager introuvable sur le serveur: {package_manager}.")
        if runtime_type == "static" and not self._path_exists_anywhere(_STATIC_INDEX_PATHS):
            self.warn("Static", "Aucun index.html detecte dans les emplacements statiques connus.")

    def _check_storage_paths(self) -> None:
        for rel_path in self.config.settings_files:
            try:
                clean = normalize_persistent_path(rel_path)
            except ValueError as exc:
                self.error("settings_files", f"{rel_path}: {exc}")
                continue
            if clean.endswith("/"):
                self.error("settings_files", f"{clean}: doit pointer vers un fichier relatif.")
            current_path = self.current / clean
            if current_path.exists() and current_path.is_dir():
                self.error("settings_files", f"{clean}: pointe vers un dossier : conserve-le comme dossier.")
            elif not current_path.exists() and PurePosixPath(clean).suffix == "":
                self.warn(
                    "settings_files",
                    f"{clean}: chemin absent sans extension. NoDock le traitera comme dossier si l'app le cree.",
                )

        for rel_path in self.config.storage_paths:
            try:
                clean = normalize_persistent_path(rel_path)
            except ValueError as exc:
                self.error("storage.paths", f"{rel_path}: {exc}")
                continue
            current_path = self.current / clean
            data_path = self.root / "data" / clean
            if not current_path.exists() and not data_path.exists():
                if PurePosixPath(clean).suffix:
                    self.warn("storage.paths", f"{clean}: fichier absent, le lien sera cree au premier usage.")
                else:
                    self.warn("storage.paths", f"{clean}: dossier absent, NoDock va l'initialiser dans data/.")

    def _check_system_tools(self) -> None:
        for tool in self.config.system_tools:
            self._check_system_tool(tool)

    def _check_system_tool(self, tool: SystemTool) -> None:
        if tool.path:
            raw_path = Path(tool.path).expanduser()
            if not raw_path.is_absolute():
                self.error("tools.system", f"{tool.name}: utilise un chemin absolu pour l'outil systeme.")
                return
            target = raw_path.resolve()
        else:
            command = tool.command or tool.name
            resolved = shutil.which(command)
            if not resolved:
                self.error("tools.system", f"{tool.name}: commande introuvable dans le PATH serveur: {command}.")
                return
            target = Path(resolved).resolve()

        if not target.exists():
            self.error("tools.system", f"{tool.name}: chemin introuvable: {target}.")
        elif not target.is_file():
            self.error("tools.system", f"{tool.name}: {target} n'est pas un fichier executable.")
        elif os.name != "nt" and not os.access(target, os.X_OK):
            self.error("tools.system", f"{tool.name}: {target} n'est pas executable.")

    def _check_command(self, command: _CommandCheck) -> None:
        value = command.command.strip()
        if command.label == "start" and not value:
            self.error("start", START_COMMAND_MISSING)
            return
        if not value:
            return

        if _SHELL_SUPERVISOR_RE.search(value) or _SHELL_CONTROL_RE.search(value):
            self.warn(
                command.label,
                "Commande composee detectee. Pour plusieurs services long-running, prefere start.processes.",
            )

        parts = _split_command(value)
        if not parts:
            self.warn(command.label, "Commande non analysable avant execution.")
            return
        parts = _drop_env_assignments(parts)
        if not parts:
            self.warn(command.label, "Commande composee uniquement d'assignations d'environnement.")
            return

        if self.config.runtime_type == "node":
            self._check_node_command(command.label, parts, value)
        elif self.config.runtime_type == "python":
            self._check_python_command(command.label, parts)
        elif self.config.runtime_type == "static" and command.label == "start":
            if "http.server" not in value and "serve" not in parts[0]:
                self.warn(
                    "start", f"Commande static non standard. Verifie qu'elle sert bien {apps_bind_host()} sur PORT."
                )

    def _check_node_command(self, label: str, parts: list[str], raw: str) -> None:
        node_script = _node_script_from_parts(parts)
        if node_script:
            package = self._package_json(node_script.package_dir)
            if package is None:
                self.error(label, f"package.json introuvable pour la commande {raw!r}.")
                return
            if node_script.script not in package.scripts:
                self.error(label, f"Script npm absent dans {package.path}: {node_script.script}.")
                return
            script_command = package.scripts.get(node_script.script, "")
            if label == "start" and _looks_like_vite_command(script_command):
                visible_command = f"{script_command} {raw}"
                if not _has_cli_value(visible_command, {"--port"}, {"$PORT", "${PORT}"}):
                    self.warn(
                        label,
                        f"Le script {node_script.script} lance Vite sans port NoDock explicite. "
                        f"Passe -- --host {apps_bind_host()} --port $PORT sur le process public.",
                    )
                if not _has_reachable_host(visible_command):
                    self.warn(
                        label,
                        f"Le script {node_script.script} lance Vite sans host explicite joignable par NoDock. "
                        f"Passe -- --host {apps_bind_host()} --port $PORT sur le process public.",
                    )
            return

        if parts[0] == "node" and len(parts) >= 2:
            script_path = parts[1]
            if not script_path.startswith("-") and not self._path_exists(script_path):
                self.error(label, f"Fichier Node introuvable: {script_path}.")

    def _check_python_command(self, label: str, parts: list[str]) -> None:
        target = _uvicorn_target(parts)
        if target:
            module = target.split(":", 1)[0]
            if not self._python_module_exists(module):
                self.error(label, f"Module ASGI introuvable pour uvicorn: {module}.")
            return
        if parts[0] in {"python", "python3"} and len(parts) >= 2 and parts[1] != "-m":
            script_path = parts[1]
            if script_path.endswith(".py") and not self._path_exists(script_path):
                self.error(label, f"Fichier Python introuvable: {script_path}.")

    def _package_json(self, package_dir: str) -> _PackageJson | None:
        clean_dir = package_dir.strip().replace("\\", "/").strip("/")
        if clean_dir == ".":
            clean_dir = ""
        rel_path = f"{clean_dir}/package.json" if clean_dir else "package.json"
        text = self._read_text(rel_path)
        if text is None:
            return None
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            self.error("package.json", f"{rel_path}: JSON invalide.")
            return None
        scripts = data.get("scripts") if isinstance(data, dict) else None
        return _PackageJson(
            path=rel_path,
            scripts={str(key): str(value) for key, value in scripts.items()} if isinstance(scripts, dict) else {},
        )

    def _python_module_exists(self, module: str) -> bool:
        rel = "/".join(module.split("."))
        return self._path_exists(f"{rel}.py") or self._path_exists(f"{rel}/__init__.py")

    def _path_exists_anywhere(self, paths: tuple[str, ...]) -> bool:
        return any(self._path_exists(path) for path in paths)

    def _path_exists(self, rel_path: str) -> bool:
        clean = rel_path.strip().replace("\\", "/").lstrip("/")
        return bool(clean) and (self.current / clean).exists()

    def _read_text(self, rel_path: str) -> str | None:
        clean = rel_path.strip().replace("\\", "/").lstrip("/")
        path = self.current / clean
        if not clean or not path.is_file():
            return None
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None


@dataclass(frozen=True)
class _NodeScript:
    package_dir: str
    script: str


def _split_command(value: str) -> list[str] | None:
    try:
        return shlex.split(value)
    except ValueError:
        return None


def _drop_env_assignments(parts: list[str]) -> list[str]:
    next_parts = list(parts)
    while next_parts and _is_env_assignment(next_parts[0]):
        next_parts.pop(0)
    return next_parts


def _is_env_assignment(value: str) -> bool:
    key, separator, _ = value.partition("=")
    return bool(separator) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) is not None


def _node_script_from_parts(parts: list[str]) -> _NodeScript | None:
    if not parts:
        return None
    command = Path(parts[0]).name
    if command not in {"npm", "pnpm", "yarn", "bun"}:
        return None
    package_dir = "."

    index = 1
    while index < len(parts):
        part = parts[index]
        if command == "npm" and part == "--prefix" and index + 1 < len(parts):
            package_dir = parts[index + 1]
            index += 2
            continue
        if command == "pnpm" and part in {"--dir", "-C"} and index + 1 < len(parts):
            package_dir = parts[index + 1]
            index += 2
            continue
        if command == "yarn" and part == "--cwd" and index + 1 < len(parts):
            package_dir = parts[index + 1]
            index += 2
            continue
        if part in {"run", "run-script"} and index + 1 < len(parts):
            return _NodeScript(package_dir=package_dir, script=parts[index + 1])
        if command == "npm" and part == "start":
            return _NodeScript(package_dir=package_dir, script="start")
        if command in {"pnpm", "yarn"} and not part.startswith("-"):
            return _NodeScript(package_dir=package_dir, script=part)
        if command == "bun" and part == "run" and index + 1 < len(parts):
            return _NodeScript(package_dir=package_dir, script=parts[index + 1])
        index += 1
    return None


def _looks_like_vite_command(command: str) -> bool:
    return _VITE_COMMAND_RE.search(command) is not None


def _has_cli_value(command: str, option_names: set[str], accepted_values: set[str]) -> bool:
    parts = _split_command(command) or []
    for index, part in enumerate(parts):
        for option in option_names:
            if part == option and index + 1 < len(parts) and parts[index + 1] in accepted_values:
                return True
            prefix = f"{option}="
            if part.startswith(prefix) and part[len(prefix) :] in accepted_values:
                return True
    return False


def _has_reachable_host(command: str) -> bool:
    """An explicit --host on which NoDock reaches the app: every interface, or 127.0.0.1 behind Caddy."""
    parts = _split_command(command) or []
    for index, part in enumerate(parts):
        if part == "--host":
            if index + 1 >= len(parts):
                return True
            return app_host_reachable(parts[index + 1])
        if part.startswith("--host="):
            return app_host_reachable(part.split("=", 1)[1])
    return False


def _uvicorn_target(parts: list[str]) -> str | None:
    index = _uvicorn_index(parts)
    if index is None:
        return None
    target_index = _first_non_option_index(parts, index + 1)
    return parts[target_index] if target_index is not None else None


def _uvicorn_index(parts: list[str]) -> int | None:
    for index, part in enumerate(parts):
        if Path(part).name == "uvicorn":
            return index
    if len(parts) >= 3 and Path(parts[0]).name in {"python", "python3"} and parts[1:3] == ["-m", "uvicorn"]:
        return 2
    return None


def _first_non_option_index(parts: list[str], start: int) -> int | None:
    options_with_value = {
        "--host",
        "--port",
        "--uds",
        "--fd",
        "--loop",
        "--http",
        "--ws",
        "--ws-max-size",
        "--ws-max-queue",
        "--ws-ping-interval",
        "--ws-ping-timeout",
        "--lifespan",
        "--interface",
        "--env-file",
        "--log-config",
        "--log-level",
        "--workers",
        "--root-path",
        "--app-dir",
    }
    index = start
    while index < len(parts):
        part = parts[index]
        if part == "--":
            return None
        if part.startswith("-"):
            index += 2 if part in options_with_value and index + 1 < len(parts) else 1
            continue
        return index
    return None
