from __future__ import annotations

import ipaddress
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

ALL_INTERFACES = frozenset({"0.0.0.0", "::"})


def proxy_enabled() -> bool:
    """Apps published through Caddy (installer NODOCK_PROXY / NODOCK_DOMAIN)."""
    return os.getenv("NODOCK_PROXY", "").strip().lower() == "caddy"


def apps_bind_host() -> str:
    """Address the start commands NoDock writes make the apps listen on.

    Behind Caddy, the apps are only reached from 127.0.0.1: listening there keeps their ports closed
    even when the firewall is down. Without the proxy they listen on every interface (direct access
    from the LAN). NODOCK_APPS_HOST (an IP address) overrides both.
    """
    explicit = os.getenv("NODOCK_APPS_HOST", "").strip()
    if explicit:
        try:
            return str(ipaddress.ip_address(explicit))
        except ValueError:
            pass
    return "127.0.0.1" if proxy_enabled() else "0.0.0.0"


def app_host_reachable(host: str) -> bool:
    """True when an app listening on `host` can be reached the way NoDock serves it.

    Caddy dials 127.0.0.1: `localhost` is not enough (Node may resolve it to ::1 only).
    """
    host = host.strip().strip("[]").lower()
    if host in ALL_INTERFACES or host == apps_bind_host():
        return True
    return proxy_enabled() and host == "127.0.0.1"


def _default_home() -> Path:
    if os.name == "nt":
        return Path.cwd() / ".nodock"
    return Path("/opt/nodock")


@dataclass(frozen=True)
class Settings:
    home: Path
    bind_host: str
    bind_port: int
    admin_username: str
    admin_password: str
    port_min: int
    port_max: int
    pm2_binary: str
    secure_cookies: bool
    snapshot_predeploy_retention: int
    trusted_proxies: str = "127.0.0.1"
    # Publication of apps through Caddy (installer NODOCK_PROXY / NODOCK_DOMAIN).
    proxy_enabled: bool = False
    public_domain: str = ""
    public_ips: tuple[str, ...] = ()
    proxy_status_path: Path = Path("/var/lib/nodock-proxy/status.json")
    proxy_log_dir: Path = Path("/var/log/caddy/nodock")
    caddy_binary: str = "caddy"
    # Isolation of the apps (installer NODOCK_SEPARATE_APPS): their Unix group, and the socket of
    # nodock-runner that runs their commands as the apps user. Empty: apps run as NoDock.
    apps_group: str = ""
    runner_socket: str = ""

    @property
    def apps_dir(self) -> Path:
        return self.home / "apps"

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def runtimes_dir(self) -> Path:
        return self.home / "runtimes"

    @property
    def tools_dir(self) -> Path:
        return self.home / "tools"

    @property
    def config_dir(self) -> Path:
        return self.home / "config"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "nodock.db"

    @property
    def session_key_path(self) -> Path:
        return self.data_dir / "session.key"


def get_settings() -> Settings:
    return Settings(
        home=Path(os.getenv("NODOCK_HOME", str(_default_home()))).expanduser().resolve(),
        bind_host=os.getenv("NODOCK_HOST", "0.0.0.0"),
        bind_port=int(os.getenv("NODOCK_PORT", "8080")),
        # Only used to create the admin account on the first start (see security.bootstrap_admin).
        admin_username=os.getenv("NODOCK_ADMIN_USER", "admin"),
        admin_password=os.getenv("NODOCK_ADMIN_PASSWORD", "admin"),
        port_min=int(os.getenv("NODOCK_APP_PORT_MIN", "18000")),
        port_max=int(os.getenv("NODOCK_APP_PORT_MAX", "18999")),
        pm2_binary=os.getenv("NODOCK_PM2", "pm2"),
        secure_cookies=os.getenv("NODOCK_SECURE_COOKIES", "false").lower() in ("1", "true", "yes"),
        snapshot_predeploy_retention=max(0, int(os.getenv("NODOCK_SNAPSHOT_PREDEPLOY_RETENTION", "5"))),
        # Reverse proxies whose X-Forwarded-For / X-Forwarded-Proto are believed (login throttling per real
        # client address). Comma-separated addresses; never "*" when NoDock's port is reachable directly.
        trusted_proxies=os.getenv("NODOCK_TRUSTED_PROXIES", "127.0.0.1").strip() or "127.0.0.1",
        proxy_enabled=proxy_enabled(),
        public_domain=os.getenv("NODOCK_DOMAIN", "").strip().lower(),
        public_ips=tuple(item for item in os.getenv("NODOCK_PUBLIC_IPS", "").replace(",", " ").split() if item),
        proxy_status_path=Path(os.getenv("NODOCK_PROXY_STATUS", "/var/lib/nodock-proxy/status.json")),
        proxy_log_dir=Path(os.getenv("NODOCK_PROXY_LOG_DIR", "/var/log/caddy/nodock")),
        caddy_binary=os.getenv("NODOCK_CADDY", "caddy"),
        apps_group=os.getenv("NODOCK_APPS_GROUP", "").strip(),
        runner_socket=os.getenv("NODOCK_RUNNER_SOCKET", "").strip(),
    )


def ensure_layout(settings: Settings) -> None:
    for path in (
        settings.home,
        settings.apps_dir,
        settings.data_dir,
        settings.logs_dir,
        settings.logs_dir / "jobs",
        settings.runtimes_dir / "python",
        settings.runtimes_dir / "node",
        settings.tools_dir,
        settings.config_dir,
    ):
        path.mkdir(parents=True, exist_ok=True)

    if not settings.session_key_path.exists():
        settings.session_key_path.write_text(secrets.token_urlsafe(48), encoding="utf-8")
        chmod_private(settings.session_key_path)


def chmod_private(path: Path) -> None:
    if os.name != "nt":
        path.chmod(0o600)
