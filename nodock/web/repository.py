from __future__ import annotations

from pathlib import Path

from nodock.config import Settings
from nodock.services.app_config import (
    AppConfig,
    import_repo_model,
)
from nodock.services.nodock_config import parse_nodock_config_text
from nodock.services.app_env import (
    write_local_env_values,
)
from nodock.services.detection import RUNTIME_MARKER_PATHS, MappingReader, detect
from nodock.services.env_vars import (
    parse_env_text,
)
from nodock.services.git_remote import (
    RemoteRepo,
    inspect_remote_repo,
    read_remote_files,
)
from nodock.services.nodock_config import CONFIG_FILENAMES

REMOTE_ENV_SOURCE_PATHS = (*CONFIG_FILENAMES, ".env.example", ".env")
# One probe reads everything the new-app page needs: detection markers, repo model and env sources.
REMOTE_PROBE_PATHS = tuple(dict.fromkeys((*RUNTIME_MARKER_PATHS, *REMOTE_ENV_SOURCE_PATHS)))
DETECTED_KEYS = (
    "runtime_type",
    "runtime_version",
    "package_manager",
    "install_command",
    "build_command",
    "migrate_command",
    "start_command",
    "run_mode",
    "cron",
    "port",
)


async def _inspect_git_runtime(
    settings: Settings, source_url: str, source_branch: str, runtime_type: str = ""
) -> dict[str, object]:
    """Detect the runtime of a remote repository without cloning it, with the origin of each value."""
    repo = await inspect_remote_repo(source_url, source_branch, REMOTE_PROBE_PATHS)
    detection = detect(MappingReader(repo.files), runtime_type=runtime_type)
    return {
        "source_branch": repo.source_branch,
        "readable": repo.readable,
        "message": repo.message,
        **{key: detection.values.get(key) for key in DETECTED_KEYS},
        "sources": {key: detection.sources[key] for key in DETECTED_KEYS},
        "warnings": list(detection.warnings),
        "repo_config": _repo_config_status(repo),
        "marker_files": [path for path in RUNTIME_MARKER_PATHS if repo.files.get(path)],
        "env_example": _env_example_summary(repo.files.get(".env.example")),
    }


def _env_example_summary(text: str | None) -> dict[str, object]:
    """What the new-app page shows about `.env.example`: how many keys, and how many have no value yet."""
    if not text:
        return {"found": False, "count": 0, "empty": 0}
    try:
        values = parse_env_text(text, skip_reserved=True)
    except ValueError:
        return {"found": True, "count": 0, "empty": 0}
    return {"found": True, "count": len(values), "empty": sum(1 for value in values.values() if not value.strip())}


async def _inspect_git_nodock_config(source_url: str, source_branch: str) -> dict[str, object]:
    repo = await inspect_remote_repo(source_url, source_branch, REMOTE_PROBE_PATHS)
    return {"source_branch": repo.source_branch, **_repo_config_status(repo)}


def _repo_config_status(repo: RemoteRepo) -> dict[str, object]:
    for filename in CONFIG_FILENAMES:
        if repo.files.get(filename):
            return {
                "found": True,
                "path": filename,
                "method": "raw-http",
                "message": f"{filename} detecte sans clone.",
            }
    message = repo.message or "Aucun nodock.yml dans le depot: la configuration sera detectee automatiquement."
    return {"found": False, "path": None, "method": None, "message": message}


async def _preload_remote_config_for_new_app(
    local_config: AppConfig,
    source_url: str,
    branch: str,
    root: Path,
) -> tuple[AppConfig, str]:
    repo = await inspect_remote_repo(source_url, branch, REMOTE_PROBE_PATHS)
    files = repo.files
    if repo.transport == "other":
        # ssh/git/scp servers cannot be probed in bulk, but some still answer `git archive --remote`.
        files, _ = await read_remote_files(
            repo.source_url, repo.source_branch, REMOTE_ENV_SOURCE_PATHS, allow_archive=True
        )
        if not files:
            write_local_env_values(root, local_config, {})
            return local_config, (
                "Lecture distante impossible (depot prive ou SSH) : "
                "nodock.yml et .env.example seront lus apres le premier deploy."
            )
    for filename in CONFIG_FILENAMES:
        text = files.get(filename)
        if not text:
            continue
        merged_config = import_repo_model(local_config, parse_nodock_config_text(Path(filename), text))
        env_message = _preload_local_env_file(root, merged_config, files)
        message = f"Le depot contient {filename}. Ses valeurs ont ete importees dans le prochain deploy."
        if env_message:
            message = f"{message} {env_message}"
        return merged_config, message

    env_message = _preload_local_env_file(root, local_config, files)
    if env_message:
        return local_config, env_message

    if not repo.readable:
        return local_config, repo.message
    return (
        local_config,
        "Le depot ne contient ni nodock.yml ni .env.example : ajoute des variables seulement si ton app en a besoin.",
    )


def _preload_local_env_file(
    root: Path,
    config: AppConfig,
    files: dict[str, str],
) -> str | None:
    if files.get(".env.example"):
        env_values = parse_env_text(files[".env.example"], skip_reserved=True)
        write_local_env_values(root, config, env_values)
        return f"{len(env_values)} variable(s) ajoutee(s) dans {config.env_file} depuis .env.example distant."

    if files.get(".env"):
        env_values = parse_env_text(files[".env"], skip_reserved=True)
        write_local_env_values(root, config, env_values)
        return f"{len(env_values)} variable(s) ajoutee(s) dans {config.env_file} depuis .env distant."

    write_local_env_values(root, config, {})
    return None
