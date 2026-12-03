"""Read-only view of the remote branch ("Depot Git") and of the commits a deploy would install.

`check_remote_head` only runs `git ls-remote` (no clone, no fetch). `GitStatusCache` keeps the last answer
per app for 60 s so pages can show it without touching the network. `commits_between` works on a deploy
plan checkout, which is a shallow clone: it deepens it a little and says when the history is too short.
`remote_updates` gives the same answer from a throwaway bare clone, for the Apercu.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from nodock.services.deployed_state import valid_commit
from nodock.services.git_remote import GitRemoteError, _run_git, normalize_branch, validate_branch, validate_git_url
from nodock.services.jobs import redact_text
from nodock.services.nodock_config import CONFIG_FILENAMES

LS_REMOTE_TIMEOUT = 10.0
CACHE_SECONDS = 60.0
DEEPEN_COMMITS = 50
DEEPEN_TIMEOUT = 60.0
MAX_LISTED_COMMITS = 10

STATE_MESSAGES = {
    "up_to_date": "A jour : le commit deploye est le dernier de la branche.",
    "new_commit": "Nouveau commit disponible.",
    "unknown": "Rien n'est deploye : le premier deploy installera ce commit.",
}


@dataclass(frozen=True)
class RemoteHead:
    branch: str
    commit: str | None
    error: str | None
    checked_at: datetime


async def check_remote_head(source_url: str | None, branch: str | None, *, timeout: float = LS_REMOTE_TIMEOUT) -> tuple[str, str]:
    """(branch, head commit) of the remote branch; "auto" follows the remote default branch.

    One `git ls-remote` call (GIT_TERMINAL_PROMPT=0 through git_env). Raises GitRemoteError or ValueError.
    """
    url = validate_git_url(source_url or "")
    clean = await validate_branch(branch)
    if clean:
        args = ["ls-remote", "--refs", "--", url, f"refs/heads/{clean}"]
    else:
        args = ["ls-remote", "--symref", "--", url, "HEAD"]
    code, stdout, stderr = await _run_git(
        args, timeout=timeout, message="la lecture du depot Git distant", auth_url=url
    )
    if code != 0:
        raise GitRemoteError(redact_text(stderr.decode("utf-8", errors="replace").strip()) or "git ls-remote a echoue.")
    resolved = clean
    commit = None
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("ref:") and line.endswith("\tHEAD"):
            ref = line.split()[1]
            resolved = ref.removeprefix("refs/heads/")
            continue
        sha, _, name = line.partition("\t")
        if name in {f"refs/heads/{clean}", "HEAD"} and valid_commit(sha.strip()):
            commit = sha.strip()
    if not commit or not resolved:
        raise ValueError(f"Branche introuvable sur le depot distant : {clean or 'branche par defaut'}.")
    return resolved, commit


def git_status_payload(head: RemoteHead | None, deployed_commit: str | None) -> dict[str, object] | None:
    """The git-status API answer: {branch, deployed_commit, remote_commit, state, message, checked_at}."""
    if head is None:
        return None
    if head.error:
        state, message = "error", head.error
    elif not deployed_commit:
        state = "unknown"
        message = STATE_MESSAGES[state]
    else:
        state = "up_to_date" if deployed_commit == head.commit else "new_commit"
        message = STATE_MESSAGES[state]
    return {
        "branch": head.branch,
        "deployed_commit": deployed_commit or "",
        "remote_commit": head.commit or "",
        "state": state,
        "message": message,
        "checked_at": head.checked_at.isoformat(),
    }


class GitStatusCache:
    """Last remote head per app; a check younger than `ttl` seconds is reused unless refresh is asked."""

    def __init__(self, ttl: float = CACHE_SECONDS) -> None:
        self.ttl = ttl
        self._entries: dict[str, tuple[float, tuple[str, str], RemoteHead]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def get(self, app_name: str) -> RemoteHead | None:
        entry = self._entries.get(app_name)
        return entry[2] if entry else None

    def store(self, app_name: str, source: tuple[str, str], head: RemoteHead) -> None:
        self._entries[app_name] = (time.monotonic(), source, head)

    def forget(self, app_name: str) -> None:
        self._entries.pop(app_name, None)

    async def check(
        self, app_name: str, source_url: str | None, branch: str | None, *, refresh: bool = False,
    ) -> RemoteHead:
        source = ((source_url or "").strip(), normalize_branch(branch))
        lock = self._locks.setdefault(app_name, asyncio.Lock())
        async with lock:
            entry = self._entries.get(app_name)
            # A changed URL or branch makes the cached head meaningless.
            if entry and not refresh and entry[1] == source and time.monotonic() - entry[0] < self.ttl:
                return entry[2]
            now = datetime.now(tz=timezone.utc)
            try:
                resolved, commit = await check_remote_head(source_url, branch)
                head = RemoteHead(branch=resolved, commit=commit, error=None, checked_at=now)
            except (GitRemoteError, ValueError, OSError) as exc:
                message = redact_text(str(exc)) or "Lecture du depot Git impossible."
                head = RemoteHead(branch=source[1], commit=None, error=message, checked_at=now)
            self.store(app_name, source, head)
            return head


async def _git(checkout: Path, *args: str, timeout: float = 15.0, auth_url: str | None = None) -> tuple[int, str]:
    code, stdout, _ = await _run_git(
        ["-C", str(checkout), *args], timeout=timeout, message="la lecture de l'historique Git", auth_url=auth_url
    )
    return code, stdout.decode("utf-8", errors="replace")


async def commits_between(
    checkout: Path, deployed: str | None, target: str, *, branch: str,
    deepen: int = DEEPEN_COMMITS, limit: int = MAX_LISTED_COMMITS, auth_url: str | None = None,
) -> dict[str, object]:
    """Commits that `target` adds on top of `deployed` in a plan checkout.

    Returns {count, commits:[{short, subject, author, date}], more, shallow, rewritten}. `count` is None when the
    shallow history does not reach the deployed commit (the UI then only says "nouveau"). `rewritten`
    is True when the deployed commit is not in the branch history (force push, other branch).
    """
    result: dict[str, object] = {"count": 0, "commits": [], "more": 0, "shallow": False, "rewritten": False}
    if not deployed or not valid_commit(deployed) or deployed == target:
        return result
    try:
        if (await _git(checkout, "cat-file", "-e", f"{deployed}^{{commit}}"))[0] != 0:
            # The plan clone has depth 1: fetch a little more history of the branch, best effort.
            await _git(
                checkout, "fetch", "--quiet", f"--deepen={deepen}", "--no-tags", "--", "origin", f"refs/heads/{branch}",
                timeout=DEEPEN_TIMEOUT, auth_url=auth_url,
            )
        if (await _git(checkout, "cat-file", "-e", f"{deployed}^{{commit}}"))[0] != 0:
            _, shallow = await _git(checkout, "rev-parse", "--is-shallow-repository")
            if shallow.strip() == "true":
                result.update(count=None, shallow=True)
            else:
                result.update(count=None, rewritten=True)
            return result
        if (await _git(checkout, "merge-base", "--is-ancestor", deployed, target))[0] != 0:
            result.update(count=None, rewritten=True)
            return result
        code, output = await _git(checkout, "rev-list", "--count", f"{deployed}..{target}")
        count = int(output.strip()) if code == 0 and output.strip().isdigit() else None
        code, output = await _git(
            checkout, "log", f"-n{limit}", "--format=%h%x00%s%x00%an%x00%cI", f"{deployed}..{target}", "--",
        )
    except GitRemoteError:
        result.update(count=None, shallow=True)
        return result
    commits = []
    if code == 0:
        for line in output.splitlines():
            short, subject, author, date = (line.split("\0") + ["", "", ""])[:4]
            if short:
                commits.append({"short": short[:7], "subject": subject, "author": author, "date": date})
    if count is None:
        result.update(count=None, shallow=True)
        return result
    result.update(count=count, commits=commits, more=max(count - len(commits), 0))
    return result


async def remote_updates(source_url: str | None, branch: str | None, deployed: str) -> dict[str, object]:
    """What the remote branch adds on top of the deployed commit, read from a throwaway bare clone.

    Same answer as `commits_between`, plus `config_changed` when those commits touch the repository nodock.yml.
    Nothing of the app is touched: the clone lives in a temporary directory.
    """
    url = validate_git_url(source_url or "")
    clean = await validate_branch(branch)
    if not clean:
        clean, _ = await check_remote_head(url, branch)
    with tempfile.TemporaryDirectory(prefix="nodock-updates-") as tmp:
        repo = Path(tmp) / "repo.git"
        code, _, _ = await _run_git(["init", "--bare", "--quiet", "--", str(repo)], timeout=15.0, message="git init")
        if code == 0:
            code, _ = await _git(repo, "remote", "add", "--", "origin", url)
        if code == 0:
            code, _ = await _git(
                repo, "fetch", "--quiet", "--depth=1", "--no-tags", "--", "origin", f"refs/heads/{clean}",
                timeout=DEEPEN_TIMEOUT, auth_url=url,
            )
        if code != 0:
            raise GitRemoteError("Lecture du depot Git impossible.")
        _, head = await _git(repo, "rev-parse", "--verify", "FETCH_HEAD")
        target = valid_commit(head.strip())
        if not target:
            raise GitRemoteError("Commit Git distant invalide.")
        history = await commits_between(repo, deployed, target, branch=clean, auth_url=url)
        # Whether these commits touch the repository nodock.yml (the deploy keeps the local one: worth a look).
        history["config_changed"] = False
        if history["count"] and not history["rewritten"]:
            code, _ = await _git(repo, "diff", "--quiet", deployed, target, "--", *CONFIG_FILENAMES)
            history["config_changed"] = code == 1
        return history
