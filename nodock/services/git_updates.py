"""The revision really deployed for an app, and details of one commit (the remote head lives in git_status)."""

from __future__ import annotations

from pathlib import Path

from nodock.models import App
from nodock.services.deployed_state import read_deployed_commit, valid_commit
from nodock.services.jobs import run_command
from nodock.services.paths import ensure_inside


async def deployed_commit(root: Path, *, previously_deployed: bool, log_path: Path) -> str | None:
    present, commit = read_deployed_commit(root)
    if present:
        # A restored legacy snapshot may deliberately have an unknown revision.
        return commit
    current = root / "current"
    ensure_inside(current, root)
    if not previously_deployed or not (current / ".git").exists():
        return None
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        value = await run_command(
            args=["git", "-C", str(current), "rev-parse", "--verify", "HEAD"],
            log_path=log_path,
            timeout=10,
            capture=True,
        )
    except (RuntimeError, OSError):
        return None
    return valid_commit(value.strip())


async def app_deployed_commit(root: Path, app: App, *, log_path: Path) -> str | None:
    """The revision really deployed for this app row (legacy checkouts count only once deployed)."""
    return await deployed_commit(root, previously_deployed=bool(app.last_deployed_at or app.pm2_name), log_path=log_path)


async def commit_details(checkout: Path, commit: str, *, log_path: Path) -> dict[str, str]:
    if not valid_commit(commit):
        raise ValueError("Commit Git invalide.")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    output = await run_command(
        args=["git", "-C", str(checkout), "show", "--no-patch", "--format=%H%x00%s%x00%an%x00%cI", commit, "--"],
        log_path=log_path,
        timeout=10,
        capture=True,
    )
    fields = output.strip().split("\0")
    if len(fields) != 4 or fields[0] != commit:
        raise ValueError("Informations du commit Git invalides.")
    return dict(zip(("hash", "subject", "author", "date"), fields))
