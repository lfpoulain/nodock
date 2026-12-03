"""Connect NoDock to GitHub to deploy private repositories.

"Connecter GitHub" creates a private GitHub App on the user's account with the manifest flow (one
click, nothing to copy). The user then installs it on the repositories of their choice, with
read-only access to their content. NoDock keeps the app's private key in `data/github/` and asks
GitHub for installation tokens: valid one hour, limited to the chosen repositories.

A token never appears in a URL, a command line or a log: Git receives it through environment
variables (`GIT_CONFIG_*`, an `Authorization` header scoped to that repository's URL), and only for
the repositories the installation covers. SSH-style GitHub URLs are rewritten to HTTPS for that
command only.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import secrets
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

from nodock.config import Settings, chmod_private
from nodock.services.file_io import atomic_write_text

logger = logging.getLogger(__name__)

API_URL = "https://api.github.com"
WEB_URL = "https://github.com"
API_TIMEOUT = 15
TOKEN_MARGIN_SECONDS = 300
REPOS_CACHE_SECONDS = 120
MAX_FILE_BYTES = 256 * 1024
STATE_MAX_AGE = 60 * 60
OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
GITHUB_HOSTS = {"github.com", "www.github.com"}

_settings: Settings | None = None
_token: tuple[str, float] | None = None
_repos: tuple[dict[str, dict[str, object]], float] | None = None


class GitHubError(RuntimeError):
    """A GitHub problem worth showing to the user (French message, no secret)."""


@dataclass(frozen=True)
class Connection:
    app_id: int
    slug: str
    owner: str
    html_url: str
    installation_id: int | None = None

    @property
    def install_url(self) -> str:
        return f"{WEB_URL}/apps/{self.slug}/installations/new"

    @property
    def manage_url(self) -> str:
        """Where the user changes which repositories NoDock may read."""
        if self.installation_id:
            return f"{WEB_URL}/settings/installations/{self.installation_id}"
        return self.install_url


def configure(settings: Settings) -> None:
    """Set the instance whose connection Git commands use (called by create_app)."""
    global _settings
    _settings = settings
    forget_cache()


def forget_cache() -> None:
    global _token, _repos
    _token = None
    _repos = None


# --- storage ---------------------------------------------------------------------------------


def _dir(settings: Settings) -> Path:
    return settings.data_dir / "github"


def _key_path(settings: Settings) -> Path:
    return _dir(settings) / "app-private-key.pem"


def load_connection(settings: Settings | None = None) -> Connection | None:
    settings = settings or _settings
    if settings is None:
        return None
    try:
        raw = json.loads((_dir(settings) / "app.json").read_text(encoding="utf-8"))
        return Connection(
            app_id=int(raw["app_id"]),
            slug=str(raw["slug"]),
            owner=str(raw.get("owner") or ""),
            html_url=str(raw.get("html_url") or ""),
            installation_id=int(raw["installation_id"]) if raw.get("installation_id") else None,
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_connection(settings: Settings, connection: Connection) -> None:
    _dir(settings).mkdir(parents=True, exist_ok=True)
    atomic_write_text(_dir(settings) / "app.json", json.dumps(asdict(connection), indent=2) + "\n")
    chmod_private(_dir(settings) / "app.json")


def disconnect(settings: Settings) -> None:
    for name in ("app.json", "app-private-key.pem", "state.json"):
        (_dir(settings) / name).unlink(missing_ok=True)
    forget_cache()


# --- connection flow -------------------------------------------------------------------------


def manifest(base_url: str, name: str) -> dict[str, object]:
    base = base_url.rstrip("/")
    return {
        "name": name,
        "url": base,
        "redirect_url": f"{base}/settings/github/created",
        "setup_url": f"{base}/settings/github/installed",
        "setup_on_update": True,
        "public": False,
        "default_permissions": {"contents": "read", "metadata": "read"},
        "default_events": [],
        "hook_attributes": {"url": f"{base}/settings/github/webhook", "active": False},
    }


def new_app_name() -> str:
    # GitHub App names are unique across GitHub.
    return f"NoDock {secrets.token_hex(3)}"


def start_flow(settings: Settings) -> str:
    """A one-use state value, checked when GitHub sends the browser back."""
    state = secrets.token_urlsafe(24)
    _dir(settings).mkdir(parents=True, exist_ok=True)
    path = _dir(settings) / "state.json"
    atomic_write_text(path, json.dumps({"state": state, "created": time.time()}))
    chmod_private(path)
    return state


def check_state(settings: Settings, state: str, *, consume: bool) -> bool:
    path = _dir(settings) / "state.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    ok = (
        isinstance(raw, dict)
        and bool(state)
        and secrets.compare_digest(str(raw.get("state", "")), state)
        and time.time() - float(raw.get("created", 0)) < STATE_MAX_AGE
    )
    if ok and consume:
        path.unlink(missing_ok=True)
    return ok


def creation_url(owner: str, state: str) -> str:
    """GitHub page creating the app: the user's account, or an organisation they administer."""
    owner = owner.strip()
    if owner and not OWNER_RE.fullmatch(owner):
        raise GitHubError("Nom d'organisation GitHub invalide.")
    path = f"/organizations/{owner}/settings/apps/new" if owner else "/settings/apps/new"
    return f"{WEB_URL}{path}?state={quote(state)}"


async def finish_creation(settings: Settings, code: str) -> Connection:
    """Exchange the code GitHub returned for the app's credentials, and keep them."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", code or ""):
        raise GitHubError("Reponse de GitHub invalide.")
    data = await _api("POST", f"/app-manifests/{code}/conversions")
    try:
        connection = Connection(
            app_id=int(data["id"]),
            slug=str(data["slug"]),
            owner=str((data.get("owner") or {}).get("login") or ""),
            html_url=str(data.get("html_url") or ""),
        )
        pem = str(data["pem"])
    except (KeyError, TypeError, ValueError):
        raise GitHubError("Reponse de GitHub incomplete.") from None
    _dir(settings).mkdir(parents=True, exist_ok=True)
    atomic_write_text(_key_path(settings), pem)
    chmod_private(_key_path(settings))
    _save_connection(settings, connection)
    forget_cache()
    return connection


async def finish_installation(settings: Settings, installation_id: str) -> Connection:
    connection = load_connection(settings)
    if connection is None:
        raise GitHubError("Aucune app GitHub NoDock : recommence la connexion.")
    if not (installation_id or "").isdigit():
        raise GitHubError("Installation GitHub invalide.")
    # Only an installation of our own app answers to our app's key.
    data = await _api("GET", f"/app/installations/{installation_id}", jwt=_app_jwt(settings, connection))
    if int(data.get("app_id", -1)) != connection.app_id:
        raise GitHubError("Cette installation n'appartient pas a l'app GitHub de NoDock.")
    connection = Connection(**{**asdict(connection), "installation_id": int(installation_id)})
    _save_connection(settings, connection)
    forget_cache()
    return connection


# --- tokens and repositories -----------------------------------------------------------------


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _app_jwt(settings: Settings, connection: Connection) -> str:
    """RS256 JWT for the app, signed by `openssl` (no Python crypto dependency)."""
    now = int(time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    payload = _b64url(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(connection.app_id)}).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    openssl = shutil.which("openssl")
    if not openssl:
        raise GitHubError("openssl est introuvable sur le serveur (sudo apt install openssl).")
    result = subprocess.run(
        [openssl, "dgst", "-sha256", "-sign", str(_key_path(settings))],
        input=signing_input, capture_output=True, timeout=10, check=False,
    )
    if result.returncode != 0 or not result.stdout:
        raise GitHubError("Cle de l'app GitHub illisible : deconnecte puis reconnecte GitHub.")
    return f"{header}.{payload}.{_b64url(result.stdout)}"


async def installation_token(settings: Settings) -> str:
    global _token
    connection = load_connection(settings)
    if connection is None or not connection.installation_id:
        raise GitHubError("GitHub n'est pas connecte.")
    if _token and _token[1] - TOKEN_MARGIN_SECONDS > time.time():
        return _token[0]
    jwt = await asyncio.to_thread(_app_jwt, settings, connection)
    data = await _api(
        "POST", f"/app/installations/{connection.installation_id}/access_tokens", jwt=jwt,
        body={"permissions": {"contents": "read", "metadata": "read"}},
    )
    token = str(data.get("token") or "")
    if not token:
        raise GitHubError("GitHub n'a pas donne de jeton.")
    _token = (token, time.time() + 3600)
    return token


async def repositories(settings: Settings, *, refresh: bool = False) -> dict[str, dict[str, object]]:
    """Repositories the installation may read, keyed by lowercase "owner/name"."""
    global _repos
    if not refresh and _repos and _repos[1] > time.time():
        return _repos[0]
    token = await installation_token(settings)
    found: dict[str, dict[str, object]] = {}
    for page in range(1, 11):
        data = await _api("GET", f"/installation/repositories?per_page=100&page={page}", token=token)
        items = data.get("repositories") or []
        for item in items:
            full_name = str(item.get("full_name") or "")
            if full_name:
                found[full_name.lower()] = {
                    "full_name": full_name,
                    "private": bool(item.get("private")),
                    "clone_url": str(item.get("clone_url") or f"{WEB_URL}/{full_name}.git"),
                    "default_branch": str(item.get("default_branch") or ""),
                }
        if len(items) < 100:
            break
    _repos = (found, time.time() + REPOS_CACHE_SECONDS)
    return found


# --- what Git and detection use --------------------------------------------------------------


@dataclass(frozen=True)
class GitHubRepo:
    owner: str
    name: str
    https_url: str  # what Git really fetches
    original: str  # the URL as typed, when it is not https (rewritten for one command)

    @property
    def key(self) -> str:
        return f"{self.owner}/{self.name}".lower()


def parse_repo(url: str) -> GitHubRepo | None:
    """github.com repository of an https, ssh:// or git@github.com: URL; None for anything else."""
    value = (url or "").strip()
    original = ""
    if value.startswith("git@github.com:"):
        path = value.removeprefix("git@github.com:")
        original = value
    else:
        parsed = urlparse(value)
        if (parsed.hostname or "").lower() not in GITHUB_HOSTS or parsed.port not in (None, 22, 443):
            return None
        if parsed.scheme == "https":
            if parsed.username or parsed.password:
                return None  # credentials typed in the URL win
        elif parsed.scheme == "ssh" and parsed.username == "git":
            original = value
        else:
            return None
        path = parsed.path
    parts = path.strip("/").removesuffix(".git").split("/")
    if len(parts) != 2 or not OWNER_RE.fullmatch(parts[0]) or not NAME_RE.fullmatch(parts[1]) or parts[1] in {".", ".."}:
        return None
    owner, name = parts
    return GitHubRepo(owner, name, f"{WEB_URL}/{owner}/{name}.git", original)


async def covered_repo(url: str) -> GitHubRepo | None:
    """The repository when GitHub is connected and its installation may read it."""
    settings = _settings
    repo = parse_repo(url)
    if settings is None or repo is None:
        return None
    connection = load_connection(settings)
    if connection is None or not connection.installation_id:
        return None
    try:
        known = await repositories(settings)
        if repo.key not in known:
            # Just added on GitHub? Ask again, at most once per cache period.
            known = await repositories(settings, refresh=True)
    except GitHubError as exc:
        logger.warning("GitHub indisponible: %s", exc)
        return None
    return repo if repo.key in known else None


async def git_auth_env(url: str | None) -> dict[str, str]:
    """Extra environment that lets one Git command read a private repository of the installation."""
    repo = await covered_repo(url or "")
    if repo is None or _settings is None:
        return {}
    try:
        token = await installation_token(_settings)
    except GitHubError as exc:
        logger.warning("Jeton GitHub indisponible: %s", exc)
        return {}
    header = "Authorization: Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    entries = [
        (f"http.{WEB_URL}/{repo.owner}/{repo.name}.git.extraHeader", header),
        (f"http.{WEB_URL}/{repo.owner}/{repo.name}.extraHeader", header),
    ]
    if repo.original:
        entries.append((f"url.{repo.https_url}.insteadOf", repo.original))
    env = {"GIT_CONFIG_COUNT": str(len(entries))}
    for index, (key, value) in enumerate(entries):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


async def read_file(url: str, branch: str, path: str) -> str | None:
    """A file of a covered repository through the API; None when GitHub does not apply.

    Raises FileNotFoundError when the repository is covered but the file does not exist.
    """
    repo = await covered_repo(url)
    if repo is None or _settings is None:
        return None
    try:
        token = await installation_token(_settings)
        content = await _api(
            "GET",
            f"/repos/{repo.owner}/{repo.name}/contents/{quote(path)}?ref={quote(branch, safe='')}",
            token=token, raw=True,
        )
    except GitHubError:
        return None
    if content is None:
        raise FileNotFoundError(path)
    return content


# --- HTTP ------------------------------------------------------------------------------------


async def _api(
    method: str, path: str, *, token: str | None = None, jwt: str | None = None,
    body: dict | None = None, raw: bool = False,
):
    return await asyncio.to_thread(_request, method, path, token, jwt, body, raw)


def _request(method: str, path: str, token: str | None, jwt: str | None, body: dict | None, raw: bool):
    headers = {
        "Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
        "User-Agent": "NoDock",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"token {token}"
    elif jwt:
        headers["Authorization"] = f"Bearer {jwt}"
    data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = Request(f"{API_URL}{path}", data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=API_TIMEOUT) as response:
            payload = response.read(MAX_FILE_BYTES + 1 if raw else 10 * 1024 * 1024)
    except HTTPError as exc:
        if raw and exc.code == 404:
            return None
        if exc.code in (401, 403):
            raise GitHubError("GitHub refuse l'acces : verifie l'installation de l'app NoDock.") from None
        if exc.code == 404:
            raise GitHubError("Ressource GitHub introuvable (app ou installation supprimee ?).") from None
        raise GitHubError(f"GitHub a repondu {exc.code}.") from None
    except (URLError, OSError, ValueError):
        raise GitHubError("GitHub est injoignable depuis le serveur.") from None
    if raw:
        return payload[:MAX_FILE_BYTES].decode("utf-8", errors="replace")
    try:
        return json.loads(payload or b"{}")
    except ValueError:
        raise GitHubError("Reponse de GitHub illisible.") from None
