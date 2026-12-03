from __future__ import annotations

import shlex
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nodock.config import Settings
from nodock.services.app_config import AppConfig
from nodock.services.app_env import write_runtime_env_text
from nodock.services.aqua_tools import ensure_app_tools
from nodock.services.detection import static_command_with_python_binary
from nodock.services.env_vars import nodock_runtime_env, render_runtime_env_file
from nodock.services.jobs import append_log, run_command
from nodock.services.pm2 import ManagedProcess, app_env, start_process
from nodock.services.system_tools import ensure_system_tools
from nodock.services.node_environment import node_environment_env

if TYPE_CHECKING:
    from nodock.services.runtime_usage import RuntimeCoordinator

PYTHON_LOCK_FILES = ("uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock")


@dataclass(frozen=True)
class PythonInstall:
    """How NoDock installs a Python project without an explicit install command."""

    command: str = ""
    error: str | None = None
    warning: str | None = None


def node_install_command(package_manager: str | None) -> str:
    return {
        "pnpm": "pnpm install --frozen-lockfile",
        "yarn": "yarn install --frozen-lockfile",
        "bun": "bun install",
    }.get(package_manager or "npm", "npm install")


def default_install_command(config: AppConfig, current: Path) -> str:
    if config.install_command:
        return config.install_command
    if config.runtime_type == "node":
        if config.package_manager in (None, "npm") and (current / "package-lock.json").exists():
            return "npm ci"
        return node_install_command(config.package_manager)
    if config.runtime_type == "python":
        return python_default_install(current).command
    return ""


def python_default_install(current: Path) -> PythonInstall:
    """Install with the app venv pip: requirements.txt, else the pyproject.toml declarations.

    uv and Poetry are not run by NoDock (they would manage their own environment); their lock
    files are reported so the user can set an explicit install command instead.
    """
    if (current / "requirements.txt").is_file():
        return PythonInstall("pip install -r requirements.txt")
    pyproject = current / "pyproject.toml"
    if not pyproject.is_file():
        return PythonInstall()
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return PythonInstall(error=f"pyproject.toml illisible: {exc}")
    locks = [name for name in PYTHON_LOCK_FILES if (current / name).is_file()]
    warning = (
        f"{', '.join(locks)} non utilise: NoDock installe les dependances avec pip (versions non verrouillees). "
        "Renseigne une commande d'installation pour utiliser ce lock."
    ) if locks else None
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    poetry = tool.get("poetry") if isinstance(tool.get("poetry"), dict) else None
    if "build-system" in data and not (poetry is not None and poetry.get("package-mode") is False):
        return PythonInstall("pip install .", warning=warning)
    dependencies = project.get("dependencies") or []
    if not isinstance(dependencies, list) or not all(
        isinstance(item, str) and item.strip() and not item.strip().startswith("-") for item in dependencies
    ):
        return PythonInstall(error="pyproject.toml: [project].dependencies doit etre une liste de dependances.")
    if dependencies:
        return PythonInstall(shlex.join(["pip", "install", *(item.strip() for item in dependencies)]), warning=warning)
    poetry_dependencies = poetry.get("dependencies") if poetry is not None else None
    if isinstance(poetry_dependencies, dict) and any(name.lower() != "python" for name in poetry_dependencies):
        return PythonInstall(error=(
            "pyproject.toml gere par Poetry sans [project].dependencies: NoDock ne peut pas installer les "
            "dependances. Renseigne une commande d'installation (ex: pip install -r requirements.txt)."
        ))
    return PythonInstall(warning=warning)


async def run_lifecycle_command(
    label: str, command: str | None, cwd: Path, env: dict[str, str], log_path: Path
) -> None:
    if command:
        append_log(log_path, f"Execution {label}: {command}\n")
        # A login shell can overwrite the injected venv/aqua PATH via /etc/profile.
        await run_command(args=["bash", "-c", command], cwd=cwd, env=env, log_path=log_path, as_app=True)


async def prepare_runtime_env(
    settings: Settings,
    root: Path,
    config: AppConfig,
    values: dict[str, str],
    system_values: dict[str, str],
    venv_path: Path | None,
    log_path: Path,
) -> dict[str, str]:
    if config.port is None:
        raise RuntimeError("Port non attribue")
    env = app_env(values, config.port, venv_path, system_values)
    env = await ensure_app_tools(
        settings=settings, root=root, packages=config.tool_packages, env=env, log_path=log_path
    )
    env = ensure_system_tools(root=root, tools=config.system_tools, env=env, log_path=log_path)
    # Keep the selected interpreter first, even when aqua provides another Node.
    return node_environment_env(root, env) if config.runtime_type == "node" else env


def managed_start_processes(config: AppConfig) -> tuple[ManagedProcess, ...]:
    return tuple(
        ManagedProcess(label=process.name, command=process.command)
        for process in config.start_processes
        if process.command.strip()
    )


@dataclass(frozen=True)
class SelectedRuntime:
    """The interpreter selected for an activation (a deploy or a restore)."""

    python_binary: str | None  # Python and static apps
    version: str | None  # runtime version exposed to the app; for Node, the exact installed one


async def select_runtime(
    coordinator: RuntimeCoordinator,
    session_factory: async_sessionmaker[AsyncSession],
    root: Path,
    config: AppConfig,
    log_path: Path,
    *,
    exact_version: str | None = None,
) -> SelectedRuntime:
    """Select the runtime of `config` for the app and write its selection file.

    `exact_version` (restore) is the interpreter a snapshot ran with: it is used while still installed, else
    the configured choice applies.
    """
    runtime_type = config.runtime_type
    if runtime_type == "node":
        binary = await _select_binary(coordinator.select_node, session_factory, root, config, exact_version, log_path)
        return SelectedRuntime(None, Path(binary).parent.parent.name)
    if runtime_type in {"python", "static"}:
        binary = await _select_binary(coordinator.select, session_factory, root, config, exact_version, log_path)
        return SelectedRuntime(binary, config.runtime_version)
    raise RuntimeError(f"Runtime non supporte: {runtime_type}")


async def _select_binary(select_binary, session_factory, root: Path, config: AppConfig, exact: str | None,
                         log_path: Path) -> str:
    configured = config.runtime_version
    async with session_factory() as db:
        if exact and exact != configured:
            try:
                return await select_binary(db, root, exact)
            except (RuntimeError, ValueError) as exc:
                append_log(log_path, f"Runtime {exact} du snapshot indisponible ({exc}). Utilisation de {configured or 'Auto'}.\n")
        return await select_binary(db, root, configured)


async def prepare_release_env(
    settings: Settings,
    root: Path,
    config: AppConfig,
    values: dict[str, str],
    runtime_version: str | None,
    venv_path: Path | None,
    log_path: Path,
) -> dict[str, str]:
    """Write the runtime env file of current/, then return the environment its commands and processes run in."""
    if config.port is None:
        raise RuntimeError("Port non attribue")
    current = root / "current"
    system_values = nodock_runtime_env(
        app_name=config.name, root=root, current=current, logs=root / "logs", port=config.port,
        runtime_type=config.runtime_type, runtime_version=runtime_version,
    )
    write_runtime_env_text(current, config, render_runtime_env_file(values, config.port, system_values))
    return await prepare_runtime_env(settings, root, config, values, system_values, venv_path, log_path)


async def start_release_processes(
    settings: Settings,
    root: Path,
    config: AppConfig,
    env: dict[str, str],
    log_path: Path,
    *,
    python_binary: str | None = None,
) -> str:
    """Start the app's PM2 processes from current/ and return the main process name."""
    command = config.start_command or ""
    if config.runtime_type == "static":
        assert python_binary is not None
        command = static_command_with_python_binary(
            command, python_binary, denied_paths=(config.env_file, *config.settings_files)
        )
    return await start_process(
        settings=settings,
        app_name=config.name,
        cwd=root / "current",
        command=command.replace("${PORT}", "$PORT"),
        env=env,
        log_path=log_path,
        processes=managed_start_processes(config),
        run_mode=config.run_mode,
        cron=config.cron,
    )
