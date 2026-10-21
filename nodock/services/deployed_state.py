"""Keep the configuration of running code separate from edits for the next deploy.

`.nodock/deployed-state.json` describes the last successful deploy (or restore):
- `config`: the resolved configuration that runs (detected runtime, resolved branch, allocated port);
- `env`: the application variables given to the processes;
- `commit_hash`: the deployed revision (None for a legacy snapshot without revision);
- optional since the deploy rollback work: `source_config` (the prepared configuration as approved,
  with its "auto" choices), `deployed_at`, `trigger`, `commit` (subject/author/date) and
  `runtime_version` (the interpreter version really selected).
Older files only hold the first three keys and stay readable.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from nodock.services.app_config import AppConfig, app_config_to_yaml, parse_app_config_text
from nodock.services.file_io import atomic_write_text
from nodock.services.paths import ensure_inside

DEPLOYED_STATE_FILENAME = "deployed-state.json"
COMMIT_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
COMMIT_DETAIL_KEYS = ("subject", "author", "date")


@dataclass(frozen=True)
class DeployedState:
    config: AppConfig
    env: dict[str, str]
    commit_hash: str | None = None
    source_config: AppConfig | None = None
    deployed_at: datetime | None = None
    trigger: str | None = None
    commit: dict[str, str] = field(default_factory=dict)
    runtime_version: str | None = None


def valid_commit(value: object) -> str | None:
    return value if isinstance(value, str) and COMMIT_RE.fullmatch(value) else None


def deployed_state_path(root: Path) -> Path:
    path = root / ".nodock" / DEPLOYED_STATE_FILENAME
    ensure_inside(path, root)
    return path


def record_deployed_state(
    root: Path,
    config: AppConfig,
    env: dict[str, str],
    *,
    commit_hash: str | None = None,
    source_config: AppConfig | None = None,
    trigger: str | None = None,
    commit: dict[str, str] | None = None,
    runtime_version: str | None = None,
    deployed_at: datetime | None = None,
) -> None:
    data: dict[str, object] = {
        "config": app_config_to_yaml(config),
        "env": env,
        "commit_hash": commit_hash,
        "deployed_at": (deployed_at or datetime.now(tz=timezone.utc)).isoformat(),
    }
    if source_config is not None:
        data["source_config"] = app_config_to_yaml(source_config)
    if trigger:
        data["trigger"] = trigger
    if commit:
        data["commit"] = {key: str(commit[key]) for key in COMMIT_DETAIL_KEYS if commit.get(key)}
    if runtime_version:
        data["runtime_version"] = runtime_version
    atomic_write_text(deployed_state_path(root), json.dumps(data))


def read_deployed_state(root: Path) -> tuple[AppConfig, dict[str, str]] | None:
    """(config, env) of the last successful deploy; a damaged file counts as never deployed,
    like on the app page, so a new deploy or a restore can repair it."""
    state = load_deployed_state(root)
    return (state.config, state.env) if state is not None else None


def load_deployed_state(root: Path) -> DeployedState | None:
    """Full deployed state, or None when never deployed or when the file is unreadable."""
    path = deployed_state_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        config = parse_app_config_text(root / "nodock.yml", data["config"])
        env = data["env"]
        if not isinstance(env, dict):
            raise ValueError("env")
        source_text = data.get("source_config")
        source_config = parse_app_config_text(root / "nodock.yml", source_text) if isinstance(source_text, str) else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    commit = data.get("commit") if isinstance(data.get("commit"), dict) else {}
    return DeployedState(
        config=config,
        env={str(key): str(value) for key, value in env.items()},
        commit_hash=valid_commit(data.get("commit_hash")),
        source_config=source_config,
        deployed_at=_parse_datetime(data.get("deployed_at")),
        trigger=data.get("trigger") if isinstance(data.get("trigger"), str) else None,
        commit={key: str(commit[key]) for key in COMMIT_DETAIL_KEYS if isinstance(commit.get(key), str)},
        runtime_version=data.get("runtime_version") if isinstance(data.get("runtime_version"), str) else None,
    )


def read_deployed_commit(root: Path) -> tuple[bool, str | None]:
    """Return (state file present, valid commit). A present but corrupt file gives (True, None)."""
    path = deployed_state_path(root)
    if not path.is_file():
        return False, None
    try:
        return True, valid_commit(json.loads(path.read_text(encoding="utf-8")).get("commit_hash"))
    except (OSError, ValueError, AttributeError):
        return True, None


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
