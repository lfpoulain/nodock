"""Publish apps on the Internet through Caddy: per-app settings, the list handed to root, checks.

Each app keeps its publication in `apps/<app>/.nodock/publish.json` (removed with the app). NoDock
turns the enabled ones into `config/proxy/sites.json`: host names, the deployed port, the IP allowlist
and a bcrypt hash for basic auth. The root-owned `nodock-proxy` unit validates that list again
(`nodock.proxy_apply`), writes the Caddy configuration and reloads Caddy, then reports in a status
file NoDock reads. NoDock never runs anything privileged.

A publication applies immediately, like the app's address. The port is the deployed one, so the
list is rebuilt after every job (deploy, restore, delete) and when NoDock starts.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import shutil
import socket
import ssl
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from nodock.config import Settings
from nodock.proxy_apply import (
    AUTH_USER_RE,
    BCRYPT_RE,
    SPEC_VERSION,
    SpecError,
    validate_allow,
    validate_host,
    validate_spec,
)
from nodock.services.deployed_state import read_deployed_state
from nodock.services.file_io import atomic_write_text
from nodock.services.paths import SLUG_RE, ensure_inside

logger = logging.getLogger(__name__)

PUBLISH_FILENAME = "publish.json"
ACCESS_LOG_TAIL_BYTES = 256 * 1024
TLS_CHECK_TIMEOUT = 4.0


@dataclass(frozen=True)
class Publication:
    hosts: tuple[str, ...]
    enabled: bool = True
    allow: tuple[str, ...] = ()
    auth_user: str | None = None
    auth_hash: str | None = field(default=None, repr=False)

    @property
    def url(self) -> str | None:
        return f"https://{self.hosts[0]}" if self.hosts else None


# --- per-app settings ------------------------------------------------------------------------


def publication_path(settings: Settings, app_name: str) -> Path:
    root = settings.apps_dir / app_name
    path = root / ".nodock" / PUBLISH_FILENAME
    ensure_inside(path, settings.apps_dir)
    return path


def read_publication(settings: Settings, app_name: str) -> Publication | None:
    path = publication_path(settings, app_name)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("Publication illisible pour %s", app_name)
        return None
    if not isinstance(raw, dict):
        return None
    hosts = tuple(str(item) for item in raw.get("hosts") or () if isinstance(item, str))
    allow = tuple(str(item) for item in raw.get("allow") or () if isinstance(item, str))
    auth_user = raw.get("auth_user") if isinstance(raw.get("auth_user"), str) else None
    auth_hash = raw.get("auth_hash") if isinstance(raw.get("auth_hash"), str) else None
    return Publication(
        hosts=hosts,
        enabled=bool(raw.get("enabled", True)),
        allow=allow,
        auth_user=auth_user if auth_hash else None,
        auth_hash=auth_hash if auth_user else None,
    )


def write_publication(settings: Settings, app_name: str, publication: Publication | None) -> None:
    path = publication_path(settings, app_name)
    if publication is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(asdict(publication), indent=2) + "\n")


def parse_hosts(text: str, settings: Settings) -> tuple[str, ...]:
    """One or more domains, separated by spaces, commas or lines. Raises ValueError."""
    raw = [item for item in text.replace(",", " ").split() if item]
    if not raw:
        raise ValueError("Indique au moins un nom de domaine, par exemple monapp.example.com.")
    hosts: list[str] = []
    for item in raw:
        item = item.removeprefix("https://").removeprefix("http://").rstrip("/")
        try:
            host = validate_host(item, reserved_hosts(settings))
        except SpecError as exc:
            raise ValueError(f"{item} : {exc}.") from None
        if host not in hosts:
            hosts.append(host)
    if len(hosts) > 10:
        raise ValueError("Au plus 10 noms de domaine par app.")
    return tuple(hosts)


def parse_allow(text: str) -> tuple[str, ...]:
    try:
        return tuple(validate_allow([item for item in text.replace(",", " ").split() if item]))
    except SpecError as exc:
        raise ValueError(f"Adresses autorisees : {exc}.") from None


def validate_auth_user(user: str) -> str:
    if not AUTH_USER_RE.fullmatch(user):
        raise ValueError("Utilisateur invalide : lettres, chiffres, . _ @ - (64 au plus).")
    return user


async def hash_password(settings: Settings, password: str) -> str:
    """bcrypt hash made by Caddy itself (`caddy hash-password`), the password passed on stdin."""
    if len(password) < 8:
        raise ValueError("Le mot de passe de protection doit contenir au moins 8 caracteres.")
    if "\n" in password or "\r" in password:
        raise ValueError("Le mot de passe ne peut pas contenir de retour a la ligne.")
    binary = shutil.which(settings.caddy_binary) or settings.caddy_binary
    try:
        process = await asyncio.create_subprocess_exec(
            binary, "hash-password",
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(settings.home)},
        )
        stdout, _ = await asyncio.wait_for(process.communicate(f"{password}\n".encode()), timeout=30)
    except (OSError, TimeoutError):
        raise ValueError("Caddy est introuvable : impossible de proteger l'app par mot de passe.") from None
    candidate = stdout.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
    if process.returncode != 0 or not BCRYPT_RE.fullmatch(candidate[0]):
        raise ValueError("Caddy n'a pas pu chiffrer le mot de passe.")
    return candidate[0]


# --- list handed to root ---------------------------------------------------------------------


def reserved_hosts(settings: Settings) -> frozenset[str]:
    return frozenset({settings.public_domain.lower()} if settings.public_domain else ())


def reserved_ports(settings: Settings) -> frozenset[int]:
    return frozenset({settings.bind_port})


def spec_path(settings: Settings) -> Path:
    return settings.config_dir / "proxy" / "sites.json"


def deployed_port(settings: Settings, app_name: str) -> int | None:
    state = read_deployed_state(settings.apps_dir / app_name)
    return state[0].port if state else None


def all_publications(settings: Settings) -> dict[str, Publication]:
    result: dict[str, Publication] = {}
    if not settings.apps_dir.is_dir():
        return result
    for root in sorted(settings.apps_dir.iterdir()):
        if root.is_dir() and SLUG_RE.fullmatch(root.name):
            publication = read_publication(settings, root.name)
            if publication is not None:
                result[root.name] = publication
    return result


def build_spec(settings: Settings, publications: dict[str, Publication] | None = None) -> dict:
    sites = []
    for app_name, publication in (publications if publications is not None else all_publications(settings)).items():
        if not publication.enabled or not publication.hosts:
            continue
        port = deployed_port(settings, app_name)
        if not port:
            continue  # published before its first deploy: it appears once a port runs
        site: dict[str, object] = {"app": app_name, "hosts": list(publication.hosts), "port": port}
        if publication.allow:
            site["allow"] = list(publication.allow)
        if publication.auth_user and publication.auth_hash:
            site["auth"] = {"user": publication.auth_user, "hash": publication.auth_hash}
        sites.append(site)
    return {"version": SPEC_VERSION, "sites": sites}


def spec_text(spec: dict) -> str:
    return json.dumps(spec, indent=2, sort_keys=True) + "\n"


def check_spec(settings: Settings, spec: dict) -> None:
    """The root helper's own checks, run before writing. Raises ValueError with its message."""
    try:
        validate_spec(spec, reserved_hosts=reserved_hosts(settings), reserved_ports=reserved_ports(settings))
    except SpecError as exc:
        raise ValueError(str(exc)) from None


def sync_proxy_spec(settings: Settings) -> bool:
    """Rewrite the list when it changed; the root unit applies it. Returns True when written."""
    if not settings.proxy_enabled:
        return False
    text = spec_text(build_spec(settings))
    path = spec_path(settings)
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except (FileNotFoundError, OSError, UnicodeDecodeError):
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, text)
    return True


def safe_sync_proxy_spec(settings: Settings) -> None:
    try:
        sync_proxy_spec(settings)
    except Exception:  # never fails a job or the startup
        logger.exception("Mise a jour de la liste de publication impossible")


def proxy_status(settings: Settings) -> dict[str, object]:
    """State of the last application by root: disabled, waiting, pending, ok or error."""
    if not settings.proxy_enabled:
        return {"state": "disabled"}
    try:
        current = hashlib.sha256(spec_path(settings).read_bytes()).hexdigest()
    except OSError:
        current = None
    try:
        status = json.loads(settings.proxy_status_path.read_text(encoding="utf-8"))
        if not isinstance(status, dict):
            raise ValueError
    except (OSError, ValueError):
        return {"state": "waiting", "message": "Caddy n'a encore rien applique."}
    applied_at = None
    try:
        applied_at = datetime.fromisoformat(str(status.get("applied_at")))
    except ValueError:
        pass
    result: dict[str, object] = {"applied_at": applied_at, "sites": status.get("sites")}
    if current and status.get("spec_sha256") != current:
        result.update(state="pending", message="Application en cours par Caddy...")
    elif status.get("ok"):
        result.update(state="ok", message="Configuration appliquee par Caddy.")
    else:
        result.update(state="error", message=str(status.get("error") or "Erreur inconnue."))
    return result


# --- checks shown in the interface -----------------------------------------------------------


def local_addresses() -> set[str]:
    """Addresses of this server's interfaces (Linux `ip`), without loopback and link-local ones."""
    try:
        output = subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, timeout=5, check=False).stdout
        interfaces = json.loads(output or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return set()
    addresses = set()
    for interface in interfaces:
        for info in interface.get("addr_info", []) if isinstance(interface, dict) else []:
            try:
                address = ipaddress.ip_address(info.get("local", ""))
            except ValueError:
                continue
            if not (address.is_loopback or address.is_link_local):
                addresses.add(str(address))
    return addresses


async def dns_check(settings: Settings, host: str) -> dict[str, object]:
    """Does `host` lead to this server? Checked before publishing: Let's Encrypt refuses otherwise."""
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(loop.getaddrinfo(host, None, proto=socket.IPPROTO_TCP), timeout=5)
        resolved = sorted({info[4][0] for info in infos})
    except (OSError, TimeoutError):
        resolved = []
    server = sorted(set(settings.public_ips) | await asyncio.to_thread(local_addresses))
    if not resolved:
        return {"state": "missing", "resolved": [], "server": server,
                "message": f"{host} ne pointe vers aucune adresse : cree un enregistrement DNS A/AAAA vers ce serveur."}
    if not server:
        return {"state": "unknown", "resolved": resolved, "server": [],
                "message": f"{host} pointe vers {', '.join(resolved)}. Adresse du serveur inconnue (NODOCK_PUBLIC_IPS)."}
    if set(resolved) & set(server):
        return {"state": "ok", "resolved": resolved, "server": server, "message": f"{host} pointe bien vers ce serveur."}
    return {"state": "mismatch", "resolved": resolved, "server": server,
            "message": f"{host} pointe vers {', '.join(resolved)}, pas vers ce serveur ({', '.join(server)})."}


def _certificate(host: str) -> dict[str, object]:
    context = ssl.create_default_context()
    try:
        with socket.create_connection(("127.0.0.1", 443), timeout=TLS_CHECK_TIMEOUT) as raw:
            with context.wrap_socket(raw, server_hostname=host) as tls:
                cert = tls.getpeercert() or {}
    except ssl.SSLCertVerificationError:
        return {"state": "pending", "message": "Certificat pas encore obtenu (DNS, port 80 ferme ou demande en cours)."}
    except (OSError, ssl.SSLError):
        return {"state": "unreachable", "message": "Caddy ne repond pas sur le port 443."}
    issuer = dict(item[0] for item in cert.get("issuer", ()) if item)
    try:
        expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), tz=timezone.utc)
    except (KeyError, ValueError):
        expires = None
    days = (expires - datetime.now(tz=timezone.utc)).days if expires else None
    return {
        "state": "valid",
        "issuer": issuer.get("organizationName") or issuer.get("commonName") or "",
        "expires": expires.isoformat() if expires else None,
        "days_left": days,
        "message": f"Certificat valide{f', expire dans {days} jours' if days is not None else ''}.",
    }


async def certificate_status(host: str) -> dict[str, object]:
    return await asyncio.to_thread(_certificate, host)


def access_log_path(settings: Settings, app_name: str) -> Path:
    path = settings.proxy_log_dir / f"{app_name}.log"
    ensure_inside(path, settings.proxy_log_dir)
    return path


def read_access_log(settings: Settings, app_name: str, limit: int = 100) -> list[dict[str, object]] | None:
    """Latest requests, newest first. None when the log cannot be read (not published yet, rights)."""
    path = access_log_path(settings, app_name)
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - ACCESS_LOG_TAIL_BYTES))
            data = handle.read()
    except OSError:
        return None
    lines = data.decode("utf-8", "replace").splitlines()
    if len(data) == ACCESS_LOG_TAIL_BYTES:
        lines = lines[1:]  # the first line may be cut
    entries = []
    for line in reversed(lines):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        request = item.get("request") if isinstance(item, dict) else None
        if not isinstance(request, dict):
            continue
        try:
            moment = datetime.fromtimestamp(float(item.get("ts")), tz=timezone.utc)
        except (TypeError, ValueError):
            moment = None
        entries.append(
            {
                "time": moment,
                "ip": request.get("client_ip") or request.get("remote_ip") or "",
                "method": str(request.get("method") or ""),
                "host": str(request.get("host") or ""),
                "uri": str(request.get("uri") or "")[:300],
                "status": item.get("status"),
                "duration_ms": round(float(item.get("duration") or 0) * 1000),
                "size": item.get("size"),
            }
        )
        if len(entries) >= limit:
            break
    return entries
