"""Reconcile the database index with the authoritative local configuration."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nodock.config import Settings
from nodock.models import App
from nodock.services.app_config import AppConfig, read_app_config, sync_app_cache_from_config
from nodock.services.app_env import read_local_env_values, runtime_env_path
from nodock.services.deployed_state import deployed_state_path, record_deployed_state, valid_commit
from nodock.services.env_vars import parse_env_text
from nodock.services.paths import app_root, read_app_text
from nodock.services.jobs import redact_text

logger = logging.getLogger(__name__)


async def reconcile_app_configs(settings: Settings, db: AsyncSession) -> None:
    for app in (await db.execute(select(App))).scalars():
        app_name = app.name
        try:
            config = read_app_config(app_root(settings, app.name), app)
            # A damaged app must not prevent every other app from being loaded.
            async with db.begin_nested():
                sync_app_cache_from_config(app, config)
                await db.flush()
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Configuration %s non synchronisee: %s", app_name, redact_text(str(exc))
            )
    await db.commit()


async def adopt_legacy_deployments(settings: Settings, db: AsyncSession) -> list[str]:
    """Give apps deployed by NoDock < 1.1 (no deployed-state.json yet) a deployed state.

    Without it they would show as never deployed. The state is rebuilt from what runs: the
    code in current/ and its commit, the runtime .env written at deploy time, the app
    configuration and the date of the last deploy.
    """
    adopted: list[str] = []
    for app in (await db.execute(select(App))).scalars():
        root = app_root(settings, app.name)
        if deployed_state_path(root).exists() or not (root / "current").is_dir():
            continue
        if app.last_deployed_at is None and not app.pm2_name:
            continue
        try:
            prepared = read_app_config(root, app)
            # The resolved config carries the port in use; the prepared one stays the baseline of
            # pending changes, so an "auto" port does not look modified.
            resolved = replace(prepared, port=prepared.port or app.port)
            deployed_at = app.last_deployed_at.replace(tzinfo=timezone.utc) if app.last_deployed_at else None
            record_deployed_state(
                root, resolved, _deployed_env(root, prepared), commit_hash=_checkout_commit(root / "current"),
                source_config=prepared, trigger="adopted", deployed_at=deployed_at,
            )
            adopted.append(app.name)
        except Exception as exc:  # one broken app must not block the others
            logger.warning("Etat deploye de %s non reconstitue: %s", app.name, redact_text(str(exc)))
    if adopted:
        logger.info("Etat deploye reconstitue pour: %s", ", ".join(adopted))
    return adopted


def _deployed_env(root: Path, config: AppConfig) -> dict[str, str]:
    """The variables the running code received, without the ones NoDock provides itself."""
    runtime = runtime_env_path(root / "current", config)
    if runtime.is_file() and not runtime.is_symlink():
        try:
            return parse_env_text(runtime.read_text(encoding="utf-8"), skip_reserved=True)
        except (OSError, UnicodeDecodeError, ValueError):
            pass
    return read_local_env_values(root, config)


def _checkout_commit(current: Path) -> str | None:
    """HEAD commit of a legacy checkout, read from the files: Git is never run in current/, which
    the apps can write to (a planted repository config would run code as NoDock)."""
    git_dir = current / ".git"
    try:
        head = read_app_text(git_dir / "HEAD", current).strip()
        if not head.startswith("ref: "):
            return valid_commit(head)
        ref = head.removeprefix("ref: ").strip()
        if not ref.startswith("refs/") or ".." in ref.split("/"):
            return None
        loose = git_dir / ref
        if loose.is_file():
            return valid_commit(read_app_text(loose, current).strip())
        for line in read_app_text(git_dir / "packed-refs", current).splitlines():
            sha, _, name = line.partition(" ")
            if name.strip() == ref:
                return valid_commit(sha.strip())
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return None
