from __future__ import annotations

import asyncio
import io
import os
import re
import tarfile
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse, urlunparse
from urllib.request import Request, urlopen

from nodock.services import github_app
from nodock.services.jobs import redact_text

UNREADABLE_MESSAGE = "Lecture distante impossible (depot prive ou SSH) : la detection se fera au premier deploy"
GIT_SAFE_ARGS = ("-c", "protocol.ext.allow=never")
MAX_REMOTE_FILE_BYTES = 256 * 1024
PROBE_CACHE_SECONDS = 60.0
PROBE_CACHE_MAX = 32

GIT_URL_SCHEMES = {"http", "https", "ssh", "git"}
SCP_URL_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9.-]*:[^\s-][^\s]*$")
UNSAFE_CHARS_RE = re.compile(r"[\x00-\x20\x7f]")
BRANCH_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")


@dataclass(frozen=True)
class GitBranches:
    default_branch: str | None
    branches: list[str]


class GitRemoteError(RuntimeError):
    pass


@dataclass(frozen=True)
class RemoteRepo:
    """Files read from a remote repository without cloning it."""

    source_url: str
    source_branch: str
    files: dict[str, str]
    transport: str  # "http", "local" or "other" (ssh/git/scp: not readable without a clone)
    blocked: bool = False

    @property
    def readable(self) -> bool:
        return bool(self.files)

    @property
    def message(self) -> str:
        if self.files:
            return ""
        if self.transport == "other" or self.blocked:
            return UNREADABLE_MESSAGE
        return "Aucun fichier de detection reconnu dans le depot : la detection se fera au premier deploy"


def git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    return env


def validate_git_url(value: str) -> str:
    """Return the cleaned Git URL or raise GitRemoteError. Never lets a value be parsed as a git option."""
    url = (value or "").strip()
    if not url:
        raise GitRemoteError("URL Git manquante.")
    if url.startswith("-"):
        raise GitRemoteError("URL Git invalide: elle ne peut pas commencer par un tiret.")
    if len(url) > 2048 or UNSAFE_CHARS_RE.search(url):
        raise GitRemoteError("URL Git invalide: espaces et caracteres de controle interdits.")
    if "://" in url:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in GIT_URL_SCHEMES or not parsed.hostname:
            raise GitRemoteError("URL Git invalide: utilise https://, http://, ssh://, git:// ou user@hote:chemin.")
        if parsed.hostname.startswith("-"):
            raise GitRemoteError("URL Git invalide: nom d'hote incorrect.")
        return url
    if SCP_URL_RE.match(url):
        return url
    if url.startswith("/"):
        return url
    raise GitRemoteError("URL Git invalide: utilise https://, http://, ssh://, git://, user@hote:chemin ou un chemin absolu.")


def remote_transport(source_url: str) -> str:
    parsed = urlparse(source_url)
    if parsed.scheme in {"http", "https"}:
        return "http"
    if source_url.startswith("/"):
        return "local"
    return "other"


def normalize_branch(value: str | None) -> str:
    branch = (value or "").strip()
    if branch.lower() in ("", "auto", "default", "head"):
        return ""
    return branch


def _branch_syntax_error(branch: str) -> str | None:
    if branch.startswith("-"):
        return "ne peut pas commencer par un tiret"
    if branch == "@" or len(branch) > 255 or BRANCH_FORBIDDEN_RE.search(branch):
        return "caracteres interdits"
    if ".." in branch or "@{" in branch or "//" in branch or branch.startswith("/") or branch.endswith(("/", ".")):
        return "format invalide"
    if any(part.startswith(".") or part.endswith(".lock") for part in branch.split("/")):
        return "format invalide"
    return None


async def validate_branch(value: str | None) -> str:
    """Return a safe branch name ("" for auto) or raise GitRemoteError (git check-ref-format --branch)."""
    branch = normalize_branch(value)
    if not branch:
        return ""
    problem = _branch_syntax_error(branch)
    if problem:
        raise GitRemoteError(f"Nom de branche invalide: {problem}.")
    code, stdout, _ = await _run_git(["check-ref-format", "--branch", branch], timeout=10.0, message="check-ref-format")
    if code != 0 or stdout.decode("utf-8", errors="replace").strip() != branch:
        raise GitRemoteError("Nom de branche invalide.")
    return branch


async def _run_git(
    args: list[str], *, timeout: float, message: str, auth_url: str | None = None
) -> tuple[int, bytes, bytes]:
    """Run git in a neutral directory. `auth_url`: the remote it talks to (GitHub credentials, if connected)."""
    env = git_env()
    if auth_url:
        env.update(await github_app.git_auth_env(auth_url))
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            *GIT_SAFE_ARGS,
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            # Neutral directory: the NoDock process may run inside a repository whose config must not apply.
            cwd=tempfile.gettempdir(),
        )
    except OSError as exc:
        raise GitRemoteError("git est introuvable sur le serveur.") from exc
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.wait()
        raise GitRemoteError(f"Timeout pendant {message}.") from exc
    return process.returncode or 0, stdout, stderr


async def inspect_git_branches(source_url: str, timeout: float = 20.0) -> GitBranches:
    source_url = validate_git_url(source_url)
    code, stdout, stderr = await _run_git(
        ["ls-remote", "--symref", "--", source_url, "HEAD", "refs/heads/*"],
        timeout=timeout,
        message="la detection des branches Git",
        auth_url=source_url,
    )
    output = stdout.decode("utf-8", errors="replace")
    error = redact_text(stderr.decode("utf-8", errors="replace").strip())
    if code != 0:
        raise GitRemoteError(error or "git ls-remote a echoue.")

    default_branch: str | None = None
    branches: set[str] = set()

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("ref:") and line.endswith("\tHEAD"):
            default_branch = _branch_from_ref(line.split()[1])
            continue
        if "\trefs/heads/" in line:
            branch = _branch_from_ref(line.split("\t", 1)[1])
            if branch:
                branches.add(branch)

    ordered = sorted(branches)
    if default_branch and default_branch in ordered:
        ordered.remove(default_branch)
        ordered.insert(0, default_branch)
    elif ordered and default_branch is None:
        default_branch = ordered[0]

    if not ordered and default_branch:
        ordered = [default_branch]
    if not ordered:
        raise GitRemoteError("Aucune branche Git distante detectee.")

    return GitBranches(default_branch=default_branch, branches=ordered)


async def resolve_branch(source_url: str, source_branch: str | None, timeout: float = 20.0) -> str:
    """The validated explicit branch, or the remote default branch when none is given."""
    source_url = validate_git_url(source_url)
    branch = await validate_branch(source_branch)
    if branch:
        return branch
    branch_info = await inspect_git_branches(source_url, timeout=timeout)
    return branch_info.default_branch or branch_info.branches[0]


_probe_cache: dict[tuple[str, str, tuple[str, ...]], tuple[float, RemoteRepo]] = {}


async def inspect_remote_repo(
    source_url: str,
    source_branch: str | None,
    paths: Iterable[str],
    *,
    timeout: float = 8.0,
) -> RemoteRepo:
    """Read the given files once (short-lived cache) so detection, config import and creation share one probe."""
    source_url = validate_git_url(source_url)
    branch = await resolve_branch(source_url, source_branch, timeout=max(timeout, 20.0))
    wanted = tuple(dict.fromkeys(paths))
    key = (source_url, branch, wanted)
    cached = _probe_cache.get(key)
    if cached and cached[0] > time.monotonic():
        return cached[1]

    transport = remote_transport(source_url)
    if transport == "other" and await github_app.covered_repo(source_url):
        transport = "http"  # git@github.com: URL of a connected repository: read through the API
    files: dict[str, str] = {}
    blocked = False
    if transport != "other":
        files, blocked = await read_remote_files(
            source_url, branch, wanted, allow_archive=transport == "local", timeout=timeout
        )
    repo = RemoteRepo(source_url, branch, files, transport, blocked)
    now = time.monotonic()
    for stale in [item for item, (expires, _) in _probe_cache.items() if expires <= now]:
        del _probe_cache[stale]
    if len(_probe_cache) >= PROBE_CACHE_MAX:
        _probe_cache.pop(next(iter(_probe_cache)))
    _probe_cache[key] = (now + PROBE_CACHE_SECONDS, repo)
    return repo


async def read_remote_files(
    source_url: str,
    branch: str,
    paths: Iterable[str],
    *,
    allow_archive: bool,
    timeout: float = 8.0,
) -> tuple[dict[str, str], bool]:
    """Read many files in parallel. Returns (files found, whether the host refused some reads)."""
    files: dict[str, str] = {}
    blocked = False
    limit = asyncio.Semaphore(8)

    async def read_one(path: str) -> tuple[str, str | None, bool]:
        try:
            async with limit:
                content = await read_remote_text_file(
                    source_url, branch, path, timeout=timeout, allow_archive=allow_archive
                )
        except PermissionError:
            return path, None, True
        except OSError:  # FileNotFoundError, timeouts, network errors
            return path, None, False
        return path, content, False

    for path, content, was_blocked in await asyncio.gather(*(read_one(path) for path in paths)):
        blocked = blocked or was_blocked
        if content is not None:
            files[path] = content
    return files, blocked


async def read_remote_text_file(
    source_url: str,
    branch: str,
    path: str,
    *,
    timeout: float = 8.0,
    allow_archive: bool = True,
) -> str:
    source_url = validate_git_url(source_url)
    # Callers validate the branch once (validate_branch); this cheap check keeps option-like values out.
    if not branch or _branch_syntax_error(branch):
        raise FileNotFoundError(path)
    clean_path = path.strip().lstrip("/")
    if not clean_path or ".." in clean_path.split("/") or clean_path.startswith("-"):
        raise FileNotFoundError(path)

    # Private repository of the connected GitHub account (raises FileNotFoundError when absent).
    content = await github_app.read_file(source_url, branch, clean_path)
    if content is not None:
        return content

    blocked = False
    for _filename, raw_url in _remote_raw_candidates(source_url, branch, clean_path):
        try:
            content = await asyncio.to_thread(_read_small_http_text, raw_url, timeout)
        except PermissionError:
            blocked = True
            continue
        except FileNotFoundError:
            if urlparse(raw_url).netloc == "raw.githubusercontent.com":
                raise  # authoritative for public GitHub repos: no point trying other forges' URLs
            continue
        except OSError:
            continue
        if content and not _looks_like_html(content):
            return content

    if not allow_archive:
        if blocked:
            raise PermissionError(path)
        raise FileNotFoundError(path)

    try:
        return await _read_remote_text_file_with_archive(source_url, branch, clean_path, timeout)
    except FileNotFoundError:
        if blocked:
            raise PermissionError(path)
        raise


def _branch_from_ref(ref: str) -> str | None:
    prefix = "refs/heads/"
    if not ref.startswith(prefix):
        return None
    return ref.removeprefix(prefix)


def _remote_raw_candidates(source_url: str, branch: str, filename: str) -> list[tuple[str, str]]:
    parsed = urlparse(source_url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return []

    repo_path = parsed.path.strip("/")
    if repo_path.endswith(".git"):
        repo_path = repo_path[:-4]
    if not repo_path or "/" not in repo_path:
        return []

    base = urlunparse((parsed.scheme, parsed.netloc.rpartition("@")[2], f"/{repo_path}", "", "", ""))
    branch_part = quote(branch, safe="/")
    candidates: list[tuple[str, str]] = []
    file_part = quote(filename, safe="/")
    if parsed.netloc.lower() == "github.com":
        parts = repo_path.split("/")
        if len(parts) >= 2:
            candidates.append((filename, f"https://raw.githubusercontent.com/{parts[0]}/{parts[1]}/{branch_part}/{file_part}"))
    candidates.append((filename, f"{base}/raw/branch/{branch_part}/{file_part}"))
    candidates.append((filename, f"{base}/-/raw/{branch_part}/{file_part}"))
    candidates.append((filename, f"{base}/raw/{branch_part}/{file_part}"))
    return _dedupe_candidates(candidates)


def _dedupe_candidates(candidates: list[tuple[str, str]]) -> list[tuple[str, str]]:
    seen: set[str] = set()
    unique: list[tuple[str, str]] = []
    for filename, url in candidates:
        if url in seen:
            continue
        seen.add(url)
        unique.append((filename, url))
    return unique


def _read_small_http_text(url: str, timeout: float) -> str:
    request = Request(url, headers={"User-Agent": "NoDock/0.1", "Range": f"bytes=0-{MAX_REMOTE_FILE_BYTES - 1}"})
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.read(MAX_REMOTE_FILE_BYTES + 1).decode("utf-8", errors="replace")
    except HTTPError as exc:
        if exc.code in {401, 403}:
            raise PermissionError(url) from exc
        if exc.code == 404:
            raise FileNotFoundError(url) from exc
        raise OSError(str(exc)) from exc
    except (URLError, HTTPException, ValueError) as exc:
        # A misbehaving server must stay a non-fatal "could not read" for callers.
        raise OSError(str(exc)) from exc


def _looks_like_html(content: str) -> bool:
    clean = content.lstrip().lower()
    return clean.startswith("<!doctype html") or clean.startswith("<html")


async def _read_remote_text_file_with_archive(
    source_url: str,
    branch: str,
    path: str,
    timeout: float,
) -> str:
    try:
        code, stdout, stderr = await _run_git(
            ["archive", f"--remote={source_url}", "--", branch, path],
            timeout=timeout,
            message="la lecture distante",
        )
    except GitRemoteError as exc:
        raise FileNotFoundError(path) from exc
    if code != 0 or not stdout:
        error = redact_text(stderr.decode("utf-8", errors="replace").strip())
        raise FileNotFoundError(error or path)
    try:
        with tarfile.open(fileobj=io.BytesIO(stdout), mode="r:*") as archive:
            member = archive.getmember(path)
            extracted = archive.extractfile(member)
            if extracted is None:
                raise FileNotFoundError(path)
            return extracted.read(MAX_REMOTE_FILE_BYTES + 1).decode("utf-8", errors="replace")
    except (KeyError, tarfile.TarError) as exc:
        raise FileNotFoundError(path) from exc
