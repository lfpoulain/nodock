from __future__ import annotations

import json
import re
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol, TypeVar

from nodock.config import apps_bind_host
from nodock.services.nodock_config import CONFIG_FILENAMES, NodockConfig, parse_nodock_config_text

# Where each detected value comes from (shown by the new-app page).
SOURCE_REPO_CONFIG = "nodock.yml"
SOURCE_DETECTION = "detection"
SOURCE_DEFAULT = "default"
SOURCE_SELECTION = "selection"

RESULT_KEYS = (
    "runtime_type",
    "runtime_version",
    "package_manager",
    "install_command",
    "build_command",
    "migrate_command",
    "start_command",
    "run_mode",
    "cron",
    "source_branch",
    "port",
    "subdomain",
)

PYTHON_ENTRYPOINTS = (
    "main.py",
    "app.py",
    "bot.py",
    "server.py",
    "run.py",
    "app/main.py",
    "app/app.py",
    "app/server.py",
    "src/main.py",
    "src/app.py",
)
STATIC_INDEX_PATHS = ("index.html", "public/index.html", "dist/index.html", "build/index.html")
NODE_LOCKFILES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock")
PYTHON_MARKERS = ("pyproject.toml", "requirements.txt", "uv.lock", "poetry.lock", "Pipfile")
# Every file the detector may look at: remote probes read exactly these paths.
RUNTIME_MARKER_PATHS = (
    *CONFIG_FILENAMES,
    "package.json",
    *NODE_LOCKFILES,
    *PYTHON_MARKERS,
    *PYTHON_ENTRYPOINTS,
    *STATIC_INDEX_PATHS,
)

PACKAGE_MANAGERS_BY_RUNTIME = {
    "python": {"pip", "uv", "poetry"},
    "node": {"npm", "pnpm", "yarn", "bun"},
    "static": set(),
}
MAX_READ_BYTES = 256 * 1024
NOT_A_SCRIPT = {"setup.py", "conftest.py", "manage.py", "__init__.py"}
ASGI_RE = re.compile(
    r"^[ \t]*(\w+)[ \t]*(?::[^=\n]+)?=[ \t]*(?:\w+\.)*(?:FastAPI|Starlette|Quart|Litestar)[ \t]*\(", re.MULTILINE
)
ASGI_ANY_RE = re.compile(r"\b(?:FastAPI|Starlette|Quart|Litestar)[ \t]*\(")
FLASK_RE = re.compile(r"^[ \t]*(\w+)[ \t]*(?::[^=\n]+)?=[ \t]*(?:\w+\.)*Flask[ \t]*\(", re.MULTILINE)
FLASK_ANY_RE = re.compile(r"\bFlask[ \t]*\(|\bdef[ \t]+(?:create|make)_app[ \t]*\(")
DEV_SERVER_RE = re.compile(
    r"(?:^|[\s&;|])(?:vite(?:\s+(?:dev|serve))?(?=\s+-|\s*$|\s*[&;|])"
    r"|react-scripts\s+start|webpack\s+serve|webpack-dev-server|ng\s+serve|next\s+dev|nuxi?\s+dev|astro\s+dev)"
)
VITE_RE = re.compile(r"(?:^|[\s&;|])vite(?:\s|$)")
# A script is suggested as a `once` run only when nothing in it (or in its requirements) points to a server,
# a bot or a loop that never ends: those must stay services.
SERVER_MARKER_RE = re.compile(
    r"(?-i:\bPORT\b)|\b(?:flask|fastapi|uvicorn|gunicorn|django|starlette|aiohttp|tornado|sanic|bottle|streamlit|gradio|"
    r"dash|cherrypy|falcon|quart|litestar|hypercorn|waitress|websockets)\b|http\.server|socketserver|serve_forever",
    re.IGNORECASE,
)
LONG_RUNNING_MARKER_RE = re.compile(
    r"while\s+(?:True|1)\s*:|run_forever|(?<!subprocess)(?<!asyncio)\.run\(|run_polling|infinity_polling|\.polling\(|run_pending|"
    r"\b(?:discord|telegram|telebot|slack_bolt|apscheduler|schedule|celery|pika|paho)\b",
    re.IGNORECASE,
)
LONG_RUNNING_FILE_STEMS = frozenset({"bot", "worker", "daemon", "server", "service", "listener", "consumer"})


class FileReader(Protocol):
    """Read access to a repository, whether it is a local checkout or a remote probe."""

    def exists(self, path: str) -> bool: ...

    def read_text(self, path: str) -> str: ...

    def root_files(self, suffix: str) -> list[str]: ...


class DirectoryReader:
    def __init__(self, project_dir: Path) -> None:
        self.root = Path(project_dir)
        self._resolved = self.root.resolve()

    def _file(self, path: str) -> Path | None:
        candidate = self.root / path
        try:
            if candidate.is_symlink() or not candidate.is_file():
                return None
            if not candidate.resolve().is_relative_to(self._resolved):
                return None
        except OSError:
            return None
        return candidate

    def exists(self, path: str) -> bool:
        return self._file(path) is not None

    def read_text(self, path: str) -> str:
        candidate = self._file(path)
        if candidate is None:
            return ""
        try:
            with candidate.open("rb") as handle:
                return handle.read(MAX_READ_BYTES).decode("utf-8", errors="replace")
        except OSError:
            return ""

    def root_files(self, suffix: str) -> list[str]:
        try:
            names = sorted(item.name for item in self.root.iterdir() if item.name.endswith(suffix))
        except OSError:
            return []
        return [name for name in names if self._file(name) is not None]


class MappingReader:
    """Reader over already fetched files ({relative path: text}); `paths` adds known-but-unread files."""

    def __init__(self, files: Mapping[str, str], paths: Iterable[str] = ()) -> None:
        self.files = dict(files)
        self.paths = set(self.files) | set(paths)

    def exists(self, path: str) -> bool:
        return path in self.paths

    def read_text(self, path: str) -> str:
        return self.files.get(path) or ""

    def root_files(self, suffix: str) -> list[str]:
        return sorted(path for path in self.paths if "/" not in path and path.endswith(suffix))


@dataclass(frozen=True)
class Detection:
    values: dict[str, str | int | None]
    sources: dict[str, str]
    warnings: tuple[str, ...] = ()
    config_path: str | None = None


@dataclass(frozen=True)
class _Found:
    values: dict[str, str | int | None]
    warnings: tuple[str, ...] = ()
    # False when the start command is only a development server (or missing).
    production: bool = True


def detect_runtime(
    project_dir: Path, *, use_repo_config: bool = True, runtime_type: str | None = None
) -> dict[str, str | int | None]:
    return detect(DirectoryReader(project_dir), use_repo_config=use_repo_config, runtime_type=runtime_type).values


def detect(reader: FileReader, *, use_repo_config: bool = True, runtime_type: str | None = None) -> Detection:
    """Detect runtime, commands and package manager, and where each value comes from.

    `runtime_type` is an explicit choice (not "auto"): detection is then restricted to that runtime.
    """
    forced = _concrete_runtime(runtime_type)
    warnings: list[str] = []
    config, config_path = _read_repo_config(reader, warnings) if use_repo_config else (None, None)
    configured = _concrete_runtime(config.runtime_type) if config else None
    if config and forced and configured and configured != forced:
        config, config_path, configured = None, None, None
    target = forced or configured
    found = _detect_runtime_files(reader, target)
    values = {key: found.values.get(key) for key in RESULT_KEYS}
    sources = {key: SOURCE_DETECTION if values[key] is not None else SOURCE_DEFAULT for key in RESULT_KEYS}
    if forced:
        sources["runtime_type"] = SOURCE_SELECTION
    if config:
        for key, value in config.detection_overrides().items():
            if value is not None:
                values[key] = value
                sources[key] = SOURCE_REPO_CONFIG
    return Detection(values, sources, (*found.warnings, *warnings), config_path)


def _concrete_runtime(value: str | None) -> str | None:
    clean = (value or "").strip().lower()
    return clean if clean in {"python", "node", "static"} else None


def _read_repo_config(reader: FileReader, warnings: list[str]) -> tuple[NodockConfig | None, str | None]:
    for name in CONFIG_FILENAMES:
        text = reader.read_text(name)
        if not text:
            continue
        try:
            return parse_nodock_config_text(Path(name), text), name
        except ValueError as exc:  # NodockConfigError and invalid scalar values
            warnings.append(f"{name} du depot ignore: {exc}")
            return None, None
    return None, None


def _detect_runtime_files(reader: FileReader, target: str | None) -> _Found:
    if target:
        detector = {"node": _detect_node, "python": _detect_python, "static": _detect_static}[target]
        found = detector(reader)
        if found is None:
            return _Found(_result(target, start_command=static_start_command() if target == "static" else None))
        return found

    node = _detect_node(reader)
    if node and node.production:
        return node
    python = _detect_python(reader)
    if python:
        return python
    static = _detect_static(reader)
    if node and (static is None or "build_command" in _present(node.values)):
        return node
    return static or node or _Found(_result(None))


def _present(values: Mapping[str, object]) -> set[str]:
    return {key for key, value in values.items() if value is not None}


def _result(
    runtime_type: str | None,
    *,
    runtime_version: str | None = None,
    package_manager: str | None = None,
    install_command: str | None = None,
    build_command: str | None = None,
    start_command: str | None = None,
    run_mode: str | None = None,
) -> dict[str, str | int | None]:
    values: dict[str, str | int | None] = dict.fromkeys(RESULT_KEYS)
    values.update(
        runtime_type=runtime_type,
        runtime_version=runtime_version,
        package_manager=package_manager,
        install_command=install_command,
        build_command=build_command,
        start_command=start_command,
        run_mode=run_mode,
    )
    return values


# --- Node ------------------------------------------------------------------------------------


def _detect_node(reader: FileReader) -> _Found | None:
    if not reader.exists("package.json"):
        return None
    package = _json_object(reader.read_text("package.json"))
    raw_scripts = package.get("scripts")
    scripts = {key: value for key, value in (raw_scripts if isinstance(raw_scripts, dict) else {}).items() if isinstance(value, str)}
    engines = package.get("engines")
    package_manager = _node_package_manager(reader, package)
    build = _node_script_command(package_manager, "build") if "build" in scripts else None
    start, production, warnings = _node_start(package_manager, scripts, package)
    return _Found(
        _result(
            "node",
            runtime_version=_node_engine(engines.get("node") if isinstance(engines, dict) else None),
            package_manager=package_manager,
            build_command=build,
            start_command=start,
        ),
        tuple(warnings),
        production=production and start is not None,
    )


def _node_start(
    package_manager: str, scripts: dict[str, str], package: dict
) -> tuple[str | None, bool, list[str]]:
    """Pick the start command: production start, then Vite-style preview, then `main`, then a dev server."""
    start_script = scripts.get("start")
    vite = _uses_vite(scripts, package)
    if start_script and not DEV_SERVER_RE.search(start_script):
        return _node_script_command(package_manager, "start"), True, []
    if "preview" in scripts and ("build" in scripts or vite):
        warnings = (
            ["Vite preview peut refuser un domaine personnalise (preview.allowedHosts) : prefere le runtime static avec build."]
            if vite else []
        )
        return _node_script_command(package_manager, "preview", _http_host_args()), True, warnings
    main = package.get("main")
    if isinstance(main, str) and main.strip():
        return f"node {shlex.quote(main.strip())}", True, []
    if start_script:
        warning = "Le script start lance un serveur de developpement: ajoute un script de production si possible."
        return _node_script_command(package_manager, "start"), False, [warning]
    if "dev" in scripts:
        warning = "Seul un script dev a ete trouve: il lance un serveur de developpement."
        args = _http_host_args() if vite else ""
        return _node_script_command(package_manager, "dev", args), False, [warning]
    return None, False, []


def _http_host_args() -> str:
    return f"--host {apps_bind_host()} --port $PORT"


def _host_port(host: str) -> str:
    """host:$PORT for --bind options, with brackets around an IPv6 address."""
    return f"[{host}]:$PORT" if ":" in host else f"{host}:$PORT"


def _uses_vite(scripts: dict[str, str], package: dict) -> bool:
    if any(VITE_RE.search(text) for text in scripts.values()):
        return True
    for section in ("dependencies", "devDependencies"):
        deps = package.get(section)
        if isinstance(deps, dict) and "vite" in deps:
            return True
    return False


def _node_package_manager(reader: FileReader, package: dict) -> str:
    if reader.exists("pnpm-lock.yaml"):
        return "pnpm"
    if reader.exists("yarn.lock"):
        return "yarn"
    if reader.exists("bun.lockb") or reader.exists("bun.lock"):
        return "bun"
    if reader.exists("package-lock.json"):
        return "npm"
    declared = str(package.get("packageManager") or "").split("@", 1)[0]
    return declared if declared in {"pnpm", "yarn", "bun", "npm"} else "npm"


def _node_script_command(package_manager: str, script: str, args: str = "") -> str:
    if package_manager == "npm":
        if script == "start":
            return "npm start"
        return f"npm run {script} -- {args}" if args else f"npm run {script}"
    base = {
        "yarn": f"yarn {script}",
        "pnpm": "pnpm start" if script == "start" else f"pnpm run {script}",
        "bun": f"bun run {script}",
    }[package_manager]
    return f"{base} {args}" if args else base


def _node_engine(value: str | None) -> str | None:
    if not value:
        return None
    # A minimum/range is not a request for that exact interpreter. Leave Auto
    # available for >=18, ^22, etc.; explicit numeric versions can be selected.
    match = re.fullmatch(r"v?(\d+(?:\.\d+){0,2})(?:\.[x*])?", str(value).strip())
    return match.group(1) if match else None


def _json_object(text: str) -> dict:
    try:
        data = json.loads(text or "{}")
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


# --- Python ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class _PythonEntry:
    path: str
    kind: str  # "asgi", "flask" or "script"
    variable: str | None = None

    @property
    def module(self) -> str:
        return ".".join(Path(self.path).with_suffix("").parts)


def _detect_python(reader: FileReader) -> _Found | None:
    entry = _python_entrypoint(reader)
    if entry is None and not any(reader.exists(path) for path in PYTHON_MARKERS):
        return None
    pyproject = reader.read_text("pyproject.toml")
    warnings: list[str] = []
    start = _python_start_command(reader, entry, warnings)
    return _Found(
        _result(
            "python",
            package_manager=_python_package_manager(reader, pyproject),
            install_command=_python_install_command(reader, pyproject),
            start_command=start,
            run_mode="once" if _is_one_shot_script(reader, entry) else None,
        ),
        tuple(warnings),
    )


def _python_package_manager(reader: FileReader, pyproject: str) -> str:
    if "[tool.poetry]" in pyproject or reader.exists("poetry.lock"):
        return "poetry"
    if reader.exists("uv.lock"):
        return "uv"
    return "pip"


def _python_install_command(reader: FileReader, pyproject: str) -> str | None:
    # requirements.txt is installed by default; a project without one needs its pyproject installed.
    if reader.exists("requirements.txt"):
        return None
    if re.search(r"^\[(?:project|tool\.poetry)\]", pyproject, re.MULTILINE):
        return "pip install ."
    return None


def _python_entrypoint(reader: FileReader) -> _PythonEntry | None:
    first_script: _PythonEntry | None = None
    for path in PYTHON_ENTRYPOINTS:
        if not reader.exists(path):
            continue
        entry = _classify_python_file(path, reader.read_text(path))
        if entry.kind != "script":
            return entry
        first_script = first_script or entry
    if first_script:
        return first_script
    scripts = [name for name in reader.root_files(".py") if name not in NOT_A_SCRIPT and not name.startswith("test_")]
    if len(scripts) == 1:
        return _PythonEntry(scripts[0], "script")
    return None


def _classify_python_file(path: str, text: str) -> _PythonEntry:
    asgi = ASGI_RE.search(text)
    if asgi or ASGI_ANY_RE.search(text):
        return _PythonEntry(path, "asgi", asgi.group(1) if asgi else "app")
    flask = FLASK_RE.search(text)
    if flask or FLASK_ANY_RE.search(text):
        return _PythonEntry(path, "flask", flask.group(1) if flask else None)
    return _PythonEntry(path, "script")


def _python_start_command(reader: FileReader, entry: _PythonEntry | None, warnings: list[str]) -> str | None:
    if entry is None:
        return None
    if entry.kind == "asgi":
        if not _python_declares(reader, "uvicorn"):
            warnings.append("uvicorn n'est pas liste dans requirements.txt/pyproject.toml: ajoute-le pour demarrer l'app.")
        return f"uvicorn {entry.module}:{entry.variable} --host {apps_bind_host()} --port $PORT"
    if entry.kind == "flask":
        if entry.variable and _python_declares(reader, "gunicorn"):
            return f"gunicorn --bind {_host_port(apps_bind_host())} {entry.module}:{entry.variable}"
        if not _python_declares(reader, "flask"):
            warnings.append("flask n'est pas liste dans requirements.txt/pyproject.toml: ajoute-le pour demarrer l'app.")
        warnings.append("Flask demarre avec son serveur de developpement: ajoute gunicorn aux dependances pour la production.")
        return f"python -m flask --app {entry.module} run --host {apps_bind_host()} --port $PORT"
    return f"python {entry.path}"


def _is_one_shot_script(reader: FileReader, entry: _PythonEntry | None) -> bool:
    """True for a plain script with no server, bot or endless loop: it runs and exits, so it is a `once` run."""
    if entry is None or entry.kind != "script" or Path(entry.path).stem.lower() in LONG_RUNNING_FILE_STEMS:
        return False
    text = reader.read_text(entry.path)
    if not text.strip():
        return False
    requirements = reader.read_text("requirements.txt")
    return not any(
        pattern.search(content) for pattern in (SERVER_MARKER_RE, LONG_RUNNING_MARKER_RE) for content in (text, requirements)
    )


def _python_declares(reader: FileReader, package: str) -> bool:
    requirements = reader.read_text("requirements.txt")
    if re.search(rf"(?im)^\s*{re.escape(package)}(?![\w-])", requirements):
        return True
    return bool(re.search(rf"(?i)[\"']{re.escape(package)}(?![\w-])", reader.read_text("pyproject.toml")))


# --- Static ----------------------------------------------------------------------------------


def _detect_static(reader: FileReader) -> _Found | None:
    for path in STATIC_INDEX_PATHS:
        if reader.exists(path):
            return _Found(_result("static", start_command=static_start_command(Path(path).parent)))
    return None


# --- Start command helpers used at deploy time ---------------------------------------------


def python_command_with_port(project_dir: Path, command: str) -> str:
    try:
        parts = shlex.split(command)
    except ValueError:
        return command
    uvicorn_index = _uvicorn_index(parts)
    if uvicorn_index is None:
        return command

    target_index = _uvicorn_target_index(parts, uvicorn_index)
    if target_index is not None and not _python_module_exists(project_dir, parts[target_index].split(":", 1)[0]):
        target = _detect_python_asgi_target(project_dir)
        if target:
            parts[target_index] = target

    parts = _set_cli_option(parts, "--host", apps_bind_host())
    parts = _set_cli_option(parts, "--port", "$PORT")
    return _shell_join_preserving_runtime_vars(parts)


def _uvicorn_index(parts: list[str]) -> int | None:
    for index, part in enumerate(parts):
        if part == "uvicorn":
            return index
    return None


def _uvicorn_target_index(parts: list[str], uvicorn_index: int) -> int | None:
    index = uvicorn_index + 1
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
        "--h11-max-incomplete-event-size",
    }
    while index < len(parts):
        part = parts[index]
        if part == "--":
            return None
        if part.startswith("-"):
            index += 2 if part in options_with_value and index + 1 < len(parts) else 1
            continue
        return index
    return None


def _python_module_exists(project_dir: Path, module: str) -> bool:
    if not module:
        return False
    rel = Path(*module.split("."))
    return (project_dir / f"{rel.as_posix()}.py").is_file() or (project_dir / rel / "__init__.py").is_file()


def _detect_python_asgi_target(project_dir: Path) -> str | None:
    reader = DirectoryReader(project_dir)
    for path in PYTHON_ENTRYPOINTS:
        if reader.exists(path):
            entry = _classify_python_file(path, reader.read_text(path))
            if entry.kind == "asgi":
                return f"{entry.module}:{entry.variable}"
    return None


def _set_cli_option(parts: list[str], option: str, value: str) -> list[str]:
    result = list(parts)
    for index, part in enumerate(result):
        if part == option:
            if index + 1 < len(result):
                result[index + 1] = value
            else:
                result.append(value)
            return result
        if part.startswith(f"{option}="):
            result[index] = f"{option}={value}"
            return result
    result.extend([option, value])
    return result


def _shell_join_preserving_runtime_vars(parts: list[str]) -> str:
    return " ".join(part if part in {"$PORT", "${PORT}"} else shlex.quote(part) for part in parts)


def static_start_command(directory: str | Path = ".") -> str:
    clean_directory = str(directory or ".")
    return f"python -m http.server $PORT --bind {apps_bind_host()} --directory {shlex.quote(clean_directory)}"


class _StartConfig(Protocol):
    runtime_type: str | None
    start_command: str | None


StartConfigT = TypeVar("StartConfigT", bound=_StartConfig)


def with_static_start(config: StartConfigT) -> StartConfigT:
    """A static site without start command runs the built-in file server. The deploy plan and the pending-changes
    check both see it with that command, so a fresh deploy never looks modified."""
    if config.runtime_type == "static" and not (config.start_command or "").strip():
        return replace(config, start_command=static_start_command())
    return config


def static_command_with_python_binary(
    command: str, python_binary: str, *, denied_paths: tuple[str, ...] = ()
) -> str:
    try:
        parts = shlex.split(command)
    except ValueError:
        return command
    if not parts:
        return command
    executable = parts[0]
    if executable in {"python", "python3", python_binary}:
        parts[0] = str(python_binary)
        if parts[1:3] == ["-m", "http.server"]:
            parts[1:3] = [str(Path(__file__).with_name("static_server.py").resolve())]
            for path in denied_paths:
                parts.extend(["--deny-path", path])
        return _shell_join_preserving_runtime_vars(parts)
    return command
