"""PM2 process control. Every pm2 call runs with a sanitized environment."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from nodock.config import Settings
from nodock.services.app_config import AppConfig, app_config_path, read_app_config
from nodock.services.deployed_state import read_deployed_state
from nodock.services.detection import static_command_with_python_binary
from nodock.services.file_io import atomic_write_text
from nodock.services.jobs import append_log, capture_command, host_env, redact_text, run_command
from nodock.services.run_mode import CRON, DEFAULT_RUN_MODE

# The only host variables passed to the pm2 CLI and to the apps. PM2 merges the environment of
# the CLI call into the processes it starts, so NODOCK_* secrets must never reach it.
# Process states derived from PM2; "starting" covers PM2 launching / waiting restart.
ACTIVE_PROCESS_STATUSES = frozenset({"running", "starting"})
# Statuses stored in the database. "finished" is a `once`/`cron` script that exited with code 0.
SETTLED_STATUSES = frozenset({"running", "stopped", "crashed", "finished"})
# PM2 marks a process errored after `max_restarts` exits that happen before `min_uptime` ms,
# so a crash loop ends as "crashed" instead of restarting forever.
RESTART_POLICY = {"min_uptime": 5000, "max_restarts": 10}
# `once` and `cron` apps: the script ends by itself, so PM2 must not restart it. A run is considered
# stable (the deploy succeeds) when it is still alive after this long, as for a service's min_uptime.
RUN_MODE_STABLE_FOR = 5.0
# PM2 7 ignores `filter_env: true`; a list whose prefix matches every key drops all inherited variables.
FILTER_INHERITED_ENV = [""]
# App slugs never contain "_": extra process names cannot collide with another app's processes.
EXTRA_PROCESS_SEPARATOR = "_"
_PROCESS_PREFIX = "nodock-"
_PORT_REFERENCE_RE = re.compile(r"\$\{PORT\}|\$PORT(?![A-Za-z0-9_])")
_SHELL_SYNTAX_RE = re.compile(r"[$`*?\[\]{}~&|;<>()!#\n]")
_PUNCTUATION_CHARS = frozenset("();<>|&")
_CONTROL_CHARS = frozenset(";|()")
_ENV_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


# Plain CLI output for job logs (errors are still printed).
PM2_QUIET_FLAGS = ("--no-color",)


class PM2Error(RuntimeError):
    pass


class EcosystemMissing(PM2Error):
    pass


@dataclass(frozen=True)
class ManagedProcess:
    label: str
    command: str


@dataclass(frozen=True)
class ProcessRun:
    """What PM2 reports about one process, for the last run of a `once` or `cron` app."""

    name: str
    status: str
    exit_code: int | None = None
    started_at: datetime | None = None
    pid: int | None = None


def pm2_process_name(app_name: str) -> str:
    return f"{_PROCESS_PREFIX}{app_name}"


def nodock_pm2_process_name() -> str | None:
    """Name of NoDock's own PM2 process when NoDock itself runs under PM2, else None."""
    explicit = os.getenv("NODOCK_PM2_PROCESS_NAME", "").strip()
    if explicit:
        return explicit
    if os.getenv("pm_id") is None:
        return None
    # PM2 exports the process name as `name` to the processes it starts.
    return os.getenv("name", "").strip() or "nodock"


def ecosystem_path(root: Path) -> Path:
    return root / ".nodock" / "ecosystem.config.json"


def record_desired_state(root: Path, running: bool) -> None:
    """Remember whether the app must run, so it comes back after a reboot or a PM2 restart."""
    atomic_write_text(
        root / ".nodock" / "desired-state.json",
        json.dumps({"running": running, "updated_at": datetime.now(tz=timezone.utc).isoformat()}),
    )


def read_desired_state(root: Path) -> bool | None:
    try:
        data = json.loads((root / ".nodock" / "desired-state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    running = data.get("running") if isinstance(data, dict) else None
    return running if isinstance(running, bool) else None


def pm2_command_env() -> dict[str, str]:
    """Environment of every pm2 CLI call: the safe host variables plus PM2's own settings."""
    env = _safe_host_env()
    env.update({key: value for key, value in os.environ.items() if key.startswith("PM2_")})
    return env


async def _pm2(settings: Settings, *args: str, log_path: Path) -> None:
    await run_command(
        args=[settings.pm2_binary, *args, *PM2_QUIET_FLAGS], log_path=log_path, env=pm2_command_env(), as_app=True,
    )


async def save_process_list(settings: Settings, log_path: Path) -> None:
    await _pm2(settings, "save", log_path=log_path)


async def start_process(
    *,
    settings: Settings,
    app_name: str,
    cwd: Path,
    command: str,
    env: dict[str, str],
    log_path: Path,
    processes: tuple[ManagedProcess, ...] = (),
    run_mode: str = DEFAULT_RUN_MODE,
    cron: str | None = None,
) -> str:
    process_name = pm2_process_name(app_name)
    root = cwd.parent
    path = ecosystem_path(root)
    old_entries = _ecosystem_entries(settings, process_name)
    old_process_names = set(_entry_names(old_entries, process_name))
    process_names = managed_process_names(process_name, [process.label for process in processes])
    commands = [command, *(process.command for process in processes)]
    ecosystem = {
        "apps": [
            _pm2_app_entry(
                name=name, cwd=cwd, command=process_command, env=dict(env), logs_dir=root / "logs",
                run_mode=run_mode, cron=cron,
            )
            for name, process_command in zip(process_names, commands)
        ]
    }
    atomic_write_text(path, json.dumps(ecosystem, indent=2))
    (root / "logs").mkdir(parents=True, exist_ok=True)
    record_desired_state(root, running=True)
    await _delete_processes_with_new_run_mode(settings, old_entries, ecosystem["apps"], log_path)
    await _pm2(settings, "startOrReload", str(path), "--update-env", log_path=log_path)
    stale_process_names = sorted(
        name for name in old_process_names - set(process_names) if not _claimed_by_other_app(settings, name, app_name)
    )
    if stale_process_names:
        try:
            await _pm2(settings, "delete", *stale_process_names, log_path=log_path)
        except RuntimeError as exc:
            append_log(log_path, f"Suppression des anciens process PM2 ignoree: {exc}\n")
    await save_process_list(settings, log_path)
    await wait_for_running_processes(settings, process_name)
    return process_name


async def _delete_processes_with_new_run_mode(
    settings: Settings, old_entries: list[dict], new_entries: list[dict], log_path: Path,
) -> None:
    """A reload does not change `autorestart` or `cron_restart` of a process PM2 already knows: delete it first."""

    def signature(entry: dict) -> tuple[object, object]:
        return entry.get("autorestart"), entry.get("cron_restart")

    new_signatures = {str(entry["name"]): signature(entry) for entry in new_entries}
    changed = [
        str(entry["name"]) for entry in old_entries
        if str(entry["name"]) in new_signatures and signature(entry) != new_signatures[str(entry["name"])]
    ]
    if not changed:
        return
    known = await read_process_statuses(settings)
    changed = [name for name in changed if name in known]
    if changed:
        await _pm2(settings, "delete", *changed, log_path=log_path)


async def stop_app_processes(settings: Settings, pm2_name: str, log_path: Path) -> bool:
    """Stop and verify every managed process PM2 knows. Returns whether the app was active.

    "Active" means a process runs, or a `cron` app waits for its next run. Processes that PM2 does not
    restart on its own (`once` and `cron`) are deleted once stopped: `pm2 stop` leaves a cron schedule
    armed, and a deleted process cannot be mistaken for a script that ended by itself.
    """
    statuses = await read_process_statuses(settings)
    entries = _ecosystem_entries(settings, pm2_name)
    names = [name for name in _entry_names(entries, pm2_name) if name in statuses]
    scheduled = {str(entry["name"]) for entry in entries if entry.get("cron_restart")}
    was_running = any(statuses[name] in ACTIVE_PROCESS_STATUSES or name in scheduled for name in names)
    if names:
        await _pm2(settings, "stop", *names, log_path=log_path)
        one_shot = [name for name in names if name in _run_mode_names(entries)]
        if one_shot:
            await _pm2(settings, "delete", *one_shot, log_path=log_path)
        after = await read_process_statuses(settings)
        if any(after.get(name) in ACTIVE_PROCESS_STATUSES for name in names):
            raise PM2Error("Un process reste actif. Modification des fichiers annulee.")
    return was_running


async def wait_for_running_processes(
    settings: Settings, pm2_name: str, *, timeout: float = 15.0, stable_for: float | None = None,
) -> None:
    """Wait until the app is up. A `once` or `cron` script also succeeds by exiting with code 0."""
    run_once = bool(_run_mode_names(_ecosystem_entries(settings, pm2_name)))
    if stable_for is None:
        stable_for = RUN_MODE_STABLE_FOR if run_once else 1.0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    running_since: float | None = None
    while loop.time() < deadline:
        status = await read_process_status(settings, pm2_name, timeout=max(0.1, min(5.0, deadline - loop.time())))
        if status == "crashed":
            raise PM2Error(await _crash_message(settings, pm2_name, run_once))
        if status == "finished":
            return
        if status == "running":
            if running_since is None:
                running_since = loop.time()
            if loop.time() - running_since >= stable_for:
                return
        else:
            running_since = None
        await asyncio.sleep(min(0.25, max(0, deadline - loop.time())))
    raise PM2Error(f"Les process de {pm2_name} ne sont pas tous demarres apres {timeout:g}s.")


async def _crash_message(settings: Settings, pm2_name: str, run_once: bool) -> str:
    if not run_once:
        return f"Un process de {pm2_name} a echoue au demarrage. Consulte les logs de l'app."
    codes: list[str] = []
    try:
        codes = [str(run.exit_code) for run in await read_process_runs(settings, pm2_name) if run.status == "crashed"]
    except PM2Error:
        pass
    detail = f" (code de sortie {', '.join(codes)})" if codes else ""
    return f"Le script de {pm2_name} s'est arrete en erreur{detail}. Consulte les logs de l'app."


async def start_existing_process(settings: Settings, pm2_name: str, log_path: Path) -> None:
    await _pm2(settings, "start", pm2_name, "--update-env", log_path=log_path)


async def restart_process(settings: Settings, pm2_name: str, log_path: Path) -> None:
    await _pm2(settings, "restart", pm2_name, "--update-env", log_path=log_path)


async def start_or_reload_ecosystem(settings: Settings, path: Path, log_path: Path) -> None:
    """Replay the deployed ecosystem as is and wait until every process runs."""
    if not path.exists():
        raise EcosystemMissing(f"Config PM2 introuvable: {path}. Redeploie l'app pour la recreer.")
    root = path.parent.parent
    record_desired_state(root, running=True)
    await _pm2(settings, "startOrReload", str(path), "--update-env", log_path=log_path)
    await save_process_list(settings, log_path)
    await wait_for_running_processes(settings, pm2_process_name(root.name))


def upgrade_ecosystem(root: Path) -> bool:
    """Bring an ecosystem written by an older NoDock to the current safety rules.

    Adds the inherited-environment filter and the restart policy, and moves cached
    `python -m http.server` commands of static apps to the protected static server.
    """
    path = ecosystem_path(root)
    if not path.exists():
        return False
    ecosystem = json.loads(path.read_text(encoding="utf-8"))
    deployed = read_deployed_state(root)
    config = deployed[0] if deployed else (read_app_config(root) if app_config_path(root).exists() else None)
    changed = False
    for process in ecosystem.get("apps", []):
        if not isinstance(process, dict):
            continue
        if process.get("filter_env") != FILTER_INHERITED_ENV:
            process["filter_env"] = list(FILTER_INHERITED_ENV)
            changed = True
        for key, value in RESTART_POLICY.items():
            if key not in process and process.get("autorestart") is not False:
                process[key] = value
                changed = True
        if config is not None and config.runtime_type == "static" and _protect_static_process(process, config):
            changed = True
    if changed:
        atomic_write_text(path, json.dumps(ecosystem, indent=2))
    return changed


def _protect_static_process(process: dict[str, object], config: AppConfig) -> bool:
    script = process.get("script", "")
    args = process.get("args", [])
    parts = shlex.split(args) if isinstance(args, str) else list(args or [])
    if not script or parts[:2] != ["-m", "http.server"]:
        return False
    command = shlex.join([str(script), *parts])
    protected = static_command_with_python_binary(
        command, str(script), denied_paths=(config.env_file, *config.settings_files),
    )
    if protected == command:
        return False
    tokens = shlex.split(protected)
    process["script"], process["args"] = tokens[0], tokens[1:]
    return True


async def delete_process(settings: Settings, pm2_name: str, log_path: Path) -> None:
    statuses = await read_process_statuses(settings)
    names = [name for name in _ecosystem_process_names(settings, pm2_name) if name in statuses]
    if names:
        await _pm2(settings, "delete", *names, log_path=log_path)
    await save_process_list(settings, log_path)


async def read_process_status(settings: Settings, pm2_name: str, timeout: float = 15.0) -> str | None:
    statuses = await read_process_statuses(settings, timeout=timeout)
    return aggregate_process_status(settings, pm2_name, statuses)


def aggregate_process_status(settings: Settings, pm2_name: str, statuses: dict[str, str]) -> str | None:
    names = _ecosystem_process_names(settings, pm2_name)
    values = [statuses.get(name) for name in names]
    if not values or values[0] is None:
        return None
    if "crashed" in values:
        return "crashed"
    if "starting" in values:
        return "starting"
    if all(value == "running" for value in values):
        return "running"
    if "running" in values and set(values) <= {"running", "finished"}:
        return "running"  # a `once` app whose other processes are still working
    if all(value == "finished" for value in values):
        return "finished"
    return "stopped"


def stored_app_status(process_status: str | None, current: str) -> str:
    """DB status for a PM2 state: a transient "starting" keeps the last settled status."""
    if process_status in SETTLED_STATUSES:
        return process_status
    if process_status is None:
        return "stopped"
    return current if current in SETTLED_STATUSES else "running"


async def read_process_statuses(settings: Settings, timeout: float = 15.0) -> dict[str, str]:
    return parse_pm2_jlist(await _read_jlist(settings, timeout))


async def read_process_runs(settings: Settings, pm2_name: str, timeout: float = 15.0) -> list[ProcessRun]:
    """Runs of the processes of an app, primary first; processes PM2 does not list are left out."""
    runs = parse_pm2_runs(await _read_jlist(settings, timeout))
    return [runs[name] for name in _ecosystem_process_names(settings, pm2_name) if name in runs]


async def read_process_log_paths(settings: Settings, process_name: str, timeout: float = 15.0) -> dict[str, Path]:
    return parse_pm2_log_paths(await _read_jlist(settings, timeout), process_name)


async def _read_jlist(settings: Settings, timeout: float) -> str:
    try:
        code, stdout, stderr = await capture_command(
            [settings.pm2_binary, "jlist"], env=pm2_command_env(), timeout=timeout, as_app=True,
        )
    except OSError as exc:
        raise PM2Error(f"PM2 introuvable ou inexecutable: {settings.pm2_binary}") from exc
    except TimeoutError as exc:
        raise PM2Error("Timeout pendant la lecture de l'etat PM2.") from exc
    if code != 0:
        raise PM2Error(redact_text(stderr.strip() or "pm2 jlist a echoue."))
    return stdout


def _jlist_rows(text: str) -> list[object]:
    # When jlist has to start the daemon (after a reboot), PM2 prints its spawn messages first:
    # the process list is then the last line.
    candidates = [text or "[]", *(line for line in reversed((text or "").splitlines()) if line.startswith("["))]
    for candidate in candidates:
        try:
            rows = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(rows, list):
            raise PM2Error("Sortie pm2 jlist inattendue.")
        return rows
    raise PM2Error("Sortie pm2 jlist invalide.")


def parse_pm2_jlist(text: str) -> dict[str, str]:
    statuses: dict[str, str] = {}
    for row in _jlist_rows(text):
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        pm2_env = row.get("pm2_env")
        if not isinstance(name, str) or not isinstance(pm2_env, dict):
            continue
        statuses[name] = _status_of_row(pm2_env)
    return statuses


def _status_of_row(pm2_env: dict) -> str:
    return app_status_from_pm2(
        str(pm2_env.get("status") or ""),
        exit_code=_exit_code(pm2_env.get("exit_code")),
        autorestart=str(pm2_env.get("autorestart")).lower() not in {"false", "0"},
    )


def _exit_code(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def parse_pm2_runs(text: str) -> dict[str, ProcessRun]:
    """Status, last exit code and last start time of every PM2 process."""
    runs: dict[str, ProcessRun] = {}
    for row in _jlist_rows(text):
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        pm2_env = row.get("pm2_env")
        if not isinstance(name, str) or not isinstance(pm2_env, dict):
            continue
        started = pm2_env.get("pm_uptime")
        pid = row.get("pid")
        runs[name] = ProcessRun(
            name=name,
            status=_status_of_row(pm2_env),
            exit_code=_exit_code(pm2_env.get("exit_code")),
            started_at=(
                datetime.fromtimestamp(started / 1000, tz=timezone.utc)
                if isinstance(started, (int, float)) and not isinstance(started, bool) and started > 0 else None
            ),
            pid=pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None,
        )
    return runs


def parse_pm2_log_paths(text: str, process_name: str) -> dict[str, Path]:
    for row in _jlist_rows(text):
        if not isinstance(row, dict) or row.get("name") != process_name:
            continue
        pm2_env = row.get("pm2_env")
        if not isinstance(pm2_env, dict):
            raise PM2Error(f"Metadonnees PM2 incompletes pour {process_name}.")
        paths: dict[str, Path] = {}
        stdout_path = pm2_env.get("pm_out_log_path")
        stderr_path = pm2_env.get("pm_err_log_path")
        if isinstance(stdout_path, str) and stdout_path.strip():
            paths["stdout"] = Path(stdout_path).expanduser()
        if isinstance(stderr_path, str) and stderr_path.strip():
            paths["stderr"] = Path(stderr_path).expanduser()
        return paths

    raise PM2Error(f"Process PM2 introuvable: {process_name}.")


def app_status_from_pm2(status: str, *, exit_code: int | None = None, autorestart: bool = True) -> str:
    """App-level state of a PM2 status. A process PM2 does not restart (`once`, `cron`) that is stopped
    with an exit code ended by itself: code 0 is "finished", anything else is a crash."""
    clean_status = status.strip().lower()
    if clean_status == "online":
        return "running"
    if clean_status == "stopped" and not autorestart and exit_code is not None:
        return "finished" if exit_code == 0 else "crashed"
    if clean_status in {"", "stopped", "stopping", "one-launch-status"}:
        return "stopped"
    if clean_status in {"launching", "waiting restart"}:
        return "starting"
    return "crashed"


def app_env(
    base_env: dict[str, str],
    port: int,
    venv_path: Path | None,
    system_env: dict[str, str] | None = None,
) -> dict[str, str]:
    env = _safe_host_env()
    if system_env:
        env.update(system_env)
    env.update(base_env)
    env["PORT"] = str(port)
    if venv_path:
        env["VIRTUAL_ENV"] = str(venv_path)
        env["PATH"] = f"{venv_path / 'bin'}{os.pathsep}{env.get('PATH', '')}"
    return env


def _pm2_app_entry(
    *,
    name: str,
    cwd: Path,
    command: str,
    env: dict[str, str],
    logs_dir: Path,
    run_mode: str = DEFAULT_RUN_MODE,
    cron: str | None = None,
) -> dict[str, object]:
    command_parts = _command_parts(command, env)
    if command_parts is None:
        # Shell syntax (variables, redirections, &&, pipes...) behaves as in install/build commands.
        script = shutil.which("bash", path=env.get("PATH")) or "/bin/bash"
        args = ["-c", _shell_script(command)]
    else:
        script = _resolve_pm2_script(command_parts[0], env)
        args = command_parts[1:]
    entry: dict[str, object] = {
        "name": name,
        "cwd": str(cwd),
        "script": script,
        "args": args,
        "interpreter": "none",
        "env": env,
        "filter_env": list(FILTER_INHERITED_ENV),
        "out_file": str(logs_dir / "stdout.log"),
        "error_file": str(logs_dir / "stderr.log"),
        "merge_logs": True,
    }
    if run_mode == DEFAULT_RUN_MODE:
        entry.update(RESTART_POLICY)
        return entry
    # A script that ends by itself: PM2 keeps it stopped (exit code recorded) instead of restarting it.
    entry["autorestart"] = False
    if run_mode == CRON and cron:
        entry["cron_restart"] = cron
    return entry


def _resolve_pm2_script(script: str, env: dict[str, str]) -> str:
    if "/" in script:
        return script
    path = env.get("PATH")
    return (shutil.which(script, path=path) if path else None) or script


def _command_parts(command: str, env: dict[str, str]) -> list[str] | None:
    """Split a plain command for a direct exec; None when it needs a shell."""
    if _SHELL_SYNTAX_RE.search(_PORT_REFERENCE_RE.sub("", command)):
        return None
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    assignments: dict[str, str] = {}
    while parts and _is_env_assignment(parts[0]):
        key, value = parts.pop(0).split("=", 1)
        assignments[key] = _expand_port(value, env)
    if not parts:
        return None
    env.update(assignments)
    return [_expand_port(part, env) for part in parts]


def _shell_script(command: str) -> str:
    """Prefix a single command with `exec` so PM2 signals reach the app, not an idle shell."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return command
    if not tokens or "\n" in command or tokens[0] == "exec" or _is_env_assignment(tokens[0]):
        return command
    for token in tokens:
        # Operators come out as punctuation-only tokens; redirections such as 2>&1 stay allowed.
        if set(token) <= _PUNCTUATION_CHARS and (token in {"&", "&&"} or _CONTROL_CHARS & set(token)):
            return command
    return f"exec {command}"


def _is_env_assignment(value: str) -> bool:
    key, separator, _ = value.partition("=")
    return bool(separator) and _ENV_ASSIGNMENT_RE.fullmatch(key) is not None


def _expand_port(value: str, env: dict[str, str]) -> str:
    return _PORT_REFERENCE_RE.sub(lambda _match: env.get("PORT", ""), value)


def managed_process_names(primary_name: str, labels: list[str]) -> list[str]:
    """PM2 names of an app's processes: the primary, then one unique name per extra process."""
    names = [primary_name]
    for label in labels:
        suffix = re.sub(r"[^a-z0-9-]+", "-", label.strip().lower()).strip("-") or "process"
        name = f"{primary_name}{EXTRA_PROCESS_SEPARATOR}{suffix}"
        index = 2
        while name in names:
            name = f"{primary_name}{EXTRA_PROCESS_SEPARATOR}{suffix}-{index}"
            index += 1
        names.append(name)
    return names


def _ecosystem_entries(settings: Settings, pm2_name: str) -> list[dict]:
    """The process entries of the app's ecosystem file; empty when it is missing or unreadable."""
    path = _ecosystem_path_for_process(settings, pm2_name)
    if path is None or not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    apps = data.get("apps") if isinstance(data, dict) else None
    if not isinstance(apps, list):
        return []
    return [app for app in apps if isinstance(app, dict) and str(app.get("name") or "").strip()]


def _entry_names(entries: list[dict], fallback: str) -> list[str]:
    return [str(entry["name"]) for entry in entries] or [fallback]


def _run_mode_names(entries: list[dict]) -> set[str]:
    """Names of the processes PM2 does not restart by itself (`once` and `cron` apps)."""
    return {str(entry["name"]) for entry in entries if entry.get("autorestart") is False}


def _ecosystem_process_names(settings: Settings, pm2_name: str) -> list[str]:
    return _entry_names(_ecosystem_entries(settings, pm2_name), pm2_name)


def _app_name_for_process(pm2_name: str) -> str | None:
    if not pm2_name.startswith(_PROCESS_PREFIX):
        return None
    return pm2_name.removeprefix(_PROCESS_PREFIX).split(EXTRA_PROCESS_SEPARATOR, 1)[0] or None


def _ecosystem_path_for_process(settings: Settings, pm2_name: str) -> Path | None:
    app_name = _app_name_for_process(pm2_name)
    return ecosystem_path(settings.apps_dir / app_name) if app_name else None


def _claimed_by_other_app(settings: Settings, pm2_name: str, app_name: str) -> bool:
    """A legacy extra name ("nodock-shop-api") may be the primary process of another app."""
    owner = _app_name_for_process(pm2_name)
    if owner is None or owner == app_name:
        return False
    return ecosystem_path(settings.apps_dir / owner).exists() and pm2_name in _ecosystem_process_names(settings, pm2_name)


def _safe_host_env() -> dict[str, str]:
    return host_env()
