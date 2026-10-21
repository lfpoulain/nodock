from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path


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
